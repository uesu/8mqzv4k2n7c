"""Offline contract tests for the unregistered Endfield reader (synthetic fixtures)."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamexpress.cards import news_payloads, validate_payload  # noqa: E402
from gamexpress.config import Game  # noqa: E402
from gamexpress.sources import endfield  # noqa: E402


def row(cid, timestamp):
    return {"cid": cid, "title": "Official notice " + cid, "displayTime": timestamp}


def page(number, rows, total):
    return {"code": 0, "data": {"current": number, "pageSize": 20, "total": total, "list": rows}}


def check_unmatched_source_brackets_are_literal_but_links_remain_valid():
    from gamexpress.cards import _split_expanded_text
    from gamexpress.sources.endfield import _escape_unmatched_brackets

    source = "[A](https://example.test/) then Details] and [unfinished"
    escaped = _escape_unmatched_brackets(source)
    assert escaped == r"[A](https://example.test/) then Details\] and \[unfinished"
    assert _escape_unmatched_brackets(escaped) == escaped
    assert _escape_unmatched_brackets(r"\[literal\] [ok]") == r"\[literal\] [ok]"
    assert _split_expanded_text(("normal paragraph\n\n" * 300) + escaped, 3500) is not None


class Fetcher:
    def __init__(self, pages, detail=None):
        self.pages, self.detail, self.calls = pages, detail, []

    async def get_json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url == endfield.BASE:
            return self.pages.get(kwargs["params"]["page"])
        return self.detail


def run(coro):
    return asyncio.run(coro)


class EndfieldCandidateTests(unittest.TestCase):
    def test_complete_paginated_listing_does_not_stop_at_old_or_sticky(self):
        first = [row(f"{i:04d}", 100 if i == 0 else 300) for i in range(20)]
        second = [row("0020", 400)]
        fetcher = Fetcher({1: page(1, first, 21), 2: page(2, second, 21)})
        found = run(endfield.discover_news(fetcher, SimpleNamespace(key="endfield"), 200))
        self.assertEqual(len(found), 20)
        self.assertEqual(found[-1], {"id": "0020", "ts": 400, "title": "Official notice 0020"})
        self.assertEqual([call[1]["params"]["page"] for call in fetcher.calls], [1, 2])
        self.assertEqual(fetcher.calls[0][1]["params"]["code"], "arknights_endfield_official")

    def test_fail_closed_on_incomplete_drift_duplicates_and_bad_shapes(self):
        first = [row(str(i), 300) for i in range(20)]
        for pages in (
            {1: page(1, first, 21)},
            {1: page(1, first, 21), 2: page(2, [row("20", 300)], 22)},
            {1: page(1, first, 21), 2: page(2, [row("0", 300)], 21)},
            {1: page(1, [row("1", True)], 1)},
            {1: page(1, [row("../a", 300)], 1)},
            {1: page(1, [], 1)},
            {1: page(1, first, 401)},
            {1: {"code": False, "data": {}}},
        ):
            with self.subTest(pages=pages):
                self.assertIsNone(run(endfield.discover_news(Fetcher(pages), None, 0)))
        self.assertEqual(run(endfield.discover_news(Fetcher({1: page(1, [], 0)}), None, 0)), [])

    def test_complete_snapshot_rechecks_and_holds_on_drift(self):
        class ChangingFetcher:
            def __init__(self, pages):
                self.pages = iter(pages)
                self.calls = []

            async def get_json(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return next(self.pages, None)

        first = page(1, [row("001", 300)], 1)
        fetcher = ChangingFetcher([first, first])
        result = run(endfield.snapshot(fetcher, None))
        self.assertEqual(result, [{"id": "001", "ts": 300, "title": "Official notice 001"}])
        self.assertTrue(all(call[1]["allow_redirects"] is False for call in fetcher.calls))
        changed = page(1, [row("002", 300)], 1)
        self.assertIsNone(run(endfield.snapshot(ChangingFetcher([first, changed]), None)))
        self.assertIsNone(run(endfield.snapshot(ChangingFetcher([first, None]), None)))

    def test_reader_and_renderer_preserve_trailer_and_media_order_in_synthetic_examples(self):
        game = Game(key="endfield", name="Endfield", short="Endfield", enabled=False, color=0)
        url = "https://web-static.hg-cdn.com/upload/image/"
        cases = (
            ("0766", '<p>Before</p><iframe src="https://www.youtube.com/embed/Yt7eUS1X0Ec"></iframe><p>After</p>'),
            ("1340", f'<p>Before</p><img src="{url}example.gif"><p>Middle</p>'
                     f'<img src="{url}example.png"><p>After</p>'),
            ("3840", "".join(f'<p>Caption {i}</p><img src="{url}{i}.png">' for i in range(50))),
        )
        for cid, html in cases:
            with self.subTest(cid=cid):
                detail = {"code": 0, "data": {"cid": cid, "displayTime": 300,
                          "title": "Example", "data": html}}
                item = run(endfield.news_article(Fetcher({}, detail), game, {"id": cid, "ts": 300}))
                pages = news_payloads(game, item)
                self.assertTrue(all(not validate_payload(p) for p in pages))
                children = [c for p in pages for container in p["components"]
                            for c in container.get("components", [])]
                texts = [c.get("content", "") for c in children if c["type"] == 10]
                media = [i["media"]["url"] for c in children if c["type"] == 12 for i in c["items"]]
                if cid == "0766":
                    self.assertEqual(len(pages), 1)
                    self.assertIn("https://www.youtube.com/watch?v=Yt7eUS1X0Ec", texts)
                    self.assertLess(texts.index("Before"), texts.index("https://www.youtube.com/watch?v=Yt7eUS1X0Ec"))
                    self.assertLess(texts.index("https://www.youtube.com/watch?v=Yt7eUS1X0Ec"), texts.index("After"))
                elif cid == "1340":
                    self.assertEqual(media, [url + "example.gif", url + "example.png"])
                else:
                    self.assertEqual(media, [url + str(i) + ".png" for i in range(50)])
                    self.assertGreater(len(pages), 1)
                    self.assertFalse(any("**Excerpt" in t for t in texts))

    def test_detail_preserves_leading_zero_body_order_and_rejects_mismatch(self):
        detail = {"code": 0, "data": {"cid": "0740", "displayTime": 300, "title": "Update",
                 "cover": "https://web-static.hg-cdn.com/test.jpg",
                 "data": '<p>Hello <b>friend</b></p><img src="https://web-static.hg-cdn.com/a.png"><p>Goodbye</p>'}}
        fetcher = Fetcher({}, detail)
        item = run(endfield.news_article(fetcher, SimpleNamespace(key="endfield"), {"id": "0740", "ts": 300}))
        self.assertEqual(item.url, "https://endfield.gryphline.com/en-us/news/0740")
        self.assertEqual(item.images, ["https://web-static.hg-cdn.com/test.jpg"])
        self.assertEqual([b["kind"] for b in item.article_blocks], ["text", "image", "text"])
        self.assertIn("Hello", item.article_blocks[0]["text"])
        self.assertIn("Goodbye", item.article_blocks[2]["text"])
        self.assertEqual(fetcher.calls[0][0], endfield.BASE + "/0740")
        self.assertIsNone(run(endfield.news_article(fetcher, None, {"id": "0740", "ts": 301})))
        self.assertIsNone(run(endfield.news_article(fetcher, None, {"id": "../0740", "ts": 300})))
        detail["data"]["data"] = ""
        self.assertIsNone(run(endfield.news_article(fetcher, None, {"id": "0740", "ts": 300})))


def check_feature2_official_endfield_code_reader_uses_existing_validated_api():
    """Reconstructed publisher article shape, fetched offline via real readers and parser."""
    from datetime import datetime, timezone

    from gamexpress.codeposter import gate, group_hits
    from gamexpress.sources.endfield_codes import fetch_codes

    published = 1791334800  # publisher's observed 3838 displayTime
    now = int(datetime(2026, 10, 7, 2, tzinfo=timezone.utc).timestamp())  # after publisher displayTime
    expiry = int(datetime(2026, 11, 25, 15, 59, 59, tzinfo=timezone.utc).timestamp())
    title = "Steam Wishlist Milestone Reached: 300,000 and Counting!"
    content = (
        '<p>Dear Endministrator, thank you.</p><p><strong>▼// Redemption Code</strong></p>'
        '<p>ENDFIELDSTEAM</p><p><strong>▼// Reward Details</strong></p><p>T-Creds ×8,000</p>'
        '<p><strong>▼// Redemption Time</strong></p>'
        '<p>Asia Server: Oct. 6, 2026 at 19:30 – Nov. 25, 2026 at 23:59 (UTC+8)</p>'
        '<p>Americas / Europe Server: Oct. 6, 2026 at 06:30 – Nov. 25, 2026 at 10:59 (UTC-5)</p>'
    )
    listing = page(1, [{"cid": "3838", "title": title, "displayTime": published}], 1)
    detail = {"code": 0, "data": {"cid": "3838", "title": title, "displayTime": published, "data": content}}
    fetcher = Fetcher({1: listing}, detail)
    hits = run(fetch_codes(fetcher, now=now))
    assert len(hits) == 1
    hit = hits[0]
    assert (hit.code, hit.source, hit.verified, hit.expired, hit.expires_at, hit.url) == (
        "ENDFIELDSTEAM", "endfield_official", True, False, expiry,
        "https://endfield.gryphline.com/en-us/news/3838")
    assert gate(group_hits(hits, now)["ENDFIELDSTEAM"]) == (True, "active source report (redemption unverified)")
    assert len(fetcher.calls) == 3  # two equal listing walks, then one validated detail
    assert all(call[1]["allow_redirects"] is False for call in fetcher.calls)
    assert all(call[1]["params"]["code"] == "arknights_endfield_official" for call in fetcher.calls)

    # Detail identity, deadline ambiguity, restriction, and failure cannot become official hits.
    wrong_detail = {"code": 0, "data": {**detail["data"], "cid": "9999"}}
    assert run(fetch_codes(Fetcher({1: listing}, wrong_detail), now=now)) is None
    ambiguous = {"code": 0, "data": {**detail["data"], "data": content.replace("10:59 (UTC-5)", "11:59 (UTC-5)")}}
    assert run(fetch_codes(Fetcher({1: listing}, ambiguous), now=now)) == []
    limited = {"code": 0, "data": {**detail["data"], "data": content + "<p>PC only</p>"}}
    assert run(fetch_codes(Fetcher({1: listing}, limited), now=now)) == []
    assert run(fetch_codes(Fetcher({}, detail), now=now)) is None
    assert run(fetch_codes(fetcher, now=now, lookback_hours=169)) is None


def check_feature2_official_endfield_reader_budget_and_unavailable_detail():
    from gamexpress.sources.endfield_codes import fetch_codes

    now = 1_800_000_000
    rows = [{"cid": str(i), "title": "Notice " + str(i), "displayTime": now - 10} for i in range(25)]
    fetcher = Fetcher({1: page(1, rows[:20], 25), 2: page(2, rows[20:], 25)})
    assert run(fetch_codes(fetcher, now=now)) is None
    assert len(fetcher.calls) == 4  # over budget: no detail calls or partial results
    fetcher = Fetcher({1: page(1, [rows[0]], 1)}, None)
    assert run(fetch_codes(fetcher, now=now)) is None
    assert len(fetcher.calls) == 3

    class DriftingFetcher:
        def __init__(self):
            self.calls = []

        async def get_json(self, url, **kwargs):
            self.calls.append(url)
            return page(1, [rows[len(self.calls) - 1]], 1)

    drift = DriftingFetcher()
    assert run(fetch_codes(drift, now=now)) is None
    assert len(drift.calls) == 2  # disagreeing listing walks never fetch a detail


def check_official_code_reader_does_not_process_future_dated_articles():
    from gamexpress.sources.endfield_codes import fetch_codes

    now = 1_800_000_000
    rows = [row("100", now - 1), row("101", now + 1)]

    class DetailsFetcher(Fetcher):
        async def get_json(self, url, **kwargs):
            if url == endfield.BASE:
                return await super().get_json(url, **kwargs)
            self.calls.append((url, kwargs))
            cid = url.rsplit("/", 1)[-1]
            record = next(r for r in rows if r["cid"] == cid)
            token = "Current123" if cid == "100" else "Future123"
            return {"code": 0, "data": {**record, "data": f"<p>Redeem Code: {token}</p>"}}

    fetcher = DetailsFetcher({1: page(1, rows, 2)})
    hits = run(fetch_codes(fetcher, now=now))
    assert [h.code for h in hits] == ["Current123"]
    assert len(fetcher.calls) == 3 and fetcher.calls[-1][0].endswith("/100")
    fetcher = DetailsFetcher({1: page(1, rows, 2)})
    hits = run(fetch_codes(fetcher, now=now + 1))
    assert {h.code for h in hits} == {"Current123", "Future123"}
    assert len(fetcher.calls) == 4
    # A larger clock discrepancy still invalidates the whole snapshot.
    rows[1]["displayTime"] = now + 3601
    fetcher = DetailsFetcher({1: page(1, rows, 2)})
    assert run(fetch_codes(fetcher, now=now)) is None and len(fetcher.calls) == 2


class EndfieldFeature2Tests(unittest.TestCase):
    def test_unmatched_source_brackets_are_literal_but_links_remain_valid(self):
        check_unmatched_source_brackets_are_literal_but_links_remain_valid()

    def test_official_code_reader_uses_existing_validated_api(self):
        check_feature2_official_endfield_code_reader_uses_existing_validated_api()

    def test_official_code_reader_budget_and_unavailable_detail(self):
        check_feature2_official_endfield_reader_budget_and_unavailable_detail()

    def test_official_code_reader_holds_future_articles_until_their_timestamp(self):
        check_official_code_reader_does_not_process_future_dated_articles()


if __name__ == "__main__":
    unittest.main()
