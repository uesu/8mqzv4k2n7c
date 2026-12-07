"""Burn Nor Blaze (Kuro Games) official-site news on the nami JSON family.

The site SPA (https://burnnorblaze.kurogames.com/en/news) loads its article
data client side from a nami JSON tree: shipped-bundle config carries the
game id (VITE_APP_GEMA_ID "G291"), the oversea host (official.nami-game.net;
the other regional host is official.nami-game.com) and the default oversea language
("en"), and the news loader fetches `{base}/{lang}/ArticleMenu.json`,
`{base}/{lang}/MainMenu.json` and `{base}/{lang}/article/{id}.json` with a
minute cache-buster. First real English listing/detail verified on 2026-12-07
(article 5874): the global site's data host is official.nami-game.net, IDs
are integers, and startTime is the scheduled UTC+8 publication time.
Creation time is not a safe publication fallback. These fixtures do not
authorize candidate-ledger enrollment or live delivery.
"""
from __future__ import annotations

import json
import re
import time

from ..models import Item
from ..timeparse import parse_kuro_time

BASE = "https://official.nami-game.net/prod/web/nami/json/G291"
LANG = "en"
SITE_NEWS = "https://burnnorblaze.kurogames.com/en/news"
SITE_ARTICLE = "https://burnnorblaze.kurogames.com/en/news/{}"
SOURCE = "burnnorblaze"
MAX_ROWS = 200
_ID = re.compile(r"[1-9][0-9]{0,31}\Z")


def _article_ts(value) -> int | None:
    """`startTime` in the Kuro family: a 'YYYY-MM-DD HH:MM:SS' UTC+8 string
    (the WuWa reader's documented format) or a millisecond epoch number."""
    if isinstance(value, str):
        parsed = parse_kuro_time(value)
        if parsed is not None:
            return parsed
    if type(value) is int and 1000 <= value <= 253402300799999:
        return value // 1000
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 15:
        return _article_ts(int(value))
    return None


async def discover_news(fetcher, game, since: int) -> list[dict] | None:
    """Read the complete English menu, holding on missing or malformed data.

    A 404 is no longer proof of an empty publisher listing now that articles exist.
    Match the site's minute cache key; no cross-language or regional fallback.
    """
    text = await fetcher.get_text(f"{BASE}/{LANG}/ArticleMenu.json", source="news-burnnorblaze",
                                  params={"t": int(time.time() // 60)},
                                  retries=1, allow_redirects=False)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, list) or len(data) > MAX_ROWS:
        return None
    picked: dict[str, dict] = {}
    for row in data:
        if not isinstance(row, dict):
            return None
        aid, title = row.get("articleId"), row.get("articleTitle")
        if type(aid) is int:
            aid = str(aid)
        ts = _article_ts(row.get("startTime"))
        if (not isinstance(aid, str) or not _ID.fullmatch(aid) or not isinstance(title, str)
                or not title.strip() or ts is None or ts <= 0):
            return None
        previous = picked.get(aid)
        if previous and (previous["ts"] != ts or previous["title"] != title.strip()):
            return None                 # the same id advertising two articles is ambiguity
        picked[aid] = {"id": aid, "ts": ts, "title": title.strip()}
    return sorted((row for row in picked.values() if row["ts"] >= since),
                  key=lambda row: (row["ts"], row["id"]))


async def snapshot(fetcher, game):
    """Two identical complete scans; does not prove publisher snapshot atomicity."""
    first = await discover_news(fetcher, game, 0)
    if first is None:
        return None
    second = await discover_news(fetcher, game, 0)
    return first if first == second else None


async def news_article(fetcher, game, row: dict) -> Item | None:
    """Validate identity, publication and full body; never use the menu excerpt."""
    aid = row.get("id")
    if not isinstance(aid, str) or not _ID.fullmatch(aid) or type(row.get("ts")) is not int:
        return None
    detail = await fetcher.get_json(f"{BASE}/{LANG}/article/{aid}.json", source="news-burnnorblaze",
                                    params={"t": int(time.time() // 60)},
                                    retries=1, allow_redirects=False)
    if (not isinstance(detail, dict) or not isinstance(detail.get("articleContent"), str)
            or not detail["articleContent"].strip()):
        return None
    detail_id = detail.get("articleId")
    if (type(detail_id) not in (str, int) or str(detail_id) != aid
            or _article_ts(detail.get("startTime")) != row["ts"]
            or detail.get("gameId") != "G291-en"):
        return None
    from ..textutil import news_blocks

    try:
        blocks = news_blocks(detail["articleContent"])
    except (ValueError, TypeError, AttributeError, RecursionError):
        return None
    title = detail.get("articleTitle") or row.get("title")
    if not blocks or not isinstance(title, str) or not title.strip():
        return None
    cover = detail.get("suggestCover") or row.get("cover")
    return Item(source=SOURCE, game=game.key, id=aid, url=SITE_ARTICLE.format(aid),
                title=title.strip(), text="", published_ts=row["ts"], article_blocks=blocks,
                images=[cover] if isinstance(cover, str) and cover else [], author="Kuro Games")
