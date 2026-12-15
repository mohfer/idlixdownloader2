"""Project configuration from environment variables and ``.env``.

A ``.env`` file in the working directory is loaded once, at import time, and
never overrides variables already set in the real environment (shell, CI,
systemd unit).  Format: ``KEY=value`` per line; ``#`` starts a comment; an
optional surrounding pair of quotes is stripped.  No dependency needed for
that much.
"""

from __future__ import annotations

import os
from pathlib import Path

_loaded = False


def init() -> None:
    """Load ``.env`` from the current directory (idempotent)."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    path = Path(os.environ.get("IDLIXDOWNLOADER_ENV_FILE") or ".env")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def get(key: str, default: str = "") -> str:
    """Read a config value (after ``init``), empty-safe."""
    return os.environ.get(key) or default


def host() -> str:
    """Resolve ``$IDLIXDOWNLOADER_BASE_URL`` (bare host or full URL).

    Resolver reads this at import time, so ``.env`` must be loaded before the
    resolver module is imported (``__init__.py`` calls ``init()`` first).
    """
    init()
    from urllib.parse import urlparse

    raw = os.environ.get("IDLIXDOWNLOADER_BASE_URL") or ""
    if "://" in raw:
        return urlparse(raw).netloc
    return raw
