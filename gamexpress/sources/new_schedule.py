"""Bounded official NTE / Endfield article intake for schedule and maintenance.

Reuse the candidate-news readers without modifying their delivery items or ledger. None
means incomplete/unavailable; an empty list means only that this bounded scan found no
matching titles, not that all publisher announcements were covered.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

from . import endfield, nte_candidate

MAX_ARTICLES = 24
MAX_TEXT = 300_000
# A separate, display-only scan for the latest numbered NTE launch. Do not feed
# these historical articles to schedule or milestone delivery.
NTE_LAUNCH_HISTORY_DAYS = 60
NTE_LAUNCH_HISTORY_LIMIT = 12
_NTE_PATCH_TITLE = re.compile(r"\b(?:version|ver\.?)\s+\d+\.\d+\b[^\n]{0,100}\bpatch\s+notes\b", re.I)


def _text(item):
    lines = []
    for block in item.article_blocks:
        if isinstance(block, dict) and block.get("kind") == "text" and isinstance(block.get("text"), str):
            # Headings arrive as Discord bold. Remove only paired heading markers;
            # do not globally unescape the publisher's content.
            for line in block["text"].splitlines():
                line = line.strip()
                if re.fullmatch(r"\*\*[^*\n]+\*\*", line):
                    line = line[2:-2].strip()
                lines.append(line)
    return "\n".join(lines)


def _normalize(item, reference_ts=0):
    text = _text(item)
    if not text or len(text) > MAX_TEXT:
        return None
    if item.game == "endfield":
        # The official API may concatenate adjacent sections without whitespace
        # (e.g. `TimeAsia Server:` and `Issues1. [Banner]`). Insert delimiters
        # only in this separate parser copy; Feature 3's article stays unchanged.
        text = re.sub(r"(?<!\n)(?=(?:▼//|■|·|Asia\s+Server\s*:|"
                      r"Americas\s*/\s*Europe\s+Server\s*:|(?<!\d)\d+\.\s*\[))", "\n", text, flags=re.I)
    images = list(item.images)
    if not images:
        images = [b.get("url") for b in item.article_blocks
                  if isinstance(b, dict) and b.get("kind") == "image" and b.get("url")][:1]
    return replace(item, text=text, images=images, reference_ts=reference_ts)


async def fetch_items(fetcher, game, want, since: int, now: int):
    """Read validated recent matching articles; no partial result on an error/budget.

    NTE displays only a calendar day, whose timezone is not confirmed here. It is
    used conservatively for selection, year resolution, and coarse day ordering,
    never as the publication instant, first observation, or an exact milestone.
    """
    if game.key not in ("nte", "endfield"):
        return []
    reader = nte_candidate if game.key == "nte" else endfield
    rows = await reader.snapshot(fetcher) if game.key == "nte" else await reader.snapshot(fetcher, game)
    if rows is None:
        return None
    if game.key == "nte":
        lower = datetime.fromtimestamp(since, timezone.utc).date() - timedelta(days=1)
        upper = datetime.fromtimestamp(now, timezone.utc).date() + timedelta(days=1)
        try:
            picked = [row for row in rows if lower <= date.fromisoformat(row["date"]) <= upper and want(row["title"])]
        except (ValueError, TypeError, KeyError):
            return None
    else:
        if any(row["ts"] > now + 3600 for row in rows):
            return None
        picked = [row for row in rows if row["ts"] >= since and want(row["title"])]
    if len(picked) > MAX_ARTICLES:
        return None
    sem = asyncio.Semaphore(3)

    async def read(row):
        async with sem:
            item = await reader.news_article(fetcher, game, row)
        if item is None:
            return None
        ref = (int(datetime.combine(date.fromisoformat(row["date"]), datetime.min.time(),
                                    timezone.utc).timestamp()) if game.key == "nte" else 0)
        return _normalize(item, ref)

    items = await asyncio.gather(*(read(row) for row in picked))
    return None if any(item is None for item in items) else items


async def fetch_nte_launch_history(fetcher, game, now: int):
    """Recent official numbered patch notes for display association only.

    A complete double-checked listing, bounded detail set and all successful
    details are required. Day-only listing dates are not publication instants.
    None means unknown, not an empty or complete version history.
    """
    if game.key != "nte" or type(now) is not int or not callable(getattr(fetcher, "get_text", None)):
        return None
    rows = await nte_candidate.snapshot(fetcher)
    if not isinstance(rows, list):
        return None
    today = datetime.fromtimestamp(now, timezone.utc).date()
    try:
        picked = [row for row in rows if today - timedelta(days=NTE_LAUNCH_HISTORY_DAYS + 1)
                  <= date.fromisoformat(row["date"]) <= today + timedelta(days=1)
                  and _NTE_PATCH_TITLE.search(row["title"])]
    except (KeyError, TypeError, ValueError):
        return None
    if len(picked) > NTE_LAUNCH_HISTORY_LIMIT:
        return None
    sem = asyncio.Semaphore(3)
    async def read(row):
        async with sem:
            item = await nte_candidate.news_article(fetcher, game, row)
        if item is None:
            return None
        reference = int(datetime.combine(date.fromisoformat(row["date"]), datetime.min.time(),
                                         timezone.utc).timestamp())
        return _normalize(item, reference)
    items = await asyncio.gather(*(read(row) for row in picked))
    if any(item is None for item in items):
        return None
    return items
