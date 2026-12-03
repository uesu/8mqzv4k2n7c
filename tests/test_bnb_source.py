"""Burn Nor Blaze reader: nami JSON family, 404-empty reality, fail-closed."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamexpress.config import load_games  # noqa: E402
from gamexpress.sources import burnnorblaze as bnb  # noqa: E402


def ts(value: str) -> int:
    from datetime import datetime, timedelta, timezone
    dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    return int(dt.replace(tzinfo=timezone(timedelta(hours=8))).timestamp())


class StubFetcher:
    """Minimal Fetcher double: canned responses keyed by exact URL."""

    def __init__(self, responses):
        self.responses = responses
        self.calls: list[str] = []

    async def get_text(self, url, *, source, headers=None, params=None, retries=2,
                       ok_statuses=(200,), timeout=None, allow_redirects=True):
        self.calls.append(url)
        return self.responses.get(url)

    async def get_json(self, url, **_kwargs):
        self.calls.append(url)
        return self.responses.get(url)


GAME = load_games()["burnnorblaze"]
MENU_URL = f"{bnb.BASE}/{bnb.LANG}/ArticleMenu.json"

ROWS = [
    {"articleId": "101", "articleTitle": "Burn Nor Blaze First Trailer | The Bythos Blast",
     "createTime": "2026-12-01 10:00:00", "categoryTag": 1},
    {"articleId": "102", "articleTitle": "Burn Nor Blaze Concept Trailer | The Exusti",
     "createTime": "2026-12-02 12:30:00", "categoryTag": 1},
]


def test_games_json_entry_is_a_disabled_prelaunch_draft():
    game = GAME
    assert game.key == "burnnorblaze" and game.name == "Burn Nor Blaze"
    assert game.enabled is False and game.released is False
    assert game.x_accounts == ["BurnNorBlaze_EN"]


def test_menu_404_is_the_documented_empty_state():
    # The publisher has published no articles: the endpoint answers a
    # structured XML 404, which the reader renders as an empty listing.
    fetcher = StubFetcher({MENU_URL: '<?xml version="1.0" encoding="UTF-8"?><Error><Code>NoSuchKey</Code></Error>'})
    rows = asyncio.run(bnb.discover_news(fetcher, GAME, 0))
    assert rows == []
    assert fetcher.calls == [MENU_URL]
    assert asyncio.run(bnb.snapshot(fetcher, GAME)) == []


def test_menu_bare_array_rows_are_read_and_sorted():
    fetcher = StubFetcher({MENU_URL: json.dumps(ROWS)})
    rows = asyncio.run(bnb.discover_news(fetcher, GAME, 0))
    assert [r["id"] for r in rows] == ["101", "102"]
    assert rows[0]["ts"] == ts("2026-12-01 10:00:00")
    assert rows[1]["title"] == "Burn Nor Blaze Concept Trailer | The Exusti"
    # The `since` floor applies, and the two-scan snapshot must agree.
    assert [r["id"] for r in asyncio.run(bnb.discover_news(fetcher, GAME, rows[1]["ts"]))] == ["102"]
    assert [r["id"] for r in asyncio.run(bnb.snapshot(fetcher, GAME))] == ["101", "102"]


def test_menu_dict_is_empty_per_the_site_loader():
    # The shipped loader renders anything but an array as "Nothing here yet".
    fetcher = StubFetcher({MENU_URL: json.dumps({"article": ROWS})})
    assert asyncio.run(bnb.discover_news(fetcher, GAME, 0)) == []


def test_menu_failures_and_ambiguous_rows_hold():
    broken = [
        StubFetcher({MENU_URL: None}),                                    # transport failure
        StubFetcher({MENU_URL: "not json at all"}),                       # 200 with junk
        StubFetcher({MENU_URL: json.dumps(ROWS + [{"articleId": "103"}])}),  # missing fields
        StubFetcher({MENU_URL: json.dumps(ROWS + [{"articleId": "101", "articleTitle": "X",
                                                   "createTime": "2026-12-03 10:00:00"}])}),  # id reuse
        StubFetcher({MENU_URL: json.dumps([ROWS[0] | {"articleTitle": "   "}])}),  # blank title
        StubFetcher({MENU_URL: json.dumps([ROWS[0] | {"createTime": "someday"}])}),  # unreadable time
        StubFetcher({MENU_URL: json.dumps(["row"])}, ),                   # non-dict row
        StubFetcher({MENU_URL: json.dumps([{"articleId": "9" * 33, "articleTitle": "T",
                                            "createTime": "2026-12-01 10:00:00"}])}),  # id too long
    ]
    for fetcher in broken:
        assert asyncio.run(bnb.discover_news(fetcher, GAME, 0)) is None
        assert asyncio.run(bnb.snapshot(fetcher, GAME)) is None


def test_detail_builds_the_item_from_the_family_shape():
    detail = {"articleId": 101, "articleTitle": "Burn Nor Blaze First Trailer | The Bythos Blast",
              "articleContent": '<p>Where unrest reigns, the last ember remains.</p>'
                                '<img src="https://official.nami-game.com/prod/web/nami/img/key.jpg"/>',
              "suggestCover": "https://official.nami-game.com/prod/web/nami/img/cover.jpg"}
    fetcher = StubFetcher({MENU_URL: json.dumps(ROWS),
                           f"{bnb.BASE}/{bnb.LANG}/article/101.json": detail})
    rows = asyncio.run(bnb.discover_news(fetcher, GAME, 0))
    item = asyncio.run(bnb.news_article(fetcher, GAME, rows[0]))
    assert item is not None and item.source == "burnnorblaze" and item.game == "burnnorblaze"
    assert item.id == "101" and item.title == "Burn Nor Blaze First Trailer | The Bythos Blast"
    assert item.published_ts == ts("2026-12-01 10:00:00") and item.author == "Kuro Games"
    assert item.url == bnb.SITE_ARTICLE.format("101")
    assert item.images == ["https://official.nami-game.com/prod/web/nami/img/cover.jpg"]
    kinds = [block["kind"] for block in item.article_blocks]
    assert "text" in kinds and "image" in kinds


def test_detail_validation_stays_fail_closed():
    rows = [{"id": "101", "ts": ts("2026-12-01 10:00:00"),
             "title": "Burn Nor Blaze First Trailer | The Bythos Blast"}]
    url = f"{bnb.BASE}/{bnb.LANG}/article/101.json"
    for responses in (
        {url: None},
        {url: []},                                                     # not a detail object
        {url: {"articleContent": ""}},                                 # empty content
        {url: {"articleContent": "<p>hello</p>", "articleId": 999}},   # id mismatch
        {url: {"articleId": 101, "articleTitle": "T"}},                # no content key
    ):
        assert asyncio.run(bnb.news_article(StubFetcher(responses), GAME, rows[0])) is None
    # A blank detail title falls back to the menu row's title, as in the
    # WuWa reader of the same JSON family.
    item = asyncio.run(bnb.news_article(StubFetcher(
        {url: {"articleContent": "<p>hello</p>", "articleTitle": ""}}), GAME, rows[0]))
    assert item is not None and item.title == rows[0]["title"]


if __name__ == "__main__":
    TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in TESTS:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed")
    sys.exit(1 if failed else 0)
