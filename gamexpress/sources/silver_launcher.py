"""Reviewed Silver Palace launch artwork, not a launcher status/timing adapter.

The mutable mirror feed has no version identity. Only this manually reviewed
Global Launch asset is admitted; replacement feed rows require a new review.
"""
from __future__ import annotations

LAUNCH_IMAGE = "https://peebify.net/launcher/wallpaper/silver-palace/static_0.webp?v=5269e49f"
LAUNCH_IMAGE_SHA256 = "5269e49fd9462bbe6eb0ac2c3aeeee8f3ecb4a44c42862e39bbece3dcb18bb5b"


def valid_reviewed_image(url: object, digest: object) -> bool:
    return url == LAUNCH_IMAGE and digest == LAUNCH_IMAGE_SHA256
