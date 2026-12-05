"""Atomic, append-only one-shot claims outside the code/PR branch.

Only a freshly published claim authorizes a send. Replaying an existing claim is
read-only, INCLUDING the same run after a crash: its previous request may have
succeeded. ``sent`` and ``held`` are terminal. Never reset a claim or retry an
ambiguous transport. The dedicated branch has no push/PR workflow triggers.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

BRANCH = "rehearsal-claims"
MAX_ATTEMPTS = 12
KEY_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")
RUN_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
IDENTITY = ["-c", "user.name=github-actions[bot]", "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com"]


class ClaimError(RuntimeError):
    """Fail closed: no transport is authorized on any storage error."""


class AlreadyClaimed(ClaimError):
    pass


class HeldClaim(ClaimError):
    pass


def git(*args, cwd=None, check=True):
    try:
        result = subprocess.run(["git", *args], cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=90, check=False)
    except (OSError, subprocess.SubprocessError):
        raise ClaimError("git operation unavailable; stop without sending") from None
    if check and result.returncode:
        # Never echo a URL, auth header, or git stderr containing credentials.
        raise ClaimError("git operation failed; stop without sending")
    return result


def validate(key, run_id=None):
    if not isinstance(key, str) or not KEY_RE.fullmatch(key):
        raise ClaimError("invalid claim key")
    if run_id is not None and (not isinstance(run_id, str) or not RUN_RE.fullmatch(run_id)):
        raise ClaimError("invalid run id")


class ClaimStore:
    def __init__(self, root, branch=BRANCH):
        if branch != BRANCH:
            raise ClaimError("only rehearsal-claims may be written")
        self.root = Path(root).resolve()
        self.url = git("remote", "get-url", "origin", cwd=self.root).stdout.decode().strip()
        if not self.url or self.url.startswith("-"):
            raise ClaimError("origin unavailable")

    @contextmanager
    def mirror(self):
        with tempfile.TemporaryDirectory(prefix="rehearsal-claims-") as tmp:
            work = Path(tmp)
            git("init", "-q", "-b", BRANCH, cwd=work)
            git("remote", "add", "origin", self.url, cwd=work)
            # Exit 2 means genuinely absent. Network/auth failures MUST NOT look
            # like an empty store; neither reads nor writes may proceed then.
            remote = git("ls-remote", "--exit-code", "origin", f"refs/heads/{BRANCH}",
                         cwd=work, check=False)
            if remote.returncode == 0:
                git("fetch", "-q", "--no-tags", "origin", f"refs/heads/{BRANCH}", cwd=work)
                git("checkout", "-q", "-B", BRANCH, "FETCH_HEAD", cwd=work)
            elif remote.returncode != 2:
                raise ClaimError("claims branch could not be read; stop without sending")
            yield work

    @staticmethod
    def record(work, key):
        path = work / "claims" / f"{key}.json"
        if path.is_symlink() or path.parent.is_symlink():
            raise ClaimError("unexpected symlink in claims; stop without sending")
        if not path.exists():
            return None
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(r, dict) or r.get("schema") != 1 or r.get("key") != key
                    or r.get("status") not in ("claimed", "sent", "held")
                    or not isinstance(r.get("history"), list) or not r["history"]
                    or not RUN_RE.fullmatch(r.get("run_id", ""))):
                raise ValueError("invalid shape")
            return r
        except (OSError, ValueError, TypeError):
            raise ClaimError("corrupt claim; stop without sending, never overwrite") from None

    def read(self, key):
        validate(key)
        with self.mirror() as work:
            return self.record(work, key)

    def audit(self, key):
        validate(key)
        with self.mirror() as work:
            if self.record(work, key) is None:
                return []
            return git("log", "--format=%H %s", "--", f"claims/{key}.json",
                       cwd=work).stdout.decode().splitlines()

    @staticmethod
    def publish(work, key, record):
        path = work / "claims" / f"{key}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(record, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        git("add", "--", f"claims/{key}.json", cwd=work)
        staged = git("diff", "--cached", "--name-only", cwd=work).stdout.decode().splitlines()
        if staged != [f"claims/{key}.json"]:
            raise ClaimError("unexpected staged files")
        git(*IDENTITY, "commit", "-qm", f"{record['status']}: {key} [skip ci]", cwd=work)
        # No force, no reset, no code-head push. Non-fast-forward races are
        # resolved by re-reading a fresh mirror, never by overwriting a winner.
        return git("push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}",
                   cwd=work, check=False).returncode == 0

    def claim(self, key, *, run_id, source_ref="", source_sha="", workflow=""):
        validate(key, run_id)
        for _ in range(MAX_ATTEMPTS):
            with self.mirror() as work:
                r = self.record(work, key)
                if r:
                    if r["status"] == "held":
                        raise HeldClaim("claim held permanently; never retry")
                    if r["run_id"] != run_id:
                        raise AlreadyClaimed("claim owned by another run; never reset")
                    return r, False   # informational replay, NEVER permission to send
                now = datetime.now(timezone.utc).isoformat()
                r = {"schema": 1, "key": key, "run_id": run_id, "status": "claimed",
                     "source_ref": source_ref or os.environ.get("GITHUB_REF", ""),
                     "source_sha": source_sha or os.environ.get("GITHUB_SHA", ""),
                     "workflow": workflow or os.environ.get("GITHUB_WORKFLOW", ""),
                     # Uniqueness prevents simultaneous same-run writers creating
                     # identical commit objects and BOTH believing they won.
                     "nonce": uuid.uuid4().hex, "history": [{"status": "claimed", "at": now}]}
                if self.publish(work, key, r):
                    return r, True
        raise ClaimError("claim publication unconfirmed; stop without sending")

    def transition(self, key, *, run_id, status, note=""):
        validate(key, run_id)
        if status not in ("sent", "held") or len(note) > 500:
            raise ClaimError("invalid transition")
        for _ in range(MAX_ATTEMPTS):
            with self.mirror() as work:
                r = self.record(work, key)
                if r is None or r["run_id"] != run_id:
                    raise AlreadyClaimed("missing claim or wrong owner")
                if r["status"] == status:
                    return r, False
                if r["status"] != "claimed":
                    raise HeldClaim("terminal claim cannot change")
                r["status"] = status
                r["history"].append({"status": status, "note": note,
                                     "at": datetime.now(timezone.utc).isoformat()})
                if self.publish(work, key, r):
                    return r, True
        raise ClaimError("transition unconfirmed; claim remains blocking, never resend")


def deliver_once(store, key, run_id, transport):
    """Single request boundary (also used by the no-network fake-transport test).

    Never retry transport. A process death at ANY point after claim leaves a
    blocking claimed record; a failed held transition also leaves it blocking.
    """
    record, fresh = store.claim(key, run_id=run_id)
    if not fresh:
        return record["status"]      # no transport, even for same-run claimed replay
    try:
        if transport() is not True:
            raise HeldClaim("transport did not explicitly confirm acceptance")
    except Exception:
        store.transition(key, run_id=run_id, status="held", note="transport outcome uncertain")
        raise HeldClaim("transport uncertain; held permanently") from None
    store.transition(key, run_id=run_id, status="sent")
    return "sent"


def rehearse(root=None):
    """Exercise real git atomicity + fake transport; optionally publish live claims."""
    import concurrent.futures

    with tempfile.TemporaryDirectory(prefix="claim-suite-") as td:
        remote, checkout = Path(td) / "remote.git", Path(td) / "code"
        git("init", "-q", "--bare", str(remote))
        git("clone", "-q", str(remote), str(checkout))
        git("checkout", "-qb", "code-under-test", cwd=checkout)
        (checkout / "README").write_text("code\n")
        git("add", "README", cwd=checkout)
        git(*IDENTITY, "commit", "-qm", "seed", cwd=checkout)
        git("push", "-q", "origin", "code-under-test", cwd=checkout)
        head = git("ls-remote", "origin", "refs/heads/code-under-test", cwd=checkout).stdout
        s = ClaimStore(checkout)
        calls = []
        for key in ("consecutive-one", "consecutive-two"):
            assert deliver_once(s, key, "1", lambda key=key: calls.append(key) or True) == "sent"
        audit = s.audit("consecutive-one")
        assert len(audit) == 2
        assert deliver_once(s, "consecutive-one", "1", lambda: calls.append("BAD")) == "sent"
        assert audit == s.audit("consecutive-one") and len(calls) == 2
        print("PASS consecutive deliveries; same-run replay; permanent audit", flush=True)
        s.claim("crash", run_id="1")
        assert deliver_once(s, "crash", "1", lambda: calls.append("BAD")) == "claimed"
        try:
            s.claim("crash", run_id="2")
        except AlreadyClaimed:
            pass
        else:
            raise AssertionError("foreign crash replay allowed")
        assert len(calls) == 2
        def uncertain():
            calls.append("uncertain")
            raise TimeoutError("request accepted but response lost")
        try:
            deliver_once(s, "ambiguous", "1", uncertain)
        except HeldClaim:
            pass
        else:
            raise AssertionError("ambiguous request not held")
        assert s.read("ambiguous")["status"] == "held"
        try:
            deliver_once(s, "ambiguous", "1", uncertain)
        except HeldClaim:
            pass
        assert len(calls) == 3
        print("PASS interrupted claim blocks ALL sends; ambiguous transport held; no retry", flush=True)
        def contender(i, key):
            # Separate store/mirror per concurrent caller, as with separate runners.
            try:
                return ClaimStore(checkout).claim(key, run_id=str(i))[1]
            except AlreadyClaimed:
                return False
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            wins = list(pool.map(lambda i: contender(i, "contend"), range(4)))
            assert wins.count(True) == 1, wins
            same = list(pool.map(lambda i: contender(42, "same-run"), range(4)))
            assert same.count(True) == 1, same
            distinct = list(pool.map(lambda i: contender(i, f"distinct-{i}"), range(4)))
            assert all(distinct), distinct
        assert all(s.read(f"distinct-{i}") for i in range(4))
        assert git("ls-remote", "origin", "refs/heads/code-under-test", cwd=checkout).stdout == head
        assert all(line.endswith("[skip ci]") for line in s.audit("contend"))
        print("PASS simultaneous same-key/same-run/distinct-key contention; code head unchanged", flush=True)
    if root is not None:
        s = ClaimStore(root)
        run = os.environ["GITHUB_RUN_ID"]
        for suffix in ("one", "two"):
            key = f"rehearsal-{run}-{suffix}"
            r, fresh = s.claim(key, run_id=run, source_ref=os.environ.get("GITHUB_REF", ""),
                               source_sha=os.environ.get("GITHUB_SHA", ""))
            assert fresh, "live rehearsal is one-shot; do not rerun this run"
            assert s.claim(key, run_id=run) == (r, False)
            s.transition(key, run_id=run, status="sent", note="fake transport only; no Discord")
            assert len(s.audit(key)) == 2
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            def live_contend(i):
                try:
                    return s.claim(f"rehearsal-{run}-contend", run_id=f"{run}-{i}")[1]
                except AlreadyClaimed:
                    return False
            assert list(pool.map(live_contend, range(2))).count(True) == 1
        # These are LOCAL callbacks only, even in the real-branch scenario.
        # Persist uncertainty on GitHub and prove replay never invokes transport.
        calls = []
        key = f"rehearsal-{run}-ambiguous"
        def lost_response():
            calls.append("accepted response lost")
            raise TimeoutError("synthetic response loss; no network request")
        try:
            deliver_once(s, key, run, lost_response)
        except HeldClaim:
            pass
        else:
            raise AssertionError("ambiguous fake transport must hold")
        assert s.read(key)["status"] == "held"
        try:
            deliver_once(s, key, run, lost_response)
        except HeldClaim:
            pass
        assert len(calls) == 1, "held transport was retried"
        key = f"rehearsal-{run}-interrupted"
        assert s.claim(key, run_id=run)[1]
        assert deliver_once(s, key, run, lost_response) == "claimed"
        assert len(calls) == 1, "interrupted transport was resumed"
        print("PASS live consecutive claims + replay + parallel contention; NO Discord", flush=True)
        print("PASS live ambiguous hold + interrupted claim block every replay; NO Discord", flush=True)


# Reviewed branch-agnostic private tools. Historical journal tools retain their
# original independent guards/claims and are not silently re-authorized here.
DELIVERY_PROFILES = {
    "new-games-polish-dedicated": "new_games_polish_dedicated.py",
    "new-games-refresh-dedicated": "new_games_refresh_dedicated.py",
    "new-games-refined-dedicated": "new_games_refined_dedicated.py",
    "feature3-post": "feature3_webhook_test.py",
    "feature3-expanded-post": "feature3_expanded_test.py",
    "nte-thumbnail-post": "nte_thumbnail_test.py",
    "nte-completion-dedicated": "nte_dedicated_completion_delivery.py",
    "zzz-latest-dedicated": "zzz_latest_dedicated_delivery.py",
    "zzz34-program-dedicated": "zzz34_program_dedicated.py",
    "zzz34-pair-dedicated": "zzz34_pair_dedicated.py",
    "zzz-banner-history-dedicated": "zzz_banner_history_dedicated.py",
    "zzz-schedule-history-dedicated": "zzz_schedule_history_dedicated.py",
    "new-games-history-dedicated": "new_games_history_dedicated.py",
    "new-games-early-dedicated": "new_games_early_dedicated.py",
    "new-games-media-history-dedicated": "new_games_media_history_dedicated.py",
    "new-games-milestones-dedicated": "new_games_milestones_dedicated.py",
    # The original milestones claim was consumed on 2026-12-03 by the delivery
    # of the pre-correction 4-card model; the corrected 3-card model delivers
    # under its own fresh one-shot claim key. The -2 claim was burned the same
    # day by the dateless-phase2-notice hold (holds block for ever by design);
    # -3 carried the fixed model (run 47223194940 SUCCESS, 2026-11-27). -4
    # carries the feature-4 re-delivery: the AKE 1.5/1.6 historical ladders
    # re-keyed by patch name (the publisher hard-deleted every completion
    # notice), the reviewed Phase 2: Dynamic Background card for 1.6, and the
    # operator-reviewed Servers Live authorization.
    "new-games-milestones-dedicated-2": "new_games_milestones_dedicated.py",
    # The -4 claim was burned on 2026-12-04 by the nte-feed-kv-live hold (the
    # preflight dropped the feed sha256 from the KV artwork verification, so
    # the check could never pass; holds block for ever by design). -5 was burned
    # by the history-program variable shadowing (the card's announcement post
    # became a Chartered notice or None) and -6 by the claim-profile whitelist
    # (the tool's CLAIM_PROFILES tuple stopped at -4, so the init require held
    # "unlabelled"); -7 carries both fixes plus the whitelisted profiles.
    "new-games-milestones-dedicated-3": "new_games_milestones_dedicated.py",
    "new-games-milestones-dedicated-4": "new_games_milestones_dedicated.py",
    "new-games-milestones-dedicated-5": "new_games_milestones_dedicated.py",
    "new-games-milestones-dedicated-6": "new_games_milestones_dedicated.py",
    "new-games-milestones-dedicated-7": "new_games_milestones_dedicated.py",
    # -7 completed and remains single-use; -8 verifies the feed KV-static pairing fix.
    "new-games-milestones-dedicated-8": "new_games_milestones_dedicated.py",
    # -8 completed; -9 verifies phase-2 completion and late schedule enrichment.
    "new-games-milestones-dedicated-9": "new_games_milestones_dedicated.py",
    # -9 is terminal sent; -10 polishes single-Chartered/reward rendering and Phase 2 media.
    "new-games-milestones-dedicated-10": "new_games_milestones_dedicated.py",
    "new-games-program-dedicated": "new_games_program_dedicated.py",
    "candidate-private-post": "candidate_private_pipeline_test.py",
    "silver-dedup-private": "silver_dedup_test.py",
}


def execute_private(root, profile):
    """Main-only fixed commands; the existing tool still validates its private route."""
    import base64

    if (os.environ.get("GITHUB_REPOSITORY") != "uesu/Game-Express"
            or os.environ.get("GITHUB_REF") != "refs/heads/main"
            or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.environ.get("GITHUB_RUN_ATTEMPT") != "1"
            or profile not in DELIVERY_PROFILES):
        raise ClaimError("private delivery requires reviewed main, manual first attempt")
    token = os.environ.pop("CLAIMS_TOKEN", "")
    if not token:
        raise ClaimError("claim credential unavailable")
    auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
    print("::add-mask::" + auth, flush=True)
    os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                      GIT_CONFIG_VALUE_0="AUTHORIZATION: basic " + auth)
    run = os.environ.get("GITHUB_RUN_ID", "")
    validate("private-" + profile + "-v1", run)
    def transport():
        # Do not pass the claim token to the delivery process. Tools cannot alter
        # code heads using this credential; independent issue journals keep their
        # own existing narrowly scoped token where needed.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
        env["REHEARSAL_CLAIM_PROFILE"] = profile
        subprocess.run([sys.executable, str(Path(root) / "tools" / DELIVERY_PROFILES[profile])],
                       cwd=root, env=env, stdin=subprocess.DEVNULL, check=True, timeout=1800)
        return True
    result = deliver_once(ClaimStore(root), "private-" + profile + "-v1", run, transport)
    if result != "sent":
        raise HeldClaim("existing claim blocks sending; inspect audit, never retry")
    print("private command completed or already sent; replay sends nothing")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", default=".")
    sub = p.add_subparsers(dest="command", required=True)
    for cmd in ("claim", "transition", "show", "audit"):
        q = sub.add_parser(cmd)
        q.add_argument("key")
        if cmd in ("claim", "transition"):
            q.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
        if cmd == "transition":
            q.add_argument("--to", required=True, choices=("sent", "held"))
            q.add_argument("--note", default="")
    q = sub.add_parser("execute")
    q.add_argument("profile", choices=DELIVERY_PROFILES)
    q = sub.add_parser("rehearse")
    q.add_argument("--live", action="store_true")
    a = p.parse_args()
    try:
        if a.command == "rehearse":
            rehearse(Path(a.root) if a.live else None)
            return 0
        if a.command == "execute":
            execute_private(Path(a.root).resolve(), a.profile)
            return 0
        s = ClaimStore(a.root)
        if a.command == "claim":
            r, fresh = s.claim(a.key, run_id=a.run_id)
            print(json.dumps({"record": r, "fresh": fresh, "may_send": fresh}))
        elif a.command == "transition":
            print(json.dumps(s.transition(a.key, run_id=a.run_id, status=a.to, note=a.note)))
        elif a.command == "show":
            print(json.dumps(s.read(a.key)))
        else:
            print(json.dumps(s.audit(a.key)))
        return 0
    except ClaimError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
