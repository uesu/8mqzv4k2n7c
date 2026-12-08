"""Feature 6: native-link notifications under the existing shared monitor transaction.

No independent writer, direct media, events or automatic reposts. The committed
shared-run hold is the crash fence; local intents are saved before every POST.
"""
from __future__ import annotations

import re
import time

from .discord import WEBHOOK_RE, webhook_fingerprint
from .models import RetryableWarning
from .sources import youtube as source

MAX_IDS = 10000
MAX_POSTS = 5
STATUSES = {"seeded", "pending", "posting", "posted", "ambiguous"}


def _valid(record, channel, route):
    if (not isinstance(record, dict) or record.get("channel_id") != channel.channel_id
            or record.get("route") != route or record.get("baseline") is not True
            or not isinstance(record.get("videos"), dict) or len(record["videos"]) > MAX_IDS):
        return False
    if "api_backend" in record and (record["api_backend"] != source.BACKEND
            or not isinstance(record.get("uploads_playlist_id"), str)
            or not source.PLAYLIST_ID.fullmatch(record["uploads_playlist_id"])
            or type(record.get("api_history_floor_ts")) is not int or record["api_history_floor_ts"] <= 0):
        return False
    if "api_backend" not in record and any(k in record for k in ("uploads_playlist_id", "api_history_floor_ts")):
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


async def run(ctx):
    s = ctx.settings
    if "youtube" not in s.features or not ctx.active or s.test_mode:
        return
    # Dedicated route selection precedes all discovery/metadata/Discord requests.
    channels = source.configured_channels(source.load_channels(), s.env) if any(
        k.startswith("DISCORD_WEBHOOK_YOUTUBE_") and isinstance(v, str) and v.strip() for k, v in s.env.items()) else ()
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
    repair = str(s.env.get("YOUTUBE_REPAIR", "")).strip()
    repair_key, _, repair_id = repair.partition(":")
    if repair and (repair_key not in {c.key for c in channels} or not source.VIDEO_ID.fullmatch(repair_id)):
        ctx.report.append("YouTube: invalid/unrouted repair selector; no repair request")
        repair_key = ""
    posted = 0
    for channel in channels:
        if ctx.candidate_deadline is not None and time.monotonic() + 40 >= ctx.candidate_deadline:
            ctx.report.append("YouTube: safe run-budget deferral; pending IDs retained")
            break
        hook = s.env[channel.webhook_secret].strip()
        if not WEBHOOK_RE.fullmatch(hook):
            ctx.report.append(f"YouTube {channel.key}: invalid dedicated webhook; no requests")
            continue
        route = webhook_fingerprint(hook)
        record = ledger.get(channel.key)
        if record is None and ctx.state.is_bootstrapped("youtube", channel.key):
            ctx.report.append(f"YouTube {channel.key}: missing established ledger held; no reinitialization")
            continue
        if record is not None and not _valid(record, channel, route):
            ctx.report.append(f"YouTube {channel.key}: ledger/route binding held; no source requests")
            continue
        if record and any(v["status"] in ("posting", "ambiguous") for v in record["videos"].values()):
            ctx.report.append(f"YouTube {channel.key}: uncertain delivery held; no retry or discovery")
            continue
        if repair_key == channel.key:
            if record:
                await _repair(ctx, channel, hook, record, repair_id)
            else:
                ctx.report.append(f"YouTube {channel.key}: repair refused; no baseline")
            continue
        api_key = s.env.get("YOUTUBE_API_KEY", "")
        try:
            discovery = await source.fetch_uploads(
                ctx.fetcher, channel, api_key, known=record["videos"] if record is not None else None,
                playlist_id=record.get("uploads_playlist_id") if record else None,
                deadline=ctx.candidate_deadline)
        except Exception:  # isolate read failure; never reflect credentials/raw responses
            discovery = source.Discovery(channel, None, "YouTube API request unavailable")
        if discovery.uploads is None:
            ctx.warnings.append(RetryableWarning(f"YouTube {channel.key}: {discovery.error or 'API unavailable'}; baseline unchanged"))
            if record is None:
                continue
            try:
                uploads = await source.fetch_pending(ctx.fetcher, api_key, channel, record["videos"],
                                                     deadline=ctx.candidate_deadline)
            except Exception:
                uploads = ()
                ctx.report.append(f"YouTube {channel.key}: pending API validation unavailable; IDs retained")
        else:
            uploads = discovery.uploads
            newest = max(uploads, key=lambda u: (u.published_ts, u.video_id), default=None)
            ctx.report.append(
                f"YouTube {channel.key}: API checked_ts={discovery.checked_ts} pages={discovery.pages} "
                f"observed_ids={discovery.observed_count} newest_id={newest.video_id if newest else 'none'} "
                f"newest_published_ts={newest.published_ts if newest else 'none'}; "
                "publication time is not first-availability time")
        observed_ts = discovery.checked_ts if discovery.checked_ts is not None else int(time.time())
        if record is None:
            record = {"channel_id": channel.channel_id, "route": route, "baseline": True,
                      "api_backend": source.BACKEND, "uploads_playlist_id": discovery.playlist_id,
                      "api_history_floor_ts": min((u.published_ts for u in uploads), default=ctx.now),
                      "videos": {u.video_id: {"status": "seeded" if u.ready else "pending",
                                             "published_ts": u.published_ts,
                                             **({} if u.ready else {"first_seen_ts": observed_ts})} for u in uploads}}
            ledger[channel.key] = record
            ctx.state.data["youtube"] = ledger
            ctx.state.mark_bootstrapped("youtube", channel.key)
            _save(ctx)
            ctx.report.append(f"YouTube {channel.key}: silently seeded existing API window; upcoming IDs remain pending")
            continue
        videos = record["videos"]
        floor = record.get("api_history_floor_ts", min((v["published_ts"] for v in videos.values()), default=ctx.now))
        fresh = [u for u in uploads if u.video_id not in videos]
        if len(videos) + len(fresh) > MAX_IDS:
            ctx.report.append(f"YouTube {channel.key}: ID capacity held; no eviction or POST")
            continue
        if discovery.uploads is not None:
            # Adopt the API without resetting receipts or notifying newly exposed old archive entries.
            record.update(api_backend=source.BACKEND, uploads_playlist_id=discovery.playlist_id,
                          api_history_floor_ts=floor)
        historical = 0
        for upload in fresh:
            archive = upload.ready and upload.published_ts < floor
            videos[upload.video_id] = {"status": "seeded" if archive else "pending",
                                       "published_ts": upload.published_ts, "first_seen_ts": observed_ts}
            historical += int(archive)
        ready_ids = {u.video_id for u in uploads if u.ready}
        if historical:
            ctx.report.append(f"YouTube {channel.key}: archived {historical} API IDs older than retained history floor={floor}; no backfill")
        ctx.report.append(f"YouTube {channel.key}: new={len(fresh)} "
                          f"pending={sum(v['status'] == 'pending' for v in videos.values())}")
        _save(ctx)
        for vid, row in sorted(videos.items(), key=lambda pair: (pair[1]["published_ts"], pair[0])):
            if row["status"] != "pending" or posted >= MAX_POSTS:
                continue
            if ctx.candidate_deadline is not None and time.monotonic() + 40 >= ctx.candidate_deadline:
                break
            if row["published_ts"] > ctx.now + 3600:
                continue
            if vid not in ready_ids:
                ctx.report.append(f"YouTube {channel.key}: {vid} not public/ready in API; pending retained")
                continue
            if s.dry_run:
                ctx.report.append(f"YouTube {channel.key}: would post {vid}; no send/save")
                posted += 1
                continue
            row["status"] = "posting"
            _save(ctx)
            result = await ctx.webhook.send_plain(hook, _payload(channel, vid))
            posted += 1
            if result.ok and not result.ambiguous and re.fullmatch(r"[0-9]{1,32}", str(result.message_id or "")):
                row.update(status="posted", message_id=result.message_id, posted_ts=int(time.time()))
                _save(ctx)
                observed = row.get("first_seen_ts")
                queue_age = max(0, row["posted_ts"] - observed) if type(observed) is int else "unknown"
                publication_age = max(0, row["posted_ts"] - row["published_ts"])
                ctx.report.append(f"YouTube {channel.key}: posted {vid}; posted_ts={row['posted_ts']} "
                                  f"publication_to_confirmation_s={publication_age} "
                                  f"first_seen_to_confirmation_s={queue_age}")
            elif not result.ambiguous and result.status in (0, 400, 401, 403, 404, 429):
                row["status"] = "pending"
                _save(ctx)
                ctx.report.append(f"YouTube {channel.key}: definite rejection; pending ID retained")
                break
            else:
                row["status"] = "ambiguous"
                _save(ctx)
                ctx.errors.append(f"YouTube {channel.key}: delivery unconfirmed; retain shared hold and inspect before retry")
                return
