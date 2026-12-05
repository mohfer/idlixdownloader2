#!/usr/bin/env python3
"""Tests for the browser-free IDLIX API resolver."""

import json
import time
import unittest
from unittest.mock import Mock

from idlixdownloader2 import MajorPlayDownloader
from idlixdownloader2.resolver import (
    ContentNotFound,
    IdlixResolver,
    ResolvedStream,
    ResolveError,
    TurnstileRequired,
)


def make_response(status=200, payload=None, text=None):
    response = Mock()
    response.status_code = status
    response.text = text if text is not None else json.dumps(payload or {})
    response.json.return_value = payload
    return response


class FakeScraper:
    """Small URL-prefix router with queued responses."""

    def __init__(self):
        self.routes = {}
        self.get_calls = []
        self.post_calls = []

    def add(self, method, prefix, *responses):
        self.routes[(method, prefix)] = list(responses)

    def _call(self, method, url, **kwargs):
        calls = self.get_calls if method == "GET" else self.post_calls
        calls.append((url, kwargs))
        matches = [
            (prefix, responses)
            for (route_method, prefix), responses in self.routes.items()
            if route_method == method and url.startswith(prefix)
        ]
        if not matches:
            raise AssertionError(f"unexpected {method} {url}")
        _, responses = max(matches, key=lambda item: len(item[0]))
        if len(responses) > 1:
            return responses.pop(0)
        return responses[0]

    def get(self, url, **kwargs):
        return self._call("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._call("POST", url, **kwargs)


MOVIE_ID = "f4f5c676-b701-496c-a6ab-a096d529de18"
CLAIM = {
    "kind": "pentos",
    "claim": "claim-token",
    "redeemUrl": "https://e2e.majorplay.net/api/play",
    "videoId": "video-id",
    "maxHeight": 1080,
    "qualityLadder": [1080, 720],
    "renewalToken": "renew-me",
}
REDEEM = {
    "code": "ok",
    "url": "https://e2e.majorplay.net/v/z5/video-id/config-1.json?t=token&pm=browser",
    "expiresAt": 1793269232,
    "subtitles": [
        {
            "lang": "id",
            "label": "Indonesian",
            "path": "https://e2e.majorplay.net/v/z5/video-id/i18n/id/sub.vtt",
        }
    ],
    "videoId": "video-id",
}


class TestUrlParsing(unittest.TestCase):
    def test_movie_url(self):
        parsed = IdlixResolver.parse_page_url(
            "https://z3.idlixku.com/movie/toy-story-5-2026"
        )
        self.assertEqual(parsed["kind"], "movie")
        self.assertEqual(parsed["slug"], "toy-story-5-2026")
        self.assertIsNone(parsed["season"])
        self.assertIsNone(parsed["episode"])

    def test_watch_movie_url(self):
        parsed = IdlixResolver.parse_page_url(
            "https://z3.idlixku.com/watch/movie/toy-story-5-2026?play=1"
        )
        self.assertEqual(parsed["kind"], "movie")
        self.assertEqual(parsed["slug"], "toy-story-5-2026")

    def test_series_url_with_episode(self):
        parsed = IdlixResolver.parse_page_url(
            "https://z3.idlixku.com/series/oh-my-guard-2026/season/2/episode/3"
        )
        self.assertEqual(parsed["kind"], "series")
        self.assertEqual(parsed["slug"], "oh-my-guard-2026")
        self.assertEqual(parsed["season"], 2)
        self.assertEqual(parsed["episode"], 3)

    def test_series_query_episode(self):
        parsed = IdlixResolver.parse_page_url(
            "https://z3.idlixku.com/series/oh-my-guard-2026?season=1&episode=4"
        )
        self.assertEqual(parsed["season"], 1)
        self.assertEqual(parsed["episode"], 4)

    def test_unsupported_url(self):
        with self.assertRaises(ResolveError):
            IdlixResolver.parse_page_url("https://z3.idlixku.com/search?q=test")


class TestClaimRenewal(unittest.TestCase):
    """refresh_claim mints a new claim from the renewal token, no gate"""

    def test_refresh_claim_posts_renewal_token(self):
        scraper = FakeScraper()
        scraper.add(
            "POST",
            "https://z3.idlixku.com/api/watch/session/refresh-claim",
            make_response(200, {**CLAIM, "claim": "claim-token-2"}),
        )
        resolver = IdlixResolver(scraper=scraper)

        renewed = resolver.refresh_claim({"renewalToken": "renew-me"})

        self.assertEqual(renewed["claim"], "claim-token-2")
        self.assertEqual(
            scraper.post_calls[0][1]["json"], {"renewalToken": "renew-me"}
        )

    def test_refresh_claim_rejects_missing_token(self):
        with self.assertRaises(ResolveError):
            IdlixResolver(scraper=FakeScraper()).refresh_claim({})

    def test_redeem_public_wrapper(self):
        scraper = FakeScraper()
        scraper.add(
            "POST", "https://z3.idlixku.com/api/watch/session/redeem",
            make_response(200, REDEEM),
        )
        resolver = IdlixResolver(scraper=scraper)
        redeemed = resolver.redeem({"claim": "c", "redeemUrl": "/watch/session/redeem"})
        self.assertEqual(redeemed["url"], REDEEM["url"])


class TestMovieResolution(unittest.TestCase):
    def test_gate_claim_redeem_flow(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            f"https://z3.idlixku.com/api/movies/toy-story-5-2026",
            make_response(
                200,
                {
                    "id": MOVIE_ID,
                    "title": "Toy Story 5",
                    "hasVideo": True,
                },
            ),
        )
        scraper.add(
            "GET",
            f"https://z3.idlixku.com/api/watch/play-info/movie/{MOVIE_ID}",
            make_response(
                200,
                {
                    "kind": "gate",
                    "gateToken": "gate-token",
                    "serverNow": 1000,
                    "unlockAt": 2000,
                },
            ),
        )
        scraper.add(
            "POST",
            "https://z3.idlixku.com/api/watch/session/claim",
            make_response(200, CLAIM),
        )
        scraper.add(
            "POST",
            "https://e2e.majorplay.net/api/play",
            make_response(200, REDEEM),
        )

        slept = []
        resolver = IdlixResolver(scraper=scraper, sleep=slept.append)
        result = resolver.resolve("https://z3.idlixku.com/movie/toy-story-5-2026")

        self.assertEqual(result.title, "Toy Story 5")
        self.assertEqual(result.config_url, REDEEM["url"])
        self.assertEqual(result.expires_at, REDEEM["expiresAt"])
        self.assertEqual(result.content_type, "movie")
        self.assertEqual(result.content_id, MOVIE_ID)
        self.assertEqual(result.video_id, "video-id")
        self.assertEqual(result.max_height, 1080)
        self.assertEqual(result.quality_ladder, [1080, 720])
        # The claim is kept so a long download can renew its config token.
        self.assertIn("renewalToken", result.claim)
        self.assertEqual(result.claim["claim"], "claim-token")
        self.assertEqual(
            result.subtitles,
            [
                {
                    "url": "https://e2e.majorplay.net/v/z5/video-id/i18n/id/sub.vtt",
                    "name": "Indonesian",
                    "language": "id",
                }
            ],
        )
        self.assertEqual(slept, [1.25])

        claim_call = scraper.post_calls[0]
        self.assertEqual(
            claim_call[1]["json"], {"gateToken": "gate-token"}
        )
        redeem_call = scraper.post_calls[1]
        self.assertEqual(
            redeem_call[1]["json"], {"claim": "claim-token", "mode": "browser"}
        )

    def test_relative_redeem_url_joined_to_api_base(self):
        """The API may return a relative redeemUrl (e.g. "/watch/session/redeem")."""
        relative_claim = {**CLAIM, "redeemUrl": "/watch/session/redeem"}
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/movies/toy-story-5-2026",
            make_response(
                200,
                {"id": MOVIE_ID, "title": "Toy Story 5", "hasVideo": True},
            ),
        )
        scraper.add(
            "GET",
            f"https://z3.idlixku.com/api/watch/play-info/movie/{MOVIE_ID}",
            make_response(200, relative_claim),
        )
        scraper.add(
            "POST",
            "https://z3.idlixku.com/api/watch/session/redeem",
            make_response(200, REDEEM),
        )

        resolver = IdlixResolver(scraper=scraper, sleep=lambda _: None)
        result = resolver.resolve("https://z3.idlixku.com/movie/toy-story-5-2026")

        self.assertEqual(result.config_url, REDEEM["url"])
        redeem_url = scraper.post_calls[0][0]
        self.assertEqual(
            redeem_url, "https://z3.idlixku.com/api/watch/session/redeem"
        )

    def test_direct_pentos_skips_claim(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/movies/direct",
            make_response(
                200, {"id": "direct-id", "title": "Direct", "hasVideo": True}
            ),
        )
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/watch/play-info/movie/direct-id",
            make_response(200, CLAIM),
        )
        scraper.add(
            "POST",
            "https://e2e.majorplay.net/api/play",
            make_response(200, REDEEM),
        )

        resolver = IdlixResolver(scraper=scraper, sleep=lambda _: None)
        result = resolver.resolve("https://z3.idlixku.com/movie/direct")

        self.assertEqual(result.config_url, REDEEM["url"])
        self.assertEqual(len(scraper.post_calls), 1)
        self.assertTrue(scraper.post_calls[0][0].endswith("/api/play"))

    def test_pending_claim_retries(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/movies/pending",
            make_response(
                200, {"id": "pending-id", "title": "Pending", "hasVideo": True}
            ),
        )
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/watch/play-info/movie/pending-id",
            make_response(
                200,
                {
                    "kind": "gate",
                    "gateToken": "gate-token",
                    "serverNow": 1000,
                    "unlockAt": 1000,
                },
            ),
        )
        scraper.add(
            "POST",
            "https://z3.idlixku.com/api/watch/session/claim",
            make_response(
                200,
                {
                    "kind": "pending",
                    "serverNow": 1000,
                    "unlockAt": 1500,
                    "remainingMs": 500,
                },
            ),
            make_response(200, CLAIM),
        )
        scraper.add(
            "POST",
            "https://e2e.majorplay.net/api/play",
            make_response(200, REDEEM),
        )

        slept = []
        resolver = IdlixResolver(scraper=scraper, sleep=slept.append)
        result = resolver.resolve("https://z3.idlixku.com/movie/pending")

        self.assertEqual(result.config_url, REDEEM["url"])
        self.assertEqual(len(scraper.post_calls), 3)  # claim, claim, redeem
        self.assertEqual(slept, [0.75])

    def test_turnstile_required(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/movies/guarded",
            make_response(
                200, {"id": "guarded-id", "title": "Guarded", "hasVideo": True}
            ),
        )
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/watch/play-info/movie/guarded-id",
            make_response(
                200,
                {
                    "kind": "gate",
                    "gateToken": "gate-token",
                    "serverNow": 1000,
                    "unlockAt": 2000,
                    "verification": {"siteKey": "turnstile-site-key"},
                },
            ),
        )

        resolver = IdlixResolver(scraper=scraper, sleep=lambda _: None)
        with self.assertRaises(TurnstileRequired):
            resolver.resolve("https://z3.idlixku.com/movie/guarded")

    def test_turnstile_solved_and_token_sent(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/movies/guarded",
            make_response(
                200, {"id": "guarded-id", "title": "Guarded", "hasVideo": True}
            ),
        )
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/watch/play-info/movie/guarded-id",
            make_response(
                200,
                {
                    "kind": "gate",
                    "gateToken": "gate-token",
                    "serverNow": 1000,
                    "unlockAt": 1000,
                    "verification": {
                        "siteKey": "turnstile-site-key",
                        "action": "play",
                    },
                },
            ),
        )
        scraper.add(
            "POST",
            "https://z3.idlixku.com/api/watch/session/claim",
            make_response(200, CLAIM),
        )
        scraper.add(
            "POST",
            "https://e2e.majorplay.net/api/play",
            make_response(200, REDEEM),
        )

        solved = []

        def solver(verification):
            solved.append(verification)
            return "turnstile-token"

        resolver = IdlixResolver(
            scraper=scraper, sleep=lambda _: None, solve_turnstile=solver
        )
        result = resolver.resolve("https://z3.idlixku.com/movie/guarded")

        self.assertEqual(result.config_url, REDEEM["url"])
        self.assertEqual(
            solved, [{"siteKey": "turnstile-site-key", "action": "play"}]
        )
        self.assertEqual(
            scraper.post_calls[0][1]["json"],
            {"gateToken": "gate-token", "verificationToken": "turnstile-token"},
        )

    def test_turnstile_solver_without_token_raises(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/movies/guarded",
            make_response(
                200, {"id": "guarded-id", "title": "Guarded", "hasVideo": True}
            ),
        )
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/watch/play-info/movie/guarded-id",
            make_response(
                200,
                {
                    "kind": "gate",
                    "gateToken": "gate-token",
                    "serverNow": 1000,
                    "unlockAt": 1000,
                    "verification": {"siteKey": "turnstile-site-key"},
                },
            ),
        )

        resolver = IdlixResolver(
            scraper=scraper, sleep=lambda _: None, solve_turnstile=lambda _: None
        )
        with self.assertRaises(TurnstileRequired):
            resolver.resolve("https://z3.idlixku.com/movie/guarded")

    def test_no_video_raises(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/movies/empty",
            make_response(
                200, {"id": "empty-id", "title": "Empty", "hasVideo": False}
            ),
        )

        resolver = IdlixResolver(scraper=scraper, sleep=lambda _: None)
        with self.assertRaises(ContentNotFound):
            resolver.resolve("https://z3.idlixku.com/movie/empty")

    def test_redeem_failure(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/movies/broken",
            make_response(
                200, {"id": "broken-id", "title": "Broken", "hasVideo": True}
            ),
        )
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/watch/play-info/movie/broken-id",
            make_response(200, CLAIM),
        )
        scraper.add(
            "POST",
            "https://e2e.majorplay.net/api/play",
            make_response(410, {"error": "claim expired"}, text='{"error":"claim expired"}'),
        )

        resolver = IdlixResolver(scraper=scraper, sleep=lambda _: None)
        with self.assertRaises(ResolveError):
            resolver.resolve("https://z3.idlixku.com/movie/broken")


class TestGateWait(unittest.TestCase):
    def test_solver_time_is_subtracted_from_wait(self):
        """Solve runs inside the gate wait, not after it."""
        resolver = IdlixResolver(scraper=FakeScraper())
        slept = []
        resolver._sleep = slept.append

        resolver._wait_for_unlock(
            {"unlockAt": 15_000, "serverNow": 0},
            since=time.monotonic() - 8,
        )

        self.assertEqual(len(slept), 1)
        self.assertAlmostEqual(slept[0], 7.25, delta=0.3)

    def test_on_wait_reports_countdown_each_tick(self):
        """With a countdown callback the wait ticks once per second."""
        resolver = IdlixResolver(scraper=FakeScraper(), on_wait=lambda s: seen.append(s))
        slept = []
        resolver._sleep = slept.append
        seen = []

        resolver._wait_for_unlock({"unlockAt": 3_250, "serverNow": 0})

        self.assertEqual([round(s, 2) for s in seen], [3.5, 2.5, 1.5, 0.5])
        self.assertEqual([round(s, 2) for s in slept], [1.0, 1.0, 1.0, 0.5])


class TestSeriesResolution(unittest.TestCase):
    def test_series_episode_flow(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/series/test-series",
            make_response(
                200,
                {
                    "id": "series-id",
                    "title": "Test Series",
                    "seasons": [{"seasonNumber": 1}],
                },
            ),
        )
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/series/test-series/season/1/episode/2",
            make_response(
                200,
                {
                    "episode": {
                        "id": "episode-id",
                        "name": "Pilot",
                        "hasVideo": True,
                    }
                },
            ),
        )
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/watch/play-info/episode/episode-id",
            make_response(200, CLAIM),
        )
        scraper.add(
            "POST",
            "https://e2e.majorplay.net/api/play",
            make_response(200, REDEEM),
        )

        resolver = IdlixResolver(scraper=scraper, sleep=lambda _: None)
        result = resolver.resolve(
            "https://z3.idlixku.com/series/test-series/season/1/episode/2"
        )

        self.assertEqual(result.title, "Test Series S01E02 - Pilot")
        self.assertEqual(result.content_type, "episode")
        self.assertEqual(result.content_id, "episode-id")
        self.assertEqual(result.season, 1)
        self.assertEqual(result.episode, 2)
        self.assertEqual(result.config_url, REDEEM["url"])

    def test_series_defaults_to_first_episode(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/series/test-series",
            make_response(
                200,
                {
                    "id": "series-id",
                    "title": "Test Series",
                    "seasons": [{"seasonNumber": 3}],
                },
            ),
        )
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/series/test-series/season/3/episode/1",
            make_response(
                200,
                {"episode": {"id": "episode-id", "name": "One", "hasVideo": True}},
            ),
        )
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/watch/play-info/episode/episode-id",
            make_response(200, CLAIM),
        )
        scraper.add(
            "POST",
            "https://e2e.majorplay.net/api/play",
            make_response(200, REDEEM),
        )

        resolver = IdlixResolver(scraper=scraper, sleep=lambda _: None)
        result = resolver.resolve("https://z3.idlixku.com/series/test-series")

        self.assertEqual(result.season, 3)
        self.assertEqual(result.episode, 1)


class TestDownloaderIntegration(unittest.TestCase):
    def setUp(self):
        self.downloader = MajorPlayDownloader()

    def test_resolve_via_api_populates_downloader(self):
        self.downloader.resolver = Mock()
        self.downloader.resolver.resolve.return_value = ResolvedStream(
            title="Toy Story 5",
            config_url=REDEEM["url"],
            subtitles=[
                {
                    "url": "https://e2e.majorplay.net/v/z5/video-id/i18n/id/sub.vtt",
                    "name": "Indonesian",
                    "language": "id",
                }
            ],
            expires_at=REDEEM["expiresAt"],
        )

        result = self.downloader.resolve_via_api(
            "https://z3.idlixku.com/movie/toy-story-5-2026"
        )

        self.assertTrue(result)
        self.assertEqual(self.downloader.video_name, "Toy Story 5")
        self.assertEqual(self.downloader.config_url, REDEEM["url"])
        self.assertEqual(self.downloader.config_expires_at, REDEEM["expiresAt"])
        self.assertEqual(len(self.downloader.subtitles), 1)

    def test_resolve_via_api_turnstile_returns_false(self):
        self.downloader.resolver = Mock()
        self.downloader.resolver.resolve.side_effect = TurnstileRequired("blocked")

        result = self.downloader.resolve_via_api(
            "https://z3.idlixku.com/movie/toy-story-5-2026"
        )

        self.assertFalse(result)
        self.assertIsNone(self.downloader.config_url)

    def test_add_subtitle_deduplicates_by_base_url(self):
        self.assertTrue(
            self.downloader.add_subtitle(
                "https://e2e.majorplay.net/sub.vtt?t=old", "Indonesian", "id"
            )
        )
        self.assertFalse(
            self.downloader.add_subtitle(
                "https://e2e.majorplay.net/sub.vtt?t=new", "Indonesian", "id"
            )
        )
        self.assertEqual(len(self.downloader.subtitles), 1)


class TestSearch(unittest.TestCase):
    def test_search_returns_results_and_encodes_query(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/search",
            make_response(payload={
                "results": [
                    {
                        "id": "1",
                        "contentType": "tv_series",
                        "title": "The Pitt",
                        "slug": "the-pitt-2025",
                    }
                ]
            }),
        )
        resolver = IdlixResolver(scraper=scraper)

        results = resolver.search("the pitt")

        self.assertEqual(results[0]["slug"], "the-pitt-2025")
        self.assertIn("q=the%20pitt", scraper.get_calls[0][0])


HOMEPAGE_PAYLOAD = {
    "above": [
        {
            "type": "featured",
            "title": "Featured",
            "data": [
                {
                    "contentType": "movie",
                    "content": {
                        "title": "Avengers: Endgame",
                        "slug": "avengers-endgame-2019",
                        "releaseDate": "2019-04-26",
                        "voteAverage": "8.4",
                    },
                }
            ],
        },
        {
            "type": "trending",
            "title": "Trending Now",
            "data": [
                {
                    "title": "The Remarried Empress",
                    "slug": "the-remarried-empress-2026",
                    "contentType": "tv_series",
                    "firstAirDate": "2026-11-03",
                    "voteAverage": "9.00",
                }
            ],
        },
    ],
    "below": [
        {
            "type": "latest_episodes",
            "title": "Recently Added Episodes",
            "data": [{"contentType": "episode", "voteAverage": "0.00"}],
        },
        {
            "type": "network",
            "title": "Empty Section",
            "data": [],
        },
        {
            "type": "collection",
            "title": "Broken Item",
            "data": [{"contentType": "movie"}],  # no slug/title → dropped
        },
    ],
    "ads": [{"id": "ad"}],
    "promoModals": [],
}


class TestHomepage(unittest.TestCase):
    def test_homepage_fetches_endpoint(self):
        scraper = FakeScraper()
        scraper.add(
            "GET",
            "https://z3.idlixku.com/api/homepage",
            make_response(payload=HOMEPAGE_PAYLOAD),
        )
        resolver = IdlixResolver(scraper=scraper)

        payload = resolver.homepage()

        self.assertEqual(payload["above"][0]["type"], "featured")

    def test_sections_normalize_both_payload_shapes(self):
        sections = IdlixResolver.homepage_sections(HOMEPAGE_PAYLOAD)

        titles = [section["title"] for section in sections]
        self.assertEqual(titles, ["Featured", "Trending Now"])

        featured = sections[0]["items"][0]
        self.assertEqual(featured["title"], "Avengers: Endgame")
        self.assertEqual(featured["slug"], "avengers-endgame-2019")
        self.assertEqual(featured["releaseDate"], "2019-04-26")
        # contentType lives on the featured wrapper, not inside content.
        self.assertEqual(featured["contentType"], "movie")

        trending = sections[1]["items"][0]
        self.assertEqual(trending["title"], "The Remarried Empress")
        self.assertEqual(trending["contentType"], "tv_series")

    def test_sections_skip_empty_and_episode_sections(self):
        sections = IdlixResolver.homepage_sections(HOMEPAGE_PAYLOAD)

        titles = [section["title"] for section in sections]
        self.assertNotIn("Recently Added Episodes", titles)
        self.assertNotIn("Empty Section", titles)
        self.assertNotIn("Broken Item", titles)

    def test_sections_deduplicate_slugs(self):
        payload = {
            "above": [
                {
                    "type": "trending",
                    "title": "Trending",
                    "data": [
                        {"title": "Same", "slug": "same-2020", "contentType": "movie"},
                        {"title": "Same", "slug": "same-2020", "contentType": "movie"},
                    ],
                }
            ],
            "below": [],
        }
        sections = IdlixResolver.homepage_sections(payload)
        self.assertEqual(len(sections[0]["items"]), 1)

    def test_sections_accept_items_key_fallback(self):
        """An ``items`` key is accepted in case the API ever changes shape"""
        payload = {
            "above": [
                {
                    "type": "trending",
                    "title": "Trending",
                    "items": [
                        {"title": "Flat", "slug": "flat-2020", "contentType": "movie"}
                    ],
                }
            ],
            "below": [],
        }
        sections = IdlixResolver.homepage_sections(payload)
        self.assertEqual(sections[0]["items"][0]["slug"], "flat-2020")


class TestYearHelpers(unittest.TestCase):
    def test_year_from_slug(self):
        from idlixdownloader2.resolver import year_from_slug

        self.assertEqual(year_from_slug("berlin-2023"), 2023)
        self.assertIsNone(year_from_slug("no-year-here"))
        self.assertIsNone(year_from_slug(""))

    def test_year_from_date(self):
        from idlixdownloader2.resolver import year_from_date

        self.assertEqual(year_from_date("2023-08-15"), 2023)
        self.assertIsNone(year_from_date(None))
        self.assertIsNone(year_from_date("garbage"))


if __name__ == "__main__":
    unittest.main()
