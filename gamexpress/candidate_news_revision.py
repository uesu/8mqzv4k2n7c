"""Bounded, silent PATCH-only publisher revisions for every candidate adapter.

Original delivery signatures/receipts never change. A failed edit can be repeated
idempotently against the same IDs, never as a replacement POST. Historical articles
outside the recent window and exact-ID-only archives are deliberately not rewritten,
except for finishing a durably marked, interrupted recent revision against the same IDs.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, datetime

from . import candidate_news_delivery as delivery
from .models import SourceUnavailable

WINDOW_SECONDS = 48 * 3600
RECHECK_SECONDS = 25 * 60


def signature(pages):
    return hashlib.sha256(json.dumps(pages, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def valid_recheck(value):
    return (isinstance(value, dict) and set(value) in ({"at", "signature"}, {"at", "signature", "pending"})
            and ("pending" not in value or value["pending"] is True)
            and type(value["at"]) is int and 0 < value["at"] <= 253402300799
            and isinstance(value["signature"], str) and delivery._SIGNATURE.fullmatch(value["signature"]) is not None)


def completed_advance(before, after):
    """Permit only monotonic verification metadata; original evidence is immutable."""
    if not isinstance(after, dict):
        return False
    if {k: v for k, v in before.items() if k != "recheck"} != {k: v for k, v in after.items() if k != "recheck"}:
        return False
    old, new = before.get("recheck"), after.get("recheck")
    if old is None:
        return new is None or valid_recheck(new)
    return valid_recheck(new) and new["at"] >= old["at"]


def due_rows(source, state, rows, now):
    due = []
    for row in rows:
        record = state["posted"].get(row["id"])
        if record is None or record.get("compacted") or delivery.future_dated(source, row, now):
            continue
        published = (row["ts"] if "ts" in row else
                     int(datetime.strptime(row["date"], "%Y-%m-%d").replace(tzinfo=UTC).timestamp()))
        checked = record.get("recheck", {}).get("at", 0)
        pending = record.get("recheck", {}).get("pending", False)
        if (now - published >= 0 and (now - published <= WINDOW_SECONDS or pending)
                and (not checked or now - checked >= RECHECK_SECONDS)):
            due.append(row)
    # Oldest verification first avoids starving a large source at a time budget.
    return sorted(due, key=lambda row: (state["posted"][row["id"]].get("recheck", {}).get("at", 0),
                                        delivery._order(source, row)))


async def revise_recent(state, source, route, rows, *, now, checkpoint, render, edit,
                        can_start=None, max_ids=None):
    """Render current official details/media, compare, PATCH exact pages and checkpoint.

    `edit` must be PATCH-only, preserve thread routing, and refuse existing uploaded
    attachments. No checkpoint claims an edited signature until all pages confirm.
    """
    state = delivery._validate(state, source, route, max_ids=max_ids)
    rows = delivery._snapshot_rows(source, rows)
    if state["partial"] and state["partial"]["inflight"]:
        raise delivery.DeliveryHold("uncertain delivery blocks revisions")
    from .lifecycle import retired_games

    if source in retired_games():
        return state, 0, []
    edited = 0
    notices = []
    for row in due_rows(source, state, rows, now):
        if can_start is not None and not can_start():
            break
        pages, files = await render(copy.deepcopy(row))
        if (not isinstance(pages, list) or not pages
                or any(not isinstance(p, dict) or delivery.validate_payload(p) for p in pages)):
            raise delivery.DeliveryHold("invalid revision payload")
        record = state["posted"][row["id"]]
        current = record.get("recheck", {}).get("signature", record["signature"])
        proposed = signature(pages)
        applied = current
        needs_repair = record.get("recheck", {}).get("pending", False)
        if proposed != current or needs_repair:
            if files or any(page.get("attachments") for page in pages):
                notices.append(f"{source} news {row['id']}: uploaded animation revision needs review; no edit")
            elif len(pages) != len(record["messages"]):
                notices.append(f"{source} news {row['id']}: revision page count changed; no edit or replacement")
            else:
                # Verify/checkpoint the current authority BEFORE the first PATCH.
                # Keep the last applied signature until every page confirms. An
                # interrupted multi-page edit can safely repeat the same IDs.
                needs_repair = True
                record["recheck"] = {"at": now, "signature": current, "pending": True}
                if await checkpoint(copy.deepcopy(state)) is not True:
                    raise delivery.DeliveryHold("revision intent checkpoint unconfirmed; no edits")
                for mid, payload in zip(record["messages"], pages):
                    if can_start is not None and not can_start():
                        raise SourceUnavailable("revision time budget reached; same IDs retained")
                    result = await edit(mid, payload)
                    if result.status == 404:
                        notices.append(f"{source} news {row['id']}: existing message deleted; no replacement")
                        break
                    if not result.ok:
                        raise SourceUnavailable("revision PATCH unconfirmed; same IDs retained")
                else:
                    applied = proposed
                    needs_repair = False
                    edited += 1
        record["recheck"] = {"at": now, "signature": applied}
        if needs_repair:
            record["recheck"]["pending"] = True
        if await checkpoint(copy.deepcopy(state)) is not True:
            raise delivery.DeliveryHold("revision checkpoint not confirmed; no further edits")
    return state, edited, notices
