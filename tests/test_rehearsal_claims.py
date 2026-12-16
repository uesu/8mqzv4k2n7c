"""Offline claim storage, transport crash boundaries and workflow trust tests."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import rehearsal_claims as claims  # noqa: E402
import yaml  # noqa: E402


@contextmanager
def store_fixture():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        remote, work = root / "remote.git", root / "work"
        claims.git("init", "-q", "--bare", str(remote))
        claims.git("clone", "-q", str(remote), str(work))
        yield claims.ClaimStore(work), remote


class StorageTests(unittest.TestCase):
    def test_consecutive_parallel_replay_crash_ambiguous_fake_transport_end_to_end(self):
        # Real subprocess git against a local bare origin, no mocked atomicity.
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            claims.rehearse()
        self.assertIn("same-key/same-run/distinct-key contention", out.getvalue())
        self.assertIn("ambiguous transport held; no retry", out.getvalue())

    def test_live_scenarios_against_local_origin_without_discord_or_network(self):
        # Exercise the exact --live code path before any real GitHub dispatch.
        with store_fixture() as (s, _), patch.dict(os.environ, {"GITHUB_RUN_ID": "fixture185"}), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            claims.rehearse(s.root)
            self.assertIn("live ambiguous hold + interrupted claim", out.getvalue())
            self.assertEqual(s.read("rehearsal-fixture185-one")["status"], "sent")
            self.assertEqual(s.read("rehearsal-fixture185-ambiguous")["status"], "held")
            self.assertEqual(s.read("rehearsal-fixture185-interrupted")["status"], "claimed")

    def test_no_force_or_code_branch_push_and_immutable_terminal_records(self):
        with store_fixture() as (s, remote):
            with self.assertRaises(claims.ClaimError):
                claims.ClaimStore(s.root, branch="main")
            for bad in ("../key", "", "KEY", "/key", "a/b", "a\n"):
                with self.assertRaises(claims.ClaimError):
                    s.claim(bad, run_id="1")
            s.claim("key", run_id="1")
            s.transition("key", run_id="1", status="held")
            before = s.audit("key")
            self.assertEqual(len(before), 2)
            self.assertFalse(s.transition("key", run_id="1", status="held")[1])
            for run in ("1", "2"):
                with self.assertRaises(claims.HeldClaim):
                    s.claim("key", run_id=run)
            with self.assertRaises(claims.HeldClaim):
                s.transition("key", run_id="1", status="sent")
            self.assertEqual(before, s.audit("key"))
            refs = claims.git("for-each-ref", "--format=%(refname)", cwd=remote).stdout.decode().split()
            self.assertEqual(refs, ["refs/heads/rehearsal-claims"])

    def test_corrupt_or_unknown_record_never_replaced(self):
        with store_fixture() as (s, _):
            s.claim("key", run_id="1")
            with s.mirror() as work:
                r = s.record(work, "key")
                r["status"] = "unknown"
                self.assertTrue(s.publish(work, "key", r))
            with self.assertRaises(claims.ClaimError):
                s.claim("key", run_id="1")
            with self.assertRaises(claims.ClaimError):
                s.transition("key", run_id="1", status="sent")

    def test_unreadable_remote_fails_closed_and_does_not_call_transport(self):
        with store_fixture() as (s, _), patch.object(
            claims, "git", return_value=subprocess.CompletedProcess([], 128, b"", b"")
        ), self.assertRaises(claims.ClaimError):
            claims.deliver_once(s, "key", "1", lambda: self.fail("transport called"))

    def test_push_failure_and_ambiguous_ack_never_authorize_send(self):
        with store_fixture() as (s, _):
            with patch.object(s, "publish", return_value=False), self.assertRaises(claims.ClaimError):
                claims.deliver_once(s, "key", "1", lambda: self.fail("transport called"))
            # The server accepts the claim but its acknowledgement is lost.
            publish = s.publish
            def lost_ack(work, key, record):
                self.assertTrue(publish(work, key, record))
                return False
            with patch.object(s, "publish", side_effect=lost_ack):
                self.assertEqual(claims.deliver_once(s, "key", "1",
                                                   lambda: self.fail("transport called")), "claimed")
            self.assertEqual(len(s.audit("key")), 1)

    def test_death_after_send_and_failed_terminal_persistence_block_resend(self):
        with store_fixture() as (s, _):
            calls = []
            with patch.object(s, "transition", side_effect=claims.ClaimError("storage down")), self.assertRaises(
                claims.ClaimError
            ):
                claims.deliver_once(s, "key", "1", lambda: calls.append("accepted") or True)
            self.assertEqual(s.read("key")["status"], "claimed")
            self.assertEqual(claims.deliver_once(s, "key", "1", lambda: calls.append("BAD")), "claimed")
            with self.assertRaises(claims.AlreadyClaimed):
                claims.deliver_once(s, "key", "2", lambda: calls.append("BAD"))
            self.assertEqual(calls, ["accepted"])

    def test_process_death_before_or_after_request_is_not_resumable(self):
        with store_fixture() as (s, _):
            def killed():
                raise SystemExit("simulated process kill after request boundary")
            with self.assertRaises(SystemExit):
                claims.deliver_once(s, "key", "1", killed)
            self.assertEqual(claims.deliver_once(s, "key", "1",
                                               lambda: self.fail("resend")), "claimed")

    def test_nonconfirmed_transport_results_are_held_not_success(self):
        with store_fixture() as (s, _):
            for i, response in enumerate((None, False, {"partial": True})):
                with self.assertRaises(claims.HeldClaim):
                    claims.deliver_once(s, f"key-{i}", "1", lambda response=response: response)
                self.assertEqual(s.read(f"key-{i}")["status"], "held")

    def test_private_execute_rejects_untrusted_refs_and_nonmanual_reruns(self):
        env = {"GITHUB_REPOSITORY": "uesu/Game-Express", "GITHUB_REF": "refs/heads/main",
               "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1"}
        for k, v in (("GITHUB_REPOSITORY", "fork/repo"), ("GITHUB_REF", "refs/heads/feature"),
                     ("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_RUN_ATTEMPT", "2")):
            with patch.dict(os.environ, {**env, k: v}, clear=True), patch.object(claims, "ClaimStore") as store:
                with self.assertRaises(claims.ClaimError):
                    claims.execute_private(ROOT, "nte-completion-dedicated")
                store.assert_not_called()

    def test_retired_private_profiles_cannot_claim_or_send_even_with_trusted_context(self):
        env = {"GITHUB_REPOSITORY": "uesu/Game-Express", "GITHUB_REF": "refs/heads/main",
               "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1", "CLAIMS_TOKEN": "fixture"}
        for profile in ("feature3-post", "feature3-expanded-post", "nte-thumbnail-post",
                        "candidate-private-post", "silver-dedup-private"):
            with self.subTest(profile=profile), patch.dict(os.environ, env, clear=True), \
                    patch.object(claims, "ClaimStore") as store, patch.object(subprocess, "run") as request, \
                    self.assertRaises(claims.ClaimError):
                claims.execute_private(ROOT, profile)
            store.assert_not_called()
            request.assert_not_called()

    def test_private_execute_uses_fixed_script_and_strips_claim_credentials(self):
        with store_fixture() as (s, _):
            env = {"GITHUB_REPOSITORY": "uesu/Game-Express", "GITHUB_REF": "refs/heads/main",
                   "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1",
                   "GITHUB_RUN_ID": "1", "CLAIMS_TOKEN": "synthetic-fixture-not-a-secret"}
            actual_run = subprocess.run
            deliveries = []
            def run(argv, **kwargs):
                if argv[0] == sys.executable:
                    deliveries.append((argv, kwargs))
                    return subprocess.CompletedProcess(argv, 0)
                return actual_run(argv, **kwargs)
            with patch.dict(os.environ, env, clear=True), patch.object(claims, "ClaimStore", return_value=s), \
                    patch.object(subprocess, "run", side_effect=run), patch("sys.stdout", new_callable=io.StringIO):
                claims.execute_private(ROOT, "nte-completion-dedicated")
            self.assertEqual(len(deliveries), 1)
            argv, opts = deliveries[0]
            self.assertEqual(argv, [sys.executable, str(ROOT / "tools/nte_dedicated_completion_delivery.py")])
            self.assertNotIn("CLAIMS_TOKEN", opts["env"])
            self.assertFalse(any(k.startswith("GIT_CONFIG_") for k in opts["env"]))
            self.assertEqual(s.read("private-nte-completion-dedicated-v1")["status"], "sent")


    def test_nte_dedicated_profile_claims_once_and_preserves_main_guards(self):
        with store_fixture() as (s, _):
            env = {"GITHUB_REPOSITORY": "uesu/Game-Express", "GITHUB_REF": "refs/heads/main",
                   "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1",
                   "GITHUB_RUN_ID": "44", "CLAIMS_TOKEN": "synthetic-fixture-not-a-secret"}
            actual_run = subprocess.run
            deliveries = []
            def run(argv, **kwargs):
                if argv[0] == sys.executable:
                    deliveries.append((argv, kwargs))
                    return subprocess.CompletedProcess(argv, 0)
                return actual_run(argv, **kwargs)
            with patch.dict(os.environ, env, clear=True), patch.object(claims, "ClaimStore", return_value=s), \
                    patch.object(subprocess, "run", side_effect=run), patch("sys.stdout", new_callable=io.StringIO):
                claims.execute_private(ROOT, "nte-completion-dedicated")
                os.environ["CLAIMS_TOKEN"] = "synthetic-fixture-not-a-secret"
                claims.execute_private(ROOT, "nte-completion-dedicated")  # replay is read-only
            self.assertEqual(len(deliveries), 1)
            argv, opts = deliveries[0]
            self.assertEqual(argv, [sys.executable, str(ROOT / "tools/nte_dedicated_completion_delivery.py")])
            self.assertEqual(opts["env"]["REHEARSAL_CLAIM_PROFILE"], "nte-completion-dedicated")
            self.assertNotIn("CLAIMS_TOKEN", opts["env"])
            self.assertFalse(any(k.startswith("GIT_CONFIG_") for k in opts["env"]))
            self.assertEqual(s.read("private-nte-completion-dedicated-v1")["status"], "sent")
            self.assertEqual(len(s.audit("private-nte-completion-dedicated-v1")), 2)


class ProductionSyncTests(unittest.TestCase):
    def test_shared_hold_blocks_sync_and_push_race_but_successful_monitor_unblocks_it(self):
        for scenario in ("held", "released", "push-race"):
            with self.subTest(scenario=scenario):
                self._check_sync_scenario(scenario)

    def _check_sync_scenario(self, scenario):
        import sync_prod

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            remote, writer, src = base / "remote.git", base / "writer", base / "src"
            claims.git("init", "-q", "--bare", str(remote))
            claims.git("init", "-q", "-b", "test", str(writer))
            claims.git("-C", str(writer), "config", "user.name", "fixture")
            claims.git("-C", str(writer), "config", "user.email", "fixture@example.invalid")
            (writer / "state").mkdir()
            (writer / "gamexpress").mkdir()
            (writer / "gamexpress/runtime.py").write_text("original runtime")
            state = {"candidate_news_storage": "shared-v1", "news": {"preserve": "posted"}}
            if scenario != "push-race":
                state["candidate_news_monitor_hold"] = "123:1"
            state_path = writer / "state/state.json"

            def commit_state(message):
                state_path.write_text(json.dumps(state))
                claims.git("-C", str(writer), "add", ".")
                claims.git("-C", str(writer), "commit", "-qm", message)
                claims.git("-C", str(writer), "push", "-q", "origin", "HEAD:test")

            claims.git("-C", str(writer), "remote", "add", "origin", str(remote))
            commit_state("initial")
            (src / "gamexpress").mkdir(parents=True)
            (src / "gamexpress/runtime.py").write_text("new runtime")
            original_git = sync_prod._run_git
            pushes, sleeps = [], []

            def run_git(args, **kwargs):
                args = list(args)
                if args[0] == "clone":
                    # Only replace the network boundary; all clone/fetch/reset,
                    # commit and fast-forward push decisions use real local git.
                    args[-2] = str(remote)
                if args[0] == "push":
                    pushes.append(args)
                    if scenario == "push-race" and len(pushes) == 1:
                        state["candidate_news_monitor_hold"] = "123:1"
                        commit_state("monitor acquires hold after sync clone")
                return original_git(args, **kwargs)

            def sleep(seconds):
                sleeps.append(seconds)
                if scenario == "released" and "candidate_news_monitor_hold" in state:
                    del state["candidate_news_monitor_hold"]
                    state["news"]["confirmed-during-wait"] = "message-id"
                    commit_state("monitor persists and clears its own hold")

            with patch.object(sync_prod, "_run_git", side_effect=run_git), \
                    patch.object(sync_prod, "SHARED_MONITOR_WAIT_ATTEMPTS", 2), \
                    patch.object(sync_prod.time, "sleep", side_effect=sleep), \
                    patch("sys.stdout", new_callable=io.StringIO):
                kwargs = {"src_root": src, "target_repo": "fixture/prod", "branch": "test",
                          "token": "", "dry_run": False, "source_repo": "fixture/source"}
                # A local fixture is not GitHub authentication: permit clone with
                # a dummy token but never actually use it for any HTTP request.
                kwargs["token"] = "fixture-unused"
                if scenario == "released":
                    self.assertEqual(sync_prod.sync_remote_repo(**kwargs)["status"], "synced")
                else:
                    with self.assertRaisesRegex(RuntimeError, "No deployment was pushed"):
                        sync_prod.sync_remote_repo(**kwargs)
            self.assertTrue(sleeps)
            self.assertEqual(len(pushes), 0 if scenario == "held" else 1)
            self.assertEqual(json.loads(claims.git("--git-dir", str(remote), "show", "test:state/state.json").stdout), state)
            runtime = claims.git("--git-dir", str(remote), "show", "test:gamexpress/runtime.py").stdout.decode()
            self.assertEqual(runtime, "new runtime" if scenario == "released" else "original runtime")

    def test_monitor_workflow_permission_failure_never_pushes_partial_runtime(self):
        """A monitor update is atomic with its runtime; unrelated CI-only fallback survives."""
        import sync_prod

        for workflow in ("game_express.yml", "ci.yml"):
            with self.subTest(workflow=workflow), tempfile.TemporaryDirectory() as td:
                base = Path(td)
                remote, writer, src = base / "remote.git", base / "writer", base / "src"
                claims.git("init", "-q", "--bare", str(remote))
                claims.git("init", "-q", "-b", "test", str(writer))
                claims.git("-C", str(writer), "config", "user.name", "fixture")
                claims.git("-C", str(writer), "config", "user.email", "fixture@example.invalid")
                rel = ".github/workflows/" + workflow
                for root, content in ((writer, "original"), (src, "new")):
                    (root / "gamexpress").mkdir(parents=True)
                    (root / "gamexpress/runtime.py").write_text(content + " runtime")
                    (root / rel).parent.mkdir(parents=True)
                    (root / rel).write_text("name: " + content + " workflow\n")
                (writer / "state").mkdir()
                state = b'{"candidate_news_storage":"shared-v1","news":{"preserve":"posted"}}'
                (writer / "state/state.json").write_bytes(state)
                claims.git("-C", str(writer), "add", ".")
                claims.git("-C", str(writer), "commit", "-qm", "initial")
                claims.git("-C", str(writer), "remote", "add", "origin", str(remote))
                claims.git("-C", str(writer), "push", "-q", "origin", "HEAD:test")
                before = claims.git("--git-dir", str(remote), "rev-parse", "test").stdout
                original_git = sync_prod._run_git
                pushes = []

                def run_git(args, *, _remote=remote, _pushes=pushes, _git=original_git, **kwargs):
                    args = list(args)
                    if args[0] == "clone":
                        args[-2] = str(_remote)
                    if args[0] == "push":
                        _pushes.append(args)
                        if len(_pushes) == 1:
                            return subprocess.CompletedProcess(args, 1, "", "refusing to allow a token without workflow scope")
                    return _git(args, **kwargs)

                with patch.object(sync_prod, "_run_git", side_effect=run_git), \
                        patch("sys.stdout", new_callable=io.StringIO):
                    kwargs = {"src_root": src, "target_repo": "fixture/prod", "branch": "test",
                              "token": "fixture-unused", "source_repo": "fixture/source"}
                    if workflow == "game_express.yml":
                        with self.assertRaisesRegex(RuntimeError, "monitor workflow.*No deployment was pushed"):
                            sync_prod.sync_remote_repo(**kwargs)
                        self.assertEqual(len(pushes), 1)
                        self.assertEqual(claims.git("--git-dir", str(remote), "rev-parse", "test").stdout, before)
                        expected = "original runtime"
                    else:
                        result = sync_prod.sync_remote_repo(**kwargs)
                        self.assertEqual(result["status"], "synced")
                        self.assertEqual(result["skipped_workflows"], [rel])
                        self.assertEqual(len(pushes), 2)
                        expected = "new runtime"
                self.assertEqual(claims.git("--git-dir", str(remote), "show", "test:gamexpress/runtime.py").stdout.decode(), expected)
                self.assertEqual(claims.git("--git-dir", str(remote), "show", "test:" + rel).stdout.decode(), "name: original workflow\n")
                self.assertEqual(claims.git("--git-dir", str(remote), "show", "test:state/state.json").stdout, state)

    def test_sync_hold_reader_rejects_malformed_committed_state_without_exposing_it(self):
        import sync_prod

        invalid = ('{"candidate_news_monitor_hold":"secret-invalid"}',
                   '{"candidate_news_monitor_hold":null}',
                   '{"candidate_news_storage":"shared-v1","candidate_news_monitor_hold":"1:1",'
                   '"candidate_news_monitor_hold":"2:1"}', '["secret-invalid"]', 'not-json-secret')
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            claims.git("init", "-q", str(repo))
            path = repo / "state/state.json"
            path.parent.mkdir()
            for value in invalid:
                path.write_text(value)
                claims.git("-C", str(repo), "add", ".")
                claims.git("-C", str(repo), "-c", "user.name=fixture", "-c",
                           "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
                with self.assertRaisesRegex(RuntimeError, "malformed") as caught:
                    sync_prod._committed_monitor_held(repo)
                self.assertNotIn("secret", str(caught.exception))


class WorkflowTests(unittest.TestCase):
    def load(self, filename):
        return yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())

    def named_monitor_environment(self, credentials, variables=None):
        import re

        declared = self.load("game_express.yml")["jobs"]["monitor"]["env"]
        result = {"GE_VARS_JSON": json.dumps(variables or {})}
        for name, expression in declared.items():
            match = re.fullmatch(r"\$\{\{ secrets\.([A-Z0-9_]+) \}\}", str(expression))
            if match:
                self.assertEqual(name, match[1])
                result[name] = credentials.get(match[1], "")
        return result

    def test_monitor_secret_inventory_is_explicit_complete_and_excludes_unrelated_credentials(self):
        import re

        from gamexpress.candidate_news_delivery import SOURCES
        from gamexpress.config import FEATURES, _game_aliases, load_settings, slug

        env = self.load("game_express.yml")["jobs"]["monitor"]["env"]
        self.assertNotIn("GE_SECRETS_JSON", env)
        self.assertNotIn("toJSON(secrets)", json.dumps(self.load("game_express.yml")))
        aliases = _game_aliases()
        slugs = {slug(k) for k in set(aliases) | SOURCES}
        slugs.update(slug(a) for group in aliases.values() for a in group)
        expected = {"DISCORD_WEBHOOK_URL", "DISCORD_WEBHOOK_SCHEDULE", "DISCORD_WEBHOOK_CODES",
                    "DISCORD_WEBHOOK_BETA", "DISCORD_WEBHOOK_SCHEDULE_MIRROR", "DISCORD_WEBHOOK_CODES_MIRROR",
                    "NITTER_RSS_TOKEN", "REDDIT_FEED_TOKEN", "DISCORD_BOT_TOKEN", "DISCORD_GUILD_ID",
                    "NEWS_CANDIDATES_LEDGER_TOKEN", "FORCE_WEBHOOK", "YOUTUBE_API_KEY"}
        expected.update(f"DISCORD_WEBHOOK_{f.upper()}_{g}" for f in FEATURES if f != "youtube" for g in slugs)
        expected.update(f"DISCORD_WEBHOOK_{f}_MIRROR_{g}" for f in ("SCHEDULE", "CODES") for g in slugs)
        from gamexpress.sources.youtube import load_channels

        expected.update(c.webhook_secret for c in load_channels() if not c.events_only)
        actual = {k for k, v in env.items() if "secrets" in str(v).lower()}
        self.assertEqual(actual, expected)
        for name in expected:
            self.assertEqual(env[name], "${{ secrets." + name + " }}")
        for expression in env.values():
            if "secrets" in str(expression).lower():
                self.assertTrue(re.fullmatch(r"\$\{\{ secrets\.[A-Z0-9_]+ \}\}", expression))
        unrelated = {"BUMP_PAT": "never-export-bump", "PROD_SYNC_PAT": "never-export-sync",
                     "SOME_FUTURE_ADMIN_SECRET": "never-export-future", "github_token": "never-export-auto"}
        runtime = self.named_monitor_environment(unrelated, {"PING_SCHEDULE": "123456789012345678"})
        settings = load_settings(runtime)
        for name, value in unrelated.items():
            self.assertNotIn(name, runtime)
            self.assertNotIn(name, settings.env)
            self.assertNotIn(value, json.dumps(runtime))
        self.assertEqual(settings.ping("schedule", "zzz").roles, ["123456789012345678"])

    def test_named_monitor_credentials_reach_actual_routing_and_readers_without_json_secret_blob(self):
        from gamexpress.candidate_news_delivery import SOURCES, destination
        from gamexpress.config import FEATURES, _game_aliases, load_settings

        hook = "https://discord.com/api/webhooks/100000000000000001/fixture_token_1234567890"
        aliases = _game_aliases()
        for game in set(aliases) | SOURCES:
            for feature in FEATURES:
                if feature == "youtube":
                    continue  # canonical manifest routes only, covered by Feature 6 tests
                for suffix in [game.upper(), *aliases.get(game, [])]:
                    name = f"DISCORD_WEBHOOK_{feature.upper()}_{suffix}"
                    settings = load_settings(self.named_monitor_environment({name: hook}))
                    self.assertEqual(settings.webhook_source(feature, game), (name, hook))
                if feature in ("schedule", "codes"):
                    for suffix in [game.upper(), *aliases.get(game, [])]:
                        name = f"DISCORD_WEBHOOK_{feature.upper()}_MIRROR_{suffix}"
                        settings = load_settings(self.named_monitor_environment({name: hook}))
                        self.assertEqual(settings.mirror_webhook_source(feature, game), (name, hook))
        for source in SOURCES:
            settings = load_settings(self.named_monitor_environment({f"DISCORD_WEBHOOK_NEWS_{source.upper()}": hook}))
            self.assertEqual(destination(settings, source)[0], hook)
        settings = load_settings(self.named_monitor_environment({
            "NITTER_RSS_TOKEN": "fixture-nitter", "REDDIT_FEED_TOKEN": "fixture-reddit",
            "DISCORD_BOT_TOKEN": "fixture-intake-reader", "NEWS_CANDIDATES_LEDGER_TOKEN": "fixture-ledger",
        }, {"INTAKE_CHANNEL_ID": "123456789012345678", "INTAKE_READER": "primary"}))
        self.assertEqual(settings.nitter_token, "fixture-nitter")
        self.assertEqual(settings.reddit_token, "fixture-reddit")
        self.assertEqual(settings.discord_bot_token, "fixture-intake-reader")
        self.assertEqual(settings.intake_channel_id, "123456789012345678")
        self.assertEqual(settings.intake_reader, "primary")
        self.assertEqual(settings.env["NEWS_CANDIDATES_LEDGER_TOKEN"], "fixture-ledger")

    def test_named_monitor_credentials_preserve_precedence_fallbacks_and_dedicated_route_isolation(self):
        from gamexpress.config import load_settings

        hook = "https://discord.com/api/webhooks/100000000000000001/fixture_token_1234567890"
        credentials = {"DISCORD_WEBHOOK_SCHEDULE_GENSHIN": hook,
                       "DISCORD_WEBHOOK_SCHEDULE_GI": "alias-fallback", "DISCORD_WEBHOOK_SCHEDULE": "shared",
                       "DISCORD_WEBHOOK_URL": "catch-all", "DISCORD_WEBHOOK_SCHEDULE_MIRROR": "mirror"}
        settings = load_settings(self.named_monitor_environment(credentials,
                                 {"DISCORD_WEBHOOK_SCHEDULE_GENSHIN": "variable-must-not-override-secret"}))
        self.assertEqual(settings.webhook_source("schedule", "genshin"), ("DISCORD_WEBHOOK_SCHEDULE_GENSHIN", hook))
        self.assertEqual(settings.webhook("schedule", "zzz"), "shared")
        self.assertEqual(settings.webhook("codes", "zzz"), "catch-all")
        self.assertEqual(settings.mirror_webhook_source("schedule", "zzz"), ("DISCORD_WEBHOOK_SCHEDULE_MIRROR", "mirror"))
        del credentials["DISCORD_WEBHOOK_SCHEDULE_GENSHIN"]
        self.assertEqual(load_settings(self.named_monitor_environment(credentials)).webhook("schedule", "genshin"), "alias-fallback")
        for feature in ("news", "maintenance", "beta"):
            self.assertIsNone(settings.webhook(feature, "zzz"))
            self.assertEqual(settings.mirror_webhook_source(feature, "zzz"), ("", None))
        credentials["FORCE_WEBHOOK"] = "forced-test"
        settings = load_settings(self.named_monitor_environment(credentials))
        self.assertEqual(settings.webhook("schedule", "zzz"), "forced-test")
        self.assertEqual(settings.mirror_webhook_source("schedule", "zzz"), ("", None))
        self.assertIsNone(settings.webhook("news", "zzz"))
        for name in ("DISCORD_WEBHOOK_BETA_ZZZ", "DISCORD_WEBHOOK_BETA", "DISCORD_WEBHOOK_NEWS_ZZZ"):
            self.assertEqual(load_settings(self.named_monitor_environment({name: hook})).webhook("beta", "zzz"), hook)

    def test_cutover_keeps_exact_verified_live_monitor_protocol(self):
        new = self.load("game_express.yml")
        self.assertEqual(new["name"], "Game-Express Live Monitor")
        self.assertEqual(set(new[True]), {"workflow_dispatch"})
        self.assertEqual(new["concurrency"]["group"], "game-express-${{ github.ref }}")
        self.assertFalse(new["concurrency"]["cancel-in-progress"])
        for retired in ("monitor.yml", "workflow_execution_probe.yml"):
            self.assertFalse((ROOT / ".github/workflows" / retired).exists())
        from gamexpress.candidate_news_recovery import (
            SHARED_MONITOR_PROTOCOL_SHA256,
            _shared_monitor_protocol,
        )
        text = (ROOT / ".github/workflows/game_express.yml").read_text()
        self.assertEqual(_shared_monitor_protocol(text), SHARED_MONITOR_PROTOCOL_SHA256)

    def test_cutover_recovery_requires_committed_active_endpoint_not_legacy_or_worktree(self):
        from gamexpress.candidate_news_recovery import _shared_monitor_ready

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            claims.git("init", "-q", str(root))
            claims.git("-C", str(root), "config", "user.name", "Test")
            claims.git("-C", str(root), "config", "user.email", "test@example.invalid")
            workflows = root / ".github/workflows"
            workflows.mkdir(parents=True)
            legacy = workflows / "monitor.yml"
            active = workflows / "game_express.yml"
            text = (ROOT / ".github/workflows/game_express.yml").read_text()
            legacy.write_text(text)
            claims.git("-C", str(root), "add", ".")
            claims.git("-C", str(root), "commit", "-qm", "legacy only")
            self.assertFalse(_shared_monitor_ready(root))
            active.write_text(text)
            self.assertFalse(_shared_monitor_ready(root))  # uncommitted file is not authority
            claims.git("-C", str(root), "add", ".")
            claims.git("-C", str(root), "commit", "-qm", "active committed")
            self.assertTrue(_shared_monitor_ready(root))
            active.write_text(text.replace("candidate_news_checkpoint publish", "unsafe"))
            claims.git("-C", str(root), "add", ".")
            claims.git("-C", str(root), "commit", "-qm", "incompatible active; legacy still good")
            self.assertFalse(_shared_monitor_ready(root))

    def test_cutover_sync_retires_only_reviewed_endpoints_and_preserves_state(self):
        import sync_prod

        relative = ".github/workflows/game_express.yml"
        retired = ".github/workflows/workflow_execution_probe.yml"
        self.assertIn(relative, sync_prod.SYNC_WORKFLOW_FILES)
        self.assertNotIn(retired, sync_prod.SYNC_WORKFLOW_FILES)
        self.assertEqual(set(sync_prod.RETIRED_WORKFLOW_FILES),
                         {retired, ".github/workflows/monitor.yml"})
        self.assertNotIn(".github/workflows/monitor.yml", sync_prod.SYNC_WORKFLOW_FILES)
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "source", Path(td) / "prod"
            (src / ".github/workflows").mkdir(parents=True)
            (dst / ".github/workflows").mkdir(parents=True)
            (src / relative).write_bytes((ROOT / relative).read_bytes())
            (dst / retired).write_text("retired diagnostic")
            monitor = dst / ".github/workflows/monitor.yml"
            monitor.write_bytes(b"existing-live-monitor\n")
            unrelated = dst / ".github/workflows/operator.yml"
            unrelated.write_bytes(b"unrelated production workflow\n")
            (dst / "state").mkdir()
            state = dst / "state/state.json"
            held = b'{"candidate_news_monitor_hold":"46607544026:1"}\n'
            state.write_bytes(held)
            # No workflow scope means neither installing nor deleting workflows.
            skipped = sync_prod.sync_tree(src, dst, include_workflows=False)
            self.assertEqual(skipped["updated"], [])
            self.assertEqual(skipped["removed"], [])
            self.assertTrue((dst / retired).exists())
            changed = sync_prod.sync_tree(src, dst)
            self.assertEqual(changed["updated"], [relative])
            self.assertEqual(set(changed["removed"]), {retired, ".github/workflows/monitor.yml"})
            self.assertFalse((dst / retired).exists())
            self.assertEqual((dst / relative).read_bytes(), (src / relative).read_bytes())
            self.assertFalse(monitor.exists())
            self.assertEqual(unrelated.read_bytes(), b"unrelated production workflow\n")
            self.assertEqual(state.read_bytes(), held)
            again = sync_prod.sync_tree(src, dst)
            self.assertEqual(again["updated"], [])
            self.assertEqual(again["removed"], [])

    def test_reviewed_retirements_are_staged_for_production_not_silently_restored(self):
        import sync_prod

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            claims.git("init", "-q", str(repo))
            retired = sorted(sync_prod.RETIRED_WORKFLOW_FILES)
            for relative in retired:
                path = repo / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("retired endpoint")
            claims.git("-C", str(repo), "add", ".")
            claims.git("-C", str(repo), "-c", "user.name=fixture", "-c",
                       "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
            for relative in retired:
                (repo / relative).unlink()
            self.assertEqual(sorted(sync_prod._stage_and_verify(repo)), retired)
            for relative in retired:
                self.assertFalse((repo / relative).exists())

    def test_actual_persistence_summary_distinguishes_preflight_from_failed_publication(self):
        job = self.load("game_express.yml")["jobs"]["monitor"]
        step = next(s for s in job["steps"] if s.get("name") == "Summarize live state persistence")
        self.assertEqual(step["env"]["PREFLIGHT_OUTCOME"], "${{ steps.state_mode.outcome }}")
        self.assertEqual(step["env"]["LIVE_OUTCOME"], "${{ steps.run.outcome }}")
        self.assertEqual(step["env"]["PERSIST_OUTCOME"], "${{ steps.persist_state.outcome }}")
        self.assertEqual(step["env"]["PERSIST_RESULT"], "${{ steps.persist_state.outputs.result }}")
        for preflight, live, persistence, result, expected in (
            ("failure", "skipped", "skipped", "", "not attempted — live state preflight"),
            ("success", "skipped", "skipped", "", "not attempted — live run did not start"),
            ("success", "success", "failure", "", "failed — inspect the state persistence step"),
            ("success", "success", "success", "pushed", "committed and pushed"),
            ("success", "success", "success", "unchanged", "no staged changes observed"),
            ("success", "failure", "cancelled", "", "cancelled — repository persistence not confirmed"),
        ):
            with self.subTest(preflight=preflight, persistence=persistence), tempfile.TemporaryDirectory() as td:
                summary = Path(td) / "summary.md"
                env = {**os.environ, "PREFLIGHT_OUTCOME": preflight, "LIVE_OUTCOME": live,
                       "PERSIST_OUTCOME": persistence, "PERSIST_RESULT": result,
                       "GITHUB_STEP_SUMMARY": str(summary)}
                subprocess.run(["bash", "-eu", "-c", step["run"]], env=env,
                               check=True, capture_output=True, timeout=10)
                self.assertIn(expected, summary.read_text())

    def test_ci_late_old_run_cannot_cancel_new_head_and_required_job_still_runs(self):
        ci = self.load("ci.yml")
        group = ci["concurrency"]["group"]
        self.assertIn("github.event.pull_request.head.sha || github.sha", group)
        self.assertIn("pull_request", ci[True])
        self.assertNotIn("if", ci["jobs"]["test"])
        self.assertNotIn("continue-on-error", ci["jobs"]["test"])
        # GitHub keys concurrency by exact resolved group, independent of start order.
        def resolved(sha):
            return group.replace("${{ github.workflow }}", "CI").replace(
                "${{ github.event.pull_request.number || github.ref }}", "185").replace(
                "${{ github.event.pull_request.head.sha || github.sha }}", sha)
        self.assertNotEqual(resolved("old-approved-late"), resolved("new-current-head"))
        self.assertEqual(resolved("current"), resolved("current"))
        self.assertNotIn("pull_request_target", ci[True])

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_nte_dedicated_profile_preflights_before_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        job = workflow["jobs"]["nte-completion-dedicated"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        steps = job["steps"]
        runs = [step.get("run", "") for step in steps]
        preview = next(i for i, cmd in enumerate(runs) if "nte_dedicated_completion_delivery.py --preview" in cmd)
        route = next(i for i, cmd in enumerate(runs) if "nte_dedicated_completion_delivery.py --check-route" in cmd)
        claim = next(i for i, cmd in enumerate(runs) if "rehearsal_claims.py execute nte-completion-dedicated" in cmd)
        self.assertLess(preview, claim)
        self.assertLess(route, claim)
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_zzz34_pair_profile_preflights_before_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        job = workflow["jobs"]["zzz34-pair-dedicated"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        steps = job["steps"]
        runs = [step.get("run", "") for step in steps]
        preview = next(i for i, cmd in enumerate(runs) if "zzz34_pair_dedicated.py --preview" in cmd)
        route = next(i for i, cmd in enumerate(runs) if "zzz34_pair_dedicated.py --check-route" in cmd)
        claim = next(i for i, cmd in enumerate(runs) if "rehearsal_claims.py execute zzz34-pair-dedicated" in cmd)
        self.assertLess(preview, claim)
        self.assertLess(route, claim)
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES["zzz34-pair-dedicated"], "zzz34_pair_dedicated.py")

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_zzz_latest_profile_preflights_before_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        job = workflow["jobs"]["zzz-latest-dedicated"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        steps = job["steps"]
        runs = [step.get("run", "") for step in steps]
        preview = next(i for i, cmd in enumerate(runs) if "zzz_latest_dedicated_delivery.py --preview" in cmd)
        route = next(i for i, cmd in enumerate(runs) if "zzz_latest_dedicated_delivery.py --check-route" in cmd)
        claim = next(i for i, cmd in enumerate(runs) if "rehearsal_claims.py execute zzz-latest-dedicated" in cmd)
        self.assertLess(preview, claim)
        self.assertLess(route, claim)
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES["zzz-latest-dedicated"], "zzz_latest_dedicated_delivery.py")

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_zzz_banner_history_preflights_before_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        job = workflow["jobs"]["zzz-banner-history-dedicated"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        steps = job["steps"]
        runs = [step.get("run", "") for step in steps]
        preview = next(i for i, cmd in enumerate(runs) if "zzz_banner_history_dedicated.py --preview" in cmd)
        route = next(i for i, cmd in enumerate(runs) if "zzz_banner_history_dedicated.py --check-route" in cmd)
        claim = next(i for i, cmd in enumerate(runs) if "rehearsal_claims.py execute zzz-banner-history-dedicated" in cmd)
        self.assertLess(preview, claim)
        self.assertLess(route, claim)
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES["zzz-banner-history-dedicated"], "zzz_banner_history_dedicated.py")

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_new_games_polish_preflights_before_its_own_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        job = workflow["jobs"]["new-games-polish-dedicated"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        steps = job["steps"]
        runs = [step.get("run", "") for step in steps]
        preview = next(i for i, cmd in enumerate(runs) if "new_games_polish_dedicated.py --preview" in cmd)
        route = next(i for i, cmd in enumerate(runs) if "new_games_polish_dedicated.py --check-route" in cmd)
        claim = next(i for i, cmd in enumerate(runs) if "rehearsal_claims.py execute new-games-polish-dedicated" in cmd)
        self.assertLess(preview, claim)
        self.assertLess(route, claim)
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES["new-games-polish-dedicated"], "new_games_polish_dedicated.py")

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_new_games_refresh_preflights_before_its_own_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        job = workflow["jobs"]["new-games-refresh-dedicated"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        steps = job["steps"]
        runs = [step.get("run", "") for step in steps]
        preview = next(i for i, cmd in enumerate(runs) if "new_games_refresh_dedicated.py --preview" in cmd)
        route = next(i for i, cmd in enumerate(runs) if "new_games_refresh_dedicated.py --check-route" in cmd)
        claim = next(i for i, cmd in enumerate(runs) if "rehearsal_claims.py execute new-games-refresh-dedicated" in cmd)
        self.assertLess(preview, claim)
        self.assertLess(route, claim)
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES["new-games-refresh-dedicated"], "new_games_refresh_dedicated.py")

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_new_games_refined_uses_fresh_claim_after_preflight_and_routes(self):
        workflow = self.load("private_delivery.yml")
        job = workflow["jobs"]["new-games-refined-dedicated"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        steps = job["steps"]
        runs = [step.get("run", "") for step in steps]
        preview = next(i for i, cmd in enumerate(runs) if "new_games_refined_dedicated.py --preview" in cmd)
        route = next(i for i, cmd in enumerate(runs) if "new_games_refined_dedicated.py --check-route" in cmd)
        claim = next(i for i, cmd in enumerate(runs) if "rehearsal_claims.py execute new-games-refined-dedicated" in cmd)
        self.assertLess(preview, claim)
        self.assertLess(route, claim)
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES["new-games-refined-dedicated"], "new_games_refined_dedicated.py")
        self.assertNotEqual(claims.DELIVERY_PROFILES["new-games-refresh-dedicated"],
                            claims.DELIVERY_PROFILES["new-games-refined-dedicated"])

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_milestone_claim8_preflights_before_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        scope = "new-games-milestones-dedicated-8"
        self.assertIn(scope, workflow[True]["workflow_dispatch"]["inputs"]["scope"]["options"])
        job = workflow["jobs"][scope]
        self.assertIn("github.repository == 'uesu/Game-Express'", job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        self.assertIn(f"inputs.scope == '{scope}'", job["if"])
        steps = job["steps"]
        self.assertEqual(len(steps), 7)
        runs = [step.get("run", "") for step in steps]
        preview = runs.index("python tools/new_games_milestones_dedicated.py --preview")
        route = runs.index("python tools/new_games_milestones_dedicated.py --check-route")
        claim = next(i for i, cmd in enumerate(runs) if f"rehearsal_claims.py execute {scope} " in cmd)
        self.assertLess(preview, route)
        self.assertLess(route, claim)
        self.assertIn("set -o pipefail", runs[claim])
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES[scope], "new_games_milestones_dedicated.py")

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_milestone_claim9_preflights_before_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        scope = "new-games-milestones-dedicated-9"
        self.assertIn(scope, workflow[True]["workflow_dispatch"]["inputs"]["scope"]["options"])
        job = workflow["jobs"][scope]
        self.assertIn("github.repository == 'uesu/Game-Express'", job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        self.assertIn(f"inputs.scope == '{scope}'", job["if"])
        steps = job["steps"]
        self.assertEqual(len(steps), 7)
        runs = [step.get("run", "") for step in steps]
        preview = runs.index("python tools/new_games_milestones_dedicated.py --preview")
        route = runs.index("python tools/new_games_milestones_dedicated.py --check-route")
        claim = next(i for i, cmd in enumerate(runs) if f"rehearsal_claims.py execute {scope} " in cmd)
        self.assertLess(preview, route)
        self.assertLess(route, claim)
        self.assertIn("set -o pipefail", runs[claim])
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES[scope], "new_games_milestones_dedicated.py")

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_milestone_claim10_preflights_before_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        scope = "new-games-milestones-dedicated-10"
        self.assertIn(scope, workflow[True]["workflow_dispatch"]["inputs"]["scope"]["options"])
        job = workflow["jobs"][scope]
        self.assertIn("github.repository == 'uesu/Game-Express'", job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        self.assertIn(f"inputs.scope == '{scope}'", job["if"])
        steps = job["steps"]
        self.assertEqual(len(steps), 7)
        runs = [step.get("run", "") for step in steps]
        preview = runs.index("python tools/new_games_milestones_dedicated.py --preview")
        route = runs.index("python tools/new_games_milestones_dedicated.py --check-route")
        claim = next(i for i, cmd in enumerate(runs) if f"rehearsal_claims.py execute {scope} " in cmd)
        self.assertLess(preview, route)
        self.assertLess(route, claim)
        self.assertIn("set -o pipefail", runs[claim])
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES[scope], "new_games_milestones_dedicated.py")

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_new_games_media_history_preflights_before_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        job = workflow["jobs"]["new-games-media-history-dedicated"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        steps = job["steps"]
        runs = [step.get("run", "") for step in steps]
        preview = next(i for i, cmd in enumerate(runs) if "new_games_media_history_dedicated.py --preview" in cmd)
        route = next(i for i, cmd in enumerate(runs) if "new_games_media_history_dedicated.py --check-route" in cmd)
        claim = next(i for i, cmd in enumerate(runs) if "rehearsal_claims.py execute new-games-media-history-dedicated" in cmd)
        self.assertLess(preview, claim)
        self.assertLess(route, claim)
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES["new-games-media-history-dedicated"],
                         "new_games_media_history_dedicated.py")

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_new_games_early_preflights_before_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        job = workflow["jobs"]["new-games-early-dedicated"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        steps = job["steps"]
        runs = [step.get("run", "") for step in steps]
        preview = next(i for i, cmd in enumerate(runs) if "new_games_early_dedicated.py --preview" in cmd)
        route = next(i for i, cmd in enumerate(runs) if "new_games_early_dedicated.py --check-route" in cmd)
        claim = next(i for i, cmd in enumerate(runs) if "rehearsal_claims.py execute new-games-early-dedicated" in cmd)
        self.assertLess(preview, claim)
        self.assertLess(route, claim)
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES["new-games-early-dedicated"], "new_games_early_dedicated.py")

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_new_games_history_preflights_before_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        job = workflow["jobs"]["new-games-history-dedicated"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        steps = job["steps"]
        runs = [step.get("run", "") for step in steps]
        preview = next(i for i, cmd in enumerate(runs) if "new_games_history_dedicated.py --preview" in cmd)
        route = next(i for i, cmd in enumerate(runs) if "new_games_history_dedicated.py --check-route" in cmd)
        claim = next(i for i, cmd in enumerate(runs) if "rehearsal_claims.py execute new-games-history-dedicated" in cmd)
        self.assertLess(preview, claim)
        self.assertLess(route, claim)
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES["new-games-history-dedicated"], "new_games_history_dedicated.py")

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "delivery workflow is development-only")
    def test_zzz_schedule_history_preflights_before_permanent_claim(self):
        workflow = self.load("private_delivery.yml")
        job = workflow["jobs"]["zzz-schedule-history-dedicated"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.run_attempt == 1", job["if"])
        steps = job["steps"]
        runs = [step.get("run", "") for step in steps]
        preview = next(i for i, cmd in enumerate(runs) if "zzz_schedule_history_dedicated.py --preview" in cmd)
        route = next(i for i, cmd in enumerate(runs) if "zzz_schedule_history_dedicated.py --check-route" in cmd)
        claim = next(i for i, cmd in enumerate(runs) if "rehearsal_claims.py execute zzz-schedule-history-dedicated" in cmd)
        self.assertLess(preview, claim)
        self.assertLess(route, claim)
        self.assertNotIn("secrets.", json.dumps(steps[preview]))
        self.assertEqual(job["permissions"], {"contents": "write"})
        self.assertNotIn("continue-on-error", json.dumps(job))
        self.assertEqual(claims.DELIVERY_PROFILES["zzz-schedule-history-dedicated"], "zzz_schedule_history_dedicated.py")

    def test_live_writers_reject_code_heads_before_begin_or_post(self):
        monitor = self.load("game_express.yml")
        steps = monitor["jobs"]["monitor"]["steps"]
        guard = next(i for i, s in enumerate(steps) if s.get("name", "").startswith("Refuse live writes"))
        begin = next(i for i, s in enumerate(steps) if s.get("name") == "Guard shared live run before posting")
        self.assertLess(guard, begin)
        self.assertIn("github.ref != 'refs/heads/main'", steps[guard]["if"])
        self.assertIn("exit 1", steps[guard]["run"])
        for name in ("candidate_news_recovery.yml", "candidate_news_catchup.yml"):
            job = next(iter(self.load(name)["jobs"].values()))
            self.assertIn("github.ref == 'refs/heads/main'", job["if"])

    @unittest.skipUnless((ROOT / ".github/workflows/private_delivery.yml").exists(),
                         "development-only dispatch workflows are not synced to production")
    def test_read_only_discovery_is_separate_from_secret_delivery_and_fake_transport(self):
        read = self.load("source_research_probe.yml")
        self.assertEqual(read["permissions"], {"contents": "read"})
        self.assertEqual(set(read[True]), {"workflow_dispatch"})
        scopes = read[True]["workflow_dispatch"]["inputs"]["scope"]["options"]
        self.assertEqual(len(scopes), len(set(scopes)))
        # Only the explicitly selected public-data API probe may read an API key.
        # Other research jobs remain secret-free; no Discord/write credentials.
        public_only = {**read, "jobs": dict(read["jobs"])}
        api_probe = public_only["jobs"].pop("youtube-api-probe")
        self.assertNotIn("secrets.", json.dumps(public_only))
        self.assertNotIn("inherit", json.dumps(read))
        self.assertEqual(api_probe["if"],
                         "${{ github.repository == 'uesu/Game-Express' && inputs.scope == 'youtube-api-probe' }}")
        probe_without_steps = {k: v for k, v in api_probe.items() if k != "steps"}
        self.assertNotIn("secrets.", json.dumps(probe_without_steps))
        secret_steps = [s for s in api_probe["steps"] if "secrets." in json.dumps(s)]
        self.assertEqual(len(secret_steps), 1)
        self.assertEqual(secret_steps[0]["env"], {"YOUTUBE_API_KEY": "${{ secrets.YOUTUBE_API_KEY }}"})
        self.assertEqual(json.dumps(secret_steps[0]).count("secrets."), 1)
        self.assertEqual(secret_steps[0]["run"],
                         "python tools/youtube_api_probe.py")
        offline = next(s for s in api_probe["steps"] if s.get("run") == "python tests/test_youtube_sources.py")
        self.assertLess(api_probe["steps"].index(offline), api_probe["steps"].index(secret_steps[0]))
        self.assertNotIn("DISCORD", json.dumps(api_probe))
        self.assertNotIn('"contents": "write"', json.dumps(read))
        delivery = self.load("private_delivery.yml")
        self.assertEqual(set(delivery[True]), {"workflow_dispatch"})
        self.assertEqual(delivery["permissions"], {"contents": "read"})
        for name, job in delivery["jobs"].items():
            self.assertIn("github.repository == 'uesu/Game-Express'", job["if"])
            self.assertIn("github.run_attempt == 1", job["if"])
            if name == "claims-rehearsal":
                self.assertNotIn("secrets.", json.dumps(job))
                self.assertEqual(job["permissions"], {"contents": "write"})
                self.assertIn("rehearsal_claims.py rehearse --live", json.dumps(job))
            elif name in ("shared-git-probe", "shared-webhook-probe"):
                self.assertIn("false &&", job["if"], "already claimed head-writers stay retired")
            else:
                self.assertIn("github.ref == 'refs/heads/main'", job["if"])
            if "concurrency" in job:
                self.assertFalse(job["concurrency"]["cancel-in-progress"])
        for file in ("ci.yml", "sync_prod.yml"):
            trigger = self.load(file)[True]
            self.assertEqual(trigger["push"]["branches"], ["main"])


@unittest.skipUnless((ROOT / ".github/workflows/background_wording_audit.yml").exists(),
                     "incident diagnostic workflow is development-only")
class BackgroundAuditWorkflowTests(unittest.TestCase):
    def test_fixed_message_audit_is_manual_readonly_and_separate(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/background_wording_audit.yml").read_text())
        self.assertEqual(set(workflow[True]), {"workflow_dispatch"})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(set(workflow["jobs"]), {"gi-background-wording-audit"})
        job = workflow["jobs"]["gi-background-wording-audit"]
        for guard in ("github.repository == 'uesu/Game-Express'", "github.ref == 'refs/heads/main'", "github.run_attempt == 1"):
            self.assertIn(guard, job["if"])
        secret_steps = [step for step in job["steps"] if "secrets." in json.dumps(step)]
        self.assertEqual(len(secret_steps), 1)
        self.assertEqual(secret_steps[0]["env"], {"DISCORD_WEBHOOK_MAINTENANCE_GENSHIN":
                                               "${{ secrets.DISCORD_WEBHOOK_MAINTENANCE_GENSHIN }}"})
        self.assertEqual(secret_steps[0]["run"], "python tools/background_wording_audit.py")
        self.assertNotIn('"contents": "write"', json.dumps(workflow))


if __name__ == "__main__":
    unittest.main()
