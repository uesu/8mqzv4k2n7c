"""JSON state (committed back to the repo by the workflow) — dedup + card message ids.

Design rules (lessons from News-Express):
  * the file only changes when something meaningful happens (post / edit / new
    code seen / hourly heartbeat) -> no commit-per-run noise;
  * atomic writes (tmp file + os.replace) so a killed run never corrupts it;
  * peer merge: an instance can import another instance's posted keys so a
    fail-over standby never double-posts.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import time
from pathlib import Path

SCHEMA = 1


def empty_state() -> dict:
    return {"schema": SCHEMA, "heartbeat": {}, "bootstrapped": {}, "schedule": {}, "codes": {},
            "icons": {}}


def stable_hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _as_dict_slot(container: dict, key: str) -> dict:
    cur = container.get(key)
    if not isinstance(cur, dict):
        cur = {}
        container[key] = cur
    return cur


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def timing_notice_key(value) -> tuple[int, int]:
    """Ordering of persisted official maintenance notices; malformed peer state is ignored."""
    if not isinstance(value, dict) or not isinstance(value.get("postponed"), bool):
        return (0, 0)
    rank, ts = _safe_int(value.get("rank")), _safe_int(value.get("ts"))
    if not (38 <= rank < 100 and ts > 0):
        return (0, 0)
    if not value["postponed"]:
        start = _safe_int(value.get("start_ts"))
        end = _safe_int(value.get("end_ts"))
        if start <= 0 or (value.get("end_ts") is not None and end <= start):
            return (0, 0)
    return (rank, ts)


LIVE_RANK = {"seeded": 1, "posted": 2, "ambiguous": 3}


def _merge_live_entry(dst: dict, src_live) -> bool:
    """Adopt a peer's posted live milestone so a fail-over standby never double-posts."""
    if not isinstance(src_live, dict) or src_live.get("status") not in LIVE_RANK:
        return False
    own_live = dst.get("live")
    own_st = own_live.get("status") if isinstance(own_live, dict) else None
    if own_st == "posting":
        own_st = "ambiguous"
    if not isinstance(own_live, dict) or own_st not in LIVE_RANK or LIVE_RANK[src_live["status"]] > LIVE_RANK[own_st]:
        dst["live"] = copy.deepcopy(src_live)
        return True
    if (src_live["status"] == own_st == "posted" and src_live.get("message_id")
            and own_live.get("message_id") and src_live["message_id"] != own_live["message_id"]):
        dst["live"] = {**copy.deepcopy(own_live), "status": "ambiguous"}
        return True
    return False



class State:
    def __init__(self, path: Path, data: dict | None = None) -> None:
        self.path = path
        self.data = data if isinstance(data, dict) else empty_state()
        for k, v in empty_state().items():
            if not isinstance(self.data.get(k), type(v)):
                self.data[k] = copy.deepcopy(v)
        self._original = stable_hash(self._comparable())

    @classmethod
    def load(cls, path: Path) -> State:
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8") or "{}")
                return cls(path, loaded if isinstance(loaded, dict) else {})
            except json.JSONDecodeError:
                backup = path.with_suffix(".corrupt.json")
                path.replace(backup)
        return cls(path)

    def _comparable(self) -> dict:
        return self.data

    @property
    def changed(self) -> bool:
        return stable_hash(self._comparable()) != self._original

    def save(self) -> bool:
        if not self.changed:
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                       encoding="utf-8")
        os.replace(tmp, self.path)
        self._original = stable_hash(self._comparable())
        return True

    # ------------------------------------------------------------------ bootstrap
    def is_bootstrapped(self, feature: str, game: str) -> bool:
        return bool(_as_dict_slot(self.data, "bootstrapped").get(f"{feature}:{game}"))

    def mark_bootstrapped(self, feature: str, game: str) -> None:
        _as_dict_slot(self.data, "bootstrapped")[f"{feature}:{game}"] = int(time.time())

    # ------------------------------------------------------------------ schedule
    def schedule_records(self, game: str) -> dict:
        sched = _as_dict_slot(self.data, "schedule")
        return _as_dict_slot(sched, game)

    def schedule_record(self, game: str, version: str) -> dict | None:
        recs = self.schedule_records(game)
        val = recs.get(version)
        return val if isinstance(val, dict) else None

    # ------------------------------------------------------------------ codes
    def code_records(self, game: str) -> dict:
        codes = _as_dict_slot(self.data, "codes")
        return _as_dict_slot(codes, game)

    # ------------------------------------------------------------------ heartbeat
    def heartbeat(self, instance: str, every_min: int, now: int) -> None:
        hb = _as_dict_slot(self.data, "heartbeat")
        if (now - _safe_int(hb.get("last_success"), 0) >= every_min * 60 or hb.get("instance") != instance
                or hb.get("every_min") != every_min):
            hb.update({"last_success": now, "instance": instance, "every_min": every_min})

    # ------------------------------------------------------------------ peer merge
    def merge_peer(self, peer: dict, *, include_news: bool = False,
                   include_maintenance: bool = False,
                   durable_code_games: set[str] | None = None) -> int:
        """Import peer delivery keys and reconcile guarded code holds conservatively.

        Returns the number of imported or reconciled keys. This is not a writer lock.
        """
        if not isinstance(peer, dict):
            return 0
        imported = 0
        peer_sched = peer.get("schedule")
        for game, recs in (peer_sched.items() if isinstance(peer_sched, dict) else ()):
            if not isinstance(recs, dict):
                continue
            mine = self.schedule_records(game)
            for ver, rec in recs.items():
                if not isinstance(rec, dict):
                    continue
                cur = mine.get(ver)
                if ver not in mine and rec.get("status") in ("posted", "seeded", "live"):
                    mine[ver] = copy.deepcopy(rec)
                    mine[ver]["imported_from_peer"] = True
                    imported += 1
                elif isinstance(cur, dict) and not cur.get("message_id") and rec.get("message_id"):
                    cur["message_id"] = rec["message_id"]
                    cur["status"] = rec.get("status", cur.get("status"))
                    imported += 1
        peer_codes = peer.get("codes")
        for game, codes in (peer_codes.items() if isinstance(peer_codes, dict) else ()):
            if not isinstance(codes, dict):
                continue
            mine = self.code_records(game)
            for code, rec in codes.items():
                if not isinstance(rec, dict):
                    continue
                cur = mine.get(code)
                durable = (game in (durable_code_games or set()) or rec.get("durable") is True
                           or (isinstance(cur, dict) and cur.get("durable") is True))
                if durable:
                    status = rec.get("status")
                    if status not in ("posted", "seeded", "rejected", "ambiguous", "pending", "posting"):
                        continue
                    if not isinstance(cur, dict):
                        mine[code] = copy.deepcopy(rec)
                        mine[code]["durable"] = True
                        if status == "posting":
                            mine[code]["status"] = "ambiguous"  # send outcome is not known
                        imported += 1
                        continue
                    changed = False
                    if cur.get("status") == "posting":
                        cur["status"] = "ambiguous"
                        changed = True
                    elif cur.get("status") == "pending" and status in ("posted", "seeded", "rejected", "ambiguous", "posting"):
                        old_deadline = cur.get("valid_until")
                        old_disputed = cur.get("expiry_disputed") is True
                        old_seed_hold = cur.get("seed_expiry_conflict") is True
                        old_conflicts = copy.deepcopy(cur.get("expiry_conflict_specs"))
                        cur.update(copy.deepcopy(rec))
                        if old_disputed:
                            cur["expiry_disputed"] = True
                        if status == "seeded" and old_seed_hold:
                            cur["seed_expiry_conflict"] = True
                            cur["expiry_conflict_specs"] = old_conflicts
                        cur["durable"] = True
                        if status == "posting":
                            cur["status"] = "ambiguous"
                        if type(old_deadline) is int and old_deadline > 0:
                            peer_deadline = cur.get("valid_until")
                            cur["valid_until"] = min(old_deadline, peer_deadline) if type(peer_deadline) is int and peer_deadline > 0 else old_deadline
                        changed = True
                    if cur.get("status") in ("pending", "seeded") and status in ("pending", "seeded"):
                        peer_conflicts = rec.get("expiry_conflict_specs")
                        local_conflicts = cur.get("expiry_conflict_specs")
                        if isinstance(peer_conflicts, list) and len(peer_conflicts) <= 64 and all(
                            isinstance(spec, str) and 0 < len(spec) <= 200 for spec in peer_conflicts
                        ) and isinstance(local_conflicts or [], list) and len(local_conflicts or []) <= 64 and all(
                            isinstance(spec, str) and 0 < len(spec) <= 200 for spec in (local_conflicts or [])
                        ):
                            combined = sorted(set(local_conflicts or []) | set(peer_conflicts))
                            if len(combined) <= 64 and combined != (local_conflicts or []):
                                cur["expiry_conflict_specs"] = combined
                                changed = True
                            if rec.get("seed_expiry_conflict") is True and cur.get("seed_expiry_conflict") is not True:
                                cur["seed_expiry_conflict"] = True
                                changed = True
                    if rec.get("expiry_disputed") is True and cur.get("expiry_disputed") is not True:
                        cur["expiry_disputed"] = True
                        changed = True
                    peer_until, local_until = rec.get("valid_until"), cur.get("valid_until")
                    if type(peer_until) is int and peer_until > 0 and (type(local_until) is not int or local_until <= 0 or peer_until < local_until):
                        cur["valid_until"] = peer_until
                        changed = True
                    peer_expiry, local_expiry = rec.get("expiry_observed_at"), cur.get("expiry_observed_at")
                    if (type(peer_expiry) is int and peer_expiry > 0
                            and (type(local_expiry) is not int or local_expiry <= 0 or peer_expiry < local_expiry)):
                        cur["expiry_observed_at"] = peer_expiry
                        changed = True
                    if changed:
                        cur["durable"] = True
                        imported += 1
                elif code not in mine and rec.get("status") in ("posted", "seeded"):
                    mine[code] = copy.deepcopy(rec)
                    imported += 1
        peer_boot = peer.get("bootstrapped")
        boot_slot = _as_dict_slot(self.data, "bootstrapped")
        for key, ts in (peer_boot.items() if isinstance(peer_boot, dict) else ()):
            boot_slot.setdefault(key, ts)
        if include_news:
            peer_news = peer.get("news")
            for game, other in (peer_news.items() if isinstance(peer_news, dict) else ()):
                if not isinstance(other, dict):
                    continue
                mine = self.news_record(game)
                if mine.get("route") and other.get("route") and mine["route"] != other["route"]:
                    continue
                if other.get("route"):
                    mine.setdefault("route", other["route"])
                if "floor" in other:
                    mine["floor"] = max(_safe_int(mine.get("floor"), 0), _safe_int(other.get("floor"), 0))
                records = _as_dict_slot(mine, "records")
                other_records = other.get("records")
                for key, rec in (other_records.items() if isinstance(other_records, dict) else ()):
                    if not isinstance(rec, dict) or rec.get("status") not in ("posted", "partial"):
                        continue
                    current = records.get(key)
                    if isinstance(current, dict) and current.get("status") == "posted":
                        if (
                            rec.get("status") == "posted"
                            and current.get("messages") == rec.get("messages")
                            and _safe_int(rec.get("modified_ts"), 0) > _safe_int(current.get("modified_ts"), 0)
                        ):
                            current["modified_ts"] = _safe_int(rec.get("modified_ts"), 0)
                            if isinstance(rec.get("edit_sig"), str) and rec["edit_sig"]:
                                current["edit_sig"] = rec["edit_sig"]
                            imported += 1
                        continue
                    if isinstance(current, dict) and current.get("ambiguous") and not rec.get("ambiguous"):
                        continue
                    if isinstance(current, dict) and rec.get("status") == "partial" and (
                            current.get("signature") != rec.get("signature")
                            or current.get("messages") != rec.get("messages", [])[:len(current.get("messages", []))]):
                        continue
                    if key in records or len(records) < 500:
                        records[key] = copy.deepcopy(rec)
                        imported += 1
                other_rechecks = other.get("rechecks") if isinstance(other.get("rechecks"), dict) else {}
                if other_rechecks:
                    my_rechecks = _as_dict_slot(mine, "rechecks")
                    for key in list(records.keys()):
                        oval = other_rechecks.get(key)
                        if not (isinstance(oval, list) and len(oval) == 3):
                            continue
                        mval = my_rechecks.get(key)
                        ostage = _safe_int(oval[1], 0)
                        mstage = _safe_int(mval[1], -1) if isinstance(mval, list) and len(mval) == 3 else -1
                        if ostage > mstage:
                            my_rechecks[key] = list(oval)
                for slot in ("reveal_chars", "reveal_times"):
                    theirs = other.get(slot)
                    if isinstance(theirs, dict):
                        ours = _as_dict_slot(mine, slot)
                        for key, value in theirs.items():
                            if isinstance(key, str) and isinstance(value, int):
                                ours[key] = max(_safe_int(ours.get(key), 0), value)
                        if len(ours) > 200:
                            for key in sorted(ours, key=lambda k: (_safe_int(ours[k], 0), k))[:-200]:
                                ours.pop(key, None)
                if "reveal_seeded_at" in other:
                    mine["reveal_seeded_at"] = max(_safe_int(mine.get("reveal_seeded_at"), 0),
                                                   _safe_int(other.get("reveal_seeded_at"), 0))
        if include_maintenance:
            peer_maint = peer.get("maintenance")
            for game, other in (peer_maint.items() if isinstance(peer_maint, dict) else ()):
                if not isinstance(other, dict):
                    continue
                mine = self.maintenance_record(game)
                if mine.get("route") and other.get("route") and mine["route"] != other["route"]:
                    continue
                if other.get("route"):
                    mine.setdefault("route", other["route"])
                if "seeded_at" in other:
                    mine["seeded_at"] = max(_safe_int(mine.get("seeded_at"), 0), _safe_int(other.get("seeded_at"), 0))
                peer_background_posts = other.get("observed_background_posts")
                if isinstance(peer_background_posts, dict):
                    local_posts = _as_dict_slot(mine, "observed_background_posts")
                    for key, entry in peer_background_posts.items():
                        if (isinstance(key, str) and isinstance(entry, dict)
                                and entry.get("status") in ("posted", "ambiguous")
                                and (key not in local_posts or entry.get("status") == "ambiguous")
                                and local_posts.get(key) != entry):
                            local_posts[key] = copy.deepcopy(entry)
                            imported += 1
                if game == "nte":
                    # Standalone events have their own identities and are never pruned as
                    # numeric versions. A peer's uncertainty/intent is monotonic.
                    incoming_days = other.get("nte_cancel_days")
                    if isinstance(incoming_days, list) and all(type(d) is int for d in incoming_days):
                        old_days = mine.get("nte_cancel_days")
                        days = sorted(set((old_days if isinstance(old_days, list) else []) + incoming_days))
                        if days != old_days:
                            mine["nte_cancel_days"] = days
                            imported += 1
                    peer_events = other.get("nte_events")
                    if isinstance(peer_events, dict):
                        events = _as_dict_slot(mine, "nte_events")
                        for event_id, src in peer_events.items():
                            if (not isinstance(event_id, str) or not isinstance(src, dict)
                                    or type(src.get("start_ts")) is not int or type(src.get("end_ts")) is not int
                                    or not 1_000_000_000 <= src["start_ts"] <= 4_102_444_800
                                    or not 0 < src["end_ts"] - src["start_ts"] <= 24 * 3600
                                    or not isinstance(src.get("urls"), list)
                                    or not all(isinstance(u, str) for u in src["urls"])
                                    or src.get("status") not in (None, "seeded", "versioned", "posted", "posting", "ambiguous")):
                                continue
                            dst = events.get(event_id)
                            if not isinstance(dst, dict):
                                dst = copy.deepcopy(src)
                                if dst.get("status") == "posting":
                                    dst["status"] = "ambiguous"
                                if dst.get("live_status") not in (None, "posted", "ambiguous"):
                                    dst["live_status"] = "ambiguous"
                                events[event_id] = dst
                                imported += 1
                                continue
                            prev = copy.deepcopy(dst)
                            if ((dst.get("start_ts"), dst.get("end_ts")) !=
                                    (src.get("start_ts"), src.get("end_ts")) or src.get("hold")
                                    or (dst.get("status") == src.get("status") == "versioned"
                                        and dst.get("version") != src.get("version"))):
                                dst["hold"] = True
                            # Unknown legacy first-notice provenance stays
                            # unknown; choosing the newer day could let an old
                            # cancellation be incorrectly bypassed.
                            if (type(dst.get("first_notice_day")) is int
                                    and type(src.get("first_notice_day")) is int):
                                dst["first_notice_day"] = min(dst["first_notice_day"], src["first_notice_day"])
                            else:
                                dst.pop("first_notice_day", None)
                            urls = src.get("urls")
                            if isinstance(urls, list) and all(isinstance(u, str) for u in urls):
                                own_urls = dst.get("urls") if isinstance(dst.get("urls"), list) else []
                                dst["urls"] = sorted(set(own_urls + urls))
                            priority = {"seeded": 1, "versioned": 1, "posted": 2, "posting": 3, "ambiguous": 3}
                            source_status = src.get("status")
                            own_status = dst.get("status")
                            if priority.get(source_status, 0) > priority.get(own_status if isinstance(own_status, str) else None, 0):
                                dst["status"] = "ambiguous" if source_status == "posting" else source_status
                                for field in ("posted_at", "message_id", "media_url", "version",
                                              "display_version", "display_version_inferred", "event_phase",
                                              "midversion_video_url"):
                                    if field in src:
                                        dst[field] = copy.deepcopy(src[field])
                            # Carry a successful label-only edit only for the same
                            # posted message. Conflicting labels need reconciliation.
                            if (dst.get("status") == src.get("status") == "posted" and dst.get("message_id")
                                    and dst.get("message_id") == src.get("message_id")
                                    and isinstance(src.get("display_version"), str) and src["display_version"]):
                                if dst.get("display_version") and dst["display_version"] != src["display_version"]:
                                    dst["hold"] = True
                                elif not dst.get("display_version"):
                                    dst["display_version"] = src["display_version"]
                                    dst["display_version_inferred"] = bool(src.get("display_version_inferred"))
                            if (dst.get("status") == src.get("status") == "posted" and dst.get("message_id")
                                    and dst.get("message_id") == src.get("message_id")
                                    and dst.get("display_version") == src.get("display_version")
                                    and src.get("event_phase") == 2):
                                dst["event_phase"] = 2
                            if src.get("completion_hold"):
                                dst["completion_hold"] = True
                            live_priority = {"posted": 1, "posting": 2, "ambiguous": 2}
                            source_live = src.get("live_status")
                            own_live = dst.get("live_status")
                            if source_live not in (None, "posted", "posting", "ambiguous"):
                                source_live = "ambiguous"
                            if (source_live == own_live == "posted" and src.get("live_message_id")
                                    and dst.get("live_message_id")
                                    and src["live_message_id"] != dst["live_message_id"]):
                                dst["live_status"] = "ambiguous"
                            elif live_priority.get(source_live, 0) > live_priority.get(own_live if isinstance(own_live, str) else None, 0):
                                dst["live_status"] = "ambiguous" if source_live == "posting" else source_live
                                for field in ("live_message_id", "live_evidence_url", "live_observed_at"):
                                    if field in src:
                                        dst[field] = copy.deepcopy(src[field])
                            if dst != prev:
                                imported += 1
                versions = _as_dict_slot(mine, "versions")
                other_versions = other.get("versions")
                for ver, vrec in (other_versions.items() if isinstance(other_versions, dict) else ()):
                    if not isinstance(vrec, dict):
                        continue
                    dst = _as_dict_slot(versions, ver)
                    if game == "nte" and vrec.get("nte_completion_hold") is True and not dst.get("nte_completion_hold"):
                        dst["nte_completion_hold"] = True
                        imported += 1
                    other_notice = vrec.get("timing_notice")
                    if timing_notice_key(other_notice) > timing_notice_key(dst.get("timing_notice")):
                        dst["timing_notice"] = copy.deepcopy(other_notice)
                        imported += 1
                    if "launch_media" in vrec and "launch_media" not in dst:
                        dst["launch_media"] = copy.deepcopy(vrec["launch_media"])
                    if isinstance(vrec.get("seen_media"), list) and vrec["seen_media"]:
                        merged_seen = list(dst.get("seen_media") or [])
                        for loc in vrec["seen_media"]:
                            if isinstance(loc, str) and loc and loc not in merged_seen:
                                merged_seen.append(loc)
                        dst["seen_media"] = merged_seen[-12:]
                    other_phase2 = vrec.get("phase2")
                    if (not dst.get("phase2") and isinstance(other_phase2, dict)
                            and other_phase2.get("status") in ("included", "posted", "ambiguous")):
                        dst["phase2"] = copy.deepcopy(other_phase2)
                        imported += 1
                    if _merge_live_entry(dst, vrec.get("live")):
                        imported += 1
                    for kind in ("preload", "maintenance"):
                        src_a = vrec.get(kind)
                        if not isinstance(src_a, dict):
                            continue
                        if src_a.get("status") not in ("posted", "seeded", "ambiguous"):
                            continue
                        cur_a = dst.get(kind)
                        if isinstance(cur_a, dict) and cur_a.get("status") in ("posted", "ambiguous"):
                            continue
                        dst[kind] = copy.deepcopy(src_a)
                        imported += 1
        return imported

    def prune(self, now: int, keep_versions: int = 6, code_days: int = 120,
              durable_code_games: set[str] | None = None) -> None:
        sched = _as_dict_slot(self.data, "schedule")
        for recs in sched.values():
            if isinstance(recs, dict) and len(recs) > keep_versions:
                from .textutil import version_key
                for ver in sorted(recs, key=version_key)[:-keep_versions]:
                    recs.pop(ver, None)
        codes_all = _as_dict_slot(self.data, "codes")
        for game, codes in codes_all.items():
            if not isinstance(codes, dict) or game in (durable_code_games or set()):
                continue
            for code in [
                c for c, r in codes.items()
                if isinstance(r, dict) and r.get("durable") is not True
                and now - _safe_int(r.get("last_seen") or r.get("first_seen"), now) > code_days * 86400
            ]:
                codes.pop(code, None)

    def maintenance_record(self, game: str) -> dict:
        maint = _as_dict_slot(self.data, "maintenance")
        rec = _as_dict_slot(maint, game)
        _as_dict_slot(rec, "versions")
        return rec

    def prune_maintenance(self, keep_versions: int = 8) -> None:
        maint = self.data.get("maintenance")
        if not isinstance(maint, dict):
            return
        for game in maint.values():
            if not isinstance(game, dict):
                continue
            versions = game.get("versions")
            if isinstance(versions, dict) and len(versions) > keep_versions:
                from .textutil import version_key
                for ver in sorted(versions, key=version_key)[:-keep_versions]:
                    versions.pop(ver, None)

    def news_record(self, game: str) -> dict:
        news = _as_dict_slot(self.data, "news")
        rec = _as_dict_slot(news, game)
        _as_dict_slot(rec, "records")
        if "floor" in rec and not isinstance(rec["floor"], int):
            rec["floor"] = _safe_int(rec.get("floor"), 0)
        return rec

    def prune_news(self, now: int) -> None:
        """30-day retention / 500 completed entries; never evict inside the 48h eligibility window.

        Admission in the runner enforces a 500-record bound. Safe eviction advances an
        irreversible publication cutoff so an old feed entry cannot become new again.
        """
        news = self.data.get("news")
        if not isinstance(news, dict):
            return
        for game in news.values():
            if not isinstance(game, dict):
                continue
            records = game.get("records")
            if not isinstance(records, dict):
                continue
            for key, rec in list(records.items()):
                if not isinstance(rec, dict):
                    continue
                rec_ts = _safe_int(rec.get("ts"), now)
                if rec.get("status") == "posted" and now - rec_ts > 30 * 86400:
                    game["floor"] = max(_safe_int(game.get("floor"), 0), rec_ts)
                    records.pop(key)
            if len(records) >= 500:
                for key, rec in sorted(
                    [(k, r) for k, r in records.items() if isinstance(r, dict)],
                    key=lambda pair: _safe_int(pair[1].get("ts"), now),
                ):
                    if len(records) < 500:
                        break
                    rec_ts = _safe_int(rec.get("ts"), now)
                    if rec.get("status") == "posted" and rec_ts < now - 48 * 3600:
                        game["floor"] = max(_safe_int(game.get("floor"), 0), rec_ts)
                        records.pop(key)
            for checks_key in ("list_format_checks", "heading_fit_checks"):
                format_checks = game.get(checks_key)
                if isinstance(format_checks, dict):
                    for key in list(format_checks):
                        if key not in records:
                            format_checks.pop(key, None)
            rechecks = game.get("rechecks")
            if isinstance(rechecks, dict):
                for key in list(rechecks.keys()):
                    rec = records.get(key)
                    if not isinstance(rec, dict) or _safe_int(rec.get("ts"), now) < now - 48 * 3600:
                        rechecks.pop(key, None)
                if not rechecks:
                    game.pop("rechecks", None)
            game.pop("sigs", None)
