"""Fail-closed delivery primitives for the registered opt-in candidate news sources.

The checkpoint callback MUST durably commit state to the authoritative store before returning
True. A local temp-file save alone is not such a checkpoint for an ephemeral Actions runner.
No webhook URL is stored.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from types import ModuleType
from urllib.parse import parse_qsl, urlsplit

from .cards import validate_payload
from .discord import webhook_fingerprint
from .models import SourceUnavailable
from .sources import burnnorblaze, endfield, nte_candidate, silverpalace
from .state import stable_hash


@dataclass(frozen=True)
class CandidateSource:
    """Reviewed adapter and row contract, not a configuration-only enrollment."""

    name: str
    short: str
    module: ModuleType
    time_field: str
    snapshot_needs_game: bool = False
    valid_url: Callable[[str, str], bool] | None = None
    remove_duplicate_cover: bool = False
    public_listing_publication: bool = False


def _valid_nte_url(url, cid):
    prefix = "https://nte.perfectworld.com"
    if not isinstance(url, str) or not url.startswith(prefix + "/"):
        return False
    match = nte_candidate._PATH.fullmatch(url[len(prefix):])
    return bool(match and match.group(1) == cid)


# A new entry also requires a reviewed adapter, lifecycle manifest and named routes.
# Deployment may atomically enroll never-recorded sources; runtime never guesses a ledger.
CANDIDATE_SOURCES = {
    "burnnorblaze": CandidateSource("Burn Nor Blaze", "BNB", burnnorblaze, "ts", snapshot_needs_game=True),
    "nte": CandidateSource("Neverness to Everness", "NTE", nte_candidate, "date", valid_url=_valid_nte_url,
                           public_listing_publication=True),
    "endfield": CandidateSource("Arknights: Endfield", "Endfield", endfield, "ts", snapshot_needs_game=True),
    "silverpalace": CandidateSource("Silver Palace", "Silver Palace", silverpalace, "date", remove_duplicate_cover=True,
                                    public_listing_publication=True),
}
SOURCES = frozenset(CANDIDATE_SOURCES)
# Separate v1 remains compatible with the currently deployed reader. Shared
# storage may retain more evidence, but remains bounded by archive/file limits.
MAX_IDS = 10000
MAX_SHARED_IDS = 50000
MAX_CANDIDATE_PAGES = 120
_ID = re.compile(r"[0-9]{1,32}\Z")
_HASH = re.compile(r"[a-f0-9]{16}\Z")
_SIGNATURE = re.compile(r"[a-f0-9]{64}\Z")
_PATH = re.compile(r"/api(?:/v[0-9]+)?/webhooks/[0-9]{1,32}/[A-Za-z0-9_-]{16,256}\Z")


class PublicationDeferred(SourceUnavailable):
    """Known future publication gate; no POST intent, retry on a later run."""


class DeliveryHold(ValueError):
    """Unsafe, ambiguous or unpersisted delivery; caller must stop and inspect."""


def destination(settings, source):
    """Return the dedicated webhook and its non-secret fingerprint, or no destination."""
    if source not in SOURCES:
        return None
    name, url = settings.webhook_source("news", source)
    if name != "DISCORD_WEBHOOK_NEWS_" + source.upper() or not isinstance(url, str):
        return None
    try:
        p = urlsplit(url)
        query = parse_qsl(p.query, keep_blank_values=True, strict_parsing=True) if p.query else []
        if (p.scheme != "https" or p.hostname not in ("discord.com", "discordapp.com")
                or p.username or p.password or p.port not in (None, 443) or p.fragment
                or not _PATH.fullmatch(p.path) or len(query) > 1
                or any(k != "thread_id" or not re.fullmatch(r"[0-9]{1,32}", v) for k, v in query)):
            return None
    except ValueError:
        return None
    return url, stable_hash([webhook_fingerprint(url), p.query])


def _row(source, raw):
    spec = CANDIDATE_SOURCES.get(source)
    if spec is None or not isinstance(raw, dict):
        raise DeliveryHold("invalid listing row")
    expected = {"id", "title", spec.time_field}
    if spec.valid_url is not None:
        expected.add("url")
    if set(raw) != expected:
        raise DeliveryHold("invalid listing row fields")
    cid, title = raw.get("id"), raw.get("title")
    if (not isinstance(cid, str) or not _ID.fullmatch(cid) or not isinstance(title, str)
            or not title.strip() or len(title) > 512):
        raise DeliveryHold("invalid listing identity")
    if spec.time_field == "ts":
        if type(raw["ts"]) is not int or not 0 < raw["ts"] <= 253402300799:
            raise DeliveryHold("invalid publication time")
    elif spec.time_field != "date" or not silverpalace._valid_date(raw["date"]):
        raise DeliveryHold("invalid displayed day")
    if spec.valid_url is not None and not spec.valid_url(raw["url"], cid):
        raise DeliveryHold("invalid official article URL")
    return copy.deepcopy(raw)


def _order(source, row):
    return (row[CANDIDATE_SOURCES[source].time_field], int(row["id"]), row["id"])


def future_dated(source, row, as_of):
    """Use the registered publication precision for delivery and preview."""
    spec = CANDIDATE_SOURCES.get(source)
    if (spec is None or type(as_of) is not int or not 0 < as_of <= 253402300799):
        raise DeliveryHold("valid source and observation time required")
    row = _row(source, row)
    if spec.time_field == "ts":
        return row["ts"] > as_of
    return row["date"] > datetime.fromtimestamp(as_of, UTC).date().isoformat()


def publication_due(source, row, as_of, *, listing=None):
    """Keep exact-time/unknown-day gates; reviewed public listings prove availability.

    Only the fresh checked discovery snapshot may supply `listing`, never the
    durable pending queue. The renderer must still fetch matching complete detail
    and validate media/payloads before any ACK reservation or POST intent.
    No publication epoch, publisher timezone or ledger field is invented.
    """
    if not future_dated(source, row, as_of):
        return True
    spec = CANDIDATE_SOURCES[source]
    if spec.time_field != "date" or not spec.public_listing_publication or listing is None:
        return False
    try:
        rows = _snapshot_rows(source, listing)
    except (ValueError, TypeError, KeyError, AttributeError):
        return False
    return row in rows


def _validate(state, source, route, *, max_ids=None):
    if max_ids is None:
        max_ids = MAX_IDS
    if type(max_ids) is not int or not 1 <= max_ids <= MAX_SHARED_IDS:
        raise DeliveryHold("invalid ledger capacity")
    if (source not in SOURCES or not isinstance(route, str) or not _HASH.fullmatch(route)
            or not isinstance(state, dict) or set(state) != {"version", "source", "route", "pending", "posted", "partial"}
            or type(state["version"]) is not int or state["version"] != 1
            or state["source"] != source or state["route"] != route
            or not isinstance(state["pending"], list) or not isinstance(state["posted"], dict)):
        raise DeliveryHold("invalid state or destination changed")
    rows = [_row(source, row) for row in state["pending"]]
    pending_ids = [row["id"] for row in rows]
    posted = state["posted"]
    if (len(rows) + len(posted) > max_ids or len(set(pending_ids)) != len(rows)
            or set(pending_ids) & set(posted)):
        raise DeliveryHold("duplicate or excessive IDs")
    from .candidate_news_revision import valid_recheck

    for cid, rec in posted.items():
        if not isinstance(cid, str) or not _ID.fullmatch(cid) or not isinstance(rec, dict):
            raise DeliveryHold("invalid posted record")
        # Older completions may discard their signature, but retain exact article
        # and Discord message IDs (including reconciliation's duplicate check).
        compacted = (max_ids == MAX_SHARED_IDS and set(rec) == {"compacted", "messages"}
                     and rec["compacted"] is True)
        if "recheck" in rec and not valid_recheck(rec["recheck"]):
            raise DeliveryHold("invalid revision verification")
        if (not compacted and (set(rec) not in ({"messages", "signature"}, {"messages", "signature", "recheck"})
                              or not isinstance(rec["signature"], str) or not _SIGNATURE.fullmatch(rec["signature"]))):
            raise DeliveryHold("invalid posted record")
        if (not isinstance(rec["messages"], list) or not rec["messages"]
                or any(not isinstance(mid, str) or not _ID.fullmatch(mid) for mid in rec["messages"])
                or len(set(rec["messages"])) != len(rec["messages"])):
            raise DeliveryHold("invalid posted record")
    partial = state["partial"]
    if partial is not None and (
                not isinstance(partial, dict) or set(partial) != {"id", "signature", "pages", "messages", "inflight"}
                or not rows or partial["id"] != rows[0]["id"]
                or not isinstance(partial["signature"], str) or not _SIGNATURE.fullmatch(partial["signature"])
                or type(partial["pages"]) is not int or not 1 <= partial["pages"] <= 120
                or not isinstance(partial["messages"], list) or len(partial["messages"]) > partial["pages"]
                or any(not isinstance(mid, str) or not _ID.fullmatch(mid) for mid in partial["messages"])
                or len(set(partial["messages"])) != len(partial["messages"])
                or type(partial["inflight"]) is not bool
                or (partial["inflight"] and len(partial["messages"]) >= partial["pages"])):
        raise DeliveryHold("invalid partial delivery")
    tail = rows[1:] if partial else rows
    if tail != sorted(tail, key=lambda row: _order(source, row)):
        raise DeliveryHold("pending items are out of order")
    return copy.deepcopy(state)


def _snapshot_rows(source, snapshot, *, max_ids=MAX_SHARED_IDS):
    """Check external discovery data without reading or modifying the ledger."""
    if not isinstance(snapshot, list) or not snapshot or len(snapshot) > max_ids:
        raise DeliveryHold("complete snapshot required")
    rows = [_row(source, value) for value in snapshot]
    if len({row["id"] for row in rows}) != len(rows):
        raise DeliveryHold("duplicate snapshot IDs")
    return rows


def ingest(source, route, current, snapshot, *, max_ids=None):
    """Queue a verified complete snapshot; preserve all posted IDs and incomplete pages."""
    if max_ids is None:
        max_ids = MAX_IDS
    if type(max_ids) is not int or not 1 <= max_ids <= MAX_SHARED_IDS:
        raise DeliveryHold("invalid ledger capacity")
    if source not in SOURCES or not isinstance(route, str) or not _HASH.fullmatch(route):
        raise DeliveryHold("invalid route")
    rows = _snapshot_rows(source, snapshot, max_ids=max_ids)
    if current is None:
        if len(rows) > max_ids:
            raise DeliveryHold("ID capacity exceeded")
        return {"version": 1, "source": source, "route": route, "pending": sorted(rows, key=lambda r: _order(source, r)),
                "posted": {}, "partial": None}
    state = _validate(current, source, route, max_ids=max_ids)
    known = set(state["posted"]) | {row["id"] for row in state["pending"]}
    state["pending"].extend(row for row in rows if row["id"] not in known)
    if len(state["pending"]) + len(state["posted"]) > max_ids:
        raise DeliveryHold("ID capacity exceeded")
    # An already-started multi-page article must finish before newly discovered backdated rows.
    prefix = state["pending"][:1] if state["partial"] else []
    remaining = state["pending"][len(prefix):]
    state["pending"] = prefix + sorted(remaining, key=lambda r: _order(source, r))
    return state


def reconcile_inflight(state, source, route, *, article_id, page, signature, resolution, message_id=None, max_ids=None):
    """Create a reviewed correction for one ambiguous page; never send or persist it.

    An operator must pause every writer, independently inspect the destination, and
    checkpoint the correction authoritatively before any resume. ``delivered`` needs
    the actual Discord message ID. ``absent`` is only for independently established
    non-delivery, never merely for an unknown result. The exact article, page, route
    and payload signature must match the held record, preventing stale corrections.
    """
    corrected = _validate(state, source, route, max_ids=max_ids)
    partial = corrected["partial"]
    if (not partial or not partial["inflight"] or article_id != partial["id"]
            or type(page) is not int or page != len(partial["messages"]) + 1
            or signature != partial["signature"]):
        raise DeliveryHold("held article/page/signature mismatch")
    if resolution == "delivered":
        existing = {mid for item in corrected["posted"].values() for mid in item["messages"]}
        existing.update(partial["messages"])
        if not isinstance(message_id, str) or not _ID.fullmatch(message_id) or message_id in existing:
            raise DeliveryHold("a new confirmed Discord message ID is required")
        partial["messages"].append(message_id)
    elif resolution != "absent" or message_id is not None:
        raise DeliveryHold("invalid reconciliation resolution")
    partial["inflight"] = False
    return _validate(corrected, source, route, max_ids=max_ids)


async def deliver_oldest(state, source, route, *, as_of, checkpoint, render, send, max_pages=120,
                         can_start_page=None, max_ids=None, reserve_ack=None, publication_listing=None):
    """Deliver at most one article, persisting intent BEFORE each one-shot POST.

    A restart with `inflight` is held for human reconciliation. A payload signature
    mismatch also holds. Each successful message ID is checkpointed before continuing.
    The checkpoint and sender must be supplied by the integration.
    """
    state = _validate(state, source, route, max_ids=max_ids)
    if not state["pending"]:
        return state
    if state["partial"] and state["partial"]["inflight"]:
        raise DeliveryHold("ambiguous in-flight page requires reconciliation")
    if type(as_of) is not int or not 0 < as_of <= 253402300799:
        raise DeliveryHold("valid observation time required")
    if type(max_pages) is not int or not 1 <= max_pages <= 120:
        raise DeliveryHold("invalid per-run page limit")
    row = state["pending"][0]
    async def persist():
        try:
            saved = await checkpoint(copy.deepcopy(state))
        except Exception as exc:  # noqa: BLE001
            raise DeliveryHold("checkpoint failed; no further sends") from exc
        if saved is not True:
            raise DeliveryHold("checkpoint not confirmed; no further sends")

    # Persist the entire initial/backdated queue before any irreversible send.
    await persist()
    # A future displayed day is a safe, known deferral, not an ambiguous POST.
    # Retain the queue durably, but do not render, reserve an ACK or write an intent.
    # A reviewed source's date label is not an embargo when this run's public
    # listing contains the exact row. Matching full detail remains mandatory below.
    if not publication_due(source, row, as_of, listing=publication_listing):
        if state["partial"] is not None:
            raise DeliveryHold("future-dated partial requires reconciliation")
        raise PublicationDeferred("publication not due; no POST intent")
    payloads = await render(copy.deepcopy(row))
    if not isinstance(payloads, list) or not 1 <= len(payloads) <= 120 or any(not isinstance(p, dict) or validate_payload(p) for p in payloads):
        raise DeliveryHold("invalid rendered pages")
    signature = hashlib.sha256(json.dumps(payloads, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    partial = state["partial"]
    if partial and (partial["signature"] != signature or partial["pages"] != len(payloads)):
        raise DeliveryHold("partial article changed; reconciliation required")
    if partial is None:
        partial = {"id": row["id"], "signature": signature, "pages": len(payloads), "messages": [], "inflight": False}
        state["partial"] = partial
        await persist()
    start = len(partial["messages"])
    for payload in payloads[start:start + max_pages]:
        # Do not begin another page intent if the best-effort time budget has
        # expired. The queued article and non-inflight partial are already durable.
        if can_start_page is not None and not can_start_page():
            return state
        if reserve_ack is not None:
            try:
                reserved = await reserve_ack(copy.deepcopy(state))
            except Exception as exc:  # noqa: BLE001
                raise DeliveryHold("acknowledgement capacity check failed; no POST") from exc
            if reserved is not True:
                raise DeliveryHold("acknowledgement capacity unavailable; no POST")
            if can_start_page is not None and not can_start_page():
                return state
        partial["inflight"] = True
        await persist()
        try:
            result = await send(payload)
        except Exception as exc:  # noqa: BLE001
            raise DeliveryHold("POST outcome ambiguous; inspect before resuming") from exc
        mid = getattr(result, "message_id", None)
        if (not getattr(result, "ok", False) or getattr(result, "ambiguous", False)
                or not isinstance(mid, str) or not _ID.fullmatch(mid) or mid in partial["messages"]):
            raise DeliveryHold("POST not confirmed; inspect before resuming")
        partial["messages"].append(mid)
        partial["inflight"] = False
        if len(partial["messages"]) == len(payloads):
            # The final acknowledged page and completed article are one atomic Git
            # checkpoint. If its outcome is uncertain, the remote must be inspected:
            # it may contain either the prior in-flight hold or the completed article.
            state["posted"][row["id"]] = {"messages": list(partial["messages"]), "signature": signature}
            state["pending"].pop(0)
            state["partial"] = None
            await persist()
            return state
        await persist()
    if len(partial["messages"]) < len(payloads):
        return state
    # A reviewed reconciliation may have confirmed the last page without completing
    # the article; finish it without any further Discord POST.
    state["posted"][row["id"]] = {"messages": list(partial["messages"]), "signature": signature}
    state["pending"].pop(0)
    state["partial"] = None
    await persist()
    return state


def candidate_game(source):
    """Local news-only descriptors; do not opt games into other features."""
    from .config import Game

    spec = CANDIDATE_SOURCES.get(source)
    if spec is None:
        raise DeliveryHold("unknown candidate source")
    return Game(key=source, name=spec.name, short=spec.short, enabled=False, color=14922399)


async def discover(fetcher, source):
    """Return a complete checked listing or None; this does not persist a baseline."""
    from .lifecycle import retired_games

    if source in retired_games():
        raise DeliveryHold("game retired; no discovery")
    game = candidate_game(source)
    spec = CANDIDATE_SOURCES[source]
    if spec.snapshot_needs_game:
        return await spec.module.snapshot(fetcher, game)
    return await spec.module.snapshot(fetcher)


async def render_candidate(fetcher, settings, source, row):
    """Fetch official detail, apply scoped fallback, validate and preflight all media."""
    from .cards import news_payloads
    from .media import group_news_media, news_media_available
    from .sources.candidate_thumbnail import with_verified_fallback

    row = _row(source, row)
    game = candidate_game(source)
    spec = CANDIDATE_SOURCES[source]
    item = await spec.module.news_article(fetcher, game, row)
    if item is None:
        raise SourceUnavailable("official article unavailable; no POST")
    if item.source != source or item.game != source or item.id != row["id"]:
        raise DeliveryHold("official article mismatched")
    if spec.remove_duplicate_cover:
        item = await spec.module.without_duplicate_leading_cover(fetcher, item)
    item = await with_verified_fallback(fetcher, item)
    # Candidate catch-up was validated with up to 120 pages; applying the existing-news
    # 12-page default would permanently hold known long historical articles. This bound
    # is candidate-only and does not change the existing games' rendering settings.
    pages = news_payloads(game, item, timestamps=settings.news_timestamps,
                          expand_full=True, max_pages=MAX_CANDIDATE_PAGES,
                          max_chars=settings.news_expand_max_chars, max_media=settings.news_expand_max_media)
    # The common renderer deliberately falls back to an excerpt at its safety
    # limits. Candidate catch-up requires the full article: hold instead.
    if any("**Excerpt — this article " in str(child.get("content", ""))
           for page in pages for card in page.get("components", [])
           for child in card.get("components", [])):
        raise DeliveryHold("full article exceeds rendering safety limits")
    if not pages or len(pages) > 120 or any(validate_payload(page) for page in pages):
        raise DeliveryHold("article payload validation failed")
    if not await news_media_available(fetcher, pages, max_urls=settings.news_expand_max_media):
        raise SourceUnavailable("article media preflight unavailable; no POST")
    pages = await group_news_media(fetcher, pages, enabled=settings.news_group_long_strips,
                                   max_urls=settings.news_expand_max_media)
    if any(validate_payload(page) for page in pages):
        raise DeliveryHold("grouped article payload invalid")
    return pages


async def render_candidate_animated(fetcher, settings, source, row):
    """Plan ordered animated attachments for any registered candidate source."""
    from .news_animation import prepare

    pages = await render_candidate(fetcher, settings, source, row)
    return await prepare(fetcher, pages, max_pages=MAX_CANDIDATE_PAGES)


async def send_candidate_once(session, settings, source, payload, *, files=None):
    """One guarded POST to the dedicated destination; never retries or logs secrets.

    Even a non-success response is held for review by the delivery coordinator.
    Production delivery requires explicit opt-in and a route-bound authoritative ledger.
    """
    import aiohttp

    from .discord import SendResult
    from .lifecycle import retired_games

    if source in retired_games():
        return SendResult(False, 0, ambiguous=False, error="game retired; no POST")
    target = destination(settings, source)
    if target is None or not isinstance(payload, dict) or validate_payload(payload):
        return SendResult(False, 0, ambiguous=False, error="invalid dedicated route or payload")
    parts = urlsplit(target[0])
    url = parts._replace(query="").geturl()
    params = {"wait": "true", "with_components": "true", **dict(parse_qsl(parts.query))}
    options = {"json": payload}
    if files is not None:
        from .news_animation import multipart_form

        try:
            options = {"data": multipart_form(payload, files)}
        except (ValueError, TypeError, KeyError):
            return SendResult(False, 0, ambiguous=False, error="invalid GIF attachment plan")
    elif payload.get("attachments"):
        return SendResult(False, 0, ambiguous=False, error="missing attachment content")
    try:
        async with session.post(url, params=params, **options, allow_redirects=False,
                                timeout=aiohttp.ClientTimeout(total=120 if files is not None else 30)) as response:
            status = response.status
            body = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                body.extend(chunk)
                if len(body) > 65536:
                    return SendResult(False, status, ambiguous=True, error="oversized Discord response")
            try:
                data = json.loads(body)
            except (ValueError, UnicodeDecodeError):
                data = None
            mid = data.get("id") if isinstance(data, dict) else None
            if 200 <= status < 300 and isinstance(mid, str) and _ID.fullmatch(mid):
                return SendResult(True, status, message_id=mid, message=data)
            return SendResult(False, status, ambiguous=True, error="Discord result not confirmed")
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return SendResult(False, 0, ambiguous=True, error="Discord result not confirmed")


async def edit_candidate_once(session, settings, source, message_id, payload):
    """Read then PATCH a confirmed existing ID, no retries or replacement POST.

    Legacy uploaded attachments cannot be safely replaced with a JSON-only edit.
    A GET verifies that condition, not a claim about client playback or ownership
    beyond the route-bound webhook/message authority.
    """
    import aiohttp

    from .discord import SendResult
    from .lifecycle import retired_games

    target = destination(settings, source)
    if (source in retired_games() or target is None or not isinstance(message_id, str)
            or not _ID.fullmatch(message_id) or not isinstance(payload, dict)
            or validate_payload(payload) or payload.get("attachments")):
        return SendResult(False, 0, error="invalid or retired revision target")
    parts = urlsplit(target[0])
    url = parts._replace(path=parts.path + "/messages/" + message_id, query="").geturl()
    params = {"with_components": "true", **dict(parse_qsl(parts.query))}

    async def body(response):
        data = bytearray()
        async for chunk in response.content.iter_chunked(4096):
            data.extend(chunk)
            if len(data) > 65536:
                raise ValueError("oversized Discord response")
        return json.loads(data)

    try:
        async with session.get(url, params=params, allow_redirects=False,
                               timeout=aiohttp.ClientTimeout(total=30)) as response:
            if response.status != 200:
                return SendResult(False, response.status, error="existing revision target unavailable")
            current = await body(response)
            if (not isinstance(current, dict) or current.get("id") != message_id
                    or current.get("attachments")):
                return SendResult(False, 0, error="existing attachment revision needs review")
        outgoing = {**payload, "allowed_mentions": {"parse": []}}
        async with session.patch(url, params=params, json=outgoing, allow_redirects=False,
                                 timeout=aiohttp.ClientTimeout(total=30)) as response:
            status = response.status
            result = await body(response)
            if 200 <= status < 300 and isinstance(result, dict) and result.get("id") == message_id:
                return SendResult(True, status, message_id=message_id, message=result)
            return SendResult(False, status, ambiguous=True, error="revision PATCH unconfirmed")
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, UnicodeDecodeError):
        return SendResult(False, 0, ambiguous=True, error="revision PATCH unconfirmed")
