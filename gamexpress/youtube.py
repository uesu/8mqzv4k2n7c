"""Feature 6: native-link notifications and Discord Scheduled Events under the shared monitor transaction.

No independent writer, direct media or automatic reposts. The committed
shared-run hold is the crash fence; local intents are saved before every POST.
"""
from __future__ import annotations

import re
import time

from . import youtube_events
from .discord import WEBHOOK_RE, webhook_fingerprint
from .models import RetryableWarning
from .sources import youtube as source

MAX_IDS = 10000
STATUSES = {"seeded", "pending", "posting", "posted", "ambiguous"}


def _valid(record, channel, route):
    if (not isinstance(record, dict) or record.get("channel_id") != channel.channel_id
            or record.get("route") != route or record.get("baseline") is not True
            or not isinstance(record.get("videos"), dict) or len(record["videos"]) > MAX_IDS):
        return False
    if "api_backend" in record and (record["api_backend"] != source.BACKEND
            or not isinstance(record.get("uploads_playlist_id"), str)
            or not source.PLAYLIST_ID.fullmatch(record["uploads_playlist_id"])
            or type(record.get("api_history_floor_ts")) is not int or record["api_history_floor_ts"] <= 0
            or ("events_reconciled_guild" in record
                and (not isinstance(record["events_reconciled_guild"], str)
                     or not (youtube_events.GUILD_HASH_RE.fullmatch(record["events_reconciled_guild"])
                             or youtube_events.GUILD_SNOWFLAKE_RE.fullmatch(record["events_reconciled_guild"]))))):
        return False
    if "api_backend" not in record and any(
        k in record for k in ("uploads_playlist_id", "api_history_floor_ts", "events_reconciled_guild")
    ):
        return False
    for vid, row in record["videos"].items():
        if (not isinstance(vid, str) or not source.VIDEO_ID.fullmatch(vid) or not isinstance(row, dict)
                or row.get("status") not in STATUSES or type(row.get("published_ts")) is not int
                or row["published_ts"] <= 0):
            return False
        if row["status"] == "posted" and (not isinstance(row.get("message_id"), str)
                or not re.fullmatch(r"[0-9]{1,32}", row["message_id"])
                or type(row.get("posted_ts")) is not int or row["posted_ts"] <= 0):
            return False
        if "event" in row and not youtube_events.valid_event_record(row["event"]):
            return False
    return True


def _save(ctx):
    if not ctx.settings.dry_run:
        ctx.state.save()  # raises on failure: no send, preserve the committed run hold


def _payload(channel, video_id, *, share=False):
    url = f"https://youtu.be/{video_id}" if share else f"https://www.youtube.com/watch?v={video_id}"
    return {"content": f"New upload from {channel.name}! {url}", "allowed_mentions": {"parse": []}}


async def _repair(ctx, channel, hook, record, video_id):
    if ctx.settings.dry_run:
        ctx.report.append(f"YouTube {channel.key}: would inspect repair {video_id}; dry run makes no Discord request")
        return
    row = record["videos"].get(video_id)
    if not row or row["status"] != "posted":
        ctx.report.append(f"YouTube {channel.key}: repair refused; no confirmed delivery for that ID")
        return
    if row.get("repair_attempted"):
        ctx.report.append(f"YouTube {channel.key}: repair already consumed for {video_id}; no request")
        return
    if int(time.time()) - row["posted_ts"] < 60:
        ctx.report.append(f"YouTube {channel.key}: repair deferred; native preview may still be resolving")
        return
    message = await ctx.webhook.fetch(hook, row["message_id"])
    expected = _payload(channel, video_id)
    if (not isinstance(message, dict) or message.get("id") != row["message_id"]
            or message.get("content") != expected["content"] or not isinstance(message.get("embeds"), list)):
        ctx.warnings.append(RetryableWarning(f"YouTube {channel.key}: repair not verified; no edit"))
        return
    if message["embeds"]:
        ctx.report.append(f"YouTube {channel.key}: preview present; no repair needed")
        return
    row["repair_attempted"] = True
    _save(ctx)
    result = await ctx.webhook.edit_plain(hook, row["message_id"], _payload(channel, video_id, share=True))
    row["repair_result"] = "edited" if result.ok else "unconfirmed"
    _save(ctx)
    ctx.report.append(f"YouTube {channel.key}: same-message share-link repair {row['repair_result']}; not playback proof")


def _pending_counts(activity, videos, ready_ids):
    pending = {vid for vid, row in videos.items() if row["status"] == "pending"}
    activity.update(pending=len(pending), waiting=len(pending - ready_ids), ready_pending=len(pending & ready_ids))


async def run(ctx):
    # Ephemeral reporting only; never write observations into the delivery ledger.
    ctx.youtube_channels, ctx.youtube_deliveries = [], []
    s = ctx.settings
    if "youtube" not in s.features or not ctx.active or s.test_mode:
        return
    # Dedicated route selection (or scheduled-events credentials for events_only channels)
    # precedes all discovery/metadata/Discord requests.
    has_webhook = any(
        k.startswith("DISCORD_WEBHOOK_YOUTUBE_") and isinstance(v, str) and v.strip()
        for k, v in s.env.items()
    )
    guild_raw = str(getattr(s, "discord_guild_id", "") or "").strip()
    token_raw = str(getattr(s, "discord_bot_token", "") or "").strip()
    events_candidate = bool(
        getattr(s, "youtube_events_enabled", True)
        and guild_raw
        and youtube_events.GUILD_SNOWFLAKE_RE.fullmatch(guild_raw)
        and token_raw
    )
    if not has_webhook and not events_candidate:
        if getattr(s, "youtube_events_enabled", True) and guild_raw:
            youtube_events.DiscordEventManager(ctx)
        return
    repair = str(s.env.get("YOUTUBE_REPAIR", "")).strip()
    channels = source.configured_channels(
        source.load_channels(), s.env, events_ready=events_candidate and not repair
    )
    channels = [c for c in channels if not s.games_filter or c.key in s.games_filter]
    if not channels:
        return
    # The existing shared authority is a single-writer protocol, not a distributed
    # auto-failover lock. Never bypass it on a standby or unguarded local live run.
    if not s.dry_run and (s.instance_role != "primary" or not getattr(ctx, "youtube_authorized", False)):
        ctx.report.append("YouTube: passive; guarded shared primary required (no source requests)")
        return
    if getattr(ctx.webhook, "unconfirmed_post", False):
        ctx.report.append("YouTube: deferred after an earlier unconfirmed POST")
        return
    ledger = ctx.state.data.get("youtube", {})
    if not isinstance(ledger, dict):
        ctx.report.append("YouTube: malformed ledger held; no source requests")
        return
    repair_key, _, repair_id = repair.partition(":")
    if repair and (repair_key not in {c.key for c in channels} or not source.VIDEO_ID.fullmatch(repair_id)):
        ctx.report.append("YouTube: invalid/unrouted repair selector; no repair request")
        repair_key = ""
    events = None if repair else youtube_events.DiscordEventManager(ctx)
    ctx.youtube_channels = [
        {"channel": channel.name, "key": channel.key, "status": "not reached",
         "checked_ts": None, "observed": None, "pages": 0, "new": 0, "archived": 0,
         "posted": 0, "would_post": 0, "pending": None, "waiting": 0, "ready_pending": 0,
         "events_created": 0, "events_updated": 0, "events_completed": 0, "events_canceled": 0}
        for channel in channels]
    for channel, activity in zip(channels, ctx.youtube_channels):
        if ctx.candidate_deadline is not None and time.monotonic() + 40 >= ctx.candidate_deadline:
            activity.update(status="budget deferred", detail="No requests; pending IDs retained")
            continue
        if channel.events_only:
            if events is None or not events.configured or not events.guild_hash:
                activity.update(status="held", detail="Scheduled events unavailable; no requests")
                continue
            hook = ""
            route = events.guild_hash
        else:
            hook = s.env[channel.webhook_secret].strip()
            if not WEBHOOK_RE.fullmatch(hook):
                activity.update(status="held", detail="Invalid dedicated webhook; no requests")
                continue
            route = webhook_fingerprint(hook)
        record = ledger.get(channel.key)
        if record is None and ctx.state.is_bootstrapped("youtube", channel.key):
            activity.update(status="held", detail="Missing established ledger; no reinitialization")
            continue
        if record is not None and not _valid(record, channel, route):
            activity.update(status="held", detail="Ledger/route binding mismatch; no requests")
            continue
        if record and any(v["status"] in ("posting", "ambiguous") for v in record["videos"].values()):
            activity.update(status="held", detail="Uncertain delivery; no retry or discovery")
            continue
        if record is not None:
            activity["pending"] = sum(v["status"] == "pending" for v in record["videos"].values())
        if repair_key == channel.key:
            activity["status"] = "repair inspection"
            if record:
                await _repair(ctx, channel, hook, record, repair_id)
            else:
                ctx.report.append(f"YouTube {channel.key}: repair refused; no baseline")
            continue
        api_key = s.env.get("YOUTUBE_API_KEY", "")
        ev_guild = events.guild_id if (events is not None and events.configured) else None
        ev_guild_hash = events.guild_hash if (events is not None and events.configured) else None
        reconcile_seeded = bool(
            ev_guild_hash and record is not None
            and record.get("events_reconciled_guild") not in (ev_guild_hash, ev_guild)
        )
        try:
            discovery = await source.fetch_uploads(
                ctx.fetcher, channel, api_key, known=record["videos"] if record is not None else None,
                playlist_id=record.get("uploads_playlist_id") if record else None,
                deadline=ctx.candidate_deadline, event_guild_id=ev_guild,
                reconcile_seeded=reconcile_seeded)
        except Exception:  # isolate read failure; never reflect credentials/raw responses
            discovery = source.Discovery(channel, None, "YouTube API request unavailable")
        activity["checked_ts"] = discovery.checked_ts
        if discovery.uploads is None:
            activity.update(status="API unavailable", detail=discovery.error or "Discovery unavailable; baseline unchanged")
            ctx.warnings.append(RetryableWarning(f"YouTube {channel.key}: {discovery.error or 'API unavailable'}; baseline unchanged"))
            if record is None:
                continue
            try:
                uploads = await source.fetch_pending(ctx.fetcher, api_key, channel, record["videos"],
                                                     deadline=ctx.candidate_deadline, event_guild_id=ev_guild)
                checked_ids = tuple(u.video_id for u in uploads)
            except Exception:
                uploads = ()
                checked_ids = ()
                activity["detail"] += "; pending validation unavailable, IDs retained"
        else:
            uploads = discovery.uploads
            checked_ids = discovery.checked_ids
            newest = max(uploads, key=lambda u: (u.published_ts, u.video_id), default=None)
            activity.update(status="checked", observed=discovery.observed_count, pages=discovery.pages,
                            latest_id=newest.video_id if newest else None,
                            latest_published_ts=newest.published_ts if newest else None)
        observed_ts = discovery.checked_ts if discovery.checked_ts is not None else int(time.time())
        if record is None:
            def _seed_status(u: source.Upload, events_only=channel.events_only) -> str:
                if events_only:
                    return "pending" if u.live_broadcast in ("upcoming", "live") else "seeded"
                return "seeded" if u.ready else "pending"

            record = {"channel_id": channel.channel_id, "route": route, "baseline": True,
                      "api_backend": source.BACKEND, "uploads_playlist_id": discovery.playlist_id,
                      "api_history_floor_ts": min((u.published_ts for u in uploads), default=ctx.now),
                      **({"events_reconciled_guild": ev_guild_hash} if (ev_guild_hash and not s.dry_run) else {}),
                      "videos": {u.video_id: {"status": _seed_status(u),
                                             "published_ts": u.published_ts,
                                             **({} if _seed_status(u) == "seeded" else {"first_seen_ts": observed_ts})}
                                 for u in uploads}}
            ledger[channel.key] = record
            ctx.state.data["youtube"] = ledger
            ctx.state.mark_bootstrapped("youtube", channel.key)
            _save(ctx)
            if events is not None:
                await events.sync_channel(
                    channel, record["videos"], uploads, checked_ids,
                    activity=activity, save_fn=lambda: _save(ctx), baseline_seed=True,
                )
            _pending_counts(activity, record["videos"], set())
            activity.update(
                status="baseline seeded",
                archived=sum(v["status"] == "seeded" for v in record["videos"].values()),
                detail=(
                    "Events-only baseline seeded; regular uploads ignored and upcoming/live broadcasts tracked for Discord events"
                    if channel.events_only
                    else "Existing public window seeded without sending; non-ready IDs remain pending"
                ),
            )
            continue
        videos = record["videos"]
        floor = record.get("api_history_floor_ts", min((v["published_ts"] for v in videos.values()), default=ctx.now))
        fresh = [u for u in uploads if u.video_id not in videos]
        if len(videos) + len(fresh) > MAX_IDS:
            activity.update(status="capacity held", detail="ID capacity reached; no eviction or POST")
            continue
        if discovery.uploads is not None:
            # Adopt the API without resetting receipts or notifying newly exposed old archive entries.
            record.update(api_backend=source.BACKEND, uploads_playlist_id=discovery.playlist_id,
                          api_history_floor_ts=floor)
            if reconcile_seeded and not s.dry_run:
                # Promote any pre-API XML-baseline row that is still an upcoming waiting room.
                for u in uploads:
                    existing = videos.get(u.video_id)
                    if existing and existing.get("status") == "seeded" and u.live_broadcast == "upcoming":
                        existing["status"] = "pending"
                        existing.setdefault("first_seen_ts", observed_ts)
                record["events_reconciled_guild"] = ev_guild_hash
        elif record.get("events_reconciled_guild") == ev_guild and ev_guild_hash and not s.dry_run:
            record["events_reconciled_guild"] = ev_guild_hash
        historical = 0
        for upload in fresh:
            if channel.events_only:
                archive = upload.live_broadcast not in ("upcoming", "live")
            else:
                archive = upload.ready and upload.published_ts < floor
            videos[upload.video_id] = {"status": "seeded" if archive else "pending",
                                       "published_ts": upload.published_ts, "first_seen_ts": observed_ts}
            historical += int(archive)
        ready_ids = set() if channel.events_only else {u.video_id for u in uploads if u.ready}
        activity.update(new=len(fresh) - historical, archived=historical)
        _pending_counts(activity, videos, ready_ids)
        _save(ctx)
        if not channel.events_only:
            for vid, row in sorted(videos.items(), key=lambda pair: (pair[1]["published_ts"], pair[0])):
                if row["status"] != "pending":
                    continue
                if ctx.candidate_deadline is not None and time.monotonic() + 40 >= ctx.candidate_deadline:
                    activity.update(status="budget deferred", detail="Ready IDs retained for the next run")
                    break
                if row["published_ts"] > ctx.now + 3600:
                    activity["detail"] = "Publication timestamp ahead of safe clock window; ID retained"
                    continue
                if vid not in ready_ids:
                    continue
                if s.dry_run:
                    activity["would_post"] += 1
                    continue
                row["status"] = "posting"
                activity["status"] = "delivery in flight"
                _save(ctx)
                result = await ctx.webhook.send_plain(hook, _payload(channel, vid))
                if result.ok and not result.ambiguous and re.fullmatch(r"[0-9]{1,32}", str(result.message_id or "")):
                    row.update(status="posted", message_id=result.message_id, posted_ts=int(time.time()))
                    _save(ctx)
                    activity["posted"] += 1
                    activity["status"] = "checked" if discovery.uploads is not None else "API unavailable"
                    ctx.youtube_deliveries.append({"channel": channel.name, "video_id": vid,
                                                   "published_ts": row["published_ts"],
                                                   "first_seen_ts": row.get("first_seen_ts"),
                                                   "confirmed_ts": row["posted_ts"]})
                    _pending_counts(activity, videos, ready_ids)
                elif not result.ambiguous and result.status in (0, 400, 401, 403, 404, 429):
                    row["status"] = "pending"
                    _save(ctx)
                    activity.update(status="delivery rejected", detail=f"HTTP {result.status}; no retry this run, ID retained")
                    break
                else:
                    row["status"] = "ambiguous"
                    _save(ctx)
                    activity.update(status="delivery unconfirmed", detail="Inspect before retry; shared hold retained")
                    _pending_counts(activity, videos, ready_ids)
                    ctx.errors.append(f"YouTube {channel.key}: delivery unconfirmed; retain shared hold and inspect before retry")
                    return
        if events is not None:
            await events.sync_channel(
                channel, videos, uploads, checked_ids,
                activity=activity, save_fn=lambda: _save(ctx), baseline_seed=False,
            )
        if channel.events_only and not s.dry_run:
            upload_by_id = {u.video_id: u for u in uploads if not u.diagnostic_stub}
            settled = False
            for vid, row in videos.items():
                if row.get("status") != "pending":
                    continue
                ev = row.get("event") if isinstance(row.get("event"), dict) else None
                u = upload_by_id.get(vid)
                if (ev is not None and ev.get("status") in ("completed", "canceled")) or (
                    ev is None and ((u is not None and u.live_broadcast == "none")
                                       or (u is None and vid in checked_ids))
                ):
                    row["status"] = "seeded"
                    settled = True
            if settled:
                _save(ctx)
        _pending_counts(activity, videos, ready_ids)
        if activity["status"] == "checked":
            if s.dry_run:
                activity["status"] = "dry run"
            elif channel.events_only:
                ev_changed = sum(activity.get(k, 0) for k in (
                    "events_created", "events_updated", "events_completed", "events_canceled"
                ))
                activity["status"] = (
                    "events synced" if ev_changed else
                    "tracking broadcast" if activity["waiting"] else
                    "events only (up to date)"
                )
            else:
                activity["status"] = ("ready pending" if activity["ready_pending"] else
                                      "awaiting public metadata" if activity["waiting"] else
                                      "delivered" if activity["posted"] else "up to date")
