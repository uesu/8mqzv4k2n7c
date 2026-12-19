"""Reviewed game retirement policy; never delivery state.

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
    if (not isinstance(raw, dict) or set(raw) != {"schema", "retired_games"}
            or type(raw["schema"]) is not int or raw["schema"] != 1):
        raise ValueError("invalid lifecycle policy")
    values = raw["retired_games"]
    if (not isinstance(values, list) or len(values) > 100
            or any(not isinstance(v, str) or not _KEY.fullmatch(v) for v in values)
            or len(set(values)) != len(values)):
        raise ValueError("invalid lifecycle keys")
    return raw


def retired_games():
    return frozenset(load_policy()["retired_games"])


def retirement_plan():
    """Require every retired key to still name a retained game or channel definition.

    Deployment-time validation only (the production sync calls this); the hot path
    uses retired_games() directly.
    """
    policy = load_policy()
    from .config import load_games
    from .sources.youtube import load_channels

    retained = set(load_games()) | {channel.key for channel in load_channels()}
    if not set(policy["retired_games"]) <= retained:
        raise ValueError("retirement key has no retained game/channel definition")
    return policy
