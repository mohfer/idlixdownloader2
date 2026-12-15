#!/usr/bin/env python3
"""HTTP-only resolver for IDLIX / MajorPlay playback.

The IDLIX web player resolves a stream in four HTTP calls:

1. ``GET  /api/movies/{slug}`` (or ``/api/series/{slug}/season/{s}/episode/{e}``)
2. ``GET  /api/watch/play-info/{contentType}/{contentId}``
3. ``POST /api/watch/session/claim`` with ``{"gateToken": ...}``
4. ``POST {redeemUrl}`` with ``{"claim": ..., "mode": "browser"}``

Step 2 returns a short "gate" that unlocks after ~15 seconds (the pre-roll
ad).  Anonymous visitors get a Turnstile ``verification`` object on that gate
and are capped at 720p; a logged-in account (see ``auth.py``) is served 1080p
and skips the challenge.  An injected solver (see ``turnstile.py``) handles the
anonymous case; without one, :class:`TurnstileRequired` is raised.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urlparse


# The IDLIX domain rotates periodically (z -> z2 -> z3 ...). It is centralized
# here so a rotation is a one-line change. For an emergency override without
# editing code, set IDLIXDOWNLOADER_BASE_URL (full URL or bare host); the
# package ``__init__`` runs ``config.init()`` first so ``.env`` is honoured.
from .config import host as _env_host  # noqa: E402

_DEFAULT_IDLIX_HOST = "z4.idlixku.com"
IDLIX_HOST = _env_host() or _DEFAULT_IDLIX_HOST

API_BASE = f"https://{IDLIX_HOST}/api"
ORIGIN = f"https://{IDLIX_HOST}"

# The IDLIX edge accepts plain HTTP when a browser User-Agent is sent.
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_MOVIE_RE = r"/(?:watch/)?movies?/([^/?#]+)"
_SERIES_RE = r"/(?:watch/)?series/([^/?#]+)(?:/season/(\d+)/episode/(\d+))?"


class ResolveError(Exception):
    """Playback could not be resolved over HTTP."""


class TurnstileRequired(ResolveError):
    """The API asked for a Cloudflare Turnstile token we could not solve."""


class ContentNotFound(ResolveError):
    """The requested title or episode is not available."""


@dataclass
class ResolvedStream:
    """Everything needed to start downloading a resolved stream."""

    title: str
    config_url: str
    subtitles: list[dict[str, Any]] = field(default_factory=list)
    expires_at: int | None = None
    content_type: str = "movie"
    content_id: str = ""
    video_id: str | None = None
    max_height: int | None = None
    quality_ladder: list[int] = field(default_factory=list)
    page_url: str = ""
    season: int | None = None
    episode: int | None = None
    # Base title without the episode suffix ("Berlin", not
    # "Berlin S01E02 - ..."), used for the output folder name.
    base_title: str | None = None
    # Release year (from the API detail or the slug), used for output naming.
    year: int | None = None
    # The playback claim (with ``renewalToken``) so a long download can mint
    # a new config token without redoing the 15s gate or Turnstile solve.
    claim: dict[str, Any] = field(default_factory=dict)


def year_from_slug(slug: str) -> int | None:
    """Extract a trailing ``-YYYY`` year from an IDLIX slug."""
    match = re.search(r"-(\d{4})$", slug or "")
    return int(match.group(1)) if match else None


def year_from_date(value: Any) -> int | None:
    """Extract the year from an ISO date like ``2023-08-15``."""
    match = re.match(r"(\d{4})-", str(value or ""))
    return int(match.group(1)) if match else None


def _short(text: str, limit: int = 200) -> str:
    """Collapse whitespace and truncate an error body."""
    return " ".join((text or "").split())[:limit]


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class IdlixResolver:
    """Resolve an IDLIX page URL to a MajorPlay master playlist URL."""

    def __init__(
        self,
        scraper: Any = None,
        api_base: str = API_BASE,
        sleep: Callable[[float], None] = time.sleep,
        solve_turnstile: Callable[[dict[str, Any]], str | None] | None = None,
        on_wait: Callable[[float], None] | None = None,
    ):
        if scraper is None:
            import requests

            # A browser User-Agent is enough for the IDLIX edge; no TLS
            # impersonation or challenge cookies are needed.
            scraper = requests.Session()
            scraper.headers.update({"User-Agent": BROWSER_USER_AGENT})
        self.scraper = scraper
        # Returns a Turnstile token for the play-info ``verification`` dict,
        # or None when this platform cannot solve it.  Injected by the
        # downloader so this class stays free of the native dependency.
        self._solve_turnstile = solve_turnstile
        # Called once per second while the ad gate is still closed, with the
        # server-supplied number of seconds left.
        self._on_wait = on_wait
        self.api_base = api_base.rstrip("/")
        self._sleep = sleep
        self._headers = {
            "Accept": "application/json",
            "Origin": ORIGIN,
            "Referer": f"{ORIGIN}/",
        }

    # ------------------------------------------------------------------
    # URL parsing
    # ------------------------------------------------------------------
    @staticmethod
    def parse_page_url(page_url: str) -> dict[str, Any]:
        """Extract content type, slug, season, and episode from an IDLIX URL."""
        parsed = urlparse(page_url)
        path = parsed.path
        query = parse_qs(parsed.query)

        series_match = re.search(_SERIES_RE, path)
        if series_match:
            season = (
                int(series_match.group(2))
                if series_match.group(2)
                else _int_or_none(query.get("season", [None])[0])
            )
            episode = (
                int(series_match.group(3))
                if series_match.group(3)
                else _int_or_none(query.get("episode", [None])[0])
            )
            return {
                "kind": "series",
                "slug": unquote(series_match.group(1)),
                "season": season,
                "episode": episode,
            }

        movie_match = re.search(_MOVIE_RE, path)
        if movie_match:
            return {
                "kind": "movie",
                "slug": unquote(movie_match.group(1)),
                "season": None,
                "episode": None,
            }

        raise ResolveError(f"Unsupported IDLIX URL: {page_url}")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def resolve(
        self,
        page_url: str,
        season: int | None = None,
        episode: int | None = None,
        timeout: int = 30,
    ) -> ResolvedStream:
        """Resolve ``page_url`` to a master playlist without a browser."""
        parsed = self.parse_page_url(page_url)

        if parsed["kind"] == "movie":
            return self._resolve_movie(parsed["slug"], page_url, timeout)

        return self._resolve_series(
            parsed["slug"],
            season if season is not None else parsed["season"],
            episode if episode is not None else parsed["episode"],
            page_url,
            timeout,
        )

    # ------------------------------------------------------------------
    # Series browsing
    # ------------------------------------------------------------------
    def search(self, query: str, timeout: int = 30) -> list[dict[str, Any]]:
        """Search movies and series by title."""
        data = self._get_json(f"/search?q={quote(query)}", timeout)
        return data.get("results") or []

    def homepage(self, timeout: int = 30) -> dict[str, Any]:
        """Return the raw ``/api/homepage`` payload."""
        return self._get_json("/homepage", timeout)

    @staticmethod
    def _normalize_home_item(item: dict[str, Any]) -> dict[str, Any] | None:
        """Normalize one homepage item into the shared result shape."""
        if not isinstance(item, dict):
            return None
        slug = item.get("slug")
        title = item.get("title") or item.get("originalTitle")
        if not slug or not title:
            return None
        date = item.get("releaseDate") or item.get("firstAirDate")
        return {
            "title": title,
            "slug": slug,
            "contentType": item.get("contentType"),
            "releaseDate": date,
            "voteAverage": item.get("voteAverage"),
        }

    @classmethod
    def homepage_sections(cls, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Flatten ``/api/homepage`` into ``[{title, items}]`` sections.

        The API lists entries under ``data``: the featured carousel wraps
        each title as ``data[i].content`` (with ``contentType`` on the
        wrapper), while every other section lists titles flat.  An
        ``items`` key is accepted as a fallback shape.  Ads, promo modals,
        empty sections, and episode entries (they need their parent series
        for context) are dropped.
        """
        sections: list[dict[str, Any]] = []
        for group_key in ("above", "below"):
            for section in payload.get(group_key) or []:
                if not isinstance(section, dict):
                    continue
                if section.get("type") == "latest_episodes":
                    continue
                title = (section.get("title") or "").strip()
                if not title:
                    continue
                raw_entries = section.get("data") or section.get("items") or []
                if section.get("type") == "featured":
                    raw_items = []
                    for entry in raw_entries:
                        if not isinstance(entry, dict):
                            continue
                        content = entry.get("content")
                        if not isinstance(content, dict):
                            content = entry
                        merged = dict(content)
                        if entry.get("contentType"):
                            merged["contentType"] = entry["contentType"]
                        raw_items.append(merged)
                else:
                    raw_items = raw_entries
                items = []
                seen_slugs = set()
                for raw in raw_items:
                    normalized = cls._normalize_home_item(raw)
                    if normalized and normalized["slug"] not in seen_slugs:
                        seen_slugs.add(normalized["slug"])
                        items.append(normalized)
                if items:
                    sections.append({"title": title, "items": items})
        return sections

    def list_seasons(
        self, page_url: str, timeout: int = 30
    ) -> tuple[str, list[dict[str, Any]]]:
        """Return ``(series_title, seasons)`` for a series page URL."""
        parsed = self.parse_page_url(page_url)
        if parsed["kind"] != "series":
            raise ResolveError(f"Not a series URL: {page_url}")
        data = self._get_json(f"/series/{quote(parsed['slug'])}", timeout)
        return data.get("title") or parsed["slug"], data.get("seasons") or []

    def list_episodes(
        self, page_url: str, season: int, timeout: int = 30
    ) -> list[dict[str, Any]]:
        """Return the episode list for one season of a series page URL."""
        parsed = self.parse_page_url(page_url)
        if parsed["kind"] != "series":
            raise ResolveError(f"Not a series URL: {page_url}")
        data = self._get_json(
            f"/series/{quote(parsed['slug'])}/season/{season}", timeout
        )
        season_data = data.get("season") or {}
        return season_data.get("episodes") or []

    # ------------------------------------------------------------------
    # Content lookup
    # ------------------------------------------------------------------
    def _resolve_movie(self, slug: str, page_url: str, timeout: int) -> ResolvedStream:
        data = self._get_json(f"/movies/{quote(slug)}", timeout)
        content_id = data.get("id")
        if not content_id:
            raise ResolveError("Movie response has no id")
        if data.get("hasVideo") is False:
            raise ContentNotFound(f"No video available for movie: {slug}")

        play = self._open_play_session("movie", content_id, timeout)
        return self._build_result(
            title=data.get("title") or slug,
            claim=play,
            page_url=page_url,
            content_type="movie",
            content_id=content_id,
            timeout=timeout,
            base_title=data.get("title") or slug,
            year=year_from_date(data.get("releaseDate")) or year_from_slug(slug),
        )

    def _resolve_series(
        self,
        slug: str,
        season: int | None,
        episode: int | None,
        page_url: str,
        timeout: int,
    ) -> ResolvedStream:
        series = self._get_json(f"/series/{quote(slug)}", timeout)
        title = series.get("title") or slug

        if season is None:
            seasons = series.get("seasons") or []
            season = _int_or_none(seasons[0].get("seasonNumber")) if seasons else 1
            season = season or 1
        if episode is None:
            episode = 1

        detail = self._get_json(
            f"/series/{quote(slug)}/season/{season}/episode/{episode}", timeout
        )
        ep = detail.get("episode") or {}
        content_id = ep.get("id")
        if not content_id:
            raise ResolveError(f"Episode not found: {slug} S{season}E{episode}")
        if ep.get("hasVideo") is False:
            raise ContentNotFound(
                f"No video available for episode: {slug} S{season}E{episode}"
            )

        play = self._open_play_session("episode", content_id, timeout)
        label = f"{title} S{season:02d}E{episode:02d}"
        if ep.get("name"):
            label = f"{label} - {ep['name']}"

        return self._build_result(
            title=label,
            claim=play,
            page_url=page_url,
            content_type="episode",
            content_id=content_id,
            timeout=timeout,
            season=season,
            episode=episode,
            base_title=title,
            year=(
                year_from_date(series.get("releaseDate"))
                or year_from_date(series.get("firstAirDate"))
                or year_from_slug(slug)
            ),
        )

    # ------------------------------------------------------------------
    # Playback session
    # ------------------------------------------------------------------
    def _open_play_session(
        self, content_type: str, content_id: str, timeout: int
    ) -> dict[str, Any]:
        play = self._get_json(
            f"/watch/play-info/{content_type}/{quote(content_id)}", timeout
        )
        kind = play.get("kind")

        if kind == "pentos":
            return play
        if kind == "gate":
            return self._claim_until_pentos(play, timeout)

        raise ResolveError(f"Unexpected play-info response: {kind!r}")

    def _get_verification_token(self, payload: dict[str, Any]) -> str | None:
        """Solve the Turnstile challenge in ``payload`` when one is required."""
        verification = payload.get("verification")
        if not verification:
            return None
        if self._solve_turnstile is None:
            raise TurnstileRequired(
                "Playback verification (Cloudflare Turnstile) required, but "
                "no solver is available on this platform"
            )
        token = self._solve_turnstile(verification)
        if not token:
            raise TurnstileRequired(
                "Playback verification (Cloudflare Turnstile) required, but "
                "the solver returned no token"
            )
        return token

    def _claim_until_pentos(
        self, gate: dict[str, Any], timeout: int
    ) -> dict[str, Any]:
        """Wait for the ad gate, then exchange the gate token for a claim."""
        current = dict(gate)
        token: str | None = None
        token_at: float | None = None
        for _ in range(12):
            # Solve first, then wait only what is left of the gate: the solve
            # (~8s) runs inside the ~15s ad gate instead of after it.
            if current.get("verification") and token is None:
                # Mark before solving: the solve time counts against the gate.
                token_at = time.monotonic()
                token = self._get_verification_token(current)
            self._wait_for_unlock(current, since=token_at)
            # Only the wait right after a solve gets the credit; later retries
            # use the server's fresh remainingMs.
            token_at = None

            body: dict[str, Any] = {"gateToken": current.get("gateToken")}
            if token:
                body["verificationToken"] = token

            response = self.scraper.post(
                f"{self.api_base}/watch/session/claim",
                json=body,
                headers=self._headers,
                timeout=timeout,
            )
            if response.status_code != 200:
                raise ResolveError(
                    f"Session claim failed: HTTP {response.status_code} "
                    f"{_short(response.text)}"
                )

            try:
                claim = response.json()
            except ValueError as exc:
                raise ResolveError("Session claim returned non-JSON") from exc

            if claim.get("kind") == "pentos":
                return claim
            if claim.get("kind") not in ("gate", "pending"):
                raise ResolveError(
                    f"Unexpected session claim response: {claim.get('kind')!r}"
                )
            current = {**current, **claim}
            if claim.get("verification"):
                # Claim re-issued the challenge; solve it again for the retry.
                token_at = time.monotonic()
                token = self._get_verification_token(claim)

        raise ResolveError("Playback session did not unlock after 12 attempts")

    def _wait_for_unlock(
        self, gate: dict[str, Any], since: float | None = None
    ) -> None:
        """Sleep until the server-side ad gate opens.

        ``since`` is a ``time.monotonic()`` mark set before a Turnstile solve;
        the time already spent solving is subtracted from the remaining wait.
        """
        unlock_at = gate.get("unlockAt")
        server_now = gate.get("serverNow")
        if isinstance(unlock_at, (int, float)) and isinstance(server_now, (int, float)):
            wait = (unlock_at - server_now) / 1000.0
        else:
            remaining = gate.get("remainingMs")
            wait = remaining / 1000.0 if isinstance(remaining, (int, float)) else 0

        if since is not None:
            wait -= time.monotonic() - since

        if wait <= 0:
            return

        # Cap each wait so a bogus value cannot hang the process forever.
        wait = min(wait + 0.25, 16.0)
        # Countdown comes from the server's own unlockAt/serverNow pair.
        if self._on_wait is None:
            self._sleep(wait)
            return
        while wait > 0:
            self._on_wait(wait)
            tick = min(1.0, wait)
            self._sleep(tick)
            wait -= tick

    def _redeem(self, claim: dict[str, Any], timeout: int) -> dict[str, Any]:
        """Exchange a playback claim for the actual master playlist URL."""
        redeem_url = claim.get("redeemUrl")
        if not redeem_url:
            raise ResolveError("Claim response has no redeemUrl")
        # The API may return a relative path (e.g. "/watch/session/redeem");
        # join it onto the API base the same way the claim endpoint is built.
        if isinstance(redeem_url, str) and redeem_url.startswith("/"):
            redeem_url = f"{self.api_base}{redeem_url}"

        response = self.scraper.post(
            redeem_url,
            json={"claim": claim.get("claim"), "mode": "browser"},
            headers=self._headers,
            timeout=timeout,
        )
        if response.status_code != 200:
            raise ResolveError(
                f"Redeem failed: HTTP {response.status_code} {_short(response.text)}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ResolveError("Redeem returned non-JSON") from exc

        if not data.get("url"):
            raise ResolveError("Redeem response has no master playlist URL")
        return data

    def refresh_claim(self, claim: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
        """Mint a fresh playback claim from ``claim["renewalToken"]``.

        The player uses this when a claim expires: no ad gate, no Turnstile.
        The resumed claim is valid for hours again, so the next redeem gets a
        new 60-minute config token.
        """
        renewal_token = (claim or {}).get("renewalToken")
        if not renewal_token:
            raise ResolveError("Playback claim has no renewalToken")

        response = self.scraper.post(
            f"{self.api_base}/watch/session/refresh-claim",
            json={"renewalToken": renewal_token},
            headers=self._headers,
            timeout=timeout,
        )
        if response.status_code != 200:
            raise ResolveError(
                f"Claim refresh failed: HTTP {response.status_code} "
                f"{_short(response.text)}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ResolveError("Claim refresh returned non-JSON") from exc

        if data.get("kind") != "pentos" or not data.get("claim"):
            raise ResolveError("Claim refresh returned an invalid session")
        return data

    def redeem(self, claim: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
        """Redeem an existing claim for a fresh ``url``/``expiresAt``."""
        return self._redeem(claim, timeout)

    def _build_result(
        self,
        title: str,
        claim: dict[str, Any],
        page_url: str,
        content_type: str,
        content_id: str,
        timeout: int,
        season: int | None = None,
        episode: int | None = None,
        base_title: str | None = None,
        year: int | None = None,
    ) -> ResolvedStream:
        redeem = self._redeem(claim, timeout)

        subtitles: list[dict[str, Any]] = []
        for sub in redeem.get("subtitles") or []:
            path = sub.get("path") or sub.get("url")
            if not path:
                continue
            subtitles.append(
                {
                    "url": path,
                    "name": sub.get("label") or sub.get("name") or "Subtitle",
                    "language": sub.get("lang") or sub.get("language"),
                }
            )

        quality_ladder = [
            int(item)
            for item in (claim.get("qualityLadder") or [])
            if isinstance(item, (int, float)) and int(item) > 0
        ]

        return ResolvedStream(
            title=title,
            config_url=redeem["url"],
            subtitles=subtitles,
            expires_at=redeem.get("expiresAt"),
            content_type=content_type,
            content_id=content_id,
            video_id=redeem.get("videoId") or claim.get("videoId"),
            max_height=claim.get("maxHeight"),
            quality_ladder=quality_ladder,
            page_url=page_url,
            season=season,
            episode=episode,
            base_title=base_title,
            year=year,
            claim=claim,
        )

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------
    def _get_json(self, path_or_url: str, timeout: int) -> dict[str, Any]:
        url = (
            path_or_url
            if path_or_url.startswith("http")
            else f"{self.api_base}{path_or_url}"
        )
        response = self.scraper.get(url, headers=self._headers, timeout=timeout)

        if response.status_code == 404:
            raise ContentNotFound(f"Not found: {url}")
        if response.status_code != 200:
            raise ResolveError(
                f"GET {url} failed: HTTP {response.status_code} "
                f"{_short(response.text)}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ResolveError(f"GET {url} returned non-JSON") from exc

        if not isinstance(data, dict):
            raise ResolveError(f"GET {url} returned an unexpected payload")
        return data
