"""Bounded reader for Peebify's NTE wallpaper feed, not a version or phase source."""
from __future__ import annotations

import re

from ..http import BROWSER_UA

NTE_FEED = "https://peebify.net/launcher/wallpaper/neverness-to-everness/wallpapers-slogan.json"
_VIDEO = re.compile(
    r"https://peebify\.net/launcher/wallpaper/neverness-to-everness/"
    r"wallpaper[A-Za-z0-9_-]{0,80}\.mp4\?v=([0-9a-f]{8})\Z"
)
_IMAGE = re.compile(
    r"https://peebify\.net/launcher/wallpaper/neverness-to-everness/"
    r"static[A-Za-z0-9_-]{0,80}\.(?:webp|png|jpg|jpeg)\?v=([0-9a-f]{8})\Z"
)


def valid_video(url: object, digest: object) -> bool:
    if not isinstance(url, str) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    match = _VIDEO.fullmatch(url)
    return bool(match and match.group(1) == digest[:8])


def valid_image(url: object, digest: object) -> bool:
    if not isinstance(url, str) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    match = _IMAGE.fullmatch(url)
    return bool(match and match.group(1) == digest[:8])


def parse_feed(data: object) -> dict[str, str] | None:
    """Accept one internally consistent candidate; multiple/unsupported candidates are unknown."""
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
    result = {"video": url, "sha256": digest}
    image, image_hash = row.get("staticFile"), row.get("staticFileHash")
    if (row.get("staticFileType") == "image" and data.get("staticFileType") == "image"
            and data.get("staticFile") == image and data.get("staticFileHash") == image_hash
            and valid_image(image, image_hash)):
        result.update(image=image, image_sha256=image_hash)
    return result


async def background(fetcher) -> dict[str, str] | None:
    read = getattr(fetcher, "get_json", None)
    if not callable(read):
        return None
    data = await read(NTE_FEED, source="nte-peebify-feed", headers={"User-Agent": BROWSER_UA,
                      "Referer": "https://peebify.net/"}, retries=0, timeout=12, allow_redirects=False)
    return parse_feed(data)
