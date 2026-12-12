"""Lightweight public GitHub release check (opens release page in browser; no auto-updater)."""

from __future__ import annotations

import logging
import re
import webbrowser
from typing import Any

import requests

from xiorbot import __version__

logger = logging.getLogger("xiorbot.updater")

REPO_SLUG = "koraykarcan/xior-housing-bot"
RELEASES_API_URL = f"https://api.github.com/repos/{REPO_SLUG}/releases?per_page=1"  # "latest" would skip beta releases
RELEASES_PAGE_PREFIX = f"https://github.com/{REPO_SLUG}/releases/"
REQUEST_TIMEOUT = 10


def parse_version_tuple(version_str: str) -> tuple[int, ...]:
    """Parse a semantic version string like ``v1.2.3`` into a comparable tuple of ints."""
    cleaned = version_str.strip().lstrip("vV")
    parts = re.findall(r"\d+", cleaned)
    if not parts:
        return (0,)
    return tuple(int(p) for p in parts[:4])


def check_for_updates(
    *,
    current_version: str = __version__,
    session: Any | None = None,
) -> tuple[str, str] | None:
    """Query the public GitHub Releases API (no token).

    Returns ``(latest_version, release_url)`` if a newer release exists, or
    ``None`` when up to date or unreachable.
    """
    http = session or requests
    try:
        resp = http.get(
            RELEASES_API_URL,
            headers={"Accept": "application/vnd.github+json", "User-Agent": f"xiorbot/{current_version}"},
            timeout=REQUEST_TIMEOUT,
            verify=True,
        )
        if resp.status_code != 200:
            return None
        releases = resp.json()
        data = releases[0] if releases else {}
    except Exception as exc:
        logger.debug("Update check skipped: %s", exc)
        return None

    tag = str(data.get("tag_name") or "").strip()
    html_url = str(data.get("html_url") or "").strip()
    if not tag or not html_url.startswith(RELEASES_PAGE_PREFIX):
        return None

    if parse_version_tuple(tag) > parse_version_tuple(current_version):
        return tag.lstrip("vV"), html_url
    return None


def open_release_page(url: str) -> bool:
    """Open a verified GitHub release URL in the user's default browser."""
    if not url.startswith(RELEASES_PAGE_PREFIX):
        return False
    return bool(webbrowser.open(url))
