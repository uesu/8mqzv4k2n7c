"""Bounded Feature 2 reader for codes in official Endfield news articles.

Uses the existing validated listing/detail reader, without touching news delivery or state.
Only explicit text codes and supported expiry/restriction formats count; image-only codes
and other official formats can be missed. A bounded incomplete read is unavailable, not empty.
"""
from __future__ import annotations

import asyncio
import re
import time
from types import SimpleNamespace

from ..models import CodeHit
from . import endfield
from .codes import extract_exact_social_codes, social_expiry, unsupported_social_restriction

# More than this means the lookback cannot be checked within the request budget.
MAX_RECENT_ARTICLES = 24
# Reviewed official historical article/code association, not a stored expiry or a
# complete baseline. Re-read the listed article and accept only its explicit dated
# expiry; it must never produce a late active-code announcement.
HISTORICAL_EXPIRY_ARTICLES = {"3838": "ENDFIELDSTEAM"}


def _article_text(item) -> str:
    """Use only visible text; unwrap Markdown heading emphasis, not arbitrary content."""
    parts = []
    for block in item.article_blocks:
        if isinstance(block, dict) and block.get("kind") == "text" and isinstance(block.get("text"), str):
            for line in block["text"].splitlines():
                line = line.strip()
                if re.fullmatch(r"\*\*[^*\n]+\*\*", line):
                    line = line[2:-2].strip()
                parts.append(line)
    return "\n".join(parts)


async def fetch_codes(fetcher, *, lookback_hours: int = 72, now: float | None = None) -> list[CodeHit] | None:
    """Scan a complete recent listing and ID/time-matched official details.

    None means incomplete/unavailable. The one reviewed historical reference contributes
    only a revalidated, explicitly dated expiry, never a late active announcement.
    A successful empty list is not proof of a complete baseline.
    """
    now = time.time() if now is None else now
    if type(lookback_hours) is not int or not 1 <= lookback_hours <= 168:
        return None
    game = SimpleNamespace(key="endfield")
    rows = await endfield.snapshot(fetcher, game)
    if rows is None or any(row["ts"] > now + 3600 for row in rows):
        return None
    # A small clock-skew tolerance above keeps the listing usable, but a future-dated
    # article cannot yet provide code evidence. Reconsider it once its timestamp arrives.
    recent = [row for row in rows if int(now - lookback_hours * 3600) <= row["ts"] <= now]
    if len(recent) > MAX_RECENT_ARTICLES:
        return None
    recent_ids = {row["id"] for row in recent}
    historical = [row for row in rows if row["id"] in HISTORICAL_EXPIRY_ARTICLES
                  and row["id"] not in recent_ids and row["ts"] <= now]
    rows = recent + historical
    sem = asyncio.Semaphore(3)

    async def read(row):
        async with sem:
            return await endfield.news_article(fetcher, game, row)

    items = await asyncio.gather(*(read(row) for row in rows))
    if any(item is None for item in items):
        return None
    hits = []
    for item in items:
        text = _article_text(item)
        expired, until = social_expiry(text, now, item.published_ts)
        if expired and until is None:
            continue
        historical_code = HISTORICAL_EXPIRY_ARTICLES.get(item.id) if item.id not in recent_ids else None
        for code in extract_exact_social_codes(text):
            if historical_code and (code != historical_code or not expired or until is None):
                continue
            if unsupported_social_restriction(text, "endfield", code):
                continue
            hits.append(CodeHit(code, "endfield_official", verified=True, url=item.url,
                                expired=expired, expires_at=until))
    return hits
