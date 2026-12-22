"""Steam News API — the publisher's own Steam channel as a bounded schedule source.

`ISteamNews/GetNewsForApp/v2/` is public and key-less (verified live 2026-12-22 for
appid 4508340). The feed mixes the publisher's posts with third-party press outlets that
Steam relays under their own `feedlabel`; only `Community Announcements` rows are the
publisher's own words (proven by the probe: press rows carry labels like
"PlayGround.ru - официальная группа"). Returns None on any fetch or shape failure so the
primary official reader keeps the run; an empty list means the window held no matching
publisher post. Priority sits with `schedule.PRIORITY["steam"]` (45) — the official site
(nte: 50) always corrects and locks over this channel.
"""
from __future__ import annotations

import logging
import re

from ..models import Item

log = logging.getLogger("gamexpress.sources.steam")

NEWS_URL = ("https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
            "?appid={appid}&count=25&maxlength=0&format=json")
PUBLISHER_LABEL = "Community Announcements"
MAX_TEXT = 300_000
# Steam `contents` is flat BBCode — paragraphs arrive as "[p]…[/p]" with no newline, which
# would bleed one field into the next ("Annulith x300[/p][p]● Eligibility: …"). Turn the
# paragraph markers into real lines before any sentence/section scanning sees the text.
_PARA = re.compile(r"\[/?p\]", re.I)
_INLINE_MARKUP = re.compile(r"\[/?(?:b|i|u|url|quote|list|\*)\]", re.I)


def normalize_contents(raw: str) -> str:
    """BBCode paragraph markers → newlines; other inline markup stripped; runs collapsed."""
    text = _PARA.sub("\n", raw)
    text = _INLINE_MARKUP.sub("", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


async def fetch_items(fetcher, game, want, since: int) -> list[Item] | None:
    """Publisher-labelled Steam news inside the window that the game's `want` accepts.

    `None` = unreachable/unusable (fail open to the other sources); `[]` = healthy fetch
    with nothing new for this game.
    """
    appid = getattr(game, "steam_appid", None)
    if not appid or fetcher is None:
        return None
    try:
        data = await fetcher.get_json(NEWS_URL.format(appid=int(appid)), source="steam", retries=1)
    except Exception as e:  # noqa: BLE001 — any transport/shape error must not fail the run
        log.warning("steam news request failed for %s: %s", game.key, e)
        return None
    if not isinstance(data, dict):
        return None
    newsitems = (data.get("appnews") or {}).get("newsitems")
    if not isinstance(newsitems, list):
        return None
    items: list[Item] = []
    for row in newsitems:
        if not isinstance(row, dict) or row.get("feedlabel") != PUBLISHER_LABEL:
            continue
        title = str(row.get("title") or "")
        text = normalize_contents(str(row.get("contents") or ""))
        if not title or not text or len(text) > MAX_TEXT:
            continue
        try:
            published = int(row.get("date") or 0)
        except (TypeError, ValueError):
            continue
        if published < since:
            continue
        if not want(f"{title}\n{text}"):
            continue
        items.append(Item(
            source="steam",
            game=game.key,
            id=str(row.get("gid") or published),
            url=str(row.get("url") or ""),
            title=title,
            text=text,
            published_ts=published,
            official=True,
        ))
    return items
