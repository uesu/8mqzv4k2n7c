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
                    claims.execute_private(ROOT, "feature3-post")
                store.assert_not_called()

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
                claims.execute_private(ROOT, "feature3-post")
            self.assertEqual(len(deliveries), 1)
            argv, opts = deliveries[0]
            self.assertEqual(argv, [sys.executable, str(ROOT / "tools/feature3_webhook_test.py")])
            self.assertNotIn("CLAIMS_TOKEN", opts["env"])
            self.assertFalse(any(k.startswith("GIT_CONFIG_") for k in opts["env"]))
            self.assertEqual(s.read("private-feature3-post-v1")["status"], "sent")


class WorkflowTests(unittest.TestCase):
    def load(self, filename):
        return yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())

    def test_new_execution_diagnostic_is_manual_read_only_and_cannot_deliver(self):
        wf = self.load("workflow_execution_probe.yml")
        self.assertEqual(wf[True], {"workflow_dispatch": None})
        self.assertEqual(wf["permissions"], {"contents": "read"})
        self.assertFalse(wf["concurrency"]["cancel-in-progress"])
        self.assertEqual(set(wf["jobs"]), {"diagnostic"})
        job = wf["jobs"]["diagnostic"]
        self.assertIn("github.ref == 'refs/heads/main'", job["if"])
        self.assertIn("github.repository == 'uesu/8mqzv4k2n7c'", job["if"])
        self.assertNotIn("environment", job)
        self.assertNotIn("permissions", job)
        self.assertNotIn("continue-on-error", job)
        self.assertEqual(len(job["steps"]), 4)
        checkout, python, uv, report = job["steps"]
        self.assertFalse(checkout["with"]["persist-credentials"])
        self.assertNotIn("ref", checkout["with"], "must execute dispatched SHA, not moving tip")
        self.assertTrue(python["uses"].startswith("actions/setup-python@"))
        self.assertTrue(uv["uses"].startswith("astral-sh/setup-uv@"))
        self.assertFalse(uv["with"]["enable-cache"])
        text = json.dumps(wf)
        for forbidden in ("secrets.", "github.token", "toJSON(vars)", "gamexpress", "git push",
                          "workflow_run", "repository_dispatch", "pull_request_target"):
            self.assertNotIn(forbidden, text)
        # Execute the actual inline report in isolation with no network/application imports.
        script = report["run"].removeprefix("python - <<'PY'\n").removesuffix("PY\n")
        with tempfile.TemporaryDirectory() as td:
            summary = Path(td) / "summary.md"
            env = {"PROBE_REVISION": "fixture", "GITHUB_REPOSITORY": "uesu/8mqzv4k2n7c",
                   "GITHUB_SHA": "a" * 40, "GITHUB_REF": "refs/heads/main",
                   "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ID": "123",
                   "GITHUB_RUN_ATTEMPT": "1", "PROBE_ACTOR": "fixture-owner",
                   "PROBE_TRIGGERING_ACTOR": "fixture-owner", "PROBE_WORKFLOW_REF": "fixture@main",
                   "GITHUB_STEP_SUMMARY": str(summary), "SECRET_SENTINEL": "must-not-appear"}
            result = subprocess.run([sys.executable, "-I", "-c", script], cwd=td, env=env,
                                    capture_output=True, text=True, timeout=10, check=True)
            self.assertEqual(json.loads(result.stdout)["GITHUB_RUN_ATTEMPT"], "1")
            self.assertNotIn("must-not-appear", result.stdout + summary.read_text())
            self.assertEqual(sorted(p.name for p in Path(td).iterdir()), ["summary.md"])
            env["GITHUB_REF"] = "refs/heads/untrusted"
            self.assertNotEqual(subprocess.run([sys.executable, "-I", "-c", script], cwd=td, env=env,
                                              capture_output=True, timeout=10).returncode, 0)

    def test_diagnostic_sync_copies_exact_workflow_without_changing_monitor_or_state(self):
        import sync_prod

        relative = ".github/workflows/workflow_execution_probe.yml"
        self.assertIn(relative, sync_prod.SYNC_WORKFLOW_FILES)
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / "source", Path(td) / "prod"
            (src / ".github/workflows").mkdir(parents=True)
            (dst / ".github/workflows").mkdir(parents=True)
            (src / relative).write_bytes((ROOT / relative).read_bytes())
            monitor = dst / ".github/workflows/monitor.yml"
            monitor.write_bytes(b"existing-live-monitor\n")
            (dst / "state").mkdir()
            state = dst / "state/state.json"
            state.write_bytes(b'{"live":"preserve"}\n')
            changed = sync_prod.sync_tree(src, dst)
            self.assertEqual(changed["updated"], [relative])
            self.assertEqual((dst / relative).read_bytes(), (src / relative).read_bytes())
            self.assertEqual(monitor.read_bytes(), b"existing-live-monitor\n")
            self.assertEqual(state.read_bytes(), b'{"live":"preserve"}\n')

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

    def test_live_writers_reject_code_heads_before_begin_or_post(self):
        monitor = self.load("monitor.yml")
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
        self.assertNotIn("secrets.", json.dumps(read))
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


if __name__ == "__main__":
    unittest.main()
