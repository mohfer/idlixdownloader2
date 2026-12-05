"""IDLIX account login (email/username + password) for 1080p playback.

Anonymous playback is capped at 720p and requires a Turnstile token.  A
logged-in account is served 1080p without the challenge, and the API returns
the session as HttpOnly cookies on the same host the resolver already talks
to — so the only work here is one ``POST /auth/login``.

Login state is cached in a JSON file (``IDLIXDOWNLOADER_AUTH_FILE``, default
next to ``preferences.json``) and reused across runs: the short-lived access
token (15 minutes) is renewed through ``POST /api/auth/refresh``, and a full
login happens only when even the refresh cookie is rejected.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .resolver import IDLIX_HOST, ORIGIN

_PREFS_DIR_ENV = "IDLIXDOWNLOADER_CONFIG_DIR"


def _auth_path() -> Path:
    override = os.environ.get("IDLIXDOWNLOADER_AUTH_FILE")
    if override:
        return Path(override)
    config_dir = os.environ.get(_PREFS_DIR_ENV)
    base = Path(config_dir) if config_dir else Path.home() / ".config" / "idlixdownloader2"
    return base / "auth.json"


def _scraper_headers():
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": ORIGIN,
        "Referer": f"{ORIGIN}/",
    }


def _current_user(scraper, timeout: int = 30):
    """Return the logged-in user dict, or ``None``."""
    response = scraper.get(
        f"{ORIGIN}/api/auth/me", headers=_scraper_headers(), timeout=timeout
    )
    return (response.json() or {}).get("user") if response.status_code == 200 else None


def login(scraper, identifier: str, password: str, timeout: int = 30,
          replace_existing: bool = False):
    """Log ``scraper`` (a requests.Session) in.

    ``replace_existing`` mirrors the site's "make room and sign in": when the
    account already has the maximum number of active sessions, the oldest is
    replaced instead of returning ``AUTH_DEVICE_LIMIT_REACHED``.

    Returns ``(ok, error)``; ``error`` is the API's message when rejected.
    """
    body = {"identifier": identifier, "password": password}
    if replace_existing:
        body["replaceExistingSessions"] = True
    response = scraper.post(
        f"{ORIGIN}/api/auth/login",
        json=body,
        headers=_scraper_headers(),
        timeout=timeout,
    )
    if response.status_code == 200:
        return True, None
    try:
        data = response.json()
    except ValueError:
        data = {}
    return False, data.get("error") or f"HTTP {response.status_code}"


def refresh_session(scraper, timeout: int = 30):
    """Slide the short-lived access token (``POST /auth/refresh``).

    The access token lives 15 minutes; the refresh cookie lives long enough
    to renew it without a new login.  Returns ``True`` when renewed.
    """
    try:
        response = scraper.post(
            f"{ORIGIN}/api/auth/refresh", headers=_scraper_headers(), timeout=timeout
        )
    except Exception:
        return False
    return response.status_code == 200


def login_cached(scraper, identifier: str, password: str, timeout: int = 30):
    """Reuse a cached login when the host matches, else log in and cache it.

    The cached cookies are refreshed before a full login, so a 15-minute
    access token expiring does not burn a new device slot.  A fresh login is
    created only when the refresh cookie is also rejected.  Returns
    ``(ok, user, error)``.
    """
    host = IDLIX_HOST
    path = _auth_path()
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cached = {}

    if cached.get("host") == host and cached.get("identifier") == identifier:
        cookies = cached.get("cookies") or []
        if cookies:
            for cookie in cookies:
                scraper.cookies.set(
                    cookie.get("name"),
                    cookie.get("value"),
                    domain=cookie.get("domain"),
                    path=cookie.get("path", "/"),
                )
            if refresh_session(scraper, timeout):
                return True, _current_user(scraper, timeout), None
            check = scraper.get(
                f"{ORIGIN}/api/auth/me", headers=_scraper_headers(), timeout=timeout
            )
            if check.status_code == 200:
                return True, (check.json() or {}).get("user"), None

    ok, error = login(scraper, identifier, password, timeout, replace_existing=True)
    if not ok:
        return False, None, error

    user = _current_user(scraper, timeout)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "host": host,
                    "identifier": identifier,
                    # Domain is kept so restored cookies only travel to IDLIX.
                    "cookies": [
                        {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                        for c in scraper.cookies
                    ],
                    "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass  # caching is optional; the session still works this run
    return True, user, None
