"""Bounded Peebify Endfield wallpaper reader; it supplies no version or phase."""
from __future__ import annotations

import re

from ..http import BROWSER_UA

FEED = "https://peebify.net/launcher/wallpaper/arknights-endfield/wallpapers-slogan.json"
_VIDEO = re.compile(
    r"https://peebify\.net/launcher/wallpaper/arknights-endfield/"
    r"wallpaper[A-Za-z0-9_-]{0,80}\.mp4\?v=([0-9a-f]{8})\Z"
)


def valid_video(url: object, digest: object) -> bool:
    if not isinstance(url, str) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    match = _VIDEO.fullmatch(url)
    return bool(match and match.group(1) == digest[:8])


def parse_feed(data: object) -> dict[str, str] | None:
    if not isinstance(data, dict) or not isinstance(data.get("backgrounds"), list) or len(data["backgrounds"]) != 1:
        return None
    row = data["backgrounds"][0]
    if not isinstance(row, dict):
        return None
    url, digest = row.get("backgroundFile"), row.get("backgroundFileHash")
    if (row.get("backgroundFileType") != "video" or data.get("backgroundFileType") != "video"
            or data.get("backgroundFile") != url or data.get("backgroundFileHash") != digest
            or not valid_video(url, digest)):
        return None
    return {"video": url, "sha256": digest}


async def background(fetcher) -> dict[str, str] | None:
    read = getattr(fetcher, "get_json", None)
    if not callable(read):
        return None
    data = await read(FEED, source="endfield-peebify-feed", headers={"User-Agent": BROWSER_UA,
                      "Referer": "https://peebify.net/"}, retries=0, timeout=12, allow_redirects=False)
    return parse_feed(data)
