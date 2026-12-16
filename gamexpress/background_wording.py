"""Owner-scoped same-message wording repair; no discovery, backfill or POST.

The owner supplied this receipt and message capture. Normal live maintenance may
inspect it after deployment; an exact route/receipt/body match is required. A
persisted claim precedes PATCH. Failed/unknown PATCHes are held for review, never
retried automatically. No live request is made by preview/test/dry-run paths.
"""
from __future__ import annotations

import copy

from .cards import maintenance_payload
from .discord import webhook_fingerprint
from .models import RetryableWarning
from .state import stable_hash

MESSAGE_ID = "1582711608533188632"
WEBHOOK_ID = "1548224352686968922"
OBSERVED_AT = 1797418237
MEDIA_URL = ("https://launcher-webstatic.hoyoverse.com/launcher-public/2026/12/16/"
             "582bd9b48d13ca7bcc5efbc49a73ae05_5246673539034653075.webm")
OLD_NOTE = "\n-# Phase 2 labels a newly observed launcher background; version associated from timing, not officially confirmed"
CHECK_LIMIT = 3


def _normalized(value):
    """Ignore only Discord/UI response metadata and absent-value defaults.

    Emoji IDs, all content/URLs and any unexpected semantic fields are retained,
    so a manual content/media/layout change causes a hold, not an overwrite.
    """
    if isinstance(value, list):
        return [_normalized(v) for v in value]
    if not isinstance(value, dict):
        return value
    ignored = {"_key"}
    if "type" in value:
        ignored.add("id")  # component ID, never an emoji ID
    if "url" in value and any(k in value for k in ("proxy_url", "content_type", "width", "height")):
        # GET adds unfurled-media processing/cache metadata after publication.
        # These fields cannot alter the source URL, gallery layout or emoji IDs.
        ignored.update(("proxy_url", "content_type", "width", "height", "id", "flags",
                        "loading_state", "placeholder", "placeholder_version", "content_scan_metadata"))
    return {k: _normalized(v) for k, v in value.items() if k not in ignored
            and v is not None and not (k == "spoiler" and v is False)}


def repair_payload(game, message):
    """Return only an exact old/new captured-card match; None refuses the edit."""
    if (game.key != "genshin" or not isinstance(message, dict)
            or message.get("id") != MESSAGE_ID or message.get("webhook_id") != WEBHOOK_ID
            # CROSSPOSTED(1) is server-managed on announcement-channel messages.
            # Author only IS_COMPONENTS_V2 in PATCH; never set/clear publication.
            or type(message.get("flags")) is not int or message.get("flags") not in (32768, 32769)
            or message.get("attachments")
            or message.get("content") or message.get("embeds")):
        return None
    new = maintenance_payload(game, "7.3", "background", start_ts=OBSERVED_AT, media_url=MEDIA_URL)
    old = copy.deepcopy(new)
    old["components"][0]["components"][0]["content"] = new["components"][0]["components"][0]["content"].replace(
        "New Dynamic Background", "Phase 2 Dynamic Background")
    old["components"][0]["components"][2]["content"] += OLD_NOTE
    current = _normalized(message.get("components"))
    if current not in (_normalized(old["components"]), _normalized(new["components"])):
        return None
    return new


async def repair(ctx, game, hook, record, *, ephemeral):
    """Bounded inspection; one claimed silent PATCH, only for the authorized ID."""
    if (ephemeral or ctx.settings.dry_run or ctx.settings.test_mode or ctx.settings.force_webhook
            or not ctx.active or "maintenance" not in ctx.settings.features
            or game.key not in ctx.settings.maintenance_games or game.key != "genshin"):
        return
    fp = stable_hash([webhook_fingerprint(hook), hook.partition("?")[2]])
    if record.get("route") != fp:
        return
    entries = record.get("observed_background_posts") or {}
    matching = [e for e in entries.values() if isinstance(e, dict) and e.get("message_id") == MESSAGE_ID]
    if len(matching) != 1:
        return
    row = matching[0]
    if (row.get("status") != "posted" or row.get("version") != "7.3"
            or row.get("observed_at") != OBSERVED_AT or row.get("media_url") != MEDIA_URL):
        return
    check = record.setdefault("background_wording_repair", {})
    if check.get("status") or check.get("checks", 0) >= CHECK_LIMIT:
        return
    check["checks"] = check.get("checks", 0) + 1
    ctx.state.save()  # bounded GET budget is durable before any Discord request
    message = await ctx.webhook.fetch(hook, MESSAGE_ID)
    payload = repair_payload(game, message)
    if payload is None:
        # This branch has made only a GET: no claim, POST or PATCH. Refusal is
        # bounded and safe to revisit; it must not hold every live feature.
        reason = "message unavailable" if message is None else "message did not match reviewed body"
        ctx.warnings.append(RetryableWarning(f"GI background wording: {reason}; no edit"))
        return
    if _normalized(message["components"]) == _normalized(payload["components"]):
        check["status"] = "already-current"
        ctx.state.save()
        return
    check.update(status="claimed", message_id=MESSAGE_ID, claimed_at=ctx.now)
    ctx.state.save()  # never PATCH unless the claim is durable
    result = await ctx.webhook.edit(hook, MESSAGE_ID, payload)
    check["status"] = "edited" if result.ok else "unconfirmed"
    ctx.state.save()
    if not result.ok:
        ctx.warnings.append("GI background wording: PATCH unconfirmed; held for review, no retry")
    ctx.report.append(f"GI background wording: same-message PATCH {check['status']}; no repost")
