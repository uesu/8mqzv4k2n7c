"""Burn Nor Blaze reader: nami JSON family, first published article, fail-closed."""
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
     "startTime": "2026-12-01 10:00:00", "categoryTag": 1},
    {"articleId": "102", "articleTitle": "Burn Nor Blaze Concept Trailer | The Exusti",
     "startTime": "2026-12-02 12:30:00", "categoryTag": 1},
]


def test_games_json_entry_is_a_disabled_prelaunch_draft():
    game = GAME
    assert game.key == "burnnorblaze" and game.name == "Burn Nor Blaze"
    assert game.enabled is False and game.released is False
    assert game.x_accounts == ["BurnNorBlaze_EN"]


def test_missing_or_wrong_host_xml_holds_instead_of_claiming_empty():
    fetcher = StubFetcher({MENU_URL: '<?xml version="1.0"?><Error><Code>NoSuchKey</Code></Error>'})
    assert asyncio.run(bnb.discover_news(fetcher, GAME, 0)) is None
    assert fetcher.calls == [MENU_URL]
    assert asyncio.run(bnb.snapshot(fetcher, GAME)) is None


def test_menu_bare_array_rows_are_read_and_sorted():
    fetcher = StubFetcher({MENU_URL: json.dumps(ROWS)})
    rows = asyncio.run(bnb.discover_news(fetcher, GAME, 0))
    assert [r["id"] for r in rows] == ["101", "102"]
    assert rows[0]["ts"] == ts("2026-12-01 10:00:00")
    assert rows[1]["title"] == "Burn Nor Blaze Concept Trailer | The Exusti"
    # The `since` floor applies, and the two-scan snapshot must agree.
    assert [r["id"] for r in asyncio.run(bnb.discover_news(fetcher, GAME, rows[1]["ts"]))] == ["102"]
    assert [r["id"] for r in asyncio.run(bnb.snapshot(fetcher, GAME))] == ["101", "102"]


def test_menu_dict_holds_instead_of_suppressing_discovery():
    # Do not treat malformed or changed data as a successful empty listing.
    fetcher = StubFetcher({MENU_URL: json.dumps({"article": ROWS})})
    assert asyncio.run(bnb.discover_news(fetcher, GAME, 0)) is None


def test_menu_failures_and_ambiguous_rows_hold():
    broken = [
        StubFetcher({MENU_URL: None}),                                    # transport failure
        StubFetcher({MENU_URL: "not json at all"}),                       # 200 with junk
        StubFetcher({MENU_URL: json.dumps(ROWS + [{"articleId": "103"}])}),  # missing fields
        StubFetcher({MENU_URL: json.dumps(ROWS + [{"articleId": "101", "articleTitle": "X",
                                                   "startTime": "2026-12-03 10:00:00"}])}),  # id reuse
        StubFetcher({MENU_URL: json.dumps([ROWS[0] | {"articleTitle": "   "}])}),  # blank title
        StubFetcher({MENU_URL: json.dumps([ROWS[0] | {"startTime": "someday"}])}),  # unreadable time
        StubFetcher({MENU_URL: json.dumps(["row"])}, ),                   # non-dict row
        StubFetcher({MENU_URL: json.dumps([{"articleId": "9" * 33, "articleTitle": "T",
                                            "startTime": "2026-12-01 10:00:00"}])}),  # id too long
    ]
    for fetcher in broken:
        assert asyncio.run(bnb.discover_news(fetcher, GAME, 0)) is None
        assert asyncio.run(bnb.snapshot(fetcher, GAME)) is None


def test_detail_builds_the_item_from_the_family_shape():
    detail = {"articleId": 101, "gameId": "G291-en", "startTime": "2026-12-01 10:00:00", "articleTitle": "Burn Nor Blaze First Trailer | The Bythos Blast",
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
        {url: {"articleId": 101, "gameId": "G291-en", "startTime": "2026-12-01 10:00:00",
               "articleContent": "<p>hello</p>", "articleTitle": ""}}), GAME, rows[0]))
    assert item is not None and item.title == rows[0]["title"]


def captured():
    """Exact English publisher bodies from read-only run47747279339, Dec7."""
    base = ROOT / "tests" / "fixtures" / "bnb"
    return ((base / "article_menu.json").read_text(),
            json.loads((base / "article_5874.json").read_text()))


def test_actual_5874_discovery_detail_and_outgoing_card():
    from gamexpress.cards import news_payloads, validate_payload

    menu, detail = captured()
    fetcher = StubFetcher({MENU_URL: menu, f"{bnb.BASE}/en/article/5874.json": detail})
    rows = asyncio.run(bnb.snapshot(fetcher, GAME))
    assert rows == [{"id": "5874", "title": "A Letter from the Burn Nor Blaze Team",
                     "ts": ts("2026-12-07 12:00:00")}]
    item = asyncio.run(bnb.news_article(fetcher, GAME, rows[0]))
    assert item.url == "https://burnnorblaze.kurogames.com/en/news/5874"
    assert item.published_ts == ts("2026-12-07 12:00:00")
    assert fetcher.calls == [MENU_URL, MENU_URL, f"{bnb.BASE}/en/article/5874.json"]
    assert item.images == []  # no invented cover; the body image is retained in order
    image = "https://official.nami-game.net/object/1796572800000/xwarfypfjlphtp5x33-1796615171959.jpg"
    blocks = item.article_blocks
    assert [b["kind"] for b in blocks] == ["text", "image"]
    assert "Thank you, Ignitus" in blocks[0]["text"]
    assert "Please check out the full letter in the image below!" in blocks[0]["text"]
    assert blocks[1]["url"] == image
    pages = news_payloads(GAME, item, expand_full=True)
    assert pages and all(not validate_payload(p) for p in pages)
    outgoing = json.dumps(pages)
    assert item.title in outgoing and item.url in outgoing and image in outgoing
    assert "Thank you, Ignitus" in outgoing and "Excerpt" not in outgoing
    assert all(p["allowed_mentions"] == {"parse": []} for p in pages)


def test_actual_5874_rejects_changed_identity_language_or_schedule():
    menu, detail = captured()
    row = asyncio.run(bnb.discover_news(StubFetcher({MENU_URL: menu}), GAME, 0))[0]
    url = f"{bnb.BASE}/en/article/5874.json"
    for delta in ({"articleId": True}, {"articleId": None}, {"articleId": 5875},
                  {"gameId": "G291-zh"}, {"gameId": None},
                  {"startTime": "2026-12-07 11:46:38"}, {"startTime": None},
                  {"articleContent": ""}, {"articleContent": []}, {"articleContent": {"text": "x"}}):
        assert asyncio.run(bnb.news_article(StubFetcher({url: detail | delta}), GAME, row)) is None
    for aid in (True, -1, 0, 5874.0, "x", "1" * 33):
        data = json.loads(menu)
        data[0]["articleId"] = aid
        assert asyncio.run(bnb.discover_news(StubFetcher({MENU_URL: json.dumps(data)}), GAME, 0)) is None
    data = json.loads(menu)
    del data[0]["startTime"]
    assert asyncio.run(bnb.discover_news(StubFetcher({MENU_URL: json.dumps(data)}), GAME, 0)) is None


def test_timestamp_rejects_nonfinite_and_boolean_values():
    for value in (True, False, float("inf"), float("nan"), -1, 0, "9" * 5000, "١٢٣"):
        assert bnb._article_ts(value) is None
    assert bnb._article_ts(1796616000000) == ts("2026-12-07 12:00:00")
    assert bnb._article_ts("1796616000000") == ts("2026-12-07 12:00:00")


def test_snapshot_disagreement_holds_and_cache_key_is_minute_scoped():
    from unittest.mock import patch

    class Changing(StubFetcher):
        async def get_text(self, url, **kwargs):
            assert kwargs["params"] == {"t": 100}
            assert kwargs["allow_redirects"] is False
            assert "ok_statuses" not in kwargs  # missing menu no longer accepted
            self.calls.append(url)
            return json.dumps(ROWS) if len(self.calls) == 1 else "[]"

    fetcher = Changing({})
    with patch.object(bnb.time, "time", return_value=6001):
        assert asyncio.run(bnb.snapshot(fetcher, GAME)) is None
    assert fetcher.calls == [MENU_URL, MENU_URL]


def test_registered_bnb_real_adapter_checkpoint_send_and_replay():
    import copy
    from types import SimpleNamespace
    from unittest import TestCase
    from unittest.mock import AsyncMock, patch

    from gamexpress import candidate_news_delivery as delivery
    from gamexpress.config import load_settings

    menu, detail = captured()
    fetcher = StubFetcher({MENU_URL: menu, f"{bnb.BASE}/en/article/5874.json": detail})
    assert delivery.CANDIDATE_SOURCES["burnnorblaze"].module is bnb
    rows = asyncio.run(delivery.discover(fetcher, "burnnorblaze"))
    route = "e" * 16
    empty = {"version": 1, "source": "burnnorblaze", "route": route,
             "posted": {}, "pending": [], "partial": None}
    queue = delivery.ingest("burnnorblaze", route, empty, rows)
    saved, sends = [], []

    async def checkpoint(record):
        saved.append(copy.deepcopy(record))
        return True

    async def render(row):
        return await delivery.render_candidate(fetcher, load_settings({}), "burnnorblaze", row)

    async def send(page):
        assert saved[-1]["partial"]["inflight"] is True
        sends.append(page)
        return SimpleNamespace(ok=True, ambiguous=False, message_id="123456789")

    async def run(record, when):
        return await delivery.deliver_oldest(record, "burnnorblaze", route, as_of=when,
                                              checkpoint=checkpoint, render=render, send=send)

    with patch("gamexpress.media.news_media_available", new_callable=AsyncMock, return_value=True):
        with TestCase().assertRaisesRegex(delivery.DeliveryHold, "future-dated"):
            asyncio.run(run(queue, rows[0]["ts"] - 1))
        assert not sends and not saved
        done = asyncio.run(run(queue, rows[0]["ts"]))
        assert done["posted"]["5874"]["messages"] == ["123456789"]
        assert done["pending"] == [] and done["partial"] is None
        replay = delivery.ingest("burnnorblaze", route, done, rows)
        assert asyncio.run(run(replay, rows[0]["ts"])) == done
        assert len(sends) == 1 and saved[-1] == done
        assert "https://burnnorblaze.kurogames.com/en/news/5874" in json.dumps(sends[0])


def test_bnb_addition_preserves_old_sources_and_unrelated_state():
    import copy
    from unittest import TestCase

    from gamexpress import candidate_news_checkpoint as checkpoint
    from gamexpress import candidate_news_delivery as delivery

    routes = {source: str(i + 1) * 16 for i, source in enumerate(sorted(delivery.SOURCES))}
    records = {source: {"version": 1, "source": source, "route": routes[source],
                        "posted": {"99": {"messages": ["123"], "signature": "a" * 64}},
                        "pending": [], "partial": None}
               for source in delivery.SOURCES - {"burnnorblaze"}}
    before = {"schema": 1, "candidate_news_storage": "shared-v1", "candidate_news": records,
              "youtube": {"preserve": True}, "news": {"existing": True}}
    result = checkpoint.prepare_candidate_source_addition(json.dumps(before), routes, "burnnorblaze", storage="shared")
    assert {k: v for k, v in result.items() if k != "candidate_news"} == {
        k: v for k, v in before.items() if k != "candidate_news"}
    assert all(result["candidate_news"][key] == value for key, value in records.items())
    assert result["candidate_news"]["burnnorblaze"] == {
        "version": 1, "source": "burnnorblaze", "route": routes["burnnorblaze"],
        "posted": {}, "pending": [], "partial": None}
    for bad in (result, before | {"candidate_news_monitor_hold": "123:1"}):
        with TestCase().assertRaises(ValueError):
            checkpoint.prepare_candidate_source_addition(json.dumps(bad), routes, "burnnorblaze", storage="shared")
    missing = copy.deepcopy(before)
    del missing["candidate_news"]["silverpalace"]
    with TestCase().assertRaises(ValueError):
        checkpoint.prepare_candidate_source_addition(json.dumps(missing), routes, "burnnorblaze", storage="shared")


def sync_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("bnb_sync_tests", ROOT / ".github/scripts/sync_prod.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_automatic_sync_enrollment_real_git_preserves_state_and_never_recreates():
    import copy
    import subprocess
    import tempfile
    from unittest import TestCase
    from unittest.mock import patch

    from gamexpress import candidate_news_delivery as delivery

    sync = sync_module()
    routes = {source: str(i + 1) * 16 for i, source in enumerate(sorted(delivery.SOURCES))}
    records = {source: {"version": 1, "source": source, "route": routes[source],
                        "posted": {"99": {"messages": ["123"], "signature": "a" * 64}},
                        "pending": [], "partial": None}
               for source in delivery.SOURCES - {"burnnorblaze"}}
    initial = {"schema": 1, "candidate_news_storage": "shared-v1", "candidate_news": records,
               "youtube": {"all_ten": {"unchanged": True}}, "codes": {"unchanged": True}}
    with tempfile.TemporaryDirectory() as tmp:
        root, remote = Path(tmp) / "work", Path(tmp) / "remote.git"
        root.mkdir()
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=root, stderr=subprocess.DEVNULL).decode().strip()
        git("init", "--bare", str(remote))
        git("init", "-b", "main")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")
        git("remote", "add", "origin", str(remote))
        (root / "state").mkdir()
        state = root / "state/state.json"
        state.write_text(json.dumps(initial))
        git("add", "state")
        git("commit", "-m", "existing three sources")
        git("push", "-u", "origin", "main")
        blob, head = git("rev-parse", "HEAD:state/state.json"), git("rev-parse", "HEAD")
        with patch.object(sync, "BNB_ENROLLMENT_STATE_BLOB", "0" * 40), TestCase().assertRaises(RuntimeError):
            sync.provision_bnb_checkout(root, routes)
        assert git("rev-parse", "HEAD") == head
        with patch.object(sync, "BNB_ENROLLMENT_STATE_BLOB", blob):
            assert sync.provision_bnb_checkout(root, routes) == "enrolled"
        git("fetch", "origin", "main")
        after = json.loads(git("show", "FETCH_HEAD:state/state.json"))
        old = copy.deepcopy(after)
        new = old["candidate_news"].pop("burnnorblaze")
        assert old == initial and new == {"version": 1, "source": "burnnorblaze", "route": routes["burnnorblaze"],
                                          "posted": {}, "pending": [], "partial": None}
        git("reset", "--hard", "FETCH_HEAD")
        enrolled = git("rev-parse", "HEAD")
        assert sync.provision_bnb_checkout(root, routes) == "already-enrolled"
        assert git("rev-parse", "HEAD") == enrolled
        # An existing valid entry needs no write even during an ordinary monitor hold.
        state.write_text(json.dumps(after | {"candidate_news_monitor_hold": "123:1"}))
        git("add", "state")
        git("commit", "-m", "ordinary monitor hold")
        git("push", "origin", "main")
        assert sync.provision_bnb_checkout(root, routes) == "already-enrolled"
        with TestCase().assertRaises(RuntimeError):
            sync.provision_bnb_checkout(root, routes | {"burnnorblaze": "f" * 16})
        # Lost BNB record restored to EXACT approved old bytes must still hold by history.
        state.write_text(json.dumps(initial))
        git("add", "state")
        git("commit", "-m", "simulate lost BNB record")
        git("push", "origin", "main")
        lost = git("rev-parse", "HEAD")
        with patch.object(sync, "BNB_ENROLLMENT_STATE_BLOB", blob), TestCase().assertRaises(RuntimeError):
            sync.provision_bnb_checkout(root, routes)
        assert git("rev-parse", "HEAD") == lost
        assert json.loads(state.read_text()) == initial


def test_automatic_enrollment_is_only_approved_main_sync_and_never_dry_run():
    import os
    from unittest import TestCase
    from unittest.mock import patch

    sync = sync_module()
    result = {"repo": "uesu/8mqzv4k2n7c", "status": "synced"}
    env = {"GITHUB_REPOSITORY": "uesu/Game-Express", "GITHUB_REF": "refs/heads/main"}
    defaults = {"token": "fake-token", "source_repo": "uesu/Game-Express", "branch": "main", "dry_run": False}
    with patch.dict(os.environ, env, clear=True), patch.object(sync, "_run_git", side_effect=AssertionError("no Git")):
        for change in ({"dry_run": True}, {"source_repo": "other/repo"}, {"branch": "other"}):
            assert sync.provision_bnb_after_sync(result, **(defaults | change)) == "not-applicable"
        with patch.dict(os.environ, {"GITHUB_REF": "refs/heads/arena/test"}):
            assert sync.provision_bnb_after_sync(result, **defaults) == "not-applicable"
        assert sync.provision_bnb_after_sync(result | {"repo": "other/prod"}, **defaults) == "not-applicable"
        for changes in ({"status": "skipped-auth"}, {"status": "skipped-workflows"}, {"skipped_workflows": ["x"]}):
            with TestCase().assertRaises(RuntimeError):
                sync.provision_bnb_after_sync(result | changes, **defaults)
        with TestCase().assertRaises(RuntimeError):
            sync.provision_bnb_after_sync(result, **(defaults | {"token": ""}))
        # No configured routes must hold before any clone or credential-bearing command.
        with TestCase().assertRaises(RuntimeError):
            sync.provision_bnb_after_sync(result, **defaults)


def test_automatic_sync_wires_existing_credential_and_all_dedicated_routes():
    import contextlib
    import io
    import os
    from unittest.mock import patch

    from gamexpress.candidate_news_delivery import SOURCES, destination
    from gamexpress.config import load_settings

    sync = sync_module()
    env = {"GITHUB_REPOSITORY": "uesu/Game-Express", "GITHUB_REF": "refs/heads/main"}
    for index, source in enumerate(sorted(SOURCES)):
        env["DISCORD_WEBHOOK_NEWS_" + source.upper()] = (
            f"https://discord.com/api/webhooks/{10000 + index}/example_token_123456789")
    calls = []
    def provision(clone, routes, *, token):
        assert clone.name == "authority" and token == "fake-token"
        assert routes == {source: destination(load_settings(env), source)[1] for source in SOURCES}
        return "enrolled"
    def git(args, **kwargs):
        calls.append(args)
        assert args[:5] == ["clone", "--single-branch", "--branch", "main",
                             "https://x-access-token:fake-token@github.com/uesu/8mqzv4k2n7c.git"]
        assert "--depth" not in args
    with (patch.dict(os.environ, env, clear=True), patch.object(sync, "_run_git", side_effect=git),
          patch.object(sync, "provision_bnb_checkout", side_effect=provision),
          contextlib.redirect_stdout(io.StringIO())):
        assert sync.provision_bnb_after_sync({"repo": "uesu/8mqzv4k2n7c", "status": "synced"},
                    token="fake-token", source_repo="uesu/Game-Express", branch="main", dry_run=False) == "enrolled"
    assert len(calls) == 1
    workflow = ROOT / ".github/workflows/sync_prod.yml"
    if workflow.exists():  # Development-only workflow intentionally absent from production.
        import yaml
        steps = yaml.safe_load(workflow.read_text())["jobs"]["sync"]["steps"]
        step = next(s for s in steps if s.get("run") == "python .github/scripts/sync_prod.py")
        assert step["env"]["SYNC_PAT"] == "${{ secrets.PROD_SYNC_PAT || secrets.BUMP_PAT }}"
        for source in SOURCES:
            key = "DISCORD_WEBHOOK_NEWS_" + source.upper()
            assert step["env"][key] == "${{ secrets." + key + " }}"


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
