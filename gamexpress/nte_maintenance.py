"""Conservative identity and admission for NTE's unnumbered maintenance notices.

A mid-version notice is an event, never a numbered version.  Conflicting or moved
windows are held for review instead of guessing whether they describe one event.
"""
from __future__ import annotations

import copy
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from . import schedule

_TITLE = re.compile(r"^\s*server\s+maintenance(?:\s+notice)?\s*:", re.I)
_PATH = re.compile(r"/en/article/news/(?:gamenews|gamebroad)/[0-9]{8}/[0-9]{1,32}\.html\Z")
_CANCEL = re.compile(r"\b(?:postponed|delayed|cancelled|canceled)\b", re.I)


def _official(item, now):
    if not item.official or item.game != "nte" or item.source != "nte":
        return False
    try:
        url = urlsplit(item.url or "")
        return (url.scheme == "https" and url.hostname == "nte.perfectworld.com"
                and not url.username and not url.password and url.port in (None, 443)
                and not url.query and not url.fragment and bool(_PATH.fullmatch(url.path))
                and type(item.published_ts or item.reference_ts) is int
                and 0 < (item.published_ts or item.reference_ts) <= now)
    except ValueError:
        return False


def _key(start):
    return datetime.fromtimestamp(start + 8 * 3600, timezone.utc).strftime("%Y-%m-%d")


def observe(record, items, now):
    """Update a separate event ledger; uncertainty is sticky and fails closed.

    Exact-window duplicate articles share a date identity. A known article that
    changes time, simultaneous conflicting windows, an unlinked nearby date move,
    or a postponement holds affected events; none is treated as proof of reopening.
    Holds are intentionally not automatically cleared by later missing/stale data.
    """
    events = record.setdefault("nte_events", {})
    if not isinstance(events, dict):
        raise ValueError("invalid NTE maintenance event ledger")
    before = copy.deepcopy((events, record.get("nte_cancel_days")))
    valid_items = [item for item in items or [] if _official(item, now)]
    rows = []
    for item in valid_items:
        if not _TITLE.search(item.title or ""):
            continue
        fields = schedule.extract_maintenance(item)
        start, end = fields.get("maint_start_ts"), fields.get("maint_end_ts")
        day = (item.published_ts or item.reference_ts) // 86400 * 86400
        if fields.get("maint_postponed"):
            continue
        if (type(start) is not int or type(end) is not int or not schedule.TS_MIN <= start <= schedule.TS_MAX
                or not 0 < end - start <= 24 * 3600 or not day - 86400 <= start <= day + 90 * 86400):
            continue
        rows.append((start, end, day, item.url, list(item.images or [])))

    # A whole batch is considered before sending; order-independent grouping.
    for start, end, day, url, images in sorted(rows):
        aliases = [k for k, v in events.items() if isinstance(v, dict) and url in (v.get("urls") or [])]
        key = aliases[0] if len(aliases) == 1 else _key(start)
        if len(aliases) > 1:
            for k in aliases:
                events[k]["hold"] = True
            continue
        event = events.setdefault(key, {"start_ts": start, "end_ts": end, "day": day,
                                        "first_notice_day": day, "urls": []})
        if not isinstance(event, dict):
            raise ValueError("invalid NTE event entry")
        if (event.get("start_ts"), event.get("end_ts")) != (start, end):
            event["hold"] = True
        if type(event.get("first_notice_day")) is int:
            event["first_notice_day"] = min(event["first_notice_day"], day)
        # Legacy records without an earliest notice day remain unknown and are
        # treated conservatively when matching a cancellation.
        event["day"] = max(int(event.get("day") or 0), day)
        if url not in event.setdefault("urls", []):
            event["urls"].append(url)
            event["urls"].sort()
        if images and not event.get("images"):
            event["images"] = images[:4]

    # Different windows close together may be a date-moved follow-up under a new
    # URL. Never manufacture a second announcement from an unproven association.
    keys = sorted(events)
    for i, key in enumerate(keys):
        a = events[key]
        if not isinstance(a, dict) or type(a.get("start_ts")) is not int:
            continue
        for other in keys[i + 1:]:
            b = events[other]
            if (isinstance(b, dict) and type(b.get("start_ts")) is int
                    and abs(a["start_ts"] - b["start_ts"]) <= 7 * 86400):
                a["hold"] = b["hold"] = True

    # A publisher cancellation may quote the original window or be undated. An
    # unrelated unversioned cancellation cannot safely be matched to one event;
    # hold nearby pending events rather than leaving a stale window active.
    cancel_days = []
    for item in valid_items:
        lead = (item.title or "") + "\n" + (item.text or "")[:1500]
        if (re.search(r"\b(?:server\s+)?maintenance\b", lead, re.I) and _CANCEL.search(lead)
                and not re.search(r"\b(?:not|never)\s+(?:been\s+)?(?:postponed|delayed|cancelled|canceled)\b", lead, re.I)):
            cancel_days.append((item.published_ts or item.reference_ts) // 86400 * 86400)
    saved_days = record.setdefault("nte_cancel_days", [])
    if not isinstance(saved_days, list) or any(type(day) is not int for day in saved_days):
        raise ValueError("invalid NTE cancellation ledger")
    record["nte_cancel_days"] = sorted(set(saved_days + cancel_days))
    for event in events.values():
        if not isinstance(event, dict) or type(event.get("start_ts")) is not int:
            continue
        # A near-future notice may be an unlinked reschedule, even if first
        # published after cancellation; hold it for seven days. Beyond that,
        # hold notices known by the cancellation day (including late-arriving
        # old listings), but not unrelated later announcements for three months.
        # Same-day ordering is unknown and existing holds remain sticky.
        notice_day = event.get("first_notice_day")
        if any(day - 2 * 86400 <= event["start_ts"] <= day + 90 * 86400
               and (event["start_ts"] <= day + 7 * 86400
                    or type(notice_day) is not int or notice_day <= day)
               for day in record["nte_cancel_days"]):
            event["hold"] = True
    return (events, record.get("nte_cancel_days")) != before


def completion_identity(item, now):
    """Return publisher-local event date and observation time from a verified X detail.

    The caller must obtain the item through the strict ID/author detail gate.
    The timestamp is when the official announcement was posted, not the exact
    reopening. A regional-only message cannot establish global availability.
    """
    if (item.source != "x" or item.game != "nte" or not item.official or type(item.published_ts) is not int
            or not 0 < item.published_ts <= now or not re.fullmatch(r"[0-9]{8,25}", str(item.id or ""))):
        return None
    try:
        url = urlsplit(item.url or "")
        if (url.scheme != "https" or url.hostname not in ("x.com", "twitter.com")
                or url.username or url.password or url.port not in (None, 443)
                or url.query or url.fragment
                or not re.fullmatch(r"/nte_gl/status/" + re.escape(str(item.id)), url.path, re.I)):
            return None
    except ValueError:
        return None
    text = item.text or ""
    lead = text[:400]
    # An explicit date in the completion heading binds it to the maintenance
    # date. Do not associate an undated generic server notice by proximity.
    numeric = re.match(r"\s*(\d{1,2})/(\d{1,2})\s+maintenance\s+completed\b", lead, re.I)
    named = re.match(r"\s*server\s+maintenance\s+complete(?:d)?\s*:\s*"
                     r"([A-Za-z]+)\.?\s+(\d{1,2})(?:\s*,\s*(\d{4}))?\b", lead, re.I)
    local = datetime.fromtimestamp(item.published_ts + 8 * 3600, timezone.utc)
    if numeric:
        month, day, year = int(numeric.group(1)), int(numeric.group(2)), local.year
    elif named:
        from .timeparse import MONTHS

        month = MONTHS.get(named.group(1).lower())
        day, year = int(named.group(2)), int(named.group(3) or local.year)
    else:
        return None
    try:
        event_date = datetime(year, month, day, tzinfo=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    status = global_reopening_status(item)
    return (event_date, item.published_ts, status) if status else None


def global_reopening_status(item):
    """Classify explicit global reopening in a source-validated item, not its schedule."""
    # Check the heading and relevant server/maintenance clauses, not ordinary
    # support advice, event descriptions, or reward text elsewhere in the post.
    # Dated corrections remain a sticky hold. Regional reopening is not global.
    text = item.text or ""
    clauses = re.split(r"(?<=[.!?])\s+|\n+", text[:4096])
    relevant = [clause for clause in clauses if re.search(r"\b(?:servers?|maintenance|reopen(?:ing|ed)?)\b", clause, re.I)]
    regional = re.compile(r"\b(?:asia|sea|europe|european|americas?|japan|regional|region|only|some)\b", re.I)
    if any(regional.search(clause) for clause in relevant):
        return None
    denial = re.compile(r"\b(?:not|never|incorrect|mistake|erroneous|withdrawn|retracted|"
                        r"postponed|delayed|extended|closed|offline|unavailable)\b", re.I)
    if any(denial.search(clause) for clause in relevant):
        return "hold"
    reopening = re.compile(r"\bservers?\s+(?:are|is|have|has)\s+(?:now\s+)?(?:back\s+)?"
                           r"(?:online|open|live|reopened)\b", re.I)
    conditional = re.compile(r"\b(?:if|once|when|until|expected|scheduled|will|should|may|might)\b", re.I)
    reopening_clauses = [clause for clause in relevant if reopening.search(clause)]
    if (not schedule.maintenance_completed(item) or not reopening_clauses
            or any(conditional.search(clause) for clause in reopening_clauses)):
        return None
    return "complete"
