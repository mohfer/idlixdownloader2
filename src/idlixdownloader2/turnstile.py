"""Turnstile solver for the IDLIX playback gate.

``cfsolve-python`` ships a native Rust wheel and only publishes Linux x86_64
builds, so it is imported lazily: on any other platform ``solve`` returns
None and the resolver keeps raising :class:`TurnstileRequired`.
"""

from __future__ import annotations

import asyncio
from typing import Any

from .resolver import ORIGIN


def solve(verification: dict[str, Any], timeout: float = 45.0) -> str | None:
    """Return a Turnstile token for ``verification``, or None if unavailable."""
    sitekey = verification.get("siteKey")
    if not sitekey:
        return None
    try:
        from cfsolve import Browser, Profile, Widget
    except ImportError:
        return None

    async def _solve() -> str:
        browser = Browser.impersonate(Profile.CHROME_149_LINUX)
        return await asyncio.wait_for(
            browser.solve_turnstile(
                f"{ORIGIN}/",
                page_source="blank",
                widget=Widget(sitekey=sitekey, action=verification.get("action")),
            ),
            timeout,
        )

    try:
        return asyncio.run(_solve())
    except Exception:
        return None
