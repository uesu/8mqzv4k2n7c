"""Offline synthetic tests for the inactive Silver Palace listing snapshot."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamexpress.cards import news_payloads  # noqa: E402
from gamexpress.config import Game  # noqa: E402
from gamexpress.models import Item  # noqa: E402
from gamexpress.sources import silverpalace  # noqa: E402


def row(cid, day):
    return {"id": cid, "title": f"Official {cid}", "publish_date": day}


def page(number, total, rows):
    return {"code": 0, "data": {"current_page": str(number), "total_page": total, "list": rows}}


class Fetcher:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    async def get_json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0) if self.responses else None


def run(responses):
    f = Fetcher(responses)
    return asyncio.run(silverpalace.snapshot(f)), f


class SilverCandidateTests(unittest.TestCase):
    def test_unsorted_day_only_listing_scans_every_page_twice(self):
        p1 = page(1, 2, [row("01", "2026-10-01"), row("2", "2026-09-01")])
        p2 = page(2, 2, [row("3", "2026-11-01")])
        items, fetcher = run([p1, p2, p1, p2])
        self.assertEqual(items, [{"id": "01", "title": "Official 01", "date": "2026-10-01"},
                                 {"id": "2", "title": "Official 2", "date": "2026-09-01"},
                                 {"id": "3", "title": "Official 3", "date": "2026-11-01"}])
        self.assertEqual([call[1]["params"]["page"] for call in fetcher.calls], [1, 2, 1, 2])
        self.assertNotIn("ts", items[0])

    def test_detail_preserves_id_day_order_and_rejects_mismatches(self):
        candidate = {"id": "01", "title": "Official 01", "date": "2026-10-09"}
        data = {"id": "01", "title": "Official 01", "publish_date": "2026-10-09",
                "cover": "https://s.elementagames.com/official/image/a.jpg",
                "content": '<p>First</p><img src="https://s.elementagames.com/a.png"><p>Last</p>'}
        f = Fetcher([{"code": 0, "data": data}])
        found = asyncio.run(silverpalace.detail(f, candidate))
        self.assertEqual((found["id"], found["date"]), ("01", "2026-10-09"))
        self.assertEqual([b["kind"] for b in found["blocks"]], ["text", "image", "text"])
        self.assertIn("First", found["blocks"][0]["text"])
        self.assertIn("Last", found["blocks"][2]["text"])
        self.assertNotIn("ts", found)
        self.assertEqual(found["url"], "https://silverpalace.elementagames.com/en-us/newsDetail?id=01")
        self.assertEqual(f.calls[0][0], silverpalace.DETAIL)
        self.assertEqual(f.calls[0][1]["params"], {"lang": "en-us", "id": "01"})
        bad = (
            None, {"code": False, "data": data}, {"code": 1, "data": data},
            {"code": 0, "data": {**data, "id": "1"}},
            {"code": 0, "data": {**data, "publish_date": "2026-10-10"}},
            {"code": 0, "data": {**data, "title": "Different"}},
            {"code": 0, "data": {**data, "content": ""}},
            {"code": 0, "data": {**data, "content": "x" * (1024 * 1024 + 1)}},
            *({"code": 0, "data": {**data, "cover": url}} for url in (
                "https://evil.invalid/image.jpg", "https://s.elementagames.com.evil.invalid/x",
                "https://u@s.elementagames.com/x", "http://s.elementagames.com/x",
                "https://s.elementagames.com:444/x", "https://s.elementa\ngames.com/x",
                "https://s.elementagames.com/x#fragment")),
        )
        for response in bad:
            with self.subTest(response=str(response)[:160]):
                self.assertIsNone(asyncio.run(silverpalace.detail(Fetcher([response]), candidate)))
        f = Fetcher([])
        self.assertIsNone(asyncio.run(silverpalace.detail(f, {**candidate, "id": "../1"})))
        self.assertEqual(f.calls, [])

    def test_item_adapter_allows_no_cover_but_not_a_foreign_one(self):
        candidate = {"id": "1", "title": "Official 1", "date": "2026-10-09"}
        data = {"id": "1", "title": "Official 1", "publish_date": "2026-10-09",
                "cover": "", "content": '<p>Watch https://youtu.be/ELC4r7fbKEQ</p>'}
        game = Game(key="silverpalace", name="Silver Palace", short="Silver", enabled=False, color=0)
        fetcher = Fetcher([{"code": 0, "data": data}])
        item = asyncio.run(silverpalace.news_article(fetcher, game, candidate))
        self.assertEqual(item.images, [])
        self.assertEqual(item.published_ts, 0)
        self.assertEqual(item.source, "silverpalace")
        self.assertFalse(fetcher.calls[0][1]["allow_redirects"])
        data["cover"] = "https://evil.example/x.jpg"
        self.assertIsNone(asyncio.run(silverpalace.news_article(Fetcher([{"code": 0, "data": data}]), game, candidate)))

    def test_identical_cover_bytes_are_removed_but_body_and_different_media_are_preserved(self):
        cover = "https://s.elementagames.com/official/image/cover.jpg"
        body = "https://s.elementagames.com/official/image/body.jpg"
        game = Game(key="silverpalace", name="Silver Palace", short="Silver", enabled=False, color=0)
        item = Item(source="silverpalace", game="silverpalace", id="7", title="Official",
                    url="https://silverpalace.elementagames.com/en-us/newsDetail?id=7", text="", published_ts=0,
                    images=[cover], article_blocks=[{"kind": "image", "url": body},
                                                   {"kind": "text", "text": "Article text"}])

        class Response:
            def __init__(self, content, status=200, mime="image/jpeg"):
                self.content = self
                self.data, self.status, self.headers = content, status, {"Content-Type": mime}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def iter_chunked(self, size):
                yield self.data

        class Session:
            def __init__(self, bodies):
                self.bodies, self.calls = bodies, []

            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return self.bodies[url]

        same = Session({cover: Response(b"same contents"), body: Response(b"same contents")})
        result = asyncio.run(silverpalace.without_duplicate_leading_cover(type("F", (), {"session": same})(), item))
        self.assertEqual(result.images, [])
        self.assertEqual(item.images, [cover])  # no mutation of the source item
        self.assertEqual(result.article_blocks, item.article_blocks)
        self.assertEqual(len(same.calls), 2)
        self.assertTrue(all(kwargs["allow_redirects"] is False for _, kwargs in same.calls))
        pages = news_payloads(game, result, expand_full=True)
        galleries = [entry["media"]["url"] for page in pages for box in page["components"]
                     for child in box["components"] if child["type"] == 12 for entry in child["items"]]
        self.assertEqual(galleries, [body])
        for response in (Response(b"different"), Response(b"same contents", status=302),
                         Response(b"same contents", mime="text/html"), Response(b"x" * (8 * 1024 * 1024 + 1))):
            with self.subTest(status=response.status, size=len(response.data)):
                different = Session({cover: Response(b"same contents"), body: response})
                result = asyncio.run(silverpalace.without_duplicate_leading_cover(
                    type("F", (), {"session": different})(), item))
                self.assertIs(result, item)

    def test_duplicate_check_is_scoped_and_never_fetches_untrusted_or_nonleading_media(self):
        cover = "https://s.elementagames.com/official/image/cover.jpg"
        item = Item(source="silverpalace", game="silverpalace", id="7", title="Official",
                    url="https://silverpalace.elementagames.com/en-us/newsDetail?id=7", text="", published_ts=0,
                    images=[cover], article_blocks=[{"kind": "image", "url": "https://example.invalid/other.jpg"}])
        self.assertIs(asyncio.run(silverpalace.without_duplicate_leading_cover(object(), item)), item)
        item.article_blocks = [{"kind": "text", "text": "Intro"}, {"kind": "image", "url": cover}]
        self.assertIs(asyncio.run(silverpalace.without_duplicate_leading_cover(object(), item)), item)
        item.article_blocks = [{"kind": "image", "url": cover}]
        self.assertIs(asyncio.run(silverpalace.without_duplicate_leading_cover(object(), item)), item)

    def test_invalid_incomplete_or_mutating_walks_fail_closed(self):
        one = page(1, 2, [row("1", "2026-01-01")])
        two = page(2, 2, [row("2", "2026-01-02")])
        cases = (
            [], [None], [{"code": False, "data": {}}],
            [page(1, 31, [row("1", "2026-01-01")])],
            [page(1, 1, [])],
            [page(1, 1, [row("1", "2026-02-30")])],
            [page(1, 1, [row("../1", "2026-01-01")])],
            [one], [one, page(2, 3, [row("2", "2026-01-02")])],
            [one, page(2, 2, [row("1", "2026-01-02")])],
            [one, two, one, page(2, 2, [row("3", "2026-01-02")])],
            [page(1, 2, [row("1", "2026-01-01"), row("2", "2026-01-01")]),
             page(2, 2, [row("3", "2026-01-01"), row("4", "2026-01-01"), row("5", "2026-01-01")])],
        )
        for responses in cases:
            with self.subTest(responses=responses):
                self.assertIsNone(run(responses)[0])

class SilverTableTests(unittest.TestCase):
    @staticmethod
    def table(rows):
        return '<table><tbody>' + ''.join('<tr>' + ''.join('<td>' + cell + '</td>' for cell in r)
                                         + '</tr>' for r in rows) + '</tbody></table>'

    def test_article_328_reconstructed_shape_full_fidelity_and_pagination(self):
        import json
        import re
        from collections import Counter

        from gamexpress.cards import validate_payload

        fixture = json.loads((ROOT / 'tests/fixtures/silverpalace/penalties_328_reconstruction.json').read_text())
        self.assertIn('NOT a raw', fixture['provenance'])
        game = Game(key='silverpalace', name='Silver Palace', short='Silver', enabled=False, color=0)
        item = asyncio.run(silverpalace.news_article(Fetcher([fixture['response']]), game, fixture['row']))
        self.assertIsNotNone(item)
        body = '\n\n'.join(b['text'] for b in item.article_blocks)
        self.assertEqual(body.count('- **UID:**'), 81)
        self.assertEqual(body.count('**Ban Duration:** Permanent'), 73)
        self.assertEqual(body.count('**Ban Duration:** 30 d'), 8)
        self.assertEqual(re.findall(r'\d{2}(?:\\\*){6}\d{2}', body),
                         [r['UID'].replace('*', r'\*') for r in fixture['records']])
        # Duplicate masked UIDs are separate publisher entries, never identities to merge.
        self.assertGreater(Counter(r['UID'] for r in fixture['records'])['36******07'], 1)
        for paragraph in fixture['prose_before'] + [fixture['prose_after']]:
            self.assertIn(paragraph, body)
        pages = news_payloads(game, item, expand_full=True)
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(not validate_payload(p) for p in pages))
        texts = '\n'.join(c.get('content', '') for p in pages for box in p['components']
                          for c in box.get('components', []))
        self.assertNotIn('Excerpt', texts)
        self.assertIn(fixture['prose_before'][-1] + '\n\n- **UID:**', texts)
        self.assertIn('**Ban Duration:** 30 d\n\n' + fixture['prose_after'], texts)
        self.assertNotIn('follows:-', texts)
        self.assertNotIn('30 dWe urge', texts)
        self.assertIn(fixture['prose_after'], texts)
        self.assertEqual(re.findall(r'\d{2}(?:\\\*){6}\d{2}', texts),
                         [r['UID'].replace('*', r'\*') for r in fixture['records']])
        self.assertTrue(all(p['allowed_mentions'] == {'parse': []} for p in pages))

    def test_article_328_owner_polish_bodies_match_requested_pages(self):
        """Pin the owner-confirmed article328 polish against the shared renderer.

        Restores the payload regression the retired candidate-revision tests carried:
        both the pre-fix boundary loss (observed pages) and the requested bodies must
        still reproduce from the surviving silver reader + ``news_payloads``. Uses only
        live modules — the candidate delivery/revision machinery is gone.
        """
        import copy
        import json

        fixture = json.loads((ROOT / 'tests/fixtures/silverpalace/penalties_328_reconstruction.json').read_text())
        exported = json.loads((ROOT / 'tests/fixtures/silverpalace/penalties_328_refinements.json').read_text())
        game = Game(key='silverpalace', name='Silver Palace', short='Silver', enabled=False, color=0)
        item = asyncio.run(silverpalace.news_article(Fetcher([fixture['response']]), game, fixture['row']))
        original = copy.deepcopy(item)
        for block in original.article_blocks:
            if block['kind'] == 'text':
                block['text'] = block['text'].strip()  # reproduce the pre-fix boundary loss

        def bodies(payloads):
            return [max((c.get('content', '') for box in page['components']
                         for c in box.get('components', [])), key=len).strip() for page in payloads]

        old_pages = news_payloads(game, original, expand_full=True)
        pages = news_payloads(game, item, expand_full=True)
        self.assertEqual((len(old_pages), len(pages)), (3, 3))
        # Exact owner-exported reproduction and requested polish, modulo page-edge whitespace.
        self.assertEqual(bodies(old_pages), [body.strip() for body in exported['observed_body_pages']])
        self.assertEqual(bodies(pages), [body.strip() for body in exported['requested_body_pages']])
        self.assertNotEqual(bodies(old_pages), bodies(pages))

    def test_headers_empty_cells_links_emphasis_and_source_order(self):
        from gamexpress.textutil import news_blocks

        for header in ('<thead><tr><td>UID</td><td>Reason</td></tr></thead>',
                       '<tr><th>UID</th><th>Reason</th></tr>',
                       '<tr><td><b>UID</b></td><td><strong>Reason</strong></td></tr>'):
            with self.subTest(header=header):
                raw = ('<p>Before</p><table>' + header + '<tbody><tr><td>12******34</td><td>'
                       '<a href="https://example.com/r?a=1&amp;b=2"><em>Policy</em></a><br/>@everyone'
                       '</td></tr><tr><td>X</td><td></td></tr></tbody></table><p>After</p>')
                blocks = news_blocks(raw, readable_tables=True)
                self.assertEqual(len(blocks), 3)
                self.assertEqual(blocks[0]['text'], 'Before')
                self.assertEqual(blocks[-1]['text'], 'After')
                self.assertIn(r'**UID:** 12\*\*\*\*\*\*34', blocks[1]['text'])
                self.assertIn('[_Policy_](https://example.com/r?a=1&b=2)', blocks[1]['text'])
                self.assertIn('**Reason:** —', blocks[1]['text'])
                self.assertIn('@everyone', blocks[1]['text'])  # payload disallows mentions
        raw = self.table([['A', '', 'C'], ['D', 'E', 'F']])
        self.assertEqual(news_blocks(raw, readable_tables=True)[0]['text'].strip(), '- A · — · C\n\n- D · E · F')
        header_only = '<table><tr><th>UID</th><th>Reason</th></tr></table>'
        self.assertEqual(news_blocks(header_only, readable_tables=True)[0]['text'].strip(), 'UID · Reason')

    def test_table_boundaries_survive_shared_renderer_for_every_game_and_delivery_mode(self):
        from gamexpress.cards import validate_payload
        from gamexpress.textutil import news_blocks

        table = self.table([['UID', 'Ban Reasons', 'Ban Duration'], ['46******35', 'Tools', '30 d']])
        for key in ('silverpalace', 'nte', 'endfield', 'burnnorblaze', 'genshin', 'starrail', 'zzz', 'wuwa'):
            game = Game(key=key, name=key, short=key, enabled=False, color=0)
            for expanded in (False, True):
                for raw in ('Lead:' + table + 'Closing.', '<p>Lead:</p>' + table + '<p>Closing.</p>',
                            table + table, table, '<img src="https://example.com/a.png">' + table + 'Closing.'):
                    with self.subTest(game=key, expanded=expanded, raw=raw[:40]):
                        blocks = news_blocks(raw, readable_tables=True)
                        item = Item(source=key, game=key, id='1', title='Official table',
                                    url='https://example.com/1', text='', published_ts=0, article_blocks=blocks)
                        pages = news_payloads(game, item, expand_full=expanded)
                        self.assertTrue(all(not validate_payload(page) for page in pages))
                        body = '\n'.join(c.get('content', '') for page in pages for box in page['components']
                                         for c in box.get('components', []))
                        if 'Lead:' in raw:
                            self.assertIn('Lead:\n\n- **UID:**', body)
                        if 'Closing.' in raw:
                            self.assertIn('30 d\n\nClosing.', body)
                        self.assertNotIn('Lead:-', body)
                        self.assertNotIn('30 dClosing', body)
                        self.assertNotIn('30 d- ', body)

    def test_repeated_headers_stack_without_deduplicating_and_empty_half_row(self):
        from gamexpress.textutil import news_blocks

        raw = self.table([['<b>UID</b>', '<b>Reason</b>'] * 2,
                          ['same', 'reason', 'same', 'reason'], ['last', '30 d', '', '']])
        self.assertEqual(news_blocks(raw, readable_tables=True)[0]['text'].strip(),
                         '- **UID:** same · **Reason:** reason\n\n'
                         '- **UID:** same · **Reason:** reason\n\n- **UID:** last · **Reason:** 30 d')

    def test_plain_cms_penalty_header_is_recognized_without_guessing_other_headers(self):
        from gamexpress.textutil import news_blocks

        raw = self.table([['UID', 'Ban Reasons', 'Ban Duration'] * 2,
                          ['one', 'reason', 'Permanent', 'two', 'reason', '30 d']])
        self.assertEqual(news_blocks(raw, readable_tables=True)[0]['text'].strip(),
                         '- **UID:** one · **Ban Reasons:** reason · **Ban Duration:** Permanent\n\n'
                         '- **UID:** two · **Ban Reasons:** reason · **Ban Duration:** 30 d')

    def test_unsupported_or_malformed_tables_fail_closed_at_adapter(self):
        cases = [
            '<table><tr><td>x</td></tr>', '<table></table>',
            self.table([['x', 'y'], ['z']]),
            '<table><tr><td colspan="2">x</td></tr></table>',
            '<table><tr><td rowspan="0">x</td></tr></table>',
            '<table><caption>caption</caption><tr><td>x</td></tr></table>',
            '<table>unassociated<tr><td>x</td></tr></table>',
            '<table><td>no row</td></table>', '<table><tr><td>x</th></tr></table>',
            '<table><tr><td><b>x</td></b></tr></table>',
            self.table([['<table><tr><td>nested</td></tr></table>']]),
            self.table([['<img src="bad">']]), self.table([['<img src="https://example.com/x.png"/>']]),
            self.table([['<video src="https://example.com/x.mp4"></video>']]),
            self.table([['<iframe src="https://example.com"></iframe>']]),
            self.table([['<script>hidden</script>']]), self.table([['<style>hidden</style>']]),
            self.table([['<ul><li>list</li></ul>']]), self.table([['x'] * 33]),
            self.table([['x']] * 1025),
        ]
        for content in cases:
            with self.subTest(content=content[:100]):
                candidate = {'id': '1', 'title': 'Official', 'date': '2026-12-15'}
                data = {'id': '1', 'title': 'Official', 'publish_date': '2026-12-15', 'content': content}
                self.assertIsNone(asyncio.run(silverpalace.detail(Fetcher([{'code': 0, 'data': data}]), candidate)))

    def test_default_and_nte_paths_unchanged_and_plain_html_helper_intact(self):
        from gamexpress.textutil import html_to_text, news_blocks

        raw = self.table([['A', 'B'], ['C', 'D']])
        self.assertEqual(news_blocks(raw), [{'kind': 'text', 'text': 'AB\n\nCD'}])
        self.assertEqual(news_blocks(raw, join_table_cells=True), [{'kind': 'text', 'text': 'A, B\n\nC, D'}])
        self.assertEqual(html_to_text('<p>Hello <strong>world</strong></p>')[0], 'Hello world')
        self.assertEqual(news_blocks('<script><table>ignored</table></script><p>Visible</p>',
                                     readable_tables=True), [{'kind': 'text', 'text': 'Visible'}])


if __name__ == "__main__":
    unittest.main()
