"""Experimental Git checkpoint for candidate-news write-ahead state.

Each successful call saves state/state.json, creates a state-only commit and pushes
it to the SAME checked-out branch, then verifies the remote ref. An ahead/behind
branch, a dirty index, any failed/ambiguous Git operation or an unexpected state
path fails closed. This alone does not provide cross-repository failover locking.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import hashlib
import json
import math
import os
import re
import secrets
import subprocess
import zlib
from pathlib import Path
from time import sleep

from .candidate_news_delivery import MAX_SHARED_IDS, SOURCES, _validate

# Limited to the newly registered BNB source. A reviewed future-source release
# must explicitly allow only the newly introduced key, and remove it after
# onboarding; a missing existing record must never be recreated implicitly.
CANDIDATE_SOURCE_ADDITION_ALLOWLIST = frozenset({"burnnorblaze"})
_SHARED_RUN_HOLD = "candidate_news_monitor_hold"


def _valid_run_token(token):
    return isinstance(token, str) and re.fullmatch(r"[0-9]{1,32}:[0-9]{1,10}", token) is not None


def _actions_run_token():
    token = f"{os.environ.get('GITHUB_RUN_ID', '')}:{os.environ.get('GITHUB_RUN_ATTEMPT', '')}"
    if not _valid_run_token(token):
        raise ValueError("Actions run identity unavailable")
    return token


class GitCheckpoint:
    """Async checkpoint callback for one source; no caller may POST unless it returns True."""

    def __init__(self, root: Path, state, source: str, branch: str):
        self.root = root.resolve()
        self.state = state
        self.source = source
        self.branch = branch

    def _git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=30, check=False)

    def _head(self):
        result = self._git("rev-parse", "--verify", "HEAD")
        return result.stdout.strip() if result.returncode == 0 else None

    def _remote_head(self):
        result = self._git("ls-remote", "--heads", "origin", f"refs/heads/{self.branch}")
        lines = result.stdout.splitlines()
        if result.returncode != 0 or len(lines) != 1:
            return None
        parts = lines[0].split()
        return parts[0] if len(parts) == 2 and parts[1] == f"refs/heads/{self.branch}".encode() else None

    def _save(self, snapshot):
        try:
            if (self.source not in SOURCES or not isinstance(snapshot, dict)
                    or self.state.path.resolve() != self.root / "state/state.json"
                    or not self.branch or not isinstance(self.branch, str)):
                return False
            _validate(snapshot, self.source, snapshot.get("route"))
            current = self._git("symbolic-ref", "--quiet", "--short", "HEAD")
            valid = self._git("check-ref-format", "--branch", self.branch)
            if (current.returncode != 0 or current.stdout.strip() != self.branch.encode() or valid.returncode != 0
                    or self._git("diff", "--cached", "--quiet").returncode != 0):
                return False
            head = self._head()
            if head is None or self._remote_head() != head:
                return False
            # State.load can recover a corrupt/missing file by constructing an empty
            # state. Never treat that as a fresh backlog: compare all candidate records
            # against the committed, authoritative JSON before modifying anything.
            committed_blob = self._git("show", "HEAD:state/state.json")
            if committed_blob.returncode != 0:
                return False
            committed = json.loads(committed_blob.stdout)
            if not isinstance(committed, dict):
                return False
            remote_records = committed.get("candidate_news", {})
            records = self.state.data.get("candidate_news", {})
            if (not isinstance(remote_records, dict) or not isinstance(records, dict)
                    or records != remote_records):
                return False
            self.state.data["candidate_news"] = records
            records[self.source] = copy.deepcopy(snapshot)
            self.state.save()
            if self._git("add", "--", "state/state.json").returncode != 0:
                return False
            staged = self._git("diff", "--cached", "--name-only", "-z")
            if staged.returncode != 0 or set(filter(None, staged.stdout.split(b"\0"))) - {b"state/state.json"}:
                return False
            if staged.stdout:
                commit = self._git("-c", "user.name=github-actions[bot]",
                                   "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                                   "commit", "-m", f"auto: checkpoint candidate news {secrets.token_hex(16)} [skip ci]")
                if commit.returncode != 0:
                    return False
                pushed = self._git("push", "origin", f"HEAD:refs/heads/{self.branch}")
                if pushed.returncode != 0:
                    return False
            head = self._head()
            return head is not None and self._remote_head() == head
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            return False

    async def __call__(self, snapshot):
        return await asyncio.to_thread(self._save, snapshot)


class IsolatedGitLedger:
    """Experimental separate-file ledger in a disposable detached worktree.

    It never modifies the monitor checkout/index/HEAD; failed or ambiguous pushes
    poison the instance. A pre-existing, tracked ledger is mandatory: silently
    recreating a lost ledger could replay an entire backlog. The candidate monitor
    uses this isolated ledger; the older GitCheckpoint class above is not used there.
    """

    LEDGER = "state/candidate_news.json"

    @property
    def max_ids(self):
        # Schema 1 stays compatible with the existing deployed separate reader.
        return MAX_SHARED_IDS if isinstance(self.data, dict) and self.data.get("schema") == 2 else None

    def __init__(self, root: Path, branch: str, *, git_env=None):
        self.root = root.resolve()
        self.branch = branch
        self.git_env = git_env
        self.worktree = None
        self._temp = None
        self.data = None
        self.protected_partials = {}
        self.poisoned = False

    def _git(self, root, *args):
        return subprocess.run(["git", *args], cwd=root, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=30, check=False, env=self.git_env)

    def _remote(self):
        result = self._git(self.root, "ls-remote", "--heads", "origin", f"refs/heads/{self.branch}")
        lines = result.stdout.splitlines()
        if result.returncode or len(lines) != 1:
            return None
        parts = lines[0].split()
        return parts[0] if len(parts) == 2 and parts[1] == f"refs/heads/{self.branch}".encode() else None

    def _head(self, root):
        result = self._git(root, "rev-parse", "--verify", "HEAD")
        return result.stdout.strip() if result.returncode == 0 else None

    def _advance_to_remote(self):
        """Fast-forward the detached worktree over foreign operator commits.

        A checkpoint must never poison because the repository owner pushed their
        own files (notes, uploaded evidence) mid-run: fetch, require
        fast-forward ancestry, require every changed path to be operator-owned,
        require the ledger blob to be unchanged, then move the worktree.
        Runtime-owned changes are another writer and a changed ledger blob is a
        concurrent writer; both still fail closed.
        """
        if self.worktree is None:
            return False
        head = self._head(self.worktree)
        remote = self._remote()
        if not head or not remote:
            return False
        if head == remote:
            return True
        if self._git(self.worktree, "fetch", "--no-tags", "origin", f"refs/heads/{self.branch}").returncode:
            return False
        fetched = self._git(self.worktree, "rev-parse", "--verify", "FETCH_HEAD")
        if (fetched.returncode or fetched.stdout.strip() != remote or self._remote() != remote
                or self._git(self.worktree, "merge-base", "--is-ancestor", head.decode(), remote.decode()).returncode):
            return False
        diff = self._git(self.worktree, "diff", "--no-renames", "--name-only", "-z", head.decode(), remote.decode())
        paths = list(filter(None, diff.stdout.split(b"\0")))
        if diff.returncode or any(path != self.LEDGER.encode() and _runtime_owned_path(path) for path in paths):
            return False
        if self._git(self.worktree, "checkout", "--detach", "--quiet", remote.decode()).returncode:
            return False
        blob = self._git(self.worktree, "show", f"{remote.decode()}:{self.LEDGER}")
        return not blob.returncode and self._parse(blob.stdout) == self.data

    def _parse(self, content):
        return _parse_separate_state(content)

    def _open(self):
        import tempfile

        try:
            if not isinstance(self.branch, str) or not self.branch:
                return False
            current = self._git(self.root, "symbolic-ref", "--quiet", "--short", "HEAD")
            if (current.returncode or current.stdout.strip() != self.branch.encode()
                    or self._git(self.root, "check-ref-format", "--branch", self.branch).returncode):
                return False
            head = self._head(self.root)
            if not head or self._remote() != head:
                return False
            tree = self._git(self.root, "ls-tree", "HEAD", "--", self.LEDGER)
            if tree.returncode or not tree.stdout.startswith(b"100644 blob "):
                return False
            blob = self._git(self.root, "show", f"HEAD:{self.LEDGER}")
            if blob.returncode:
                return False
            self.data = self._parse(blob.stdout)
            # The ordinary-state publisher compares against the checkout base.
            # Keep its partial article's details until this writer is closed.
            self.protected_partials = {source: record["partial"]["id"]
                                       for source, record in self.data["candidate_news"].items()
                                       if record["partial"]}
            self._temp = tempfile.TemporaryDirectory(prefix="candidate-ledger-")
            self.worktree = Path(self._temp.name) / "worktree"
            added = self._git(self.root, "worktree", "add", "--detach", "--quiet", str(self.worktree), "HEAD")
            return added.returncode == 0
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            return False

    def _initialize_empty(self, routes):
        """Create a never-before-tracked empty ledger with each source route bound.

        The caller must require explicit first-install and writer-pause attestations.
        History checks cannot see discarded/force-pushed history or external copies.
        A failed push may have succeeded remotely and must be inspected, not retried.
        """
        import tempfile

        try:
            if (self.poisoned or self.worktree is not None or not isinstance(self.branch, str) or not self.branch
                    or not isinstance(routes, dict) or set(routes) != SOURCES or len(set(routes.values())) != len(SOURCES)):
                return False
            records = {source: {"version": 1, "source": source, "route": routes[source], "pending": [],
                                "posted": {}, "partial": None} for source in sorted(SOURCES)}
            for source, record in records.items():
                _validate(record, source, routes[source])
            new = {"schema": 1, "candidate_news": records}
            current = self._git(self.root, "symbolic-ref", "--quiet", "--short", "HEAD")
            shallow = self._git(self.root, "rev-parse", "--is-shallow-repository")
            if (current.returncode or current.stdout.strip() != self.branch.encode()
                    or self._git(self.root, "check-ref-format", "--branch", self.branch).returncode
                    or shallow.returncode or shallow.stdout.strip() != b"false"):
                return False
            head = self._head(self.root)
            if not head or self._remote() != head:
                return False
            revision = head.decode()
            directory = self._git(self.root, "ls-tree", revision, "--", "state")
            existing = self._git(self.root, "ls-tree", revision, "--", self.LEDGER)
            main_tree = self._git(self.root, "ls-tree", revision, "--", "state/state.json")
            history = self._git(self.root, "log", "--all", "--format=%H", "--", self.LEDGER)
            if (directory.returncode or not directory.stdout.startswith(b"040000 tree ")
                    or existing.returncode or existing.stdout or main_tree.returncode or history.returncode or history.stdout):
                return False
            if main_tree.stdout:
                if not main_tree.stdout.startswith(b"100644 blob "):
                    return False
                blob = self._git(self.root, "show", f"{revision}:state/state.json")
                if blob.returncode:
                    return False
                main = _strict_json(blob.stdout)
                if (not isinstance(main, dict) or "candidate_news" in main
                        or "candidate_news_storage" in main or _SHARED_RUN_HOLD in main):
                    return False
            self._temp = tempfile.TemporaryDirectory(prefix="candidate-ledger-init-")
            self.worktree = Path(self._temp.name) / "worktree"
            if self._git(self.root, "worktree", "add", "--detach", "--quiet", str(self.worktree), revision).returncode:
                return False
            state_dir = self.worktree / "state"
            path = self.worktree / self.LEDGER
            if state_dir.is_symlink() or not state_dir.is_dir() or path.exists() or path.is_symlink():
                return False
            path.write_text(json.dumps(new, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
            if self._git(self.worktree, "add", "--", self.LEDGER).returncode:
                return False
            staged = self._git(self.worktree, "diff", "--cached", "--name-only", "-z")
            if staged.returncode or staged.stdout != self.LEDGER.encode() + b"\0":
                return False
            commit = self._git(self.worktree, "-c", "user.name=github-actions[bot]",
                               "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                               "commit", "-m", f"auto: initialize candidate ledger {secrets.token_hex(16)} [skip ci]")
            if commit.returncode or self._git(self.worktree, "push", "origin", f"HEAD:refs/heads/{self.branch}").returncode:
                return False
            new_head = self._head(self.worktree)
            if not new_head or self._remote() != new_head:
                return False
            self.data = new
            return True
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            return False

    async def initialize_empty(self, routes):
        ok = await asyncio.to_thread(self._initialize_empty, routes)
        if not ok:
            self.poisoned = True
        await asyncio.to_thread(self._close)
        return ok

    def _encode_state(self, data):
        """Preserve legacy v1; upgraded separate schema uses bounded archives."""
        return _pack_shared_state(data) if data.get("schema") == 2 else data

    def _encode_checkpoint_state(self, data, source, committed, *, protected_ids=frozenset()):
        """Keep legacy v1 unchanged; preserve untouched extended encodings."""
        if data.get("schema") != 2:
            return self._encode_state(data)
        raw = _strict_json(committed)
        packed = _pack_shared_state(data, sources={source}, protected_ids={source: protected_ids})
        for other in SOURCES - {source}:
            packed["candidate_news"][other] = copy.deepcopy(raw["candidate_news"][other])
        return packed

    def _serialize_checkpoint_state(self, data):
        text = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
        if data.get("schema") == 2 and len(text.encode("utf-8")) > _SHARED_FILE_MAX_BYTES:
            raise ValueError("candidate ledger size limit exceeded")
        return text

    def _save(self, source, snapshot):
        try:
            if self.poisoned or self.worktree is None or self.data is None or source not in SOURCES:
                return False
            _validate(snapshot, source, snapshot.get("route") if isinstance(snapshot, dict) else None,
                      max_ids=self.max_ids)
            if not self._advance_to_remote():
                return False
            head = self._head(self.worktree)
            if not head or self._remote() != head:
                return False
            blob = self._git(self.worktree, "show", f"HEAD:{self.LEDGER}")
            if blob.returncode or self._parse(blob.stdout) != self.data:
                return False
            prior = self.data["candidate_news"].get(source)
            if prior is None:
                return False
            snapshot = copy.deepcopy(snapshot)
            # The delivery loop may still hold the full pre-compaction snapshot.
            # Preserve authoritative compacted markers, but never resurrect a missing ID.
            for cid, entry in prior["posted"].items():
                if entry.get("compacted") is True and cid in snapshot["posted"]:
                    snapshot["posted"][cid] = entry
            _candidate_advance(prior, snapshot)
            new = copy.deepcopy(self.data)
            new["candidate_news"][source] = snapshot
            path = self.worktree / self.LEDGER
            protected = {prior["partial"]["id"]} if prior["partial"] else set()
            if source in self.protected_partials:
                protected.add(self.protected_partials[source])
            stored = self._encode_checkpoint_state(new, source, blob.stdout, protected_ids=protected)
            text = self._serialize_checkpoint_state(stored)
            # Validate the exact canonical snapshot before committing it.
            canonical = self._parse(text)
            path.write_text(text, encoding="utf-8")
            if self._git(self.worktree, "add", "--", self.LEDGER).returncode:
                return False
            staged = self._git(self.worktree, "diff", "--cached", "--name-only", "-z")
            if staged.returncode or set(filter(None, staged.stdout.split(b"\0"))) - {self.LEDGER.encode()}:
                return False
            if staged.stdout:
                # Identical concurrent writers can otherwise create the same commit
                # (same parent/tree/author/second), causing both pushes to succeed.
                # A unique commit makes the branch update a meaningful CAS fence.
                commit = self._git(self.worktree, "-c", "user.name=github-actions[bot]",
                                   "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                                   "commit", "-m", f"auto: checkpoint candidate news {secrets.token_hex(16)} [skip ci]")
                if commit.returncode:
                    return False
                if self._git(self.worktree, "push", "origin", f"HEAD:refs/heads/{self.branch}").returncode:
                    return False
            head = self._head(self.worktree)
            if not head or self._remote() != head:
                return False
            self.data = canonical
            return True
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            return False

    def _close(self):
        try:
            if self.worktree is not None:
                self._git(self.root, "worktree", "remove", "--force", str(self.worktree))
        finally:
            if self._temp is not None:
                self._temp.cleanup()
            self.worktree = self._temp = None

    async def open(self):
        ok = await asyncio.to_thread(self._open)
        if not ok:
            self.poisoned = True
            await asyncio.to_thread(self._close)
        return ok

    async def checkpoint(self, source, snapshot):
        ok = await asyncio.to_thread(self._save, source, snapshot)
        if not ok:
            self.poisoned = True
        return ok

    def _reserve_ack(self, source, snapshot):
        """Check both the intent and worst-length acknowledgement before a POST.

        The pending article is kept outside compressed archives through the
        acknowledgement. A Discord ID is at most 32 ASCII digits, so changing
        the placeholder to a real ID cannot enlarge the checked serialization
        or alter a compressed chunk. Concurrent Git changes still fail closed.
        """
        try:
            if self.poisoned or self.worktree is None or self.data is None or source not in SOURCES:
                return False
            if not self._advance_to_remote():
                return False
            head = self._head(self.worktree)
            if not head or self._remote() != head:
                return False
            blob = self._git(self.worktree, "show", f"HEAD:{self.LEDGER}")
            if blob.returncode or self._parse(blob.stdout) != self.data:
                return False
            prior = self.data["candidate_news"][source]
            candidate = copy.deepcopy(snapshot)
            for cid, entry in prior["posted"].items():
                if entry.get("compacted") is True and cid in candidate["posted"]:
                    candidate["posted"][cid] = entry
            _validate(candidate, source, prior["route"], max_ids=self.max_ids)
            _candidate_advance(prior, candidate)
            partial = candidate["partial"]
            if not partial or partial["inflight"] or len(partial["messages"]) >= partial["pages"]:
                return False
            protected = {partial["id"]}
            if source in self.protected_partials:
                protected.add(self.protected_partials[source])
            partial["inflight"] = True
            intended = copy.deepcopy(self.data)
            intended["candidate_news"][source] = candidate
            intent_stored = self._encode_checkpoint_state(intended, source, blob.stdout, protected_ids=protected)
            intent_text = self._serialize_checkpoint_state(intent_stored)
            intent = self._parse(intent_text)
            ack = intent["candidate_news"][source]
            partial = ack["partial"]
            # Choose a valid maximum-length ID different from previous pages.
            placeholder = next(str(n).zfill(32) for n in range(121) if str(n).zfill(32) not in partial["messages"])
            partial["messages"].append(placeholder)
            partial["inflight"] = False
            if len(partial["messages"]) == partial["pages"]:
                ack["posted"][partial["id"]] = {"messages": list(partial["messages"]),
                                                  "signature": partial["signature"]}
                ack["pending"].pop(0)
                ack["partial"] = None
            _validate(ack, source, prior["route"], max_ids=self.max_ids)
            ack_stored = self._encode_checkpoint_state(intent, source, intent_text, protected_ids=protected)
            self._parse(self._serialize_checkpoint_state(ack_stored))
            return self._remote() == head
        except (OSError, ValueError, TypeError, KeyError, StopIteration, UnicodeError, subprocess.SubprocessError):
            return False

    async def reserve_ack(self, source, snapshot):
        return await asyncio.to_thread(self._reserve_ack, source, snapshot)

    async def close(self):
        await asyncio.to_thread(self._close)


def _strict_json(content):
    """Reject ambiguous JSON rather than silently discard duplicate object keys."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def invalid_constant(_value):
        raise ValueError("non-finite JSON number")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("non-finite JSON number")
        return number

    return json.loads(content, object_pairs_hook=unique, parse_constant=invalid_constant, parse_float=finite_float)


# Archives are used in shared state and upgraded separate rollback. Older
# runtimes cannot read them; these limits are hard safety bounds.
_ARCHIVE_MAX_BYTES = 8 * 1024 * 1024
_ARCHIVE_MIN_POSTED = 200
_ARCHIVE_RETAIN_POSTED = 100
_ARCHIVE_CHUNK_RECORDS = 1000
_ARCHIVE_TOTAL_BYTES = 48 * 1024 * 1024
_ARCHIVE_EXPANDED_TOTAL_BYTES = 64 * 1024 * 1024
_SHARED_FILE_MAX_BYTES = 64 * 1024 * 1024
# Only completed records are eligible; unresolved/queued evidence is untouched.
# Keep recent details for operations while retaining every older exact article ID.
_ID_ONLY_TRIGGER = 20000
_ID_ONLY_RETAIN = 1000


def _archive_manifest(count, chunks):
    manifest = [count, [[chunk["count"], chunk["sha256"]] for chunk in chunks]]
    return hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode("ascii")).hexdigest()


def _archive_chunk(records):
    payload = json.dumps(records, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")
    if len(payload) > _ARCHIVE_MAX_BYTES:
        raise ValueError("archive expansion limit exceeded")
    compressed = zlib.compress(payload, 9)
    if len(compressed) > _ARCHIVE_MAX_BYTES:
        raise ValueError("archive size limit exceeded")
    return ({"count": len(records), "sha256": hashlib.sha256(payload).hexdigest(),
             "data": base64.b64encode(compressed).decode("ascii")}, len(payload))


def _expand_archive_chunk(chunk):
    if (not isinstance(chunk, dict) or set(chunk) != {"count", "sha256", "data"}
            or type(chunk["count"]) is not int or not 0 <= chunk["count"] <= MAX_SHARED_IDS
            or not isinstance(chunk["sha256"], str) or not isinstance(chunk["data"], str)
            or len(chunk["data"]) > 4 * ((_ARCHIVE_MAX_BYTES + 2) // 3)):
        raise ValueError("invalid candidate archive")
    try:
        compressed = base64.b64decode(chunk["data"], validate=True)
        if len(compressed) > _ARCHIVE_MAX_BYTES or base64.b64encode(compressed).decode("ascii") != chunk["data"]:
            raise ValueError("invalid archive encoding")
        decoder = zlib.decompressobj()
        payload = decoder.decompress(compressed, _ARCHIVE_MAX_BYTES + 1)
        if (len(payload) > _ARCHIVE_MAX_BYTES or not decoder.eof or decoder.unconsumed_tail or decoder.unused_data
                or hashlib.sha256(payload).hexdigest() != chunk["sha256"]):
            raise ValueError("invalid archive payload")
        records = _strict_json(payload)
    except (binascii.Error, zlib.error, UnicodeError, TypeError) as exc:
        raise ValueError("invalid candidate archive") from exc
    if not isinstance(records, dict) or len(records) != chunk["count"]:
        raise ValueError("invalid archived records")
    return records, len(payload)


def compact_completed(record, source, route, *, retain=100, protected_ids=frozenset()):
    """Build a v2 candidate record; preserve every ID and message.

    Oldest means earliest first Discord message ID, not publisher article date.
    This makes no assertion about the publisher's ordering or future listings.
    The archive is bounded and fail-closed, not a promise of unlimited retention.
    """
    if type(retain) is not int or retain < 0:
        raise ValueError("invalid active retention")
    value = _validate(record, source, route, max_ids=MAX_SHARED_IDS)
    ids = sorted((cid for cid in value["posted"] if cid not in protected_ids),
                 key=lambda cid: (int(value["posted"][cid]["messages"][0]), cid))
    archived = {cid: value["posted"].pop(cid) for cid in ids[:max(0, len(ids) - retain)]}
    if len(record["posted"]) + len(record["pending"]) <= 10000:
        value["version"] = 2
        chunk, _ = _archive_chunk(archived)
        value["archive"] = {"format": "zlib-json-v1", **chunk}
    else:
        keys = list(archived)
        chunks = []
        total_encoded = total_expanded = 0
        for i in range(0, len(keys), _ARCHIVE_CHUNK_RECORDS):
            chunk, expanded_size = _archive_chunk({cid: archived[cid] for cid in keys[i:i + _ARCHIVE_CHUNK_RECORDS]})
            total_encoded += len(chunk["data"])
            total_expanded += expanded_size
            if total_encoded > _ARCHIVE_TOTAL_BYTES or total_expanded > _ARCHIVE_EXPANDED_TOTAL_BYTES:
                raise ValueError("total archive size limit exceeded")
            chunks.append(chunk)
        value["version"] = 3
        value["archive"] = {"format": "zlib-json-chunks-v1", "count": len(archived), "chunks": chunks,
                            "sha256": _archive_manifest(len(archived), chunks)}
    return value


def compact_completed_ids(record, source, route, *, protected_ids=frozenset()):
    """Discard older completed signatures, retaining article and message IDs.

    The previous state remains in Git history but is not relied on for deduplication.
    Compacted markers are irreversible in the current snapshot and need upgraded readers.
    Unfinished revisions retain their full receipt and repair marker until confirmed.
    """
    value = _validate(record, source, route, max_ids=MAX_SHARED_IDS)
    details = [cid for cid, entry in value["posted"].items()
               if entry.get("compacted") is not True and cid not in protected_ids
               and not entry.get("recheck", {}).get("pending")]
    details.sort(key=lambda cid: (int(value["posted"][cid]["messages"][0]), cid))
    for cid in details[:max(0, len(details) - _ID_ONLY_RETAIN)]:
        value["posted"][cid] = {"compacted": True, "messages": value["posted"][cid]["messages"]}
    ids = sorted(cid for cid, entry in value["posted"].items() if entry.get("compacted") is True)
    chunks = []
    total_encoded = total_expanded = 0
    for i in range(0, len(ids), _ARCHIVE_CHUNK_RECORDS):
        chunk, expanded_size = _archive_chunk({cid: value["posted"].pop(cid) for cid in ids[i:i + _ARCHIVE_CHUNK_RECORDS]})
        total_encoded += len(chunk["data"])
        total_expanded += expanded_size
        if total_encoded > _ARCHIVE_TOTAL_BYTES or total_expanded > _ARCHIVE_EXPANDED_TOTAL_BYTES:
            raise ValueError("total archive size limit exceeded")
        chunks.append(chunk)
    value["version"] = 4
    value["archive"] = {"format": "zlib-json-id-chunks-v1", "count": len(ids), "chunks": chunks,
                        "sha256": _archive_manifest(len(ids), chunks)}
    return value


def expand_completed(record, source, route):
    """Strictly decode v2/v3 evidence archives or v4 exact-ID archives."""
    if (not isinstance(record, dict)
            or set(record) != {"version", "source", "route", "pending", "posted", "partial", "archive"}
            or type(record["version"]) is not int or record["version"] not in (2, 3, 4)
            or not isinstance(record["posted"], dict)):
        raise ValueError("invalid archived candidate state")
    archive = record["archive"]
    if record["version"] == 2:
        if (not isinstance(archive, dict) or set(archive) != {"format", "count", "sha256", "data"}
                or archive["format"] != "zlib-json-v1" or type(archive["count"]) is not int
                or not 0 <= archive["count"] <= 10000):
            raise ValueError("invalid candidate archive")
        archived, _ = _expand_archive_chunk({key: archive[key] for key in ("count", "sha256", "data")})
    else:
        if (not isinstance(archive, dict) or set(archive) != {"format", "count", "chunks", "sha256"}
                or archive["format"] != ("zlib-json-id-chunks-v1" if record["version"] == 4 else "zlib-json-chunks-v1")
                or type(archive["count"]) is not int
                or not 0 <= archive["count"] <= MAX_SHARED_IDS or not isinstance(archive["chunks"], list)
                or not isinstance(archive["sha256"], str)
                or len(archive["chunks"]) > (MAX_SHARED_IDS + _ARCHIVE_CHUNK_RECORDS - 1) // _ARCHIVE_CHUNK_RECORDS):
            raise ValueError("invalid segmented candidate archive")
        archived = {}
        size = expanded_size = 0
        for chunk in archive["chunks"]:
            if (not isinstance(chunk, dict) or not isinstance(chunk.get("data"), str)
                    or type(chunk.get("count")) is not int or not 1 <= chunk["count"] <= _ARCHIVE_CHUNK_RECORDS):
                raise ValueError("invalid archive chunk")
            size += len(chunk["data"])
            if size > _ARCHIVE_TOTAL_BYTES:
                raise ValueError("total archive size limit exceeded")
            part, part_size = _expand_archive_chunk(chunk)
            expanded_size += part_size
            if expanded_size > _ARCHIVE_EXPANDED_TOTAL_BYTES:
                raise ValueError("total archive expansion limit exceeded")
            if any(cid in archived or cid in record["posted"] for cid in part):
                raise ValueError("duplicate archived IDs")
            archived.update(part)
        if (len(archived) != archive["count"]
                or _archive_manifest(archive["count"], archive["chunks"]) != archive["sha256"]):
            raise ValueError("invalid archive manifest")
    if set(archived) & set(record["posted"]):
        raise ValueError("duplicate archived IDs")
    if record["version"] == 4:
        if (any(not isinstance(entry, dict) or set(entry) != {"compacted", "messages"}
                or entry["compacted"] is not True for entry in archived.values())
                or any(isinstance(entry, dict) and "compacted" in entry for entry in record["posted"].values())):
            raise ValueError("invalid exact-ID archive")
    elif any(isinstance(entry, dict) and "compacted" in entry
             for entry in (*archived.values(), *record["posted"].values())):
        raise ValueError("invalid full-evidence archive")
    expanded = copy.deepcopy(record)
    del expanded["archive"]
    expanded["version"] = 1
    expanded["posted"] = {**archived, **expanded["posted"]}
    return _validate(expanded, source, route, max_ids=MAX_SHARED_IDS)


def _pack_shared_state(value, *, sources=None, protected_ids=None):
    """Pack completed history; only large histories lose older message details.

    Every exact article ID remains indexed. Queued and in-flight evidence is never
    compacted. An incompatible size/codec error holds rather than dropping IDs;
    small legacy-sized records may instead remain uncompressed.
    """
    stored = copy.deepcopy(value)
    if protected_ids is None:
        protected_ids = {}
    if (not isinstance(protected_ids, dict) or not set(protected_ids) <= SOURCES
            or any(not isinstance(ids, (set, frozenset)) for ids in protected_ids.values())):
        raise ValueError("invalid protected candidate IDs")
    if sources is not None and (not isinstance(sources, (set, frozenset)) or not sources <= SOURCES):
        raise ValueError("invalid archive source selection")
    for source, record in stored["candidate_news"].items():
        _validate(record, source, record.get("route") if isinstance(record, dict) else None, max_ids=MAX_SHARED_IDS)
        if sources is not None and source not in sources:
            continue
        id_only = (len(record["posted"]) >= _ID_ONLY_TRIGGER
                   or any(entry.get("compacted") is True for entry in record["posted"].values()))
        if (not id_only and len(record["posted"]) < _ARCHIVE_MIN_POSTED
                and len(record["posted"]) + len(record["pending"]) <= 10000):
            continue
        try:
            packed = (compact_completed_ids(record, source, record["route"],
                                            protected_ids=protected_ids.get(source, frozenset())) if id_only else
                      compact_completed(record, source, record["route"], retain=_ARCHIVE_RETAIN_POSTED,
                                        protected_ids=protected_ids.get(source, frozenset())))
        except ValueError:
            # Above the legacy bound the segmented archive is mandatory: do not
            # create an oversized plain record that an old runtime cannot read.
            if id_only or len(record["posted"]) + len(record["pending"]) > 10000:
                raise
            continue
        plain_size = len(json.dumps(record, indent=2, ensure_ascii=False, sort_keys=True))
        packed_size = len(json.dumps(packed, indent=2, ensure_ascii=False, sort_keys=True))
        if packed_size < plain_size or id_only or len(record["posted"]) + len(record["pending"]) > 10000:
            expanded = expand_completed(packed, source, record["route"])
            if id_only:
                if (set(expanded["posted"]) != set(record["posted"])
                        or expanded["pending"] != record["pending"] or expanded["partial"] != record["partial"]):
                    raise ValueError("exact-ID archive round-trip mismatch")
                _candidate_advance(record, expanded, allow_compaction=True)
            elif expanded != record:
                raise ValueError("archive round-trip mismatch")
            stored["candidate_news"][source] = packed
    return stored


def _valid_main_state(value):
    """Reject malformed known feature slots instead of letting State replace them."""
    # The retired kit slot remains opaque: validate/preserve old evidence, never activate it.
    slots = ("heartbeat", "bootstrapped", "schedule", "codes", "icons", "news", "maintenance", "beta")
    return (isinstance(value, dict) and type(value.get("schema")) is int and value["schema"] == 1
            and all(key not in value or isinstance(value[key], dict) for key in slots))


def _parse_separate_state(content, *, expected_sources=None):
    value = _strict_json(content)
    if (not isinstance(value, dict) or set(value) != {"schema", "candidate_news"}
            or type(value["schema"]) is not int or value["schema"] not in (1, 2)):
        raise ValueError("invalid candidate ledger")
    records = value["candidate_news"]
    if not isinstance(records, dict) or not set(records) <= SOURCES:
        raise ValueError("invalid candidate ledger")
    expected = SOURCES if expected_sources is None else expected_sources
    if (value["schema"] == 2 and (set(records) != expected
            or len(content.encode("utf-8") if isinstance(content, str) else content) > _SHARED_FILE_MAX_BYTES)):
        raise ValueError("invalid expanded candidate ledger")
    routes = []
    for source, record in records.items():
        route = record.get("route") if isinstance(record, dict) else None
        if value["schema"] == 2 and isinstance(record, dict) and type(record.get("version")) is int and record["version"] in (2, 3, 4):
            records[source] = expand_completed(record, source, route)
        else:
            _validate(record, source, route, max_ids=MAX_SHARED_IDS if value["schema"] == 2 else None)
            if any("compacted" in entry for entry in record["posted"].values()):
                raise ValueError("compacted entries require an exact-ID archive")
        routes.append(route)
    if value["schema"] == 2 and len(set(routes)) != len(expected):
        raise ValueError("candidate routes are not distinct")
    return value

def prepare_shared_state(state_content, ledger_content, routes):
    """Build an exact shared-state candidate for offline review; never write or send.

    The operator must provide the independently checked fingerprints of all
    existing live destinations. An ambiguous, already-migrated or partial input
    is rejected rather than guessed. Both inputs remain the rollback evidence.
    """
    state, ledger = _strict_json(state_content), _parse_separate_state(ledger_content)
    if (not _valid_main_state(state) or _SHARED_RUN_HOLD in state
            or "candidate_news" in state or "candidate_news_storage" in state):
        raise ValueError("invalid or already migrated main state")
    if set(ledger["candidate_news"]) != SOURCES:
        raise ValueError("invalid or incomplete candidate ledger")
    if not isinstance(routes, dict) or set(routes) != SOURCES:
        raise ValueError("complete distinct candidate routes required")
    for source in SOURCES:
        _validate(ledger["candidate_news"][source], source, routes[source],
                  max_ids=MAX_SHARED_IDS if ledger["schema"] == 2 else None)
    if len(set(routes.values())) != len(SOURCES):
        raise ValueError("complete distinct candidate routes required")
    result = copy.deepcopy(state)
    result["candidate_news_storage"] = "shared-v1"
    result["candidate_news"] = copy.deepcopy(ledger["candidate_news"])
    return result


def prepare_separate_state(shared_content, routes):
    """Split the *current* shared snapshot without throwing away later deliveries.

    This is a pure rollback preparation, not an authorization to restore an old
    commit or run older code. External writers must be stopped for any cutover.
    """
    shared = _parse_shared_state(shared_content)
    if _SHARED_RUN_HOLD in shared:
        raise ValueError("shared monitor hold requires reconciliation")
    if not isinstance(routes, dict) or set(routes) != SOURCES:
        raise ValueError("complete distinct candidate routes required")
    for source in SOURCES:
        _validate(shared["candidate_news"][source], source, routes[source], max_ids=MAX_SHARED_IDS)
    if len(set(routes.values())) != len(SOURCES):
        raise ValueError("complete distinct candidate routes required")
    state = copy.deepcopy(shared)
    records = state.pop("candidate_news")
    del state["candidate_news_storage"]
    # An old separate runtime cannot represent more than 10,000 IDs. Keep the
    # legacy encoding whenever possible; otherwise require the upgraded reader.
    extended = any(len(record["posted"]) + len(record["pending"]) > 10000
                   or any(entry.get("compacted") is True for entry in record["posted"].values())
                   for record in records.values())
    # Preserve the latest validated encoding exactly; rollback must not trigger
    # additional detail deletion merely because it changed storage mode.
    stored_records = _strict_json(shared_content)["candidate_news"] if extended else records
    ledger = {"schema": 2 if extended else 1, "candidate_news": copy.deepcopy(stored_records)}
    return state, ledger


def _parse_shared_state(content, *, expected_sources=None):
    if (not isinstance(content, (str, bytes))
            or len(content.encode("utf-8") if isinstance(content, str) else content) > _SHARED_FILE_MAX_BYTES):
        raise ValueError("shared state size limit exceeded")
    value = _strict_json(content)
    if not _valid_main_state(value) or value.get("candidate_news_storage") != "shared-v1":
        raise ValueError("invalid shared ledger")
    if _SHARED_RUN_HOLD in value and not _valid_run_token(value[_SHARED_RUN_HOLD]):
        raise ValueError("invalid shared monitor hold")
    records = value.get("candidate_news")
    expected = SOURCES if expected_sources is None else expected_sources
    if not isinstance(records, dict) or set(records) != expected:
        raise ValueError("invalid shared ledger records")
    routes = []
    for source, record in records.items():
        route = record.get("route") if isinstance(record, dict) else None
        if isinstance(record, dict) and type(record.get("version")) is int and record["version"] in (2, 3, 4):
            records[source] = expand_completed(record, source, route)
        else:
            _validate(record, source, route, max_ids=MAX_SHARED_IDS)
            if any("compacted" in entry for entry in record["posted"].values()):
                raise ValueError("compacted entries require an exact-ID archive")
        routes.append(route)
    if len(set(routes)) != len(expected):
        raise ValueError("candidate routes are not distinct")
    return value


def prepare_candidate_source_addition(content, routes, new_source, *, storage):
    """Prepare, but never write, one new route-bound candidate record.

    The newly reviewed runtime must already register exactly one more source than
    the supplied snapshot. All prior routes and records, including packed archives,
    are preserved. An operator must independently establish that the new channel
    has no untracked deliveries and pause every writer before any attended commit.
    This function cannot establish either condition or the authenticity of a backup.
    """
    if (not isinstance(new_source, str) or new_source not in SOURCES
            or new_source not in CANDIDATE_SOURCE_ADDITION_ALLOWLIST
            or not isinstance(routes, dict) or set(routes) != SOURCES
            or any(not isinstance(route, str) for route in routes.values())
            or len(set(routes.values())) != len(SOURCES)):
        raise ValueError("complete distinct candidate routes required")
    existing = SOURCES - {new_source}
    if storage == "shared":
        expanded = _parse_shared_state(content, expected_sources=existing)
        if _SHARED_RUN_HOLD in expanded:
            raise ValueError("shared monitor hold requires reconciliation")
        stored = _strict_json(content)
        records = expanded["candidate_news"]
    elif storage == "separate":
        expanded = _parse_separate_state(content, expected_sources=existing)
        stored = _strict_json(content)
        records = expanded["candidate_news"]
        if set(records) != existing:
            raise ValueError("invalid candidate ledger")
    else:
        raise ValueError("invalid candidate storage mode")
    extended = storage == "shared" or (storage == "separate" and stored["schema"] == 2)
    for source in existing:
        _validate(records[source], source, routes[source], max_ids=MAX_SHARED_IDS if extended else None)
    new = {"version": 1, "source": new_source, "route": routes[new_source],
           "pending": [], "posted": {}, "partial": None}
    _validate(new, new_source, routes[new_source])
    result = copy.deepcopy(stored)
    result["candidate_news"][new_source] = new
    return result


def _candidate_advance(before, after, *, allow_compaction=False):
    """Reject changes to committed delivery identities and incomplete evidence.

    Both records must already be validated. Monotonic recheck metadata may advance,
    but original signatures/message IDs remain immutable. Explicit compaction may
    remove only completed signatures, retaining exact message IDs. Reviewed
    reconciliation may clear an in-flight flag when an operator proves it absent;
    this check cannot independently prove a Discord outcome.
    """
    from .candidate_news_revision import completed_advance

    if (before["route"] != after["route"] or before["source"] != after["source"]
            or any(not completed_advance(record, after["posted"].get(cid)) and not (
                allow_compaction and not record.get("recheck", {}).get("pending")
                and after["posted"].get(cid) == {
                    "compacted": True, "messages": record["messages"]})
                for cid, record in before["posted"].items())):
        raise ValueError("candidate evidence changed or disappeared")
    remaining = {row["id"]: row for row in after["pending"]}
    if any(remaining.get(row["id"]) != row and row["id"] not in after["posted"] for row in before["pending"]):
        raise ValueError("candidate pending record changed or disappeared")
    partial = before["partial"]
    if partial:
        next_partial = after["partial"]
        if next_partial and next_partial["id"] == partial["id"]:
            if (next_partial["signature"] != partial["signature"] or next_partial["pages"] != partial["pages"]
                    or next_partial["messages"][:len(partial["messages"])] != partial["messages"]):
                raise ValueError("candidate partial evidence changed")
        else:
            completed = after["posted"].get(partial["id"])
            if (not isinstance(completed, dict) or completed.get("signature") != partial["signature"]
                    or not isinstance(completed.get("messages"), list)
                    or completed["messages"][:len(partial["messages"])] != partial["messages"]
                    or len(completed["messages"]) != partial["pages"]):
                raise ValueError("candidate partial evidence disappeared")


def reconcile_shared_state(base_content, local_content, remote_content):
    """Prepare a monitor snapshot atop candidate-only remote changes, or hold.

    This pure operation does not prove ancestry, remote identity, or durable push;
    the caller must establish those separately. Never merge concurrent ordinary
    feature changes or accept a monitor that modified the candidate records.
    """
    base = _parse_shared_state(base_content)
    local = _parse_shared_state(local_content)
    remote = _parse_shared_state(remote_content)
    if local.get(_SHARED_RUN_HOLD) != base.get(_SHARED_RUN_HOLD):
        raise ValueError("monitor modified the committed run hold")
    if local["candidate_news"] != base["candidate_news"]:
        raise ValueError("monitor modified candidate records")
    remote_ordinary = {k: v for k, v in remote.items() if k != "candidate_news"}
    base_ordinary = {k: v for k, v in base.items() if k != "candidate_news"}
    if (json.dumps(remote_ordinary, sort_keys=True, ensure_ascii=False)
            != json.dumps(base_ordinary, sort_keys=True, ensure_ascii=False)):
        raise ValueError("remote ordinary state changed")
    for source in SOURCES:
        _candidate_advance(base["candidate_news"][source], remote["candidate_news"][source], allow_compaction=True)
    result = copy.deepcopy(local)
    result["candidate_news"] = copy.deepcopy(remote["candidate_news"])
    return result


_RUNTIME_OWNED_PREFIXES = (
    b"gamexpress/", b"tools/", b"tests/", b"config/", b"state/", b".github/",
    b"docs/", b"previews/", b"archive/",
)
_RUNTIME_OWNED_FILES = frozenset({
    b"requirements.txt", b"requirements-full.txt", b"ruff.toml", b".gitignore",
    b".gitmodules", b"pyproject.toml", b"setup.py", b"setup.cfg", b"MANIFEST.in",
})


def _runtime_owned_path(path: bytes) -> bool:
    """Whether a remote change to `path` is another writer of the deployed runtime.

    The monitor and the production sync own these paths, so a remote change to
    any of them while a run is in flight fails closed. Everything else in the
    production repository — operator notes, uploaded diagnostic folders, any
    future top-level file or directory — is the operator's own content by
    definition: the monitor never reads, writes, or stages it, and it must never
    hold, poison, or delay a run. Callers exclude this class's own ledger path
    (its remote change is the checkpoint CAS itself) rather than relying on the
    prefix list.
    """
    return path in _RUNTIME_OWNED_FILES or bool(path.startswith(_RUNTIME_OWNED_PREFIXES))


class ExperimentalSharedGitLedger(IsolatedGitLedger):
    """Detached candidate checkpoint writer for experimental shared-file mode.

    It changes only candidate records from its committed remote snapshot; ordinary
    monitor changes use a separate publisher and migration remains attended.
    """

    LEDGER = "state/state.json"
    OLD_LEDGER = "state/candidate_news.json"
    max_ids = MAX_SHARED_IDS

    # Retry only verification/local FF of this invocation's immutable commit.
    # This helper never repeats a write or chooses a different commit.
    CONFIRM_ATTEMPTS = 3

    def _confirm_exact_commit(self, parent, final):
        for attempt in range(self.CONFIRM_ATTEMPTS):
            if attempt:
                sleep(0.25 * attempt)
            try:
                self.phase = "confirm-remote-before-checkout"
                remote = self._remote()
                if remote is None:
                    continue
                if remote != final:
                    return False
                self.phase = "checkout-inspect"
                current = self._git(self.root, "symbolic-ref", "--quiet", "--short", "HEAD")
                head = self._head(self.root)
                if (current.returncode or current.stdout.strip() != self.branch.encode()
                        or head not in (parent, final)
                        or self._git(self.root, "diff", "--quiet").returncode
                        or self._git(self.root, "diff", "--cached", "--quiet").returncode):
                    return False
                self.phase = "checkout-fast-forward"
                if head != final and self._git(self.root, "merge", "--ff-only", final.decode()).returncode:
                    continue
                self.phase = "confirm-checkout"
                if self._head(self.root) != final:
                    return False
                self.phase = "confirm-remote-after-checkout"
                remote = self._remote()
                if remote == final:
                    return True
                if remote is not None:
                    return False
            except (OSError, subprocess.SubprocessError):
                # An unavailable read/FF is not proof of rejection or acceptance.
                # Every attempt starts again with exact remote + clean checkout checks.
                continue
        return False

    def _parse(self, content):
        return _parse_shared_state(content)

    def _encode_state(self, data):
        return _pack_shared_state(data)

    def _encode_checkpoint_state(self, data, source, committed, *, protected_ids=frozenset()):
        # _save has validated and compared the entire expanded committed state
        # with self.data. Preserve the original on-disk encodings for unchanged
        # sources; recompressing their archives at every page is unnecessary.
        raw = _strict_json(committed)
        packed = _pack_shared_state(data, sources={source}, protected_ids={source: protected_ids})
        for other in SOURCES - {source}:
            packed["candidate_news"][other] = copy.deepcopy(raw["candidate_news"][other])
        return packed

    def _serialize_checkpoint_state(self, data):
        text = super()._serialize_checkpoint_state(data)
        if len(text.encode("utf-8")) > _SHARED_FILE_MAX_BYTES:
            raise ValueError("shared state size limit exceeded")
        return text

    def _refresh_evidence_only(self):
        """Fast-forward unrelated uploaded evidence, never runtime or ledger changes."""
        if not isinstance(self.branch, str) or not self.branch:
            return False
        current = self._git(self.root, "symbolic-ref", "--quiet", "--short", "HEAD")
        if (current.returncode or current.stdout.strip() != self.branch.encode()
                or self._git(self.root, "check-ref-format", "--branch", self.branch).returncode
                or self._git(self.root, "diff", "--cached", "--quiet").returncode):
            return False
        head = self._head(self.root)
        remote = self._remote()
        if not head or not remote:
            return False
        if head == remote:
            return True
        if self._git(self.root, "fetch", "--no-tags", "origin", f"refs/heads/{self.branch}").returncode:
            return False
        fetched = self._git(self.root, "rev-parse", "--verify", "FETCH_HEAD")
        if (fetched.returncode or fetched.stdout.strip() != remote or self._remote() != remote
                or self._git(self.root, "merge-base", "--is-ancestor", head.decode(), remote.decode()).returncode):
            return False
        diff = self._git(self.root, "diff", "--no-renames", "--name-only", "-z", head.decode(), remote.decode())
        paths = list(filter(None, diff.stdout.split(b"\0")))
        if diff.returncode or not paths or any(_runtime_owned_path(path) for path in paths):
            return False
        if self._git(self.root, "merge", "--ff-only", remote.decode()).returncode:
            return False
        return self._head(self.root) == remote and self._remote() == remote

    def _open(self):
        try:
            if not self._refresh_evidence_only():
                return False
            old = self._git(self.root, "ls-tree", "HEAD", "--", self.OLD_LEDGER)
            if old.returncode or old.stdout:
                return False
            return super()._open()
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    def _initialize_empty(self, routes):
        # A missing shared state is never treated as a first install.
        return False


class ExperimentalSharedMigration(ExperimentalSharedGitLedger):
    """Experimental attended migration to shared state in one commit.

    Pause all writers and independently verify destination fingerprints. A prior
    commit remains Git history, but reverting that commit after later deliveries
    would discard evidence and is not a safe rollback.
    """

    def _migrate(self, routes, expected_head, writers_paused, *, rollback=False):
        import tempfile

        try:
            if (self.poisoned or self.worktree is not None or writers_paused is not True
                    or not isinstance(expected_head, str) or not isinstance(self.branch, str) or not self.branch):
                return False
            current = self._git(self.root, "symbolic-ref", "--quiet", "--short", "HEAD")
            head = self._head(self.root)
            if (current.returncode or current.stdout.strip() != self.branch.encode()
                    or self._git(self.root, "check-ref-format", "--branch", self.branch).returncode
                    or not head or head.decode() != expected_head or self._remote() != head
                    or self._git(self.root, "diff", "--quiet").returncode
                    or self._git(self.root, "diff", "--cached", "--quiet").returncode):
                return False
            for path in (self.LEDGER, self.OLD_LEDGER):
                entry = self._git(self.root, "ls-tree", expected_head, "--", path)
                working = self.root / path
                if entry.returncode or working.is_symlink() or working.parent.is_symlink():
                    return False
                if rollback and path == self.OLD_LEDGER:
                    if entry.stdout or working.exists():
                        return False
                elif not entry.stdout.startswith(b"100644 blob ") or not working.is_file():
                    return False
            state_blob = self._git(self.root, "show", f"{expected_head}:{self.LEDGER}")
            if state_blob.returncode:
                return False
            if rollback:
                new_state, new_ledger = prepare_separate_state(state_blob.stdout, routes)
            else:
                candidate_blob = self._git(self.root, "show", f"{expected_head}:{self.OLD_LEDGER}")
                if candidate_blob.returncode:
                    return False
                prepared = prepare_shared_state(state_blob.stdout, candidate_blob.stdout, routes)
                original = _strict_json(candidate_blob.stdout)
                if original["schema"] == 2:
                    # Avoid deleting further details during a storage-only transition.
                    prepared["candidate_news"] = copy.deepcopy(original["candidate_news"])
                    new_state = prepared
                else:
                    new_state = _pack_shared_state(prepared)
                new_ledger = None
            self._temp = tempfile.TemporaryDirectory(prefix="shared-migration-")
            self.worktree = Path(self._temp.name) / "worktree"
            if self._git(self.root, "worktree", "add", "--detach", "--quiet", str(self.worktree), expected_head).returncode:
                return False
            state_text = self._serialize_checkpoint_state(new_state) if not rollback else (
                json.dumps(new_state, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n")
            (self.worktree / self.LEDGER).write_text(state_text, encoding="utf-8")
            if rollback:
                ledger_text = json.dumps(new_ledger, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
                if new_ledger.get("schema") == 2 and len(ledger_text.encode("utf-8")) > _SHARED_FILE_MAX_BYTES:
                    return False
                (self.worktree / self.OLD_LEDGER).write_text(ledger_text, encoding="utf-8")
                staged_ok = self._git(self.worktree, "add", "--", self.LEDGER, self.OLD_LEDGER).returncode == 0
            else:
                staged_ok = (self._git(self.worktree, "add", "--", self.LEDGER).returncode == 0
                             and self._git(self.worktree, "rm", "--", self.OLD_LEDGER).returncode == 0)
            if not staged_ok:
                return False
            staged = self._git(self.worktree, "diff", "--cached", "--name-only", "-z")
            if staged.returncode or set(filter(None, staged.stdout.split(b"\0"))) != {
                    self.LEDGER.encode(), self.OLD_LEDGER.encode()}:
                return False
            operation = "rollback shared state" if rollback else "migrate shared state"
            commit = self._git(self.worktree, "-c", "user.name=github-actions[bot]",
                               "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                               "commit", "-m", f"auto: {operation} {secrets.token_hex(16)} [skip ci]")
            if commit.returncode or self._git(self.worktree, "push", "origin", f"HEAD:refs/heads/{self.branch}").returncode:
                return False
            final = self._head(self.worktree)
            return final is not None and self._remote() == final
        except (OSError, ValueError, TypeError, UnicodeError, subprocess.SubprocessError):
            return False

    async def migrate(self, routes, *, expected_head, writers_paused=False):
        ok = await asyncio.to_thread(self._migrate, routes, expected_head, writers_paused)
        if not ok:
            self.poisoned = True
        await asyncio.to_thread(self._close)
        return ok


class ExperimentalSharedRollback(ExperimentalSharedMigration):
    """Split the current shared state in one commit, not a revert to old history.

    Experimental attended operation: ensure the deployed runtime supports the
    separate ledger before restarting writers. A failed push is ambiguous.
    """

    async def rollback(self, routes, *, expected_head, writers_paused=False):
        ok = await asyncio.to_thread(self._migrate, routes, expected_head, writers_paused, rollback=True)
        if not ok:
            self.poisoned = True
        await asyncio.to_thread(self._close)
        return ok


class ExperimentalCandidateSourceAddition(IsolatedGitLedger):
    """Attended, no-send addition of one registered source to the latest ledger.

    The caller must independently verify the new destination has no untracked
    deliveries and pause every writer. Failed pushes can have succeeded remotely;
    inspect the authority before retrying. This does not deploy source code.
    """

    MAIN = "state/state.json"
    SEPARATE = "state/candidate_news.json"
    MAX_HISTORY_COMMITS = 10000

    def _never_recorded(self, source):
        """Check reachable full history; external or force-pushed evidence is unknowable."""
        shallow = self._git(self.root, "rev-parse", "--is-shallow-repository")
        history = self._git(self.root, "log", "--all", "--full-history", "--format=%H", "--", self.MAIN, self.SEPARATE)
        commits = history.stdout.splitlines()
        if (shallow.returncode or shallow.stdout.strip() != b"false" or history.returncode
                or not commits or len(commits) > self.MAX_HISTORY_COMMITS):
            return False
        # Deduplicate unchanged blobs: a history commit can change either file.
        checked = set()
        for commit in commits:
            for path in (self.MAIN, self.SEPARATE):
                entry = self._git(self.root, "ls-tree", commit.decode(), "--", path)
                if entry.returncode:
                    return False
                if not entry.stdout:
                    continue
                fields = entry.stdout.split()
                if len(fields) != 4 or fields[0] != b"100644" or fields[1] != b"blob":
                    return False
                blob = fields[2]
                if blob in checked:
                    continue
                checked.add(blob)
                content = self._git(self.root, "cat-file", "blob", blob.decode())
                if content.returncode:
                    return False
                value = _strict_json(content.stdout)
                if not isinstance(value, dict):
                    return False
                records = value.get("candidate_news", {})
                if not isinstance(records, dict) or source in records:
                    return False
        return True

    def _add_source(self, routes, new_source, *, storage, expected_head, writers_paused, evidence_verified):
        import tempfile

        try:
            if (self.poisoned or self.worktree is not None or writers_paused is not True
                    or evidence_verified is not True or storage not in ("separate", "shared")
                    or not isinstance(expected_head, str) or not isinstance(self.branch, str) or not self.branch):
                return False
            current = self._git(self.root, "symbolic-ref", "--quiet", "--short", "HEAD")
            head = self._head(self.root)
            if (current.returncode or current.stdout.strip() != self.branch.encode()
                    or self._git(self.root, "check-ref-format", "--branch", self.branch).returncode
                    or not head or head.decode() != expected_head or self._remote() != head
                    or self._git(self.root, "diff", "--quiet").returncode
                    or self._git(self.root, "diff", "--cached", "--quiet").returncode):
                return False
            for path in (self.MAIN, self.SEPARATE):
                entry = self._git(self.root, "ls-tree", expected_head, "--", path)
                working = self.root / path
                if entry.returncode or working.is_symlink() or working.parent.is_symlink():
                    return False
                if path == self.SEPARATE and storage == "shared":
                    if entry.stdout or working.exists():
                        return False
                elif not entry.stdout.startswith(b"100644 blob ") or not working.is_file():
                    return False
            main_blob = self._git(self.root, "show", f"{expected_head}:{self.MAIN}")
            if main_blob.returncode:
                return False
            if storage == "separate":
                main = _strict_json(main_blob.stdout)
                if not _valid_main_state(main) or "candidate_news_storage" in main or "candidate_news" in main:
                    return False
                path = self.SEPARATE
                blob = self._git(self.root, "show", f"{expected_head}:{path}")
                if blob.returncode:
                    return False
                content = blob.stdout
            else:
                path, content = self.MAIN, main_blob.stdout
            result = prepare_candidate_source_addition(content, routes, new_source, storage=storage)
            if not self._never_recorded(new_source):
                return False
            self._temp = tempfile.TemporaryDirectory(prefix="candidate-add-source-")
            self.worktree = Path(self._temp.name) / "worktree"
            if self._git(self.root, "worktree", "add", "--detach", "--quiet", str(self.worktree), expected_head).returncode:
                return False
            text = json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
            if (storage == "shared" or result.get("schema") == 2) and len(text.encode("utf-8")) > _SHARED_FILE_MAX_BYTES:
                return False
            (self.worktree / path).write_text(text, encoding="utf-8")
            if self._git(self.worktree, "add", "--", path).returncode:
                return False
            staged = self._git(self.worktree, "diff", "--cached", "--name-only", "-z")
            if staged.returncode or staged.stdout != path.encode() + b"\0":
                return False
            commit = self._git(self.worktree, "-c", "user.name=github-actions[bot]",
                               "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                               "commit", "-m", f"auto: add candidate source {secrets.token_hex(16)} [skip ci]")
            if commit.returncode or self._git(self.worktree, "push", "origin", f"HEAD:refs/heads/{self.branch}").returncode:
                return False
            final = self._head(self.worktree)
            return final is not None and self._remote() == final
        except (OSError, ValueError, TypeError, UnicodeError, subprocess.SubprocessError):
            return False

    async def add_source(self, routes, new_source, *, storage, expected_head, writers_paused=False,
                         evidence_verified=False):
        ok = await asyncio.to_thread(self._add_source, routes, new_source, storage=storage,
                                     expected_head=expected_head, writers_paused=writers_paused,
                                     evidence_verified=evidence_verified)
        if not ok:
            self.poisoned = True
        await asyncio.to_thread(self._close)
        return ok


class ExperimentalSharedRunGuard(ExperimentalSharedGitLedger):
    """Durably hold the shared ledger before any ordinary feature can post.

    A crash or unresolved Git outcome leaves a hold requiring operator review.
    Only this invocation's exact prepared commit can resolve a lost push response;
    only a successful guarded publisher clears it with the ordinary snapshot.
    """

    def _begin(self, token):
        import tempfile

        self.phase = "preflight"
        try:
            if (self.poisoned or self.worktree is not None or not _valid_run_token(token)
                    or not isinstance(self.branch, str) or not self.branch):
                return False
            # The owner's own uploads between the checkout and this guard are not
            # another writer: fast-forward over them instead of failing the run.
            if not self._refresh_evidence_only():
                return False
            current = self._git(self.root, "symbolic-ref", "--quiet", "--short", "HEAD")
            head = self._head(self.root)
            if (current.returncode or current.stdout.strip() != self.branch.encode()
                    or self._git(self.root, "check-ref-format", "--branch", self.branch).returncode
                    or not head or self._remote() != head
                    or self._git(self.root, "diff", "--quiet").returncode
                    or self._git(self.root, "diff", "--cached", "--quiet").returncode):
                return False
            path = self.root / self.LEDGER
            if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
                return False
            tree = self._git(self.root, "ls-tree", head.decode(), "--", self.LEDGER)
            old = self._git(self.root, "ls-tree", head.decode(), "--", self.OLD_LEDGER)
            blob = self._git(self.root, "show", f"{head.decode()}:{self.LEDGER}")
            if (tree.returncode or not tree.stdout.startswith(b"100644 blob ") or old.returncode or old.stdout
                    or blob.returncode or path.read_bytes() != blob.stdout):
                return False
            expanded = self._parse(blob.stdout)
            if _SHARED_RUN_HOLD in expanded:
                return False
            stored = _strict_json(blob.stdout)
            stored[_SHARED_RUN_HOLD] = token
            text = self._serialize_checkpoint_state(stored)
            self._parse(text)
            self.phase = "prepare"
            self._temp = tempfile.TemporaryDirectory(prefix="shared-monitor-hold-")
            self.worktree = Path(self._temp.name) / "worktree"
            if self._git(self.root, "worktree", "add", "--detach", "--quiet", str(self.worktree), head.decode()).returncode:
                return False
            (self.worktree / self.LEDGER).write_text(text, encoding="utf-8")
            if self._git(self.worktree, "add", "--", self.LEDGER).returncode:
                return False
            staged = self._git(self.worktree, "diff", "--cached", "--name-only", "-z")
            if staged.returncode or staged.stdout != self.LEDGER.encode() + b"\0":
                return False
            if self._git(self.worktree, "-c", "user.name=github-actions[bot]", "-c",
                         "user.email=41898282+github-actions[bot]@users.noreply.github.com", "commit", "-m",
                         f"auto: hold shared monitor {secrets.token_hex(16)} [skip ci]").returncode:
                return False
            final = self._head(self.worktree)
            if not final:
                return False
            self.phase = "push"
            try:
                # Even a timeout/nonzero exit can follow an accepted push. Resolve
                # by reading the exact commit, never by repeating the write.
                self._git(self.worktree, "push", "origin", f"HEAD:refs/heads/{self.branch}")
            except (OSError, subprocess.SubprocessError):
                pass
            return self._confirm_exact_commit(head, final)
        except (OSError, ValueError, TypeError, UnicodeError, subprocess.SubprocessError):
            return False

    async def begin(self, token):
        ok = await asyncio.to_thread(self._begin, token)
        try:
            await asyncio.to_thread(self._close)
        except (OSError, subprocess.SubprocessError):
            self.phase = "cleanup"
            ok = False
        if not ok:
            self.poisoned = True
        # Fixed vocabulary only: Git/HTTP exceptions may contain credentials.
        print(f"Shared monitor guard: phase={self.phase} result={'confirmed' if ok else 'held'}")
        return ok


class ExperimentalSharedHoldRelease(ExperimentalSharedGitLedger):
    """Release only an exactly reviewed shared hold, without making Discord requests.

    This cannot discover missing ordinary deliveries. The operator must first
    reconcile ordinary state against Discord and any available run artifact, and
    commit that reviewed state with all writers paused. The sole unattended
    exception is authenticated terminal no-send proof, bound to the exact CAS
    head/token. It does not assert a scheduler pause. No blind release is safe.
    """

    def _release(self, expected_head, token, writers_paused, evidence_verified, no_send_proof=None):
        import tempfile

        from .shared_run_recovery import NoSendProof

        automatic = (isinstance(no_send_proof, NoSendProof) and no_send_proof.token == token
                     and no_send_proof.expected_head == expected_head and no_send_proof.branch == self.branch)
        try:
            if (self.poisoned or self.worktree is not None
                    or not (automatic or (writers_paused is True and evidence_verified is True))
                    or not _valid_run_token(token)
                    or not isinstance(expected_head, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", expected_head)):
                return False
            current = self._git(self.root, "symbolic-ref", "--quiet", "--short", "HEAD")
            head = self._head(self.root)
            if (current.returncode or current.stdout.strip() != self.branch.encode()
                    or not head or head.decode() != expected_head or self._remote() != head
                    or self._git(self.root, "diff", "--quiet").returncode
                    or self._git(self.root, "diff", "--cached", "--quiet").returncode):
                return False
            path = self.root / self.LEDGER
            tree = self._git(self.root, "ls-tree", expected_head, "--", self.LEDGER)
            old = self._git(self.root, "ls-tree", expected_head, "--", self.OLD_LEDGER)
            blob = self._git(self.root, "show", f"{expected_head}:{self.LEDGER}")
            if (path.is_symlink() or path.parent.is_symlink() or not path.is_file()
                    or tree.returncode or not tree.stdout.startswith(b"100644 blob ") or old.returncode or old.stdout
                    or blob.returncode or path.read_bytes() != blob.stdout):
                return False
            # Recovery removes only the hold. A reviewed new adapter may not be
            # enrolled yet; the lifecycle planner must still verify its complete
            # history and stage enrollment atomically with the new runtime.
            raw = _strict_json(blob.stdout)
            records = raw.get("candidate_news") if isinstance(raw, dict) else None
            if automatic and (not isinstance(records, dict) or not records or not set(records) <= SOURCES):
                return False
            expected_sources = set(records) if automatic else None
            expanded = _parse_shared_state(blob.stdout, expected_sources=expected_sources)
            if (expanded.get(_SHARED_RUN_HOLD) != token
                    or any(record["partial"] and record["partial"]["inflight"]
                           for record in expanded["candidate_news"].values())):
                return False
            stored = _strict_json(blob.stdout)
            del stored[_SHARED_RUN_HOLD]
            text = self._serialize_checkpoint_state(stored)
            _parse_shared_state(text, expected_sources=expected_sources)
            self._temp = tempfile.TemporaryDirectory(prefix="shared-monitor-release-")
            self.worktree = Path(self._temp.name) / "worktree"
            if self._git(self.root, "worktree", "add", "--detach", "--quiet", str(self.worktree), expected_head).returncode:
                return False
            (self.worktree / self.LEDGER).write_text(text, encoding="utf-8")
            if self._git(self.worktree, "add", "--", self.LEDGER).returncode:
                return False
            staged = self._git(self.worktree, "diff", "--cached", "--name-only", "-z")
            if staged.returncode or staged.stdout != self.LEDGER.encode() + b"\0":
                return False
            commit = self._git(self.worktree, "-c", "user.name=github-actions[bot]", "-c",
                               "user.email=41898282+github-actions[bot]@users.noreply.github.com", "commit", "-m",
                               f"auto: release {'proven no-send' if automatic else 'reviewed'} monitor hold {token} {secrets.token_hex(16)} [skip ci]")
            if commit.returncode:
                return False
            final = self._head(self.worktree)
            if not final:
                return False
            try:
                pushed = self._git(self.worktree, "push", "origin", f"HEAD:refs/heads/{self.branch}")
            except (OSError, subprocess.SubprocessError):
                if not automatic:
                    raise
                pushed = None
            if automatic:
                # The release itself can lose its push response too. Resolve only
                # this exact commit by reads/clean FF, never repeat its write.
                return self._confirm_exact_commit(head, final)
            return bool(pushed is not None and not pushed.returncode and self._remote() == final)
        except (OSError, ValueError, TypeError, KeyError, UnicodeError, subprocess.SubprocessError):
            return False

    async def release(self, expected_head, token, *, writers_paused=False, evidence_verified=False):
        ok = await asyncio.to_thread(self._release, expected_head, token, writers_paused, evidence_verified)
        if not ok:
            self.poisoned = True
        await asyncio.to_thread(self._close)
        return ok


class ExperimentalSharedPublisher(ExperimentalSharedGitLedger):
    """Publish ordinary monitor state after checkpoints in shared-file mode.

    This mode remains experimental and requires an attended migration. A failed
    push poisons the instance, even if the server actually accepted it. Inspect
    remote and Discord before retrying; do not discard local state blindly.
    """

    SEED = "config/program_announcements.json"

    def __init__(self, root, branch, *, git_env=None, expected_run=None, release_hold=False):
        super().__init__(root, branch, git_env=git_env)
        self.result = None
        self.expected_run = expected_run
        self.release_hold = release_hold

    def _publish(self):
        import tempfile

        try:
            if self.poisoned or self.worktree is not None or not isinstance(self.branch, str) or not self.branch:
                return False
            current = self._git(self.root, "symbolic-ref", "--quiet", "--short", "HEAD")
            if (current.returncode or current.stdout.strip() != self.branch.encode()
                    or self._git(self.root, "check-ref-format", "--branch", self.branch).returncode
                    or self._git(self.root, "diff", "--cached", "--quiet").returncode):
                return False
            changes = self._git(self.root, "diff", "--name-only", "-z")
            if changes.returncode or set(filter(None, changes.stdout.split(b"\0"))) - {
                    self.LEDGER.encode(), self.SEED.encode()}:
                return False
            base = self._head(self.root)
            if not base:
                return False
            state_path = self.root / self.LEDGER
            if state_path.is_symlink() or state_path.parent.is_symlink() or not state_path.is_file():
                return False
            local = state_path.read_bytes()
            if self._git(self.root, "fetch", "--no-tags", "origin", f"refs/heads/{self.branch}").returncode:
                return False
            fetched = self._git(self.root, "rev-parse", "--verify", "FETCH_HEAD")
            remote_head = fetched.stdout.strip()
            if (fetched.returncode or not remote_head or self._remote() != remote_head
                    or self._git(self.root, "merge-base", "--is-ancestor", base.decode(), remote_head.decode()).returncode):
                return False
            remote_changes = self._git(self.root, "diff", "--no-renames", "--name-only", "-z", base.decode(), remote_head.decode())
            changed_remote_paths = set(filter(None, remote_changes.stdout.split(b"\0")))
            if (remote_changes.returncode
                    or any(path != self.LEDGER.encode() and _runtime_owned_path(path)
                           for path in changed_remote_paths)):
                return False
            for revision in (base.decode(), remote_head.decode()):
                state_tree = self._git(self.root, "ls-tree", revision, "--", self.LEDGER)
                old_tree = self._git(self.root, "ls-tree", revision, "--", self.OLD_LEDGER)
                if (state_tree.returncode or not state_tree.stdout.startswith(b"100644 blob ")
                        or old_tree.returncode or old_tree.stdout):
                    return False
            base_blob = self._git(self.root, "show", f"{base.decode()}:{self.LEDGER}")
            remote_blob = self._git(self.root, "show", f"{remote_head.decode()}:{self.LEDGER}")
            if base_blob.returncode or remote_blob.returncode:
                return False
            merged = reconcile_shared_state(base_blob.stdout, local, remote_blob.stdout)
            # Reconciliation proves the remote hold matches the base and the
            # local snapshot did not alter it. Authorize only from the remote.
            hold = _strict_json(remote_blob.stdout).get(_SHARED_RUN_HOLD)
            if hold is not None:
                if not _valid_run_token(self.expected_run) or hold != self.expected_run:
                    return False
                if self.release_hold:
                    del merged[_SHARED_RUN_HOLD]
            elif self.expected_run is not None or self.release_hold:
                return False
            changed_paths = set(filter(None, changes.stdout.split(b"\0")))
            seed_changed = self.SEED.encode() in changed_paths
            if seed_changed:
                seed_path = self.root / self.SEED
                if seed_path.is_symlink() or seed_path.parent.is_symlink() or not seed_path.is_file():
                    return False
                seed_data = seed_path.read_bytes()
                base_seed = self._git(self.root, "show", f"{base.decode()}:{self.SEED}")
                remote_seed = self._git(self.root, "show", f"{remote_head.decode()}:{self.SEED}")
                if base_seed.returncode or remote_seed.returncode or base_seed.stdout != remote_seed.stdout:
                    return False
            else:
                seed_data = None
            if (not seed_changed
                    and json.dumps(merged, sort_keys=True, ensure_ascii=False)
                    == json.dumps(_parse_shared_state(remote_blob.stdout), sort_keys=True, ensure_ascii=False)):
                if self._remote() == remote_head:
                    self.result = "unchanged"
                    return True
                return False
            self._temp = tempfile.TemporaryDirectory(prefix="shared-publisher-")
            self.worktree = Path(self._temp.name) / "worktree"
            if self._git(self.root, "worktree", "add", "--detach", "--quiet", str(self.worktree), remote_head.decode()).returncode:
                return False
            # Preserve the validated remote's exact storage encoding; reconcile
            # returns expanded records for evidence comparison, not for storage.
            merged["candidate_news"] = _strict_json(remote_blob.stdout)["candidate_news"]
            (self.worktree / self.LEDGER).write_text(self._serialize_checkpoint_state(merged), encoding="utf-8")
            if seed_changed:
                (self.worktree / self.SEED).write_bytes(seed_data)
            paths = [self.LEDGER] + ([self.SEED] if seed_changed else [])
            if self._git(self.worktree, "add", "--", *paths).returncode:
                return False
            staged = self._git(self.worktree, "diff", "--cached", "--name-only", "-z")
            if staged.returncode or set(filter(None, staged.stdout.split(b"\0"))) - {path.encode() for path in paths}:
                return False
            if staged.stdout:
                commit = self._git(self.worktree, "-c", "user.name=github-actions[bot]",
                                   "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                                   "commit", "-m", f"auto: publish shared state {secrets.token_hex(16)} [skip ci]")
                if commit.returncode or self._git(self.worktree, "push", "origin", f"HEAD:refs/heads/{self.branch}").returncode:
                    return False
            final = self._head(self.worktree)
            if final is not None and self._remote() == final:
                self.result = "pushed" if staged.stdout else "unchanged"
                return True
            return False
        except (OSError, ValueError, TypeError, UnicodeError, subprocess.SubprocessError):
            return False

    async def publish(self):
        ok = await asyncio.to_thread(self._publish)
        if not ok:
            self.poisoned = True
        await asyncio.to_thread(self._close)
        return ok


def checkout_storage_mode(root, *, state_path=None, check_worktree=False, git_env=None):
    """Inspect the committed format; ambiguous or malformed shared state holds.

    When `check_worktree` is set, verify the shared file and configured monitor
    path before any live feature runs. Separate-file installations retain their
    existing initialization behavior. Never infer shared mode from a local edit.
    """
    root = Path(root).resolve()

    def git(*args):
        return subprocess.run(["git", *args], cwd=root, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=30, check=False, env=git_env)

    state_tree = git("ls-tree", "HEAD", "--", "state/state.json")
    old_tree = git("ls-tree", "HEAD", "--", "state/candidate_news.json")
    if state_tree.returncode or old_tree.returncode:
        raise ValueError("state tree unavailable")
    if not state_tree.stdout:
        if check_worktree and old_tree.stdout:
            raise ValueError("main state missing while candidate ledger exists")
        return "separate"
    if not state_tree.stdout.startswith(b"100644 blob "):
        raise ValueError("invalid state file mode")
    blob = git("show", "HEAD:state/state.json")
    if blob.returncode:
        raise ValueError("state blob unavailable")
    parsed = _strict_json(blob.stdout)
    if not isinstance(parsed, dict):
        raise ValueError("invalid main state")
    if "candidate_news_storage" not in parsed:
        if "candidate_news" in parsed:
            raise ValueError("ambiguous candidate records in main state")
        return "separate"
    _parse_shared_state(blob.stdout)
    if old_tree.stdout:
        raise ValueError("both candidate ledgers exist")
    if check_worktree:
        path = root / "state/state.json"
        if (path.is_symlink() or path.parent.is_symlink() or not path.is_file()
                or (state_path is not None and Path(state_path).resolve() != path)
                or path.read_bytes() != blob.stdout):
            raise ValueError("shared monitor checkout is not clean")
    return "shared"


def ledger_for_checkout(root, branch, *, git_env=None, isolated_cls=IsolatedGitLedger,
                        shared_cls=ExperimentalSharedGitLedger):
    """Select from committed format only; each selected writer enforces its own checks."""
    mode = checkout_storage_mode(root, git_env=git_env)
    cls = shared_cls if mode == "shared" else isolated_cls
    return cls(root, branch, git_env=git_env) if git_env is not None else cls(root, branch)


async def reconcile_checkpointed(ledger, source, route, *, article_id, page, signature, resolution, message_id=None):
    """Persist a human-reviewed correction; never post or resume automatically.

    Every writer must be paused, and the operator must independently verify the
    Discord outcome. If the Git outcome is unclear, inspect the authoritative
    branch before doing anything else. This primitive is not an operator UI.
    """
    from .candidate_news_delivery import DeliveryHold, reconcile_inflight

    if ledger.poisoned or not isinstance(ledger.data, dict):
        raise DeliveryHold("authoritative ledger unavailable")
    records = ledger.data.get("candidate_news")
    if not isinstance(records, dict) or source not in records:
        raise DeliveryHold("candidate record unavailable")
    corrected = reconcile_inflight(records[source], source, route, article_id=article_id, page=page,
                                   signature=signature, resolution=resolution, message_id=message_id,
                                   max_ids=getattr(ledger, "max_ids", None))
    if not await ledger.checkpoint(source, corrected):
        raise DeliveryHold("reconciliation checkpoint not confirmed; inspect the authoritative branch")
    return corrected


def _primary_checkout_current(root, branch, check_current):
    """Permit a bounded fast-forward only for non-runtime diagnostic uploads."""
    if check_current(root, branch):
        return True
    try:
        ledger = ExperimentalSharedGitLedger(Path(root), branch)
        return ledger._refresh_evidence_only() and check_current(root, branch)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def recover_abandoned_monitor(root, branch, *, repository, api_token):
    """CAS-release only a terminal, authenticated, proven no-send run.

    Unlike attended recovery this needs no scheduler pause: the owning attempt
    cannot resume, and concurrent replacement/state writes make the push fail.
    The normal path has no hold and performs no API requests or extra commits.
    """
    from urllib.parse import urlsplit

    from .shared_run_recovery import prove_no_send

    release = ExperimentalSharedHoldRelease(Path(root), branch)
    try:
        origin = release._git(release.root, "remote", "get-url", "origin")
        parts = urlsplit(origin.stdout.decode().strip())
        if (origin.returncode or parts.scheme != "https" or parts.hostname != "github.com"
                or parts.port not in (None, 443) or parts.query or parts.fragment
                or parts.path.removeprefix("/").removesuffix(".git").lower() != repository.lower()):
            return False
        head = release._head(release.root)
        blob = release._git(release.root, "show", "HEAD:state/state.json")
        if not head or blob.returncode:
            return False
        raw = _strict_json(blob.stdout)
        records = raw.get("candidate_news") if isinstance(raw, dict) else None
        if not isinstance(records, dict) or not records or not set(records) <= SOURCES:
            return False
        state = _parse_shared_state(blob.stdout, expected_sources=set(records))
        token = state.get(_SHARED_RUN_HOLD)
        if token is None or any(record["partial"] and record["partial"]["inflight"]
                                for record in state["candidate_news"].values()):
            return False
        proof = prove_no_send(repository, branch, token, head.decode(), api_token)
        if proof is None:
            return False
        return release._release(head.decode(), token, False, False, no_send_proof=proof)
    except (OSError, ValueError, TypeError, UnicodeError, subprocess.SubprocessError):
        return False
    finally:
        release._close()


def monitor_preflight(root, settings, *, allow_recovery=True):
    """Fail before live features if a shared checkout cannot be trusted."""
    from .candidate_news_runner import _checkout_is_current, authoritative_branch

    mode = checkout_storage_mode(root, state_path=settings.state_path, check_worktree=True)
    if mode == "shared":
        branch = authoritative_branch(settings, root)
        if branch is None or not _primary_checkout_current(root, branch, _checkout_is_current):
            raise ValueError("shared primary authority unavailable or stale")
        value = _strict_json((Path(root) / "state/state.json").read_bytes())
        if _SHARED_RUN_HOLD in value:
            if not allow_recovery or not recover_abandoned_monitor(root, branch,
                    repository=os.environ.get("GITHUB_REPOSITORY", ""),
                    api_token=os.environ.get("ACTIONS_READ_TOKEN", "")):
                raise ValueError("previous shared monitor run requires reconciliation")
            # Re-enter all original authority/path checks after the CAS release.
            return monitor_preflight(root, settings, allow_recovery=False)
    elif (settings.news_enabled and "news" in settings.features
          and settings.env.get("NEWS_CANDIDATES_BACKFILL", "").strip() == "1"
          and settings.news_games & SOURCES
          and (not settings.games_filter or bool(settings.news_games & SOURCES & settings.games_filter))):
        tree = subprocess.run(["git", "ls-tree", "HEAD", "--", "state/candidate_news.json"], cwd=root,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False)
        if tree.returncode or not tree.stdout.startswith(b"100644 blob "):
            raise ValueError("configured candidate ledger missing")
    return mode


def verify_monitor_run(root, settings):
    """Require this run's committed, remotely confirmed hold before live execution."""
    from .candidate_news_runner import _checkout_is_current, authoritative_branch

    if checkout_storage_mode(root, state_path=settings.state_path, check_worktree=True) != "shared":
        raise ValueError("shared state required")
    branch = authoritative_branch(settings, root)
    value = _strict_json((Path(root) / "state/state.json").read_bytes())
    if (branch is None or not _primary_checkout_current(root, branch, _checkout_is_current)
            or value.get(_SHARED_RUN_HOLD) != _actions_run_token()):
        raise ValueError("shared monitor hold is not confirmed for this run")


async def begin_monitor_run(root, settings):
    """Persist a unique run hold before any live feature is allowed to send."""
    from .candidate_news_runner import authoritative_branch

    if monitor_preflight(root, settings) != "shared":
        raise ValueError("shared state required")
    branch = authoritative_branch(settings, root)
    guard = ExperimentalSharedRunGuard(Path(root), branch)
    if not await guard.begin(_actions_run_token()):
        raise ValueError("shared monitor hold not confirmed; inspect the authoritative branch")


async def publish_monitor_state(root, settings, *, run_succeeded):
    """Publish ordinary state; report a confirmed save separately from hold release.

    `held` means persistence was verified but the failed/cancelled live run still
    requires reconciliation. It never authorizes another monitor or releases a hold.
    """
    from .candidate_news_runner import authoritative_branch

    if type(run_succeeded) is not bool or checkout_storage_mode(root) != "shared" or settings.state_path.resolve() != Path(root).resolve() / "state/state.json":
        raise ValueError("shared state path and run outcome required")
    branch = authoritative_branch(settings, root)
    if branch is None:
        raise ValueError("shared primary authority unavailable")
    publisher = ExperimentalSharedPublisher(Path(root), branch, expected_run=_actions_run_token(), release_hold=run_succeeded)
    if not await publisher.publish() or publisher.result not in ("pushed", "unchanged"):
        raise ValueError("shared state publication not confirmed")
    if not run_succeeded:
        return "held"
    return publisher.result


if __name__ == "__main__":
    import sys

    from .config import ROOT, load_settings

    try:
        if len(sys.argv) != 2 or sys.argv[1] not in ("preflight", "begin", "publish"):
            raise ValueError("invalid command")
        settings = load_settings()
        if sys.argv[1] == "preflight":
            print("mode=" + monitor_preflight(ROOT, settings))
        elif sys.argv[1] == "begin":
            asyncio.run(begin_monitor_run(ROOT, settings))
        else:
            outcome = os.environ.get("SHARED_MONITOR_RUN_OUTCOME", "")
            if outcome not in ("success", "failure", "cancelled"):
                raise ValueError("monitor run outcome unavailable")
            print("result=" + asyncio.run(publish_monitor_state(ROOT, settings, run_succeeded=outcome == "success")))
    except Exception:  # noqa: BLE001 — never log secret-bearing environment or Git errors
        raise SystemExit("Shared-state safety check held. Inspect the authoritative state before retry.") from None
