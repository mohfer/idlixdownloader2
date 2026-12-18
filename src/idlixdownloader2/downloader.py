#!/usr/bin/env python3
"""
MajorPlay Video Downloader
Downloads videos from IDLIX
"""

import os
import sys
import re
import time
import json
import argparse
import subprocess
import requests
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock, Event

from . import auth
from . import config
from . import tui
from . import turnstile
from .resolver import (
    BROWSER_USER_AGENT,
    IDLIX_HOST,
    IdlixResolver,
    TurnstileRequired,
    year_from_slug,
)

# IDLIX currently ships English and Indonesian subtitle tracks only.
# The URL path (/i18n/<code>/) is the most reliable source; API labels come next.
LANGUAGE_MAP = {
    'en': ('eng', 'English'),
    'eng': ('eng', 'English'),
    'english': ('eng', 'English'),
    'id': ('ind', 'Indonesian'),
    'ind': ('ind', 'Indonesian'),
    'in': ('ind', 'Indonesian'),
    'indonesian': ('ind', 'Indonesian'),
    'bahasa indonesia': ('ind', 'Indonesian'),
}


class DownloadCancelled(Exception):
    """The user requested cancellation of the running download."""


# ---------------------------------------------------------------------------
# Video quality tiers
# ---------------------------------------------------------------------------
# The player exposes 480/720/1080, but the streams behind them carry whatever
# the release had (360p, 534p, 800p, 1038p...), so real heights are bucketed.
# Bandwidth varies per title (an old 1080p can report the same BANDWIDTH as a
# 720p), so it is only a last-resort label when the master names no height.
def tier_of_height(height):
    """Bucket a real pixel height into a player tier."""
    if not height:
        return None
    if height < 600:
        return 480
    if height < 900:
        return 720
    return 1080


def tier_from_bandwidth(bandwidth):
    """Last-resort tier when the master has neither RESOLUTION nor NAME."""
    if bandwidth >= 4_000_000:
        return 1080
    return 720 if bandwidth >= 1_200_000 else 480


def parse_variants(master_playlist):
    """Parse ``#EXT-X-STREAM-INF`` entries into ``{tier, bandwidth, url}``."""
    variants = []
    pending = None
    for raw in master_playlist.splitlines():
        line = raw.strip()
        if line.startswith('#EXT-X-STREAM-INF'):
            match = re.search(r'RESOLUTION=\d+x(\d+)', line)
            height = int(match.group(1)) if match else None
            if height is None:
                match = re.search(r'NAME="(\d{3,4})p"', line)
                height = int(match.group(1)) if match else None
            match = re.search(r'BANDWIDTH=(\d+)', line)
            bandwidth = int(match.group(1)) if match else 0
            tier = tier_of_height(height) or tier_from_bandwidth(bandwidth)
            pending = {
                'height': height,
                'bandwidth': bandwidth,
                'tier': tier,
                'label': f'{tier}p',
            }
            variants.append(pending)
        elif line and not line.startswith('#') and pending is not None:
            pending['url'] = line
            pending = None
    return variants


def pick_variant(variants, target):
    """Exact tier when available, else the nearest tier (ties go higher)."""
    return min(
        variants,
        key=lambda v: (abs(v['tier'] - target), -v['tier'], -v['bandwidth']),
    )


# ---------------------------------------------------------------------------
# Saved preferences (quality / subtitle defaults between sessions)
# ---------------------------------------------------------------------------
def preferences_path() -> Path:
    """Location of the cross-session preferences file."""
    override = os.environ.get("IDLIXDOWNLOADER_CONFIG_DIR")
    if override:
        return Path(override) / "preferences.json"
    return Path.home() / ".config" / "idlixdownloader2" / "preferences.json"


def load_preferences() -> dict:
    try:
        with open(preferences_path(), 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_preferences(**fields):
    """Merge fields into the preferences file (best effort)."""
    try:
        prefs = load_preferences()
        prefs.update(fields)
        path = preferences_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(prefs, f, indent=2, ensure_ascii=False)
    except (OSError, ValueError):
        pass


class MajorPlayDownloader:
    def __init__(self):
        config.init()
        self.scraper = requests.Session()
        self.scraper.headers.update({'User-Agent': BROWSER_USER_AGENT})
        self.resolver = IdlixResolver(
            self.scraper,
            solve_turnstile=self._solve_turnstile,
            on_wait=self._gate_wait,
        )
        self._login_attempted = False
        self.account_quality = None
        self.base_url = f"https://{IDLIX_HOST}/"
        self.video_name = None
        self.config_url = None
        self.config_expires_at = None
        self.playback_claim = None
        self._renew_lock = Lock()
        self._last_renew_at = 0.0
        self.page_url = None
        self.subtitles = []  # List of subtitle URLs
        self.batch_mode = False
        self.preferred_quality = None
        self.preferred_subtitle_language = None
        self.ui = tui.ConsoleUI()
        # Structured title metadata for output naming
        self.title = None
        self.year = None
        # Cancellation support (checked inside segment downloads)
        self.cancel_requested = Event()
        self.cancelled = False

    # ------------------------------------------------------------------
    # Structured logging
    # ------------------------------------------------------------------
    def _log(self, message, level='info'):
        """Emit a structured log event to the active UI."""
        self.ui.log_event(level, message)

    def request_cancel(self):
        """Ask the running download to stop at the next safe point."""
        self.cancel_requested.set()

    def _solve_turnstile(self, verification):
        """Solve the playback Turnstile challenge (Linux x86_64 only)."""
        self._log("Solving playback verification...", "step")
        return turnstile.solve(verification)

    def _gate_wait(self, seconds):
        """Show the server-side ad-gate countdown in the info panel."""
        self.ui.set_info(
            status=f"Waiting for playback gate: {int(seconds + 0.5)}s"
        )

    def _ensure_login(self):
        """Keep the IDLIX session alive (access token lives 15 minutes).

        Renewed on every episode: a long series run would otherwise hit 401
        "Invalid token" on play-info partway through the batch.  A logged-in
        account is served 1080p and skips the Turnstile gate; without
        credentials the downloader stays anonymous (720p + solver).
        """
        if auth.refresh_session(self.scraper):
            return True
        if self._login_attempted:
            return True  # already logged in; the refresh cookie is what expired
        self._login_attempted = True
        identifier = config.get("IDLIX_IDENTIFIER")
        password = config.get("IDLIX_PASSWORD")
        if not identifier or not password:
            return False
        ok, user, error = auth.login_cached(self.scraper, identifier, password)
        if not ok:
            self._log(
                f"IDLIX login failed ({error}); continuing anonymously (720p)",
                "warn",
            )
            return False
        self.account_quality = ((user or {}).get('plan') or {}).get('quality')
        name = (user or {}).get('displayName') or (user or {}).get('username')
        quality = self.account_quality or 'unknown quality'
        self._log(f"Logged in as {name or identifier} ({quality})", "ok")
        return True

    @staticmethod
    def sanitize_filename(name):
        """Remove characters that are unsafe in a filename."""
        for char in ['/', '\\', ':', '*', '?', '"', '<', '>', '|']:
            name = name.replace(char, '-')
        return name.strip()

    # ------------------------------------------------------------------
    # Output layout
    # ------------------------------------------------------------------
    @staticmethod
    def output_root(is_series):
        """Base dir for this kind of download (``output`` by default).

        ``IDLIXDOWNLOADER_SERIES_DIR`` / ``IDLIXDOWNLOADER_MOVIE_DIR`` take
        over (e.g. ``/opt/data/TV Series``, ``/opt/data/Movie``); real env
        vars win over ``.env`` and ``~`` expands.
        """
        config.init()
        key = (
            "IDLIXDOWNLOADER_SERIES_DIR" if is_series
            else "IDLIXDOWNLOADER_MOVIE_DIR"
        )
        return os.path.expanduser(config.get(key, "output")).rstrip("/\\")

    @staticmethod
    def output_paths(title, year, season=None, episode=None):
        """Compute the output layout for one download.

        Movies  -> ``<movie_dir>/<Title> (<year>).mkv`` (flat, no folder;
        resume state/segments sit in sibling ``.state/``/``.segments/``)
        Series  -> ``<series_dir>/<Title> (<year>)/Season <SS>/<Title> - s<S>e<E>.mkv``
        Without a known year the parenthesised part is omitted.
        """
        safe = MajorPlayDownloader.sanitize_filename(title or 'video')
        folder_name = f"{safe} ({year})" if year else safe
        if season is not None and episode is not None:
            tag = f"s{season:02d}e{episode:02d}"
            folder = f"{MajorPlayDownloader.output_root(True)}/{folder_name}"
            season_dir = f"{folder}/Season {season:02d}"
            return {
                'folder': folder,
                'season_dir': season_dir,
                'output': f"{season_dir}/{safe} - {tag}.mkv",
                'segments_dir': f"{season_dir}/.segments/{tag}",
                'state_file': f"{season_dir}/.state/{tag}.json",
                'display': f"{safe} - {tag}",
            }
        movie_dir = MajorPlayDownloader.output_root(False)
        return {
            'folder': movie_dir,
            'season_dir': None,
            'output': f"{movie_dir}/{folder_name}.mkv",
            'segments_dir': f"{movie_dir}/.segments/{folder_name}",
            'state_file': f"{movie_dir}/.state/{folder_name}.json",
            'display': safe,
        }

    def is_episode_downloaded(self, title, year, season, episode):
        """True when the finished MKV for this episode already exists."""
        paths = self.output_paths(title, year, season, episode)
        return os.path.exists(paths['output'])

    def find_legacy_state(self, title, season=None, episode=None):
        """Locate state from the pre-2026 flat layout, if any.

        Returns ``(legacy_dir_name, metadata)`` or ``None``.
        """
        safe = self.sanitize_filename(title or '')
        if not safe or not os.path.isdir('output'):
            return None
        if season is not None and episode is not None:
            prefix = f"{safe} S{season:02d}E{episode:02d}"
            for name in os.listdir('output'):
                if not name.startswith(prefix):
                    continue
                state_file = f"output/{name}/download_state.json"
                if os.path.exists(state_file):
                    try:
                        with open(state_file, 'r', encoding='utf-8') as f:
                            return name, json.load(f)
                    except (OSError, ValueError):
                        return None
            return None
        # Pre-flat movies: Output lived under ``output/<Title> (<year>)/``
        # (and the oldest flat layout under ``output/<Title>/``).  The year
        # is unknown here, so probe both.
        for name in (safe,):
            candidates = [name]
            if os.path.isdir('output'):
                prefix = f"{safe} ("
                candidates += [
                    entry for entry in sorted(os.listdir('output'))
                    if entry.startswith(prefix)
                ]
            for candidate in candidates:
                state_file = f"output/{candidate}/download_state.json"
                if os.path.exists(state_file):
                    try:
                        with open(state_file, 'r', encoding='utf-8') as f:
                            return candidate, json.load(f)
                    except (OSError, ValueError):
                        return None
        return None

    def cleanup_completed(self, paths):
        """Remove resume artifacts after a successful download.

        Deletes the state file and the per-episode segment directory.  The
        shared ``.state``/``.segments`` parent folders are removed only when
        they are empty, so other episodes in the same season keep theirs.
        A failed or cancelled download never calls this: its state stays so
        the download can be resumed.
        """
        state_file = paths.get('state_file')
        if state_file and os.path.exists(state_file):
            try:
                os.remove(state_file)
            except OSError as exc:
                self._log(f"Failed to remove state file: {exc}", "debug")

        segments_dir = paths.get('segments_dir')
        if segments_dir and os.path.isdir(segments_dir):
            import shutil

            shutil.rmtree(segments_dir, ignore_errors=True)

        parents = [
            os.path.dirname(state_file) if state_file else None,
            os.path.dirname(segments_dir) if segments_dir else None,
        ]
        for directory in parents:
            if not directory:
                continue
            if os.path.basename(directory) not in ('.state', '.segments'):
                continue
            try:
                os.rmdir(directory)  # only succeeds when empty
            except OSError:
                pass
        self._log("Resume state and segments removed", "debug")

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------
    def _http_get(self, url, timeout=30, retries=3, headers=None):
        """GET with retries for transient CDN resets and 5xx responses."""
        request_headers = {
            'Referer': f'https://{IDLIX_HOST}/',
            'Origin': f'https://{IDLIX_HOST}',
            'Accept': '*/*',
        }
        if headers:
            request_headers.update(headers)

        last_error = None
        for attempt in range(retries):
            if self.cancel_requested.is_set():
                raise DownloadCancelled()
            try:
                response = self.scraper.get(
                    url, timeout=timeout, headers=request_headers
                )
                if (
                    response.status_code in (429, 500, 502, 503, 504)
                    and attempt < retries - 1
                ):
                    time.sleep(1 * (attempt + 1))
                    continue
                return response
            except DownloadCancelled:
                raise
            except Exception as e:
                last_error = e
                if attempt < retries - 1:
                    time.sleep(1 * (attempt + 1))
                    continue
                raise
        raise last_error

    def add_subtitle(self, url, name=None, language=None):
        """Add a subtitle, deduplicating by URL without the JWT query."""
        if not url:
            return False
        base = url.split('?', 1)[0]
        if any(s.get('url', '').split('?', 1)[0] == base for s in self.subtitles):
            return False
        if not name:
            filename = base.rsplit('/', 1)[-1]
            name = filename.rsplit('.', 1)[0] if '.' in filename else filename
        self.subtitles.append({'url': url, 'name': name, 'language': language})
        return True

    # ------------------------------------------------------------------
    # Steps
    # ------------------------------------------------------------------
    def get_video_info(self, url):
        """Extract video metadata from page"""
        self._log("[1/6] Fetching video page...", "step")

        response = self._http_get(url)
        if response.status_code != 200:
            raise Exception(f"Failed to fetch page: {response.status_code}")

        # Extract title
        match = re.search(r'<meta itemprop="name" content="([^"]+)"', response.text)
        if match:
            self.video_name = self.sanitize_filename(match.group(1))
        else:
            # Fallback: use URL slug
            self.video_name = url.rstrip('/').split('/')[-1].split('?', 1)[0]

        self._log(f"Video: {self.video_name}")
        return True

    def get_config_playlist(self):
        """Get config (master playlist)"""
        self._log("[3/6] Fetching MajorPlay config...", "step")

        # For now, we need to provide the config URL
        # In a full implementation, this would be extracted from player JavaScript
        if not self.config_url:
            self._log("Config URL required. Example:", "warn")
            self._log(
                "https://e2e.majorplay.net/v/z5/VIDEO_ID/config-XXXXX.json?t=JWT_TOKEN",
                "info",
            )
            return False

        response = self._http_get(self.config_url)
        if response.status_code != 200:
            raise Exception(f"Failed to get config: {response.status_code}")

        # Extract JWT token early for subtitle/playlist URLs
        jwt_token = ''
        if '?' in self.config_url:
            jwt_token = '?' + self.config_url.split('?', 1)[1]

        # Parse M3U8 master playlist
        master_playlist = response.text

        # Variants carry a tier (480/720/1080), never a bitrate as identity.
        variants = parse_variants(master_playlist)

        # Extract audio
        audio_url = None
        for line in master_playlist.split('\n'):
            if 'TYPE=AUDIO' in line:
                match = re.search(r'URI="([^"]+)"', line)
                if match:
                    audio_url = match.group(1)

        # Extract subtitles from master playlist with language info
        playlist_subs_found = 0
        for line in master_playlist.split('\n'):
            if 'TYPE=SUBTITLES' in line:
                # Parse subtitle metadata: NAME, LANGUAGE, URI
                name_match = re.search(r'NAME="([^"]+)"', line)
                lang_match = re.search(r'LANGUAGE="([^"]+)"', line)
                uri_match = re.search(r'URI="([^"]+)"', line)

                if uri_match:
                    # Build subtitle URL with JWT token
                    sub_url = uri_match.group(1)
                    if not sub_url.startswith('http'):
                        base = self.config_url.rsplit('?', 1)[0].rsplit('/', 1)[0]
                        sub_url = urljoin(base + '/', sub_url) + jwt_token

                    # Deduplicate by base URL so API and playlist subtitles
                    # do not show up twice with different tokens.
                    if self.add_subtitle(
                        sub_url,
                        name_match.group(1) if name_match else None,
                        lang_match.group(1) if lang_match else None,
                    ):
                        playlist_subs_found += 1

        if playlist_subs_found > 0:
            self._log(f"{playlist_subs_found} subtitles in master playlist", "ok")

        if not variants:
            raise Exception("No video variants found in config")

        labels = [v['label'] for v in variants]

        # Resume: match the saved tier, still valid on a different bitrate.
        selected = None
        if getattr(self, 'resume_mode', False):
            target = getattr(self, 'saved_quality', None)
            if target:
                selected = pick_variant(variants, target)
                self._log(f"Using saved quality: {selected['label']}", "ok")
            else:
                self._log("Saved quality not available, choose manually", "warn")

        # Batch downloads reuse the first episode's tier without prompting.
        if selected is None and getattr(self, 'preferred_quality', None):
            selected = pick_variant(variants, self.preferred_quality)
            self._log(f"Using previous quality: {selected['label']}", "ok")

        # Prompt user to select quality if not resuming
        if selected is None:
            stored = load_preferences().get('quality')
            default_idx = variants.index(
                pick_variant(variants, stored if isinstance(stored, int) else 1080)
            )
            index = self.ui.select_quality(labels, default=default_idx)
            if index is None:
                self._log("Cancelled.", "warn")
                return False
            selected = variants[index]
            self._log(
                f"Quality selected: {selected['label']} "
                f"({selected['bandwidth'] // 1000} kbps)",
                "ok",
            )

        # The tier is the resume/preference key; bitrate only breaks ties.
        self.variants = variants
        self.selected_quality = selected['tier']
        self.selected_resolution = selected['height']
        self.selected_bandwidth = selected['bandwidth']
        self.selected_audio_url = audio_url
        self.selected_quality_label = selected['label']
        if self.batch_mode:
            self.preferred_quality = self.selected_quality

        # Construct base without query
        base = self.config_url.rsplit('?', 1)[0].rsplit('/', 1)[0]

        # Build URLs with JWT token (already extracted earlier)
        self.video_playlist_url = urljoin(base + '/', selected['url']) + jwt_token
        self.audio_playlist_url = urljoin(base + '/', audio_url) + jwt_token if audio_url else None

        return True

    def download_segments(self, playlist_url, output_prefix, label='Video'):
        """Download all segments from fMP4 playlist (parallel + 1 retry pass)."""
        if self.cancel_requested.is_set():
            raise DownloadCancelled()

        # Fetch playlist
        response = self._http_get(playlist_url)
        if response.status_code != 200:
            raise Exception(f"Failed to fetch playlist: {response.status_code}")

        segments, init_url = self._parse_media_playlist(response.text, playlist_url)

        if not segments:
            raise Exception("No segments found in playlist")

        self._log(f"Found {len(segments)} segments")

        # Download init segment (required for fMP4)
        init_data = None
        if init_url:
            init_response = self._http_get(init_url)
            if init_response.status_code == 200:
                init_data = init_response.content
            else:
                raise Exception(
                    f"Failed to download init segment: HTTP {init_response.status_code}"
                )

        # Parallel download function with retry
        def download_segment(i, seg_url, retries=3):
            seg_file = f"{output_prefix}_seg{i:04d}.m4s"

            # Continue download: skip if segment already exists with content
            if os.path.exists(seg_file) and os.path.getsize(seg_file) > 0:
                return seg_file

            for attempt in range(retries):
                if self.cancel_requested.is_set():
                    raise DownloadCancelled()
                try:
                    seg_response = self._http_get(seg_url, timeout=30, retries=1)
                    if seg_response.status_code != 200:
                        # A 401/403 means the config JWT expired mid-download.
                        if attempt == 0 and self._renew_playback():
                            fresh = self._refreshed_urls(label)
                            if fresh:
                                segments[:], init_url = fresh[0], fresh[1]
                                seg_url = segments[i - 1]
                                if init_data is None and init_url:
                                    new_init = self._http_get(init_url)
                                    if new_init.status_code == 200:
                                        init_data = new_init.content
                        if seg_response.status_code == 401:
                            self._log(f"Segment {i} got 401 Unauthorized", "debug")
                            self._log(f"URL: {seg_url[:100]}", "debug")
                        if attempt == retries - 1:
                            raise Exception(f"Failed segment {i}: {seg_response.status_code}")
                        time.sleep(1 * (attempt + 1))
                        continue

                    # Download fragment as-is (don't prepend init here)
                    with open(seg_file, 'wb') as f:
                        f.write(seg_response.content)
                    return seg_file

                except DownloadCancelled:
                    raise
                except Exception as e:
                    if attempt == retries - 1:
                        raise Exception(f"Segment {i} failed after {retries} retries: {e}")
                    time.sleep(2 * (attempt + 1))

            raise Exception(f"Segment {i} failed")

        segment_files = [None] * len(segments)
        completed = 0
        progress_lock = Lock()

        progress = self.ui.start_progress(label, len(segments), stage=label.lower())

        # Manually manage executor for proper Ctrl+C handling
        executor = ThreadPoolExecutor(max_workers=5)
        try:
            futures = {executor.submit(download_segment, i, url): i
                      for i, url in enumerate(segments, 1)}

            for future in as_completed(futures):
                i = futures[future]
                try:
                    segment_files[i-1] = future.result()
                    with progress_lock:
                        completed += 1
                        progress.advance()
                except DownloadCancelled:
                    raise
                except Exception as e:
                    self._log(f"Segment {i} failed: {e}", "warn")
                    completed += 1
                    progress.advance()

            # One extra retry pass over failed segments (existing files are
            # skipped inside download_segment, so successes are not redone).
            # They were already counted in the progress bar during the first
            # pass, so no further advance() here.
            failed = [i for i, f in enumerate(segment_files, 1) if f is None]
            if failed:
                self._log(f"Retrying {len(failed)} failed segments...", "warn")
                for i in failed:
                    if self.cancel_requested.is_set():
                        raise DownloadCancelled()
                    try:
                        segment_files[i-1] = download_segment(
                            i, segments[i-1], retries=1
                        )
                    except DownloadCancelled:
                        raise
                    except Exception as e:
                        self._log(f"Segment {i} still failed: {e}", "warn")

            still_failed = [i for i, f in enumerate(segment_files, 1) if f is None]
            if still_failed:
                raise Exception(
                    f"{len(still_failed)} segments failed after retry: "
                    f"{still_failed}"
                )
        except DownloadCancelled:
            self._log("Download cancelled.", "warn")
            self._log(f"Progress: {completed}/{len(segments)} segments done")
            self._log("Re-run to resume the already downloaded segments.")
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        except KeyboardInterrupt:
            self._log("Download cancelled by user (Ctrl+C)", "warn")
            self._log(f"Progress: {completed}/{len(segments)} segments done")
            self._log("Re-run to resume the already downloaded segments.")
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            # Normal shutdown for non-interrupted case
            if not executor._shutdown:
                executor.shutdown(wait=True)
            progress.close()

        self._log(f"{completed}/{len(segments)} {label.lower()} segments done", "ok")
        return {'segments': segment_files, 'init_data': init_data}

    @staticmethod
    def _parse_media_playlist(text, playlist_url):
        """Return ``(segment_urls, init_url)``, each carrying the JWT token."""
        jwt_token = ''
        if '?' in playlist_url:
            jwt_token = '?' + playlist_url.split('?', 1)[1]

        def resolve(url):
            if url.startswith('http'):
                return url if '?' in url else url + jwt_token
            base = playlist_url.rsplit('/', 1)[0].rsplit('?', 1)[0]
            return urljoin(base + '/', url) + jwt_token

        init_url = None
        segments = []
        for raw in text.split('\n'):
            line = raw.strip()
            if line.startswith('#EXT-X-MAP:'):
                match = re.search(r'URI="([^"]+)"', line)
                if match:
                    init_url = resolve(match.group(1))
            elif line and not line.startswith('#'):
                segments.append(resolve(line))
        return segments, init_url

    def _refreshed_urls(self, label):
        """Re-list the current playlist with the renewed config token."""
        playlist_url = (
            self.video_playlist_url if label == 'Video' else self.audio_playlist_url
        )
        response = self._http_get(playlist_url)
        if response.status_code != 200:
            return None
        return self._parse_media_playlist(response.text, playlist_url)

    def _renew_playback(self):
        """Mint a fresh config token without redoing the ad gate.

        Uses the renewal token from the playback claim; falls back to a full
        re-resolve when the claim itself is too old.  Concurrent workers that
        already saw a renewal within the last minute skip it and reuse the
        fresh URLs; a very long episode can still renew again later.
        """
        with self._renew_lock:
            if time.monotonic() - self._last_renew_at < 60:
                return False
            self._last_renew_at = time.monotonic()

            self._log("Playback token expired, refreshing session...", "step")
            try:
                self._ensure_login()
                try:
                    claim = self.resolver.refresh_claim(self.playback_claim)
                except Exception as exc:
                    self._log(
                        f"Claim refresh failed ({exc}); re-resolving playback", "warn"
                    )
                    if not self.resolve_via_api(self.page_url):
                        return False
                    claim = self.playback_claim
                redeem = self.resolver.redeem(claim)
            except Exception as exc:
                self._log(f"Playback token refresh failed: {exc}", "error")
                return False

            self.playback_claim = claim
            self.config_url = redeem['url']
            self.config_expires_at = redeem.get('expiresAt')
            self._rebuild_playback_urls()
            return True

    def _rebuild_playback_urls(self):
        """Point the video/audio playlists at the renewed config URL."""
        response = self._http_get(self.config_url)
        if response.status_code != 200:
            raise Exception(f"Failed to get config: {response.status_code}")
        jwt_token = '?' + self.config_url.split('?', 1)[1] if '?' in self.config_url else ''
        base = self.config_url.rsplit('?', 1)[0].rsplit('/', 1)[0]
        variant = pick_variant(self.variants, self.selected_quality)
        self.video_playlist_url = urljoin(base + '/', variant['url']) + jwt_token
        self.audio_playlist_url = (
            urljoin(base + '/', self.selected_audio_url) + jwt_token
            if self.selected_audio_url
            else None
        )

    @staticmethod
    def build_mux_command(video_complete, output_file, audio_complete=None,
                          subtitle_file=None, subtitle_language=None,
                          subtitle_language_name=None):
        """Build the FFmpeg command, tagging subtitles with their real language."""
        cmd = ['ffmpeg', '-i', video_complete]

        if audio_complete:
            cmd.extend(['-i', audio_complete])

        if subtitle_file:
            cmd.extend(['-i', subtitle_file])
            cmd.extend(['-c:v', 'copy', '-c:a', 'copy', '-c:s', 'srt'])
            cmd.extend([
                '-metadata:s:s:0',
                f'language={subtitle_language or "und"}',
            ])
            if subtitle_language_name:
                cmd.extend([
                    '-metadata:s:s:0',
                    f'title={subtitle_language_name}',
                ])
            output_file = output_file.replace('.mp4', '.mkv')
        else:
            cmd.extend(['-c', 'copy'])

        cmd.append(output_file)
        return cmd

    def download_with_ffmpeg(self, output_file, subtitle_url=None, segments_dir=None,
                             subtitle_language=None, subtitle_language_name=None):
        """Download segments then binary concat fMP4 fragments"""
        self._log("[5/6] Downloading video...", "step")

        if not self.video_playlist_url:
            raise Exception("No video playlist URL")

        # Use segments_dir for intermediate files if provided, otherwise use output_file directory
        if segments_dir:
            base_name = os.path.splitext(os.path.basename(output_file))[0]
            segments_prefix = f"{segments_dir}/{base_name}"
        else:
            segments_prefix = output_file

        try:
            # Download video segments
            video_data = self.download_segments(
                self.video_playlist_url, f"{segments_prefix}_video", label="Video"
            )
            video_segments = video_data['segments']
            video_init = video_data['init_data']

            # Download audio segments if separate
            audio_segments = None
            audio_init = None
            if self.audio_playlist_url:
                audio_data = self.download_segments(
                    self.audio_playlist_url, f"{segments_prefix}_audio", label="Audio"
                )
                audio_segments = audio_data['segments']
                audio_init = audio_data['init_data']

            # Download subtitle (keep next to the output file, not in segments)
            subtitle_file = None
            if subtitle_url:
                self._log("Downloading subtitle...", "info")
                # Strip extension from output_file to avoid .mkv.vtt
                subtitle_file = f"{os.path.splitext(output_file)[0]}.vtt"
                sub_response = self._http_get(subtitle_url)
                if sub_response.status_code == 200:
                    with open(subtitle_file, 'wb') as f:
                        f.write(sub_response.content)

            # Binary concat: init + frag1 + frag2 + ... = complete.mp4
            self._log("Concatenating fMP4 fragments...", "info")
            video_complete = f"{segments_prefix}_video_complete.mp4"
            with open(video_complete, 'wb') as out:
                if video_init:
                    out.write(video_init)
                for seg_file in video_segments:
                    with open(seg_file, 'rb') as seg:
                        out.write(seg.read())

            # Binary concat audio if separate
            audio_complete = None
            if audio_segments:
                audio_complete = f"{segments_prefix}_audio_complete.mp4"
                with open(audio_complete, 'wb') as out:
                    if audio_init:
                        out.write(audio_init)
                    for seg_file in audio_segments:
                        with open(seg_file, 'rb') as seg:
                            out.write(seg.read())

            # Mux video + audio + subtitle with FFmpeg
            self._log("Muxing with FFmpeg...", "info")
            cmd = self.build_mux_command(
                video_complete,
                output_file,
                audio_complete=audio_complete,
                subtitle_file=subtitle_file,
                subtitle_language=subtitle_language,
                subtitle_language_name=subtitle_language_name,
            )

            # Run FFmpeg
            with self.ui.status("Muxing with FFmpeg..."):
                result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                self._log("FFmpeg stderr:", "error")
                self._log(result.stderr or "(empty)", "error")
                raise Exception(f"FFmpeg failed with code {result.returncode}")
            self._log(f"Download finished: {output_file}", "ok")

            # Cleanup
            for seg in video_segments:
                try:
                    os.remove(seg)
                except OSError:
                    pass
            try:
                os.remove(video_complete)
            except OSError:
                pass
            if audio_segments:
                for seg in audio_segments:
                    try:
                        os.remove(seg)
                    except OSError:
                        pass
                try:
                    os.remove(audio_complete)
                except OSError:
                    pass
            if subtitle_file:
                try:
                    os.remove(subtitle_file)
                except OSError:
                    pass
            # Remove now-empty working directories (per-episode segment dirs)
            for directory in (segments_dir,):
                if directory and os.path.isdir(directory) and not os.listdir(directory):
                    try:
                        os.rmdir(directory)
                    except OSError:
                        pass
            self._log("Temporary file cleanup done", "ok")

            return True

        except DownloadCancelled:
            raise
        except Exception as e:
            self._log(f"Error: {e}", "error")
            return False

    # ------------------------------------------------------------------
    # State (resume)
    # ------------------------------------------------------------------
    def load_state(self, state_file):
        """Load download state JSON from ``state_file`` if it exists."""
        if os.path.exists(state_file):
            try:
                with open(state_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except (OSError, ValueError):
                return None
        return None

    def save_state(self, state_file, resolution, subtitle_info, bandwidth=None,
                   label=None, quality=None):
        """Save download metadata for resume capability (quality is the tier)."""
        os.makedirs(os.path.dirname(state_file) or '.', exist_ok=True)

        metadata = {
            'label': label,
            'quality': quality,
            'resolution': resolution,
            'bandwidth': bandwidth,
            'subtitle': subtitle_info,
            'timestamp': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        }

        try:
            with open(state_file, 'w', encoding='utf-8') as f:
                json.dump(metadata, f, indent=2, ensure_ascii=False)
        except OSError as e:
            self._log(f"Failed to save state: {e}", "debug")

    @staticmethod
    def normalize_language(value):
        """Return (ISO 639-2 code, display name) for a language code or name."""
        if not value:
            return None, None
        key = str(value).strip().lower()
        # Accept "en-US", "English (US)", "Indonesian - Indonesia"
        key = re.split(r'[-(\[]', key, maxsplit=1)[0].strip()
        if key in LANGUAGE_MAP:
            return LANGUAGE_MAP[key]
        return None, None

    def resolve_subtitle_language(self, sub_info):
        """Resolve a subtitle's language from the most reliable signal available.

        Priority: canonical ``/i18n/<code>/`` URL path, then the API
        ``language`` code, then the display ``name``.  Returns
        ``(iso639_2_code, display_name)`` or ``(None, None)``.
        """
        if not sub_info:
            return None, None

        match = re.search(r'/i18n/([^/]+)/', sub_info.get('url', ''))
        if match:
            code, name = self.normalize_language(match.group(1))
            if code:
                return code, name

        for field in ('language', 'name'):
            code, name = self.normalize_language(sub_info.get(field))
            if code:
                return code, name

        return None, None

    def get_language_from_subtitle_url(self, url):
        """Extract a display language name from a /i18n/<code>/ URL path."""
        if not url:
            return None
        match = re.search(r'/i18n/([^/]+)/', url)
        if match:
            code, name = self.normalize_language(match.group(1))
            return name if code else match.group(1).upper()
        return None

    def format_subtitle_label(self, sub_info, index=None):
        """Human-readable subtitle label. Handles playlist NAME/LANGUAGE and hash-only capture URLs."""
        if not sub_info:
            return 'none'

        name = (sub_info.get('name') or '').strip()
        _, language_display = self.resolve_subtitle_language(sub_info)

        # Hash-like capture filenames are not useful to show
        is_hash = (
            name
            and name != 'Unknown'
            and len(name) >= 16
            and name.replace('-', '').replace('_', '').isalnum()
        )
        if is_hash or not name or name == 'Unknown':
            if language_display:
                return f"{language_display} Subtitle"
            return f"Subtitle {index}" if index is not None else "Subtitle"

        if language_display and language_display.lower() not in name.lower():
            return f"{name} ({language_display})"
        return name

    def resolve_via_api(self, url, season=None, episode=None):
        """Resolve the stream through IDLIX's own API (no browser)."""
        self._log("[2/6] Resolving playback via IDLIX API (no browser)...", "step")
        self._ensure_login()
        self.page_url = url

        try:
            resolved = self.resolver.resolve(url, season=season, episode=episode)
        except TurnstileRequired:
            self._log(
                "Playback requires Cloudflare Turnstile verification, and the "
                "solver is unavailable (cfsolve-python requires Linux x86_64).",
                "warn",
            )
            return False
        except Exception as e:
            self._log(f"API resolve failed: {e}", "warn")
            return False

        self.config_url = resolved.config_url
        self.config_expires_at = resolved.expires_at
        self.playback_claim = resolved.claim
        if resolved.title:
            self.video_name = self.sanitize_filename(resolved.title)
        if resolved.base_title:
            self.title = resolved.base_title
        if resolved.year:
            self.year = resolved.year

        for sub in resolved.subtitles:
            self.add_subtitle(sub.get('url'), sub.get('name'), sub.get('language'))

        self._log("Config URL obtained via API", "ok")
        self.ui.set_info(status="Playback ready")  # drop the gate countdown
        if resolved.subtitles:
            self._log(f"{len(resolved.subtitles)} subtitles from API", "ok")
        return True

    # ------------------------------------------------------------------
    # Series browsing
    # ------------------------------------------------------------------
    @staticmethod
    def _series_labels(seasons):
        return [
            f"Season {s['seasonNumber']}  ·  {s.get('episodeCount', '?')} episode"
            for s in seasons
        ]

    @staticmethod
    def _episode_labels(episodes, downloaded=None):
        """Episode labels with aligned columns and a check mark marker."""
        return tui.episode_table(episodes, downloaded)[1]

    def _season_year(self, page_url):
        """Best-effort release year for the series behind ``page_url``."""
        try:
            parsed = self.resolver.parse_page_url(page_url)
        except Exception:
            return None
        return year_from_slug(parsed.get('slug'))

    def _season_picks(self, url, season_number):
        """All downloadable ``(season, episode)`` pairs for one whole season."""
        try:
            episodes = self.resolver.list_episodes(url, season_number)
        except Exception as e:
            self._log(f"Failed to list episodes of season {season_number}: {e}", "warn")
            return []
        episodes = [
            e for e in episodes
            if e.get('episodeNumber') is not None
            and e.get('hasVideo') is not False
        ]
        episodes.sort(key=lambda e: e.get('episodeNumber') or 0)
        if not episodes:
            self._log(f"Season {season_number} has no episodes", "warn")
            return []
        return [(season_number, e['episodeNumber']) for e in episodes]

    def select_series_episodes(self, url, season=None, episode=None):
        """Pick one or more ``(season, episode)`` pairs.

        Season menu: ``Enter`` on an unselected season drills into its
        episode list, ``Enter`` on a selected (or when any are selected,
        on the selected highlight) confirms whole seasons, ``Space``
        toggles whole-season selection, and ``a`` toggles select-all /
        deselect-all.  ``Esc`` goes back; from the episode menu back to
        the season menu.  Returns ``None`` when the user goes all the
        way back.
        """
        try:
            title, seasons = self.resolver.list_seasons(url)
        except Exception as e:
            self._log(f"Failed to list seasons: {e}", "warn")
            return None

        seasons = [
            s for s in seasons
            if s.get('seasonNumber') is not None and s.get('isPublished') is not False
        ]
        seasons.sort(key=lambda s: s.get('seasonNumber') or 0)
        if not seasons:
            self._log("No seasons found", "warn")
            return None

        season_numbers = [s['seasonNumber'] for s in seasons]
        if season is not None and season not in season_numbers:
            self._log(f"Season {season} is not available", "warn")
            season = None
        if season is not None and episode is not None:
            return [(season, episode)]

        series_year = self._season_year(url)
        selected_indices = []

        while True:
            if season is None:
                action, payload = self.ui.select_seasons(
                    title,
                    self._series_labels(seasons),
                    preselected=selected_indices,
                )
                if action == 'back':
                    return None
                if action == 'drill':
                    selected_indices = list(payload.get('selected') or [])
                    drilled = seasons[payload['index']]['seasonNumber']
                    episode_picks = self._pick_season_episodes(
                        url, title, drilled, series_year
                    )
                    if episode_picks is None:
                        # Esc in the episode menu: back to the season menu,
                        # keeping the pending whole-season selection.
                        continue
                    picks = list(episode_picks)
                    for index in selected_indices:
                        whole = seasons[index]['seasonNumber']
                        if whole != drilled:
                            picks.extend(self._season_picks(url, whole))
                    picks.sort()
                    return picks
                if action == 'confirm':
                    picks = []
                    for index in payload:
                        picks.extend(
                            self._season_picks(
                                url, seasons[index]['seasonNumber']
                            )
                        )
                    picks.sort()
                    if not picks:
                        continue
                    return picks
                continue

            # Explicit --season without --episode: straight to its episodes.
            picks = self._pick_season_episodes(url, title, season, series_year)
            return None if picks is None else picks

    def _pick_season_episodes(self, url, title, season_number, series_year):
        """Episode multi-select for one season; ``None`` means go back."""
        try:
            episodes = self.resolver.list_episodes(url, season_number)
        except Exception as e:
            self._log(f"Failed to list episodes of season {season_number}: {e}", "warn")
            return None

        episodes = [
            e for e in episodes
            if e.get('episodeNumber') is not None
            and e.get('hasVideo') is not False
        ]
        episodes.sort(key=lambda e: e.get('episodeNumber') or 0)
        if not episodes:
            self._log(f"Season {season_number} has no episodes", "warn")
            return []

        downloaded = {
            e['episodeNumber']
            for e in episodes
            if self.is_episode_downloaded(
                title, series_year, season_number, e['episodeNumber']
            )
        }
        header, labels = tui.episode_table(episodes, downloaded)
        if downloaded:
            self._log(
                f"{len(downloaded)} episodes of season {season_number} already downloaded",
                "info",
            )

        selected_eps = self.ui.select_episodes(
            title,
            labels,
            season_number,
            header=header,
        )
        if selected_eps is None:
            return None
        return [
            (season_number, episodes[i]['episodeNumber'])
            for i in selected_eps
        ]

    def prepare_series_targets(self, url, season=None, episode=None):
        """Resolve a page URL into one or more concrete episode targets.

        Returns a list of ``(target_url, season, episode)`` or ``None`` when
        the user goes back from the top-level season menu.
        """
        parsed = self.resolver.parse_page_url(url)

        if parsed['kind'] != 'series':
            return [(url, season, episode)]

        parsed_season = parsed['season']
        parsed_episode = parsed['episode']
        if season is None:
            season = parsed_season
        if episode is None:
            episode = parsed_episode

        if season is not None and episode is not None:
            picks = [(season, episode)]
        else:
            picks = self.select_series_episodes(url, season, episode)
            if picks is None:
                return None

        result = []
        for picked_season, picked_episode in picks:
            if picked_season == parsed_season and picked_episode == parsed_episode:
                target = url
            else:
                parsed_url = urlparse(url)
                base = f"{parsed_url.scheme}://{parsed_url.netloc}"
                target = (
                    f"{base}/series/{quote(parsed['slug'])}"
                    f"/season/{picked_season}/episode/{picked_episode}"
                )
            result.append((target, picked_season, picked_episode))
        return result

    # ------------------------------------------------------------------
    # Download orchestration
    # ------------------------------------------------------------------
    def download(self, url, config_url=None, auto_extract=True,
                 season=None, episode=None):
        """Resolve the input into one or more episodes and download them."""
        try:
            ok = self._download_all(
                url, config_url=config_url, auto_extract=auto_extract,
                season=season, episode=episode,
            )
        except Exception as e:
            self._log(f"Error: {e}", "error")
            import traceback
            self._log(traceback.format_exc(), "error")
            ok = False
        if ok is not None and not self.cancelled:
            self.ui.notify_done(ok)
        return ok

    def _download_all(self, url, config_url=None, auto_extract=True,
                      season=None, episode=None):
        """Resolve the input into one or more episodes and download them."""
        try:
            targets = None
            if auto_extract and not config_url:
                targets = self.prepare_series_targets(url, season, episode)
                if targets is None:
                    return None  # back to the URL prompt

            if not targets:
                targets = [(url, season, episode)]

            self.batch_mode = len(targets) > 1
            for index, (target_url, target_season, target_episode) in enumerate(
                targets, 1
            ):
                if self.batch_mode:
                    self._log(
                        f"Episode {index}/{len(targets)} "
                        f"(S{target_season:02d}E{target_episode:02d})",
                        "step",
                    )
                if not self._download_one(
                    target_url,
                    config_url=config_url if not self.batch_mode else None,
                    auto_extract=auto_extract,
                    season=target_season,
                    episode=target_episode,
                ):
                    return False
            return True

        except DownloadCancelled:
            self.cancelled = True
            self._log("Download cancelled.", "warn")
            return False
        except Exception as e:
            self._log(f"Error: {e}", "error")
            import traceback
            self._log(traceback.format_exc(), "error")
            return False

    def _download_one(self, target_url, config_url=None, auto_extract=True,
                      season=None, episode=None):
        """Download a single movie or episode."""
        self.config_url = config_url
        self.subtitles = []
        self.resume_mode = False
        self.cancel_requested.clear()
        self.cancelled = False
        self.title = None
        self.year = None
        self.playback_claim = None

        try:
            if not self._prepare_target(
                target_url, auto_extract=auto_extract,
                season=season, episode=episode,
            ):
                return False

            # Output layout (needs title + year, both known by now)
            paths = self.output_paths(self.title, self.year, season, episode)
            self._log(f"Output: {paths['output']}")

            if not self._check_resume(paths, season, episode):
                return False

            # Step 3/4: Get config playlist
            if not self.get_config_playlist():
                return False
            self.ui.set_info(
                quality=getattr(self, 'selected_quality_label', None)
            )
            self._last_renew_at = 0.0

            subtitle = self._choose_subtitle()
            if subtitle is None:
                return False
            subtitle_url, subtitle_language_code, subtitle_language_name = subtitle

            # Save metadata for resume capability (only in normal mode, not
            # resume mode).
            if not getattr(self, 'resume_mode', False):
                self._save_resume_state(
                    paths, subtitle_url,
                    subtitle_language_code, subtitle_language_name,
                )

            # Step 5/6: Download
            os.makedirs(paths['segments_dir'], exist_ok=True)
            output = paths['output']
            os.makedirs(os.path.dirname(output), exist_ok=True)
            if not self.download_with_ffmpeg(
                output,
                subtitle_url,
                paths['segments_dir'],
                subtitle_language=subtitle_language_code,
                subtitle_language_name=subtitle_language_name,
            ):
                return False

            # Successful download: the .state/.segments resume artifacts are
            # no longer needed (a failed run keeps them for resuming).
            self.cleanup_completed(paths)

            # Persist cross-session preferences after a successful download.
            save_preferences(
                quality=getattr(self, 'selected_quality', None),
                subtitle=subtitle_language_code or '',
            )

            self._log("Download finished!", "step")
            return True

        except DownloadCancelled:
            self.cancelled = True
            self._log("Download cancelled — re-run to resume.", "warn")
            return False
        except Exception as e:
            self._log(f"Error: {e}", "error")
            import traceback
            self._log(traceback.format_exc(), "error")
            return False

    def _prepare_target(self, target_url, auto_extract, season, episode):
        """Fetch page metadata and resolve the config URL (Steps 1-2)."""
        # Step 1: Get video info (best effort; the API resolver can also
        # provide the title if the page itself is blocked).
        try:
            if not self.get_video_info(target_url):
                return False
        except DownloadCancelled:
            raise
        except Exception as e:
            self._log(f"Failed to read page metadata: {e}", "warn")
            if not auto_extract and not self.config_url:
                return False
            self.video_name = self.sanitize_filename(
                target_url.rstrip('/').split('/')[-1].split('?', 1)[0]
            )
        self.title = self.video_name

        # Step 2: Resolve playback through the HTTP API.
        if not self.config_url and auto_extract:
            self.resolve_via_api(target_url, season=season, episode=episode)
            if not self.config_url:
                self._log("HTTP resolver failed", "error")
                return False
        elif not self.config_url:
            self._log("[2/6] Config URL required (or auto_extract mode)", "step")
            return False
        # Manual mode: config_url already set — skip resolution
        if self.title is None:
            self.title = self.video_name

        # Year fallback from the page slug when the API had none.
        if self.year is None:
            try:
                parsed = self.resolver.parse_page_url(target_url)
                self.year = year_from_slug(parsed.get('slug'))
            except Exception:
                self.year = None

        if season is not None and episode is not None:
            target_label = f"{self.title} S{season:02d}E{episode:02d}"
        else:
            target_label = self.title
        year_display = f" ({self.year})" if self.year else ""
        self.ui.set_info(
            title=self.title,
            year=self.year,
            target=target_label,
        )
        self._log(f"Title: {self.title}{year_display}")
        return True

    def _check_resume(self, paths, season, episode):
        """Offer resume of a previous download. False when cancelled."""
        self.resume_mode = False
        metadata = self.load_state(paths['state_file'])
        legacy = None
        if metadata is None:
            legacy = self.find_legacy_state(self.title, season, episode)
            if legacy:
                legacy_dir, metadata = legacy
                self._log(
                    "Previous download (old layout) found — "
                    "quality & subtitle settings can be reused.",
                    "warn",
                )
        if not metadata:
            return True

        segments_dir = (
            f"output/{legacy_dir}/segments"
            if legacy
            else paths['segments_dir']
        )
        if os.path.exists(segments_dir):
            segment_count = len(
                [f for f in os.listdir(segments_dir) if f.endswith('.m4s')]
            )
        else:
            segment_count = 0

        self._log("Previous download found:", "warn")
        # State from before tiers stored only resolution/bandwidth: migrate
        # that to a tier once, so the match key is uniform.
        saved_quality = metadata.get('quality')
        if not saved_quality:
            height = metadata.get('resolution')
            if isinstance(height, str):
                match = re.search(r'(\d+)\s*$', height)
                height = int(match.group(1)) if match else None
            saved_quality = tier_of_height(height) if isinstance(height, int) else None
        if not saved_quality and metadata.get('bandwidth'):
            saved_quality = tier_from_bandwidth(metadata['bandwidth'])
        quality_display = (
            f"{saved_quality}p" if saved_quality
            else metadata.get('resolution') or 'unknown'
        )
        self._log(f"Quality: {quality_display}")
        if not saved_quality:
            self._log(
                "Quality info incomplete — choose Start fresh",
                "warn",
            )
        sub_info = metadata.get('subtitle')
        self._log(f"Subtitle: {self.format_subtitle_label(sub_info)}")
        self._log(f"Segments: {segment_count} files")

        resume = self.ui.confirm_resume(
            f"{quality_display}  ·  "
            f"Subtitle: {self.format_subtitle_label(sub_info)}  ·  "
            f"{segment_count} segments"
        )
        if resume is None:
            self._log("Cancelled.", "warn")
            return False

        if resume:
            self.resume_mode = True
            self.saved_quality = saved_quality
            self.saved_subtitle = metadata.get('subtitle')
            self._log("Continuing with saved settings", "ok")
            if legacy:
                self._log(
                    "New layout in use; old segments are not moved.",
                    "info",
                )
        else:
            import shutil
            if legacy:
                legacy_segments = f"output/{legacy_dir}/segments"
                legacy_state = f"output/{legacy_dir}/download_state.json"
                if os.path.exists(legacy_segments):
                    shutil.rmtree(legacy_segments)
                    self._log(f"Deleted {segment_count} old segments", "ok")
                if os.path.exists(legacy_state):
                    os.remove(legacy_state)
            else:
                if os.path.exists(paths['segments_dir']):
                    shutil.rmtree(paths['segments_dir'])
                    self._log(f"Deleted {segment_count} old segments", "ok")
                if os.path.exists(paths['state_file']):
                    os.remove(paths['state_file'])
        return True

    def _choose_subtitle(self):
        """Pick a subtitle track (Step 4/5).

        Returns ``(url, language_code, language_name)`` where ``url`` may be
        ``None`` when subtitles are skipped, or ``None`` when cancelled.
        """
        subtitle_url = None
        subtitle_handled_by_resume = False  # Flag to skip prompting when resume mode handles it

        if self.subtitles:
            # Check if resuming with saved subtitle choice
            if getattr(self, 'resume_mode', False) and hasattr(self, 'saved_subtitle'):
                if self.saved_subtitle is not None:
                    # Match by base URL (ignore JWT token in query params)
                    saved_base_url = self.saved_subtitle.get('url', '').split('?')[0]
                    for sub_info in self.subtitles:
                        sub_base_url = sub_info['url'].split('?')[0]
                        if sub_base_url == saved_base_url:
                            subtitle_url = sub_info['url']  # fresh URL with new JWT
                            self._log(
                                f"Using saved subtitle: "
                                f"{self.format_subtitle_label(sub_info)}",
                                "ok",
                            )
                            subtitle_handled_by_resume = True
                            break
                    if not subtitle_handled_by_resume:
                        self._log(
                            "Saved subtitle not available, choose manually",
                            "warn",
                        )
                else:
                    # saved_subtitle is None - user previously chose no subtitle
                    self._log("Skipping subtitle (previous choice: none)")
                    subtitle_handled_by_resume = True

            # Batch downloads reuse the first episode's subtitle choice.
            if (
                not subtitle_handled_by_resume
                and self.batch_mode
                and self.preferred_subtitle_language is not None
            ):
                if self.preferred_subtitle_language == '':
                    self._log("Skipping subtitle (previous choice)")
                    subtitle_handled_by_resume = True
                elif self.preferred_subtitle_language == '__first__':
                    sub_info = self.subtitles[0]
                    subtitle_url = sub_info['url']
                    self._log(
                        f"Using previous subtitle: "
                        f"{self.format_subtitle_label(sub_info)}",
                        "ok",
                    )
                    subtitle_handled_by_resume = True
                else:
                    for sub_info in self.subtitles:
                        code, _ = self.resolve_subtitle_language(sub_info)
                        if code == self.preferred_subtitle_language:
                            subtitle_url = sub_info['url']
                            self._log(
                                f"Using previous subtitle: "
                                f"{self.format_subtitle_label(sub_info)}",
                                "ok",
                            )
                            subtitle_handled_by_resume = True
                            break
                    if not subtitle_handled_by_resume:
                        self._log("Previous subtitle not available; skipping")
                        subtitle_handled_by_resume = True

            # Prompt for subtitle selection if not handled by resume mode
            if not subtitle_handled_by_resume and len(self.subtitles) == 1:
                sub_info = self.subtitles[0]
                label = self.format_subtitle_label(sub_info)
                self._log(f"Subtitle found: {label}", "info")
                include_subtitle = self.ui.confirm_subtitle(label)
                if include_subtitle is None:
                    self._log("Cancelled.", "warn")
                    return None
                if include_subtitle:
                    subtitle_url = sub_info['url']
                else:
                    self._log("Subtitle skipped")
            elif not subtitle_handled_by_resume:
                self._log(f"{len(self.subtitles)} subtitles found", "info")
                labels = [
                    self.format_subtitle_label(sub_info, index=i + 1)
                    for i, sub_info in enumerate(self.subtitles)
                ]
                labels.append("Skip subtitle")
                # Cross-session preference becomes the default choice.
                stored_sub = load_preferences().get('subtitle')
                default_idx = 0
                if stored_sub == '':
                    default_idx = len(self.subtitles)  # "Skip subtitle"
                elif isinstance(stored_sub, str):
                    for idx, sub_info in enumerate(self.subtitles):
                        code, _ = self.resolve_subtitle_language(sub_info)
                        if code == stored_sub:
                            default_idx = idx
                            break
                index = self.ui.select_subtitle(labels, default=default_idx)
                if index is None:
                    self._log("Cancelled.", "warn")
                    return None
                if index == len(self.subtitles):
                    self._log("Subtitle skipped")
                else:
                    sub_info = self.subtitles[index]
                    subtitle_url = sub_info['url']
                    self._log(
                        "Subtitle selected: "
                        f"{self.format_subtitle_label(sub_info, index=index + 1)}",
                        "ok",
                    )

        # Resolve the selected subtitle's real language once, for both the
        # state file and the MKV track metadata.
        subtitle_language_code = None
        subtitle_language_name = None
        if subtitle_url:
            selected_sub = next(
                (s for s in self.subtitles if s['url'] == subtitle_url), None
            )
            subtitle_language_code, subtitle_language_name = (
                self.resolve_subtitle_language(selected_sub)
            )

        if self.batch_mode:
            if subtitle_url:
                self.preferred_subtitle_language = (
                    subtitle_language_code or '__first__'
                )
            else:
                self.preferred_subtitle_language = ''

        subtitle_display = (
            subtitle_language_name
            or (self.format_subtitle_label(subtitle_url) if subtitle_url else None)
        )
        self.ui.set_info(
            subtitle=(
                subtitle_display
                if subtitle_url
                else "No subtitle"
            )
        )
        return subtitle_url, subtitle_language_code, subtitle_language_name

    def _save_resume_state(self, paths, subtitle_url,
                           subtitle_language_code, subtitle_language_name):
        """Write the resume state file for a normal (non-resume) run."""
        subtitle_info = None
        if subtitle_url:
            for sub in self.subtitles:
                if sub['url'] == subtitle_url:
                    subtitle_info = sub.copy()  # Don't modify the original
                    if subtitle_language_code:
                        subtitle_info['language'] = subtitle_language_code
                    if subtitle_language_name:
                        subtitle_info['language_name'] = subtitle_language_name
                    break
        self.save_state(
            paths['state_file'],
            self.selected_resolution,
            subtitle_info,
            getattr(self, 'selected_bandwidth', None),
            label=paths['display'],
            quality=getattr(self, 'selected_quality', None),
        )

def main(argv=None):
    prog = os.path.basename(sys.argv[0])
    if prog.lower().endswith(".exe"):
        prog = prog[:-4]
    parser = argparse.ArgumentParser(
        prog=prog or "idlixdownloader2",
        description="Download videos from IDLIX without opening a browser (HTTP API mode).",
    )
    parser.add_argument(
        "video_url",
        nargs="?",
        help="IDLIX movie/series page URL (search TUI opens if omitted)",
    )
    parser.add_argument(
        "config_url",
        nargs="?",
        help="Optional MajorPlay config URL (skips API resolution)",
    )
    parser.add_argument(
        "--season",
        type=int,
        help="Season number for series URLs that do not include one",
    )
    parser.add_argument(
        "--episode",
        type=int,
        help="Episode number for series URLs that do not include one",
    )
    args = parser.parse_args(argv)

    if not args.video_url and not tui.is_interactive():
        parser.error("video_url is required when not running interactively")

    if tui.is_interactive():
        try:
            return tui.run_app(
                args.video_url,
                config_url=args.config_url,
                season=args.season,
                episode=args.episode,
            )
        except KeyboardInterrupt:
            return 0

    print("=" * 60)
    print("   idlixdownloader2")
    print("   Downloads videos from IDLIX")
    print("=" * 60 + "\n")

    downloader = MajorPlayDownloader()
    success = downloader.download(
        args.video_url,
        args.config_url,
        auto_extract=True,
        season=args.season,
        episode=args.episode,
    )
    return 0 if success else 1

if __name__ == "__main__":
    sys.exit(main())
