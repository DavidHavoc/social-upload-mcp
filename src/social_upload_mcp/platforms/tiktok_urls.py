"""Expand TikTok share links supplied during human journal resolution."""

import re
from contextlib import closing
from http import client
from urllib.parse import urlsplit

SHORT_HOSTS = frozenset({"vm.tiktok.com", "vt.tiktok.com"})
VIDEO_HOSTS = frozenset({"tiktok.com", "www.tiktok.com"})
SHORT_PATH = re.compile(r"/[A-Za-z0-9]+/?")
VIDEO_PATH = re.compile(r"/@[\w.]*/video/[0-9]+/?")
MOBILE_VIDEO_PATH = re.compile(r"/v/([0-9]+)\.html")
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
LINK_TIMEOUT_SEC = 5


def expand_short_url(url: str) -> str:
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if parts.scheme != "https" or host not in SHORT_HOSTS:
        return url

    message = "Could not expand the TikTok short link. Supply the full TikTok video URL or omit --post-url."
    if not SHORT_PATH.fullmatch(parts.path):
        raise ValueError(message)

    # Read the redirect header directly. Do not follow it or pass any browser session data.
    try:
        with closing(client.HTTPSConnection(host, timeout=LINK_TIMEOUT_SEC)) as connection:
            connection.request("GET", parts.path)
            with closing(connection.getresponse()) as response:
                location = response.getheader("Location") if response.status in REDIRECT_STATUSES else None
        target = urlsplit(location or "")
    except (client.HTTPException, OSError, ValueError) as exc:
        raise ValueError(message) from exc

    if target.scheme == "https":
        target_host = target.netloc.lower()
        if target_host in VIDEO_HOSTS and VIDEO_PATH.fullmatch(target.path):
            return "https://www.tiktok.com" + target.path.rstrip("/")
        if target_host == "m.tiktok.com" and (mobile := MOBILE_VIDEO_PATH.fullmatch(target.path)):
            return f"https://www.tiktok.com/@/video/{mobile.group(1)}"
    raise ValueError(message)
