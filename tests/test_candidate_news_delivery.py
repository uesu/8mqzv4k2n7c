"""Offline state and routing tests; no real webhook, persistence or source access."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamexpress import candidate_news_catchup as catchup  # noqa: E402
from gamexpress import candidate_news_checkpoint as checkpoint_module  # noqa: E402
from gamexpress import candidate_news_delivery as delivery  # noqa: E402
from gamexpress import candidate_news_recovery as recovery  # noqa: E402
from gamexpress import candidate_news_runner as runner  # noqa: E402
from gamexpress.candidate_news_checkpoint import (  # noqa: E402
    ExperimentalCandidateSourceAddition,
    ExperimentalSharedGitLedger,
    ExperimentalSharedMigration,
    ExperimentalSharedPublisher,
    ExperimentalSharedRollback,
    GitCheckpoint,
    IsolatedGitLedger,
    _pack_shared_state,
    checkout_storage_mode,
    compact_completed,
    expand_completed,
    ledger_for_checkout,
    monitor_preflight,
    prepare_candidate_source_addition,
    prepare_separate_state,
    prepare_shared_state,
    publish_monitor_state,
    reconcile_checkpointed,
    reconcile_shared_state,
)
from gamexpress.cards import news_payloads  # noqa: E402
from gamexpress.config import Game, load_settings  # noqa: E402
from gamexpress.models import Item, RetryableWarning, SourceUnavailable  # noqa: E402
from gamexpress.state import State  # noqa: E402

ROUTE = "a" * 16
NOW = 1795824000
HOOK = "https://discord.com/api/webhooks/123456789012345678/example_token_123456789"
INITIAL_ROUTES = {"nte": "a" * 16, "endfield": "b" * 16, "silverpalace": "c" * 16, "burnnorblaze": "e" * 16}


def empty_record(source, route):
    return {"version": 1, "source": source, "route": route, "pending": [], "posted": {}, "partial": None}


def initialized_ledger(routes):
    return {"schema": 1, "candidate_news": {source: empty_record(source, route) for source, route in routes.items()}}


def row(cid, date="2026-11-27"):
    return {"id": cid, "title": "Official " + cid, "date": date}


def payload(cid):
    game = Game(key="silverpalace", name="Silver Palace", short="Silver", enabled=False, color=0)
    item = Item(source="silverpalace", game="silverpalace", id=cid, title="Official " + cid,
                url="https://silverpalace.elementagames.com/en-us/newsDetail?id=" + cid,
                text="", published_ts=0, article_blocks=[{"kind": "text", "text": "Hello"}])
    return news_payloads(game, item)[0]


def check_long_comma_list_splits_without_loss_or_markdown_corruption():
    from gamexpress.cards import _split_expanded_text

    content = (r"171137\*\*\*\*\*\*0311553、" * 5000) + "end"
    pieces = _split_expanded_text(content, 3000)
    assert pieces and len(pieces) > 12
    assert "".join(pieces) == content
    assert all(len(piece) <= 3000 for piece in pieces)
    assert _split_expanded_text("a" * 5000, 100) is None
    assert _split_expanded_text("[" + content + "](https://example.test/)", 100) is None
    assert _split_expanded_text("**" + content + "**", 100) is None


class Storage:
    def __init__(self, fail_at=0):
        self.states, self.calls, self.fail_at = [], 0, fail_at

    async def checkpoint(self, state):
        self.calls += 1
        if self.calls == self.fail_at:
            return False
        self.states.append(copy.deepcopy(state))
        return True


class CandidateDeliveryTests(unittest.TestCase):
    def test_source_registry_preserves_adapter_contracts_and_fails_closed(self):
        specs = delivery.CANDIDATE_SOURCES
        self.assertEqual(set(specs), {"nte", "endfield", "silverpalace", "burnnorblaze"})
        self.assertEqual(delivery.SOURCES, frozenset(specs))
        fetcher = object()
        for source, expected_short in (("nte", "NTE"), ("endfield", "Endfield"),
                                       ("silverpalace", "Silver Palace"), ("burnnorblaze", "BNB")):
            with self.subTest(source=source):
                spec = specs[source]
                result = [{"fixture": source}]
                fake = AsyncMock(return_value=result)
                with patch.object(spec.module, "snapshot", fake):
                    self.assertEqual(asyncio.run(delivery.discover(fetcher, source)), result)
                args = fake.await_args.args
                self.assertIs(args[0], fetcher)
                self.assertEqual(len(args), 2 if source in {"endfield", "burnnorblaze"} else 1)
                if source in {"endfield", "burnnorblaze"}:
                    self.assertEqual(args[1].key, source)
                game = delivery.candidate_game(source)
                self.assertEqual((game.key, game.short, game.enabled), (source, expected_short, False))
        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(delivery.discover(fetcher, "unknown"))
        with self.assertRaises(delivery.DeliveryHold):
            delivery._row("unknown", row("1"))

    def test_registry_row_contract_and_shared_future_gate(self):
        nte = {"id": "252475", "title": "Official", "date": "2026-11-27",
               "url": "https://nte.perfectworld.com/en/article/news/gamenews/20240830/252475.html"}
        endfield = {"id": "10", "title": "Official", "ts": NOW}
        silver = row("20", "2026-11-27")
        for source, record in (("nte", nte), ("endfield", endfield), ("silverpalace", silver)):
            with self.subTest(source=source):
                self.assertEqual(delivery._row(source, record), record)
                self.assertFalse(delivery.future_dated(source, record, NOW))
                invalid = {**record, "unexpected": "value"}
                with self.assertRaises(delivery.DeliveryHold):
                    delivery._row(source, invalid)
        self.assertTrue(delivery.future_dated("endfield", {**endfield, "ts": NOW + 1}, NOW))
        self.assertTrue(delivery.future_dated("nte", {**nte, "date": "2026-11-29"}, NOW))
        self.assertTrue(delivery.future_dated("silverpalace", row("20", "2026-11-29"), NOW))
        with self.assertRaises(delivery.DeliveryHold):
            delivery._row("nte", {**nte, "url": nte["url"].replace("252475.html", "252476.html")})
        with self.assertRaises(delivery.DeliveryHold):
            delivery.future_dated("silverpalace", silver, True)

    def test_future_source_preparation_preserves_all_evidence_and_requires_exact_routes(self):
        original = initialized_ledger(INITIAL_ROUTES)
        original["candidate_news"]["silverpalace"]["posted"] = {
            str(i): {"messages": [str(100000 + i)], "signature": f"{i:064x}"}
            for i in range(1, 251)}
        original["candidate_news"]["nte"]["pending"] = [{
            "id": "252475", "title": "Held article", "date": "2026-11-27",
            "url": "https://nte.perfectworld.com/en/article/news/gamenews/20240830/252475.html"}]
        original["candidate_news"]["nte"]["partial"] = {
            "id": "252475", "signature": "f" * 64, "pages": 1, "messages": [], "inflight": True}
        shared = _pack_shared_state(prepare_shared_state(
            '{"schema":1,"news":{"unchanged":true}}', json.dumps(original), INITIAL_ROUTES))
        extended_separate = _pack_shared_state({"schema": 2, "candidate_news": original["candidate_news"]})
        self.assertEqual(shared["candidate_news"]["silverpalace"]["version"], 2)
        new_sources = delivery.SOURCES | {"future"}
        spec = delivery.CandidateSource("Future game", "Future", delivery.silverpalace, "date")
        routes = {**INITIAL_ROUTES, "future": "d" * 16}
        with (patch.object(delivery, "SOURCES", new_sources),
              patch.object(checkpoint_module, "SOURCES", new_sources),
              patch.object(checkpoint_module, "CANDIDATE_SOURCE_ADDITION_ALLOWLIST", frozenset({"future"})),
              patch.dict(delivery.CANDIDATE_SOURCES, {"future": spec})):
            for mode, prior in (("separate", original), ("separate", extended_separate), ("shared", shared)):
                with self.subTest(mode=mode):
                    before = copy.deepcopy(prior)
                    output = prepare_candidate_source_addition(json.dumps(prior), routes, "future", storage=mode)
                    self.assertEqual(prior, before)
                    self.assertEqual(output["candidate_news"]["future"], empty_record("future", routes["future"]))
                    for source in INITIAL_ROUTES:
                        self.assertEqual(output["candidate_news"][source], prior["candidate_news"][source])
                    if mode == "shared":
                        self.assertEqual(output["news"], {"unchanged": True})
                        self.assertEqual(checkpoint_module._parse_shared_state(json.dumps(output))
                                         ["candidate_news"]["silverpalace"],
                                         original["candidate_news"]["silverpalace"])
                    else:
                        parsed = IsolatedGitLedger(ROOT, "test")._parse(json.dumps(output))
                        self.assertEqual(parsed["candidate_news"]["silverpalace"],
                                         original["candidate_news"]["silverpalace"])
                        self.assertEqual(parsed["candidate_news"]["future"], output["candidate_news"]["future"])
                    bad_routes = [{**routes, "future": routes["nte"]},
                                  {**routes, "nte": "e" * 16},
                                  {**routes, "future": "invalid"},
                                  {**routes, "future": []}]
                    for bad in bad_routes:
                        with self.assertRaises(ValueError):
                            prepare_candidate_source_addition(json.dumps(prior), bad, "future", storage=mode)
                    with self.assertRaises(ValueError):
                        prepare_candidate_source_addition(json.dumps(output), routes, "future", storage=mode)
                    absent = copy.deepcopy(prior)
                    del absent["candidate_news"]["nte"]
                    with self.assertRaises(ValueError):
                        prepare_candidate_source_addition(json.dumps(absent), routes, "future", storage=mode)
            damaged = copy.deepcopy(shared)
            damaged["candidate_news"]["silverpalace"]["archive"]["sha256"] = "0" * 64
            with self.assertRaises(ValueError):
                prepare_candidate_source_addition(json.dumps(damaged), routes, "future", storage="shared")
            with self.assertRaises(ValueError):
                prepare_candidate_source_addition(json.dumps(original), routes, "future", storage="wrong")

    def test_future_source_preparation_preserves_compacted_id_index(self):
        original = initialized_ledger(INITIAL_ROUTES)
        source = "silverpalace"
        original["candidate_news"][source]["posted"] = {
            str(i): {"messages": [str(100 + i)], "signature": f"{i:064x}"} for i in range(1, 7)}
        shared = prepare_shared_state('{"schema":1,"news":{"keep":true}}', json.dumps(original), INITIAL_ROUTES)
        with (patch.object(checkpoint_module, "_ID_ONLY_TRIGGER", 4),
              patch.object(checkpoint_module, "_ID_ONLY_RETAIN", 2)):
            shared = _pack_shared_state(shared)
            separate = _pack_shared_state({"schema": 2, "candidate_news": original["candidate_news"]})
        self.assertEqual(shared["candidate_news"][source]["version"], 4)
        new_sources = delivery.SOURCES | {"future"}
        spec = delivery.CandidateSource("Future", "Future", delivery.silverpalace, "date")
        routes = {**INITIAL_ROUTES, "future": "d" * 16}
        with (patch.object(delivery, "SOURCES", new_sources), patch.object(checkpoint_module, "SOURCES", new_sources),
              patch.object(checkpoint_module, "CANDIDATE_SOURCE_ADDITION_ALLOWLIST", frozenset({"future"})),
              patch.dict(delivery.CANDIDATE_SOURCES, {"future": spec})):
            for mode, prior in (("shared", shared), ("separate", separate)):
                with self.subTest(mode=mode):
                    output = prepare_candidate_source_addition(json.dumps(prior), routes, "future", storage=mode)
                    self.assertEqual(output["candidate_news"][source], prior["candidate_news"][source])
                    parser = checkpoint_module._parse_shared_state if mode == "shared" else checkpoint_module._parse_separate_state
                    parsed = parser(json.dumps(output))
                    old = parsed["candidate_news"][source]
                    self.assertEqual(set(old["posted"]), set(original["candidate_news"][source]["posted"]))
                    self.assertEqual(old["posted"]["1"]["messages"], ["101"])
                    self.assertEqual(delivery.ingest(source, INITIAL_ROUTES[source], old, [row("1")],
                                                     max_ids=delivery.MAX_SHARED_IDS)["pending"], [])
                    self.assertEqual(parsed["candidate_news"]["future"], empty_record("future", routes["future"]))

    def test_attended_future_source_git_addition_preserves_existing_state(self):
        old_sources = delivery.SOURCES
        sources = old_sources | {"future"}
        spec = delivery.CandidateSource("Future", "Future", delivery.silverpalace, "date")
        routes = {**INITIAL_ROUTES, "future": "d" * 16}
        for mode in ("separate", "separate-extended", "shared"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "work"
                remote = Path(tmp) / "remote.git"
                root.mkdir()
                def git(*args, cwd=root):
                    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout
                git("init", "--bare", str(remote))
                git("init", "-b", "test")
                git("remote", "add", "origin", str(remote))
                (root / "state").mkdir()
                prior = initialized_ledger(INITIAL_ROUTES)
                prior["candidate_news"]["silverpalace"]["posted"] = {
                    str(i): {"messages": [str(10000 + i)], "signature": f"{i:064x}"}
                    for i in range(1, 251)}
                main = {"schema": 1, "news": {"important": {"messages": ["123"]}}}
                if mode == "shared":
                    main = _pack_shared_state(prepare_shared_state(json.dumps(main), json.dumps(prior), INITIAL_ROUTES))
                else:
                    if mode == "separate-extended":
                        prior = _pack_shared_state({"schema": 2, "candidate_news": prior["candidate_news"]})
                    (root / "state/candidate_news.json").write_text(json.dumps(prior))
                (root / "state/state.json").write_text(json.dumps(main))
                git("add", "state")
                git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "seed")
                git("push", "origin", "test")
                head = git("rev-parse", "HEAD").decode().strip()
                with (patch.object(delivery, "SOURCES", sources), patch.object(checkpoint_module, "SOURCES", sources),
                      patch.object(checkpoint_module, "CANDIDATE_SOURCE_ADDITION_ALLOWLIST", frozenset({"future"})),
                      patch.dict(delivery.CANDIDATE_SOURCES, {"future": spec})):
                    async def add(*, checkout=root, storage="shared" if mode == "shared" else "separate", original_head=head, **kwargs):
                        return await ExperimentalCandidateSourceAddition(checkout, "test").add_source(
                            routes, "future", storage=storage, expected_head=kwargs.pop("expected_head", original_head), **kwargs)
                    self.assertFalse(asyncio.run(add(writers_paused=False, evidence_verified=True)))
                    self.assertFalse(asyncio.run(add(writers_paused=True, evidence_verified=False)))
                    self.assertFalse(asyncio.run(add(writers_paused=True, evidence_verified=True, expected_head="0" * 40)))
                    with patch.object(checkpoint_module, "CANDIDATE_SOURCE_ADDITION_ALLOWLIST", frozenset()):
                        self.assertFalse(asyncio.run(add(writers_paused=True, evidence_verified=True)))
                    state_path = root / "state/state.json"
                    original_main = state_path.read_bytes()
                    state_path.write_text('{"schema":1,"dirty":true}')
                    self.assertFalse(asyncio.run(add(writers_paused=True, evidence_verified=True)))
                    state_path.write_bytes(original_main)
                    if mode == "shared":
                        stray = root / "state/candidate_news.json"
                        stray.write_text("{}")
                        self.assertFalse(asyncio.run(add(writers_paused=True, evidence_verified=True)))
                        stray.unlink()
                    if mode == "separate-extended":
                        # Input fits, but adding and pretty-printing it crosses the bound.
                        input_size = len((root / "state/candidate_news.json").read_bytes())
                        with patch.object(checkpoint_module, "_SHARED_FILE_MAX_BYTES", input_size):
                            self.assertFalse(asyncio.run(add(writers_paused=True, evidence_verified=True)))
                    self.assertEqual(git("ls-remote", "origin", "refs/heads/test").split()[0].decode(), head)
                    self.assertTrue(asyncio.run(add(writers_paused=True, evidence_verified=True)))
                    git("fetch", "origin", "test")
                    new_head = git("rev-parse", "FETCH_HEAD").decode().strip()
                    path = "state/state.json" if mode == "shared" else "state/candidate_news.json"
                    self.assertEqual(git("diff", "--name-only", head, new_head).decode().splitlines(), [path])
                    result = json.loads(git("show", f"{new_head}:{path}"))
                    old = main if mode == "shared" else prior
                    for source in old_sources:
                        self.assertEqual(result["candidate_news"][source], old["candidate_news"][source])
                    self.assertEqual(result["candidate_news"]["future"], empty_record("future", routes["future"]))
                    if mode != "shared":
                        self.assertEqual(json.loads(git("show", f"{new_head}:state/state.json")), main)
                    else:
                        self.assertEqual(result["news"], main["news"])
                    # An old checkout or a second attempt against the updated state is held.
                    self.assertFalse(asyncio.run(add(writers_paused=True, evidence_verified=True)))
                    git("merge", "--ff-only", "FETCH_HEAD")
                    self.assertFalse(asyncio.run(add(writers_paused=True, evidence_verified=True, expected_head=new_head)))
                    # Simulate accidental loss of the new record in a later commit. Even if
                    # the temporary allowlist were left enabled, history must prevent reset.
                    (root / path).write_text(json.dumps(old))
                    git("add", path)
                    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "simulate loss")
                    git("push", "origin", "test")
                    lost_head = git("rev-parse", "HEAD").decode().strip()
                    self.assertFalse(asyncio.run(add(writers_paused=True, evidence_verified=True, expected_head=lost_head)))
                    self.assertEqual(git("ls-remote", "origin", "refs/heads/test").split()[0].decode(), lost_head)

    def test_source_history_scan_follows_non_first_parent_of_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout
            git("init", "-b", "test")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            (root / "state/state.json").write_text('{"schema":1}')
            ledger = initialized_ledger(INITIAL_ROUTES)
            path = root / "state/candidate_news.json"
            path.write_text(json.dumps(ledger))
            git("add", "state")
            git("commit", "-m", "base")
            base = git("rev-parse", "HEAD").decode().strip()
            base_tree = git("rev-parse", "HEAD^{tree}").decode().strip()
            ledger["candidate_news"]["future"] = {"untracked": True}
            path.write_text(json.dumps(ledger))
            git("add", "state/candidate_news.json")
            side_tree = git("write-tree").decode().strip()
            side = git("commit-tree", side_tree, "-p", base, "-m", "prior source").decode().strip()
            merge = git("commit-tree", base_tree, "-p", base, "-p", side, "-m", "merge without source").decode().strip()
            git("reset", "--hard", merge)
            default = git("log", "--all", "--format=%H", "--", "state/state.json", "state/candidate_news.json").decode()
            self.assertNotIn(side, default)  # default path-history simplification hides the evidence
            self.assertFalse(ExperimentalCandidateSourceAddition(root, "test")._never_recorded("future"))
            self.assertTrue(ExperimentalCandidateSourceAddition(root, "test")._never_recorded("genuinely-new"))

    def test_future_source_ambiguous_accepted_push_poisoned_and_requires_remote_inspection(self):
        sources = delivery.SOURCES | {"future"}
        spec = delivery.CandidateSource("Future", "Future", delivery.silverpalace, "date")
        routes = {**INITIAL_ROUTES, "future": "d" * 16}
        with tempfile.TemporaryDirectory() as tmp:
            root, remote = Path(tmp) / "work", Path(tmp) / "remote.git"
            root.mkdir()
            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout
            git("init", "--bare", str(remote))
            git("init", "-b", "test")
            git("remote", "add", "origin", str(remote))
            (root / "state").mkdir()
            (root / "state/state.json").write_text('{"schema":1}')
            prior = initialized_ledger(INITIAL_ROUTES)
            (root / "state/candidate_news.json").write_text(json.dumps(prior))
            git("add", "state")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "seed")
            git("push", "origin", "test")
            head = git("rev-parse", "HEAD").decode().strip()
            writer = ExperimentalCandidateSourceAddition(root, "test")
            real_git = writer._git
            def uncertain(cwd, *args):
                completed = real_git(cwd, *args)
                if args[0] == "push" and completed.returncode == 0:
                    return subprocess.CompletedProcess(completed.args, 1, b"", b"")
                return completed
            with (patch.object(delivery, "SOURCES", sources), patch.object(checkpoint_module, "SOURCES", sources),
                  patch.object(checkpoint_module, "CANDIDATE_SOURCE_ADDITION_ALLOWLIST", frozenset({"future"})),
                  patch.dict(delivery.CANDIDATE_SOURCES, {"future": spec}), patch.object(writer, "_git", uncertain)):
                ok = asyncio.run(writer.add_source(routes, "future", storage="separate", expected_head=head,
                                                   writers_paused=True, evidence_verified=True))
                self.assertFalse(ok)
                self.assertTrue(writer.poisoned)
                self.assertFalse(asyncio.run(writer.add_source(routes, "future", storage="separate", expected_head=head,
                                                              writers_paused=True, evidence_verified=True)))
                git("fetch", "origin", "test")
                remote_head = git("rev-parse", "FETCH_HEAD").decode().strip()
                self.assertNotEqual(remote_head, head)
                current = json.loads(git("show", f"{remote_head}:state/candidate_news.json"))
                self.assertEqual(current["candidate_news"]["future"], empty_record("future", routes["future"]))
                for source in delivery.SOURCES - {"future"}:
                    self.assertEqual(current["candidate_news"][source], prior["candidate_news"][source])

    def test_attended_source_addition_dispatch_requires_explicit_guards(self):
        calls = []
        class FakeAddition:
            def __init__(self, root, branch):
                calls.append(("init", root, branch))
            async def add_source(self, routes, source, **kwargs):
                calls.append(("add", routes, source, kwargs))
                return True
        env = {"RECOVERY_MODE": "add-source", "RECOVERY_SOURCE": "silverpalace",
               "RECOVERY_WRITERS_PAUSED": "true", "RECOVERY_EVIDENCE_VERIFIED": "true",
               "RECOVERY_INIT_CONFIRM": "ADD_CANDIDATE_SOURCE", "RECOVERY_SIGNATURE": "1" * 40,
               "RECOVERY_ARTICLE_ID": "shared"}
        def target(_settings, source):
            return HOOK, INITIAL_ROUTES[source]
        with (patch.object(recovery, "authoritative_branch", return_value="test"),
              patch.object(recovery, "_shared_monitor_ready", return_value=True),
              patch.object(recovery, "destination", side_effect=target),
              patch.object(recovery, "ExperimentalCandidateSourceAddition", FakeAddition)):
            for changes in ({"RECOVERY_WRITERS_PAUSED": "false"}, {"RECOVERY_EVIDENCE_VERIFIED": "false"},
                            {"RECOVERY_INIT_CONFIRM": ""}, {"RECOVERY_SIGNATURE": "bad"},
                            {"RECOVERY_ARTICLE_ID": ""}, {"RECOVERY_SOURCE": "unknown"}):
                with self.subTest(changes=changes), patch.dict(os.environ, {**env, **changes}, clear=True):
                    with self.assertRaises(delivery.DeliveryHold):
                        asyncio.run(recovery.run_from_environment())
                    self.assertEqual(calls, [])
            with patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(recovery.run_from_environment())
            self.assertEqual(calls[0], ("init", recovery.ROOT, "test"))
            self.assertEqual(calls[1], ("add", INITIAL_ROUTES, "silverpalace",
                                      {"storage": "shared", "expected_head": "1" * 40,
                                       "writers_paused": True, "evidence_verified": True}))

    def test_offline_archive_preserves_exact_evidence_and_rejects_corruption(self):
        state = empty_record("silverpalace", ROUTE)
        state["posted"] = {str(i): {"messages": [str(1000 + i), str(2000 + i)], "signature": f"{i:064x}"}
                           for i in range(1, 401)}
        state["pending"] = [row("500")]
        state["partial"] = {"id": "500", "signature": "f" * 64, "pages": 2,
                            "messages": ["9000"], "inflight": True}
        original = copy.deepcopy(state)
        packed = compact_completed(state, "silverpalace", ROUTE, retain=10)
        self.assertEqual(state, original)
        self.assertEqual(packed["archive"]["count"], 390)
        self.assertEqual(set(packed["posted"]), {str(i) for i in range(391, 401)})
        self.assertEqual(expand_completed(packed, "silverpalace", ROUTE), original)
        with self.assertRaises(delivery.DeliveryHold):
            delivery.ingest("silverpalace", ROUTE, packed, [row("1")])
        with self.assertRaises(ValueError):
            IsolatedGitLedger(ROOT, "test")._parse(json.dumps({"schema": 1, "candidate_news": {"silverpalace": packed}}))
        self.assertEqual(packed, compact_completed(state, "silverpalace", ROUTE, retain=10))
        self.assertLess(len(json.dumps(packed)), len(json.dumps(state)))
        replay = delivery.ingest("silverpalace", ROUTE, expand_completed(packed, "silverpalace", ROUTE),
                                 [row("1", "2020-01-01"), row("999", "2019-01-01")])
        self.assertEqual([r["id"] for r in replay["pending"]], ["500", "999"])

        def archive_bytes(data):
            result = copy.deepcopy(packed)
            result["archive"]["sha256"] = hashlib.sha256(data).hexdigest()
            result["archive"]["data"] = base64.b64encode(zlib.compress(data)).decode()
            return result
        bad = []
        for key, value in (("count", 389), ("sha256", "0" * 64), ("data", "not-base64!"),
                           ("format", "unknown")):
            candidate = copy.deepcopy(packed)
            candidate["archive"][key] = value
            bad.append(candidate)
        candidate = copy.deepcopy(packed)
        candidate["archive"]["data"] = base64.b64encode(
            base64.b64decode(candidate["archive"]["data"]) + b"extra").decode()
        bad.append(candidate)
        candidate = copy.deepcopy(packed)
        candidate["posted"]["1"] = copy.deepcopy(state["posted"]["1"])
        bad.append(candidate)
        candidate = archive_bytes(b'{"1":{},"1":{}}')
        candidate["archive"]["count"] = 1
        bad.append(candidate)
        candidate = archive_bytes(b" " * (8 * 1024 * 1024 + 1))
        candidate["archive"]["count"] = 0
        bad.append(candidate)
        for candidate in bad:
            with self.subTest(archive=candidate["archive"]["format"]), self.assertRaises(ValueError):
                expand_completed(candidate, "silverpalace", ROUTE)
        with self.assertRaises(ValueError):
            expand_completed(packed, "silverpalace", "b" * 16)
        with self.assertRaises(ValueError):
            compact_completed(state, "silverpalace", ROUTE, retain=True)

    def test_separate_ledger_rejects_ambiguous_json(self):
        ledger = IsolatedGitLedger(ROOT, "test")
        for content in (b'{"schema":1,"schema":1,"candidate_news":{}}',
                        b'{"schema":1,"candidate_news":{},"extra":NaN}',
                        b'{"schema":1,"candidate_news":{"nte":{},"nte":{}}}'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                ledger._parse(content)

    def test_archive_fallback_preserves_v1_and_corruption_holds(self):
        ledger = initialized_ledger(INITIAL_ROUTES)
        record = ledger["candidate_news"]["silverpalace"]
        record["posted"] = {str(i): {"messages": [str(10000 + i)], "signature": f"{i:064x}"}
                            for i in range(1, 251)}
        shared = prepare_shared_state('{"schema":1}', json.dumps(ledger), INITIAL_ROUTES)
        with patch.object(checkpoint_module, "_ARCHIVE_MAX_BYTES", 10):
            too_small = _pack_shared_state(shared)
        self.assertEqual(too_small, shared)
        packed = _pack_shared_state(shared)
        self.assertEqual(packed["candidate_news"]["silverpalace"]["version"], 2)
        damaged = copy.deepcopy(packed)
        damaged["candidate_news"]["silverpalace"]["archive"]["sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            prepare_separate_state(json.dumps(damaged), INITIAL_ROUTES)
        with self.assertRaises(ValueError):
            ExperimentalSharedGitLedger(ROOT, "test")._parse(json.dumps(damaged))
        with self.assertRaises(ValueError):
            reconcile_shared_state(json.dumps(packed), json.dumps(packed), json.dumps(damaged))

    def test_archive_ten_thousand_id_boundary_never_forgets_history(self):
        ledger = initialized_ledger(INITIAL_ROUTES)
        record = ledger["candidate_news"]["silverpalace"]
        record["posted"] = {str(i): {"messages": [str(100000 + i)], "signature": f"{i:064x}"}
                            for i in range(1, delivery.MAX_IDS + 1)}
        shared = prepare_shared_state('{"schema":1}', json.dumps(ledger), INITIAL_ROUTES)
        packed = _pack_shared_state(shared)["candidate_news"]["silverpalace"]
        self.assertEqual(packed["version"], 2)
        self.assertEqual(packed["archive"]["count"], delivery.MAX_IDS - 100)
        expanded = expand_completed(packed, "silverpalace", INITIAL_ROUTES["silverpalace"])
        self.assertEqual(expanded, record)
        replay = delivery.ingest("silverpalace", INITIAL_ROUTES["silverpalace"], expanded, [row("1")])
        self.assertEqual(replay["pending"], [])
        with self.assertRaises(delivery.DeliveryHold):
            delivery.ingest("silverpalace", INITIAL_ROUTES["silverpalace"], expanded, [row("10001")])

    def test_segmented_archive_crosses_ten_thousand_and_fails_closed_on_corruption(self):
        source, route = "silverpalace", INITIAL_ROUTES["silverpalace"]
        record = empty_record(source, route)
        record["posted"] = {str(i): {"messages": [str(100000 + i)], "signature": f"{i:064x}"}
                            for i in range(1, 10002)}
        packed = compact_completed(record, source, route)
        self.assertEqual(packed["version"], 3)
        self.assertEqual(packed["archive"]["format"], "zlib-json-chunks-v1")
        self.assertEqual(packed["archive"]["count"], 9901)
        self.assertEqual(expand_completed(packed, source, route), record)
        self.assertEqual(delivery.ingest(source, route, record, [row("1")],
                                         max_ids=delivery.MAX_SHARED_IDS)["pending"], [])
        with self.assertRaises(delivery.DeliveryHold):
            delivery.ingest(source, route, record, [row("1")])  # old separate v1 remains bounded
        damaged = []
        for key, value in (("count", 9902), ("format", "unknown")):
            item = copy.deepcopy(packed)
            item["archive"][key] = value
            damaged.append(item)
        for key, value in (("sha256", "0" * 64), ("data", "not base64!"), ("count", 0)):
            item = copy.deepcopy(packed)
            item["archive"]["chunks"][0][key] = value
            damaged.append(item)
        item = copy.deepcopy(packed)
        item["archive"]["chunks"][1] = copy.deepcopy(item["archive"]["chunks"][0])
        damaged.append(item)
        item = copy.deepcopy(packed)
        item["archive"]["chunks"].pop()
        damaged.append(item)
        item = copy.deepcopy(packed)
        lost = item["archive"]["chunks"].pop()
        item["archive"]["count"] -= lost["count"]  # a stale manifest still detects removed evidence
        damaged.append(item)
        item = copy.deepcopy(packed)
        item["posted"]["1"] = copy.deepcopy(record["posted"]["1"])
        damaged.append(item)
        for item in damaged:
            with self.subTest(index=damaged.index(item)), self.assertRaises(ValueError):
                expand_completed(item, source, route)
        with patch.object(checkpoint_module, "_ARCHIVE_TOTAL_BYTES", 1), self.assertRaises(ValueError):
            compact_completed(record, source, route)
        with patch.object(checkpoint_module, "_ARCHIVE_EXPANDED_TOTAL_BYTES", 1):
            with self.assertRaises(ValueError):
                compact_completed(record, source, route)
            with self.assertRaises(ValueError):
                expand_completed(packed, source, route)
        with patch.object(checkpoint_module, "_SHARED_FILE_MAX_BYTES", 1), self.assertRaises(ValueError):
            checkpoint_module._parse_shared_state('{"schema":1}')

    def test_id_only_archive_keeps_exact_ids_and_fails_closed(self):
        source, route = "silverpalace", INITIAL_ROUTES["silverpalace"]
        record = empty_record(source, route)
        record["posted"] = {str(i): {"messages": [str(100 + i)], "signature": f"{i:064x}"}
                            for i in range(1, 7)}
        record["pending"] = [row("8", "2022-01-01")]
        before = copy.deepcopy(record)
        with (patch.object(checkpoint_module, "_ID_ONLY_TRIGGER", 4),
              patch.object(checkpoint_module, "_ID_ONLY_RETAIN", 2)):
            ledger = {"schema": 2, "candidate_news": initialized_ledger(INITIAL_ROUTES)["candidate_news"]}
            ledger["candidate_news"][source] = record
            packed = _pack_shared_state(ledger)["candidate_news"][source]
            self.assertEqual(packed["version"], 4)
            self.assertEqual(packed["archive"]["count"], 4)
            expanded = expand_completed(packed, source, route)
            self.assertEqual(set(expanded["posted"]), set(record["posted"]))
            self.assertEqual(expanded["posted"]["1"], {"compacted": True, "messages": ["101"]})
            self.assertEqual(expanded["posted"]["5"], record["posted"]["5"])
            self.assertEqual(expanded["posted"]["6"], record["posted"]["6"])
            self.assertEqual(expanded["pending"], record["pending"])
            self.assertEqual(record, before)
            replay = delivery.ingest(source, route, expanded, [row("1"), row("9", "2021-01-01")],
                                     max_ids=delivery.MAX_SHARED_IDS)
            self.assertEqual([item["id"] for item in replay["pending"]], ["9", "8"])
            with self.assertRaises(delivery.DeliveryHold):
                delivery._validate(expanded, source, route)  # old separate reader cannot accept tombstones
            tampered = copy.deepcopy(packed)
            tampered["archive"]["chunks"].pop()
            with self.assertRaises(ValueError):
                expand_completed(tampered, source, route)
            tampered = copy.deepcopy(packed)
            tampered["archive"]["sha256"] = "0" * 64
            with self.assertRaises(ValueError):
                expand_completed(tampered, source, route)
            tampered = copy.deepcopy(packed)
            tampered["posted"]["1"] = record["posted"]["1"]
            with self.assertRaises(ValueError):
                expand_completed(tampered, source, route)
            tampered = copy.deepcopy(packed)
            bad_chunk, _ = checkpoint_module._archive_chunk({"1": {"compacted": True, "messages": []}})
            tampered["archive"]["chunks"] = [bad_chunk]
            tampered["archive"]["count"] = 1
            tampered["archive"]["sha256"] = checkpoint_module._archive_manifest(1, [bad_chunk])
            with self.assertRaises(delivery.DeliveryHold):
                expand_completed(tampered, source, route)
            invalid = copy.deepcopy(expanded)
            invalid["posted"]["1"] = {"compacted": 1, "messages": ["101"]}
            with self.assertRaises(delivery.DeliveryHold):
                delivery._validate(invalid, source, route, max_ids=delivery.MAX_SHARED_IDS)
            plain = copy.deepcopy(ledger)
            plain["candidate_news"][source] = expanded
            with self.assertRaises(ValueError):
                checkpoint_module._parse_separate_state(json.dumps(plain))
            removed = copy.deepcopy(expanded)
            del removed["posted"]["1"]
            with self.assertRaises(ValueError):
                checkpoint_module._candidate_advance(expanded, removed, allow_compaction=True)
            changed = copy.deepcopy(expanded)
            changed["posted"]["1"]["messages"] = ["999"]
            with self.assertRaises(ValueError):
                checkpoint_module._candidate_advance(expanded, changed, allow_compaction=True)
            changed = copy.deepcopy(expanded)
            changed["posted"]["5"] = {"compacted": True, "messages": ["999"]}
            with self.assertRaises(ValueError):
                checkpoint_module._candidate_advance(expanded, changed, allow_compaction=True)
            changed["posted"]["5"]["messages"] = ["105"]
            with self.assertRaises(ValueError):
                checkpoint_module._candidate_advance(expanded, changed)  # normal checkpoint cannot discard details
            checkpoint_module._candidate_advance(expanded, changed, allow_compaction=True)

    def test_id_only_real_threshold_retains_every_article_and_message_id(self):
        source, route = "silverpalace", INITIAL_ROUTES["silverpalace"]
        ledger = {"schema": 2, "candidate_news": initialized_ledger(INITIAL_ROUTES)["candidate_news"]}
        record = ledger["candidate_news"][source]
        record["posted"] = {str(i): {"messages": [str(1400000000000000000 + i)], "signature": f"{i:064x}"}
                            for i in range(1, 20000)}
        self.assertEqual(_pack_shared_state(ledger)["candidate_news"][source]["version"], 3)
        record["posted"]["20000"] = {"messages": ["1400000000000020000"], "signature": "a" * 64}
        packed = _pack_shared_state(ledger)["candidate_news"][source]
        self.assertEqual(packed["version"], 4)
        restored = expand_completed(packed, source, route)
        self.assertEqual(set(restored["posted"]), set(record["posted"]))
        self.assertEqual(sum(entry.get("compacted") is True for entry in restored["posted"].values()), 19000)
        self.assertTrue(all(restored["posted"][cid]["messages"] == entry["messages"]
                            for cid, entry in record["posted"].items()))
        replay = delivery.ingest(source, route, restored, [row("1"), row("25000", "2020-01-01")],
                                 max_ids=delivery.MAX_SHARED_IDS)
        self.assertEqual([item["id"] for item in replay["pending"]], ["25000"])

    def test_id_only_checkpoint_restart_publish_and_rollback_without_reposts(self):
        source, route = "silverpalace", INITIAL_ROUTES["silverpalace"]
        with tempfile.TemporaryDirectory() as tmp:
            root, remote = Path(tmp) / "work", Path(tmp) / "remote.git"
            root.mkdir()
            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout
            git("init", "--bare", str(remote))
            git("init", "-b", "test")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            git("remote", "add", "origin", str(remote))
            (root / "state").mkdir()
            ledger = initialized_ledger(INITIAL_ROUTES)
            ledger["candidate_news"][source]["posted"] = {
                str(i): {"messages": [str(100 + i)], "signature": f"{i:064x}"} for i in range(1, 7)}
            # Seed a valid lossless shared file below the real trigger.
            shared = _pack_shared_state(prepare_shared_state('{"schema":1,"news":{"kept":true}}',
                                                              json.dumps(ledger), INITIAL_ROUTES))
            (root / "state/state.json").write_text(json.dumps(shared))
            git("add", "state")
            git("commit", "-m", "seed")
            git("push", "origin", "test")
            monitor = State.load(root / "state/state.json")
            monitor.data["news"]["added"] = True
            self.assertTrue(monitor.save())
            with (patch.object(checkpoint_module, "_ID_ONLY_TRIGGER", 4),
                  patch.object(checkpoint_module, "_ID_ONLY_RETAIN", 2)):
                writer = ExperimentalSharedGitLedger(root, "test")
                self.assertTrue(asyncio.run(writer.open()))
                initial = writer.data["candidate_news"][source]
                queue = delivery.ingest(source, route, initial, [row("1"), row("8", "2022-01-01")],
                                        max_ids=writer.max_ids)
                sends = []
                async def checkpoint(snapshot): return await writer.checkpoint(source, snapshot)
                async def render(article): return [payload(article["id"]), payload(article["id"])]
                async def send(page):
                    sends.append(page)
                    # Smaller synthetic IDs exercise protection of the just-completed record.
                    return SimpleNamespace(ok=True, message_id=str(len(sends)), ambiguous=False)
                result = asyncio.run(delivery.deliver_oldest(queue, source, route, as_of=NOW,
                    checkpoint=checkpoint, render=render, send=send, max_ids=writer.max_ids))
                self.assertEqual(len(sends), 2)
                self.assertEqual(result["posted"]["8"]["messages"], ["1", "2"])
                self.assertEqual(writer.data["candidate_news"][source]["posted"]["8"]["messages"], ["1", "2"])
                self.assertEqual(writer.data["candidate_news"][source]["posted"]["1"],
                                 {"compacted": True, "messages": ["101"]})
                asyncio.run(writer.close())
                publisher = ExperimentalSharedPublisher(root, "test")
                self.assertTrue(asyncio.run(publisher.publish()))
                git("checkout", "--", "state/state.json")
                git("pull", "--ff-only", "origin", "test")
                writer = ExperimentalSharedGitLedger(root, "test")
                self.assertTrue(asyncio.run(writer.open()))
                current = writer.data["candidate_news"][source]
                self.assertEqual(current["posted"]["8"]["messages"], ["1", "2"])
                self.assertEqual(delivery.ingest(source, route, current, [row("1"), row("8")],
                                                 max_ids=writer.max_ids)["pending"], [])
                self.assertEqual(writer.data["news"], {"kept": True, "added": True})
                asyncio.run(writer.close())
                head = git("rev-parse", "HEAD").decode().strip()
                self.assertTrue(asyncio.run(ExperimentalSharedRollback(root, "test").rollback(
                    INITIAL_ROUTES, expected_head=head, writers_paused=True)))
                git("pull", "--ff-only", "origin", "test")
                split = json.loads((root / "state/candidate_news.json").read_text())
                self.assertEqual(split["schema"], 2)  # tombstones require upgraded reader even below 10k
                separate = IsolatedGitLedger(root, "test")
                self.assertTrue(asyncio.run(separate.open()))
                self.assertEqual(set(separate.data["candidate_news"][source]["posted"]), set(current["posted"]))
                self.assertEqual(delivery.ingest(source, route, separate.data["candidate_news"][source],
                                                 [row("1"), row("8")], max_ids=separate.max_ids)["pending"], [])
                pending_separate = delivery.ingest(source, route, separate.data["candidate_news"][source],
                                                   [row("11", "2021-01-01")], max_ids=separate.max_ids)
                async def separate_checkpoint(snapshot): return await separate.checkpoint(source, snapshot)
                async def separate_render(article): return [payload(article["id"])]
                async def separate_send(page):
                    sends.append(page)
                    return SimpleNamespace(ok=True, message_id="9998", ambiguous=False)
                asyncio.run(delivery.deliver_oldest(pending_separate, source, route, as_of=NOW,
                    checkpoint=separate_checkpoint, render=separate_render, send=separate_send, max_ids=separate.max_ids))
                current = separate.data["candidate_news"][source]
                self.assertEqual(current["posted"]["11"]["messages"], ["9998"])
                asyncio.run(separate.close())
                git("pull", "--ff-only", "origin", "test")
                head = git("rev-parse", "HEAD").decode().strip()
                self.assertTrue(asyncio.run(ExperimentalSharedMigration(root, "test").migrate(
                    INITIAL_ROUTES, expected_head=head, writers_paused=True)))
                git("pull", "--ff-only", "origin", "test")
                reopened = ExperimentalSharedGitLedger(root, "test")
                self.assertTrue(asyncio.run(reopened.open()))
                self.assertEqual(set(reopened.data["candidate_news"][source]["posted"]), set(current["posted"]))
                self.assertEqual(len(sends), 3)
                writer = reopened
                pending = delivery.ingest(source, route, writer.data["candidate_news"][source],
                                          [row("9", "2020-01-01")], max_ids=writer.max_ids)
                acknowledged = []
                async def limited_checkpoint(snapshot):
                    if acknowledged:
                        serialize = writer._serialize_checkpoint_state
                        def constrained(data):
                            with patch.object(checkpoint_module, "_SHARED_FILE_MAX_BYTES", 1):
                                return serialize(data)
                        with patch.object(writer, "_serialize_checkpoint_state", side_effect=constrained):
                            return await writer.checkpoint(source, snapshot)
                    return await writer.checkpoint(source, snapshot)
                async def single_render(article): return [payload(article["id"])]
                async def acknowledged_send(page):
                    acknowledged.append(page)
                    return SimpleNamespace(ok=True, message_id="4", ambiguous=False)
                with self.assertRaises(delivery.DeliveryHold):
                    asyncio.run(delivery.deliver_oldest(pending, source, route, as_of=NOW,
                        checkpoint=limited_checkpoint, render=single_render, send=acknowledged_send, max_ids=writer.max_ids))
                self.assertEqual(len(acknowledged), 1)
                asyncio.run(writer.close())
                git("pull", "--ff-only", "origin", "test")
                writer = ExperimentalSharedGitLedger(root, "test")
                self.assertTrue(asyncio.run(writer.open()))
                held = writer.data["candidate_news"][source]
                self.assertTrue(held["partial"]["inflight"])
                with self.assertRaises(delivery.DeliveryHold):
                    asyncio.run(delivery.deliver_oldest(held, source, route, as_of=NOW,
                        checkpoint=checkpoint, render=single_render, send=acknowledged_send, max_ids=writer.max_ids))
                with self.assertRaises(delivery.DeliveryHold):
                    asyncio.run(reconcile_checkpointed(writer, source, route, article_id="9", page=1,
                        signature=held["partial"]["signature"], resolution="delivered", message_id="101"))
                self.assertTrue(writer.data["candidate_news"][source]["partial"]["inflight"])
                corrected = asyncio.run(reconcile_checkpointed(writer, source, route, article_id="9", page=1,
                    signature=held["partial"]["signature"], resolution="delivered", message_id="4"))
                complete = asyncio.run(delivery.deliver_oldest(corrected, source, route, as_of=NOW,
                    checkpoint=checkpoint, render=single_render, send=acknowledged_send, max_ids=writer.max_ids))
                self.assertEqual(complete["posted"]["9"]["messages"], ["4"])
                self.assertEqual(len(acknowledged), 1)
                self.assertEqual(delivery.ingest(source, route, complete, [row("1"), row("9")],
                                                 max_ids=writer.max_ids)["pending"], [])
                next_item = delivery.ingest(source, route, complete, [row("10", "2020-01-01")], max_ids=writer.max_ids)
                async def next_send(page): return SimpleNamespace(ok=True, message_id="5", ambiguous=False)
                asyncio.run(delivery.deliver_oldest(next_item, source, route, as_of=NOW,
                    checkpoint=checkpoint, render=single_render, send=next_send, max_ids=writer.max_ids))
                # The checkout base still has article 9 partially sent. Even a later
                # checkpoint must preserve it for the ordinary-state publisher.
                self.assertEqual(writer.data["candidate_news"][source]["posted"]["9"]["messages"], ["4"])
                self.assertIn("signature", writer.data["candidate_news"][source]["posted"]["9"])
                asyncio.run(writer.close())
                self.assertTrue(asyncio.run(ExperimentalSharedPublisher(root, "test").publish()))

    def test_real_runner_accepts_extended_ledger_and_only_sends_backdated_new_id(self):
        settings = load_settings({"ENABLED_FEATURES": "news", "NEWS_GAMES": "silverpalace",
                                  "NEWS_CANDIDATES_BACKFILL": "1", "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
        route = delivery.destination(settings, "silverpalace")[1]
        initial = empty_record("silverpalace", route)
        initial["posted"] = {str(i): {"messages": [str(100000 + i)], "signature": f"{i:064x}"}
                             for i in range(1, 10001)}
        class Ledger:
            max_ids = delivery.MAX_SHARED_IDS
            poisoned = False
            data = {"candidate_news": {"silverpalace": initial}}
            async def open(self): return True
            async def checkpoint(self, source, snapshot):
                self.data["candidate_news"][source] = copy.deepcopy(snapshot)
                return True

            async def reserve_ack(self, source, snapshot):
                return True
            async def close(self): pass
        ledger = Ledger()
        sent = []
        async def discover(_fetcher, _source):
            return [row("1", "2025-01-01"), row("20000", "2022-01-01")]
        async def render(_fetcher, _settings, _source, candidate):
            return [payload(candidate["id"])], {}
        async def send(_session, _settings, _source, page, **_kwargs):
            sent.append(page)
            return SimpleNamespace(ok=True, ambiguous=False, message_id="999999999")
        async def no_sleep(_seconds): pass
        ctx = SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=object(),
                              webhook=SimpleNamespace(session=object()), report=[], warnings=[])
        with (patch.object(runner, "authoritative_branch", return_value="test"),
              patch.object(runner, "ledger_for_checkout", return_value=ledger),
              patch.object(delivery, "discover", discover), patch.object(delivery, "render_candidate_animated", render),
              patch.object(delivery, "send_candidate_once", send), patch.object(runner.asyncio, "sleep", no_sleep)):
            asyncio.run(runner.run_candidate_news(ctx))
        self.assertEqual(ctx.warnings, [])
        self.assertEqual(len(sent), 1)
        self.assertEqual(ledger.data["candidate_news"]["silverpalace"]["posted"]["20000"]["messages"], ["999999999"])
        self.assertEqual(len(ledger.data["candidate_news"]["silverpalace"]["posted"]), 10001)
        self.assertIn("recorded=10001", ctx.report[-1])

    def test_extended_capacity_holds_without_eviction_or_requeue_at_boundary(self):
        source, route = "silverpalace", INITIAL_ROUTES["silverpalace"]
        record = empty_record(source, route)
        record["posted"] = {str(i): {"messages": [str(100000 + i)], "signature": f"{i:064x}"}
                            for i in range(1, delivery.MAX_SHARED_IDS + 1)}
        before = copy.deepcopy(record)
        self.assertEqual(delivery.ingest(source, route, record, [row("1")],
                                         max_ids=delivery.MAX_SHARED_IDS)["pending"], [])
        with self.assertRaises(delivery.DeliveryHold):
            delivery.ingest(source, route, record, [row("999999", "2022-01-01")], max_ids=delivery.MAX_SHARED_IDS)
        self.assertEqual(record, before)
        with self.assertRaises(delivery.DeliveryHold):
            delivery._validate(record, source, route, max_ids=delivery.MAX_SHARED_IDS + 1)

    def test_extended_shared_delivery_rollback_and_remigration_preserve_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()
            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout
            git("init", "--bare", str(remote))
            git("init", "-b", "test")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            git("remote", "add", "origin", str(remote))
            (root / "state").mkdir()
            source, route = "silverpalace", INITIAL_ROUTES["silverpalace"]
            ledger = initialized_ledger(INITIAL_ROUTES)
            ledger["candidate_news"][source]["posted"] = {
                str(i): {"messages": [str(100000 + i)], "signature": f"{i:064x}"} for i in range(1, 10001)}
            (root / "state/state.json").write_text('{"schema":1,"news":{"preserved":true}}')
            (root / "state/candidate_news.json").write_text(json.dumps(ledger))
            git("add", "state")
            git("commit", "-m", "legacy fixture")
            git("push", "origin", "test")
            head = git("rev-parse", "HEAD").decode().strip()
            self.assertTrue(asyncio.run(ExperimentalSharedMigration(root, "test").migrate(
                INITIAL_ROUTES, expected_head=head, writers_paused=True)))
            git("pull", "--ff-only", "origin", "test")
            writer = ExperimentalSharedGitLedger(root, "test")
            self.assertTrue(asyncio.run(writer.open()))
            original = writer.data["candidate_news"][source]
            rows = [row("1", "2024-01-01"), row("20000", "2023-01-01")]
            queued = delivery.ingest(source, route, original, rows, max_ids=writer.max_ids)
            self.assertEqual([r["id"] for r in queued["pending"]], ["20000"])
            monitor_state = State.load(root / "state/state.json")
            monitor_state.data["news"]["unrelated"] = {"status": "posted"}
            self.assertTrue(monitor_state.save())
            sent = []
            async def checkpoint(snapshot):
                return await writer.checkpoint(source, snapshot)
            async def render(article):
                return [payload(article["id"])]
            async def send(page):
                sent.append(page)
                return SimpleNamespace(ok=True, message_id="999999999", ambiguous=False)
            before = git("--git-dir", str(remote), "rev-parse", "refs/heads/test")
            with patch.object(checkpoint_module, "_ARCHIVE_TOTAL_BYTES", 1), self.assertRaises(delivery.DeliveryHold):
                asyncio.run(delivery.deliver_oldest(queued, source, route, as_of=NOW, checkpoint=checkpoint,
                                                   render=render, send=send, max_ids=writer.max_ids))
            self.assertTrue(writer.poisoned)
            self.assertEqual(sent, [])
            self.assertEqual(git("--git-dir", str(remote), "rev-parse", "refs/heads/test"), before)
            asyncio.run(writer.close())
            writer = ExperimentalSharedGitLedger(root, "test")
            self.assertTrue(asyncio.run(writer.open()))
            complete = asyncio.run(delivery.deliver_oldest(
                queued, source, route, as_of=NOW, checkpoint=checkpoint, render=render, send=send, max_ids=writer.max_ids))
            self.assertEqual(len(sent), 1)
            self.assertEqual(len(complete["posted"]), 10001)
            asyncio.run(writer.close())
            publisher = ExperimentalSharedPublisher(root, "test")
            self.assertTrue(asyncio.run(publisher.publish()))
            self.assertEqual(publisher.result, "pushed")
            git("checkout", "--", "state/state.json")  # disposable synthetic monitor state
            git("pull", "--ff-only", "origin", "test")
            writer = ExperimentalSharedGitLedger(root, "test")
            self.assertTrue(asyncio.run(writer.open()))
            self.assertEqual(writer.data["candidate_news"][source], complete)
            self.assertEqual(writer.data["news"]["unrelated"], {"status": "posted"})
            pending = delivery.ingest(source, route, complete, [row("30000", "2022-01-01")], max_ids=writer.max_ids)
            uncertain = []
            async def ambiguous(page):
                uncertain.append(page)
                return SimpleNamespace(ok=False, message_id=None, ambiguous=True)
            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(delivery.deliver_oldest(pending, source, route, as_of=NOW, checkpoint=checkpoint,
                                                   render=render, send=ambiguous, max_ids=writer.max_ids))
            asyncio.run(writer.close())
            git("pull", "--ff-only", "origin", "test")
            writer = ExperimentalSharedGitLedger(root, "test")
            self.assertTrue(asyncio.run(writer.open()))
            partial = writer.data["candidate_news"][source]["partial"]
            self.assertTrue(partial["inflight"])
            corrected = asyncio.run(reconcile_checkpointed(writer, source, route, article_id="30000", page=1,
                signature=partial["signature"], resolution="delivered", message_id="999999998"))
            complete = asyncio.run(delivery.deliver_oldest(corrected, source, route, as_of=NOW, checkpoint=checkpoint,
                                                          render=render, send=send, max_ids=writer.max_ids))
            self.assertEqual(len(complete["posted"]), 10002)
            self.assertEqual(len(uncertain), 1)
            self.assertEqual(len(sent), 1)  # confirmed final page is never resent
            rows.append(row("30000", "2022-01-01"))
            # A successful POST does not guarantee that its larger acknowledgement
            # fits. Force a serialized-size failure only after the durable intent.
            pending = delivery.ingest(source, route, complete, [row("35000", "2021-06-01")], max_ids=writer.max_ids)
            acknowledged = []
            async def size_limited_checkpoint(snapshot):
                if acknowledged:
                    serialize = writer._serialize_checkpoint_state
                    def constrained_serialize(data):
                        with patch.object(checkpoint_module, "_SHARED_FILE_MAX_BYTES", 1):
                            return serialize(data)
                    with patch.object(writer, "_serialize_checkpoint_state", side_effect=constrained_serialize):
                        return await writer.checkpoint(source, snapshot)
                return await writer.checkpoint(source, snapshot)
            async def successful_send(page):
                acknowledged.append(page)
                return SimpleNamespace(ok=True, message_id="999999996", ambiguous=False)
            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(delivery.deliver_oldest(pending, source, route, as_of=NOW,
                    checkpoint=size_limited_checkpoint, render=render, send=successful_send, max_ids=writer.max_ids))
            self.assertTrue(writer.poisoned)
            self.assertEqual(len(acknowledged), 1)
            asyncio.run(writer.close())
            git("pull", "--ff-only", "origin", "test")
            writer = ExperimentalSharedGitLedger(root, "test")
            self.assertTrue(asyncio.run(writer.open()))
            held = writer.data["candidate_news"][source]
            self.assertTrue(held["partial"]["inflight"])
            self.assertNotIn("35000", held["posted"])
            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(delivery.deliver_oldest(held, source, route, as_of=NOW,
                    checkpoint=checkpoint, render=render, send=successful_send, max_ids=writer.max_ids))
            self.assertEqual(len(acknowledged), 1)
            corrected = asyncio.run(reconcile_checkpointed(writer, source, route, article_id="35000", page=1,
                signature=held["partial"]["signature"], resolution="delivered", message_id="999999996"))
            complete = asyncio.run(delivery.deliver_oldest(corrected, source, route, as_of=NOW,
                checkpoint=checkpoint, render=render, send=successful_send, max_ids=writer.max_ids))
            self.assertEqual(complete["posted"]["35000"]["messages"], ["999999996"])
            self.assertEqual(len(acknowledged), 1)
            rows.append(row("35000", "2021-06-01"))
            asyncio.run(writer.close())
            saved = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(saved["candidate_news"][source]["version"], 3)
            self.assertEqual(expand_completed(saved["candidate_news"][source], source, route), complete)
            self.assertEqual(saved["news"], {"preserved": True, "unrelated": {"status": "posted"}})
            git("pull", "--ff-only", "origin", "test")
            head = git("rev-parse", "HEAD").decode().strip()
            self.assertTrue(asyncio.run(ExperimentalSharedRollback(root, "test").rollback(
                INITIAL_ROUTES, expected_head=head, writers_paused=True)))
            git("pull", "--ff-only", "origin", "test")
            separated = json.loads((root / "state/candidate_news.json").read_text())
            self.assertEqual(separated["schema"], 2)
            separate = IsolatedGitLedger(root, "test")
            self.assertTrue(asyncio.run(separate.open()))
            self.assertEqual(separate.max_ids, delivery.MAX_SHARED_IDS)
            self.assertEqual(separate.data["candidate_news"][source], complete)
            self.assertEqual(delivery.ingest(source, route, complete, rows, max_ids=separate.max_ids)["pending"], [])
            pending = delivery.ingest(source, route, complete, [row("40000", "2021-01-01")], max_ids=separate.max_ids)
            async def separate_checkpoint(snapshot):
                return await separate.checkpoint(source, snapshot)
            async def separate_send(page):
                sent.append(page)
                return SimpleNamespace(ok=True, message_id="999999997", ambiguous=False)
            complete = asyncio.run(delivery.deliver_oldest(pending, source, route, as_of=NOW,
                checkpoint=separate_checkpoint, render=render, send=separate_send, max_ids=separate.max_ids))
            rows.append(row("40000", "2021-01-01"))
            asyncio.run(separate.close())
            git("pull", "--ff-only", "origin", "test")
            head = git("rev-parse", "HEAD").decode().strip()
            self.assertTrue(asyncio.run(ExperimentalSharedMigration(root, "test").migrate(
                INITIAL_ROUTES, expected_head=head, writers_paused=True)))
            git("pull", "--ff-only", "origin", "test")
            again = ExperimentalSharedGitLedger(root, "test")
            self.assertTrue(asyncio.run(again.open()))
            self.assertEqual(again.data["candidate_news"][source], complete)
            self.assertEqual(delivery.ingest(source, route, complete, rows, max_ids=again.max_ids)["pending"], [])
            asyncio.run(again.close())
            self.assertEqual(len(sent), 2)

    def test_shared_checkpoint_recompresses_only_changed_source_and_preserves_other_encodings(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()
            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout
            git("init", "--bare", str(remote))
            git("init", "-b", "test")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            git("remote", "add", "origin", str(remote))
            (root / "state").mkdir()
            initial = initialized_ledger(INITIAL_ROUTES)
            for record in initial["candidate_news"].values():
                record["posted"] = {str(i): {"messages": [str(100000 + i)], "signature": f"{i:064x}"}
                                    for i in range(1, 251)}
            shared = _pack_shared_state(prepare_shared_state('{"schema":1}', json.dumps(initial), INITIAL_ROUTES))
            # Preserve a valid uncompressed record, even though it meets the threshold.
            shared["candidate_news"]["endfield"] = copy.deepcopy(initial["candidate_news"]["endfield"])
            (root / "state/state.json").write_text(json.dumps(shared))
            git("add", "state/state.json")
            git("commit", "-m", "shared fixture")
            git("push", "origin", "test")
            writer = ExperimentalSharedGitLedger(root, "test")
            self.assertTrue(asyncio.run(writer.open()))
            try:
                record = delivery.ingest("silverpalace", INITIAL_ROUTES["silverpalace"],
                                         writer.data["candidate_news"]["silverpalace"], [row("999")])
                with patch.object(checkpoint_module, "compact_completed", wraps=compact_completed) as compact:
                    self.assertTrue(asyncio.run(writer.checkpoint("silverpalace", record)))
                self.assertEqual(compact.call_count, 1)
                self.assertEqual(compact.call_args.args[1], "silverpalace")
            finally:
                asyncio.run(writer.close())
            saved = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(saved["candidate_news"]["nte"], shared["candidate_news"]["nte"])
            self.assertEqual(saved["candidate_news"]["endfield"], shared["candidate_news"]["endfield"])
            self.assertEqual(expand_completed(saved["candidate_news"]["silverpalace"], "silverpalace",
                                              INITIAL_ROUTES["silverpalace"]), record)
            split_state, split_ledger = prepare_separate_state(json.dumps(saved), INITIAL_ROUTES)
            self.assertNotIn("candidate_news", split_state)
            self.assertEqual(split_ledger["candidate_news"]["nte"], initial["candidate_news"]["nte"])
            self.assertEqual(split_ledger["candidate_news"]["endfield"], initial["candidate_news"]["endfield"])
            self.assertEqual(split_ledger["candidate_news"]["silverpalace"], record)

    def test_archived_shared_migration_delivery_publisher_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, root = base / "remote.git", base / "root"
            root.mkdir()
            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout
            git("init", "--bare", str(remote))
            git("init", "-b", "test")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            ledger = initialized_ledger(INITIAL_ROUTES)
            source, route = "silverpalace", INITIAL_ROUTES["silverpalace"]
            old = ledger["candidate_news"][source]
            old["posted"] = {str(i): {"messages": [str(100000 + i)], "signature": f"{i:064x}"}
                             for i in range(1, 251)}
            # IDs and publication timestamps from manual runs 7709/7710; message IDs are synthetic.
            observed = {"genshin": [("47597059", 1795924802)], "starrail": [("47597060", 1795924805)],
                        "zzz": [("47597058", 1795924802), ("47597306", 1795926605)]}
            news = {game: {"floor": 1794362701, "records": {
                aid: {"status": "posted", "ts": ts, "messages": [str(800000 + n)]}
                for n, (aid, ts) in enumerate(entries)}} for game, entries in observed.items()}
            (root / "state/state.json").write_text(json.dumps({"schema": 1, "codes": {}, "news": news}))
            (root / "state/candidate_news.json").write_text(json.dumps(ledger))
            git("add", "state")
            git("commit", "-m", "initial")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "HEAD:refs/heads/test")
            head = git("rev-parse", "HEAD").decode().strip()
            migration = ExperimentalSharedMigration(root, "test")
            self.assertTrue(asyncio.run(migration.migrate(INITIAL_ROUTES, expected_head=head, writers_paused=True)))
            git("pull", "--ff-only", "origin", "test")
            shared_raw = json.loads(git("show", "HEAD:state/state.json"))
            self.assertEqual(shared_raw["news"], news)
            packed = shared_raw["candidate_news"][source]
            self.assertEqual(packed["version"], 2)
            self.assertEqual(len(packed["posted"]), 100)
            self.assertEqual(packed["archive"]["count"], 150)
            self.assertEqual(expand_completed(packed, source, route), old)

            writer = ExperimentalSharedGitLedger(root, "test")
            self.assertTrue(asyncio.run(writer.open()))
            prior = writer.data["candidate_news"][source]
            queued = delivery.ingest(source, route, prior, [row("1", "2023-01-01"), row("999", "2022-01-01")])
            self.assertEqual([r["id"] for r in queued["pending"]], ["999"])
            local = State.load(root / "state/state.json")
            local.code_records("genshin")["EXAMPLE"] = {"status": "posted"}
            self.assertTrue(local.save())
            sends = []
            async def checkpoint(snapshot):
                return await writer.checkpoint(source, snapshot)
            async def render(article):
                return [payload(article["id"])]
            async def send(card):
                sends.append(card)
                return SimpleNamespace(ok=True, message_id="900001", ambiguous=False)
            complete = asyncio.run(delivery.deliver_oldest(queued, source, route, as_of=NOW,
                                   checkpoint=checkpoint, render=render, send=send))
            self.assertEqual(len(sends), 1)
            self.assertEqual(len(complete["posted"]), 251)
            asyncio.run(writer.close())
            raw_after = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(raw_after["candidate_news"][source]["version"], 2)
            self.assertEqual(expand_completed(raw_after["candidate_news"][source], source, route), complete)
            publisher = ExperimentalSharedPublisher(root, "test")
            self.assertTrue(asyncio.run(publisher.publish()))
            self.assertEqual(publisher.result, "pushed")
            published = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(published["candidate_news"], raw_after["candidate_news"])
            self.assertEqual(published["news"], news)
            self.assertEqual(published["codes"]["genshin"]["EXAMPLE"], {"status": "posted"})

            git("checkout", "--", "state/state.json")
            git("pull", "--ff-only", "origin", "test")
            new_head = git("rev-parse", "HEAD").decode().strip()
            rollback = ExperimentalSharedRollback(root, "test")
            self.assertTrue(asyncio.run(rollback.rollback(INITIAL_ROUTES, expected_head=new_head, writers_paused=True)))
            restored = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/candidate_news.json"))
            restored_main = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(restored_main["news"], news)
            self.assertEqual(restored["candidate_news"][source], complete)
            self.assertEqual(restored["candidate_news"][source]["version"], 1)
            replay = delivery.ingest(source, route, restored["candidate_news"][source],
                                     [row("1"), row("999")])
            self.assertEqual(replay["pending"], [])
            self.assertEqual(len(sends), 1)

    def test_checkpoint_rejects_lost_evidence_in_separate_and_shared_modes(self):
        for shared in (False, True):
            with self.subTest(shared=shared), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                remote, root = base / "remote.git", base / "root"
                root.mkdir()
                def git(*args, _root=root):
                    return subprocess.run(["git", *args], cwd=_root, capture_output=True, check=True).stdout
                git("init", "--bare", str(remote))
                git("init", "-b", "test")
                git("config", "user.name", "Test")
                git("config", "user.email", "test@example.invalid")
                (root / "state").mkdir()
                ledger = initialized_ledger(INITIAL_ROUTES)
                prior = ledger["candidate_news"]["silverpalace"]
                prior["posted"]["1"] = {"messages": ["101"], "signature": "a" * 64}
                prior["pending"] = [row("2")]
                prior["partial"] = {"id": "2", "signature": "b" * 64, "pages": 2,
                                    "messages": ["102"], "inflight": True}
                state = {"schema": 1}
                if shared:
                    state = prepare_shared_state(json.dumps(state), json.dumps(ledger), INITIAL_ROUTES)
                else:
                    (root / "state/candidate_news.json").write_text(json.dumps(ledger))
                (root / "state/state.json").write_text(json.dumps(state))
                git("add", "state")
                git("commit", "-m", "initial")
                git("remote", "add", "origin", str(remote))
                git("push", "origin", "HEAD:refs/heads/test")
                head = git("rev-parse", "HEAD")
                bad = []
                changed = copy.deepcopy(prior)
                del changed["posted"]["1"]
                bad.append(changed)
                changed = copy.deepcopy(prior)
                changed["pending"][0]["title"] = "replacement"
                bad.append(changed)
                changed = copy.deepcopy(prior)
                changed["partial"]["messages"] = []
                bad.append(changed)
                changed = copy.deepcopy(prior)
                changed["route"] = "d" * 16
                bad.append(changed)
                changed = copy.deepcopy(prior)
                changed["pending"] = []
                changed["partial"] = None
                changed["posted"]["2"] = {"messages": ["102"], "signature": "b" * 64}
                bad.append(changed)
                cls = ExperimentalSharedGitLedger if shared else IsolatedGitLedger
                for altered in bad:
                    writer = cls(root, "test")
                    self.assertTrue(asyncio.run(writer.open()))
                    self.assertFalse(asyncio.run(writer.checkpoint("silverpalace", altered)))
                    self.assertTrue(writer.poisoned)
                    asyncio.run(writer.close())
                    self.assertEqual(git("--git-dir", str(remote), "rev-parse", "refs/heads/test"), head)
                completed = copy.deepcopy(prior)
                completed["pending"] = []
                completed["partial"] = None
                completed["posted"]["2"] = {"messages": ["102", "103"], "signature": "b" * 64}
                writer = cls(root, "test")
                self.assertTrue(asyncio.run(writer.open()))
                self.assertTrue(asyncio.run(writer.checkpoint("silverpalace", completed)))
                asyncio.run(writer.close())
                self.assertNotEqual(git("--git-dir", str(remote), "rev-parse", "refs/heads/test"), head)

    def test_shared_conversion_preserves_all_records_and_rejects_ambiguous_inputs(self):
        state = {"schema": 1, "codes": {"genshin": {"EXAMPLE": {"status": "posted"}}},
                 "news": {"genshin": {"floor": 123}}, "custom": ["untouched"]}
        ledger = initialized_ledger(INITIAL_ROUTES)
        silver = ledger["candidate_news"]["silverpalace"]
        silver["posted"]["1"] = {"messages": ["101", "102"], "signature": "a" * 64}
        silver["pending"] = [row("2")]
        silver["partial"] = {"id": "2", "signature": "b" * 64, "pages": 2,
                             "messages": ["103"], "inflight": True}
        state_before, ledger_before = copy.deepcopy(state), copy.deepcopy(ledger)

        def convert(a=state, b=ledger, routes=INITIAL_ROUTES):
            return prepare_shared_state(json.dumps(a), json.dumps(b), routes)

        combined = convert()
        self.assertEqual(state, state_before)
        self.assertEqual(ledger, ledger_before)
        self.assertEqual(combined["candidate_news"], ledger["candidate_news"])
        self.assertEqual({k: v for k, v in combined.items() if k not in ("candidate_news", "candidate_news_storage")}, state)
        combined["candidate_news"]["silverpalace"]["posted"]["1"]["messages"].append("104")
        self.assertEqual(ledger, ledger_before)  # no alias back to either input

        for bad_state in ({**state, "candidate_news": {}}, {**state, "candidate_news_storage": "shared-v1"},
                          {**state, "schema": True}, {**state, "codes": []}, []):
            with self.subTest(state=bad_state), self.assertRaises(ValueError):
                convert(a=bad_state)
        for bad_ledger in ({"schema": 1, "candidate_news": {}}, {**ledger, "extra": {}},
                           {**ledger, "schema": True}, []):
            with self.subTest(ledger=bad_ledger), self.assertRaises(ValueError):
                convert(b=bad_ledger)
        for routes in ({}, {**INITIAL_ROUTES, "nte": INITIAL_ROUTES["endfield"]},
                       {**INITIAL_ROUTES, "nte": "d" * 16}):
            with self.subTest(routes=routes), self.assertRaises(ValueError):
                convert(routes=routes)
        with self.assertRaises(ValueError):
            prepare_shared_state('{"schema":1,"schema":1}', json.dumps(ledger), INITIAL_ROUTES)
        for raw in ('{"schema":1,"other":NaN}', '{"schema":1,"other":1e500}',
                    '{"schema":1,"other":-1e500}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                prepare_shared_state(raw, json.dumps(ledger), INITIAL_ROUTES)
        self.assertEqual(checkpoint_module._strict_json('{"number":1.5}')["number"], 1.5)
        with self.assertRaises(ValueError):
            ExperimentalSharedGitLedger(ROOT, "test")._serialize_checkpoint_state({"schema": 1, "bad": float("inf")})

    def test_transition_head_race_never_overwrites_newer_remote(self):
        for operation in ("migrate", "rollback", "add-source"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as tmp:
                root, remote = Path(tmp) / "work", Path(tmp) / "remote.git"
                root.mkdir()
                def git(*args, cwd=root):
                    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout
                git("init", "--bare", str(remote))
                git("init", "-b", "test")
                git("config", "user.name", "Test")
                git("config", "user.email", "test@example.invalid")
                git("remote", "add", "origin", str(remote))
                (root / "state").mkdir()
                ledger = initialized_ledger(INITIAL_ROUTES)
                state = {"schema": 1, "news": {"before": True}}
                if operation == "rollback":
                    state = prepare_shared_state(json.dumps(state), json.dumps(ledger), INITIAL_ROUTES)
                else:
                    (root / "state/candidate_news.json").write_text(json.dumps(ledger))
                (root / "state/state.json").write_text(json.dumps(state))
                git("add", "state")
                git("commit", "-m", "approved")
                git("push", "origin", "test")
                head = git("rev-parse", "HEAD").decode().strip()
                writer = (ExperimentalCandidateSourceAddition(root, "test") if operation == "add-source" else
                          ExperimentalSharedRollback(root, "test") if operation == "rollback" else
                          ExperimentalSharedMigration(root, "test"))
                real_git = writer._git
                advanced = []
                def racing_git(cwd, *args, _advanced=advanced, _state=state, _root=root, _real_git=real_git, _git=git):
                    if args[:2] == ("worktree", "add") and not _advanced:
                        changed = copy.deepcopy(_state)
                        changed["news"]["newer"] = True
                        (_root / "state/state.json").write_text(json.dumps(changed))
                        _git("add", "state/state.json")
                        _git("commit", "-m", "concurrent state")
                        _git("push", "origin", "test")
                        _advanced.append(_git("rev-parse", "HEAD").decode().strip())
                    return _real_git(cwd, *args)
                with patch.object(writer, "_git", side_effect=racing_git):
                    if operation == "add-source":
                        sources = delivery.SOURCES | {"future"}
                        spec = delivery.CandidateSource("Future", "Future", delivery.silverpalace, "date")
                        with (patch.object(delivery, "SOURCES", sources), patch.object(checkpoint_module, "SOURCES", sources),
                              patch.object(checkpoint_module, "CANDIDATE_SOURCE_ADDITION_ALLOWLIST", frozenset({"future"})),
                              patch.dict(delivery.CANDIDATE_SOURCES, {"future": spec})):
                            ok = asyncio.run(writer.add_source({**INITIAL_ROUTES, "future": "d" * 16}, "future",
                                storage="separate", expected_head=head, writers_paused=True, evidence_verified=True))
                    elif operation == "rollback":
                        ok = asyncio.run(writer.rollback(INITIAL_ROUTES, expected_head=head, writers_paused=True))
                    else:
                        ok = asyncio.run(writer.migrate(INITIAL_ROUTES, expected_head=head, writers_paused=True))
                self.assertFalse(ok)
                self.assertEqual(len(advanced), 1)
                self.assertEqual(git("--git-dir", str(remote), "rev-parse", "refs/heads/test").decode().strip(), advanced[0])
                self.assertTrue(json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))["news"]["newer"])

    def test_shared_migration_atomic_and_rollback_preparation_keeps_later_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, branch = Path(tmp), "test"
            root, remote = base / "root", base / "remote.git"
            root.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout

            git("init", "--bare", str(remote))
            git("init", "-b", branch)
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            state = {"schema": 1, "codes": {"genshin": {"older": "kept"}}}
            ledger = initialized_ledger(INITIAL_ROUTES)
            ledger["candidate_news"]["silverpalace"]["posted"]["1"] = {"messages": ["101"], "signature": "a" * 64}
            (root / "state/state.json").write_text(json.dumps(state), encoding="utf-8")
            (root / "state/candidate_news.json").write_text(json.dumps(ledger), encoding="utf-8")
            git("add", "state")
            git("commit", "-m", "before migration")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "HEAD:refs/heads/test")
            self.assertEqual(checkout_storage_mode(root, check_worktree=True), "separate")
            self.assertIsInstance(ledger_for_checkout(root, branch), IsolatedGitLedger)
            old_head = git("rev-parse", "HEAD").decode().strip()
            refused = ExperimentalSharedMigration(root, branch)
            self.assertFalse(asyncio.run(refused.migrate(INITIAL_ROUTES, expected_head=old_head)))
            self.assertTrue(refused.poisoned)
            self.assertEqual(git("--git-dir", str(remote), "rev-parse", "refs/heads/test").decode().strip(), old_head)
            refused = ExperimentalSharedMigration(root, branch)
            self.assertFalse(asyncio.run(refused.migrate(INITIAL_ROUTES, expected_head="0" * 40, writers_paused=True)))
            self.assertTrue(refused.poisoned)
            migrate = ExperimentalSharedMigration(root, branch)
            self.assertTrue(asyncio.run(migrate.migrate(INITIAL_ROUTES, expected_head=old_head, writers_paused=True)))
            new_head = git("--git-dir", str(remote), "rev-parse", "refs/heads/test").decode().strip()
            self.assertNotEqual(new_head, old_head)
            changed = git("--git-dir", str(remote), "diff-tree", "--no-commit-id", "--name-only", "-r", new_head)
            self.assertEqual(set(changed.splitlines()), {b"state/state.json", b"state/candidate_news.json"})
            shared = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(shared["codes"], state["codes"])
            self.assertEqual(shared["candidate_news"], ledger["candidate_news"])
            self.assertEqual(json.loads(git("--git-dir", str(remote), "show", old_head + ":state/candidate_news.json")), ledger)
            self.assertEqual(git("rev-parse", "HEAD").decode().strip(), old_head)
            self.assertEqual(json.loads((root / "state/state.json").read_text()), state)
            # Backout must split the CURRENT state, not restore old_head and lose later evidence.
            shared["candidate_news"]["silverpalace"]["posted"]["2"] = {"messages": ["102"], "signature": "b" * 64}
            shared["codes"]["genshin"]["later"] = "kept"
            split_state, split_ledger = prepare_separate_state(json.dumps(shared), INITIAL_ROUTES)
            self.assertEqual(split_state["codes"]["genshin"]["later"], "kept")
            self.assertEqual(split_ledger["candidate_news"]["silverpalace"]["posted"]["2"]["messages"], ["102"])
            self.assertNotIn("candidate_news", split_state)
            self.assertNotIn("candidate_news_storage", split_state)
            with self.assertRaises(ValueError):
                prepare_separate_state(json.dumps(shared), {**INITIAL_ROUTES, "nte": "d" * 16})

            # Exercise a real later checkpoint, then atomically split its latest
            # state in another checkout rather than reverting the pre-migration tip.
            git("pull", "--ff-only", "origin", branch)
            self.assertEqual(checkout_storage_mode(root, state_path=root / "state/state.json", check_worktree=True), "shared")
            self.assertIsInstance(ledger_for_checkout(root, branch), ExperimentalSharedGitLedger)
            with self.assertRaises(ValueError):
                checkout_storage_mode(root, state_path=root / "other.json", check_worktree=True)
            checkpoint = ExperimentalSharedGitLedger(root, branch)
            self.assertTrue(asyncio.run(checkpoint.open()))
            record = delivery.ingest("silverpalace", INITIAL_ROUTES["silverpalace"],
                                     checkpoint.data["candidate_news"]["silverpalace"], [row("2")])
            record["partial"] = {"id": "2", "signature": "b" * 64, "pages": 2,
                                 "messages": ["102"], "inflight": True}
            self.assertTrue(asyncio.run(checkpoint.checkpoint("silverpalace", record)))
            asyncio.run(checkpoint.close())
            git("pull", "--ff-only", "origin", branch)
            state_path = root / "state/state.json"
            current = json.loads(state_path.read_text())
            current["codes"]["genshin"]["later"] = "kept"
            state_path.write_text(json.dumps(current), encoding="utf-8")
            self.assertTrue(asyncio.run(ExperimentalSharedPublisher(root, branch).publish()))
            fresh = base / "rollback"
            subprocess.run(["git", "clone", "-b", branch, str(remote), str(fresh)], cwd=base,
                           capture_output=True, check=True)
            latest = subprocess.run(["git", "rev-parse", "HEAD"], cwd=fresh, capture_output=True,
                                    check=True).stdout.decode().strip()
            self.assertFalse(asyncio.run(ExperimentalSharedRollback(fresh, branch).rollback(
                INITIAL_ROUTES, expected_head=latest)))
            self.assertFalse(asyncio.run(ExperimentalSharedRollback(fresh, branch).rollback(
                {**INITIAL_ROUTES, "nte": "d" * 16}, expected_head=latest, writers_paused=True)))
            self.assertTrue(asyncio.run(ExperimentalSharedRollback(fresh, branch).rollback(
                INITIAL_ROUTES, expected_head=latest, writers_paused=True)))
            recovered_state = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            recovered_ledger = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/candidate_news.json"))
            self.assertEqual(recovered_state["codes"]["genshin"]["later"], "kept")
            self.assertNotIn("candidate_news", recovered_state)
            self.assertEqual(recovered_ledger["candidate_news"]["silverpalace"], record)
            self.assertEqual(recovered_ledger["candidate_news"]["silverpalace"]["posted"]["1"]["messages"], ["101"])
            self.assertTrue(recovered_ledger["candidate_news"]["silverpalace"]["partial"]["inflight"])

    def test_shared_monitor_reconciliation_preserves_both_writers_or_holds(self):
        ledger = initialized_ledger(INITIAL_ROUTES)
        silver = ledger["candidate_news"]["silverpalace"]
        silver["posted"]["1"] = {"messages": ["101"], "signature": "a" * 64}
        silver["pending"] = [row("2")]
        silver["partial"] = {"id": "2", "signature": "b" * 64, "pages": 2,
                             "messages": ["102"], "inflight": True}
        base = prepare_shared_state('{"schema":1,"codes":{"genshin":{}}}', json.dumps(ledger), INITIAL_ROUTES)
        local, remote = copy.deepcopy(base), copy.deepcopy(base)
        local["codes"]["genshin"]["NEW"] = {"status": "posted"}
        local["youtube"] = {"wuwa": {"baseline": True, "videos": {"fixture": {"status": "pending"}}}}
        after = remote["candidate_news"]["silverpalace"]
        after["posted"]["2"] = {"messages": ["102", "103"], "signature": "b" * 64}
        after["pending"], after["partial"] = [], None

        def merge(a=base, b=local, c=remote):
            return reconcile_shared_state(json.dumps(a), json.dumps(b), json.dumps(c))

        result = merge()
        self.assertEqual(result["youtube"], local["youtube"])
        self.assertEqual(result["codes"], local["codes"])
        self.assertEqual(result["candidate_news"], remote["candidate_news"])
        self.assertEqual(base["candidate_news"], ledger["candidate_news"])
        self.assertEqual(local["candidate_news"], base["candidate_news"])
        self.assertEqual(remote["codes"], base["codes"])

        mutated_local = copy.deepcopy(local)
        mutated_local["candidate_news"]["silverpalace"]["posted"]["1"]["messages"] = ["999"]
        with self.assertRaises(ValueError):
            merge(b=mutated_local)
        remote_feature = copy.deepcopy(remote)
        remote_feature["codes"]["genshin"]["OTHER"] = {"status": "posted"}
        with self.assertRaises(ValueError):
            merge(c=remote_feature)
        concurrent_youtube = copy.deepcopy(remote)
        concurrent_youtube["youtube"] = {"wuwa": {"unexpected": "second writer"}}
        with self.assertRaises(ValueError):
            merge(c=concurrent_youtube)
        remote_missing = copy.deepcopy(remote)
        del remote_missing["candidate_news"]["silverpalace"]["posted"]["1"]
        with self.assertRaises(ValueError):
            merge(c=remote_missing)
        remote_lost_partial = copy.deepcopy(remote)
        del remote_lost_partial["candidate_news"]["silverpalace"]["posted"]["2"]
        with self.assertRaises(ValueError):
            merge(c=remote_lost_partial)
        remote_changed_partial = copy.deepcopy(base)
        remote_changed_partial["candidate_news"]["silverpalace"]["partial"]["messages"] = ["999"]
        with self.assertRaises(ValueError):
            merge(c=remote_changed_partial)
        remote_route = copy.deepcopy(remote)
        remote_route["candidate_news"]["silverpalace"]["route"] = "d" * 16
        with self.assertRaises(ValueError):
            merge(c=remote_route)

    def test_experimental_shared_checkpoint_isolated_from_monitor_and_stale_writers(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, branch = Path(tmp), "test"
            remote, seed = base / "remote.git", base / "seed"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(seed, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            old = {"schema": 1, "codes": {"genshin": {"existing": "keep"}}}
            combined = prepare_shared_state(json.dumps(old), json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
            path = seed / "state/state.json"
            path.write_text(json.dumps(combined), encoding="utf-8")
            git(seed, "add", "state/state.json")
            git(seed, "commit", "-m", "shared initial")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", "HEAD:refs/heads/test")
            other = base / "other"
            git(base, "clone", "-b", branch, str(remote), str(other))
            first, stale = ExperimentalSharedGitLedger(seed, branch), ExperimentalSharedGitLedger(other, branch)
            self.assertTrue(asyncio.run(first.open()))
            self.assertTrue(asyncio.run(stale.open()))
            try:
                # Simulate unrelated in-memory and on-disk monitor changes after opening.
                local = copy.deepcopy(combined)
                local["codes"]["genshin"]["uncommitted"] = "must not be published"
                path.write_text(json.dumps(local), encoding="utf-8")
                queued = delivery.ingest("silverpalace", INITIAL_ROUTES["silverpalace"],
                                         combined["candidate_news"]["silverpalace"], [row("1")])
                self.assertTrue(asyncio.run(first.checkpoint("silverpalace", queued)))
                self.assertFalse(asyncio.run(stale.checkpoint("silverpalace", queued)))
                self.assertTrue(stale.poisoned)
                saved = json.loads(git(seed, "--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
                self.assertEqual(saved["codes"], old["codes"])
                self.assertEqual(saved["candidate_news"]["silverpalace"], queued)
                self.assertEqual(saved["candidate_news"]["nte"], combined["candidate_news"]["nte"])
                self.assertEqual(json.loads(path.read_text()), local)
            finally:
                asyncio.run(first.close())
                asyncio.run(stale.close())
            self.assertEqual(git(seed, "worktree", "list", "--porcelain").count(b"worktree "), 1)

    def _exercise_shared_competing_delivery(self, archived):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(root, "init", "--bare", str(remote))
            git(root, "init", "-b", "test")
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            ledger = initialized_ledger(INITIAL_ROUTES)
            if archived:
                ledger["candidate_news"]["silverpalace"]["posted"] = {
                    str(i): {"messages": [str(100000 + i)], "signature": f"{i:064x}"}
                    for i in range(2, 252)}
            queued = delivery.ingest("silverpalace", INITIAL_ROUTES["silverpalace"],
                                     ledger["candidate_news"]["silverpalace"], [row("1")])
            ledger["candidate_news"]["silverpalace"] = queued
            shared = prepare_shared_state('{"schema":1}', json.dumps(ledger), INITIAL_ROUTES)
            if archived:
                shared = _pack_shared_state(shared)
                self.assertEqual(shared["candidate_news"]["silverpalace"]["version"], 2)
            (root / "state/state.json").write_text(json.dumps(shared), encoding="utf-8")
            git(root, "add", "state")
            git(root, "commit", "-m", "initial")
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "HEAD:refs/heads/test")
            other = base / "other"
            git(base, "clone", "-b", "test", str(remote), str(other))
            writers = [ExperimentalSharedGitLedger(root, "test"), ExperimentalSharedGitLedger(other, "test")]
            for writer in writers:
                self.assertTrue(asyncio.run(writer.open()))
            barrier = threading.Barrier(2, timeout=20)
            for writer in writers:
                actual, paused = writer._git, [False]

                def coordinated(cwd, *args, _actual=actual, _paused=paused):
                    if args and args[0] == "push" and not _paused[0]:
                        _paused[0] = True
                        barrier.wait()
                    return _actual(cwd, *args)

                writer._git = coordinated
            sends = []

            async def render(candidate): return [payload(candidate["id"])]

            async def send(card):
                saved = json.loads(git(root, "--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
                self.assertTrue(saved["candidate_news"]["silverpalace"]["partial"]["inflight"])
                sends.append(card)
                return SimpleNamespace(ok=True, ambiguous=False, message_id="101")

            async def compete():
                async def one(writer):
                    async def save(snapshot): return await writer.checkpoint("silverpalace", snapshot)
                    return await delivery.deliver_oldest(queued, "silverpalace", INITIAL_ROUTES["silverpalace"],
                                                         as_of=NOW, checkpoint=save, render=render, send=send)
                return await asyncio.gather(*(one(writer) for writer in writers), return_exceptions=True)

            try:
                with patch.dict("os.environ", {"GIT_AUTHOR_DATE": "2026-01-01T00:00:00+0000",
                                               "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000"}):
                    result = asyncio.run(compete())
                self.assertEqual(len(sends), 1)
                self.assertEqual(sum(isinstance(value, Exception) for value in result), 1)
                saved = json.loads(git(root, "--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
                record = saved["candidate_news"]["silverpalace"]
                if archived:
                    self.assertEqual(record["version"], 2)
                    record = expand_completed(record, "silverpalace", INITIAL_ROUTES["silverpalace"])
                    self.assertEqual(len(record["posted"]), 251)
                self.assertEqual(record["posted"]["1"]["messages"], ["101"])
            finally:
                for writer in writers:
                    asyncio.run(writer.close())

    def test_experimental_shared_competing_delivery_only_one_sends(self):
        self._exercise_shared_competing_delivery(False)

    def test_archived_shared_competing_delivery_only_one_sends(self):
        self._exercise_shared_competing_delivery(True)

    def test_experimental_shared_publisher_reconciles_checkpoint_and_monitor_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout

            git("init", "--bare", str(remote))
            git("init", "-b", "test")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            (root / "config").mkdir()
            original = prepare_shared_state('{"schema":1,"codes":{"genshin":{}}}',
                                            json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
            path, seed = root / "state/state.json", root / "config/program_announcements.json"
            path.write_text(json.dumps(original), encoding="utf-8")
            seed.write_text('{"old":1}\n', encoding="utf-8")
            git("add", "state", "config")
            git("commit", "-m", "initial")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "HEAD:refs/heads/test")
            original_head = git("rev-parse", "HEAD")
            settings = load_settings({})
            settings.state_path = path
            with patch.object(runner, "authoritative_branch", return_value="test"):
                self.assertEqual(monitor_preflight(root, settings), "shared")
            unchanged = ExperimentalSharedPublisher(root, "test")
            self.assertTrue(asyncio.run(unchanged.publish()))
            self.assertEqual(git("--git-dir", str(remote), "rev-parse", "refs/heads/test"), original_head)
            checkpoint = ExperimentalSharedGitLedger(root, "test")
            self.assertTrue(asyncio.run(checkpoint.open()))
            queued = delivery.ingest("silverpalace", INITIAL_ROUTES["silverpalace"],
                                     original["candidate_news"]["silverpalace"], [row("1")])
            self.assertTrue(asyncio.run(checkpoint.checkpoint("silverpalace", queued)))
            asyncio.run(checkpoint.close())
            with patch.object(runner, "authoritative_branch", return_value="test"), self.assertRaises(ValueError):
                monitor_preflight(root, settings)  # detached checkpoint advanced the actual remote
            local = copy.deepcopy(original)
            local["codes"]["genshin"]["NEW"] = {"status": "posted"}
            local["youtube"] = {"wuwa": {"baseline": True, "videos": {
                "NAKZwsghrDg": {"status": "seeded", "published_ts": NOW},
                "m9bFS7JHFUQ": {"status": "posted", "message_id": "123", "posted_ts": NOW},
                "abcdefghijk": {"status": "pending", "published_ts": NOW}}}}
            path.write_text(json.dumps(local), encoding="utf-8")
            seed.write_text('{"old":1,"new":2}\n', encoding="utf-8")
            publisher = ExperimentalSharedPublisher(root, "test")
            self.assertTrue(asyncio.run(publisher.publish()))
            saved = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(saved["candidate_news"]["silverpalace"], queued)
            self.assertEqual(saved["codes"], local["codes"])
            fresh = base / "fresh"
            git("clone", "-b", "test", str(remote), str(fresh))
            self.assertEqual(State.load(fresh / "state/state.json").data["youtube"], local["youtube"])
            self.assertEqual(saved["youtube"], local["youtube"])
            self.assertEqual(git("--git-dir", str(remote), "show", "refs/heads/test:config/program_announcements.json"),
                             seed.read_bytes())
            self.assertEqual(git("rev-parse", "HEAD"), original_head)
            self.assertEqual(json.loads(path.read_text()), local)
            self.assertEqual(git("worktree", "list", "--porcelain").count(b"worktree "), 1)

    def test_experimental_shared_publisher_rejects_concurrent_ordinary_seed_or_code_writes(self):
        for conflict in ("ordinary", "seed", "code"):
            with self.subTest(conflict=conflict), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root, remote = base / "root", base / "remote.git"
                root.mkdir()

                def git(cwd, *args):
                    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

                git(root, "init", "--bare", str(remote))
                git(root, "init", "-b", "test")
                git(root, "config", "user.name", "Test")
                git(root, "config", "user.email", "test@example.invalid")
                (root / "state").mkdir()
                (root / "config").mkdir()
                original = prepare_shared_state('{"schema":1,"codes":{}}',
                                                json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
                path, seed = root / "state/state.json", root / "config/program_announcements.json"
                path.write_text(json.dumps(original), encoding="utf-8")
                seed.write_text('{"initial":true}\n', encoding="utf-8")
                (root / "gamexpress").mkdir()
                (root / "gamexpress/runtime.py").write_text("version = 1\n", encoding="utf-8")
                git(root, "add", "state", "config", "gamexpress/runtime.py")
                git(root, "commit", "-m", "initial")
                git(root, "remote", "add", "origin", str(remote))
                git(root, "push", "origin", "HEAD:refs/heads/test")
                other = base / "other"
                git(base, "clone", "-b", "test", str(remote), str(other))
                git(other, "config", "user.name", "Test")
                git(other, "config", "user.email", "test@example.invalid")
                if conflict == "ordinary":
                    local, concurrent = copy.deepcopy(original), copy.deepcopy(original)
                    local["codes"]["local"] = {"status": "posted"}
                    concurrent["codes"]["remote"] = {"status": "posted"}
                    path.write_text(json.dumps(local), encoding="utf-8")
                    (other / "state/state.json").write_text(json.dumps(concurrent), encoding="utf-8")
                    git(other, "add", "state/state.json")
                elif conflict == "seed":
                    seed.write_text('{"local":true}\n', encoding="utf-8")
                    (other / "config/program_announcements.json").write_text('{"remote":true}\n', encoding="utf-8")
                    git(other, "add", "config/program_announcements.json")
                else:
                    local = copy.deepcopy(original)
                    local["codes"]["local"] = {"status": "posted"}
                    path.write_text(json.dumps(local), encoding="utf-8")
                    (other / "gamexpress/runtime.py").write_text("version = 2\n", encoding="utf-8")
                    git(other, "add", "gamexpress/runtime.py")
                git(other, "commit", "-m", "concurrent")
                git(other, "push", "origin", "HEAD:refs/heads/test")
                remote_before = git(root, "--git-dir", str(remote), "rev-parse", "refs/heads/test")
                local_before, seed_before = path.read_bytes(), seed.read_bytes()
                publisher = ExperimentalSharedPublisher(root, "test")
                self.assertFalse(asyncio.run(publisher.publish()))
                self.assertTrue(publisher.poisoned)
                self.assertEqual(git(root, "--git-dir", str(remote), "rev-parse", "refs/heads/test"), remote_before)
                self.assertEqual(path.read_bytes(), local_before)
                self.assertEqual(seed.read_bytes(), seed_before)

    def test_shared_checkpoint_and_publisher_work_with_shallow_actions_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            seed, remote = base / "seed", base / "remote.git"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(seed, "init", "--bare", str(remote))
            git(seed, "init", "-b", "test")
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            initial = prepare_shared_state('{"schema":1,"codes":{}}',
                                           json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
            (seed / "state/state.json").write_text(json.dumps(initial), encoding="utf-8")
            git(seed, "add", "state")
            git(seed, "commit", "-m", "initial")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", "HEAD:refs/heads/test")
            checkout = base / "shallow"
            git(base, "clone", "--depth=1", "-b", "test", remote.as_uri(), str(checkout))
            self.assertEqual(git(checkout, "rev-parse", "--is-shallow-repository").strip(), b"true")
            local = copy.deepcopy(initial)
            local["codes"]["genshin"] = {"SYNTHETIC": {"status": "posted"}}
            (checkout / "state/state.json").write_text(json.dumps(local), encoding="utf-8")
            writer = ExperimentalSharedGitLedger(checkout, "test")
            self.assertTrue(asyncio.run(writer.open()))
            queued = delivery.ingest("silverpalace", INITIAL_ROUTES["silverpalace"],
                                     initial["candidate_news"]["silverpalace"], [row("1")])
            self.assertTrue(asyncio.run(writer.checkpoint("silverpalace", queued)))
            asyncio.run(writer.close())
            self.assertTrue(asyncio.run(ExperimentalSharedPublisher(checkout, "test").publish()))
            saved = json.loads(git(seed, "--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(saved["codes"], local["codes"])
            self.assertEqual(saved["candidate_news"]["silverpalace"], queued)

    def test_experimental_shared_publisher_holds_on_ambiguous_push_without_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout

            git("init", "--bare", str(remote))
            git("init", "-b", "test")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            original = prepare_shared_state('{"schema":1,"codes":{}}',
                                            json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
            path = root / "state/state.json"
            path.write_text(json.dumps(original), encoding="utf-8")
            git("add", "state")
            git("commit", "-m", "initial")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "HEAD:refs/heads/test")
            modified = copy.deepcopy(original)
            modified["codes"]["genshin"] = {"NEW": {"status": "posted"}}
            path.write_text(json.dumps(modified), encoding="utf-8")
            publisher = ExperimentalSharedPublisher(root, "test")
            actual_git, pushes = publisher._git, []

            def uncertain(root_path, *args):
                result = actual_git(root_path, *args)
                if args and args[0] == "push":
                    pushes.append(True)
                    self.assertEqual(result.returncode, 0)  # accepted, but response is lost
                    return subprocess.CompletedProcess(result.args, 1, result.stdout, result.stderr)
                return result

            publisher._git = uncertain
            self.assertFalse(asyncio.run(publisher.publish()))
            self.assertTrue(publisher.poisoned)
            self.assertFalse(asyncio.run(publisher.publish()))
            self.assertEqual(len(pushes), 1)
            saved = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(saved["codes"], modified["codes"])
            self.assertEqual(json.loads(path.read_text()), modified)

    def test_shared_prototype_runner_publish_fresh_checkout_and_reviewed_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, branch = Path(tmp), "test"
            root, remote = base / "root", base / "remote.git"
            root.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(root, "init", "--bare", str(remote))
            git(root, "init", "-b", branch)
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            settings = load_settings({"NEWS_GAMES": "silverpalace", "NEWS_CANDIDATES_BACKFILL": "1",
                                      "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
            route = delivery.destination(settings, "silverpalace")[1]
            routes = {**INITIAL_ROUTES, "silverpalace": route}
            ledger = initialized_ledger(routes)
            (root / "state/state.json").write_text('{"schema":1,"codes":{}}\n', encoding="utf-8")
            (root / "state/candidate_news.json").write_text(json.dumps(ledger), encoding="utf-8")
            git(root, "add", "state")
            git(root, "commit", "-m", "initial")
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "HEAD:refs/heads/test")
            head = git(root, "rev-parse", "HEAD").decode().strip()
            self.assertTrue(asyncio.run(ExperimentalSharedMigration(root, branch).migrate(
                routes, expected_head=head, writers_paused=True)))
            git(root, "pull", "--ff-only", "origin", branch)
            settings.state_path = root / "state/state.json"
            with (patch.object(runner, "authoritative_branch", return_value=branch),
                  patch.object(runner, "_checkout_is_current", return_value=True)):
                self.assertEqual(monitor_preflight(root, settings), "shared")
                settings.state_path = root / "other.json"
                with self.assertRaises(ValueError):
                    monitor_preflight(root, settings)
                settings.state_path = root / "state/state.json"
            with patch.object(runner, "authoritative_branch", return_value=None), self.assertRaises(ValueError):
                monitor_preflight(root, settings)
            with (patch.object(runner, "authoritative_branch", return_value=branch),
                  patch.object(runner, "_checkout_is_current", return_value=False), self.assertRaises(ValueError)):
                monitor_preflight(root, settings)
            with (patch.object(runner, "authoritative_branch", return_value=branch),
                  patch.dict("os.environ", {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1"})):
                asyncio.run(checkpoint_module.begin_monitor_run(root, settings))
            state = State.load(settings.state_path)
            state.data["codes"]["genshin"] = {"NEW": {"status": "posted"}}
            state.save()
            with self.assertRaises(ValueError):
                monitor_preflight(root, settings)  # a shared checkout must be clean before posting
            discovery = [[row("1")], [row("1"), row("2")]]
            attempts, outcomes = [], ["ok", "ambiguous", "ok"]

            async def discover(fetcher, source): return discovery[0]
            async def render(fetcher, conf, source, candidate): return [payload(candidate["id"])], {}
            async def sleep(seconds): pass

            async def send(session, conf, source, card):
                saved = json.loads(git(root, "--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
                self.assertTrue(saved["candidate_news"][source]["partial"]["inflight"])
                outcome = outcomes.pop(0)
                attempts.append(outcome)
                if outcome == "ambiguous":
                    return SimpleNamespace(ok=False, ambiguous=True, message_id=None)
                return SimpleNamespace(ok=True, ambiguous=False, message_id=str(100 + len(attempts)))

            def ctx():
                return SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=None,
                                       webhook=SimpleNamespace(session=None), report=[], warnings=[])

            def fresh(name):
                result = base / name
                git(base, "clone", "-b", branch, str(remote), str(result))
                return result

            async def run_at(checkout):
                context = ctx()
                with (patch.object(runner, "ROOT", checkout), patch.object(runner, "authoritative_branch", return_value=branch),
                      patch.dict("os.environ", {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1"}),
                      patch.object(runner.asyncio, "sleep", sleep), patch.object(delivery, "discover", discover),
                      patch.object(delivery, "render_candidate_animated", render),
                      patch.object(delivery, "send_candidate_once", send)):
                    await runner.run_candidate_news(context)
                return context

            first = asyncio.run(run_at(root))
            self.assertFalse(first.warnings)
            with (patch.object(runner, "authoritative_branch", return_value=branch),
                  patch.dict("os.environ", {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1"})):
                self.assertEqual(asyncio.run(publish_monitor_state(root, settings, run_succeeded=True)), "pushed")
            saved = json.loads(git(root, "--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(saved["codes"]["genshin"]["NEW"]["status"], "posted")
            self.assertEqual(saved["candidate_news"]["silverpalace"]["posted"]["1"]["messages"], ["101"])
            discovery.pop(0)
            held = asyncio.run(run_at(fresh("held")))
            self.assertTrue(held.warnings)
            self.assertEqual(attempts, ["ok", "ambiguous"])
            replay = asyncio.run(run_at(fresh("replay")))
            self.assertTrue(replay.warnings)
            self.assertEqual(attempts, ["ok", "ambiguous"])  # no blind retry
            review = fresh("review")
            inspect_env = {"RECOVERY_MODE": "inspect", "RECOVERY_SOURCE": "silverpalace"}
            output = io.StringIO()
            with (patch.dict("os.environ", inspect_env, clear=True), patch.object(recovery, "ROOT", review),
                  patch.object(recovery, "load_settings", return_value=settings),
                  patch.object(recovery, "authoritative_branch", return_value=branch), contextlib.redirect_stdout(output)):
                asyncio.run(recovery.run_from_environment())
            info = json.loads(output.getvalue())
            self.assertTrue(info["inflight"])
            resolve_env = {**inspect_env, "RECOVERY_MODE": "resolve", "RECOVERY_ARTICLE_ID": "2", "RECOVERY_PAGE": "1",
                           "RECOVERY_SIGNATURE": info["signature"], "RECOVERY_RESOLUTION": "absent",
                           "RECOVERY_WRITERS_PAUSED": "true", "RECOVERY_EVIDENCE_VERIFIED": "true"}
            with (patch.dict("os.environ", resolve_env, clear=True), patch.object(recovery, "ROOT", review),
                  patch.object(recovery, "load_settings", return_value=settings),
                  patch.object(recovery, "authoritative_branch", return_value=branch), contextlib.redirect_stdout(io.StringIO())):
                asyncio.run(recovery.run_from_environment())
            resumed = asyncio.run(run_at(fresh("resumed")))
            self.assertFalse(resumed.warnings)
            self.assertEqual(attempts, ["ok", "ambiguous", "ok"])
            saved = json.loads(git(root, "--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(saved["candidate_news"]["silverpalace"]["posted"]["2"]["messages"], ["103"])
            self.assertEqual(saved["codes"]["genshin"]["NEW"]["status"], "posted")
            final = asyncio.run(run_at(fresh("final")))
            self.assertFalse(final.warnings)
            self.assertEqual(attempts, ["ok", "ambiguous", "ok"])

    def test_shared_monitor_orchestration_preserves_ordinary_and_candidate_records(self):
        from gamexpress import runner as monitor

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout

            git("init", "--bare", str(remote))
            git("init", "-b", "test")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            settings = load_settings({"ENABLED_FEATURES": "news", "NEWS_GAMES": "silverpalace",
                                      "NEWS_CANDIDATES_BACKFILL": "1", "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK,
                                      "STATE_PATH": str(root / "state/state.json")})
            route = delivery.destination(settings, "silverpalace")[1]
            routes = {**INITIAL_ROUTES, "silverpalace": route}
            shared = prepare_shared_state('{"schema":1,"codes":{}}', json.dumps(initialized_ledger(routes)), routes)
            (root / "state/state.json").write_text(json.dumps(shared), encoding="utf-8")
            git("add", "state")
            git("commit", "-m", "initial")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "HEAD:refs/heads/test")
            sends = []
            with (patch.object(runner, "authoritative_branch", return_value="test"),
                  patch.dict("os.environ", {"GITHUB_RUN_ID": "456", "GITHUB_RUN_ATTEMPT": "1"})):
                asyncio.run(checkpoint_module.begin_monitor_run(root, settings))

            async def ordinary_news(ctx):
                ctx.state.data["codes"]["genshin"] = {"SYNTHETIC": {"status": "posted", "last_seen": ctx.now}}
                ctx.state.save()

            async def discover(fetcher, source): return [row("1", "2026-01-01")]
            async def render(fetcher, config, source, candidate): return [payload(candidate["id"])], {}
            async def sleep(seconds): pass

            async def send(session, config, source, card):
                saved = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
                self.assertNotIn("genshin", saved["codes"])  # candidate checkpoint did not publish ordinary memory
                self.assertTrue(saved["candidate_news"][source]["partial"]["inflight"])
                sends.append(card)
                return SimpleNamespace(ok=True, ambiguous=False, message_id="101")

            with (patch.object(monitor, "run_news", ordinary_news), patch.object(runner, "ROOT", root),
                  patch("gamexpress.config.ROOT", root),
                  patch.object(runner, "authoritative_branch", return_value="test"),
                  patch.dict("os.environ", {"GITHUB_RUN_ID": "456", "GITHUB_RUN_ATTEMPT": "1"}),
                  patch.object(runner.asyncio, "sleep", sleep), patch.object(delivery, "discover", discover),
                  patch.object(delivery, "render_candidate_animated", render),
                  patch.object(delivery, "send_candidate_once", send)):
                context = asyncio.run(monitor.run_once(settings))
            self.assertFalse(context.errors)
            self.assertFalse(context.warnings)
            self.assertEqual(len(sends), 1)
            with (patch.object(runner, "authoritative_branch", return_value="test"),
                  patch.dict("os.environ", {"GITHUB_RUN_ID": "456", "GITHUB_RUN_ATTEMPT": "1"})):
                self.assertEqual(asyncio.run(publish_monitor_state(root, settings, run_succeeded=True)), "pushed")
            saved = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(saved["codes"]["genshin"]["SYNTHETIC"]["status"], "posted")
            self.assertEqual(saved["candidate_news"]["silverpalace"]["posted"]["1"]["messages"], ["101"])
            self.assertTrue(saved["heartbeat"].get("last_success"))

    def test_experimental_shared_checkpoint_refuses_both_authoritative_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = base / "remote.git"
            root = base / "root"
            root.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout

            git("init", "--bare", str(remote))
            git("init", "-b", "test")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            ledger = initialized_ledger(INITIAL_ROUTES)
            combined = prepare_shared_state('{"schema":1}', json.dumps(ledger), INITIAL_ROUTES)
            (root / "state/state.json").write_text(json.dumps(combined), encoding="utf-8")
            (root / "state/candidate_news.json").write_text(json.dumps(ledger), encoding="utf-8")
            git("add", "state")
            git("commit", "-m", "ambiguous state")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "HEAD:refs/heads/test")
            shared = ExperimentalSharedGitLedger(root, "test")
            with self.assertRaises(ValueError):
                checkout_storage_mode(root)
            self.assertFalse(asyncio.run(shared.open()))
            self.assertTrue(shared.poisoned)
            self.assertFalse(asyncio.run(shared.initialize_empty(INITIAL_ROUTES)))

    def test_monitor_preflight_holds_when_configured_candidate_ledger_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-b", "test"], cwd=root, capture_output=True, check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "--allow-empty", "-m", "initial"], cwd=root, capture_output=True, check=True)
            settings = load_settings({"NEWS_GAMES": "silverpalace", "NEWS_CANDIDATES_BACKFILL": "1"})
            with self.assertRaises(ValueError):
                monitor_preflight(root, settings)
            settings = load_settings({"NEWS_GAMES": "genshin"})
            self.assertEqual(monitor_preflight(root, settings), "separate")
            for disabled in ({"NEWS_ENABLED": "0"}, {"ONLY": "codes"}, {"GAME": "genshin"}):
                settings = load_settings({"NEWS_GAMES": "silverpalace", "NEWS_CANDIDATES_BACKFILL": "1", **disabled})
                self.assertEqual(monitor_preflight(root, settings), "separate")

    def test_combined_file_is_not_a_drop_in_replacement_for_isolated_ledger(self):
        ledger = IsolatedGitLedger(ROOT, "test")
        combined = {"schema": 1, "codes": {"genshin": {}}, "candidate_news": {}}
        with self.assertRaises(ValueError):
            ledger._parse(json.dumps(combined))

    def test_old_combined_checkpoint_also_publishes_unrelated_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            remote = Path(tmp) / "remote.git"
            root.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout

            git("init", "--bare", str(remote))
            git("init", "-b", "test")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            path = root / "state/state.json"
            path.write_text('{"schema":1,"codes":{}}\n', encoding="utf-8")
            git("add", "state/state.json")
            git("commit", "-m", "initial")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "HEAD:refs/heads/test")
            state = State.load(path)
            state.data["codes"]["genshin"] = {"synthetic": {"status": "unrelated"}}
            snapshot = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
            self.assertTrue(asyncio.run(GitCheckpoint(root, state, "silverpalace", "test")(snapshot)))
            remote_state = json.loads(git("--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(remote_state["codes"]["genshin"]["synthetic"]["status"], "unrelated")
            self.assertEqual(remote_state["candidate_news"]["silverpalace"], snapshot)

    def test_git_checkpoint_persists_to_same_remote_branch_and_rejects_unpushed_work(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            remote = Path(tmp) / "remote.git"
            root.mkdir()

            def git(*args, cwd=root):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)

            git("init", "--bare", str(remote))
            git("init", "-b", branch)
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            path = root / "state/state.json"
            path.write_text('{"schema":1}\n', encoding="utf-8")
            git("add", "state/state.json")
            git("commit", "-m", "initial")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", "HEAD:refs/heads/" + branch)
            state = State.load(path)
            data = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
            checkpoint = GitCheckpoint(root, state, "silverpalace", branch)
            self.assertTrue(asyncio.run(checkpoint(data)))
            raw = git("--git-dir", str(remote), "show", "refs/heads/" + branch + ":state/state.json").stdout
            self.assertEqual(json.loads(raw)["candidate_news"]["silverpalace"], data)
            self.assertTrue(asyncio.run(checkpoint(data)))  # identical state is still remote-confirmed

            async def render(article):
                return [payload(article["id"])]

            async def send(page):
                saved = git("--git-dir", str(remote), "show", "refs/heads/" + branch + ":state/state.json").stdout
                record = json.loads(saved)["candidate_news"]["silverpalace"]
                self.assertTrue(record["partial"]["inflight"])
                return SimpleNamespace(ok=True, message_id="101", ambiguous=False)

            posted = asyncio.run(delivery.deliver_oldest(data, "silverpalace", ROUTE, as_of=NOW,
                                                        checkpoint=checkpoint, render=render, send=send))
            raw = git("--git-dir", str(remote), "show", "refs/heads/" + branch + ":state/state.json").stdout
            self.assertEqual(json.loads(raw)["candidate_news"]["silverpalace"], posted)
            self.assertEqual(posted["posted"]["1"]["messages"], ["101"])
            self.assertFalse(asyncio.run(GitCheckpoint(root, state, "silverpalace", "other")(posted)))
            # A lost or modified local candidate record is not an empty first run.
            lost_state = State(path, {"schema": 1})
            self.assertFalse(asyncio.run(GitCheckpoint(root, lost_state, "silverpalace", branch)(data)))
            self.assertEqual(json.loads(git("--git-dir", str(remote), "show", "refs/heads/" + branch + ":state/state.json").stdout)
                             ["candidate_news"]["silverpalace"], posted)
            (root / "unrelated.txt").write_text("keep", encoding="utf-8")
            git("add", "unrelated.txt")
            self.assertFalse(asyncio.run(checkpoint(posted)))  # never commit unrelated staged files
            self.assertEqual(git("diff", "--cached", "--name-only").stdout.strip(), b"unrelated.txt")

    def test_initialize_ledger_is_first_install_only_and_does_not_touch_checkout(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, seed = base / "remote.git", base / "seed"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(seed, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            (seed / "state/state.json").write_text('{"live":"untouched"}\n', encoding="utf-8")
            git(seed, "add", "state")
            git(seed, "commit", "-m", "seed")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", f"HEAD:refs/heads/{branch}")
            stale = base / "stale"
            git(base, "clone", "-b", branch, str(remote), str(stale))
            head = git(seed, "rev-parse", "HEAD")
            (seed / "local-uncommitted.txt").write_text("preserved", encoding="utf-8")
            for bad in ({}, {**INITIAL_ROUTES, "nte": INITIAL_ROUTES["endfield"]},
                        {**INITIAL_ROUTES, "nte": "not-a-fingerprint"}):
                self.assertFalse(asyncio.run(IsolatedGitLedger(seed, branch).initialize_empty(bad)))
            self.assertEqual(git(seed, "rev-parse", "HEAD"), head)
            self.assertTrue(asyncio.run(IsolatedGitLedger(seed, branch).initialize_empty(INITIAL_ROUTES)))
            self.assertEqual(git(seed, "rev-parse", "HEAD"), head)
            self.assertFalse((seed / "state/candidate_news.json").exists())
            self.assertEqual((seed / "state/state.json").read_text(), '{"live":"untouched"}\n')
            blob = git(seed, "--git-dir", str(remote), "show", f"refs/heads/{branch}:state/candidate_news.json")
            self.assertEqual(json.loads(blob), initialized_ledger(INITIAL_ROUTES))
            writer = IsolatedGitLedger(stale, branch)
            self.assertFalse(asyncio.run(writer.initialize_empty(INITIAL_ROUTES)))
            self.assertTrue(writer.poisoned)
            git(seed, "pull", "--ff-only", "origin", branch)
            self.assertFalse(asyncio.run(IsolatedGitLedger(seed, branch).initialize_empty(INITIAL_ROUTES)))
            git(seed, "rm", "state/candidate_news.json")
            git(seed, "commit", "-m", "simulate missing ledger")
            git(seed, "push", "origin", f"HEAD:refs/heads/{branch}")
            self.assertFalse(asyncio.run(IsolatedGitLedger(seed, branch).initialize_empty(INITIAL_ROUTES)))
            self.assertEqual(git(seed, "worktree", "list", "--porcelain").count(b"worktree "), 1)
            self.assertEqual((seed / "local-uncommitted.txt").read_text(), "preserved")

    def test_simultaneous_initializers_have_one_winner_and_shallow_checkout_holds(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, seed = base / "remote.git", base / "seed"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(seed, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            (seed / "state/state.json").write_text('{}\n', encoding="utf-8")
            git(seed, "add", "state")
            git(seed, "commit", "-m", "seed")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", f"HEAD:refs/heads/{branch}")
            a, b, shallow = base / "a", base / "b", base / "shallow"
            git(base, "clone", "-b", branch, str(remote), str(a))
            git(base, "clone", "-b", branch, str(remote), str(b))
            git(base, "clone", "--depth=1", "-b", branch, remote.as_uri(), str(shallow))
            self.assertFalse(asyncio.run(IsolatedGitLedger(shallow, branch).initialize_empty(INITIAL_ROUTES)))

            async def initialize_both():
                return await asyncio.gather(IsolatedGitLedger(a, branch).initialize_empty(INITIAL_ROUTES),
                                            IsolatedGitLedger(b, branch).initialize_empty(INITIAL_ROUTES))

            results = asyncio.run(initialize_both())
            self.assertEqual(sorted(results), [False, True])
            blob = git(seed, "--git-dir", str(remote), "show", f"refs/heads/{branch}:state/candidate_news.json")
            self.assertEqual(json.loads(blob), initialized_ledger(INITIAL_ROUTES))

    def test_uncertain_initialization_push_holds_and_cannot_reinitialize(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, seed = base / "remote.git", base / "seed"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(seed, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            (seed / "state/state.json").write_text('{}\n', encoding="utf-8")
            git(seed, "add", "state")
            git(seed, "commit", "-m", "seed")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", f"HEAD:refs/heads/{branch}")
            ledger = IsolatedGitLedger(seed, branch)
            original_git = ledger._git

            def uncertain_push(cwd, *args):
                result = original_git(cwd, *args)
                if args and args[0] == "push" and result.returncode == 0:
                    return subprocess.CompletedProcess(result.args, 1, b"", b"ambiguous")
                return result

            with patch.object(ledger, "_git", side_effect=uncertain_push):
                self.assertFalse(asyncio.run(ledger.initialize_empty(INITIAL_ROUTES)))
            self.assertTrue(ledger.poisoned)
            self.assertFalse(asyncio.run(ledger.initialize_empty(INITIAL_ROUTES)))
            blob = git(seed, "--git-dir", str(remote), "show", f"refs/heads/{branch}:state/candidate_news.json")
            self.assertEqual(json.loads(blob), initialized_ledger(INITIAL_ROUTES))
            git(seed, "pull", "--ff-only", "origin", branch)
            self.assertFalse(asyncio.run(IsolatedGitLedger(seed, branch).initialize_empty(INITIAL_ROUTES)))

    def test_initialize_requires_explicit_attestations_and_distinct_destinations(self):
        class FakeLedger:
            calls = 0

            def __init__(self, root, branch):
                pass

            async def initialize_empty(self, routes):
                assert routes == {source: target[1] for source, target in destinations.items()}
                FakeLedger.calls += 1
                return True

        env = {"RECOVERY_MODE": "initialize", "RECOVERY_WRITERS_PAUSED": "true",
               "RECOVERY_INIT_CONFIRM": "FIRST_INSTALL_BACKFILL"}
        destinations = {"nte": (HOOK, "a" * 16), "endfield": (HOOK, "b" * 16),
                        "silverpalace": (HOOK, "c" * 16), "burnnorblaze": (HOOK, "e" * 16)}
        out = io.StringIO()
        with (patch.dict("os.environ", env, clear=True), patch.object(recovery, "load_settings", return_value=object()),
              patch.object(recovery, "authoritative_branch", return_value="main"),
              patch.object(recovery, "destination", side_effect=lambda settings, source: destinations[source]),
              patch.object(recovery, "IsolatedGitLedger", FakeLedger), contextlib.redirect_stdout(out)):
            asyncio.run(recovery.run_from_environment())
            self.assertEqual(FakeLedger.calls, 1)
            self.assertNotIn(HOOK, out.getvalue())
            for key in ("RECOVERY_WRITERS_PAUSED", "RECOVERY_INIT_CONFIRM"):
                with patch.dict("os.environ", {key: "false"}), self.assertRaises(delivery.DeliveryHold):
                    asyncio.run(recovery.run_from_environment())
            destinations["nte"] = destinations["endfield"]
            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(recovery.run_from_environment())
            destinations["nte"] = None
            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(recovery.run_from_environment())
            self.assertEqual(FakeLedger.calls, 1)

    def test_isolated_ledger_holds_stale_writer_and_leaves_monitor_checkout_alone(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, seed = base / "remote.git", base / "seed"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(seed, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            (seed / "state/state.json").write_text('{"schema":1}\n', encoding="utf-8")
            (seed / "state/candidate_news.json").write_text(json.dumps({"schema": 1, "candidate_news": {"silverpalace": empty_record("silverpalace", ROUTE)}}), encoding="utf-8")
            git(seed, "add", "state")
            git(seed, "commit", "-m", "initial")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", "HEAD:refs/heads/" + branch)
            other = base / "other"
            git(base, "clone", "-b", branch, str(remote), str(other))
            original = git(seed, "rev-parse", "HEAD")
            first, stale = IsolatedGitLedger(seed, branch), IsolatedGitLedger(other, branch)
            self.assertTrue(asyncio.run(first.open()))
            self.assertTrue(asyncio.run(stale.open()))
            try:
                queued = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
                self.assertTrue(asyncio.run(first.checkpoint("silverpalace", queued)))
                self.assertFalse(asyncio.run(stale.checkpoint("silverpalace", queued)))
                self.assertTrue(stale.poisoned)
                self.assertFalse(asyncio.run(stale.checkpoint("silverpalace", queued)))
                self.assertEqual(git(seed, "rev-parse", "HEAD"), original)
                self.assertEqual(git(seed, "status", "--porcelain"), b"")
                self.assertEqual(json.loads((seed / "state/candidate_news.json").read_text())["candidate_news"],
                                 {"silverpalace": empty_record("silverpalace", ROUTE)})
                # The existing final monitor-state commit can rebase over the separate ledger.
                (seed / "state/state.json").write_text('{"schema":1,"existing":"preserved"}\n', encoding="utf-8")
                git(seed, "add", "state/state.json")
                git(seed, "commit", "-m", "monitor state")
                git(seed, "pull", "--rebase", "origin", branch)
                git(seed, "push", "origin", f"HEAD:refs/heads/{branch}")
                persisted = json.loads(git(seed, "--git-dir", str(remote), "show",
                                           f"refs/heads/{branch}:state/candidate_news.json"))
                self.assertEqual(persisted["candidate_news"]["silverpalace"], queued)
                self.assertFalse(asyncio.run(first.checkpoint("silverpalace", queued)))
                self.assertTrue(first.poisoned)
            finally:
                asyncio.run(first.close())
                asyncio.run(stale.close())
            self.assertEqual(git(seed, "worktree", "list", "--porcelain").count(b"worktree "), 1)

    def test_simultaneous_identical_git_checkpoints_cannot_both_win(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, seed = base / "remote.git", base / "seed"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(seed, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            (seed / "state/candidate_news.json").write_text(json.dumps({"schema": 1, "candidate_news": {"silverpalace": empty_record("silverpalace", ROUTE)}}), encoding="utf-8")
            git(seed, "add", "state")
            git(seed, "commit", "-m", "initial")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", "HEAD:refs/heads/" + branch)
            other = base / "other"
            git(base, "clone", "-b", branch, str(remote), str(other))
            first, second = IsolatedGitLedger(seed, branch), IsolatedGitLedger(other, branch)
            self.assertTrue(asyncio.run(first.open()))
            self.assertTrue(asyncio.run(second.open()))
            barrier = threading.Barrier(2, timeout=20)
            for ledger in (first, second):
                original = ledger._git

                def coordinated(root, *args, _original=original):
                    if args and args[0] == "push":
                        barrier.wait()
                    return _original(root, *args)

                ledger._git = coordinated
            queued = delivery.ingest("silverpalace", ROUTE, None, [row("1")])

            async def compete():
                return await asyncio.gather(first.checkpoint("silverpalace", queued),
                                            second.checkpoint("silverpalace", queued))

            # A fixed clock reproduces the dangerous identical-tree, identical-parent,
            # identical-author/timestamp case: independent checkpoints need unique IDs.
            try:
                with patch.dict("os.environ", {"GIT_AUTHOR_DATE": "2026-01-01T00:00:00+0000",
                                               "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000"}):
                    results = asyncio.run(compete())
                self.assertEqual(sorted(results), [False, True])
                self.assertNotEqual(first._head(first.worktree), second._head(second.worktree))
                self.assertEqual(sum(ledger.poisoned for ledger in (first, second)), 1)
                saved = json.loads(git(seed, "--git-dir", str(remote), "show",
                                       f"refs/heads/{branch}:state/candidate_news.json"))
                self.assertEqual(saved["candidate_news"]["silverpalace"], queued)
            finally:
                asyncio.run(first.close())
                asyncio.run(second.close())

    def test_competing_delivery_coordinators_only_one_posts(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, seed = base / "remote.git", base / "seed"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(seed, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            queued = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
            (seed / "state").mkdir()
            (seed / "state/candidate_news.json").write_text(
                json.dumps({"schema": 1, "candidate_news": {"silverpalace": queued}}), encoding="utf-8")
            git(seed, "add", "state")
            git(seed, "commit", "-m", "initial")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", "HEAD:refs/heads/" + branch)
            other = base / "other"
            git(base, "clone", "-b", branch, str(remote), str(other))
            ledgers = [IsolatedGitLedger(seed, branch), IsolatedGitLedger(other, branch)]
            for ledger in ledgers:
                self.assertTrue(asyncio.run(ledger.open()))
            barrier = threading.Barrier(2, timeout=20)
            for ledger in ledgers:
                original = ledger._git
                paused = [False]

                def coordinated(root, *args, _original=original, _paused=paused):
                    if args and args[0] == "push" and not _paused[0]:
                        _paused[0] = True
                        barrier.wait()
                    return _original(root, *args)

                ledger._git = coordinated
            sends = []

            async def render(candidate):
                return [payload(candidate["id"])]

            async def send(card):
                sends.append(card)
                return SimpleNamespace(ok=True, ambiguous=False, message_id="101")

            async def compete():
                async def run_one(ledger):
                    async def checkpoint(state):
                        return await ledger.checkpoint("silverpalace", state)
                    return await delivery.deliver_oldest(queued, "silverpalace", ROUTE, as_of=NOW,
                                                        checkpoint=checkpoint, render=render, send=send)
                return await asyncio.gather(*(run_one(ledger) for ledger in ledgers), return_exceptions=True)

            try:
                with patch.dict("os.environ", {"GIT_AUTHOR_DATE": "2026-01-01T00:00:00+0000",
                                               "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000"}):
                    results = asyncio.run(compete())
                self.assertEqual(len(sends), 1)
                self.assertEqual(sum(isinstance(x, delivery.DeliveryHold) for x in results), 1)
                saved = json.loads(git(seed, "--git-dir", str(remote), "show",
                                       f"refs/heads/{branch}:state/candidate_news.json"))
                self.assertEqual(saved["candidate_news"]["silverpalace"]["posted"]["1"]["messages"], ["101"])
            finally:
                for ledger in ledgers:
                    asyncio.run(ledger.close())

    def test_final_checkpoint_uncertain_push_is_inspected_not_reposted_after_restart(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, seed = base / "remote.git", base / "seed"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(base, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            queued = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
            (seed / "state/candidate_news.json").write_text(json.dumps({"schema": 1,
                                             "candidate_news": {"silverpalace": queued}}))
            git(seed, "add", "state")
            git(seed, "commit", "-m", "initial")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", f"HEAD:refs/heads/{branch}")
            ledger = IsolatedGitLedger(seed, branch)
            self.assertTrue(asyncio.run(ledger.open()))
            original_git, pushes, sent = ledger._git, [], []

            def uncertain_final(root, *args):
                result = original_git(root, *args)
                if args and args[0] == "push":
                    pushes.append(True)
                    saved = json.loads((root / "state/candidate_news.json").read_text())
                    completed = "1" in saved["candidate_news"]["silverpalace"]["posted"]
                    if completed and result.returncode == 0:
                        return subprocess.CompletedProcess(result.args, 1, b"", b"simulated lost confirmation")
                return result

            async def checkpoint(snapshot): return await ledger.checkpoint("silverpalace", snapshot)
            async def render(_article): return [payload("1")]
            async def send(_card):
                sent.append(True)
                return SimpleNamespace(ok=True, ambiguous=False, message_id="101")

            try:
                with patch.object(ledger, "_git", side_effect=uncertain_final), self.assertRaises(delivery.DeliveryHold):
                    asyncio.run(delivery.deliver_oldest(queued, "silverpalace", ROUTE, as_of=NOW,
                                checkpoint=checkpoint, render=render, send=send))
                self.assertTrue(ledger.poisoned)
                self.assertEqual(len(sent), 1)
                self.assertGreaterEqual(len(pushes), 3)
            finally:
                asyncio.run(ledger.close())
            restarted = base / "restarted"
            git(base, "clone", "-b", branch, str(remote), str(restarted))
            reader = IsolatedGitLedger(restarted, branch)
            self.assertTrue(asyncio.run(reader.open()))
            try:
                actual = reader.data["candidate_news"]["silverpalace"]
                self.assertEqual(actual["posted"]["1"]["messages"], ["101"])
                self.assertFalse(delivery.ingest("silverpalace", ROUTE, actual, [row("1")])["pending"])
                self.assertEqual(len(sent), 1)
            finally:
                asyncio.run(reader.close())

    def test_isolated_ledger_requires_existing_tracked_valid_file(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            remote = Path(tmp) / "remote.git"
            root.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout

            git("init", "--bare", str(remote))
            git("init", "-b", branch)
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            (root / "state/state.json").write_text('{"schema":1}\n', encoding="utf-8")
            git("add", "state")
            git("commit", "-m", "initial")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", f"HEAD:refs/heads/{branch}")
            ledger = IsolatedGitLedger(root, branch)
            self.assertFalse(asyncio.run(ledger.open()))  # no ledger is not a fresh empty ledger
            self.assertTrue(ledger.poisoned)
            (root / "state/candidate_news.json").write_text('{"schema":true,"candidate_news":{}}\n', encoding="utf-8")
            git("add", "state/candidate_news.json")
            git("commit", "-m", "malformed ledger")
            git("push", "origin", f"HEAD:refs/heads/{branch}")
            ledger = IsolatedGitLedger(root, branch)
            self.assertFalse(asyncio.run(ledger.open()))
            self.assertTrue(ledger.poisoned)
            self.assertIsNone(ledger.data)

    def test_reconciliation_is_durably_checkpointed_without_resending(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            root, remote = Path(tmp) / "work", Path(tmp) / "remote.git"
            root.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout

            git("init", "--bare", str(remote))
            git("init", "-b", branch)
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            queued = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
            queued["partial"] = {"id": "1", "signature": "b" * 64, "pages": 1, "messages": [], "inflight": True}
            (root / "state").mkdir()
            (root / "state/candidate_news.json").write_text(
                json.dumps({"schema": 1, "candidate_news": {"silverpalace": queued}}), encoding="utf-8")
            git("add", "state/candidate_news.json")
            git("commit", "-m", "held page")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", f"HEAD:refs/heads/{branch}")
            ledger = IsolatedGitLedger(root, branch)
            self.assertTrue(asyncio.run(ledger.open()))
            try:
                with self.assertRaises(delivery.DeliveryHold):
                    asyncio.run(reconcile_checkpointed(ledger, "silverpalace", ROUTE, article_id="1", page=2,
                                                       signature="b" * 64, resolution="delivered", message_id="101"))
                self.assertTrue(ledger.data["candidate_news"]["silverpalace"]["partial"]["inflight"])
                before = git("--git-dir", str(remote), "rev-parse", f"refs/heads/{branch}")
                summary = recovery.inspect_record(ledger, "silverpalace", ROUTE)
                self.assertEqual((summary["article_id"], summary["held_page"], summary["inflight"]), ("1", 1, True))
                self.assertEqual(summary["signature"], "b" * 64)
                for paused, evidence in ((False, False), (True, False), (False, True)):
                    with self.assertRaises(delivery.DeliveryHold):
                        asyncio.run(recovery.reviewed_resolution(ledger, "silverpalace", ROUTE, article_id="1", page=1,
                            signature="b" * 64, resolution="delivered", message_id="101",
                            writers_paused=paused, evidence_verified=evidence))
                self.assertEqual(git("--git-dir", str(remote), "rev-parse", f"refs/heads/{branch}"), before)
                with self.assertRaises(delivery.DeliveryHold):
                    recovery.inspect_record(ledger, "silverpalace", "c" * 16)
                result = asyncio.run(recovery.reviewed_resolution(ledger, "silverpalace", ROUTE, article_id="1", page=1,
                                                           signature="b" * 64, resolution="delivered", message_id="101",
                                                           writers_paused=True, evidence_verified=True))
                self.assertFalse(result["partial"]["inflight"])
                saved = json.loads(git("--git-dir", str(remote), "show", f"refs/heads/{branch}:state/candidate_news.json"))
                self.assertEqual(saved["candidate_news"]["silverpalace"], result)
                self.assertEqual(result["partial"]["messages"], ["101"])
            finally:
                asyncio.run(ledger.close())

    def test_preview_reads_renders_and_holds_without_checkpoint_or_send(self):
        import hashlib

        initial = empty_record("silverpalace", ROUTE)
        data = {"schema": 1, "candidate_news": {"silverpalace": initial}}
        ledger = SimpleNamespace(data=data, poisoned=False)
        original = copy.deepcopy(data)
        settings = load_settings({})
        calls = []
        async def discover(fetcher, source):
            calls.append("discover")
            return [row("2"), row("1")]
        async def render(fetcher, conf, source, candidate):
            calls.append("render")
            self.assertEqual(candidate["id"], "1")
            return [payload("1"), payload("1")], {"animation.gif": b"synthetic"}
        with (patch.object(delivery, "discover", discover), patch.object(delivery, "render_candidate_animated", render)):
            result = asyncio.run(recovery.preview_record(ledger, settings, "silverpalace", ROUTE, None, as_of=NOW))
            self.assertEqual(result, {"source": "silverpalace", "pending": 2, "posted": 0, "sends": 0,
                "checkpoints": 0, "article_id": "1", "pages": 2, "confirmed_pages": 0,
                "pages_next_run_limit": 2, "gif_attachments": 1})
            self.assertEqual(data, original)
            self.assertEqual(calls, ["discover", "render"])
            pages = [payload("1"), payload("1")]
            signature = hashlib.sha256(json.dumps(pages, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            partial = delivery.ingest("silverpalace", ROUTE, initial, [row("1")])
            partial["partial"] = {"id": "1", "signature": signature, "pages": 2, "messages": ["101"], "inflight": False}
            ledger.data = {"candidate_news": {"silverpalace": partial}}
            result = asyncio.run(recovery.preview_record(ledger, settings, "silverpalace", ROUTE, None, as_of=NOW))
            self.assertEqual(result["confirmed_pages"], 1)
            self.assertEqual(result["pages_next_run_limit"], 1)
            partial["partial"]["signature"] = "f" * 64
            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(recovery.preview_record(ledger, settings, "silverpalace", ROUTE, None, as_of=NOW))
            partial["partial"]["inflight"] = True
            with patch.object(delivery, "discover", side_effect=AssertionError("held page must not fetch")), self.assertRaises(delivery.DeliveryHold):
                asyncio.run(recovery.preview_record(ledger, settings, "silverpalace", ROUTE, None, as_of=NOW))
            with patch.object(delivery, "discover", side_effect=AssertionError("route mismatch must not fetch")), self.assertRaises(delivery.DeliveryHold):
                asyncio.run(recovery.preview_record(ledger, settings, "silverpalace", "b" * 16, None, as_of=NOW))
            ledger.data = {"candidate_news": {"silverpalace": initial}}
            async def future(fetcher, source):
                return [row("1", "2099-01-01")]
            with patch.object(delivery, "discover", future):
                published = asyncio.run(recovery.preview_record(ledger, settings, "silverpalace", ROUTE, None, as_of=NOW))
                self.assertEqual((published["article_id"], published["sends"], published["checkpoints"]), ("1", 0, 0))
                self.assertEqual(ledger.data["candidate_news"]["silverpalace"], initial)

    def test_preview_environment_uses_validated_authority_without_send(self):
        class FakeLedger:
            def __init__(self, root, branch):
                self.closed = False
            async def open(self):
                return True
            async def close(self):
                self.closed = True
        ledger = FakeLedger(None, None)
        settings = SimpleNamespace(http_timeout=1)
        async def preview(actual, conf, source, route, fetcher, *, as_of):
            self.assertIs(actual, ledger)
            self.assertEqual((source, route), ("silverpalace", ROUTE))
            return {"sends": 0, "checkpoints": 0}
        env = {"RECOVERY_MODE": "preview", "RECOVERY_SOURCE": "silverpalace", "RECOVERY_WRITERS_PAUSED": "true"}
        out = io.StringIO()
        with (patch.dict("os.environ", env, clear=True), patch.object(recovery, "load_settings", return_value=settings),
              patch.object(recovery, "authoritative_branch", return_value="main"),
              patch.object(recovery, "destination", return_value=(HOOK, ROUTE)),
              patch.object(recovery, "IsolatedGitLedger", return_value=ledger),
              # This fixture mocks a separate ledger, regardless of checkout state.
              patch.object(checkpoint_module, "checkout_storage_mode", return_value="separate"),
              patch.object(recovery, "preview_record", preview), contextlib.redirect_stdout(out)):
            asyncio.run(recovery.run_from_environment())
            with patch.dict("os.environ", {"RECOVERY_WRITERS_PAUSED": "false"}), self.assertRaises(delivery.DeliveryHold):
                asyncio.run(recovery.run_from_environment())
        self.assertEqual(json.loads(out.getvalue()), {"sends": 0, "checkpoints": 0})
        self.assertNotIn(HOOK, out.getvalue())
        self.assertTrue(ledger.closed)

    def test_recovery_environment_requires_authority_and_never_exposes_route(self):
        state = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
        state["partial"] = {"id": "1", "signature": "b" * 64, "pages": 1, "messages": [], "inflight": True}

        class FakeLedger:
            instances = []

            def __init__(self, root, branch):
                self.data, self.poisoned, self.closed = {"candidate_news": {"silverpalace": state}}, False, False
                self.instances.append(self)

            async def open(self):
                return True

            async def close(self):
                self.closed = True

        env = {"RECOVERY_MODE": "inspect", "RECOVERY_SOURCE": "silverpalace"}
        out = io.StringIO()
        with (patch.dict("os.environ", env, clear=True), patch.object(recovery, "load_settings", return_value=object()),
              patch.object(recovery, "authoritative_branch", return_value="arena/98b5f4e1-game-express"),
              patch.object(recovery, "destination", return_value=(HOOK, ROUTE)),
              patch.object(recovery, "IsolatedGitLedger", FakeLedger),
              # This fixture mocks a separate ledger, regardless of checkout state.
              patch.object(checkpoint_module, "checkout_storage_mode", return_value="separate"),
              contextlib.redirect_stdout(out)):
            asyncio.run(recovery.run_from_environment())
        info = json.loads(out.getvalue())
        self.assertTrue(info["inflight"])
        self.assertEqual(info["held_page"], 1)
        self.assertNotIn(HOOK, out.getvalue())
        self.assertTrue(FakeLedger.instances[-1].closed)
        with (patch.dict("os.environ", env, clear=True), patch.object(recovery, "load_settings", return_value=object()),
              patch.object(recovery, "authoritative_branch", return_value=None),
              patch.object(recovery, "destination", return_value=(HOOK, ROUTE)),
              patch.object(recovery, "IsolatedGitLedger", side_effect=AssertionError("no ledger access")),
              self.assertRaises(delivery.DeliveryHold)):
            asyncio.run(recovery.run_from_environment())

    def test_private_candidate_probe_installs_yaml_for_workflow_tests(self):
        import yaml

        path = ROOT / ".github/workflows/source_research_probe.yml"
        if not path.exists() and not (ROOT / "tools").is_dir():
            self.skipTest("development-only probe workflow not present in production checkout")
        job = yaml.safe_load(path.read_text())["jobs"]["candidate-pipeline"]
        install = next(step["run"] for step in job["steps"] if step.get("name") == "Install dependencies")
        self.assertIn("pyyaml", install.lower())
        self.assertIn("python tests/test_candidate_news_delivery.py", next(
            step["run"] for step in job["steps"] if step.get("name") == "Offline candidate delivery checks"))

    def test_recovery_workflow_shares_monitor_concurrency_and_has_no_send_step(self):
        import yaml

        wf = ROOT / ".github/workflows"
        recovery_path = wf / "candidate_news_recovery.yml"
        if not recovery_path.exists() and not (ROOT / "tools").is_dir():
            self.skipTest("optional recovery workflow not present in this production-shaped checkout")
        monitor = yaml.safe_load((wf / "game_express.yml").read_text())
        recovery_wf = yaml.safe_load(recovery_path.read_text())
        self.assertEqual(recovery_wf["concurrency"], monitor["concurrency"])
        # GitHub workflow_dispatch accepts at most ten top-level inputs.
        inputs = recovery_wf[True]["workflow_dispatch"]["inputs"]
        self.assertLessEqual(len(inputs), 10)
        self.assertIn("add-source", inputs["mode"]["options"])
        self.assertIn("ADD_CANDIDATE_SOURCE", inputs["initialization_confirmation"]["description"])
        self.assertIn("storage mode", inputs["article_id"]["description"])
        checkout = recovery_wf["jobs"]["recovery"]["steps"][0]["with"]
        self.assertEqual(checkout["fetch-depth"], 0)
        self.assertFalse(checkout["persist-credentials"])
        self.assertNotIn("env", recovery_wf["jobs"]["recovery"])
        self.assertFalse(recovery_wf["concurrency"]["cancel-in-progress"])
        steps = recovery_wf["jobs"]["recovery"]["steps"]
        commands = "\n".join(str(step.get("run", "")) for step in steps)
        self.assertIn("python -m gamexpress.candidate_news_recovery", commands)
        self.assertNotIn("${{", commands)
        self.assertNotIn("curl", commands)
        self.assertNotIn("discord", commands.lower())

    def test_shared_monitor_protocol_rejects_incompatible_workflow(self):
        text = (ROOT / ".github/workflows/game_express.yml").read_text(encoding="utf-8")
        expected = recovery.SHARED_MONITOR_PROTOCOL_SHA256
        self.assertEqual(recovery._shared_monitor_protocol(text), expected)
        self.assertNotEqual(recovery._shared_monitor_protocol(text.replace("candidate_news_checkpoint publish", "unsafe")), expected)
        self.assertNotEqual(recovery._shared_monitor_protocol(text.replace("REPOSITORY PERSISTENCE", "unreviewed output")), expected)
        self.assertNotEqual(expected, "1127d88e10f946a616b12c42b18c9fe40261fc75cf58a7da18d2921081929875")
        import re
        pins_changed = re.sub(r"(?m)^(\s*uses:\s*\S+@)[0-9a-f]{40}[^\n]*$", r"\g<1>" + "a" * 40 + " # v9.9.9", text)
        pins_changed = pins_changed.replace("python-version: '3.15.2'", "python-version: '3.15.3'")
        self.assertEqual(recovery._shared_monitor_protocol(pins_changed), expected)

    def test_attended_shared_transition_requires_exact_head_approval_and_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(root, "init", "--bare", str(remote))
            git(root, "init", "-b", "test")
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            (root / ".github/workflows").mkdir(parents=True)
            (root / ".github/workflows/game_express.yml").write_bytes((ROOT / ".github/workflows/game_express.yml").read_bytes())
            hooks = {"nte": HOOK,
                     "endfield": "https://discord.com/api/webhooks/222222222222222222/bbbbbbbbbbbbbbbbbbbb",
                     "silverpalace": "https://discord.com/api/webhooks/333333333333333333/cccccccccccccccccccc",
                 "burnnorblaze": "https://discord.com/api/webhooks/444444444444444444/eeeeeeeeeeeeeeeeeeee"}
            settings = load_settings({f"DISCORD_WEBHOOK_NEWS_{name.upper()}": hook for name, hook in hooks.items()})
            routes = {name: delivery.destination(settings, name)[1] for name in hooks}
            initial = initialized_ledger(routes)
            (root / "state/state.json").write_text('{"schema":1,"codes":{"old":{}}}', encoding="utf-8")
            (root / "state/candidate_news.json").write_text(json.dumps(initial), encoding="utf-8")
            git(root, "add", "state", ".github")
            git(root, "commit", "-m", "initial")
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "HEAD:refs/heads/test")
            head = git(root, "rev-parse", "HEAD").decode().strip()
            env = {"RECOVERY_MODE": "migrate", "RECOVERY_WRITERS_PAUSED": "true",
                   "RECOVERY_EVIDENCE_VERIFIED": "true", "RECOVERY_INIT_CONFIRM": "MIGRATE_SHARED_STATE",
                   "RECOVERY_SIGNATURE": head}
            output = io.StringIO()
            with (patch.dict("os.environ", env, clear=True), patch.object(recovery, "ROOT", root),
                  patch.object(recovery, "load_settings", return_value=settings),
                  patch.object(recovery, "authoritative_branch", return_value="test"),
                  patch.object(delivery, "send_candidate_once", side_effect=AssertionError("transition cannot send")),
                  contextlib.redirect_stdout(output)):
                self.assertTrue(recovery._shared_monitor_ready(root))
                for change in ({"RECOVERY_WRITERS_PAUSED": "false"}, {"RECOVERY_EVIDENCE_VERIFIED": "false"},
                               {"RECOVERY_INIT_CONFIRM": ""}, {"RECOVERY_SIGNATURE": head[:7]}):
                    with patch.dict("os.environ", change), self.assertRaises(delivery.DeliveryHold):
                        asyncio.run(recovery.run_from_environment())
                with patch.object(recovery, "_shared_monitor_ready", return_value=False), self.assertRaises(delivery.DeliveryHold):
                    asyncio.run(recovery.run_from_environment())
                self.assertEqual(git(root, "--git-dir", str(remote), "rev-parse", "refs/heads/test").decode().strip(), head)
                asyncio.run(recovery.run_from_environment())
            shared = json.loads(git(root, "--git-dir", str(remote), "show", "refs/heads/test:state/state.json"))
            self.assertEqual(shared["candidate_news"], initial["candidate_news"])
            fresh = base / "fresh"
            git(base, "clone", "-b", "test", str(remote), str(fresh))
            new_head = git(fresh, "rev-parse", "HEAD").decode().strip()
            rollback_env = {**env, "RECOVERY_MODE": "rollback", "RECOVERY_INIT_CONFIRM": "ROLLBACK_SHARED_STATE",
                            "RECOVERY_SIGNATURE": new_head}
            with (patch.dict("os.environ", rollback_env, clear=True), patch.object(recovery, "ROOT", fresh),
                  patch.object(recovery, "load_settings", return_value=settings),
                  patch.object(recovery, "authoritative_branch", return_value="test"),
                  patch.object(delivery, "send_candidate_once", side_effect=AssertionError("transition cannot send")),
                  contextlib.redirect_stdout(output)):
                asyncio.run(recovery.run_from_environment())
            restored = json.loads(git(root, "--git-dir", str(remote), "show", "refs/heads/test:state/candidate_news.json"))
            self.assertEqual(restored, initial)
            self.assertNotIn(HOOK, output.getvalue())
            self.assertIn("without Discord sends", output.getvalue())

    def test_stale_writer_and_crash_hold_until_reviewed_git_reconciliation(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, seed = base / "remote.git", base / "seed"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(seed, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            (seed / "state/state.json").write_text('{"schema":1}\n', encoding="utf-8")
            git(seed, "add", "state/state.json")
            git(seed, "commit", "-m", "initial")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", "HEAD:refs/heads/" + branch)
            writer_a, writer_b, restarted = base / "a", base / "b", base / "restarted"
            for dest in (writer_a, writer_b):
                git(base, "clone", "-b", branch, str(remote), str(dest))
            state_a, state_b = (State.load(p / "state/state.json") for p in (writer_a, writer_b))
            queued = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
            sends = []

            async def render(article):
                return [payload(article["id"])]

            async def ambiguous(card):
                sends.append("ambiguous")
                raise TimeoutError("lost after send")

            async def unexpected(card):
                sends.append("unexpected")
                return SimpleNamespace(ok=True, message_id="999", ambiguous=False)

            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(delivery.deliver_oldest(queued, "silverpalace", ROUTE, as_of=NOW,
                            checkpoint=GitCheckpoint(writer_a, state_a, "silverpalace", branch),
                            render=render, send=ambiguous))
            # A writer with the old HEAD must not send, even though it started before the first one.
            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(delivery.deliver_oldest(queued, "silverpalace", ROUTE, as_of=NOW,
                            checkpoint=GitCheckpoint(writer_b, state_b, "silverpalace", branch),
                            render=render, send=unexpected))
            git(base, "clone", "-b", branch, str(remote), str(restarted))
            state_c = State.load(restarted / "state/state.json")
            held = state_c.data["candidate_news"]["silverpalace"]
            self.assertTrue(held["partial"]["inflight"])
            checkpoint = GitCheckpoint(restarted, state_c, "silverpalace", branch)
            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(delivery.deliver_oldest(held, "silverpalace", ROUTE, as_of=NOW,
                            checkpoint=checkpoint, render=render, send=unexpected))
            reviewed = delivery.reconcile_inflight(held, "silverpalace", ROUTE, article_id="1", page=1,
                                                   signature=held["partial"]["signature"],
                                                   resolution="delivered", message_id="101")
            self.assertTrue(asyncio.run(checkpoint(reviewed)))
            result = asyncio.run(delivery.deliver_oldest(reviewed, "silverpalace", ROUTE, as_of=NOW,
                                 checkpoint=checkpoint, render=render, send=unexpected))
            self.assertEqual(sends, ["ambiguous"])
            self.assertEqual(result["posted"]["1"]["messages"], ["101"])
            persisted = json.loads(git(base, "--git-dir", str(remote), "show", f"refs/heads/{branch}:state/state.json"))
            self.assertEqual(persisted["candidate_news"]["silverpalace"], result)

    def test_attended_catchup_runs_until_all_sources_are_empty(self):
        state = {source: {"pending": 2, "posted": 0, "partial": False} for source in catchup.SOURCES}
        calls, waits = [], []

        async def inspect():
            return copy.deepcopy(state)

        async def run_one(source):
            calls.append(source)
            state[source]["pending"] -= 1
            state[source]["posted"] += 1

        async def wait(seconds):
            waits.append(seconds)

        result = asyncio.run(catchup.catch_up(inspect, run_one, wait=wait, clock=lambda: 0))
        self.assertEqual(calls, list(catchup.SOURCES) * 2)
        self.assertEqual(waits, [catchup.MIN_SOURCE_INTERVAL] * (2 * len(catchup.SOURCES)))
        self.assertTrue(all(result[source]["pending"] == 0 for source in catchup.SOURCES))

    def test_attended_catchup_stops_on_any_hold_or_no_progress(self):
        state = {source: {"pending": 1, "posted": 0, "partial": False} for source in catchup.SOURCES}
        calls = []

        async def inspect(): return copy.deepcopy(state)
        async def wait(_seconds): pass
        async def held(source):
            calls.append(source)
            raise catchup.CatchupHold("uncertain send")

        with self.assertRaises(catchup.CatchupHold):
            asyncio.run(catchup.catch_up(inspect, held, wait=wait, clock=lambda: 0))
        self.assertEqual(calls, [catchup.SOURCES[0]])
        calls.clear()

        async def no_progress(source): calls.append(source)
        with self.assertRaises(catchup.CatchupHold):
            asyncio.run(catchup.catch_up(inspect, no_progress, wait=wait, clock=lambda: 0))
        self.assertEqual(calls, list(catchup.SOURCES))
        calls.clear()
        times = iter((0, 1))
        with self.assertRaises(catchup.CatchupHold):
            asyncio.run(catchup.catch_up(inspect, no_progress, wait=wait, clock=lambda: next(times), deadline_seconds=1))
        self.assertEqual(calls, [])

    def test_attended_catchup_rejects_missing_approval_before_network(self):
        env = {"NEWS_GAMES": "nte,endfield,silverpalace", "NEWS_CANDIDATES_BACKFILL": "1"}
        with (patch.dict("os.environ", env, clear=True),
              patch.object(catchup.runner, "authoritative_branch", side_effect=AssertionError("must not access git")),
              self.assertRaises(catchup.CatchupHold)):
            asyncio.run(catchup.run_from_environment())

    def test_attended_catchup_integrates_runner_and_local_git_without_discord(self):
        self._exercise_attended_catchup("separate")

    def test_shared_attended_catchup_integrates_runner_and_local_git_without_discord(self):
        self._exercise_attended_catchup("shared")

    def test_attended_catchup_capacity_advisory_does_not_hold_other_sources(self):
        self._exercise_attended_catchup("separate", near_capacity=True)

    def _exercise_attended_catchup(self, storage, *, near_capacity=False):
        branch = "arena/98b5f4e1-game-express"
        hooks = {"nte": HOOK,
                 "endfield": "https://discord.com/api/webhooks/222222222222222222/bbbbbbbbbbbbbbbbbbbb",
                 "silverpalace": "https://discord.com/api/webhooks/333333333333333333/cccccccccccccccccccc",
                 "burnnorblaze": "https://discord.com/api/webhooks/444444444444444444/eeeeeeeeeeeeeeeeeeee"}
        env = {"NEWS_GAMES": ",".join(catchup.SOURCES), "NEWS_CANDIDATES_BACKFILL": "1",
               "CATCHUP_WRITERS_PAUSED": "true", "CATCHUP_CONFIRM": "START_CANDIDATE_BACKFILL"}
        env.update({f"DISCORD_WEBHOOK_NEWS_{source.upper()}": url for source, url in hooks.items()})
        settings = load_settings(env)
        rows = {
            "burnnorblaze": [{"id": str(i), "title": "Official " + str(i), "ts": NOW - 10 + i} for i in (1, 2)],
            "endfield": [{"id": str(i), "title": "Official " + str(i), "ts": NOW - 10 + i} for i in (1, 2)],
            "silverpalace": [row(str(i)) for i in (1, 2)],
            "nte": [{**row(str(i)), "url": "https://nte.perfectworld.com/en/article/news/gamenews/20261127/" + str(i) + ".html"}
                    for i in (1, 2)],
        }
        sends = []
        ambiguous = [False]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, seed = base / "remote.git", base / "seed"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(base, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            routes = {source: delivery.destination(settings, source)[1] for source in hooks}
            records = {source: empty_record(source, routes[source]) for source in hooks}
            source_ledger = {"schema": 1, "candidate_news": records}
            if storage == "shared":
                state_file = "state/state.json"
                (seed / state_file).write_text(json.dumps(prepare_shared_state('{"schema":1}', json.dumps(source_ledger), routes)))
            else:
                state_file = "state/candidate_news.json"
                (seed / state_file).write_text(json.dumps(source_ledger))
            git(seed, "add", "state")
            git(seed, "commit", "-m", "synthetic initialized ledger")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", f"HEAD:refs/heads/{branch}")

            async def discover(_fetcher, source): return copy.deepcopy(rows[source])
            async def render(_fetcher, _settings, _source, candidate): return [payload(candidate["id"])], {}
            async def send(_session, _settings, source, _payload, *, files=None):
                saved = json.loads(git(base, "--git-dir", str(remote), "show", f"refs/heads/{branch}:{state_file}"))
                self.assertTrue(saved["candidate_news"][source]["partial"]["inflight"])
                sends.append(source)
                if ambiguous[0]:
                    return SimpleNamespace(ok=False, ambiguous=True, message_id=None)
                return SimpleNamespace(ok=True, ambiguous=False, message_id=str(1000 + len(sends)))

            def no_post(*args, **kwargs): raise AssertionError("real network POST forbidden")
            output = io.StringIO()
            with (patch.dict("os.environ", env, clear=True), patch.object(catchup, "ROOT", seed),
                  patch.object(runner, "ROOT", seed), patch.object(runner, "authoritative_branch", return_value=branch),
                  patch.object(catchup, "MIN_SOURCE_INTERVAL", 0), patch.object(delivery, "discover", discover),
                  patch.object(delivery, "MAX_IDS", 2 if near_capacity else delivery.MAX_IDS),
                  patch.object(delivery, "render_candidate_animated", render), patch.object(delivery, "send_candidate_once", send),
                  patch("aiohttp.ClientSession.post", no_post), contextlib.redirect_stdout(output)):
                asyncio.run(catchup.run_from_environment())
                self.assertEqual(sends, list(catchup.SOURCES) * 2)
                final = json.loads(git(base, "--git-dir", str(remote), "show", f"refs/heads/{branch}:{state_file}"))
                self.assertTrue(all(len(final["candidate_news"][source]["posted"]) == 2 for source in hooks))
                if near_capacity:
                    self.assertIn("approaching the hold limit", output.getvalue())
                    return
                rows["endfield"].append({"id": "3", "title": "Official 3", "ts": NOW - 7})
                ambiguous[0] = True
                with self.assertRaises(catchup.CatchupHold):
                    asyncio.run(catchup.run_from_environment())
                self.assertEqual(sends[-1], "endfield")
                self.assertEqual(len(sends), 2 * len(catchup.SOURCES) + 1)
                with self.assertRaises(catchup.CatchupHold):
                    asyncio.run(catchup.run_from_environment())
                self.assertEqual(len(sends), 2 * len(catchup.SOURCES) + 1)  # a new attempt holds before any send

    def test_attended_catchup_bundled_animation_preflight(self):
        import imageio_ffmpeg
        result = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-version"], capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=15, check=False)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"ffmpeg version", result.stdout.lower())

    def test_attended_catchup_workflow_is_manual_locked_and_explicitly_live(self):
        import yaml
        wf = ROOT / ".github" / "workflows"
        catchup_wf = yaml.safe_load((wf / "candidate_news_catchup.yml").read_text())
        monitor_wf = yaml.safe_load((wf / "game_express.yml").read_text())
        self.assertEqual(catchup_wf["concurrency"], monitor_wf["concurrency"])
        self.assertFalse(catchup_wf["concurrency"]["cancel-in-progress"])
        self.assertEqual(set(catchup_wf[True]), {"workflow_dispatch"})
        steps = catchup_wf["jobs"]["catchup"]["steps"]
        self.assertFalse(steps[0]["with"]["persist-credentials"])
        self.assertEqual(steps[0]["with"]["fetch-depth"], 0)
        self.assertIn("imageio_ffmpeg.get_ffmpeg_exe()", steps[-2]["run"])
        self.assertIn("check=True", steps[-2]["run"])
        self.assertNotIn("command -v ffmpeg", steps[-1]["run"])
        self.assertNotIn("command -v ffprobe", steps[-1]["run"])
        self.assertIn("python -m gamexpress.candidate_news_catchup", steps[-1]["run"])
        self.assertNotIn("${{", steps[-1]["run"])
        self.assertIn("CATCHUP_CONFIRM", steps[-1]["env"])
        self.assertIn("CATCHUP_WRITERS_PAUSED", steps[-1]["env"])

    def test_crashed_process_holds_after_restart_and_reviewed_resolution(self):
        self._exercise_crashed_process("separate")

    def test_shared_crashed_process_holds_after_restart_and_reviewed_resolution(self):
        self._exercise_crashed_process("shared")

    def test_archived_shared_crashed_process_holds_after_restart_and_reviewed_resolution(self):
        self._exercise_crashed_process("shared-archived")

    def _exercise_crashed_process(self, storage):
        """A fresh process sees a durable intent after a simulated crash; no network POSTs."""
        branch = "arena/98b5f4e1-game-express"
        script = r"""
import asyncio, os, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
from gamexpress import candidate_news_delivery as delivery, candidate_news_recovery as recovery, candidate_news_runner as runner
from gamexpress.candidate_news_checkpoint import ledger_for_checkout
from gamexpress.cards import news_payloads
from gamexpress.config import Game, load_settings
from gamexpress.models import Item
root, branch, marker, mode = Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]), sys.argv[5]
hook = "https://discord.com/api/webhooks/123456789012345678/example_token_123456789"
settings = load_settings({"ENABLED_FEATURES": "news", "NEWS_GAMES": "silverpalace",
    "NEWS_CANDIDATES_BACKFILL": "1", "DISCORD_WEBHOOK_NEWS_SILVERPALACE": hook})
route = delivery.destination(settings, "silverpalace")[1]
row = {"id": "1", "title": "Official 1", "date": "2026-11-27"}
async def discover(fetcher, source): return [row]
async def render(fetcher, settings, source, candidate):
    game = Game(key="silverpalace", name="Silver Palace", short="Silver", enabled=False, color=0)
    item = Item(source="silverpalace", game="silverpalace", id="1", title="Official 1",
                url="https://silverpalace.elementagames.com/en-us/newsDetail?id=1", text="",
                published_ts=0, article_blocks=[{"kind": "text", "text": "Hello"}])
    return news_payloads(game, item), {}
async def send(*args, **kwargs):
    with marker.open("a") as handle:
        handle.write("synthetic send called\n")
        handle.flush()
        os.fsync(handle.fileno())
    os._exit(71 if mode == "crash" else 72)
async def no_sleep(_): pass
async def main():
    if mode == "review":
        ledger = ledger_for_checkout(root, branch)
        assert await ledger.open()
        try:
            inspected = recovery.inspect_record(ledger, "silverpalace", route)
            assert inspected["inflight"] and inspected["held_page"] == 1
            await recovery.reviewed_resolution(ledger, "silverpalace", route,
                article_id="1", page=1, signature=inspected["signature"], resolution="delivered",
                message_id="101", writers_paused=True, evidence_verified=True)
        finally:
            await ledger.close()
        return
    ctx = SimpleNamespace(settings=settings, active=True, now=1795824000, fetcher=object(),
                          webhook=SimpleNamespace(session=object()), report=[], warnings=[])
    with (patch.object(runner, "ROOT", root), patch.object(runner, "CANDIDATE_NEWS_READY", True),
          patch.object(runner, "authoritative_branch", return_value=branch),
          patch.object(delivery, "discover", discover), patch.object(delivery, "render_candidate_animated", render),
          patch.object(delivery, "send_candidate_once", send), patch.object(runner.asyncio, "sleep", no_sleep)):
        await runner.run_candidate_news(ctx)
    if mode == "restart":
        assert ctx.warnings == ["Candidate news: unresolved in-flight page requires reconciliation; no posts"], ctx.warnings
    elif mode == "finish":
        assert not ctx.warnings, ctx.warnings
    else:
        raise AssertionError("crash sender was not called")
asyncio.run(main())
"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote, seed, marker = base / "remote.git", base / "seed", base / "synthetic-sends.txt"
            seed.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(seed, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            settings = load_settings({"DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
            route = delivery.destination(settings, "silverpalace")[1]
            if storage in ("shared", "shared-archived"):
                routes = {**INITIAL_ROUTES, "silverpalace": route}
                ledger = initialized_ledger(routes)
                if storage == "shared-archived":
                    ledger["candidate_news"]["silverpalace"]["posted"] = {
                        str(i): {"messages": [str(100000 + i)], "signature": f"{i:064x}"}
                        for i in range(2, 252)}
                combined = prepare_shared_state('{"schema":1}', json.dumps(ledger), routes)
                if storage == "shared-archived":
                    combined = _pack_shared_state(combined)
                    self.assertEqual(combined["candidate_news"]["silverpalace"]["version"], 2)
                state_file = "state/state.json"
                (seed / state_file).write_text(json.dumps(combined), encoding="utf-8")
            else:
                state_file = "state/candidate_news.json"
                (seed / state_file).write_text(json.dumps({"schema": 1, "candidate_news": {
                    "silverpalace": empty_record("silverpalace", route)}}), encoding="utf-8")
            git(seed, "add", "state")
            git(seed, "commit", "-m", "initial synthetic ledger")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", f"HEAD:refs/heads/{branch}")

            def run(mode, checkout):
                result = subprocess.run([sys.executable, "-c", script, str(ROOT), str(checkout), branch,
                                         str(marker), mode], capture_output=True, text=True, timeout=60,
                                        env={**os.environ, "TMPDIR": str(base)})
                return result

            result = run("crash", seed)
            self.assertEqual(result.returncode, 71, result.stdout + result.stderr)
            held_blob = git(base, "--git-dir", str(remote), "show", f"refs/heads/{branch}:{state_file}")
            held = json.loads(held_blob)["candidate_news"]["silverpalace"]
            self.assertTrue(held["partial"]["inflight"])
            self.assertEqual(marker.read_text(), "synthetic send called\n")
            for mode in ("restart", "review", "finish"):
                checkout = base / mode
                git(base, "clone", "-b", branch, str(remote), str(checkout))
                result = run(mode, checkout)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(marker.read_text(), "synthetic send called\n")
            final_blob = git(base, "--git-dir", str(remote), "show", f"refs/heads/{branch}:{state_file}")
            final = json.loads(final_blob)["candidate_news"]["silverpalace"]
            if storage == "shared-archived":
                self.assertEqual(final["version"], 2)
                final = expand_completed(final, "silverpalace", route)
                self.assertEqual(len(final["posted"]), 251)
            self.assertEqual(final["posted"]["1"]["messages"], ["101"])
            self.assertIsNone(final["partial"])

    def test_validation_accepts_only_opted_in_candidate_news_and_checks_dedicated_route(self):
        from gamexpress.__main__ import cmd_validate
        base = {"NEWS_GAMES": "silverpalace", "NEWS_CANDIDATES_BACKFILL": "1",
                "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK}
        output = io.StringIO()
        self.assertTrue(runner.CANDIDATE_NEWS_READY)
        with patch.dict("os.environ", base, clear=True), contextlib.redirect_stdout(output):
            self.assertEqual(cmd_validate(None), 0)
        self.assertNotIn("delivery is not released", output.getvalue())
        self.assertIn("candidate news silverpalace: dedicated route configured", output.getvalue())
        self.assertNotIn(HOOK, output.getvalue())
        output = io.StringIO()
        with patch.dict("os.environ", {"NEWS_GAMES": "silverpalace"}, clear=True), contextlib.redirect_stdout(output):
            self.assertEqual(cmd_validate(None), 1)
            self.assertIn("unknown game", output.getvalue())
        output = io.StringIO()
        with patch.dict("os.environ", {"NEWS_GAMES": "silverpalace", "NEWS_CANDIDATES_BACKFILL": "1"}, clear=True), contextlib.redirect_stdout(output):
            self.assertEqual(cmd_validate(None), 1)
            self.assertIn("missing/invalid dedicated route", output.getvalue())

    def test_opt_in_runner_routes_oldest_and_persists_without_touching_other_news(self):
        settings = load_settings({"ENABLED_FEATURES": "news", "NEWS_GAMES": "silverpalace",
                                  "NEWS_CANDIDATES_BACKFILL": "1", "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK,
                                  "NEWS_CANDIDATES_AUTHORITY_REPOSITORY": "uesu/Game-Express",
                                  "NEWS_CANDIDATES_AUTHORITY_BRANCH": "arena/98b5f4e1-game-express"})
        state = SimpleNamespace(data={"news": {"genshin": {"unchanged": True}}})
        ctx = SimpleNamespace(settings=settings, active=True, state=state, now=NOW,
                              fetcher=object(), webhook=SimpleNamespace(session=object()), report=[], warnings=[])
        rendered, sent, discovered = [], [], []

        async def discover(fetcher, source):
            self.assertEqual(source, "silverpalace")
            discovered.append(source)
            return [row("2", "2026-01-02"), row("1", "2026-01-01")]

        async def render(fetcher, conf, source, candidate):
            rendered.append(candidate["id"])
            return [payload(candidate["id"])]

        async def sleep(seconds):
            self.assertEqual(seconds, 1.5)

        ledgers = []

        class Ledger:
            def __init__(self, root, branch):
                fingerprint = delivery.destination(settings, "silverpalace")[1]
                self.data, self.poisoned = {"candidate_news": {"silverpalace": empty_record("silverpalace", fingerprint)}}, False
                if branch != "arena/98b5f4e1-game-express":
                    raise AssertionError("wrong branch")
                ledgers.append(self)

            async def open(self):
                return True

            async def checkpoint(self, source, snapshot):
                self.data["candidate_news"][source] = copy.deepcopy(snapshot)
                return True

            async def reserve_ack(self, source, snapshot):
                return True

            async def close(self):
                pass

        # The send callback observes the ledger, not the monitor state.
        async def send(session, conf, source, card):
            self.assertEqual(source, "silverpalace")
            self.assertTrue(ledgers[0].data["candidate_news"][source]["partial"]["inflight"])
            sent.append(card)
            return SimpleNamespace(ok=True, message_id=str(100 + len(sent)), ambiguous=False)

        with (patch.dict("os.environ", {"GITHUB_ACTIONS": "true", "GITHUB_REF_NAME": "arena/98b5f4e1-game-express",
                                       "GITHUB_REF": "refs/heads/arena/98b5f4e1-game-express",
                                       "GITHUB_REPOSITORY": "uesu/Game-Express", "GITHUB_EVENT_NAME": "workflow_dispatch"}),
              patch.object(runner, "_origin_is_authority", return_value=True),
              patch.object(runner, "CANDIDATE_NEWS_READY", True), patch.object(runner, "IsolatedGitLedger", Ledger),
              # This fixture mocks a separate ledger, regardless of checkout state.
              patch.object(checkpoint_module, "checkout_storage_mode", return_value="separate"),
              patch.object(runner.asyncio, "sleep", sleep), patch.object(delivery, "discover", discover),
              patch.object(delivery, "render_candidate", render), patch.object(delivery, "send_candidate_once", send)):
            asyncio.run(runner.run_candidate_news(ctx))
        result = ledgers[0].data["candidate_news"]["silverpalace"]
        self.assertEqual(rendered, ["1", "2"])
        self.assertEqual(discovered, ["silverpalace"])
        self.assertEqual(len(sent), 2)
        self.assertEqual(result["posted"]["1"]["messages"], ["101"])
        self.assertEqual(result["posted"]["2"]["messages"], ["102"])
        self.assertFalse(result["pending"])
        self.assertEqual(state.data["news"], {"genshin": {"unchanged": True}})
        self.assertFalse(ctx.warnings)
        self.assertEqual(ctx.report, ["📰 Silver Palace news: discovered=2, new=2, attempted=2, completed=2, "
                                      "pending-observed=0, recorded=2, status=up-to-date"])

    def test_summary_reports_unavailable_ledger_without_discovery_or_sends(self):
        settings = load_settings({"NEWS_GAMES": "silverpalace,nte", "NEWS_CANDIDATES_BACKFILL": "1"})
        ctx = SimpleNamespace(settings=settings, active=True, report=[], warnings=[])

        class Ledger:
            def __init__(self, *args): pass
            async def open(self): return False

        async def unexpected(*args, **kwargs):
            raise AssertionError("unavailable ledger must not discover or deliver")

        with (patch.object(runner, "authoritative_branch", return_value="test"),
              patch.object(runner, "IsolatedGitLedger", Ledger),
              # This fixture mocks a separate ledger, regardless of checkout state.
              patch.object(checkpoint_module, "checkout_storage_mode", return_value="separate"),
              patch.object(delivery, "discover", unexpected), patch.object(delivery, "send_candidate_once", unexpected)):
            asyncio.run(runner.run_candidate_news(ctx))
        self.assertEqual(len(ctx.report), 2)
        self.assertTrue(all("status=held, discovery and ledger counts unknown" in text for text in ctx.report))
        self.assertTrue(any("unavailable or stale" in text for text in ctx.warnings))

    def test_summary_warns_near_capacity_without_mutating_caught_up_ledger(self):
        settings = load_settings({"NEWS_GAMES": "silverpalace", "NEWS_CANDIDATES_BACKFILL": "1",
                                  "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
        route = delivery.destination(settings, "silverpalace")[1]
        record = empty_record("silverpalace", route)
        record["posted"] = {str(i): {"messages": [str(100 + i)], "signature": "a" * 64} for i in (1, 2)}
        before = copy.deepcopy(record)
        # Summary fixture has already completed this interval's revision verification.
        for completed in record["posted"].values():
            completed["recheck"] = {"at": NOW, "signature": completed["signature"]}
        before = copy.deepcopy(record)
        ctx = SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=None,
                              webhook=SimpleNamespace(session=None), report=[], warnings=[])

        class Ledger:
            def __init__(self, *args):
                self.data = {"candidate_news": {"silverpalace": record}}
                self.poisoned = False
            async def open(self): return True
            async def close(self): pass
            async def checkpoint(self, *args): raise AssertionError("summary must not checkpoint")

        async def discover(*args): return [row("1"), row("2")]
        with (patch.object(runner, "authoritative_branch", return_value="test"),
              patch.object(runner, "IsolatedGitLedger", Ledger),
              # This fixture mocks a separate ledger, regardless of checkout state.
              patch.object(checkpoint_module, "checkout_storage_mode", return_value="separate"),
              patch.object(delivery, "MAX_IDS", 2), patch.object(delivery, "discover", discover)):
            asyncio.run(runner.run_candidate_news(ctx))
        self.assertEqual(record, before)
        self.assertEqual(ctx.warnings, ["silverpalace news: ledger capacity 2/2; approaching the hold limit, no automatic eviction"])
        self.assertIn("status=up-to-date", ctx.report[0])
        self.assertNotIn(HOOK, " ".join(ctx.report + ctx.warnings))

    def test_normal_runner_finishes_more_than_three_pages_and_honours_deadline(self):
        settings = load_settings({"NEWS_GAMES": "silverpalace", "NEWS_CANDIDATES_BACKFILL": "1",
                                  "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
        ledgers, sent, render_calls = [], [], []

        class Ledger:
            def __init__(self, root, branch):
                route = delivery.destination(settings, "silverpalace")[1]
                self.data = {"candidate_news": {"silverpalace": empty_record("silverpalace", route)}}
                self.poisoned = False
                ledgers.append(self)
            async def open(self): return True
            async def close(self): pass
            async def checkpoint(self, source, snapshot):
                self.data["candidate_news"][source] = copy.deepcopy(snapshot)
                return True

            async def reserve_ack(self, source, snapshot):
                return True

        async def discover(_fetcher, _source): return [row("1")]
        async def render(_fetcher, _settings, _source, candidate):
            render_calls.append(candidate["id"])
            return [payload("1")] * 5, {}
        async def send(_session, _settings, _source, _card):
            record = ledgers[-1].data["candidate_news"]["silverpalace"]
            self.assertTrue(record["partial"]["inflight"])
            sent.append(True)
            return SimpleNamespace(ok=True, ambiguous=False, message_id=str(100 + len(sent)))
        async def sleep(_seconds): pass

        def context(deadline):
            return SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=None,
                                   webhook=SimpleNamespace(session=None), report=[], warnings=[],
                                   candidate_deadline=deadline)

        with (patch.object(runner, "authoritative_branch", return_value="test"),
              patch.object(runner, "IsolatedGitLedger", Ledger),
              # This fixture mocks a separate ledger, regardless of checkout state.
              patch.object(checkpoint_module, "checkout_storage_mode", return_value="separate"),
              patch.object(runner.asyncio, "sleep", sleep),
              patch.object(delivery, "discover", discover), patch.object(delivery, "render_candidate_animated", render),
              patch.object(delivery, "send_candidate_once", send)):
            ctx = context(None)
            asyncio.run(runner.run_candidate_news(ctx))
            self.assertEqual(len(sent), 5)
            self.assertFalse(ctx.warnings)
            self.assertEqual(len(ledgers[-1].data["candidate_news"]["silverpalace"]["posted"]["1"]["messages"]), 5)
            before = len(ledgers)
            ctx = context(0)
            asyncio.run(runner.run_candidate_news(ctx))
            self.assertEqual(len(sent), 5)
            self.assertEqual(len(ledgers), before + 1)
            self.assertEqual(render_calls, ["1"])
            self.assertTrue(any("time budget" in warning for warning in ctx.warnings))
            self.assertIn("discovered=unknown, new=unknown, attempted=0, completed=0", ctx.report[0])
            self.assertIn("status=time-budget", ctx.report[0])

    def test_normal_runner_uses_fair_rounds_and_never_retries_a_held_source(self):
        hooks = {"endfield": HOOK,
                 "silverpalace": "https://discord.com/api/webhooks/222222222222222222/bbbbbbbbbbbbbbbbbbbb"}
        env = {"NEWS_GAMES": ",".join(hooks), "NEWS_CANDIDATES_BACKFILL": "1"}
        env.update({f"DISCORD_WEBHOOK_NEWS_{source.upper()}": url for source, url in hooks.items()})
        settings = load_settings(env)
        ctx = SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=None,
                              webhook=SimpleNamespace(session=None), report=[], warnings=[])
        observed, discoveries, rendered = [], [], {}
        ledgers = []

        class Ledger:
            def __init__(self, root, branch):
                routes = {source: delivery.destination(settings, source)[1] for source in hooks}
                self.data, self.poisoned = initialized_ledger(routes), False
                ledgers.append(self)
            async def open(self): return True
            async def close(self): pass
            async def checkpoint(self, source, snapshot):
                self.data["candidate_news"][source] = copy.deepcopy(snapshot)
                return True

            async def reserve_ack(self, source, snapshot):
                return True

        async def discover(_fetcher, source):
            discoveries.append(source)
            if source in {"endfield", "burnnorblaze"}:
                return [{"id": "2", "title": "two", "ts": NOW - 1},
                        {"id": "1", "title": "one", "ts": NOW - 2}]
            return [row("2"), row("1")]
        async def render(_fetcher, _settings, source, candidate):
            rendered.setdefault(source, []).append(candidate["id"])
            if source == "endfield" and candidate["id"] == "2":
                raise ValueError("simulated hold")
            return [payload(candidate["id"])], {}
        async def send(_session, _settings, source, _card):
            record = ledgers[-1].data["candidate_news"][source]
            self.assertTrue(record["partial"]["inflight"])
            observed.append((source, record["partial"]["id"]))
            return SimpleNamespace(ok=True, ambiguous=False, message_id=str(100 + len(observed)))
        async def sleep(_seconds): pass

        with (patch.object(runner, "authoritative_branch", return_value="test"),
              patch.object(runner, "IsolatedGitLedger", Ledger),
              # This fixture mocks a separate ledger, regardless of checkout state.
              patch.object(checkpoint_module, "checkout_storage_mode", return_value="separate"),
              patch.object(runner.asyncio, "sleep", sleep),
              patch.object(delivery, "discover", discover), patch.object(delivery, "render_candidate_animated", render),
              patch.object(delivery, "send_candidate_once", send)):
            asyncio.run(runner.run_candidate_news(ctx))
        self.assertEqual(observed, [("endfield", "1"), ("silverpalace", "1"), ("silverpalace", "2")])
        self.assertEqual(discoveries, ["endfield", "silverpalace"])
        self.assertEqual(rendered["endfield"], ["1", "2"])
        self.assertTrue(any("endfield news: held" in warning for warning in ctx.warnings))
        self.assertEqual([r["id"] for r in ledgers[-1].data["candidate_news"]["endfield"]["pending"]], ["2"])
        self.assertFalse(ledgers[-1].data["candidate_news"]["silverpalace"]["pending"])
        self.assertIn("📰 Endfield news: discovered=2, new=2, attempted=2, completed=1, "
                      "pending-observed=1, recorded=1, status=held", ctx.report)
        self.assertIn("📰 Silver Palace news: discovered=2, new=2, attempted=2, completed=2, "
                      "pending-observed=0, recorded=2, status=up-to-date", ctx.report)

    def test_caught_up_summary_counts_snapshot_not_lifetime_as_new(self):
        settings = load_settings({"NEWS_GAMES": "silverpalace", "NEWS_CANDIDATES_BACKFILL": "1",
                                  "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
        route = delivery.destination(settings, "silverpalace")[1]
        record = empty_record("silverpalace", route)
        record["posted"]["1"] = {"messages": ["101"], "signature": "a" * 64}
        # Summary fixture has already completed this interval's revision verification.
        for completed in record["posted"].values():
            completed["recheck"] = {"at": NOW, "signature": completed["signature"]}
        ctx = SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=None,
                              webhook=SimpleNamespace(session=None), report=[], warnings=[])

        class Ledger:
            def __init__(self, *args):
                self.data = {"candidate_news": {"silverpalace": record}}
                self.poisoned = False
            async def open(self): return True
            async def close(self): pass
            async def checkpoint(self, *args): raise AssertionError("caught up needs no checkpoint")

        async def discover(*args): return [row("1")]
        async def unexpected(*args, **kwargs): raise AssertionError("caught up must not deliver")

        with (patch.object(runner, "authoritative_branch", return_value="test"),
              patch.object(runner, "IsolatedGitLedger", Ledger),
              # This fixture mocks a separate ledger, regardless of checkout state.
              patch.object(checkpoint_module, "checkout_storage_mode", return_value="separate"),
              patch.object(delivery, "discover", discover),
              patch.object(delivery, "deliver_oldest", unexpected)):
            asyncio.run(runner.run_candidate_news(ctx))
        self.assertEqual(ctx.report, ["📰 Silver Palace news: discovered=1, new=0, attempted=0, completed=0, "
                                      "pending-observed=0, recorded=1, status=up-to-date"])
        self.assertFalse(ctx.warnings)

    def test_failed_discovery_reports_unknown_not_zero_and_holds(self):
        settings = load_settings({"NEWS_GAMES": "silverpalace", "NEWS_CANDIDATES_BACKFILL": "1",
                                  "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
        route = delivery.destination(settings, "silverpalace")[1]
        ctx = SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=None,
                              webhook=SimpleNamespace(session=None), report=[], warnings=[])

        class Ledger:
            def __init__(self, *args):
                self.data = {"candidate_news": {"silverpalace": empty_record("silverpalace", route)}}
                self.poisoned = False
            async def open(self): return True
            async def close(self): pass

        async def discover(*args): raise RuntimeError(HOOK)

        with (patch.object(runner, "authoritative_branch", return_value="test"),
              patch.object(runner, "IsolatedGitLedger", Ledger),
              # This fixture mocks a separate ledger, regardless of checkout state.
              patch.object(checkpoint_module, "checkout_storage_mode", return_value="separate"),
              patch.object(delivery, "discover", discover)):
            asyncio.run(runner.run_candidate_news(ctx))
        self.assertEqual(ctx.report, ["📰 Silver Palace news: discovered=unknown, new=unknown, attempted=0, "
                                      "completed=0, pending-observed=unknown, recorded=unknown, status=held"])
        self.assertTrue(ctx.warnings)
        self.assertNotIn(HOOK, " ".join(ctx.report + ctx.warnings))

    def test_runner_holds_a_pending_source_that_makes_no_progress(self):
        settings = load_settings({"NEWS_GAMES": "silverpalace", "NEWS_CANDIDATES_BACKFILL": "1",
                                  "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
        route = delivery.destination(settings, "silverpalace")[1]
        initial = delivery.ingest("silverpalace", route, None, [row("1")])
        ctx = SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=None,
                              webhook=SimpleNamespace(session=None), report=[], warnings=[])
        calls = []

        class Ledger:
            def __init__(self, *args):
                self.data = {"candidate_news": {"silverpalace": initial}}
                self.poisoned = False
            async def open(self): return True
            async def close(self): pass
            async def checkpoint(self, source, snapshot): raise AssertionError("unexpected checkpoint")

        async def discover(*args): return [row("1")]
        async def no_progress(state, *args, **kwargs):
            calls.append(True)
            return state

        with (patch.object(runner, "authoritative_branch", return_value="test"),
              patch.object(runner, "IsolatedGitLedger", Ledger),
              # This fixture mocks a separate ledger, regardless of checkout state.
              patch.object(checkpoint_module, "checkout_storage_mode", return_value="separate"),
              patch.object(delivery, "discover", discover),
              patch.object(delivery, "deliver_oldest", no_progress)):
            asyncio.run(runner.run_candidate_news(ctx))
        self.assertEqual(calls, [True])
        self.assertTrue(any("no delivery progress" in warning for warning in ctx.warnings))

    def test_gated_runner_uses_real_isolated_ledger_without_touching_monitor_state(self):
        branch = "arena/98b5f4e1-game-express"
        with tempfile.TemporaryDirectory() as tmp:
            root, remote = Path(tmp) / "work", Path(tmp) / "remote.git"
            root.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout

            git("init", "--bare", str(remote))
            git("init", "-b", branch)
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            (root / "state/state.json").write_text('{"schema":1,"news":{"old":"unchanged"}}\n', encoding="utf-8")
            route = delivery.destination(load_settings({"DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK}), "silverpalace")[1]
            (root / "state/candidate_news.json").write_text(json.dumps(initialized_ledger({"silverpalace": route})), encoding="utf-8")
            git("add", "state")
            git("commit", "-m", "initial")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", f"HEAD:refs/heads/{branch}")
            before = git("rev-parse", "HEAD")
            settings = load_settings({"ENABLED_FEATURES": "news", "NEWS_GAMES": "silverpalace",
                                      "NEWS_CANDIDATES_BACKFILL": "1", "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK,
                                      "NEWS_CANDIDATES_AUTHORITY_REPOSITORY": "uesu/Game-Express",
                                      "NEWS_CANDIDATES_AUTHORITY_BRANCH": branch})
            ctx = SimpleNamespace(settings=settings, active=True, state=State.load(root / "state/state.json"), now=NOW,
                                  fetcher=None, webhook=SimpleNamespace(session=None), report=[], warnings=[])
            sends = []

            async def discover(fetcher, source):
                return [row("1"), row("2")]

            async def render(fetcher, conf, source, article):
                return [payload(article["id"])]

            async def send(session, conf, source, card):
                recorded = json.loads(git("--git-dir", str(remote), "show", f"refs/heads/{branch}:state/candidate_news.json"))
                self.assertTrue(recorded["candidate_news"][source]["partial"]["inflight"])
                sends.append(source)
                return SimpleNamespace(ok=True, message_id=str(100 + len(sends)), ambiguous=False)

            async def sleep(seconds):
                pass

            with (patch.dict("os.environ", {"GITHUB_ACTIONS": "true", "GITHUB_REF_NAME": branch,
                                           "GITHUB_REF": f"refs/heads/{branch}", "GITHUB_REPOSITORY": "uesu/Game-Express",
                                           "GITHUB_EVENT_NAME": "workflow_dispatch"}),
                  patch.object(runner, "_origin_is_authority", return_value=True), patch.object(runner, "ROOT", root), patch.object(runner, "CANDIDATE_NEWS_READY", True),
                  patch.object(runner.asyncio, "sleep", sleep), patch.object(delivery, "discover", discover),
                  patch.object(delivery, "render_candidate", render), patch.object(delivery, "send_candidate_once", send)):
                asyncio.run(runner.run_candidate_news(ctx))
            self.assertEqual(sends, ["silverpalace", "silverpalace"])
            self.assertFalse(ctx.warnings)
            self.assertEqual(git("rev-parse", "HEAD"), before)
            self.assertEqual(git("status", "--porcelain"), b"")
            self.assertEqual(ctx.state.data["news"], {"old": "unchanged"})
            self.assertNotIn("candidate_news", ctx.state.data)
            recorded = json.loads(git("--git-dir", str(remote), "show", f"refs/heads/{branch}:state/candidate_news.json"))
            self.assertEqual(recorded["candidate_news"]["silverpalace"]["posted"]["1"]["messages"], ["101"])
            self.assertEqual(recorded["candidate_news"]["silverpalace"]["posted"]["2"]["messages"], ["102"])
            self.assertFalse(recorded["candidate_news"]["silverpalace"]["pending"])

    def test_integrated_runner_real_render_planner_multipart_and_git_checkpoint(self):
        import base64

        branch = "arena/98b5f4e1-game-express"
        gif = base64.b64decode("R0lGODlhBAAEAIEAAP8AAAAAAAAAAAAAACH/C05FVFNDQVBFMi4wAwEAAAAh+QQACgAAACwAAAAABAAEAAAICQABCBxIsCCAgAAh+QQBCgABACwAAAAABAAEAIEAAP8AAAAAAAAAAAAICQABCBxIsCCAgAA7")
        urls = ("https://s.elementagames.com/a.jpg", "https://s.elementagames.com/b.jpg")
        contents = {urls[0]: gif, urls[1]: gif.replace(b"NETSCAPE2.0", b"ANIMEXTS1.0")}
        with tempfile.TemporaryDirectory() as tmp:
            root, remote = Path(tmp) / "work", Path(tmp) / "remote.git"
            root.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True).stdout

            git("init", "--bare", str(remote))
            git("init", "-b", branch)
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            (root / "state/state.json").write_text('{"schema":1}\n', encoding="utf-8")
            route = delivery.destination(load_settings({"DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK}), "silverpalace")[1]
            (root / "state/candidate_news.json").write_text(json.dumps(initialized_ledger({"silverpalace": route})), encoding="utf-8")
            git("add", "state")
            git("commit", "-m", "initial")
            git("remote", "add", "origin", str(remote))
            git("push", "origin", f"HEAD:refs/heads/{branch}")
            game = delivery.candidate_game("silverpalace")
            item = Item(source="silverpalace", game="silverpalace", id="1", title="Official 1",
                        url="https://silverpalace.elementagames.com/en-us/newsDetail?id=1", text="", published_ts=0,
                        article_blocks=[{"kind": "text", "text": "Before"}, {"kind": "image", "url": urls[0]},
                                        {"kind": "text", "text": "Middle"}, {"kind": "image", "url": urls[1]}])

            class Fetcher:
                def __init__(self):
                    self.media_prefixes = {}

                async def verify_media(self, url):
                    self.media_prefixes[url] = (contents[url][:32], "image/jpeg")
                    return True

                async def media_dimensions(self, url):
                    return None

            class Response:
                status = 200
                content = None

                def __init__(self):
                    self.content = self

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                async def iter_chunked(self, size):
                    yield b'{"id":"101"}'

            class Session:
                def __init__(self):
                    self.calls = []

                def post(self, url, **kwargs):
                    current = json.loads(git("--git-dir", str(remote), "show",
                                             f"refs/heads/{branch}:state/candidate_news.json"))
                    self_test.assertTrue(current["candidate_news"]["silverpalace"]["partial"]["inflight"])
                    self_test.assertFalse(kwargs["allow_redirects"])
                    form = kwargs["data"]
                    fields = [field[0].get("name") for field in form._fields]
                    self_test.assertEqual(fields, ["payload_json", "files[0]", "files[1]"])
                    self.calls.append(kwargs)
                    return Response()

            self_test = self
            session, fetcher = Session(), Fetcher()
            settings = load_settings({"ENABLED_FEATURES": "news", "NEWS_GAMES": "silverpalace",
                                      "NEWS_CANDIDATES_BACKFILL": "1", "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK,
                                      "NEWS_CANDIDATES_AUTHORITY_REPOSITORY": "uesu/Game-Express",
                                      "NEWS_CANDIDATES_AUTHORITY_BRANCH": branch})
            ctx = SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=fetcher,
                                  webhook=SimpleNamespace(session=session), report=[], warnings=[])

            async def discover(fetcher, source):
                return [row("1")]

            async def article(fetcher, actual_game, candidate):
                self.assertEqual(actual_game, game)
                return item

            async def fetch_gif(fetcher, url):
                return contents[url]

            async def sleep(seconds):
                pass

            with (patch.dict("os.environ", {"GITHUB_ACTIONS": "true", "GITHUB_REF_NAME": branch,
                                            "GITHUB_REF": f"refs/heads/{branch}", "GITHUB_REPOSITORY": "uesu/Game-Express",
                                            "GITHUB_EVENT_NAME": "workflow_dispatch"}),
                  patch.object(runner, "_origin_is_authority", return_value=True), patch.object(runner, "ROOT", root),
                  patch.object(runner, "CANDIDATE_NEWS_READY", True), patch.object(runner.asyncio, "sleep", sleep),
                  patch.object(delivery, "discover", discover), patch.object(delivery.silverpalace, "news_article", article),
                  patch("gamexpress.news_animation.fetch_gif", fetch_gif)):
                asyncio.run(runner.run_candidate_news(ctx))
            self.assertEqual(len(session.calls), 1)
            self.assertFalse(ctx.warnings)
            saved = json.loads(git("--git-dir", str(remote), "show", f"refs/heads/{branch}:state/candidate_news.json"))
            self.assertEqual(saved["candidate_news"]["silverpalace"]["posted"]["1"]["messages"], ["101"])
            self.assertEqual(git("status", "--porcelain"), b"")

    def test_standby_authority_requires_exact_opt_in_caller_and_current_checkout(self):
        authority = "uesu/Authority"
        standby_repo, standby_branch, authority_branch = "uesu/Standby", "main", "main"
        config = {"INSTANCE_ROLE": "standby", "NEWS_CANDIDATES_STANDBY_ENABLED": "1",
                  "NEWS_CANDIDATES_AUTHORITY_REPOSITORY": authority,
                  "NEWS_CANDIDATES_AUTHORITY_BRANCH": authority_branch,
                  "NEWS_CANDIDATES_STANDBY_REPOSITORY": standby_repo,
                  "NEWS_CANDIDATES_STANDBY_BRANCH": standby_branch,
                  "NEWS_CANDIDATES_LEDGER_TOKEN": "github_pat_" + "x" * 30}
        actions = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
                   "GITHUB_REPOSITORY": standby_repo, "GITHUB_REF_NAME": standby_branch,
                   "GITHUB_REF": f"refs/heads/{standby_branch}"}
        with (tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", actions, clear=True),
              patch.object(runner, "_origin_is_authority", return_value=True),
              patch.object(runner, "_checkout_is_current", return_value=True)):
            root = Path(tmp)
            self.assertEqual(runner.standby_authority(load_settings(config), root),
                             (authority, authority_branch, config["NEWS_CANDIDATES_LEDGER_TOKEN"]))
            printable_token = "token.with+punctuation/" + "x" * 24
            self.assertEqual(runner.standby_authority(load_settings({**config, "NEWS_CANDIDATES_LEDGER_TOKEN": printable_token}), root)[2], printable_token)
            for key, bad in (("INSTANCE_ROLE", "primary"), ("NEWS_CANDIDATES_STANDBY_ENABLED", "0"),
                             ("NEWS_CANDIDATES_LEDGER_TOKEN", ""), ("NEWS_CANDIDATES_LEDGER_TOKEN", "bad\nsecret"),
                             ("NEWS_CANDIDATES_AUTHORITY_REPOSITORY", "../Authority"),
                             ("NEWS_CANDIDATES_AUTHORITY_REPOSITORY", standby_repo),
                             ("NEWS_CANDIDATES_AUTHORITY_BRANCH", "-bad"),
                             ("NEWS_CANDIDATES_STANDBY_BRANCH", "other")):
                self.assertIsNone(runner.standby_authority(load_settings({**config, key: bad}), root), key)
            for key, bad in (("GITHUB_REPOSITORY", "uesu/Other"), ("GITHUB_ACTIONS", "false"),
                             ("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_REF", "refs/tags/main")):
                with patch.dict("os.environ", {key: bad}):
                    self.assertIsNone(runner.standby_authority(load_settings(config), root), key)
            with patch.object(runner, "_origin_is_authority", return_value=False):
                self.assertIsNone(runner.standby_authority(load_settings(config), root))
            with patch.object(runner, "_checkout_is_current", return_value=False):
                self.assertIsNone(runner.standby_authority(load_settings(config), root))

    def test_standby_git_auth_is_scoped_and_never_in_args_or_url(self):
        token = "github_pat_" + "x" * 30
        with patch.dict("os.environ", {"GIT_TRACE_CURL": "1", "GH_TOKEN": "other-secret",
                                      "GE_SECRETS_JSON": "private", "PATH": "/bin"}, clear=True):
            env = runner._standby_git_environment(token)
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GE_SECRETS_JSON", env)
        self.assertNotIn("GIT_TRACE_CURL", env)
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "http.followRedirects")
        self.assertEqual(env["GIT_CONFIG_VALUE_1"], "false")
        self.assertNotIn(token, repr({k: v for k, v in env.items() if k != "GIT_CONFIG_VALUE_0"}))
        checkout = runner.StandbyLedgerCheckout("uesu/Authority", "main", token)
        seen = []

        def fake_git(*args):
            seen.append(args)
            return True

        with patch.object(checkout, "_git", side_effect=fake_git):
            self.assertTrue(asyncio.run(checkout.open()))
            root = checkout.root
            self.assertTrue(root.is_dir())
            self.assertEqual(seen[1], ("remote", "add", "origin", "https://github.com/uesu/Authority.git"))
            self.assertNotIn(token, repr(seen))
            asyncio.run(checkout.close())
            self.assertFalse(root.exists())
            self.assertEqual(checkout.env, {})
        failed = runner.StandbyLedgerCheckout("uesu/Authority", "main", token)
        with patch.object(failed, "_git", return_value=False):
            self.assertFalse(asyncio.run(failed.open()))
        self.assertIsNone(failed.root)
        self.assertEqual(failed.env, {})

    def test_standby_never_binds_new_routes_and_gate_prevents_checkout(self):
        settings = load_settings({"INSTANCE_ROLE": "standby", "NEWS_CANDIDATES_STANDBY_ENABLED": "1",
                                  "NEWS_CANDIDATES_BACKFILL": "1", "NEWS_GAMES": "silverpalace",
                                  "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
        class FakeCheckout:
            closed = False
            def __init__(self, repository, branch, token):
                self.root, self.env = Path("/tmp"), {}
            async def open(self):
                return True
            async def close(self):
                self.closed = True
        class FakeLedger:
            def __init__(self, root, branch, *, git_env):
                self.data, self.poisoned = {"candidate_news": {}}, False
            async def open(self):
                return True
            async def close(self):
                pass
        def context():
            return SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=None,
                                   webhook=SimpleNamespace(session=None), report=[], warnings=[])
        with (patch.object(runner, "authoritative_branch", return_value=None),
              patch.object(runner, "standby_authority", return_value=("uesu/Auth", "main", "x" * 30)),
              patch.object(runner, "StandbyLedgerCheckout", FakeCheckout),
              patch.object(runner, "IsolatedGitLedger", FakeLedger),
              patch("gamexpress.candidate_news_checkpoint.checkout_storage_mode", return_value="separate"),
              patch.object(delivery, "discover", side_effect=AssertionError("must not discover"))):
            gated = context()
            with patch.object(runner, "CANDIDATE_NEWS_READY", False), patch.object(FakeCheckout, "open", side_effect=AssertionError("no checkout")):
                asyncio.run(runner.run_candidate_news(gated))
            self.assertIn("not released", gated.warnings[0])
            active = context()
            with patch.object(runner, "CANDIDATE_NEWS_READY", True):
                asyncio.run(runner.run_candidate_news(active))
            self.assertIn("initialized route missing", active.warnings[0])

    def test_route_mismatch_holds_before_discovery_on_primary_and_standby(self):
        settings = load_settings({"NEWS_CANDIDATES_BACKFILL": "1", "NEWS_GAMES": "silverpalace",
                                  "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
        class Ledger:
            def __init__(self, root, branch, **kwargs):
                self.data = {"candidate_news": {"silverpalace": empty_record("silverpalace", "f" * 16)}}
                self.poisoned = False
            async def open(self):
                return True
            async def close(self):
                pass
        class Checkout:
            def __init__(self, *args):
                self.root, self.env = Path("/tmp"), {}
            async def open(self):
                return True
            async def close(self):
                pass
        def ctx():
            return SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=None,
                                   webhook=SimpleNamespace(session=None), report=[], warnings=[])
        with (patch.object(runner, "CANDIDATE_NEWS_READY", True), patch.object(runner, "IsolatedGitLedger", Ledger),
              patch.object(runner, "StandbyLedgerCheckout", Checkout),
              patch.object(runner, "standby_authority", return_value=("uesu/Auth", "main", "x" * 30)),
              patch("gamexpress.candidate_news_checkpoint.checkout_storage_mode", return_value="separate"),
              patch.object(delivery, "discover", side_effect=AssertionError("route mismatch must hold first"))):
            for branch in ("main", None):
                with patch.object(runner, "authoritative_branch", return_value=branch):
                    result = ctx()
                    asyncio.run(runner.run_candidate_news(result))
                    self.assertIn("held (DeliveryHold)", result.warnings[0])

    def test_standby_failover_holds_ambiguous_primary_and_resumes_only_after_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            authority, seed = base / "authority.git", base / "seed"
            standby_remote, standby_root = base / "standby.git", base / "standby"
            seed.mkdir()
            standby_root.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout

            git(base, "init", "--bare", str(authority))
            git(seed, "init", "-b", "main")
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            (seed / "state").mkdir()
            (seed / "state/candidate_news.json").write_text(json.dumps({"schema": 1, "candidate_news": {"silverpalace": empty_record("silverpalace", delivery.destination(load_settings({"DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK}), "silverpalace")[1])}}), encoding="utf-8")
            git(seed, "add", "state")
            git(seed, "commit", "-m", "seed")
            git(seed, "remote", "add", "origin", str(authority))
            git(seed, "push", "origin", "HEAD:refs/heads/main")
            git(base, "init", "--bare", str(standby_remote))
            git(standby_root, "init", "-b", "main")
            git(standby_root, "config", "user.name", "Test")
            git(standby_root, "config", "user.email", "test@example.invalid")
            (standby_root / "example").write_text("standby", encoding="utf-8")
            git(standby_root, "add", "example")
            git(standby_root, "commit", "-m", "standby")
            git(standby_root, "remote", "add", "origin", str(standby_remote))
            git(standby_root, "push", "origin", "HEAD:refs/heads/main")
            settings = load_settings({"INSTANCE_ROLE": "standby", "NEWS_CANDIDATES_STANDBY_ENABLED": "1",
                "NEWS_CANDIDATES_AUTHORITY_REPOSITORY": "uesu/Authority", "NEWS_CANDIDATES_AUTHORITY_BRANCH": "main",
                "NEWS_CANDIDATES_STANDBY_REPOSITORY": "uesu/Standby", "NEWS_CANDIDATES_STANDBY_BRANCH": "main",
                "NEWS_CANDIDATES_LEDGER_TOKEN": "github_pat_" + "x" * 30,
                "NEWS_CANDIDATES_BACKFILL": "1", "NEWS_GAMES": "silverpalace",
                "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
            route = delivery.destination(settings, "silverpalace")[1]
            attempts = []
            primary = IsolatedGitLedger(seed, "main")
            self.assertTrue(asyncio.run(primary.open()))
            async def checkpoint(state):
                return await primary.checkpoint("silverpalace", state)
            async def render_old(candidate):
                return [payload(candidate["id"])]
            async def ambiguous(card):
                attempts.append("primary")
                return SimpleNamespace(ok=False, message_id=None, ambiguous=True)
            initial = delivery.ingest("silverpalace", route, None, [row("1")])
            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(delivery.deliver_oldest(initial, "silverpalace", route, as_of=NOW,
                            checkpoint=checkpoint, render=render_old, send=ambiguous))
            asyncio.run(primary.close())

            class TestCheckout(runner.StandbyLedgerCheckout):
                # Replace only the HTTPS transport with a local bare Git repository.
                def __init__(self, repository, branch, token):
                    super().__init__(repository, branch, token)
                    self.env["GIT_CONFIG_VALUE_2"] = "always"
                def _git(self, *args):
                    if args[:3] == ("remote", "add", "origin"):
                        args = (*args[:3], str(authority))
                    return super()._git(*args)

            async def discover(fetcher, source):
                return [row("1")]
            async def render(fetcher, conf, source, candidate):
                return [payload(candidate["id"])], {}
            async def send(session, conf, source, card):
                attempts.append("standby")
                return SimpleNamespace(ok=True, message_id="101", ambiguous=False)
            def context(active=True):
                return SimpleNamespace(settings=settings, active=active, now=NOW, fetcher=None,
                                       webhook=SimpleNamespace(session=None), report=[], warnings=[])
            actions = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch",
                       "GITHUB_REPOSITORY": "uesu/Standby", "GITHUB_REF_NAME": "main", "GITHUB_REF": "refs/heads/main"}
            with (patch.dict("os.environ", actions, clear=True), patch.object(runner, "ROOT", standby_root),
                  patch.object(runner, "_origin_is_authority", return_value=True),
                  patch.object(runner, "CANDIDATE_NEWS_READY", True), patch.object(runner, "StandbyLedgerCheckout", TestCheckout),
                  patch.object(delivery, "discover", discover), patch.object(delivery, "render_candidate_animated", render),
                  patch.object(delivery, "send_candidate_once", send)):
                passive = context(False)
                asyncio.run(runner.run_candidate_news(passive))
                self.assertEqual(attempts, ["primary"])
                held = context()
                asyncio.run(runner.run_candidate_news(held))
                self.assertEqual(attempts, ["primary"])
                self.assertTrue(held.warnings)
                git(seed, "pull", "--ff-only", "origin", "main")
                ledger = IsolatedGitLedger(seed, "main")
                self.assertTrue(asyncio.run(ledger.open()))
                info = recovery.inspect_record(ledger, "silverpalace", route)
                self.assertTrue(info["inflight"])
                asyncio.run(recovery.reviewed_resolution(ledger, "silverpalace", route, article_id="1", page=1,
                    signature=info["signature"], resolution="absent", writers_paused=True, evidence_verified=True))
                asyncio.run(ledger.close())
                resumed = context()
                asyncio.run(runner.run_candidate_news(resumed))
                self.assertFalse(resumed.warnings)
                self.assertEqual(attempts, ["primary", "standby"])
                again = context()
                asyncio.run(runner.run_candidate_news(again))
                self.assertEqual(attempts, ["primary", "standby"])
            persisted = json.loads(git(seed, "--git-dir", str(authority), "show", "refs/heads/main:state/candidate_news.json"))
            self.assertEqual(persisted["candidate_news"]["silverpalace"]["posted"]["1"]["messages"], ["101"])
            self.assertFalse((standby_root / "state/candidate_news.json").exists())

    def test_primary_and_standby_runners_race_on_one_shared_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, branch = Path(tmp), "main"
            remote, seed = base / "authority.git", base / "primary"
            seed.mkdir()
            def git(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout
            git(base, "init", "--bare", str(remote))
            git(seed, "init", "-b", branch)
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            config = {"NEWS_CANDIDATES_BACKFILL": "1", "NEWS_GAMES": "silverpalace",
                      "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK}
            primary_settings = load_settings({**config, "INSTANCE_ROLE": "primary"})
            standby_settings = load_settings({**config, "INSTANCE_ROLE": "standby"})
            route = delivery.destination(primary_settings, "silverpalace")[1]
            queued = delivery.ingest("silverpalace", route, None, [row("1")])
            (seed / "state").mkdir()
            (seed / "state/candidate_news.json").write_text(json.dumps({"schema": 1, "candidate_news": {"silverpalace": queued}}), encoding="utf-8")
            git(seed, "add", "state")
            git(seed, "commit", "-m", "seed")
            git(seed, "remote", "add", "origin", str(remote))
            git(seed, "push", "origin", "HEAD:refs/heads/main")

            class LocalCheckout(runner.StandbyLedgerCheckout):
                def __init__(self, repository, branch, token):
                    super().__init__(repository, branch, token)
                    self.env["GIT_CONFIG_VALUE_2"] = "always"
                def _git(self, *args):
                    if args[:3] == ("remote", "add", "origin"):
                        args = (*args[:3], str(remote))
                    return super()._git(*args)

            barrier = threading.Barrier(2, timeout=20)
            original_git = IsolatedGitLedger._git
            def coordinate(ledger, root, *args):
                if args and args[0] == "push" and not getattr(ledger, "_race_started", False):
                    ledger._race_started = True
                    barrier.wait()
                return original_git(ledger, root, *args)
            sends = []
            async def discover(fetcher, source):
                return [row("1")]
            async def render(fetcher, settings, source, candidate):
                return [payload(candidate["id"])], {}
            async def send(session, settings, source, card):
                sends.append(settings.instance_role)
                return SimpleNamespace(ok=True, message_id="101", ambiguous=False)
            async def compete():
                def ctx(settings):
                    return SimpleNamespace(settings=settings, active=True, now=NOW, fetcher=None,
                                           webhook=SimpleNamespace(session=None), report=[], warnings=[])
                a, b = ctx(primary_settings), ctx(standby_settings)
                await asyncio.gather(runner.run_candidate_news(a), runner.run_candidate_news(b))
                return a, b
            with (patch.object(runner, "ROOT", seed), patch.object(runner, "CANDIDATE_NEWS_READY", True),
                  patch.object(runner, "authoritative_branch", side_effect=lambda settings, root: "main" if settings.instance_role == "primary" else None),
                  patch.object(runner, "standby_authority", return_value=("uesu/Authority", "main", "x" * 30)),
                  patch.object(runner, "StandbyLedgerCheckout", LocalCheckout),
                  patch.object(IsolatedGitLedger, "_git", coordinate),
                  patch.object(delivery, "discover", discover), patch.object(delivery, "render_candidate_animated", render),
                  patch.object(delivery, "send_candidate_once", send)):
                a, b = asyncio.run(compete())
            self.assertEqual(len(sends), 1)
            self.assertEqual(sum(bool(ctx.warnings) for ctx in (a, b)), 1)
            result = json.loads(git(seed, "--git-dir", str(remote), "show", "refs/heads/main:state/candidate_news.json"))
            self.assertEqual(result["candidate_news"]["silverpalace"]["posted"]["1"]["messages"], ["101"])

    def test_candidate_authority_restricts_repo_branch_origin_role_and_event(self):
        branch = "arena/98b5f4e1-game-express"
        env = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REPOSITORY": "uesu/Game-Express",
               "GITHUB_REF_NAME": branch, "GITHUB_REF": f"refs/heads/{branch}"}
        config = {"NEWS_CANDIDATES_AUTHORITY_REPOSITORY": "uesu/Game-Express", "NEWS_CANDIDATES_AUTHORITY_BRANCH": branch}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-b", branch], cwd=root, capture_output=True, check=True)
            subprocess.run(["git", "remote", "add", "origin", "https://github.com/uesu/Game-Express.git"],
                           cwd=root, capture_output=True, check=True)
            with patch.dict("os.environ", env, clear=True):
                self.assertEqual(runner.authoritative_branch(load_settings(config), root), branch)
                self.assertEqual(runner.authoritative_branch(load_settings({**config, "PEER_STATE_URL": "https://peer.invalid"}), root), branch)
                self.assertIsNone(runner.authoritative_branch(load_settings({**config, "INSTANCE_ROLE": "standby"}), root))
                self.assertIsNone(runner.authoritative_branch(load_settings({}), root))
                for key, value in (("GITHUB_REPOSITORY", "uesu/Other"), ("GITHUB_REF", "refs/tags/" + branch),
                                   ("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_REF_NAME", "other")):
                    with patch.dict("os.environ", {key: value}):
                        self.assertIsNone(runner.authoritative_branch(load_settings(config), root))
                subprocess.run(["git", "remote", "set-url", "origin", "https://github.com/uesu/Other.git"],
                               cwd=root, capture_output=True, check=True)
                self.assertIsNone(runner.authoritative_branch(load_settings(config), root))
                subprocess.run(["git", "remote", "set-url", "origin", "https://secret@github.com/uesu/Game-Express.git"],
                               cwd=root, capture_output=True, check=True)
                self.assertIsNone(runner.authoritative_branch(load_settings(config), root))

    def test_runner_stays_inert_without_explicit_opt_in_and_on_peer_config(self):
        settings = load_settings({"ENABLED_FEATURES": "news", "NEWS_GAMES": "silverpalace",
                                  "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
        ctx = SimpleNamespace(settings=settings, active=True, state=SimpleNamespace(data={}), now=NOW,
                              fetcher=None, webhook=None, report=[], warnings=[])
        with patch.object(delivery, "discover", side_effect=AssertionError("unexpected network")):
            asyncio.run(runner.run_candidate_news(ctx))
            self.assertEqual(ctx.state.data, {})
            settings = load_settings({"ENABLED_FEATURES": "news", "NEWS_GAMES": "silverpalace",
                                      "NEWS_CANDIDATES_BACKFILL": "1", "PEER_STATE_URL": "https://example.org/state"})
            ctx.settings = settings
            with patch.object(runner, "CANDIDATE_NEWS_READY", False):
                asyncio.run(runner.run_candidate_news(ctx))
            self.assertIn("not released", ctx.warnings[-1])
            asyncio.run(runner.run_candidate_news(ctx))
            self.assertIn("authority unavailable", ctx.warnings[-1])
            self.assertEqual(ctx.state.data, {})

    def test_scoped_renderer_calls_correct_reader_preflight_and_fallback(self):
        game = delivery.candidate_game("silverpalace")
        article = Item(source="silverpalace", game="silverpalace", id="1", title="Official 1",
                       url="https://silverpalace.elementagames.com/en-us/newsDetail?id=1", text="", published_ts=0,
                       article_blocks=[{"kind": "text", "text": "Watch https://youtu.be/ELC4r7fbKEQ"}])

        class Fetcher:
            async def media_dimensions(self, url):
                return (1280, 720)

            async def verify_media(self, url):
                return url == "https://i.ytimg.com/vi/ELC4r7fbKEQ/maxresdefault.jpg"

        async def read(fetcher, gm, candidate):
            self.assertEqual(gm, game)
            self.assertEqual(candidate, row("1"))
            return article

        with patch.object(delivery.silverpalace, "news_article", read):
            pages = asyncio.run(delivery.render_candidate(Fetcher(), load_settings({}), "silverpalace", row("1")))
        children = pages[0]["components"][0]["components"]
        self.assertTrue(any(c.get("type") == 12 and c["items"][0]["media"]["url"].endswith("/maxresdefault.jpg")
                            for c in children))
        self.assertTrue(any("https://youtu.be/ELC4r7fbKEQ" in c.get("content", "") for c in children))
        self.assertEqual(article.images, [])

    def test_candidate_full_article_is_required_even_when_default_mode_is_off(self):
        article = Item(source="silverpalace", game="silverpalace", id="1", title="Official 1",
                       url="https://silverpalace.elementagames.com/en-us/newsDetail?id=1", text="", published_ts=0,
                       article_blocks=[{"kind": "text", "text": "Full text " * 1500}])

        async def read(fetcher, game, candidate):
            return article

        settings = load_settings({})
        self.assertFalse(settings.news_expand_full)
        with patch.object(delivery.silverpalace, "news_article", read):
            pages = asyncio.run(delivery.render_candidate(None, settings, "silverpalace", row("1")))
        self.assertGreater(len(pages), 1)
        self.assertNotIn("**Excerpt — this article", json.dumps(pages, ensure_ascii=False))
        # Existing-news page settings do not truncate candidate catch-up; candidates have
        # their own hard safety bound, which still holds instead of sending an excerpt.
        settings = load_settings({"NEWS_EXPAND_MAX_PAGES": "1"})
        with patch.object(delivery.silverpalace, "news_article", read):
            pages = asyncio.run(delivery.render_candidate(None, settings, "silverpalace", row("1")))
        self.assertGreater(len(pages), 1)
        with (patch.object(delivery.silverpalace, "news_article", read),
              patch.object(delivery, "MAX_CANDIDATE_PAGES", 1), self.assertRaises(delivery.DeliveryHold)):
            asyncio.run(delivery.render_candidate(None, settings, "silverpalace", row("1")))

    def test_private_destination_sends_once_without_redirects_or_retries(self):
        class Content:
            def __init__(self, raw):
                self.raw = raw

            async def iter_chunked(self, size):
                yield self.raw

        class Response:
            def __init__(self, status, raw):
                self.status, self.content = status, Content(raw)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class Session:
            def __init__(self, status=200, raw=b'{"id":"12345"}'):
                self.calls, self.status, self.raw = [], status, raw

            def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return Response(self.status, self.raw)

        settings = load_settings({"DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK + "?thread_id=123"})
        session = Session()
        result = asyncio.run(delivery.send_candidate_once(session, settings, "silverpalace", payload("1")))
        self.assertTrue(result.ok)
        self.assertEqual(result.message_id, "12345")
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][0], HOOK)
        self.assertFalse(session.calls[0][1]["allow_redirects"])
        self.assertEqual(session.calls[0][1]["params"], {"wait": "true", "with_components": "true", "thread_id": "123"})
        for status, raw in ((500, b'{}'), (200, b'{}'), (200, b'{bad'), (200, b'x' * 65537)):
            session = Session(status, raw)
            result = asyncio.run(delivery.send_candidate_once(session, settings, "silverpalace", payload("1")))
            self.assertFalse(result.ok)
            self.assertTrue(result.ambiguous)
            self.assertEqual(len(session.calls), 1)
        session = Session()
        result = asyncio.run(delivery.send_candidate_once(session, settings, "nte", payload("1")))
        self.assertFalse(result.ok)
        self.assertFalse(session.calls)

    def test_one_shot_gif_attachment_requires_exact_digest_and_matching_reference(self):
        import base64
        import hashlib

        from gamexpress.cards import IS_COMPONENTS_V2, container, text

        data = base64.b64decode("R0lGODlhBAAEAIEAAP8AAAAAAAAAAAAAACH/C05FVFNDQVBFMi4wAwEAAAAh+QQACgAAACwAAAAABAAEAAAICQABCBxIsCCAgAAh+QQBCgABACwAAAAABAAEAIEAAP8AAAAAAAAAAAAICQABCBxIsCCAgAA7")
        name = "animation-" + hashlib.sha256(data).hexdigest() + ".gif"
        page = {"flags": IS_COMPONENTS_V2, "allowed_mentions": {"parse": []},
                "attachments": [{"id": 0, "filename": name}],
                "components": [container([text("Official"), {"type": 12, "items": [{"media": {"url": "attachment://" + name}}]}])]}

        class Content:
            async def iter_chunked(self, size):
                yield b'{"id":"12345"}'

        class Response:
            status = 200
            content = Content()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class Session:
            def __init__(self):
                self.calls = []

            def post(self, url, **kwargs):
                self.calls.append(kwargs)
                return Response()

        settings = load_settings({"DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
        session = Session()
        result = asyncio.run(delivery.send_candidate_once(session, settings, "silverpalace", page, files={name: data}))
        self.assertTrue(result.ok)
        self.assertEqual(len(session.calls), 1)
        self.assertIn("data", session.calls[0])
        self.assertNotIn("json", session.calls[0])
        for files in ({name: data + b"x"}, {}, {"wrong.gif": data}, None):
            session = Session()
            result = asyncio.run(delivery.send_candidate_once(session, settings, "silverpalace", page, files=files))
            self.assertFalse(result.ok)
            self.assertFalse(session.calls)

    def test_dedicated_routing_only_and_no_secret_in_fingerprint(self):
        settings = load_settings({"DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK,
                                  "DISCORD_WEBHOOK_URL": "https://wrong.example/secret"})
        result = delivery.destination(settings, "silverpalace")
        self.assertEqual(result[0], HOOK)
        self.assertEqual(len(result[1]), 16)
        self.assertNotIn("example_token", result[1])
        self.assertIsNone(delivery.destination(settings, "nte"))
        self.assertIsNone(delivery.destination(settings, "hoyolab"))
        for value in ("https://evil.example/api/webhooks/123/example_token_123456789",
                      HOOK + "?thread_id=1&other=secret", HOOK + "#fragment", HOOK.replace("https:", "http:")):
            self.assertIsNone(delivery.destination(load_settings({"DISCORD_WEBHOOK_NEWS_NTE": value}), "nte"))
        a = delivery.destination(load_settings({"DISCORD_WEBHOOK_NEWS_NTE": HOOK}), "nte")
        b = delivery.destination(load_settings({"DISCORD_WEBHOOK_NEWS_NTE": HOOK + "?thread_id=123"}), "nte")
        self.assertNotEqual(a[1], b[1])

    def test_initial_backfill_and_new_articles_sort_without_pruning(self):
        state = delivery.ingest("silverpalace", ROUTE, None,
                                [row("8", "2026-03-01"), row("3", "2025-01-01"), row("1", "2026-03-01")])
        self.assertEqual([r["id"] for r in state["pending"]], ["3", "1", "8"])
        state = delivery.ingest("silverpalace", ROUTE, state, [row("4", "2024-01-01"), row("8")])
        self.assertEqual([r["id"] for r in state["pending"]], ["4", "3", "1", "8"])
        with self.assertRaises(delivery.DeliveryHold):
            delivery.ingest("silverpalace", "b" * 16, state, [])
        with self.assertRaises(delivery.DeliveryHold):
            delivery.ingest("silverpalace", ROUTE, state, None)
        with self.assertRaises(delivery.DeliveryHold):
            delivery.ingest("silverpalace", ROUTE, None, [row("1"), row("1")])
        end = delivery.ingest("endfield", ROUTE, None, [{"id": "2", "title": "two", "ts": 20},
                                                        {"id": "1", "title": "one", "ts": 10}])
        self.assertEqual([r["id"] for r in end["pending"]], ["1", "2"])

    def test_reintroduced_id_and_new_backdated_id_need_exact_history(self):
        state = empty_record("silverpalace", ROUTE)
        state["posted"]["1"] = {"messages": ["101"], "signature": "a" * 64}
        listing = [row("1", "2024-01-01"), row("2", "2023-01-01")]
        kept = delivery.ingest("silverpalace", ROUTE, state, listing)
        self.assertEqual([r["id"] for r in kept["pending"]], ["2"])
        forgotten = copy.deepcopy(state)
        del forgotten["posted"]["1"]
        replay = delivery.ingest("silverpalace", ROUTE, forgotten, listing)
        self.assertEqual([r["id"] for r in replay["pending"]], ["2", "1"])

    def test_future_article_is_durably_deferred_before_render_or_send(self):
        state = delivery.ingest("silverpalace", ROUTE, None, [row("1", "2099-01-01")])
        store = Storage()
        calls = []
        async def render(article):
            calls.append(article)
            return [payload(article["id"])]
        async def send(page):
            calls.append(page)
        with self.assertRaises(delivery.PublicationDeferred):
            asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW,
                                                checkpoint=store.checkpoint, render=render, send=send))
        self.assertEqual(store.calls, 1)
        self.assertEqual(store.states[-1]["pending"], state["pending"])
        self.assertIsNone(store.states[-1]["partial"])
        self.assertEqual(calls, [])
        with self.assertRaises(delivery.DeliveryHold):
            delivery.ingest("silverpalace", ROUTE, None, [])

    def test_328_future_utc_gate_exact_boundary_and_checkpoint_failure(self):
        from datetime import UTC, datetime

        candidate = {'id': '328', 'title': 'Public Notice of Penalties for Violating Accounts', 'date': '2026-12-15'}
        run_time = int(datetime(2026, 12, 14, 16, 40, 18, tzinfo=UTC).timestamp())
        due = int(datetime(2026, 12, 15, tzinfo=UTC).timestamp())
        state = delivery.ingest('silverpalace', ROUTE, None, [candidate])
        for observed in (run_time, due - 1):
            store = Storage()
            render, send, ack = AsyncMock(), AsyncMock(), AsyncMock()
            with self.subTest(observed=observed), self.assertRaises(delivery.PublicationDeferred):
                asyncio.run(delivery.deliver_oldest(state, 'silverpalace', ROUTE, as_of=observed,
                    checkpoint=store.checkpoint, render=render, send=send, reserve_ack=ack))
            self.assertEqual(store.states, [state])
            render.assert_not_awaited()
            send.assert_not_awaited()
            ack.assert_not_awaited()
        for observed in (due, due + 1):
            self.assertFalse(delivery.future_dated('silverpalace', candidate, observed))
        store = Storage(fail_at=1)
        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(delivery.deliver_oldest(state, 'silverpalace', ROUTE, as_of=run_time,
                checkpoint=store.checkpoint, render=render, send=send, reserve_ack=ack))
        self.assertEqual(store.states, [])
        for inflight in (True, False):
            partial = copy.deepcopy(state)
            partial['partial'] = {'id': '328', 'signature': 'a' * 64, 'pages': 2,
                                  'messages': ['101'], 'inflight': inflight}
            with self.subTest(inflight=inflight), self.assertRaises(delivery.DeliveryHold):
                asyncio.run(delivery.deliver_oldest(partial, 'silverpalace', ROUTE, as_of=run_time,
                    checkpoint=Storage().checkpoint, render=render, send=send, reserve_ack=ack))
        render.assert_not_awaited()
        send.assert_not_awaited()
        ack.assert_not_awaited()

    def test_future_queue_survives_real_shared_publish_restart_and_due_delivery(self):
        from gamexpress import runner as monitor

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / 'root', base / 'remote.git'
            root.mkdir()
            def git(where, *args):
                return subprocess.run(['git', *args], cwd=where, check=True, capture_output=True).stdout
            git(base, 'init', '--bare', str(remote))
            git(root, 'init', '-b', 'test')
            git(root, 'config', 'user.name', 'Test')
            git(root, 'config', 'user.email', 'test@example.invalid')
            (root / 'state').mkdir()
            routes = dict(INITIAL_ROUTES)
            hook_settings = load_settings({'DISCORD_WEBHOOK_NEWS_ENDFIELD': HOOK,
                                           'DISCORD_WEBHOOK_NEWS_BURNNORBLAZE': HOOK.replace('123456789012345678', '223456789012345678')})
            for source in ('endfield', 'burnnorblaze'):
                routes[source] = delivery.destination(hook_settings, source)[1]
            initial = prepare_shared_state('{"schema":1,"codes":{}}',
                json.dumps(initialized_ledger(routes)), routes)
            (root / 'state/state.json').write_text(json.dumps(initial))
            git(root, 'add', 'state')
            git(root, 'commit', '-m', 'initial')
            git(root, 'remote', 'add', 'origin', str(remote))
            git(root, 'push', 'origin', 'HEAD:refs/heads/test')
            settings = load_settings({'STATE_PATH': str(root / 'state/state.json'), 'ENABLED_FEATURES': 'news',
                'NEWS_GAMES': 'endfield,burnnorblaze', 'NEWS_CANDIDATES_BACKFILL': '1',
                'DISCORD_WEBHOOK_NEWS_ENDFIELD': HOOK, 'DISCORD_WEBHOOK_NEWS_BURNNORBLAZE': HOOK.replace('123456789012345678', '223456789012345678')})
            future = {'id': '328', 'title': 'Official 328', 'ts': NOW + 1}
            sends = []
            async def discover(fetcher, source):
                return [future] if source == 'endfield' else [{'id': '1', 'title': 'Official 1', 'ts': NOW - 1}]
            async def render(fetcher, settings, source, candidate):
                return [payload(candidate['id'])], {}
            async def send(session, settings, source, page):
                sends.append(source)
                return SimpleNamespace(ok=True, ambiguous=False, message_id=str(100 + len(sends)))
            async def no_sleep(*args): pass
            with (patch('gamexpress.config.ROOT', root), patch.object(runner, 'ROOT', root), patch.object(runner, 'authoritative_branch', return_value='test'),
                  patch.object(delivery, 'discover', side_effect=discover),
                  patch.object(delivery, 'render_candidate_animated', side_effect=render) as renderer,
                  patch.object(delivery, 'send_candidate_once', side_effect=send),
                  patch.object(runner.asyncio, 'sleep', no_sleep),
                  patch.dict(os.environ, {'GITHUB_RUN_ID': '888', 'GITHUB_RUN_ATTEMPT': '1'}),
                  patch.object(monitor.time, 'time', return_value=NOW), contextlib.redirect_stdout(io.StringIO())):
                asyncio.run(checkpoint_module.begin_monitor_run(root, settings))
                ctx = asyncio.run(monitor.run_once(settings, games_all={}, overrides={}, session=object()))
                self.assertFalse(ctx.errors, ctx.warnings)
                self.assertEqual(len(ctx.warnings), 1)
                self.assertIsInstance(ctx.warnings[0], RetryableWarning)
                self.assertEqual(sends, ['burnnorblaze'])
                self.assertEqual(renderer.await_count, 1)
                self.assertEqual(asyncio.run(publish_monitor_state(root, settings, run_succeeded=True)), 'pushed')
                saved = json.loads(git(root, '--git-dir', str(remote), 'show', 'test:state/state.json'))
                self.assertNotIn('candidate_news_monitor_hold', saved)
                self.assertEqual(saved['candidate_news']['endfield']['pending'], [future])
                self.assertIsNone(saved['candidate_news']['endfield']['partial'])
                self.assertIn('1', saved['candidate_news']['burnnorblaze']['posted'])
                self.assertEqual(saved['codes'], initial['codes'])
                # Fresh checkout models the next production process, not reused in-memory ledger state.
                fresh = base / 'fresh'
                git(base, 'clone', '-b', 'test', str(remote), str(fresh))
                fresh_settings = load_settings({'STATE_PATH': str(fresh / 'state/state.json'), 'ENABLED_FEATURES': 'news', 'NEWS_GAMES': 'endfield,burnnorblaze', 'NEWS_CANDIDATES_BACKFILL': '1', 'DISCORD_WEBHOOK_NEWS_ENDFIELD': HOOK, 'DISCORD_WEBHOOK_NEWS_BURNNORBLAZE': HOOK.replace('123456789012345678', '223456789012345678')})
                with (patch('gamexpress.config.ROOT', fresh), patch.object(runner, 'ROOT', fresh), patch.object(monitor.time, 'time', return_value=NOW + 86400)):
                    asyncio.run(checkpoint_module.begin_monitor_run(fresh, fresh_settings))
                    ctx = asyncio.run(monitor.run_once(fresh_settings, games_all={}, overrides={}, session=object()))
                    self.assertFalse(ctx.errors or ctx.warnings)
                    self.assertEqual(sends, ['burnnorblaze', 'endfield'])
                    self.assertEqual(asyncio.run(publish_monitor_state(fresh, fresh_settings, run_succeeded=True)), 'pushed')
                    # A third clean process sees the completed ID and cannot repost it.
                    third = base / 'third'
                    git(base, 'clone', '-b', 'test', str(remote), str(third))
                    third_settings = load_settings({**fresh_settings.env, 'STATE_PATH': str(third / 'state/state.json')})
                    with patch('gamexpress.config.ROOT', third), patch.object(runner, 'ROOT', third):
                        asyncio.run(checkpoint_module.begin_monitor_run(third, third_settings))
                        ctx = asyncio.run(monitor.run_once(third_settings, games_all={}, overrides={}, session=object()))
                        self.assertFalse(ctx.errors or ctx.warnings)
                        self.assertEqual(sends, ['burnnorblaze', 'endfield'])
                        self.assertEqual(asyncio.run(publish_monitor_state(third, third_settings, run_succeeded=True)), 'pushed')
                saved = json.loads(git(root, '--git-dir', str(remote), 'show', 'test:state/state.json'))
                self.assertEqual(saved['candidate_news']['endfield']['posted']['328']['messages'], ['102'])
                self.assertEqual(saved['candidate_news']['endfield']['pending'], [])
                self.assertNotIn('candidate_news_monitor_hold', saved)

    def test_public_listing_policy_requires_exact_fresh_rows_and_explicit_day_only_opt_in(self):
        from dataclasses import replace
        for source, spec in delivery.CANDIDATE_SOURCES.items():
            candidate = (row('328', '2099-01-01') if spec.time_field == 'date'
                         else {'id': '328', 'title': 'Official 328', 'ts': NOW + 1})
            if source == 'nte':
                candidate['url'] = 'https://nte.perfectworld.com/en/article/news/gamenews/20990101/328.html'
            with self.subTest(source=source):
                self.assertTrue(delivery.future_dated(source, candidate, NOW))
                self.assertFalse(delivery.publication_due(source, candidate, NOW))
                self.assertEqual(delivery.publication_due(source, candidate, NOW, listing=[candidate]),
                                 source in {'silverpalace', 'nte'})
                for listing in (None, [], {}, [candidate, candidate], [{'id': '328'}],
                                [{**candidate, 'title': 'Another title'}],
                                [{**candidate, 'id': '329'}]):
                    self.assertFalse(delivery.publication_due(source, candidate, NOW, listing=listing))
                if spec.time_field == 'date':
                    self.assertFalse(delivery.publication_due(source, candidate, NOW,
                                     listing=[{**candidate, 'date': '2099-01-02'}]))
                else:
                    # A future exact epoch is never overridden, even by a misconfigured opt-in.
                    with patch.dict(delivery.CANDIDATE_SOURCES,
                                    {source: replace(spec, public_listing_publication=True)}):
                        self.assertFalse(delivery.publication_due(source, candidate, NOW, listing=[candidate]))
        with patch.dict(delivery.CANDIDATE_SOURCES,
                        {'silverpalace': replace(delivery.CANDIDATE_SOURCES['silverpalace'],
                                                public_listing_publication=False)}):
            self.assertFalse(delivery.publication_due('silverpalace', row('328', '2099-01-01'), NOW,
                                                     listing=[row('328', '2099-01-01')]))

    def test_public_listing_delivery_and_preview_use_identical_policy_without_state_writes(self):
        candidate = row('328', '2099-01-01')
        state = delivery.ingest('silverpalace', ROUTE, None, [candidate])
        ledger = SimpleNamespace(data={'candidate_news': {'silverpalace': state}}, poisoned=False)
        settings = load_settings({})
        for visible in (True, False):
            listing = [candidate] if visible else [row('329', '2099-01-02')]
            renderer = AsyncMock(return_value=([payload('328')], {}))
            with (patch.object(delivery, 'discover', new_callable=AsyncMock, return_value=listing),
                  patch.object(delivery, 'render_candidate_animated', renderer)):
                if visible:
                    result = asyncio.run(recovery.preview_record(ledger, settings, 'silverpalace', ROUTE,
                                                                 object(), as_of=NOW))
                    self.assertEqual((result['article_id'], result['sends'], result['checkpoints']), ('328', 0, 0))
                    renderer.assert_awaited_once()
                else:
                    with self.assertRaises(delivery.DeliveryHold):
                        asyncio.run(recovery.preview_record(ledger, settings, 'silverpalace', ROUTE,
                                                            object(), as_of=NOW))
                    renderer.assert_not_awaited()
            self.assertEqual(ledger.data['candidate_news']['silverpalace'], state)

    def test_public_listing_cannot_bypass_missing_detail_media_failed_checkpoint_or_ambiguous_intent(self):
        candidate = row('328', '2099-01-01')
        for mode in ('detail', 'media', 'checkpoint', 'inflight', 'signature'):
            state = delivery.ingest('silverpalace', ROUTE, None, [candidate])
            if mode in {'inflight', 'signature'}:
                state['partial'] = {'id': '328', 'signature': 'a' * 64, 'pages': 1,
                                    'messages': [], 'inflight': mode == 'inflight'}
            store = Storage(fail_at=1 if mode == 'checkpoint' else 0)
            async def render(article, *, mode=mode):
                if mode in {'detail', 'media'}:
                    raise SourceUnavailable(mode)
                return [payload('328')]
            send, ack = AsyncMock(), AsyncMock()
            expected = SourceUnavailable if mode in {'detail', 'media'} else delivery.DeliveryHold
            with self.subTest(mode=mode), self.assertRaises(expected):
                asyncio.run(delivery.deliver_oldest(state, 'silverpalace', ROUTE, as_of=NOW,
                    checkpoint=store.checkpoint, render=render, send=send, reserve_ack=ack,
                    publication_listing=[candidate]))
            send.assert_not_awaited()
            ack.assert_not_awaited()
            if mode in {'detail', 'media'}:
                self.assertIsNone(store.states[-1]['partial'])

    def test_each_page_has_persisted_intent_and_confirmed_id_before_next(self):
        state = delivery.ingest("silverpalace", ROUTE, None, [row("1"), row("2")])
        store = Storage()
        sent = []
        pages = [payload("1"), payload("1")]
        pages[1] = copy.deepcopy(pages[1])
        pages[1]["components"][0]["components"][0]["content"] += " continued"

        async def render(article):
            self.assertEqual(article["id"], "1")
            return pages

        async def send(page):
            persisted = store.states[-1]
            self.assertTrue(persisted["partial"]["inflight"])
            self.assertEqual(len(persisted["partial"]["messages"]), len(sent))
            sent.append(page)
            return SimpleNamespace(ok=True, message_id=str(len(sent) + 100), ambiguous=False)

        result = asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW, checkpoint=store.checkpoint,
                                                     render=render, send=send))
        self.assertEqual(sent, pages)
        self.assertEqual(result["posted"]["1"]["messages"], ["101", "102"])
        self.assertEqual(result["pending"], [row("2")])
        self.assertIsNone(result["partial"])
        self.assertEqual(store.states[-1], result)
        self.assertEqual(state["posted"], {})
        self.assertNotIn("webhook", str(result).lower())
        after = delivery.ingest("silverpalace", ROUTE, result, [row("1"), row("2")])
        self.assertEqual(after["pending"], [row("2")])

    def test_final_acknowledgement_and_completion_share_one_checkpoint(self):
        state = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
        store = Storage()
        sent = []

        async def render(_article): return [payload("1"), payload("1")]
        async def send(_page):
            self.assertTrue(store.states[-1]["partial"]["inflight"])
            sent.append(True)
            return SimpleNamespace(ok=True, ambiguous=False, message_id=str(100 + len(sent)))

        result = asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW,
                             checkpoint=store.checkpoint, render=render, send=send))
        self.assertEqual(len(sent), 2)
        self.assertEqual(store.calls, 6)  # queue, partial, intent/ack, intent/final ack
        self.assertEqual(store.states[-1], result)
        self.assertIsNone(result["partial"])
        self.assertEqual(result["posted"]["1"]["messages"], ["101", "102"])

    def test_failed_final_completion_checkpoint_remains_held_before_retry(self):
        state = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
        store = Storage(fail_at=4)
        sent = []

        async def render(_article): return [payload("1")]
        async def send(_page):
            sent.append(True)
            return SimpleNamespace(ok=True, ambiguous=False, message_id="101")

        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW,
                        checkpoint=store.checkpoint, render=render, send=send))
        held = store.states[-1]
        self.assertTrue(held["partial"]["inflight"])
        self.assertNotIn("1", held["posted"])
        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(delivery.deliver_oldest(held, "silverpalace", ROUTE, as_of=NOW,
                        checkpoint=store.checkpoint, render=render, send=send))
        self.assertEqual(len(sent), 1)
        reviewed = delivery.reconcile_inflight(held, "silverpalace", ROUTE, article_id="1", page=1,
                   signature=held["partial"]["signature"], resolution="delivered", message_id="101")
        posted = asyncio.run(delivery.deliver_oldest(reviewed, "silverpalace", ROUTE, as_of=NOW,
                             checkpoint=store.checkpoint, render=render, send=send))
        self.assertEqual(posted["posted"]["1"]["messages"], ["101"])
        self.assertEqual(len(sent), 1)

    def test_page_budget_stops_safely_between_posts_and_resumes_without_duplicates(self):
        state = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
        store, sent = Storage(), []
        pages = [payload("1")] * 5

        async def render(_article): return pages
        async def send(_page):
            self.assertTrue(store.states[-1]["partial"]["inflight"])
            sent.append(True)
            return SimpleNamespace(ok=True, ambiguous=False, message_id=str(100 + len(sent)))

        state = asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW,
                          checkpoint=store.checkpoint, render=render, send=send,
                          can_start_page=lambda: len(sent) < 2))
        self.assertEqual(state, store.states[-1])
        self.assertFalse(state["partial"]["inflight"])
        self.assertEqual(state["partial"]["messages"], ["101", "102"])
        self.assertNotIn("1", state["posted"])
        state = asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW,
                          checkpoint=store.checkpoint, render=render, send=send,
                          can_start_page=lambda: True))
        self.assertEqual(state["posted"]["1"]["messages"], ["101", "102", "103", "104", "105"])
        self.assertEqual(len(sent), 5)

    def test_reviewed_reconciliation_prevents_blind_resend_and_rejects_stale_evidence(self):
        state = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
        store = Storage()
        calls = []

        async def render(candidate):
            return [payload("1"), payload("1")]

        async def ambiguous(card):
            calls.append(card)
            return SimpleNamespace(ok=False, ambiguous=True, message_id=None)

        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW,
                                               checkpoint=store.checkpoint, render=render, send=ambiguous))
        held = store.states[-1]
        original = copy.deepcopy(held)
        signature = held["partial"]["signature"]
        for kwargs in (
            {"article_id": "2", "page": 1, "signature": signature, "resolution": "delivered", "message_id": "101"},
            {"article_id": "1", "page": 2, "signature": signature, "resolution": "delivered", "message_id": "101"},
            {"article_id": "1", "page": 1, "signature": "b" * 64, "resolution": "delivered", "message_id": "101"},
            {"article_id": "1", "page": 1, "signature": signature, "resolution": "delivered", "message_id": None},
            {"article_id": "1", "page": 1, "signature": signature, "resolution": "absent", "message_id": "101"},
        ):
            with self.assertRaises(delivery.DeliveryHold):
                delivery.reconcile_inflight(held, "silverpalace", ROUTE, **kwargs)
        self.assertEqual(held, original)
        corrected = delivery.reconcile_inflight(held, "silverpalace", ROUTE, article_id="1", page=1,
                                                signature=signature, resolution="delivered", message_id="101")
        self.assertEqual(corrected["partial"]["messages"], ["101"])
        self.assertTrue(held["partial"]["inflight"])  # no silent state mutation
        self.assertTrue(asyncio.run(store.checkpoint(corrected)))

        async def confirmed(card):
            calls.append(card)
            return SimpleNamespace(ok=True, ambiguous=False, message_id="102")

        posted = asyncio.run(delivery.deliver_oldest(corrected, "silverpalace", ROUTE, as_of=NOW,
                                                     checkpoint=store.checkpoint, render=render, send=confirmed))
        self.assertEqual(posted["posted"]["1"]["messages"], ["101", "102"])
        self.assertEqual(len(calls), 2)  # initial ambiguous page and only the second page
        self.assertFalse(posted["pending"])

    def test_reconcile_absence_requires_explicit_resolution_and_preserves_page(self):
        state = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
        store = Storage()

        async def render(candidate):
            return [payload("1")]

        async def lost(card):
            raise TimeoutError("unknown")

        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW,
                                               checkpoint=store.checkpoint, render=render, send=lost))
        held = store.states[-1]
        fixed = delivery.reconcile_inflight(held, "silverpalace", ROUTE, article_id="1", page=1,
                                            signature=held["partial"]["signature"], resolution="absent")
        self.assertFalse(fixed["partial"]["inflight"])
        self.assertEqual(fixed["partial"]["messages"], [])
        self.assertTrue(held["partial"]["inflight"])

    def test_bounded_pages_resume_without_marking_incomplete_article_posted(self):
        state = delivery.ingest("silverpalace", ROUTE, None, [row("1"), row("2")])
        store = Storage()
        pages = [payload("1"), payload("1"), payload("1")]
        calls = []
        async def render(article):
            return pages
        async def send(page):
            calls.append(page)
            return SimpleNamespace(ok=True, message_id=str(100 + len(calls)), ambiguous=False)
        state = asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW,
                            checkpoint=store.checkpoint, render=render, send=send, max_pages=2))
        self.assertEqual(state["partial"]["messages"], ["101", "102"])
        self.assertFalse(state["partial"]["inflight"])
        self.assertEqual(state["posted"], {})
        state = asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW,
                            checkpoint=store.checkpoint, render=render, send=send, max_pages=2))
        self.assertEqual(state["posted"]["1"]["messages"], ["101", "102", "103"])
        self.assertEqual([r["id"] for r in state["pending"]], ["2"])

    def test_ambiguous_result_or_failed_checkpoint_never_reposts(self):
        initial = delivery.ingest("silverpalace", ROUTE, None, [row("1")])

        async def render(article):
            return [payload(article["id"])]

        calls = []

        async def ambiguous(page):
            calls.append(page)
            return SimpleNamespace(ok=True, message_id=None, ambiguous=True)

        store = Storage()
        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(delivery.deliver_oldest(initial, "silverpalace", ROUTE, as_of=NOW, checkpoint=store.checkpoint,
                                                render=render, send=ambiguous))
        self.assertEqual(len(calls), 1)
        saved = store.states[-1]
        self.assertTrue(saved["partial"]["inflight"])
        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(delivery.deliver_oldest(saved, "silverpalace", ROUTE, as_of=NOW, checkpoint=store.checkpoint,
                                                render=render, send=ambiguous))
        self.assertEqual(len(calls), 1)
        store = Storage(fail_at=3)  # intent checkpoint fails, before sending
        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(delivery.deliver_oldest(initial, "silverpalace", ROUTE, as_of=NOW, checkpoint=store.checkpoint,
                                                render=render, send=ambiguous))
        self.assertEqual(len(calls), 1)

    def test_partial_resume_holds_changed_content_and_finishes_original(self):
        state = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
        store = Storage(fail_at=5)  # confirmed page 1 persisted; page 2 intent fails
        pages = [payload("1"), payload("1")]

        async def render(article):
            return pages

        count = []
        async def send(page):
            count.append(page)
            return SimpleNamespace(ok=True, message_id=str(100 + len(count)), ambiguous=False)

        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW, checkpoint=store.checkpoint,
                                                render=render, send=send))
        saved = store.states[-1]
        self.assertEqual(saved["partial"]["messages"], ["101"])
        self.assertFalse(saved["partial"]["inflight"])
        async def changed(article):
            return [payload("2")]
        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(delivery.deliver_oldest(saved, "silverpalace", ROUTE, as_of=NOW, checkpoint=Storage().checkpoint,
                                                render=changed, send=send))
        clean = Storage()
        result = asyncio.run(delivery.deliver_oldest(saved, "silverpalace", ROUTE, as_of=NOW, checkpoint=clean.checkpoint,
                                                     render=render, send=send))
        self.assertEqual(result["posted"]["1"]["messages"], ["101", "102"])


def check_heading_moves_with_following_paragraph_without_losing_text():
    from gamexpress.cards import _keep_headings_with_following_text, news_payloads, text, validate_payload
    from gamexpress.config import Game
    from gamexpress.models import Item

    fragments = [text("Before\n\n**Important Notes**\n\n"), text("1. Only one work link.\n\n"), text("After")]
    joined = _keep_headings_with_following_text(fragments)
    assert "".join(x["content"] for x in joined) == "".join(x["content"] for x in fragments)
    assert joined[1]["content"] == "**Important Notes**\n\n1. Only one work link.\n\n"
    body = "x" * 3650 + "\n\n**Important Notes**\n\n1. Only one work link may be submitted. " + "word " * 45
    game = Game(key="nte", name="NTE", short="NTE", enabled=False, color=0)
    item = Item(source="nte", game="nte", id="1", url="https://example.com/a", title="Test", text="",
                published_ts=0, article_blocks=[{"kind": "text", "text": body}])
    pages = news_payloads(game, item, expand_full=True)
    assert len(pages) == 2 and all(not validate_payload(page) for page in pages)
    texts = ["\n".join(c.get("content", "") for box in page["components"] for c in box["components"])
             for page in pages]
    assert "**Important Notes**" not in texts[0]
    assert "**Important Notes**\n\n1. Only one work link" in texts[1]
    assert all("Excerpt —" not in part for part in texts)


class SharedRunGuardTests(unittest.TestCase):
    def test_candidate_render_defers_missing_content_media_but_holds_wrong_identity(self):
        for source in sorted(delivery.SOURCES):
            candidate = {"id": "1", "title": "Official", "ts": NOW - 1} if delivery.CANDIDATE_SOURCES[source].time_field == "ts" else row("1")
            if source == "nte":
                candidate["url"] = "https://nte.perfectworld.com/en/article/news/gamenews/20261127/1.html"
            module = delivery.CANDIDATE_SOURCES[source].module
            article = Item(source, source, "1", "https://example.invalid/article/1", "Official", "", NOW - 1,
                           article_blocks=[{"kind": "text", "text": "Original wording"}])
            with (self.subTest(source=source, failure="missing"),
                  patch.object(module, "news_article", new_callable=AsyncMock, return_value=None),
                  self.assertRaises(SourceUnavailable)):
                asyncio.run(delivery.render_candidate(None, load_settings({}), source, candidate))
            with (self.subTest(source=source, failure="media"),
                  patch.object(module, "news_article", new_callable=AsyncMock, return_value=article),
                  patch("gamexpress.media.news_media_available", new_callable=AsyncMock, return_value=False),
                  self.assertRaises(SourceUnavailable)):
                asyncio.run(delivery.render_candidate(None, load_settings({}), source, candidate))
            article.id = "2"
            with (self.subTest(source=source, failure="wrong-id"),
                  patch.object(module, "news_article", new_callable=AsyncMock, return_value=article),
                  self.assertRaises(delivery.DeliveryHold)):
                asyncio.run(delivery.render_candidate(None, load_settings({}), source, candidate))

    def test_every_candidate_source_outage_and_safe_deferral_retries_but_uncertainty_holds(self):
        from gamexpress import runner as monitor

        safe_modes = {"none", "empty", "malformed", "duplicate", "timeout", "detail", "budget", "future"}
        def exercise(source, mode):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "state.json"
                settings = load_settings({"STATE_PATH": str(path), "ENABLED_FEATURES": "news",
                                          "NEWS_GAMES": source, "NEWS_CANDIDATES_BACKFILL": "1",
                                          f"DISCORD_WEBHOOK_NEWS_{source.upper()}": HOOK})
                route = delivery.destination(settings, source)[1]
                def listing(cid):
                    value = {"id": cid, "title": "Official " + cid}
                    if source in {"endfield", "burnnorblaze"}:
                        value["ts"] = NOW - 1
                    else:
                        value["date"] = "2026-11-27"
                    if source == "nte":
                        value["url"] = f"https://nte.perfectworld.com/en/article/news/gamenews/20261127/{cid}.html"
                    if mode == "future":
                        if "ts" in value:
                            value["ts"] = NOW + 1
                        else:
                            value["date"] = "2026-11-29"
                    return value
                record = empty_record(source, route)
                if mode == "inflight":
                    record["pending"] = [listing("1")]
                    record["partial"] = {"id": "1", "signature": "a" * 64, "pages": 1,
                                         "messages": [], "inflight": True}
                original = copy.deepcopy(record)
                stored = prepare_shared_state('{"schema":1,"codes":{}}',
                                              json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
                path.write_text(json.dumps(stored))
                class Ledger:
                    def __init__(self):
                        self.data = {"candidate_news": {source: record}}
                        self.poisoned = False
                        self.writes = 0
                    async def open(self): return True
                    async def close(self): pass
                    async def checkpoint(self, key, snapshot):
                        self.writes += 1
                        if mode == "bad-checkpoint":
                            self.poisoned = True
                            return False
                        self.data["candidate_news"][key] = copy.deepcopy(snapshot)
                        return True
                    async def reserve_ack(self, *args): return True
                ledger, sends = Ledger(), []
                first_tick = True
                async def ordinary(ctx):
                    if first_tick and mode == "budget":
                        ctx.candidate_deadline = 0
                async def discover(*args):
                    if not first_tick:
                        return [listing("1")]
                    if mode == "none":
                            return None
                    if mode == "empty":
                            return []
                    if mode == "malformed":
                            return [{"id": "1"}]
                    if mode == "duplicate":
                            return [listing("1"), listing("1")]
                    if mode == "timeout":
                            raise TimeoutError("source timed out")
                    if mode == "unknown":
                            raise RuntimeError("unexpected defect")
                    if mode == "capacity":
                            return [listing("1"), listing("2")]
                    return [listing("1")]
                async def render(*args):
                    if first_tick and mode == "detail":
                        raise SourceUnavailable("detail unavailable")
                    return [payload("1")], {}
                async def send(session, config, key, page):
                    assert key == source and page == payload("1")
                    assert ledger.data["candidate_news"][key]["partial"]["inflight"]
                    sends.append(page)
                    return SimpleNamespace(ok=True, ambiguous=False, message_id="101")
                async def no_sleep(*args): pass
                with (patch("gamexpress.candidate_news_checkpoint.verify_monitor_run"),
                      patch.object(monitor, "run_news", ordinary), patch.object(runner, "ROOT", Path(tmp)),
                      patch.object(runner, "authoritative_branch", return_value="test"),
                      patch.object(runner, "ledger_for_checkout", return_value=ledger),
                      patch.object(delivery, "discover", side_effect=discover) as discovery,
                      patch.object(delivery, "render_candidate_animated", side_effect=render),
                      patch.object(delivery, "send_candidate_once", side_effect=send),
                      patch.object(delivery, "MAX_IDS", 1 if mode == "capacity" else 10000),
                      patch.object(runner.asyncio, "sleep", no_sleep),
                      patch.object(monitor.time, "time", return_value=NOW),
                      contextlib.redirect_stdout(io.StringIO())):
                    ctx = asyncio.run(monitor.run_once(settings, games_all={}, overrides={}, session=object()))
                    if mode == "future" and delivery.CANDIDATE_SOURCES[source].public_listing_publication:
                        assert not ctx.errors and not ctx.warnings
                        assert len(sends) == 1 and discovery.call_count == 1
                        assert ledger.data["candidate_news"][source]["posted"]["1"]["messages"] == ["101"]
                        replay = asyncio.run(monitor.run_once(settings, games_all={}, overrides={}, session=object()))
                        assert not replay.errors and not replay.warnings and len(sends) == 1
                        return
                    assert bool(ctx.errors) == (mode not in safe_modes)
                    assert len(ctx.warnings) == 1 and not sends
                    assert isinstance(ctx.warnings[0], RetryableWarning) == (mode in safe_modes)
                    assert discovery.call_count == (0 if mode in {"budget", "inflight"} else 1)
                    if mode not in {"detail", "bad-checkpoint", "future"}:
                        assert ledger.writes == 0 and ledger.data["candidate_news"][source] == original
                    if mode == "future":
                        assert ledger.writes == 1
                        assert ledger.data["candidate_news"][source]["pending"] == [listing("1")]
                        assert ledger.data["candidate_news"][source]["partial"] is None
                    if mode in safe_modes:
                        first_tick = False
                        with patch.object(monitor.time, "time", return_value=NOW + 86400):
                            again = asyncio.run(monitor.run_once(settings, games_all={}, overrides={}, session=object()))
                        assert not again.errors and not again.warnings
                        assert len(sends) == 1
                        completed = ledger.data["candidate_news"][source]
                        assert completed["posted"]["1"]["messages"] == ["101"]
                        assert completed["partial"] is None and completed["pending"] == []
                        replay = asyncio.run(monitor.run_once(settings, games_all={}, overrides={}, session=object()))
                        assert not replay.errors and len(sends) == 1

        for source in sorted(delivery.SOURCES):
            for mode in sorted(safe_modes | {"inflight", "capacity", "unknown", "bad-checkpoint"}):
                with self.subTest(source=source, mode=mode):
                    exercise(source, mode)

    def test_code_discovery_deferral_publishes_healthy_codes_without_stranding_shared_hold(self):
        """Actual code decisions + begin/run/publish, using disposable Git remotes."""
        from dataclasses import replace

        from gamexpress import runner as monitor
        from gamexpress.config import load_games
        from gamexpress.models import CodeHit

        games = {k: v for k, v in load_games().items() if k in {"ananta", "starrail"}}
        source_lists = (["reddit:AnantaOfficial", "x"], ["x"], [],
                        ["seria:ananta", "x"], ["seria:ananta", "x"])
        for failure in ("none", "unknown-warning", "unconfirmed-post"):
            mixed = failure != "none"
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root, remote = base / "root", base / "remote.git"
                root.mkdir()
                def git(where, *args):
                    return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
                git(base, "init", "--bare", str(remote))
                git(root, "init", "-b", "test")
                git(root, "config", "user.name", "Test")
                git(root, "config", "user.email", "test@example.invalid")
                (root / "state").mkdir()
                original = prepare_shared_state('{"schema":1,"codes":{}}',
                                               json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
                original["bootstrapped"] = {"codes:ananta": NOW - 3600, "codes:starrail": NOW - 3600}
                original["codes"] = {"ananta": {"KNOWNCODE": {"status": "posted", "message_id": "keep"}},
                                     "starrail": {}}
                (root / "state/state.json").write_text(json.dumps(original))
                git(root, "add", "state")
                git(root, "commit", "-m", "initial")
                git(root, "remote", "add", "origin", str(remote))
                git(root, "push", "origin", "HEAD:refs/heads/test")
                def settings_for(checkout):
                    return load_settings({"STATE_PATH": str(checkout / "state/state.json"),
                                          "ENABLED_FEATURES": "codes", "REDDIT_ENABLED": "0",
                                          "NEWS_ENABLED": "0", "MAINTENANCE_ENABLED": "0",
                                          "DISCORD_WEBHOOK_CODES_ANANTA": HOOK,
                                          "DISCORD_WEBHOOK_CODES_STARRAIL": HOOK})
                class Response:
                    status = 200
                    async def __aenter__(self): return self
                    async def __aexit__(self, *args): return None
                    async def text(self): return '{"id":"123456789"}'
                class Session:
                    def __init__(self): self.requests = []
                    def request(self, method, url, **kwargs):
                        assert method == "POST" and url.startswith(HOOK) and "wait=true" in url
                        self.requests.append(kwargs["json"])
                        return Response()
                session = Session()
                fetched = []
                source_status = SimpleNamespace(recovered=False)
                async def source(spec, fetched=fetched, source_status=source_status):
                    fetched.append(spec)
                    if spec == "reddit:AnantaOfficial" or (spec == "seria:ananta" and not source_status.recovered):
                        return None
                    if spec == "hoyolab:6":
                        return [CodeHit("NEWCODE77", "hoyolab", "300 Stellar Jade", verified=True)]
                    return []
                real_codes = monitor.codeposter.run
                async def codes(ctx, real_codes=real_codes, failure=failure):
                    await real_codes(ctx)
                    if failure == "unknown-warning":
                        ctx.warnings.append(str(ctx.warnings[0]))  # same prose, unsafe unknown type
                    elif failure == "unconfirmed-post":
                        ctx.webhook.unconfirmed_post = True
                for tick in range(1 if mixed else len(source_lists)):
                    tick_games = {**games, "ananta": replace(games["ananta"], codes={"sources": source_lists[tick]})}
                    fetched.clear()
                    source_status.recovered = tick == 4
                    checkout = root
                    if tick:
                        checkout = base / f"next-run-{tick}"
                        git(base, "clone", "-b", "test", str(remote), str(checkout))
                    settings = settings_for(checkout)
                    with (patch.object(runner, "authoritative_branch", return_value="test"),
                          patch.dict(os.environ, {"GITHUB_RUN_ID": str(900 + tick), "GITHUB_RUN_ATTEMPT": "1"}),
                          patch("gamexpress.config.ROOT", checkout),
                          patch.object(monitor.time, "time", return_value=NOW + tick * 60),
                          patch.object(monitor, "XClient", return_value=SimpleNamespace(reachable=set(), avatars={})),
                          patch.object(monitor, "CodeSources", return_value=SimpleNamespace(fetch=source)),
                          patch.object(monitor, "gather_versions", new_callable=AsyncMock),
                          patch.object(monitor, "gather_items", new_callable=AsyncMock),
                          patch.object(monitor, "gather_program_media", new_callable=AsyncMock),
                          patch.object(monitor, "gather_estimates", new_callable=AsyncMock),
                          patch.object(monitor, "gather_banners", new_callable=AsyncMock),
                          patch.object(monitor.codeposter, "run", side_effect=codes),
                          contextlib.redirect_stdout(io.StringIO())):
                        asyncio.run(checkpoint_module.begin_monitor_run(checkout, settings))
                        ctx = asyncio.run(monitor.run_once(settings, games_all=tick_games, overrides={}, session=session))
                        assert bool(ctx.errors) == mixed, (ctx.errors, ctx.warnings, ctx.webhook.unconfirmed_post)
                        if tick in (0, 1, 3):
                            assert isinstance(ctx.warnings[0], RetryableWarning)
                        else:
                            assert not ctx.warnings
                        assert ctx.webhook.unconfirmed_post == (failure == "unconfirmed-post")
                        expected = {spec for game in tick_games.values() for spec in game.codes["sources"] if spec != "x"}
                        assert set(fetched) == expected and len(fetched) == len(expected)
                        assert asyncio.run(publish_monitor_state(checkout, settings, run_succeeded=not ctx.errors)) == (
                            "held" if mixed else "pushed")
                    saved = json.loads(git(base, "--git-dir", str(remote), "show", "test:state/state.json"))
                    assert saved["codes"]["ananta"] == original["codes"]["ananta"]
                    assert saved["codes"]["starrail"]["NEWCODE77"]["message_id"] == "123456789"
                    assert saved["codes"]["starrail"]["NEWCODE77"]["status"] == "posted"
                    assert saved["candidate_news"] == original["candidate_news"]
                    assert ("candidate_news_monitor_hold" in saved) == mixed
                    assert not (checkout / "state/candidate_news.json").exists()
                    assert len(session.requests) == 1 and "NEWCODE77" in json.dumps(session.requests[0])

    def test_read_only_discovery_outage_publishes_healthy_delivery_and_retries(self):
        """Actual news + run guard/publisher against a local bare Git remote."""
        from gamexpress import runner as monitor
        from gamexpress.config import load_games

        games = {k: v for k, v in load_games().items() if k in {"genshin", "zzz", "starrail", "wuwa", "hna"}}
        for mode in ("unavailable", "invalid", "mixed", "exception"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root, remote = base / "root", base / "remote.git"
                root.mkdir()
                def git(where, *args):
                    return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
                git(base, "init", "--bare", str(remote))
                git(root, "init", "-b", "test")
                git(root, "config", "user.name", "Test")
                git(root, "config", "user.email", "test@example.invalid")
                (root / "state").mkdir()
                original = prepare_shared_state('{"schema":1,"codes":{}}',
                                                json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
                # GI has a baseline; ZZZ has never successfully bootstrapped.
                original["news"] = {k: {"floor": NOW - 3600, "records": {}}
                                    for k in ("genshin", "starrail")}
                (root / "state/state.json").write_text(json.dumps(original), encoding="utf-8")
                git(root, "add", "state")
                git(root, "commit", "-m", "initial")
                git(root, "remote", "add", "origin", str(remote))
                git(root, "push", "origin", "HEAD:refs/heads/test")
                def settings_for(checkout):
                    return load_settings({"STATE_PATH": str(checkout / "state/state.json"),
                                          "ENABLED_FEATURES": "news", "NEWS_GAMES": ",".join(games),
                                          **{f"DISCORD_WEBHOOK_NEWS_{k.upper()}": HOOK for k in games}})
                settings = settings_for(root)
                class Response:
                    status = 200
                    async def __aenter__(self): return self
                    async def __aexit__(self, *args): return None
                    async def text(self): return '{"id":"123456789"}'
                class Session:
                    def __init__(self): self.requests = []
                    def request(self, method, url, **kwargs):
                        assert method == "POST"  # no unmocked discovery/media requests
                        self.requests.append((url, kwargs["json"]))
                        return Response()
                session = Session()
                article = Item("hoyolab", "starrail", "100", "https://www.hoyolab.com/article/100",
                               "Healthy source article", "", NOW - 10,
                               article_blocks=[{"kind": "text", "text": "Original source wording."}])
                async def discover(fetcher, game, since, *, _mode=mode):
                    if game.key == "starrail":
                        return [{"id": "100", "ts": NOW - 10}]
                    if _mode == "invalid":
                        raise ValueError("malformed upstream listing")
                    return None
                real_news = monitor.run_news
                async def news(ctx, *, _news=real_news, _mode=mode):
                    await _news(ctx)
                    if _mode == "mixed":
                        # Identical prose is not permission to dismiss an untyped warning.
                        ctx.warnings.append(str(ctx.warnings[0]))
                    if _mode == "exception":
                        raise RuntimeError("unexpected feature failure")
                summary = io.StringIO()
                with (patch.object(runner, "authoritative_branch", return_value="test"),
                      patch.dict(os.environ, {"GITHUB_RUN_ID": "888", "GITHUB_RUN_ATTEMPT": "1"}),
                      patch("gamexpress.config.ROOT", root), patch.object(monitor.time, "time", return_value=NOW),
                      patch.object(monitor.hoyolab, "discover_news", side_effect=discover) as discovery,
                      patch.object(monitor.kuro, "discover_news", side_effect=discover) as kuro_discovery,
                      patch.object(monitor.hoyolab, "news_article", new_callable=AsyncMock, return_value=article),
                      patch.object(monitor, "run_news", news), contextlib.redirect_stdout(summary)):
                    asyncio.run(checkpoint_module.begin_monitor_run(root, settings))
                    context = asyncio.run(monitor.run_once(settings, games_all=games, overrides={}, session=session))
                    assert discovery.call_count == 4 and kuro_discovery.call_count == 1
                    safe = mode in ("unavailable", "invalid")
                    assert bool(context.errors) is not safe
                    assert not context.webhook.unconfirmed_post
                    assert len(context.warnings) == (5 if mode == "mixed" else 4)
                    assert all(isinstance(w, monitor.RetryableWarning) for w in context.warnings[:4])
                    assert asyncio.run(publish_monitor_state(root, settings, run_succeeded=safe)) == ("pushed" if safe else "held")
                assert "::warning::GI news:" in summary.getvalue()
                assert "::warning::ZZZ news:" in summary.getvalue()
                assert len(session.requests) == 1
                url, sent = session.requests[0]
                assert url.startswith(HOOK) and "wait=true" in url
                content = json.dumps(sent)
                assert "Original source wording." in content and article.url in content
                saved = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
                assert saved["news"]["genshin"] == original["news"]["genshin"]
                assert "zzz" not in saved["news"]
                assert saved["news"]["starrail"]["records"]["100"]["messages"] == ["123456789"]
                assert saved["news"]["starrail"]["records"]["100"]["status"] == "posted"
                assert saved["candidate_news"] == original["candidate_news"]
                assert ("candidate_news_monitor_hold" not in saved) is safe
                fresh = base / "next-run"
                git(base, "clone", "-b", "test", str(remote), str(fresh))
                fresh_settings = settings_for(fresh)
                async def recovered(fetcher, game, since):
                    return [{"id": "100", "ts": NOW - 10}] if game.key == "starrail" else []
                with (patch.object(runner, "authoritative_branch", return_value="test"),
                      patch.dict(os.environ, {"GITHUB_RUN_ID": "889", "GITHUB_RUN_ATTEMPT": "1"}),
                      patch("gamexpress.config.ROOT", fresh), patch.object(monitor.time, "time", return_value=NOW + 60),
                      patch.object(monitor.hoyolab, "discover_news", side_effect=recovered),
                      patch.object(monitor.kuro, "discover_news", side_effect=recovered),
                      contextlib.redirect_stdout(io.StringIO())):
                    if safe:
                        asyncio.run(checkpoint_module.begin_monitor_run(fresh, fresh_settings))
                        again = asyncio.run(monitor.run_once(fresh_settings, games_all=games, overrides={}, session=session))
                        assert not again.errors and not again.warnings
                        assert asyncio.run(publish_monitor_state(fresh, fresh_settings, run_succeeded=True)) == "pushed"
                        latest = json.loads(git(fresh, "--git-dir", str(remote), "show", "test:state/state.json"))
                        assert latest["news"]["genshin"]["floor"] == NOW - 3600
                        assert latest["news"]["zzz"]["floor"] == NOW + 60  # first healthy scan silently seeds
                        assert latest["news"]["starrail"]["records"]["100"]["messages"] == ["123456789"]
                        assert "candidate_news_monitor_hold" not in latest
                    else:
                        with self.assertRaises(ValueError):
                            monitor_preflight(fresh, fresh_settings)
                assert len(session.requests) == 1  # healthy article never reposted

    def test_unrelated_diagnostic_uploads_do_not_break_shared_monitor(self):
        """Operator-owned changes ride along; runtime changes still hold."""
        runtime_owned = checkpoint_module._runtime_owned_path
        for path in (b"error 3.txt", b"shared state held/state.json",
                     b"more refining and polishing.txt", b"runtime.py",
                     b"shared state held/anything.py", b"brand new folder/notes.txt"):
            assert not runtime_owned(path)
        for path in (b"state/state.json", b"state/candidate_news.json", b"config/overrides.json",
                     b"gamexpress/test.txt", b".github/workflows/ci.yml", b"state/../state/state.json",
                     b"requirements.txt", b"ruff.toml"):
            assert runtime_owned(path)
        for method in ("open", "publish", "held_publish", "unsafe", "requirements", "wrong_branch", "untracked", "diverged", "staged", "unsafe_publish"):
            with self.subTest(method=method), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root, remote, other = base / "root", base / "remote.git", base / "other"
                root.mkdir()
                def git(where, *args):
                    return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
                git(base, "init", "--bare", str(remote))
                git(root, "init", "-b", "test")
                git(root, "config", "user.name", "Test")
                git(root, "config", "user.email", "test@example.invalid")
                (root / "state").mkdir()
                (root / "config").mkdir()
                original = prepare_shared_state('{"schema":1,"codes":{}}',
                                                json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
                if method == "held_publish":
                    original["candidate_news_monitor_hold"] = "123:1"
                state = root / "state/state.json"
                state.write_text(json.dumps(original), encoding="utf-8")
                (root / "config/program_announcements.json").write_text("{}\n")
                git(root, "add", "state", "config")
                git(root, "commit", "-m", "initial")
                git(root, "remote", "add", "origin", str(remote))
                git(root, "push", "origin", "HEAD:refs/heads/test")
                git(base, "clone", "-b", "test", str(remote), str(other))
                git(other, "config", "user.name", "Test")
                git(other, "config", "user.email", "test@example.invalid")
                (other / "error 3.txt").write_text("diagnostic\n")
                (other / "more refining and polishing.txt").write_text("operator notes\n")
                (other / "shared state held").mkdir()
                (other / "shared state held/state.json").write_text("evidence\n")
                if method in ("unsafe", "unsafe_publish"):
                    (other / "config/overrides.json").write_text("{}")
                if method == "requirements":
                    (other / "requirements.txt").write_text("changed runtime dependency")
                git(other, "add", ".")
                git(other, "commit", "-m", "upload evidence")
                git(other, "push", "origin", "HEAD:refs/heads/test")
                if method == "wrong_branch":
                    git(root, "checkout", "-b", "wrong")
                if method == "untracked":
                    (root / "error 3.txt").write_text("untracked evidence")
                if method == "staged":
                    (root / "staged.txt").write_text("staged")
                    git(root, "add", "staged.txt")
                if method == "diverged":
                    (root / "other.txt").write_text("local commit")
                    git(root, "add", "other.txt")
                    git(root, "commit", "-m", "diverged")
                prior_head = git(root, "rev-parse", "HEAD")
                local = copy.deepcopy(original)
                local["codes"]["local"] = {"status": "posted"}
                state.write_text(json.dumps(local), encoding="utf-8")
                if method == "unsafe_publish":
                    publisher = ExperimentalSharedPublisher(root, "test")
                    assert not asyncio.run(publisher.publish())
                    remote_state = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
                    assert remote_state["codes"] == original["codes"]
                    assert git(root, "rev-parse", "HEAD") == prior_head
                elif method in ("publish", "held_publish"):
                    if method == "held_publish":
                        unauthorized = ExperimentalSharedPublisher(root, "test")
                        assert not asyncio.run(unauthorized.publish())
                        before = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
                        assert before["candidate_news_monitor_hold"] == "123:1"
                        assert before["codes"] == original["codes"]
                    publisher = ExperimentalSharedPublisher(root, "test", expected_run="123:1" if method == "held_publish" else None)
                    assert asyncio.run(publisher.publish())
                    remote_state = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
                    assert remote_state["codes"] == local["codes"]
                    if method == "held_publish":
                        assert remote_state["candidate_news_monitor_hold"] == "123:1"
                    assert git(root, "--git-dir", str(remote), "show", "test:error 3.txt") == b"diagnostic\n"
                else:
                    ledger = ExperimentalSharedGitLedger(root, "test")
                    opened = asyncio.run(ledger.open())
                    assert opened == (method == "open")
                    if method != "open":
                        assert git(root, "rev-parse", "HEAD") == prior_head
                    if method == "untracked":
                        assert (root / "error 3.txt").read_text() == "untracked evidence"
                    assert json.loads(state.read_text()) == local
                    asyncio.run(ledger.close())

    def test_owner_uploads_mid_run_never_poison_checkpoint_publish_or_begin(self):
        """The 3 Dec production failure, reproduced: the repository owner pushes
        their own files while a live run is open. Foreign commits must
        fast-forward under the checkpoint, the publish, and the next begin; a
        runtime-owned remote change must still fail closed."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote, other = base / "root", base / "remote.git", base / "other"
            root.mkdir()
            def git(where, *args):
                return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
            git(base, "init", "--bare", str(remote))
            git(root, "init", "-b", "test")
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            ledger = initialized_ledger(INITIAL_ROUTES)
            shared = _pack_shared_state(prepare_shared_state('{"schema":1,"codes":{}}',
                                                             json.dumps(ledger), INITIAL_ROUTES))
            (root / "state/state.json").write_text(json.dumps(shared), encoding="utf-8")
            git(root, "add", "state")
            git(root, "commit", "-m", "seed")
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "HEAD:refs/heads/test")
            git(base, "clone", "-b", "test", str(remote), str(other))
            git(other, "config", "user.name", "Test")
            git(other, "config", "user.email", "test@example.invalid")
            source, route = "silverpalace", INITIAL_ROUTES["silverpalace"]
            writer = ExperimentalSharedGitLedger(root, "test")
            self.assertTrue(asyncio.run(writer.open()))
            # The owner pushes their own files while the run is open.
            (other / "more refining and polishing.txt").write_text("operator notes\n")
            (other / "shared state held").mkdir()
            (other / "shared state held/state.json").write_text("evidence\n")
            git(other, "add", ".")
            git(other, "commit", "-m", "owner upload")
            git(other, "push", "origin", "HEAD:refs/heads/test")
            # The open checkpoint still delivers and pushes atop the foreign commit.
            queue = delivery.ingest(source, route, writer.data["candidate_news"][source],
                                    [row("901")], max_ids=writer.max_ids)
            sends = []
            async def checkpoint(snapshot):
                return await writer.checkpoint(source, snapshot)
            async def render(article):
                return [payload(article["id"])]
            async def send(page):
                sends.append(page)
                return SimpleNamespace(ok=True, message_id=str(len(sends)), ambiguous=False)
            result = asyncio.run(delivery.deliver_oldest(queue, source, route, as_of=NOW,
                checkpoint=checkpoint, render=render, send=send, max_ids=writer.max_ids))
            self.assertEqual(len(sends), 1)
            self.assertEqual(result["posted"]["901"]["messages"], ["1"])
            asyncio.run(writer.close())
            # The publish rides atop the foreign commit as well.
            monitor = State.load(root / "state/state.json")
            monitor.data["codes"]["mid"] = {"status": "posted"}
            self.assertTrue(monitor.save())
            publisher = ExperimentalSharedPublisher(root, "test")
            self.assertTrue(asyncio.run(publisher.publish()))
            git(root, "checkout", "--", "state/state.json")
            git(root, "pull", "--ff-only", "origin", "test")
            remote_state = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
            self.assertEqual(remote_state["codes"]["mid"], {"status": "posted"})
            # The next begin also fast-forwards over fresh owner uploads.
            git(other, "pull", "--ff-only", "origin", "test")
            (other / "another operator upload.txt").write_text("notes\n")
            git(other, "add", ".")
            git(other, "commit", "-m", "owner upload 2")
            git(other, "push", "origin", "HEAD:refs/heads/test")
            guard = checkpoint_module.ExperimentalSharedRunGuard(root, "test")
            self.assertTrue(asyncio.run(guard.begin("555:1")))
            remote_state = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
            self.assertEqual(remote_state["candidate_news_monitor_hold"], "555:1")
            # A runtime-owned remote change is still another writer: fail closed.
            git(other, "pull", "--ff-only", "origin", "test")
            (other / "requirements.txt").write_text("changed runtime dependency\n")
            git(other, "add", "requirements.txt")
            git(other, "commit", "-m", "runtime change")
            git(other, "push", "origin", "HEAD:refs/heads/test")
            writer2 = ExperimentalSharedGitLedger(root, "test")
            self.assertFalse(asyncio.run(writer2.open()))
            asyncio.run(writer2.close())

    def _no_send_api_fixture(self):
        workflow = (ROOT / ".github/workflows/game_express.yml").read_text()
        skipped = [
            "LIVE · monitor run", "LIVE · persist state and report repository outcome",
            "DRY RUN · build what the live run would post (nothing is posted or saved)",
            "TEST · webhooks — is every secret there and pointing at the right channel?",
            "TEST · codes — the REAL codes on the live sources, to each game's codes channel",
            "TEST · codes for games that are not live yet (example codes — nothing real to fetch)",
            "TEST · schedule — the REAL announcement card (link, key art, livestream + maintenance times, banners)",
        ]
        run = {"id": 123, "run_attempt": 1, "status": "completed", "conclusion": "failure",
               "event": "workflow_dispatch", "path": ".github/workflows/game_express.yml",
               "head_branch": "main", "head_sha": "1" * 40, "repository": {"full_name": "fixture/prod"}}
        steps = [{"name": name, "status": "completed", "conclusion": "skipped"} for name in skipped]
        steps += [{"name": "Guard shared live run before posting", "status": "completed", "conclusion": "failure"},
                  {"name": "Check live state storage", "status": "completed", "conclusion": "success"}]
        return {
            "run": run,
            "workflow": {"encoding": "base64", "content": base64.b64encode(workflow.encode()).decode()},
            "jobs": {"total_count": 1, "jobs": [{"name": "monitor", "run_id": 123, "run_attempt": 1, "head_sha": "1" * 40, "status": "completed",
                                                   "conclusion": "failure", "steps": steps}]},
        }

    def test_no_send_http_boundary_is_bounded_and_does_not_forward_credentials(self):
        from gamexpress import shared_run_recovery as protocol

        self.assertIsNone(protocol._NoRedirect().redirect_request(None, None, 302, "redirect", {}, "https://elsewhere.invalid"))
        for body, valid in ((b'{"safe":true}', True), (b'{"id":1,"id":2}', False), (b"x" * (1024 * 1024 + 1), False)):
            with self.subTest(valid=valid, size=len(body)), patch.object(protocol, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(body)
                if valid:
                    self.assertEqual(protocol._read_json("repos/fixture/prod/actions/runs/123", "fake-secret"), {"safe": True})
                else:
                    with self.assertRaises(ValueError):
                        protocol._read_json("repos/fixture/prod/actions/runs/123", "fake-secret")
                request = opener.return_value.open.call_args.args[0]
                self.assertEqual(request.full_url, "https://api.github.com/repos/fixture/prod/actions/runs/123")
                self.assertEqual(request.get_header("Authorization"), "Bearer fake-secret")
                self.assertEqual(opener.return_value.open.call_args.kwargs, {"timeout": 8})
                opener.return_value.open.assert_called_once()

    def test_no_send_proof_requires_exact_terminal_attempt_workflow_and_all_send_steps(self):
        from gamexpress import shared_run_recovery as protocol

        def run_case(case):
            data = self._no_send_api_fixture()
            job = data["jobs"]["jobs"][0]
            run = data["run"]
            if case == "running":
                run["status"] = "in_progress"
            elif case == "success":
                run["conclusion"] = "success"
            elif case == "wrong-run":
                run["id"] = 124
            elif case == "wrong-attempt":
                run["run_attempt"] = 2
            elif case == "wrong-repo":
                run["repository"]["full_name"] = "fixture/other"
            elif case == "pr-event":
                run["event"] = "pull_request"
            elif case == "wrong-branch":
                run["head_branch"] = "other"
            elif case == "wrong-path":
                run["path"] = ".github/workflows/private_delivery.yml"
            elif case == "bad-sha":
                run["head_sha"] = "../main"
            elif case == "unknown-protocol":
                data["workflow"]["content"] = base64.b64encode(b"unreviewed workflow").decode()
            elif case in ("previous-protocol", "retirement-predecessor"):
                capture = json.loads((ROOT / "tests/fixtures/workflows/monitor_protocol98da.json").read_text())
                prior = zlib.decompress(base64.b64decode(capture["workflow"])).decode()
                if case == "previous-protocol":
                    prior = prior.replace("        env:\n          ACTIONS_READ_TOKEN: ${{ github.token }}\n        run: python -m gamexpress.candidate_news_checkpoint begin",
                                          "        run: python -m gamexpress.candidate_news_checkpoint begin")
                    prior = prior.replace("  actions: read\n", "").replace("          ACTIONS_READ_TOKEN: ${{ github.token }}\n", "")
                    expected = "925dad1bce137aaf943dbb66b3483659b6bd7d1f7b917d425bffc20f0d389774"
                else:
                    expected = "98da612cc399550f7665b901538cc5f37d60c80814ff7be6a3fedca6902a6c55"
                self.assertEqual(recovery._shared_monitor_protocol(prior), expected)
                data["workflow"]["content"] = base64.b64encode(prior.encode()).decode()
            elif case == "boolean-count":
                data["jobs"]["total_count"] = True
            elif case == "bad-base64":
                data["workflow"]["content"] = "!!!!"
            elif case == "multiple-jobs":
                data["jobs"]["jobs"].append(copy.deepcopy(job))
                data["jobs"]["total_count"] = 2
            elif case == "incomplete-jobs":
                data["jobs"]["total_count"] = 2
            elif case == "wrong-job-run":
                job["run_id"] = 124
            elif case == "wrong-job-attempt":
                job["run_attempt"] = 2
            elif case == "wrong-job-sha":
                job["head_sha"] = "2" * 40
            elif case == "active-job":
                job["status"] = "in_progress"
            elif case == "missing-step":
                job["steps"].pop(0)
            elif case == "duplicate-step":
                job["steps"].append(copy.deepcopy(job["steps"][0]))
            elif case == "live-started":
                job["steps"][0]["conclusion"] = "failure"
            elif case == "test-sent":
                job["steps"][3]["conclusion"] = "success"
            elif case == "dryrun-started":
                job["steps"][2]["conclusion"] = "success"
            elif case == "incomplete-step":
                job["steps"][0]["status"] = "in_progress"
            elif case == "preflight-failed":
                job["steps"][-1]["conclusion"] = "failure"
            elif case == "guard-skipped":
                job["steps"][-2]["conclusion"] = "skipped"
            elif case in ("cancelled", "timed_out"):
                run["conclusion"] = job["conclusion"] = case
                job["steps"][-2]["conclusion"] = case
            elif case == "guard-completed":
                job["steps"][-2]["conclusion"] = "success"
            calls = []
            def read(path, token):
                calls.append(path)
                self.assertEqual(token, "secret-must-not-log")
                self.assertTrue(path.startswith("repos/fixture/prod/"))
                if case == "api-unavailable":
                    raise OSError("secret-must-not-log")
                key = "workflow" if "/contents/" in path else "jobs" if "/jobs?" in path else "run"
                return copy.deepcopy(data[key])
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                proof = protocol.prove_no_send("fixture/prod", "main", "123:1", "a" * 40,
                                              "" if case == "no-credential" else "secret-must-not-log", read_json=read)
            safe = case in ("valid", "cancelled", "timed_out", "guard-completed", "previous-protocol", "retirement-predecessor")
            self.assertEqual(proof is not None, safe)
            self.assertNotIn("secret-must-not-log", out.getvalue() + err.getvalue())
            self.assertLessEqual(len(calls), 3)
            if safe:
                self.assertEqual((proof.token, proof.expected_head, proof.branch), ("123:1", "a" * 40, "main"))
                self.assertEqual(len(calls), 3)
                self.assertEqual(calls[0], "repos/fixture/prod/actions/runs/123/attempts/1")
                self.assertEqual(calls[2], "repos/fixture/prod/actions/runs/123/attempts/1/jobs?per_page=100")
            if case == "no-credential":
                self.assertFalse(calls)
        for case in ("valid", "cancelled", "timed_out", "guard-completed", "previous-protocol", "retirement-predecessor", "boolean-count", "running", "success", "wrong-run",
                     "wrong-attempt", "wrong-repo", "pr-event", "wrong-branch", "wrong-path", "bad-sha",
                     "unknown-protocol", "bad-base64", "multiple-jobs", "incomplete-jobs", "wrong-job-run",
                     "wrong-job-attempt", "wrong-job-sha", "active-job", "missing-step", "duplicate-step", "live-started", "test-sent", "dryrun-started",
                     "incomplete-step", "preflight-failed", "guard-skipped", "api-unavailable", "no-credential"):
            with self.subTest(case=case):
                run_case(case)

    def test_automatic_no_send_recovery_preserves_all_state_and_refuses_competing_writers(self):
        for case in ("recover", "live-started", "api-unavailable", "dirty", "race", "no-hold", "lost-response", "inflight"):
            with self.subTest(case=case):
                self._check_automatic_no_send_recovery(case)

    def _check_automatic_no_send_recovery(self, case):
        from gamexpress import shared_run_recovery as protocol

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()
            def git(where, *args):
                return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
            git(base, "init", "--bare", str(remote))
            git(root, "init", "-b", "main")
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            initial = prepare_shared_state(json.dumps({"schema": 1, "codes": {"retired": {"receipt": "1"}},
                "schedule": {"future_game": {"message_id": "2"}}, "news": {"keep": "3"},
                "youtube": {"old_channel": {"receipt": "4"}}}),
                json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
            if case != "no-hold":
                initial["candidate_news_monitor_hold"] = "123:1"
            if case == "inflight":
                record = delivery.ingest("silverpalace", INITIAL_ROUTES["silverpalace"],
                    initial["candidate_news"]["silverpalace"], [row("901")])
                record["partial"] = {"id": "901", "signature": "a" * 64, "pages": 1, "messages": [], "inflight": True}
                initial["candidate_news"]["silverpalace"] = record
            path = root / "state/state.json"
            path.write_text(json.dumps(initial))
            git(root, "add", "state")
            git(root, "commit", "-m", "seed")
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "HEAD:refs/heads/main")
            before = git(root, "rev-parse", "HEAD")
            if case == "dirty":
                path.write_text("local work must survive")
            data = self._no_send_api_fixture()
            if case == "live-started":
                data["jobs"]["jobs"][0]["steps"][0]["conclusion"] = "failure"
            reads, pushes = [], []
            def read(endpoint, token):
                reads.append(endpoint)
                if case == "api-unavailable":
                    raise OSError("secret-must-not-log")
                return copy.deepcopy(data["workflow" if "/contents/" in endpoint else "jobs" if "/jobs?" in endpoint else "run"])
            original = checkpoint_module.ExperimentalSharedHoldRelease._git
            def boundary(writer, where, *args):
                if args[:3] == ("remote", "get-url", "origin"):
                    return subprocess.CompletedProcess(args, 0, b"https://github.com/fixture/prod.git\n", b"")
                if args[0] == "push":
                    pushes.append(args)
                    if case == "race":
                        other = base / "other"
                        git(base, "clone", "-b", "main", str(remote), str(other))
                        git(other, "config", "user.name", "Other")
                        git(other, "config", "user.email", "other@example.invalid")
                        updated = copy.deepcopy(initial)
                        updated["codes"]["raced"] = {"receipt": "new"}
                        (other / "state/state.json").write_text(json.dumps(updated))
                        git(other, "add", "state")
                        git(other, "commit", "-m", "concurrent ledger update")
                        git(other, "push", "origin", "HEAD:refs/heads/main")
                    result = original(writer, where, *args)
                    if case == "lost-response":
                        self.assertEqual(result.returncode, 0)
                        return subprocess.CompletedProcess(args, 1, b"", b"secret-must-not-log")
                    return result
                return original(writer, where, *args)
            settings = load_settings({"STATE_PATH": str(path)})
            with (patch.object(protocol, "_read_json", side_effect=read),
                  patch.object(checkpoint_module.ExperimentalSharedHoldRelease, "_git", boundary)):
                if case in ("recover", "lost-response"):
                    # Actual monitor preflight performs safe automatic recovery;
                    # no operator pause/attestation or Discord transport is involved.
                    with patch.object(runner, "authoritative_branch", return_value="main"), patch.dict(os.environ, {
                        "GITHUB_REPOSITORY": "fixture/prod", "ACTIONS_READ_TOKEN": "fake-credential",
                    }):
                        self.assertEqual(monitor_preflight(root, settings), "shared")
                else:
                    self.assertFalse(checkpoint_module.recover_abandoned_monitor(root, "main",
                        repository="fixture/prod", api_token="fake-credential"))
            after = json.loads(git(root, "--git-dir", str(remote), "show", "main:state/state.json"))
            expected = copy.deepcopy(initial)
            if case in ("recover", "lost-response"):
                del expected["candidate_news_monitor_hold"]
            if case == "race":
                expected["codes"]["raced"] = {"receipt": "new"}
            self.assertEqual(after, expected)
            self.assertEqual(len(pushes), 1 if case in ("recover", "lost-response", "race") else 0)
            if case in ("recover", "lost-response"):
                self.assertEqual(json.loads(path.read_text()), expected)
                self.assertTrue(runner._checkout_is_current(root, "main"))
                with patch.object(protocol, "_read_json", side_effect=AssertionError("healthy run must not read Actions")), \
                        patch.object(runner, "authoritative_branch", return_value="main"):
                    self.assertEqual(monitor_preflight(root, settings), "shared")
            elif case == "dirty":
                self.assertEqual(path.read_text(), "local work must survive")
            elif case != "lost-response":
                self.assertEqual(git(root, "rev-parse", "HEAD"), before)
            if case in ("no-hold", "inflight"):
                self.assertFalse(reads)


    def test_no_send_recovery_and_new_game_enrollment_sync_atomically_without_reset_or_dryrun_writes(self):
        for mode in ("no-send", "possibly-sent", "code-ref"):
            with self.subTest(mode=mode):
                self._check_recovery_sync_pipeline(mode)

    def _check_recovery_sync_pipeline(self, mode):
        import importlib.util

        from gamexpress import shared_run_recovery as protocol

        spec = importlib.util.spec_from_file_location("no_send_sync", ROOT / ".github/scripts/sync_prod.py")
        sync = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            seed, remote, src = base / "seed", base / "remote.git", base / "source"
            seed.mkdir()
            def git(where, *args):
                return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True, text=True).stdout.strip()
            git(base, "init", "--bare", str(remote))
            git(seed, "init", "-b", "main")
            git(seed, "config", "user.name", "Test")
            git(seed, "config", "user.email", "test@example.invalid")
            git(seed, "remote", "add", "origin", str(remote))
            initial = initialized_ledger(INITIAL_ROUTES) | {"candidate_news_storage": "shared-v1",
                "candidate_news_monitor_hold": "123:1", "codes": {"retired_game": {"receipt": "keep"}},
                "schedule": {"future_game": {"message_id": "keep"}}}
            initial["candidate_news"].pop("nte")
            initial["candidate_news"].pop("burnnorblaze")
            (seed / "state").mkdir()
            (seed / "state/state.json").write_text(json.dumps(initial))
            git(seed, "add", ".")
            git(seed, "commit", "-m", "old registry with abandoned hold")
            git(seed, "push", "origin", "main")
            before = git(seed, "rev-parse", "HEAD")
            (src / "gamexpress").mkdir(parents=True)
            (src / "gamexpress/reviewed.py").write_text("# reviewed lifecycle-aware runtime\n")
            data = self._no_send_api_fixture()
            data["run"]["repository"]["full_name"] = sync.DEFAULT_TARGET_REPOS[0]
            if mode == "possibly-sent":
                data["jobs"]["jobs"][0]["steps"][0]["conclusion"] = "failure"
            reads, releases, deployments = [], [], []
            def read(endpoint, token):
                reads.append(endpoint)
                return copy.deepcopy(data["workflow" if "/contents/" in endpoint else "jobs" if "/jobs?" in endpoint else "run"])
            original_git = sync._run_git
            def sync_git(args, **kwargs):
                args = list(args)
                if args[0] == "clone":
                    args[-2] = str(remote)  # network boundary only
                if args[0] == "push":
                    deployments.append(args)
                return original_git(args, **kwargs)
            original_release = checkpoint_module.ExperimentalSharedHoldRelease._git
            def release_git(writer, where, *args):
                if args[:3] == ("remote", "get-url", "origin"):
                    return subprocess.CompletedProcess(args, 0,
                        ("https://github.com/" + sync.DEFAULT_TARGET_REPOS[0] + ".git\n").encode(), b"")
                if args[0] == "push":
                    releases.append(args)
                return original_release(writer, where, *args)
            def lifecycle(clone, **kwargs):
                return sync.stage_candidate_lifecycle(clone, INITIAL_ROUTES, delivery.SOURCES)
            kwargs = {"src_root": src, "target_repo": sync.DEFAULT_TARGET_REPOS[0], "token": "fixture-unused",
                      "source_repo": sync.DEFAULT_SOURCE_REPO, "recover_abandoned": True, "source_sha": "1" * 40}
            with (patch.object(protocol, "_read_json", side_effect=read),
                  patch.object(checkpoint_module.ExperimentalSharedHoldRelease, "_git", release_git),
                  patch.object(sync, "_run_git", side_effect=sync_git),
                  patch.object(sync, "SHARED_MONITOR_WAIT_ATTEMPTS", 1),
                  patch.object(sync, "stage_reviewed_lifecycle", side_effect=lifecycle),
                  patch.dict(os.environ, {"GITHUB_REPOSITORY": sync.DEFAULT_SOURCE_REPO,
                                         "GITHUB_REF": "refs/heads/code" if mode == "code-ref" else "refs/heads/main"}),
                  contextlib.redirect_stdout(io.StringIO())):
                # A held dry-run must never recover, request privileged evidence or push.
                with self.assertRaisesRegex(RuntimeError, "No deployment was pushed"):
                    sync.sync_remote_repo(**kwargs, dry_run=True)
                self.assertFalse(reads or releases or deployments)
                if mode != "no-send":
                    with self.assertRaisesRegex(RuntimeError, "No deployment was pushed"):
                        sync.sync_remote_repo(**kwargs)
                else:
                    self.assertEqual(sync.sync_remote_repo(**kwargs)["status"], "synced")
                    self.assertEqual(sync.sync_remote_repo(**kwargs)["status"], "up-to-date")
            actual = json.loads(git(seed, "--git-dir", str(remote), "show", "main:state/state.json"))
            if mode != "no-send":
                if mode == "code-ref":
                    self.assertFalse(reads)
                self.assertEqual(actual, initial)
                self.assertEqual(git(seed, "--git-dir", str(remote), "rev-parse", "main"), before)
                self.assertFalse(releases or deployments)
            else:
                expected = copy.deepcopy(initial)
                del expected["candidate_news_monitor_hold"]
                # Recovery commit removes only the hold, then a separate atomic
                # deployment adds never-recorded sources beside their runtime.
                recovered = json.loads(git(seed, "--git-dir", str(remote), "show", "main^:state/state.json"))
                self.assertEqual(recovered, expected)
                for source in ("nte", "burnnorblaze"):
                    expected["candidate_news"][source] = empty_record(source, INITIAL_ROUTES[source])
                self.assertEqual(actual, expected)
                self.assertEqual(len(releases), 1)
                self.assertEqual(len(deployments), 1)
                paths = git(seed, "--git-dir", str(remote), "diff-tree", "--no-commit-id", "--name-only", "-r", "main").splitlines()
                self.assertEqual(paths, ["gamexpress/reviewed.py", "state/state.json"])
                self.assertEqual(len(reads), 3)  # subsequent healthy sync has no evidence overhead


    def test_guard_confirmation_retries_only_exact_owned_commit_without_repeating_push(self):
        """Real local remotes: recover pre-send ambiguity, never another writer's hold."""
        cases = {
            "healthy": True, "lost_response": True, "accepted_timeout": True,
            "first_read": True, "last_read": True, "read_exception": True, "ff_once": True,
            "reads_exhausted": False, "rejected_push": False, "advanced_remote": False,
            "dirty_checkout": False, "staged_checkout": False, "branch_changed": False,
            "cleanup": False, "existing_hold": False, "invalid_token": False,
            "ff_exhausted": False, "foreign_checkout": False, "cancelled": False,
        }
        for case, expected in cases.items():
            with self.subTest(case=case):
                self._check_guard_confirmation_case(case, expected)

    def _check_guard_confirmation_case(self, case, expected):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()
            def git(where, *args):
                return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
            git(base, "init", "--bare", str(remote))
            git(root, "init", "-b", "test")
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            initial = prepare_shared_state('{"schema":1,"codes":{}}',
                json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
            if case == "existing_hold":
                initial["candidate_news_monitor_hold"] = "122:1"
            (root / "state/state.json").write_text(json.dumps(initial))
            git(root, "add", "state")
            git(root, "commit", "-m", "initial")
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "HEAD:refs/heads/test")
            parent = git(root, "rev-parse", "HEAD")
            guard = checkpoint_module.ExperimentalSharedRunGuard(root, "test")
            actual_git = guard._git
            pushes, reads, merges, injected = [], [], [], []
            secret_error = "https://user:secret@example.invalid/private"
            def boundary(where, *args):
                if args[0] == "push":
                    pushes.append(args)
                    if case == "rejected_push":
                        injected.append(case)
                        return subprocess.CompletedProcess(args, 1, b"", secret_error.encode())
                    result = actual_git(where, *args)
                    assert result.returncode == 0
                    if case == "cancelled":
                        injected.append(case)
                        raise asyncio.CancelledError()
                    if case in ("lost_response", "accepted_timeout"):
                        injected.append(case)
                        if case == "accepted_timeout":
                            raise subprocess.TimeoutExpired(secret_error, 30)
                        return subprocess.CompletedProcess(args, 1, result.stdout, secret_error.encode())
                    if case == "advanced_remote":
                        # Another writer advances the actual remote after our accepted push.
                        other = base / "other"
                        git(base, "clone", "-b", "test", str(remote), str(other))
                        git(other, "config", "user.name", "Other")
                        git(other, "config", "user.email", "other@example.invalid")
                        path = other / "state/state.json"
                        foreign = json.loads(path.read_text())
                        foreign["candidate_news_monitor_hold"] = "999:1"
                        path.write_text(json.dumps(foreign))
                        git(other, "add", "state")
                        git(other, "commit", "-m", "other writer")
                        git(other, "push", "origin", "HEAD:refs/heads/test")
                        injected.append(case)
                    if case in ("dirty_checkout", "staged_checkout"):
                        (root / "state/state.json").write_text("dirty must survive")
                        if case == "staged_checkout":
                            git(root, "add", "state")
                        injected.append(case)
                    if case == "foreign_checkout":
                        (root / "foreign.txt").write_text("unrelated local commit")
                        git(root, "add", "foreign.txt")
                        git(root, "commit", "-m", "local writer")
                        injected.append(case)
                    if case == "branch_changed":
                        # Model a detached checkout, not a switch to another branch.
                        git(root, "checkout", "--detach", "HEAD")
                        injected.append(case)
                    return result
                if pushes and args[0] == "ls-remote":
                    reads.append(args)
                    fail = (case == "reads_exhausted"
                            or (case in ("first_read", "read_exception") and len(reads) == 1)
                            or (case == "last_read" and len(reads) == 2))
                    if fail:
                        injected.append(case)
                        if case == "read_exception":
                            raise OSError(secret_error)
                        return subprocess.CompletedProcess(args, 1, b"", secret_error.encode())
                if pushes and args[:2] == ("merge", "--ff-only"):
                    merges.append(args)
                    if case == "ff_exhausted" or (case == "ff_once" and len(merges) == 1):
                        injected.append(case)
                        return subprocess.CompletedProcess(args, 1, b"", secret_error.encode())
                if args[:2] == ("worktree", "remove") and case == "cleanup":
                    injected.append(case)
                    raise OSError(secret_error)
                return actual_git(where, *args)
            guard._git = boundary
            with patch.object(checkpoint_module, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()) as log:
                if case == "cancelled":
                    with self.assertRaises(asyncio.CancelledError):
                        asyncio.run(guard.begin("123:1"))
                    ok = False
                    guard._close()  # test cleanup only, never release the committed hold
                else:
                    ok = asyncio.run(guard.begin("bad" if case == "invalid_token" else "123:1"))
            self.assertEqual(ok, expected)
            if case != "cancelled":
                self.assertEqual(guard.poisoned, not expected)
            self.assertNotIn(secret_error, log.getvalue())
            if case == "cancelled":
                self.assertNotIn("confirmed", log.getvalue())
            else:
                self.assertIn("result=" + ("confirmed" if expected else "held"), log.getvalue())
                self.assertIn("phase=", log.getvalue())
            self.assertLessEqual(sleep.call_count, 2)
            self.assertLessEqual(len(reads), 6)
            self.assertEqual(len(pushes), 0 if case in ("existing_hold", "invalid_token") else 1)
            self.assertEqual(bool(injected), case not in ("healthy", "existing_hold", "invalid_token"))
            saved = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
            if case in ("rejected_push", "invalid_token", "existing_hold"):
                self.assertEqual(saved, initial)
            else:
                self.assertEqual(saved.pop("candidate_news_monitor_hold"), "999:1" if case == "advanced_remote" else "123:1")
                self.assertEqual(saved, initial)
            if case == "reads_exhausted":
                self.assertEqual(len(reads), 3)
            if case == "ff_exhausted":
                self.assertEqual(len(merges), 3)
            if case in ("advanced_remote", "rejected_push"):
                self.assertEqual(len(reads), 1)  # known mismatch is never retried
                self.assertEqual(git(root, "rev-parse", "HEAD"), parent)
            if case in ("dirty_checkout", "staged_checkout"):
                self.assertEqual((root / "state/state.json").read_text(), "dirty must survive")
            if not expected and case not in ("rejected_push", "invalid_token"):
                fresh = base / "restart"
                git(base, "clone", "-b", "test", str(remote), str(fresh))
                restart = load_settings({"STATE_PATH": str(fresh / "state/state.json")})
                with patch.object(runner, "authoritative_branch", return_value="test"), self.assertRaises(ValueError):
                    monitor_preflight(fresh, restart)
            if expected:
                # The actual CLI gate authorizes exactly this run once confirmed,
                # refuses a different run token and a fresh monitor preflight,
                # and publication removes the hold while retaining all records.
                settings = load_settings({"STATE_PATH": str(root / "state/state.json")})
                with patch.object(runner, "authoritative_branch", return_value="test"), patch.dict(os.environ, {
                    "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1",
                }):
                    checkpoint_module.verify_monitor_run(root, settings)
                    with self.assertRaises(ValueError):
                        monitor_preflight(root, settings)
                    with patch.dict(os.environ, {"GITHUB_RUN_ID": "124"}), self.assertRaises(ValueError):
                        checkpoint_module.verify_monitor_run(root, settings)
                    self.assertEqual(asyncio.run(publish_monitor_state(root, settings, run_succeeded=True)), "pushed")
                final = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
                self.assertEqual(final, initial)


    def test_shared_monitor_hold_crash_failed_publish_and_ambiguous_begin(self):
        """Offline bare remote: uncertain Git outcomes never authorize a fresh monitor."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()

            def git(where, *args):
                return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout

            git(base, "init", "--bare", str(remote))
            git(root, "init", "-b", "test")
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            shared = prepare_shared_state('{"schema":1,"codes":{}}',
                                          json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
            (root / "state/state.json").write_text(json.dumps(shared), encoding="utf-8")
            git(root, "add", "state")
            git(root, "commit", "-m", "initial")
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "HEAD:refs/heads/test")
            settings = load_settings({"STATE_PATH": str(root / "state/state.json")})
            token = {"GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1"}

            # An accepted push with unavailable confirmation still prevents posting.
            guard = checkpoint_module.ExperimentalSharedRunGuard(root, "test")
            actual_git = guard._git
            push_accepted = False
            def lost_response(where, *args):
                nonlocal push_accepted
                if push_accepted and args[0] == "ls-remote":
                    return subprocess.CompletedProcess(args, 1, b"", b"unavailable")
                result = actual_git(where, *args)
                if args and args[0] == "push":
                    assert result.returncode == 0
                    push_accepted = True
                    return subprocess.CompletedProcess(result.args, 1, result.stdout, result.stderr)
                return result
            guard._git = lost_response
            assert not asyncio.run(guard.begin("123:1"))
            assert guard.poisoned
            remote_state = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
            assert remote_state["candidate_news_monitor_hold"] == "123:1"
            git(root, "pull", "--ff-only", "origin", "test")
            # Neither a forged token nor removing the local hold may authorize
            # publishing against a different committed owner.
            path = root / "state/state.json"
            committed = json.loads(path.read_text(encoding="utf-8"))
            for forged, expected, release_flag in (("124:1", "124:1", True), (None, None, False),
                                                    (None, "123:1", True)):
                local = copy.deepcopy(committed)
                if forged is None:
                    del local["candidate_news_monitor_hold"]
                else:
                    local["candidate_news_monitor_hold"] = forged
                path.write_text(json.dumps(local), encoding="utf-8")
                publisher = ExperimentalSharedPublisher(root, "test", expected_run=expected, release_hold=release_flag)
                assert not asyncio.run(publisher.publish())
                saved = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
                assert saved["candidate_news_monitor_hold"] == "123:1"
            git(root, "checkout", "--", "state/state.json")
            # Direct CLI execution must fail before State.load can replace corrupt
            # shared data with an empty state and launch ordinary features.
            from gamexpress import __main__ as cli
            from gamexpress import runner as monitor
            state_path = root / "state/state.json"
            state_path.write_text("{broken", encoding="utf-8")
            with (patch.object(cli, "ROOT", root), patch.object(cli, "load_settings", return_value=settings),
                  patch.object(monitor, "run_once", new_callable=AsyncMock) as run_once,
                  patch.object(runner, "authoritative_branch", return_value="test"), patch.dict(os.environ, token),
                  self.assertRaises(ValueError)):
                asyncio.run(cli.cmd_run(None))
            run_once.assert_not_awaited()
            assert state_path.read_text(encoding="utf-8") == "{broken"
            git(root, "checkout", "--", "state/state.json")
            # Model a successful ordinary POST followed by a crash before publication.
            # The remote still lacks the ordinary snapshot but does retain the hold.
            local = State.load(root / "state/state.json")
            local.data["codes"]["genshin"] = {"SYNTHETIC": {"status": "posted"}}
            local.save()
            crashed = base / "crashed-restart"
            git(base, "clone", "-b", "test", str(remote), str(crashed))
            remote_state = json.loads((crashed / "state/state.json").read_text())
            assert "genshin" not in remote_state["codes"]
            assert remote_state["candidate_news_monitor_hold"] == "123:1"
            restart_settings = load_settings({"STATE_PATH": str(crashed / "state/state.json")})
            with (patch.object(runner, "authoritative_branch", return_value="test"), patch.dict(os.environ, token),
                  self.assertRaises(ValueError)):
                monitor_preflight(crashed, restart_settings)
            # Restore the clean checkout to verify the owner and failed publication path.
            git(root, "checkout", "--", "state/state.json")
            with patch.object(runner, "authoritative_branch", return_value="test"), patch.dict(os.environ, token):
                with unittest.TestCase().assertRaises(ValueError):
                    monitor_preflight(root, settings)  # restart cannot blindly send
                checkpoint_module.verify_monitor_run(root, settings)
                assert asyncio.run(publish_monitor_state(root, settings, run_succeeded=False)) == "held"
            held = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
            assert held["candidate_news_monitor_hold"] == "123:1"
            with patch.object(runner, "authoritative_branch", return_value="test"), patch.dict(os.environ, {
                "GITHUB_RUN_ID": "124", "GITHUB_RUN_ATTEMPT": "1",
            }):
                with unittest.TestCase().assertRaises(ValueError):
                    checkpoint_module.verify_monitor_run(root, settings)
                with unittest.TestCase().assertRaises(ValueError):
                    asyncio.run(publish_monitor_state(root, settings, run_succeeded=True))
            with unittest.TestCase().assertRaises(ValueError):
                prepare_separate_state(json.dumps(held), INITIAL_ROUTES)
            head = git(root, "rev-parse", "HEAD").decode().strip()
            for expected, run_token, paused, verified in (("0" * 40, "123:1", True, True),
                                                          (head, "124:1", True, True),
                                                          (head, "123:1", False, True),
                                                          (head, "123:1", True, False)):
                release = checkpoint_module.ExperimentalSharedHoldRelease(root, "test")
                assert not asyncio.run(release.release(expected, run_token, writers_paused=paused,
                                                      evidence_verified=verified))
            release = checkpoint_module.ExperimentalSharedHoldRelease(root, "test")
            assert asyncio.run(release.release(head, "123:1", writers_paused=True, evidence_verified=True))
            after = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
            assert "candidate_news_monitor_hold" not in after
            assert after["candidate_news"] == held["candidate_news"]
            assert after["codes"] == held["codes"]
            prepare_separate_state(json.dumps(after), INITIAL_ROUTES)


    def test_shared_strict_post_does_not_retry_ambiguous_server_error(self):
        from gamexpress.discord import WebhookClient

        class Response:
            status = 500
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            async def text(self): return "error"

        class Session:
            def __init__(self): self.calls = 0
            def request(self, *args, **kwargs):
                self.calls += 1
                return Response()

        session = Session()
        client = WebhookClient(session)
        client.strict_posts = True
        result = asyncio.run(client.send(HOOK, payload("1")))
        assert session.calls == 1
        assert result.ambiguous and not result.ok
        assert client.unconfirmed_post
        again = asyncio.run(client.send(HOOK, payload("2")))
        assert not again.ok and not again.ambiguous
        assert client.unconfirmed_post and session.calls == 1
        # Even an HTTP success without a trustworthy message ID cannot be used
        # to mark the ordinary delivery as acknowledged.
        for status, body in ((204, ""), (200, '{"id":"not-a-message-id"}')):
            class BadResponse(Response):
                async def text(self, *, _body=body): return _body
            BadResponse.status = status
            class BadSession(Session):
                def request(self, *args, **kwargs):
                    self.calls += 1
                    return BadResponse()
            bad_session = BadSession()
            bad_client = WebhookClient(bad_session)
            bad_client.strict_posts = True
            bad = asyncio.run(bad_client.send(HOOK, payload("1")))
            assert not bad.ok and bad.ambiguous and bad_client.unconfirmed_post
            assert bad_session.calls == 1


    def test_ack_capacity_rejects_before_intent_and_never_posts(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()

            def git(where, *args):
                return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout

            git(base, "init", "--bare", str(remote))
            git(root, "init", "-b", "test")
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            shared = prepare_shared_state('{"schema":1,"codes":{}}',
                                          json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
            (root / "state/state.json").write_text(json.dumps(shared), encoding="utf-8")
            git(root, "add", "state")
            git(root, "commit", "-m", "initial")
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "HEAD:refs/heads/test")
            writer = ExperimentalSharedGitLedger(root, "test")
            assert asyncio.run(writer.open())
            state = delivery.ingest("silverpalace", INITIAL_ROUTES["silverpalace"],
                                    writer.data["candidate_news"]["silverpalace"], [row("1")])
            calls = []

            async def checkpoint(snapshot):
                return await writer.checkpoint("silverpalace", snapshot)

            async def render(_row): return [payload("1"), payload("1")]
            async def send(_page):
                calls.append(True)
                return SimpleNamespace(ok=True, ambiguous=False, message_id="1" * 32)

            async def reserve(snapshot):
                head = writer._head(writer.worktree).decode()
                current = writer._git(writer.worktree, "show", f"{head}:state/state.json").stdout
                with patch.object(checkpoint_module, "_SHARED_FILE_MAX_BYTES", len(current) + 10):
                    return await writer.reserve_ack("silverpalace", snapshot)

            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(delivery.deliver_oldest(state, "silverpalace", INITIAL_ROUTES["silverpalace"],
                                                    as_of=NOW, checkpoint=checkpoint, render=render, send=send,
                                                    reserve_ack=reserve))
            assert calls == []
            saved = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
            assert not saved["candidate_news"]["silverpalace"]["partial"]["inflight"]
            assert asyncio.run(writer.reserve_ack("silverpalace", writer.data["candidate_news"]["silverpalace"]))
            asyncio.run(writer.close())


    def test_reserved_ack_fits_for_archive_transitions_and_extreme_message_ids(self):
        # Independent message IDs can alter zlib output or ordering unless the
        # completing record remains outside every compressed archive.
        for count, trigger in ((0, 20000), (2, 20000), (5, 6), (10000, 20000)):
            for message_id in ("1", "9" * 32):
                with self.subTest(count=count, message_id=message_id), tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp)
                    root, remote = base / "root", base / "remote.git"
                    root.mkdir()
                    def git(where, *args):
                        return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
                    git(base, "init", "--bare", str(remote))
                    git(root, "init", "-b", "test")
                    git(root, "config", "user.name", "Test")
                    git(root, "config", "user.email", "test@example.invalid")
                    (root / "state").mkdir()
                    initial = prepare_shared_state('{"schema":1,"codes":{}}',
                                                   json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
                    record = initial["candidate_news"]["silverpalace"]
                    record["posted"] = {str(i): {"messages": [str(100000 + i)], "signature": "a" * 64}
                                        for i in range(1, count + 1)}
                    article = str(count + 1000000)
                    record["pending"] = [row(article)]
                    record["partial"] = {"id": article, "signature": "b" * 64, "pages": 1,
                                         "messages": [], "inflight": False}
                    (root / "state/state.json").write_text(json.dumps(initial), encoding="utf-8")
                    git(root, "add", "state")
                    git(root, "commit", "-m", "initial")
                    git(root, "remote", "add", "origin", str(remote))
                    git(root, "push", "origin", "HEAD:refs/heads/test")
                    with (patch.object(checkpoint_module, "_ARCHIVE_MIN_POSTED", 3),
                          patch.object(checkpoint_module, "_ARCHIVE_RETAIN_POSTED", 1),
                          patch.object(checkpoint_module, "_ID_ONLY_TRIGGER", trigger),
                          patch.object(checkpoint_module, "_ID_ONLY_RETAIN", 1)):
                        writer = ExperimentalSharedGitLedger(root, "test")
                        assert asyncio.run(writer.open())
                        seen = []
                        serialize = writer._serialize_checkpoint_state
                        def track(value, *, _serialize=serialize, _seen=seen):
                            text = _serialize(value)
                            _seen.append(len(text.encode("utf-8")))
                            return text
                        writer._serialize_checkpoint_state = track
                        assert asyncio.run(writer.reserve_ack("silverpalace", record))
                        assert len(seen) == 2
                        reserved_ack_size = seen[-1]
                        intent = copy.deepcopy(writer.data["candidate_news"]["silverpalace"])
                        intent["partial"]["inflight"] = True
                        assert asyncio.run(writer.checkpoint("silverpalace", intent))
                        actual = copy.deepcopy(writer.data["candidate_news"]["silverpalace"])
                        partial = actual["partial"]
                        actual["posted"][article] = {"messages": [message_id], "signature": partial["signature"]}
                        actual["pending"].pop(0)
                        actual["partial"] = None
                        assert asyncio.run(writer.checkpoint("silverpalace", actual))
                        assert seen[-1] <= reserved_ack_size
                        assert writer.data["candidate_news"]["silverpalace"]["posted"][article]["messages"] == [message_id]
                        asyncio.run(writer.close())


    def test_release_workflow_requires_review_and_resolved_candidate_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()
            def git(where, *args):
                return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
            git(base, "init", "--bare", str(remote))
            git(root, "init", "-b", "test")
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            value = prepare_shared_state('{"schema":1,"codes":{}}',
                                         json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
            value["candidate_news_monitor_hold"] = "33:1"
            record = value["candidate_news"]["silverpalace"]
            record["pending"] = [row("1")]
            record["partial"] = {"id": "1", "signature": "b" * 64, "pages": 1,
                                 "messages": [], "inflight": True}
            (root / "state/state.json").write_text(json.dumps(value), encoding="utf-8")
            git(root, "add", "state")
            git(root, "commit", "-m", "held")
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "HEAD:refs/heads/test")
            head = git(root, "rev-parse", "HEAD").decode().strip()
            release = checkpoint_module.ExperimentalSharedHoldRelease(root, "test")
            assert not asyncio.run(release.release(head, "33:1", writers_paused=True, evidence_verified=True))
            ledger = ExperimentalSharedGitLedger(root, "test")
            assert asyncio.run(ledger.open())
            asyncio.run(recovery.reviewed_resolution(ledger, "silverpalace", INITIAL_ROUTES["silverpalace"],
                                                     article_id="1", page=1, signature="b" * 64,
                                                     resolution="absent", writers_paused=True, evidence_verified=True))
            asyncio.run(ledger.close())
            git(root, "pull", "--ff-only", "origin", "test")
            head = git(root, "rev-parse", "HEAD").decode().strip()
            env = {"RECOVERY_MODE": "release-monitor-hold", "RECOVERY_SIGNATURE": head,
                   "RECOVERY_ARTICLE_ID": "33:1", "RECOVERY_WRITERS_PAUSED": "true",
                   "RECOVERY_EVIDENCE_VERIFIED": "true", "RECOVERY_INIT_CONFIRM": "RELEASE_SHARED_MONITOR_HOLD"}
            with (patch.dict(os.environ, env, clear=True), patch.object(recovery, "ROOT", root),
                  patch.object(recovery, "authoritative_branch", return_value="test"),
                  patch.object(recovery, "_shared_monitor_ready", return_value=True)):
                with patch.dict(os.environ, {"RECOVERY_EVIDENCE_VERIFIED": "false"}), self.assertRaises(delivery.DeliveryHold):
                    asyncio.run(recovery.run_from_environment())
                asyncio.run(recovery.run_from_environment())
            result = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
            assert "candidate_news_monitor_hold" not in result
            assert not result["candidate_news"]["silverpalace"]["partial"]["inflight"]
            assert result["candidate_news"]["silverpalace"]["pending"][0]["id"] == "1"


    def test_hold_release_accepted_push_with_lost_response_requires_remote_inspection(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()
            def git(where, *args):
                return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
            git(base, "init", "--bare", str(remote))
            git(root, "init", "-b", "test")
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            state = prepare_shared_state('{"schema":1,"codes":{"genshin":{"X":{"status":"posted"}}}}',
                                         json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
            state["candidate_news_monitor_hold"] = "55:2"
            (root / "state/state.json").write_text(json.dumps(state), encoding="utf-8")
            git(root, "add", "state")
            git(root, "commit", "-m", "held")
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "HEAD:refs/heads/test")
            head = git(root, "rev-parse", "HEAD").decode().strip()
            release = checkpoint_module.ExperimentalSharedHoldRelease(root, "test")
            real_git, pushes = release._git, []
            def lost(where, *args):
                result = real_git(where, *args)
                if args and args[0] == "push":
                    pushes.append(True)
                    assert result.returncode == 0
                    return subprocess.CompletedProcess(result.args, 1, result.stdout, result.stderr)
                return result
            release._git = lost
            assert not asyncio.run(release.release(head, "55:2", writers_paused=True, evidence_verified=True))
            assert release.poisoned and len(pushes) == 1
            remote_state = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
            assert "candidate_news_monitor_hold" not in remote_state
            assert remote_state["codes"] == state["codes"]
            assert remote_state["candidate_news"] == state["candidate_news"]
            assert json.loads((root / "state/state.json").read_text())["candidate_news_monitor_hold"] == "55:2"
            assert not asyncio.run(release.release(head, "55:2", writers_paused=True, evidence_verified=True))
            assert len(pushes) == 1


    def test_unconfirmed_ordinary_post_keeps_shared_hold_and_stops_candidates(self):
        from gamexpress import runner as monitor
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "root", base / "remote.git"
            root.mkdir()
            def git(where, *args):
                return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
            git(base, "init", "--bare", str(remote))
            git(root, "init", "-b", "test")
            git(root, "config", "user.name", "Test")
            git(root, "config", "user.email", "test@example.invalid")
            (root / "state").mkdir()
            state = prepare_shared_state('{"schema":1,"codes":{}}',
                                         json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
            (root / "state/state.json").write_text(json.dumps(state), encoding="utf-8")
            git(root, "add", "state")
            git(root, "commit", "-m", "initial")
            git(root, "remote", "add", "origin", str(remote))
            git(root, "push", "origin", "HEAD:refs/heads/test")
            settings = load_settings({"STATE_PATH": str(root / "state/state.json"), "ENABLED_FEATURES": "news",
                                      "NEWS_CANDIDATES_BACKFILL": "1"})
            class Response:
                status = 500
                async def __aenter__(self): return self
                async def __aexit__(self, *args): return None
                async def text(self): return "indeterminate"
            class Session:
                def __init__(self): self.calls = 0
                def request(self, *args, **kwargs):
                    self.calls += 1
                    return Response()
            session = Session()
            async def ordinary(ctx):
                result = await ctx.webhook.send(HOOK, payload("1"))
                assert not result.ok and result.ambiguous
            token = {"GITHUB_RUN_ID": "789", "GITHUB_RUN_ATTEMPT": "1"}
            with (patch.object(runner, "authoritative_branch", return_value="test"), patch.dict(os.environ, token),
                  patch("gamexpress.config.ROOT", root), patch.object(monitor, "run_news", ordinary),
                  patch.object(runner, "run_candidate_news", new_callable=AsyncMock) as candidate):
                asyncio.run(checkpoint_module.begin_monitor_run(root, settings))
                # The tested hold emits Actions annotations; keep simulated errors
                # out of the real CI job's annotation stream.
                with contextlib.redirect_stdout(io.StringIO()):
                    context = asyncio.run(monitor.run_once(settings, games_all={}, overrides={}, session=session))
                assert context.errors and context.webhook.unconfirmed_post
                assert session.calls == 1
                candidate.assert_not_awaited()
                assert asyncio.run(publish_monitor_state(root, settings, run_succeeded=False)) == "held"
            saved = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
            assert saved["candidate_news_monitor_hold"] == "789:1"


    def test_initialize_refuses_shared_or_ambiguous_committed_state(self):
        shared = prepare_shared_state('{"schema":1,"codes":{}}',
                                      json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
        for content in (json.dumps(shared), '{"candidate_news_storage":"shared-v1"}',
                        '{"candidate_news":{}}', '{"candidate_news_monitor_hold":"123:1"}',
                        '{"schema":1,"schema":2}', '[]'):
            with self.subTest(content=content[:60]), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root, remote = base / "root", base / "remote.git"
                root.mkdir()
                def git(where, *args):
                    return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
                git(base, "init", "--bare", str(remote))
                git(root, "init", "-b", "test")
                git(root, "config", "user.name", "Test")
                git(root, "config", "user.email", "test@example.invalid")
                (root / "state").mkdir()
                (root / "state/state.json").write_text(content, encoding="utf-8")
                git(root, "add", "state")
                git(root, "commit", "-m", "initial")
                git(root, "remote", "add", "origin", str(remote))
                git(root, "push", "origin", "HEAD:refs/heads/test")
                before = git(root, "rev-parse", "HEAD")
                writer = IsolatedGitLedger(root, "test")
                assert not asyncio.run(writer.initialize_empty(INITIAL_ROUTES))
                assert writer.poisoned
                assert git(root, "--git-dir", str(remote), "rev-parse", "refs/heads/test") == before
                assert not git(root, "--git-dir", str(remote), "ls-tree", "test", "--", "state/candidate_news.json")

    def test_expired_deadline_after_reservation_never_persists_intent_or_posts(self):
        state = delivery.ingest("silverpalace", ROUTE, None, [row("1")])
        store, sends, checks, reservations = Storage(), [], [], []
        def can_start():
            checks.append(True)
            return len(checks) == 1
        async def reserve(snapshot):
            reservations.append(snapshot)
            return True
        async def render(_row): return [payload("1")]
        async def send(page):
            sends.append(page)
            return SimpleNamespace(ok=True, message_id="101", ambiguous=False)
        result = asyncio.run(delivery.deliver_oldest(state, "silverpalace", ROUTE, as_of=NOW,
                                                    checkpoint=store.checkpoint, render=render, send=send,
                                                    can_start_page=can_start, reserve_ack=reserve))
        assert len(checks) == 2 and len(reservations) == 1
        assert not sends and len(store.states) == 2
        assert store.states[-1] == result
        assert result["partial"] and not result["partial"]["inflight"]
        assert result["pending"][0]["id"] == "1" and result["posted"] == {}


    def test_successful_ordinary_post_and_failed_or_lost_publish_do_not_repost(self):
        from gamexpress import runner as monitor

        for accepted in (False, True):
            with self.subTest(push_accepted=accepted), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root, remote = base / "root", base / "remote.git"
                root.mkdir()
                def git(where, *args):
                    return subprocess.run(["git", *args], cwd=where, check=True, capture_output=True).stdout
                git(base, "init", "--bare", str(remote))
                git(root, "init", "-b", "test")
                git(root, "config", "user.name", "Test")
                git(root, "config", "user.email", "test@example.invalid")
                (root / "state").mkdir()
                state = prepare_shared_state('{"schema":1,"codes":{}}',
                                             json.dumps(initialized_ledger(INITIAL_ROUTES)), INITIAL_ROUTES)
                (root / "state/state.json").write_text(json.dumps(state), encoding="utf-8")
                git(root, "add", "state")
                git(root, "commit", "-m", "initial")
                git(root, "remote", "add", "origin", str(remote))
                git(root, "push", "origin", "HEAD:refs/heads/test")
                def settings_for(checkout):
                    return load_settings({"STATE_PATH": str(checkout / "state/state.json"), "ENABLED_FEATURES": "news"})
                settings = settings_for(root)
                class Response:
                    status = 200
                    async def __aenter__(self): return self
                    async def __aexit__(self, *args): return None
                    async def text(self): return '{"id":"123456789"}'
                class Session:
                    def __init__(self): self.calls = 0
                    def request(self, *args, **kwargs):
                        self.calls += 1
                        return Response()
                session = Session()
                async def ordinary(ctx):
                    records = ctx.state.data["codes"].setdefault("genshin", {})
                    if "SYNTHETIC" not in records:
                        result = await ctx.webhook.send(HOOK, payload("1"))
                        assert result.ok and result.message_id == "123456789"
                        records["SYNTHETIC"] = {"status": "posted", "message_id": result.message_id}
                        ctx.state.save()
                token = {"GITHUB_RUN_ID": "333", "GITHUB_RUN_ATTEMPT": "1"}
                with (patch.object(runner, "authoritative_branch", return_value="test"),
                      patch.dict(os.environ, token), patch("gamexpress.config.ROOT", root),
                      patch.object(monitor, "run_news", ordinary), contextlib.redirect_stdout(io.StringIO())):
                    asyncio.run(checkpoint_module.begin_monitor_run(root, settings))
                    context = asyncio.run(monitor.run_once(settings, games_all={}, overrides={}, session=session))
                assert not context.errors and session.calls == 1
                publisher = ExperimentalSharedPublisher(root, "test", expected_run="333:1", release_hold=True)
                real_git, pushes = publisher._git, []
                def uncertain(where, *args, _pushes=pushes, _accepted=accepted, _git=real_git):
                    if args and args[0] == "push":
                        _pushes.append(True)
                        if _accepted:
                            result = _git(where, *args)
                            assert result.returncode == 0
                        return subprocess.CompletedProcess(["git", *args], 1, b"", b"lost or rejected")
                    return _git(where, *args)
                publisher._git = uncertain
                assert not asyncio.run(publisher.publish()) and publisher.poisoned and len(pushes) == 1
                remote_state = json.loads(git(root, "--git-dir", str(remote), "show", "test:state/state.json"))
                fresh = base / "fresh"
                git(base, "clone", "-b", "test", str(remote), str(fresh))
                fresh_settings = settings_for(fresh)
                next_token = {"GITHUB_RUN_ID": "334", "GITHUB_RUN_ATTEMPT": "1"}
                with (patch.object(runner, "authoritative_branch", return_value="test"),
                      patch.dict(os.environ, next_token), patch("gamexpress.config.ROOT", fresh),
                      patch.object(monitor, "run_news", ordinary), contextlib.redirect_stdout(io.StringIO())):
                    if accepted:
                        assert "candidate_news_monitor_hold" not in remote_state
                        assert remote_state["codes"]["genshin"]["SYNTHETIC"]["message_id"] == "123456789"
                        asyncio.run(checkpoint_module.begin_monitor_run(fresh, fresh_settings))
                        again = asyncio.run(monitor.run_once(fresh_settings, games_all={}, overrides={}, session=session))
                        assert not again.errors
                        assert asyncio.run(publish_monitor_state(fresh, fresh_settings, run_succeeded=True)) == "pushed"
                    else:
                        assert remote_state["candidate_news_monitor_hold"] == "333:1"
                        assert "genshin" not in remote_state["codes"]
                        with self.assertRaises(ValueError):
                            asyncio.run(checkpoint_module.begin_monitor_run(fresh, fresh_settings))
                assert session.calls == 1


class ExpandedTextPlainRunnerTests(unittest.TestCase):
    def test_long_comma_list_splits_without_loss_or_markdown_corruption(self):
        check_long_comma_list_splits_without_loss_or_markdown_corruption()

    def test_heading_moves_with_following_paragraph_without_losing_text(self):
        check_heading_moves_with_following_paragraph_without_losing_text()

class CandidateRevisionTests(unittest.TestCase):
    def setUp(self):
        from gamexpress import candidate_news_revision
        self.revision = candidate_news_revision

    def fixture(self, source="silverpalace", *, pages=1):
        spec = delivery.CANDIDATE_SOURCES[source]
        article = {"id": "228", "title": "Publisher revision", spec.time_field: NOW if spec.time_field == "ts" else "2026-11-28"}
        if spec.valid_url:
            article["url"] = "https://nte.perfectworld.com/en/article/news/gamenews/20261128/228.html"
        state = empty_record(source, ROUTE)
        state["posted"]["228"] = {"messages": [str(100 + i) for i in range(pages)], "signature": "a" * 64}
        return state, article

    def pages(self, title="Updated official body", count=1):
        return [{"flags": 32768, "components": [{"type": 17, "components": [{"type": 10, "content": title + str(i)}]}],
                 "allowed_mentions": {"parse": []}} for i in range(count)]

    def test_all_registered_adapters_silently_edit_existing_ids_and_keep_receipts(self):
        for source in delivery.SOURCES:
            with self.subTest(source=source):
                state, article = self.fixture(source, pages=2)
                # Use the adapter's exact public URL contract for NTE.
                if source == "nte":
                    article["url"] = "https://nte.perfectworld.com/en/article/news/gamenews/20261128/228.html"
                render = AsyncMock(return_value=(self.pages(count=2), {}))
                edit = AsyncMock(return_value=SimpleNamespace(ok=True, status=200))
                checkpoint = AsyncMock(return_value=True)
                before = copy.deepcopy(state)
                result, edited, notices = asyncio.run(self.revision.revise_recent(
                    state, source, ROUTE, [article], now=NOW + 1, checkpoint=checkpoint, render=render, edit=edit))
                self.assertEqual(edited, 1)
                self.assertFalse(notices)
                self.assertEqual([c.args[0] for c in edit.call_args_list], ["100", "101"])
                self.assertEqual([c.args[1] for c in edit.call_args_list], self.pages(count=2))
                self.assertEqual(state, before)
                completed = result["posted"]["228"]
                self.assertEqual(completed["messages"], ["100", "101"])
                self.assertEqual(completed["signature"], "a" * 64)
                self.assertEqual(completed["recheck"], {"at": NOW + 1, "signature": self.revision.signature(self.pages(count=2))})
                self.assertEqual(checkpoint.await_count, 2)
                intent = checkpoint.await_args_list[0].args[0]
                self.assertEqual(intent["posted"]["228"]["recheck"]["signature"], "a" * 64)
                self.assertEqual(checkpoint.await_args_list[1].args[0], result)
                checkpoint_module._candidate_advance(before, intent)
                checkpoint_module._candidate_advance(intent, result)

    def test_unchanged_verification_then_cooldown_has_zero_edits_and_zero_second_fetches(self):
        state, article = self.fixture()
        state["posted"]["228"]["signature"] = self.revision.signature(self.pages())
        render = AsyncMock(return_value=(self.pages(), {}))
        edit, checkpoint = AsyncMock(), AsyncMock(return_value=True)
        result, edited, notices = asyncio.run(self.revision.revise_recent(
            state, "silverpalace", ROUTE, [article], now=NOW + 1, checkpoint=checkpoint, render=render, edit=edit))
        self.assertEqual(edited, 0)
        self.assertFalse(notices)
        edit.assert_not_awaited()
        render.reset_mock()
        checkpoint.reset_mock()
        again = asyncio.run(self.revision.revise_recent(
            result, "silverpalace", ROUTE, [article], now=NOW + 100, checkpoint=checkpoint, render=render, edit=edit))
        self.assertEqual(again[0], result)
        render.assert_not_awaited()
        checkpoint.assert_not_awaited()

    def test_changed_pages_animations_and_deleted_messages_never_replace(self):
        for mode in ("pages", "animation", "deleted"):
            with self.subTest(mode=mode):
                state, article = self.fixture()
                render = AsyncMock(return_value=(self.pages(count=2 if mode == "pages" else 1),
                                                  {"clip.gif": b"GIF"} if mode == "animation" else {}))
                edit = AsyncMock(return_value=SimpleNamespace(ok=False, status=404))
                result, edited, notices = asyncio.run(self.revision.revise_recent(
                    state, "silverpalace", ROUTE, [article], now=NOW + 1, checkpoint=AsyncMock(return_value=True),
                    render=render, edit=edit))
                self.assertEqual(edited, 0)
                self.assertTrue(notices)
                self.assertEqual(edit.await_count, int(mode == "deleted"))
                self.assertEqual(result["posted"]["228"]["recheck"]["signature"], "a" * 64)
                self.assertEqual(result["posted"]["228"]["messages"], ["100"])

    def test_failed_or_partially_successful_patch_retries_same_ids_not_receipts(self):
        state, article = self.fixture(pages=2)
        original = copy.deepcopy(state)
        checkpoint = AsyncMock(return_value=True)
        edit = AsyncMock(side_effect=[SimpleNamespace(ok=True, status=200), SimpleNamespace(ok=False, status=500)])
        with self.assertRaises(SourceUnavailable):
            asyncio.run(self.revision.revise_recent(state, "silverpalace", ROUTE, [article], now=NOW + 1,
                checkpoint=checkpoint, render=AsyncMock(return_value=(self.pages(count=2), {})), edit=edit))
        checkpoint.assert_awaited_once()
        self.assertEqual(checkpoint.await_args.args[0]["posted"]["228"]["recheck"]["signature"], "a" * 64)
        self.assertEqual(state, original)
        retry = AsyncMock(return_value=SimpleNamespace(ok=True, status=200))
        result = asyncio.run(self.revision.revise_recent(state, "silverpalace", ROUTE, [article], now=NOW + 2,
            checkpoint=checkpoint, render=AsyncMock(return_value=(self.pages(count=2), {})), edit=retry))
        self.assertEqual([c.args[0] for c in retry.call_args_list], ["100", "101"])
        self.assertEqual(result[1], 1)

    def test_checkpoint_failure_stops_after_one_article(self):
        state, article = self.fixture()
        second = article | {"id": "229"}
        state["posted"]["229"] = {"messages": ["200"], "signature": "b" * 64}
        edit = AsyncMock(return_value=SimpleNamespace(ok=True, status=200))
        with self.assertRaises(delivery.DeliveryHold):
            asyncio.run(self.revision.revise_recent(state, "silverpalace", ROUTE, [article, second], now=NOW + 1,
                checkpoint=AsyncMock(return_value=False), render=AsyncMock(return_value=(self.pages(), {})), edit=edit))
        self.assertEqual(edit.await_count, 0)  # cannot fence authority => cannot PATCH
        self.assertNotIn("recheck", state["posted"]["228"])

    def test_retirement_old_future_compacted_and_deadline_do_not_fetch_or_edit(self):
        for mode in ("retired", "old", "future", "compacted", "deadline"):
            with self.subTest(mode=mode):
                state, article = self.fixture()
                if mode == "old":
                    article["date"] = "2026-01-01"
                if mode == "future":
                    article["date"] = "2027-01-01"
                if mode == "compacted":
                    state["posted"]["228"] = {"compacted": True, "messages": ["100"]}
                render, edit, checkpoint = AsyncMock(), AsyncMock(), AsyncMock()
                with patch("gamexpress.lifecycle.retired_games", return_value={"silverpalace"} if mode == "retired" else set()):
                    result = asyncio.run(self.revision.revise_recent(state, "silverpalace", ROUTE, [article], now=NOW,
                        checkpoint=checkpoint, render=render, edit=edit, can_start=lambda _mode=mode: _mode != "deadline",
                        max_ids=delivery.MAX_SHARED_IDS))
                self.assertEqual(result, (state, 0, []))
                render.assert_not_awaited()
                edit.assert_not_awaited()
                checkpoint.assert_not_awaited()

    def test_bad_route_inflight_and_malformed_verifications_hold_without_calls(self):
        state, article = self.fixture()
        for value in ({"at": True, "signature": "b" * 64}, {"at": NOW, "signature": "bad"}):
            state["posted"]["228"]["recheck"] = value
            with self.assertRaises(delivery.DeliveryHold):
                delivery._validate(state, "silverpalace", ROUTE)
        state["posted"]["228"].pop("recheck")
        changed = copy.deepcopy(state)
        changed["posted"]["228"]["signature"] = "b" * 64
        with self.assertRaises(ValueError):
            checkpoint_module._candidate_advance(state, changed)
        state["posted"]["228"]["recheck"] = {"at": NOW, "signature": "b" * 64}
        changed = copy.deepcopy(state)
        changed["posted"]["228"]["recheck"]["at"] -= 1
        with self.assertRaises(ValueError):
            checkpoint_module._candidate_advance(state, changed)
        changed = copy.deepcopy(state)
        changed["posted"]["228"].pop("recheck")
        with self.assertRaises(ValueError):
            checkpoint_module._candidate_advance(state, changed)

    def test_rechecks_survive_archives_and_shared_monitor_reconciliation(self):
        state, _ = self.fixture()
        routes = INITIAL_ROUTES | {"silverpalace": ROUTE, "nte": "d" * 16}
        base = {"schema": 1, "candidate_news_storage": "shared-v1", "candidate_news": {
            source: state if source == "silverpalace" else empty_record(source, route) for source, route in routes.items()},
            "youtube": {"keep": True}}
        remote = copy.deepcopy(base)
        remote["candidate_news"]["silverpalace"]["posted"]["228"]["recheck"] = {"at": NOW, "signature": "b" * 64}
        result = reconcile_shared_state(json.dumps(base), json.dumps(base), json.dumps(remote))
        self.assertEqual(result, remote)
        packed = compact_completed(remote["candidate_news"]["silverpalace"], "silverpalace", ROUTE, retain=0)
        self.assertEqual(expand_completed(packed, "silverpalace", ROUTE), remote["candidate_news"]["silverpalace"])

    def test_transport_uses_thread_bound_get_patch_never_post_and_no_mentions(self):
        class Response:
            def __init__(self, status=200, attachments=None):
                self.status = status
                async def chunks(_):
                    yield json.dumps({"id": "100", "attachments": attachments or []}).encode()
                self.content = SimpleNamespace(iter_chunked=chunks)
            async def __aenter__(self): return self
            async def __aexit__(self, *_): pass
        class Session:
            def __init__(self, mode): self.mode, self.calls = mode, []
            def get(self, url, **kwargs):
                self.calls.append(("GET", url, kwargs))
                return Response(404 if self.mode == "deleted" else 200, [{"id": "1"}] if self.mode == "upload" else [])
            def patch(self, url, **kwargs):
                self.calls.append(("PATCH", url, kwargs))
                return Response()
            def post(self, *_args, **_kwargs): raise AssertionError("never replacement POST")
        settings = load_settings({"DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK + "?thread_id=222"})
        for mode in ("ok", "deleted", "upload", "retired"):
            with self.subTest(mode=mode):
                session = Session(mode)
                with patch("gamexpress.lifecycle.retired_games", return_value={"silverpalace"} if mode == "retired" else set()):
                    result = asyncio.run(delivery.edit_candidate_once(session, settings, "silverpalace", "100", self.pages()[0]))
                self.assertEqual(result.ok, mode == "ok")
                self.assertEqual([c[0] for c in session.calls], ["GET", "PATCH"] if mode == "ok" else ([] if mode == "retired" else ["GET"]))
                if mode == "ok":
                    self.assertTrue(session.calls[1][1].endswith("/messages/100"))
                    self.assertEqual(session.calls[1][2]["params"]["thread_id"], "222")
                    self.assertEqual(session.calls[1][2]["json"]["allowed_mentions"], {"parse": []})
                    self.assertFalse(session.calls[1][2]["allow_redirects"])

    def test_real_git_revision_checkpoints_preserve_other_features_and_fence_retirement(self):
        from gamexpress.candidate_news_checkpoint import ExperimentalSharedGitLedger
        for race in (False, True):
            with self.subTest(race=race), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root, remote = base / "work", base / "remote.git"
                root.mkdir()
                def git(*args, _root=root):
                    return subprocess.run(["git", *args], cwd=_root, text=True, capture_output=True, check=True).stdout.strip()
                git("init", "--bare", str(remote))
                git("init", "-b", "test")
                git("config", "user.name", "Test")
                git("config", "user.email", "test@example.invalid")
                git("remote", "add", "origin", str(remote))
                source, article = self.fixture()
                routes = INITIAL_ROUTES | {"silverpalace": ROUTE, "nte": "d" * 16}
                state = {"schema": 1, "candidate_news_storage": "shared-v1", "candidate_news": {
                    key: source if key == "silverpalace" else empty_record(key, route) for key, route in routes.items()},
                    "youtube": {"pending": {"preserve": True}}, "codes": {"keep": {"uncertain": True}}}
                (root / "state").mkdir()
                (root / "state/state.json").write_text(json.dumps(state))
                git("add", ".")
                git("commit", "-m", "synthetic authority")
                git("push", "origin", "test")
                async def exercise(root=root, race=race, source=source, article=article, remote=remote, git=git):
                    ledger = ExperimentalSharedGitLedger(root, "test")
                    self.assertTrue(await ledger.open())
                    try:
                        if race:
                            (root / "config").mkdir()
                            (root / "config/game_lifecycle.json").write_text('{"retired_games":["silverpalace"]}')
                            git("add", ".")
                            git("commit", "-m", "synthetic reviewed retirement won race")
                            git("push", "origin", "test")
                        async def checkpoint(snapshot):
                            return await ledger.checkpoint("silverpalace", snapshot)
                        async def edit(mid, payload):
                            # Before the network boundary, the REMOTE must already
                            # contain intent with the OLD applied signature.
                            current = json.loads(git("--git-dir", str(remote), "show", "test:state/state.json"))
                            self.assertEqual(current["candidate_news"]["silverpalace"]["posted"]["228"]["recheck"]["signature"], "a" * 64)
                            self.assertEqual(mid, "100")
                            return SimpleNamespace(ok=True, status=200)
                        callback = AsyncMock(side_effect=edit)
                        if race:
                            with self.assertRaises(delivery.DeliveryHold):
                                await self.revision.revise_recent(source, "silverpalace", ROUTE, [article], now=NOW + 1,
                                    checkpoint=checkpoint, render=AsyncMock(return_value=(self.pages(), {})), edit=callback)
                            callback.assert_not_awaited()
                        else:
                            await self.revision.revise_recent(source, "silverpalace", ROUTE, [article], now=NOW + 1,
                                checkpoint=checkpoint, render=AsyncMock(return_value=(self.pages(), {})), edit=callback)
                            callback.assert_awaited_once()
                    finally:
                        await ledger.close()
                asyncio.run(exercise())
                actual = json.loads(git("--git-dir", str(remote), "show", "test:state/state.json"))
                original = copy.deepcopy(actual)
                if not race:
                    verification = original["candidate_news"]["silverpalace"]["posted"]["228"].pop("recheck")
                    self.assertEqual(verification["signature"], self.revision.signature(self.pages()))
                self.assertEqual(original, state)

    def test_future_adapter_inherits_revision_policy_without_source_specific_branch(self):
        spec = delivery.CANDIDATE_SOURCES["burnnorblaze"]
        sources = delivery.SOURCES | {"future"}
        with patch.object(delivery, "SOURCES", sources), patch.dict(delivery.CANDIDATE_SOURCES, {"future": spec}):
            state, article = self.fixture("future")
            callback = AsyncMock(return_value=SimpleNamespace(ok=True, status=200))
            result = asyncio.run(self.revision.revise_recent(state, "future", ROUTE, [article], now=NOW + 1,
                checkpoint=AsyncMock(return_value=True), render=AsyncMock(return_value=(self.pages(), {})), edit=callback))
            self.assertEqual(result[1], 1)
            self.assertEqual(callback.await_args.args, ("100", self.pages()[0]))

    def test_old_revision_outage_does_not_block_new_article_or_hold_shared_monitor(self):
        settings = load_settings({"NEWS_CANDIDATES_BACKFILL": "1", "NEWS_GAMES": "silverpalace",
                                  "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOK})
        route = delivery.destination(settings, "silverpalace")[1]
        state, article = self.fixture()
        state["route"] = route
        original = copy.deepcopy(state["posted"]["228"])
        data = {"candidate_news": {"silverpalace": state}}
        class Ledger:
            poisoned = False
            async def open(self): return True
            async def close(self): pass
            async def checkpoint(self, source, snapshot):
                data["candidate_news"][source] = copy.deepcopy(snapshot)
                return True
            async def reserve_ack(self, *_): return True
        ledger = Ledger()
        ledger.data = data
        newer = article | {"id": "229"}
        async def render(_fetcher, _settings, _source, row):
            if row["id"] == "228":
                raise SourceUnavailable("synthetic old-detail outage")
            return self.pages("New article"), {}
        sent = AsyncMock(return_value=SimpleNamespace(ok=True, message_id="201", ambiguous=False))
        ctx = SimpleNamespace(settings=settings, active=True, now=NOW + 1, fetcher=None,
                              webhook=SimpleNamespace(session=None), report=[], warnings=[])
        with (patch.object(runner, "authoritative_branch", return_value="test"),
              patch.object(runner, "ledger_for_checkout", return_value=ledger),
              patch.object(delivery, "discover", AsyncMock(return_value=[article, newer])),
              patch.object(delivery, "render_candidate_animated", side_effect=render),
              patch.object(delivery, "send_candidate_once", sent), patch.object(runner.asyncio, "sleep", AsyncMock())):
            asyncio.run(runner.run_candidate_news(ctx))
        sent.assert_awaited_once()
        self.assertEqual(sent.await_args.args[3], self.pages("New article")[0])
        self.assertEqual(data["candidate_news"]["silverpalace"]["posted"]["228"], original)
        self.assertEqual(data["candidate_news"]["silverpalace"]["posted"]["229"]["messages"], ["201"])
        self.assertTrue(ctx.warnings)
        self.assertTrue(all(isinstance(warning, RetryableWarning) for warning in ctx.warnings))

    def test_interrupted_revision_then_publisher_revert_repairs_all_pages_even_after_window(self):
        state, article = self.fixture(pages=2)
        original_pages = self.pages("Original official body", count=2)
        original_signature = self.revision.signature(original_pages)
        state["posted"]["228"]["signature"] = original_signature
        saved = []
        async def checkpoint(snapshot):
            saved.append(copy.deepcopy(snapshot))
            return True
        partial = AsyncMock(side_effect=[SimpleNamespace(ok=True, status=200), SimpleNamespace(ok=False, status=500)])
        with self.assertRaises(SourceUnavailable):
            asyncio.run(self.revision.revise_recent(state, "silverpalace", ROUTE, [article], now=NOW + 1,
                checkpoint=checkpoint, render=AsyncMock(return_value=(self.pages("Publisher edit", count=2), {})), edit=partial))
        self.assertEqual(len(saved), 1)
        unfinished = saved[0]
        self.assertEqual(unfinished["posted"]["228"]["recheck"],
                         {"at": NOW + 1, "signature": original_signature, "pending": True})
        # Publisher reverts before recovery. Comparing only the saved applied sig
        # would incorrectly skip the half-edited first message. Recovery must
        # PATCH both ORIGINAL payloads to the SAME IDs, even after the normal window.
        repair = AsyncMock(return_value=SimpleNamespace(ok=True, status=200))
        result, edited, notices = asyncio.run(self.revision.revise_recent(
            unfinished, "silverpalace", ROUTE, [article], now=NOW + 49 * 3600,
            checkpoint=checkpoint, render=AsyncMock(return_value=(original_pages, {})), edit=repair))
        self.assertEqual(edited, 1)
        self.assertFalse(notices)
        self.assertEqual([call.args for call in repair.await_args_list], [("100", original_pages[0]), ("101", original_pages[1])])
        self.assertNotIn("pending", result["posted"]["228"]["recheck"])
        self.assertEqual(result["posted"]["228"]["signature"], original_signature)
        checkpoint_module._candidate_advance(unfinished, result)

    def test_unfinished_revision_marker_survives_safe_skip_and_rejects_false_values(self):
        state, article = self.fixture()
        state["posted"]["228"]["recheck"] = {"at": NOW - 3600, "signature": "a" * 64, "pending": True}
        edit = AsyncMock()
        result = asyncio.run(self.revision.revise_recent(state, "silverpalace", ROUTE, [article], now=NOW,
            checkpoint=AsyncMock(return_value=True), render=AsyncMock(return_value=(self.pages(count=2), {})), edit=edit))
        self.assertTrue(result[0]["posted"]["228"]["recheck"]["pending"])
        edit.assert_not_awaited()
        for invalid in (False, 1, None, "true"):
            state["posted"]["228"]["recheck"]["pending"] = invalid
            with self.assertRaises(delivery.DeliveryHold):
                delivery._validate(state, "silverpalace", ROUTE)

    def test_id_only_compaction_preserves_unfinished_revision_until_confirmed(self):
        state, _ = self.fixture()
        state["posted"] = {str(i): {"messages": [str(100 + i)], "signature": "a" * 64} for i in range(1, 7)}
        state["posted"]["1"]["recheck"] = {"at": NOW, "signature": "b" * 64, "pending": True}
        state["posted"]["2"]["recheck"] = {"at": NOW, "signature": "b" * 64}  # fully confirmed
        before = copy.deepcopy(state)
        with patch.object(checkpoint_module, "_ID_ONLY_RETAIN", 1):
            packed = checkpoint_module.compact_completed_ids(state, "silverpalace", ROUTE)
            expanded = expand_completed(packed, "silverpalace", ROUTE)
            self.assertEqual(expanded["posted"]["1"], before["posted"]["1"])
            self.assertEqual(expanded["posted"]["2"], {"compacted": True, "messages": ["102"]})
            self.assertEqual(set(expanded["posted"]), set(before["posted"]))
            checkpoint_module._candidate_advance(before, expanded, allow_compaction=True)
            self.assertEqual(state, before)
            # Once repair is explicitly confirmed, its old receipt becomes normally
            # compactable; this protection is not an unbounded no-compaction mode.
            fixed = copy.deepcopy(state)
            fixed["posted"]["1"]["recheck"].pop("pending")
            repacked = checkpoint_module.compact_completed_ids(fixed, "silverpalace", ROUTE)
            self.assertEqual(expand_completed(repacked, "silverpalace", ROUTE)["posted"]["1"],
                             {"compacted": True, "messages": ["101"]})

    def test_reconciliation_rejects_remote_compaction_of_unfinished_revision(self):
        state, _ = self.fixture()
        state["posted"]["228"]["recheck"] = {"at": NOW, "signature": "b" * 64, "pending": True}
        damaged = copy.deepcopy(state)
        damaged["posted"]["228"] = {"compacted": True, "messages": ["100"]}
        with self.assertRaises(ValueError):
            checkpoint_module._candidate_advance(state, damaged, allow_compaction=True)
        routes = INITIAL_ROUTES | {"silverpalace": ROUTE, "nte": "d" * 16}
        base = {"schema": 1, "candidate_news_storage": "shared-v1", "candidate_news": {
            key: state if key == "silverpalace" else empty_record(key, route) for key, route in routes.items()}}
        remote = copy.deepcopy(base)
        # Model an old writer's already-packed, destructive v4 receipt.
        with patch.object(checkpoint_module, "_ID_ONLY_RETAIN", 0):
            remote["candidate_news"]["silverpalace"] = checkpoint_module.compact_completed_ids(
                {**state, "posted": {"228": {"messages": ["100"], "signature": "a" * 64}}}, "silverpalace", ROUTE)
        with self.assertRaises(ValueError):
            reconcile_shared_state(json.dumps(base), json.dumps(base), json.dumps(remote))

    def test_real_shared_checkpoint_preserves_revision_intent_across_id_only_archive_transition(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, remote = base / "work", base / "remote.git"
            root.mkdir()
            def git(*args):
                return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True, check=True).stdout.strip()
            git("init", "--bare", str(remote))
            git("init", "-b", "test")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            git("remote", "add", "origin", str(remote))
            state, article = self.fixture()
            state["posted"].update({str(i): {"messages": [str(1000 + i)], "signature": "a" * 64} for i in range(1, 6)})
            routes = INITIAL_ROUTES | {"silverpalace": ROUTE, "nte": "d" * 16}
            authority = {"schema": 1, "candidate_news_storage": "shared-v1", "youtube": {"keep": True}, "candidate_news": {
                key: state if key == "silverpalace" else empty_record(key, route) for key, route in routes.items()}}
            (root / "state").mkdir()
            (root / "state/state.json").write_text(json.dumps(authority))
            git("add", ".")
            git("commit", "-m", "synthetic authority before archive threshold")
            git("push", "origin", "test")
            async def exercise():
                ledger = ExperimentalSharedGitLedger(root, "test")
                self.assertTrue(await ledger.open())
                try:
                    async def checkpoint(snapshot):
                        return await ledger.checkpoint("silverpalace", snapshot)
                    edits = []
                    async def edit(mid, page):
                        actual = checkpoint_module._parse_shared_state(git("--git-dir", str(remote), "show", "test:state/state.json"))
                        self.assertEqual(actual["candidate_news"]["silverpalace"]["posted"]["228"]["recheck"],
                                         {"at": NOW + 1, "signature": "a" * 64, "pending": True})
                        edits.append(mid)
                        return SimpleNamespace(ok=False, status=500)  # repair must remain resumable
                    with self.assertRaises(SourceUnavailable):
                        await self.revision.revise_recent(state, "silverpalace", ROUTE, [article], now=NOW + 1,
                            checkpoint=checkpoint, render=AsyncMock(return_value=(self.pages(), {})), edit=edit,
                            max_ids=delivery.MAX_SHARED_IDS)
                    self.assertEqual(edits, ["100"])
                    actual_raw = json.loads(git("--git-dir", str(remote), "show", "test:state/state.json"))
                    self.assertEqual(actual_raw["candidate_news"]["silverpalace"]["version"], 4)
                    actual = checkpoint_module._parse_shared_state(json.dumps(actual_raw))
                    self.assertTrue(actual["candidate_news"]["silverpalace"]["posted"]["228"]["recheck"]["pending"])
                    self.assertEqual(actual["youtube"], authority["youtube"])
                finally:
                    await ledger.close()
            with patch.object(checkpoint_module, "_ID_ONLY_TRIGGER", 4), patch.object(checkpoint_module, "_ID_ONLY_RETAIN", 1):
                asyncio.run(exercise())


class GameLifecycleTests(unittest.TestCase):
    def test_retirement_wins_over_enabled_dates_filters_and_codes_only_and_reenable(self):
        from gamexpress.config import active_games, game_is_on
        from gamexpress.runner import active_code_games
        game = Game(key="future", name="Future", short="F", enabled=True, color=0, codes={"codes_only": True, "enabled": True})
        settings = load_settings({"ENABLE_GAMES": "future", "GAMES": "future", "DISCORD_WEBHOOK_CODES_FUTURE": HOOK})
        settings.games_filter = {"future"}
        for retired in ({"future"}, set()):
            with patch("gamexpress.lifecycle.retired_games", return_value=retired):
                self.assertEqual(game_is_on(game, settings), not retired)
                self.assertEqual(active_games({"future": game}, settings), [] if retired else [game])
                self.assertEqual(active_code_games([], {"future": game}, settings), [] if retired else [game])

    def test_youtube_and_candidates_make_no_requests_when_retired(self):
        from gamexpress.sources.youtube import Channel, configured_channels
        channel = Channel("future", "Future", "UC" + "a" * 22)
        settings = load_settings({"NEWS_CANDIDATES_BACKFILL": "1", "NEWS_GAMES": "silverpalace"})
        ctx = SimpleNamespace(settings=settings, active=True)
        with patch("gamexpress.lifecycle.retired_games", return_value={"future", "silverpalace"}):
            self.assertEqual(configured_channels([channel], {channel.webhook_secret: HOOK}), ())
            asyncio.run(runner.run_candidate_news(ctx))  # no authority/session/ledger required
            with self.assertRaises(delivery.DeliveryHold):
                asyncio.run(delivery.discover(None, "silverpalace"))
            result = asyncio.run(delivery.send_candidate_once(None, settings, "silverpalace", CandidateRevisionTests().pages()[0]))
            self.assertFalse(result.ok)

    def test_policy_rejects_duplicates_schema_typos_and_registry_removal(self):
        from gamexpress import lifecycle
        self.assertEqual(set(lifecycle.candidate_plan(delivery.SOURCES)["candidate_sources"]), delivery.SOURCES)
        with self.assertRaises(ValueError):
            lifecycle.candidate_plan(delivery.SOURCES - {"nte"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            for raw in ('{"schema":1,"schema":1}', '{"schema":true,"retired_games":[],"candidate_sources":[]}',
                        '{"schema":1,"retired_games":["nte","nte"],"candidate_sources":[]}',
                        '{"schema":1,"retired_games":["../nte"],"candidate_sources":[]}'):
                path.write_text(raw)
                with self.assertRaises(ValueError):
                    lifecycle.load_policy(path)

    def test_atomic_multi_source_plan_preserves_every_existing_slot_and_packed_record(self):
        from gamexpress.lifecycle import prepare_candidate_enrollment
        state = initialized_ledger(INITIAL_ROUTES) | {"candidate_news_storage": "shared-v1", "youtube": {"pending": "keep"}}
        state["candidate_news"].pop("burnnorblaze")
        state["candidate_news"].pop("nte")
        original = copy.deepcopy(state)
        result, missing = prepare_candidate_enrollment(json.dumps(state), INITIAL_ROUTES, delivery.SOURCES)
        self.assertEqual(missing, ("burnnorblaze", "nte"))
        for source in missing:
            self.assertEqual(result["candidate_news"].pop(source), empty_record(source, INITIAL_ROUTES[source]))
        self.assertEqual(result, original)
        for mutate in (lambda s: s.update(candidate_news_monitor_hold="123:1"),
                       lambda s: s["candidate_news"]["silverpalace"].update(route="f" * 16),
                       lambda s: s["candidate_news"].update(unknown={}),
                       lambda s: s.update(candidate_news={})):
            bad = copy.deepcopy(original)
            mutate(bad)
            with self.assertRaises(ValueError):
                prepare_candidate_enrollment(json.dumps(bad), INITIAL_ROUTES, delivery.SOURCES)

    def test_enrollment_stages_state_and_runtime_atomically_real_git_and_refuses_lost_source(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lifecycle_sync_test", ROOT / ".github/scripts/sync_prod.py")
        sync = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True, check=True).stdout.strip()
            git("init", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            state = initialized_ledger(INITIAL_ROUTES) | {"candidate_news_storage": "shared-v1", "youtube": {"keep": True}}
            state["candidate_news"].pop("nte")
            state["candidate_news"].pop("burnnorblaze")
            (root / "state").mkdir()
            path = root / "state/state.json"
            path.write_text(json.dumps(state))
            git("add", ".")
            git("commit", "-m", "existing authority")
            (root / "runtime.py").write_text("# reviewed runtime\n")
            git("add", "runtime.py")
            self.assertEqual(sync.stage_candidate_lifecycle(root, INITIAL_ROUTES, delivery.SOURCES), ["state/state.json"])
            self.assertEqual(git("diff", "--cached", "--name-only").splitlines(), ["runtime.py", "state/state.json"])
            git("commit", "-m", "atomic reviewed runtime and enrollment")
            self.assertEqual(sync.stage_candidate_lifecycle(root, INITIAL_ROUTES, delivery.SOURCES), [])
            self.assertEqual(json.loads(path.read_text())["youtube"], {"keep": True})
            lost = json.loads(path.read_text())
            lost["candidate_news"].pop("nte")
            path.write_text(json.dumps(lost))
            git("add", ".")
            git("commit", "-m", "synthetic accidental loss")
            with self.assertRaises(RuntimeError):
                sync.stage_candidate_lifecycle(root, INITIAL_ROUTES, delivery.SOURCES)
            self.assertEqual(git("diff", "--cached", "--name-only"), "")


    def test_production_sync_replans_atomic_enrollment_after_live_writer_race_and_dryrun_never_pushes(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lifecycle_race_test", ROOT / ".github/scripts/sync_prod.py")
        sync = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            seed, src, remote = base / "seed", base / "source", base / "remote.git"
            seed.mkdir()
            (src / "gamexpress").mkdir(parents=True)
            (src / "gamexpress/reviewed.py").write_text("# reviewed runtime\n")
            def git(*args):
                return subprocess.run(["git", *args], cwd=seed, text=True, capture_output=True, check=True).stdout.strip()
            git("init", "--bare", str(remote))
            git("init", "-b", "main")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            git("remote", "add", "origin", str(remote))
            state = initialized_ledger(INITIAL_ROUTES) | {"candidate_news_storage": "shared-v1", "codes": {"live_writer": 0}}
            state["candidate_news"].pop("nte")
            state["candidate_news"].pop("burnnorblaze")
            (seed / "state").mkdir()
            path = seed / "state/state.json"
            path.write_text(json.dumps(state))
            git("add", ".")
            git("commit", "-m", "existing authority")
            git("push", "origin", "main")
            run_git = sync._run_git
            pushes = []
            def boundary(args, **kwargs):
                if args[0] == "clone":
                    args = args[:-2] + [remote.as_uri(), args[-1]]
                elif args[0] == "push":
                    pushes.append(args)
                    if len(pushes) == 1:
                        # A live writer wins first, without the new source schema.
                        advanced = copy.deepcopy(state)
                        advanced["codes"]["live_writer"] = 1
                        path.write_text(json.dumps(advanced))
                        git("add", ".")
                        git("commit", "-m", "synthetic live monitor result")
                        git("push", "origin", "main")
                return run_git(args, **kwargs)
            stages = []
            def plan(clone, **kwargs):
                stages.append(json.loads(run_git(["show", "HEAD:state/state.json"], cwd=clone).stdout)["codes"]["live_writer"])
                return sync.stage_candidate_lifecycle(clone, INITIAL_ROUTES, delivery.SOURCES)
            kwargs = {"src_root": src, "target_repo": "synthetic/authority", "token": "fake-token", "source_sha": "1" * 40}
            with (patch.object(sync, "_run_git", side_effect=boundary),
                  patch.object(sync, "stage_reviewed_lifecycle", side_effect=plan),
                  patch.object(sync.time, "sleep"), contextlib.redirect_stdout(io.StringIO())):
                before = git("--git-dir", str(remote), "rev-parse", "main")
                dry = sync.sync_remote_repo(**kwargs, dry_run=True)
                self.assertEqual(dry["status"], "dry-run")
                self.assertFalse(pushes)
                self.assertEqual(git("--git-dir", str(remote), "rev-parse", "main"), before)
                result = sync.sync_remote_repo(**kwargs)
            self.assertEqual(result["status"], "synced")
            self.assertEqual(stages, [0, 0, 1])  # dry-run, raced plan, fresh plan
            self.assertEqual(len(pushes), 2)
            after = json.loads(git("--git-dir", str(remote), "show", "main:state/state.json"))
            self.assertEqual(after["codes"], {"live_writer": 1})
            self.assertEqual(set(after["candidate_news"]), delivery.SOURCES)
            self.assertEqual(git("--git-dir", str(remote), "diff-tree", "--no-commit-id", "--name-only", "-r", "main").splitlines(),
                             ["gamexpress/reviewed.py", "state/state.json"])



if __name__ == "__main__":
    unittest.main()
