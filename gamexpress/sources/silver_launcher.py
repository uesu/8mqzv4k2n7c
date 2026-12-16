"""Reviewed Silver Palace launch artwork, not a launcher status/timing adapter.

The mutable mirror feed has no version identity. Only this manually reviewed
Global Launch artwork pair is admitted; replacement feed rows require a new review.
The official JPG hash is declared by the owner-supplied template15 manifest;
runtime admission still requires bounded verification of the actual bytes.
"""
from __future__ import annotations

LAUNCH_IMAGE = "https://peebify.net/launcher/wallpaper/silver-palace/static_0.webp?v=5269e49f"
LAUNCH_IMAGE_SHA256 = "5269e49fd9462bbe6eb0ac2c3aeeee8f3ecb4a44c42862e39bbece3dcb18bb5b"


OFFICIAL_LAUNCH_IMAGE = "https://p7m2vn8h.elementagames.com/lch/0b50/2a6064bc998af504/mUw9ENnh/OB启动器底图-2560X1440_EN.jpg"
OFFICIAL_LAUNCH_IMAGE_SHA256 = "00603ea1d30893eab18c657b520b509e05523e10e7556123092ca84e7433a5c2"
REVIEWED_IMAGES = {
    OFFICIAL_LAUNCH_IMAGE: OFFICIAL_LAUNCH_IMAGE_SHA256,
    LAUNCH_IMAGE: LAUNCH_IMAGE_SHA256,
}


def reviewed_digest(url: object) -> str:
    """Exact reviewed1.0 artwork aliases, never a host-wide or future-version map."""
    return REVIEWED_IMAGES.get(url, "") if isinstance(url, str) else ""


def valid_reviewed_image(url: object, digest: object) -> bool:
    return bool(reviewed_digest(url)) and digest == reviewed_digest(url)
