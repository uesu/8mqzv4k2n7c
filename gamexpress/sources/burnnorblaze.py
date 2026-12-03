"""Burn Nor Blaze (Kuro Games) official-site news on the nami JSON family.

The site SPA (https://burnnorblaze.kurogames.com/en/news) loads its article
data client side from a nami JSON tree: shipped-bundle config carries the
game id (VITE_APP_GEMA_ID "G291"), the oversea host (official.nami-game.com;
native CN uses official.nami-game.net) and the default oversea language
("en"), and the news loader fetches `{base}/{lang}/ArticleMenu.json`,
`{base}/{lang}/MainMenu.json` and `{base}/{lang}/article/{id}.json` with a
five-minute cache-buster (verified in the bundle 2026-12-03). The publisher
has published no articles yet, so the endpoints answer structured 404s —
the documented pre-release reality ("Nothing here yet"), never an error.

The JSON shape is the Kuro website2.0 family (same field names the WuWa
reader consumes: articleId, articleTitle, createTime, articleContent,
suggestCover); the reader stays fail-closed until the first real article
confirms the exact shape in CI before any delivery enrollment.
"""
from __future__ import annotations

import json
import re

from ..models import Item
from ..timeparse import parse_kuro_time

BASE = "https://official.nami-game.com/prod/web/nami/json/G291"
LANG = "en"
SITE_NEWS = "https://burnnorblaze.kurogames.com/en/news"
SITE_ARTICLE = "https://burnnorblaze.kurogames.com/en/news/article/{}"
SOURCE = "burnnorblaze"
MAX_ROWS = 200
_ID = re.compile(r"[0-9]{1,32}\Z")


def _article_ts(value) -> int | None:
    """`createTime` in the Kuro family: a 'YYYY-MM-DD HH:MM:SS' UTC+8 string
    (the WuWa reader's documented format) or a millisecond epoch number."""
    if isinstance(value, str):
        parsed = parse_kuro_time(value)
        if parsed is not None:
            return parsed
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return int(value) // 1000
    if isinstance(value, str) and value.strip().isdigit() and int(value) > 0:
        return int(value) // 1000
    return None


async def discover_news(fetcher, game, since: int) -> list[dict] | None:
    """Read the article menu, or return None on anything beyond the two
    documented states: a JSON array of rows, or the publisher's not-yet-
    published 404 (an XML error document — the empty pre-release state)."""
    text = await fetcher.get_text(f"{BASE}/{LANG}/ArticleMenu.json", source="news-burnnorblaze",
                                  retries=1, ok_statuses=(200, 404), allow_redirects=False)
    if text is None:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    if stripped.startswith("<"):
        return []                   # the structured not-yet-published 404 (XML error document)
    if stripped[0] not in "[{":
        return None
    try:
        data = json.loads(stripped)
    except ValueError:
        return None
    if isinstance(data, dict):
        # The site's own loader renders anything but an array as "Nothing
        # here yet"; follow that documented semantics, never guess rows.
        return []
    if not isinstance(data, list) or len(data) > MAX_ROWS:
        return None
    picked: dict[str, dict] = {}
    for row in data:
        if not isinstance(row, dict):
            return None
        aid, title = row.get("articleId"), row.get("articleTitle")
        ts = _article_ts(row.get("createTime"))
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
    """Read and validate the matching detail, never substitute the list preview.

    The detail shape is the family's (article/{id}.json with articleContent);
    re-validate against the first real article in CI before any enrollment."""
    aid = row.get("id")
    if not isinstance(aid, str) or not _ID.fullmatch(aid) or not isinstance(row.get("ts"), int):
        return None
    detail = await fetcher.get_json(f"{BASE}/{LANG}/article/{aid}.json", source="news-burnnorblaze",
                                    retries=1, allow_redirects=False)
    if not isinstance(detail, dict) or not detail.get("articleContent"):
        return None
    if detail.get("articleId") is not None and str(detail["articleId"]) != aid:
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
