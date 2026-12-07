"""Reviewed game retirement and candidate enrollment policy; never delivery state.

Keep retired adapters/configuration as tombstones so their receipts remain readable.
New website adapters still require implementation/review, not just a JSON entry.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[1] / "config/game_lifecycle.json"
_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate lifecycle field")
        result[key] = value
    return result


def load_policy(path=None):
    raw = json.loads(Path(path or MANIFEST).read_text(encoding="utf-8"), object_pairs_hook=_unique)
    if (not isinstance(raw, dict) or set(raw) != {"schema", "retired_games", "candidate_sources"}
            or type(raw["schema"]) is not int or raw["schema"] != 1):
        raise ValueError("invalid lifecycle policy")
    for field in ("retired_games", "candidate_sources"):
        values = raw[field]
        if (not isinstance(values, list) or len(values) > 100
                or any(not isinstance(v, str) or not _KEY.fullmatch(v) for v in values)
                or len(set(values)) != len(values)):
            raise ValueError("invalid lifecycle keys")
    return raw


def retired_games():
    return frozenset(load_policy()["retired_games"])


def candidate_plan(sources):
    """Require explicit reviewed enrollment intent for every retained adapter."""
    policy = load_policy()
    if set(policy["candidate_sources"]) != set(sources):
        raise ValueError("candidate lifecycle policy and adapter registry disagree")
    from .config import load_games
    from .sources.youtube import load_channels

    retained = set(load_games()) | set(sources) | {channel.key for channel in load_channels()}
    if not set(policy["retired_games"]) <= retained:
        raise ValueError("retirement key has no retained game/channel definition")
    return policy


def prepare_candidate_enrollment(content, routes, approved_sources):
    """Pure multi-source plan, preserving packed history and unrelated feature slots.

    Absence alone is NEVER proof of first enrollment. The deployment caller must
    additionally check complete reachable history for every missing source before
    staging this result in the same fast-forward commit as its reviewed runtime.
    """
    import copy

    from .candidate_news_checkpoint import _parse_shared_state, _strict_json
    from .candidate_news_delivery import SOURCES, _validate

    if set(approved_sources) != SOURCES or set(routes) != SOURCES:
        raise ValueError("complete reviewed candidate enrollment plan required")
    raw = _strict_json(content)
    records = raw.get("candidate_news") if isinstance(raw, dict) else None
    if not isinstance(records, dict) or not set(records) <= SOURCES:
        raise ValueError("retain retired adapters and their records")
    parsed = _parse_shared_state(content, expected_sources=set(records))
    if "candidate_news_monitor_hold" in parsed:
        raise ValueError("monitor owns state; no enrollment")
    for source, record in parsed["candidate_news"].items():
        if record["route"] != routes[source]:
            raise ValueError("existing candidate route changed")
        if record["partial"] and record["partial"]["inflight"]:
            raise ValueError("uncertain delivery must be reconciled")
    missing = tuple(sorted(SOURCES - set(records)))
    # This is an upgrade of an existing authority, never a guessed first install.
    if not records:
        raise ValueError("existing candidate authority required")
    result = copy.deepcopy(raw)
    for source in missing:
        record = {"version": 1, "source": source, "route": routes[source],
                  "posted": {}, "pending": [], "partial": None}
        _validate(record, source, routes[source])
        result["candidate_news"][source] = record
    _parse_shared_state(json.dumps(result))
    return result, missing
