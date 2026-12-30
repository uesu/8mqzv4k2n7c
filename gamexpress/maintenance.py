"""Independent fourth feature: Pre-Load Started, Maintenance Started and Servers Live announcements.

Design guarantees:
  * On by default (`MAINTENANCE_ENABLED=0` opts out) and per-game opt-in through
    `MAINTENANCE_GAMES` (empty = no game active, so an unconfigured install does nothing),
    dedicated per-game webhooks (`DISCORD_WEBHOOK_MAINTENANCE_<GAME>`), and optional shared
    pings (`PING_MAINTENANCE` for preload/start; independently opt-in
    `PING_SERVERS_LIVE` for Servers Live).
  * Works with or without schedule, codes, or news enabled, keeping the existing 5-minute
    `cron-job.org` cadence unchanged.
  * Precedence: official notices/tweets > explicit `config/overrides.json` entries > persisted
    first-observed launcher pre-download signal (explicitly labelled observed, never moving `now`)
    > documented cadence predictions (never invented for HNA or unknown maintenance end times).
  * Separate `preload`, `maintenance` and `live` state records per `(game, version)` with silent
    seeding on first enable / upgrade so settled historical versions never repost.
  * `live` (the third card, "Servers Live") is never clock-derived: it posts only on the publisher's
    completion notice / tweet (`maint_completed_ts`, provenance `official`) or, for HoYoPlay games,
    on the `getGlobalApplicationMaintenance` flag flipping `object -> null` after it was seen set
    for that version (provenance `observed`; the card says so until an official notice upgrades
    it). Both are accepted only inside `[maint_start_ts + LIVE_MIN_DOWNTIME_S, maint_start_ts +
    LIVE_WINDOW_S]`, and the posted Maintenance Started card has its End Time corrected to the
    actual reopening moment through the existing timing-correction budget (`end_actual`).
  * Structured version-verified media selection with priority:
      1. Matching-version launch video
      2. Matching-version launch artwork / WebP; for Kuro launchers (WuWa) the
         version's official "Update Maintenance Notice" article art (Feature 3) —
         every version's notice title carries its version and posts days before
         pre-load, so the ladder climbs to version art early
      3. Kuro ladder: reviewed override, program pin, qualifying schedule or
         Special Program artwork (other launchers keep Priority 4 numbering)
      4. Reviewed override, program pin, qualifying schedule or Special Program
         artwork for non-Kuro launchers; Kuro omits here
      5. Omit gallery cleanly for non-Kuro launchers (Kuro omits at tier 4)
    Kuro launcher carousel slides are no longer media sources: their
    `carouselNotes` labelling is publisher-controlled and unreliable (4.0's
    slide read "4.0H5活动"), while the maintenance-notice title pattern is
    exact for every version from 1.1 through 4.0.
    HoYoPlay pairs up to two distinct, verified, same-snapshot launch videos;
    Kuro joins that dual-video family through `_kuro_concurrent_video` (a
    second version-matched launcher slot video, e.g. collab-era dual
    backgrounds). Missing second galleries can be appended inside the existing
    bounded edit window.
    Independent tier-one KV companions precede the retained videos, without
    changing their primary/secondary identity or legacy primary tier numbers.
    With no verified KV, the existing program/notice-art fallback ladder remains;
    with no verified media at all the card carries on without a gallery.
  * Launch/version identity is separated from selected media tier:
      - Matching-version launch video upgrades an initial artwork/fallback post silently via
        webhook `PATCH` inside `LATE_MEDIA_EDIT_WINDOW_S` (`24 h`) without reposting or re-pinging.
      - Except for locked ZZZ/Endfield tier-1 videos, expiring/unusable selected media supports
        corroborated same-asset signed URL renewal (never bare host/path equality alone) or fallback /
        omitted media within `LATE_MEDIA_EDIT_WINDOW_S` (`24 h`), capped at `MAX_LATE_MEDIA_ATTEMPTS = 3`
        consecutive failed `PATCH` attempts (reset on `res.ok`) and `MAX_LATE_EDITS = 6` total
        succeeded `PATCH` updates per posted milestone.
      - Failed edits never persist false replacement state or emit duplicate announcements.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

from . import background_wording, launch_kv, nte_maintenance, schedule
from .cards import maintenance_payload, safe_url
from .config import CONFIG_DIR, Game
from .discord import webhook_fingerprint
from .http import NTE_REVIEWED_VIDEO, NTE_REVIEWED_VIDEO_SHA256, Probe
from .media import twimg_orig, upgrade
from .models import RetryableWarning
from .sources import (
    endfield_launcher_mirror,
    hoyolab,
    kuro,
    launcher,
    new_schedule,
    nte_launcher,
    nte_official,
    silver_launcher,
)
from .state import stable_hash, timing_notice_key
from .textutil import find_version, version_key

log = logging.getLogger("gamexpress.maintenance")

ACTIVE_WINDOW_S = 12 * 3600           # deliver announcements within 12h of milestone start
LATE_MEDIA_EDIT_WINDOW_S = 24 * 3600  # post-delivery check/edit window: 24h (86,400s) from posted_at
MAX_LATE_MEDIA_ATTEMPTS = 3           # max consecutive failed PATCH attempts (`edit_attempts`, reset on res.ok)
MAX_LATE_EDITS = 6                    # hard cap on total succeeded silent PATCH updates (`edit_count`)
LAUNCH_MEDIA_MAX_AFTER_S = 7 * 86400  # >7d after maintenance start belongs to mid-patch / Phase II
LAUNCH_MEDIA_MAX_BEFORE_S = 11 * 86400  # allows -10d Special Program Friday uploads, rejects -14d Phase II
LIVE_WINDOW_S = 24 * 3600             # a "Servers Live" signal is believed only within 24h of maintenance start
LIVE_MIN_DOWNTIME_S = 20 * 60         # ... and never in the first 20 minutes (gateway flag still settling)
MILESTONE_KINDS = ("preload", "maintenance", "live")

_CDN_DATE_RE = re.compile(r"/(20\d{2})[/-]?(0[1-9]|1[0-2])[/-]?(0[1-9]|[12]\d|3[01])/")
_VIDEO_EXT_RE = re.compile(r"\.(?:mp4|webm)(?:[?#]|$)", re.I)


def _program_pins() -> dict:
    path = CONFIG_DIR / "program_announcements.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _asset_upload_ts(url: str) -> int | None:
    """Extract embedded UTC date timestamp `/YYYY/MM/DD/` from CDN paths when present."""
    m = _CDN_DATE_RE.search(url or "")
    if not m:
        return None
    try:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 12, 0, tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _auth_key_expiry(url: str) -> int | None:
    """Parse `<unix_expiry>-...` from Kuro/CDN `auth_key` query parameter without stripping it."""
    if not url or "auth_key=" not in url:
        return None
    params = parse_qs(urlsplit(url).query, keep_blank_values=True)
    raw_list = params.get("auth_key") or []
    if not raw_list:
        return None
    head = raw_list[0].split("-", 1)[0].strip()
    if head.isdigit() and len(head) >= 9:
        return int(head)
    return None


def _canonical_url_locator(url: str) -> str:
    p = urlsplit(url or "")
    if not p.scheme or not p.hostname or not p.path:
        return ""
    return f"{p.scheme.lower()}://{p.hostname.lower()}{p.path}"


def _same_url_locator(url_a: str, url_b: str) -> bool:
    """True when scheme, host, and path match (necessary, NEVER sufficient on its own)."""
    loc_a = _canonical_url_locator(url_a)
    return bool(loc_a and loc_a == _canonical_url_locator(url_b))


def _record_seen_media(versions_state: dict | None, owner_version: str, urls: list[str]) -> bool:
    """Record canonical asset locators observed for `owner_version` to prevent bleed into later patches."""
    if not isinstance(versions_state, dict) or not owner_version or version_key(owner_version) == (0, 0):
        return False
    vstate = versions_state.setdefault(owner_version, {})
    seen = list(vstate.get("seen_media") or [])
    changed = False
    for u in urls:
        loc = _canonical_url_locator(u)
        if loc and loc not in seen:
            seen.append(loc)
            changed = True
    if changed:
        vstate["seen_media"] = seen[-12:]
    return changed


def _dated_inside_launch_window(
    url: str,
    *,
    preinstall_ts: int | None,
    maint_start_ts: int | None,
    upload_ts: int | None = None,
) -> bool:
    """True only when the asset carries a date and that date lies inside this launch's window.

    This is a launch-window heuristic, not proof that an asset belongs to a version;
    an undated path cannot satisfy it.
    """
    if upload_ts is None:
        upload_ts = _asset_upload_ts(url)
    if upload_ts is None:
        return False
    anchor_early = preinstall_ts or maint_start_ts
    anchor_maint = maint_start_ts or preinstall_ts
    if not anchor_early or not anchor_maint:
        return False
    return anchor_early - LAUNCH_MEDIA_MAX_BEFORE_S <= upload_ts <= anchor_maint + LAUNCH_MEDIA_MAX_AFTER_S


def _url_used_by_prior_version(
    url: str,
    version: str,
    versions_state: dict | None,
    *,
    preinstall_ts: int | None = None,
    maint_start_ts: int | None = None,
    upload_ts: int | None = None,
) -> bool:
    """Return True when `url`'s canonical locator was already locked or observed on an earlier version.

    A `launch_media` lock (media an earlier card actually carried) always counts. A bare `seen_media`
    observation does NOT when the asset is dated inside THIS launch's window: the date is evidence,
    the observation was a guess made before this launch had a `pre` (HSR 4.7: the `2026/11/06`
    launcher assets were filed under 4.6 at the 14:00 pre-load run, three days before 4.7 opened).
    """
    if not isinstance(versions_state, dict):
        return False
    loc = _canonical_url_locator(url)
    if not loc:
        return False
    provably_ours = _dated_inside_launch_window(
        url, preinstall_ts=preinstall_ts, maint_start_ts=maint_start_ts, upload_ts=upload_ts
    )
    cur_key = version_key(version)
    for other_ver, other_state in versions_state.items():
        if not isinstance(other_state, dict) or version_key(other_ver) >= cur_key:
            continue
        lock = other_state.get("launch_media") if isinstance(other_state.get("launch_media"), dict) else {}
        retained_kvs = [url for kind in ("preload", "maintenance", "live")
                        for url in (other_state.get(kind) or {}).get("kv_media_urls", [])]
        for prev in (lock.get("video"), lock.get("artwork"), *retained_kvs):
            if prev and _canonical_url_locator(str(prev)) == loc:
                return True
        if provably_ours:
            continue
        for prev in other_state.get("seen_media") or []:
            if prev and _canonical_url_locator(str(prev)) == loc:
                return True
    return False


def _version_kv_receipts(vstate: dict, kind: str) -> list[str]:
    """This version's delivered KV receipts, ready for launch_kv.select's `retained`.

    Every milestone kind may carry KV art a sibling card already shipped (the
    preload's pair is the maintenance card's pair), so a card whose own list is
    short inherits the version's receipts instead of dropping companions the
    siblings display. Sibling order (preload first) keeps galleries identical;
    this card's own first receipt is hoisted when it would otherwise fall out
    of the retained pair, so a URL delivered on THIS card never rotates off it.
    """
    version_urls: list[str] = []
    seen: set[str] = set()
    for slot in ("preload", "maintenance", "live"):
        for url in ((vstate.get(slot) or {}).get("kv_media_urls") or []):
            if isinstance(url, str) and url and url not in seen:
                seen.add(url)
                version_urls.append(url)
    own = (vstate.get(kind) or {}).get("kv_media_urls") or []
    first_own = own[0] if own and isinstance(own[0], str) and own[0] else ""
    if first_own and first_own not in version_urls[:2]:
        hoisted = [first_own]
        for url in version_urls:
            if url not in hoisted:
                hoisted.append(url)
        return hoisted
    return version_urls


def _build_asset_meta(
    url: str,
    version: str,
    *,
    explicit_version_link: bool = False,
    extra: dict | None = None,
) -> dict:
    """Assemble structured identity metadata binding `url` to a concrete version/asset."""
    raw = dict(extra or {})
    path_ver = find_version(urlsplit(url or "").path) or ""
    upload_ts = _asset_upload_ts(url)
    meta = {
        "version": str(raw.get("version") or version or "").strip(),
        "full_version": str(raw.get("full_version") or "").strip(),
        "hash": str(raw.get("hash") or "").strip(),
        "bg_hash": str(raw.get("bg_hash") or "").strip(),
        "size": str(raw.get("size") or "").strip(),
        "asset_id": str(raw.get("asset_id") or "").strip(),
        "slot": str(raw.get("slot") or "").strip(),
        "path_version": path_ver if path_ver == version else "",
        "explicit_link": bool(explicit_version_link or raw.get("explicit_link")),
        "upload_ts": int(upload_ts) if upload_ts is not None else 0,
    }
    return {k: v for k, v in meta.items() if v}


def _corroborated_same_asset(
    cand_url: str,
    cand_meta: dict,
    locked_url: str,
    locked_meta: dict,
    expected_version: str,
) -> bool:
    """Return True ONLY when a renewed URL is corroborated as the exact same launch asset.

    Host + pathname equality is required, never sufficient by itself: mutable publisher
    background paths (e.g. generic Kuro `bg.mp4`) can serve new bytes in Phase II or later
    versions. Renewal is approved only when:
      1. `scheme + host + path` match `locked_url`.
      2. Version matches `expected_version` and zero metadata fields conflict with `locked_meta`.
      3. At least one positive asset binder corroborates identity (`hash`, `bg_hash`, `asset_id`,
         version-stamped path `/3.7/...`, matching CDN upload date path `/YYYY/MM/DD/`,
         `explicit_link` version tag, or matching `full_version` + `size`).
    """
    if not _same_url_locator(cand_url, locked_url):
        return False
    c_ver = str(cand_meta.get("version") or "")
    l_ver = str(locked_meta.get("version") or expected_version)
    if c_ver != expected_version or l_ver != expected_version:
        return False

    # Any conflicting binding attribute immediately disqualifies renewal.
    for key in ("full_version", "hash", "bg_hash", "size", "asset_id", "upload_ts", "path_version"):
        lv = locked_meta.get(key)
        cv = cand_meta.get(key)
        if lv and cv and lv != cv:
            return False
        # If the locked asset had an explicit content hash or asset_id and the candidate dropped
        # or changed it, refuse to assume the bytes stayed identical on a mutable path.
        if key in ("hash", "bg_hash", "asset_id") and lv and not cv:
            return False

    if cand_meta.get("hash") and cand_meta.get("hash") == locked_meta.get("hash"):
        return True
    if cand_meta.get("bg_hash") and cand_meta.get("bg_hash") == locked_meta.get("bg_hash"):
        return True
    if cand_meta.get("asset_id") and cand_meta.get("asset_id") == locked_meta.get("asset_id"):
        return True
    if cand_meta.get("path_version") == expected_version:
        return True
    if cand_meta.get("upload_ts") and cand_meta.get("upload_ts") == locked_meta.get("upload_ts"):
        return True
    if cand_meta.get("explicit_link") and locked_meta.get("explicit_link"):
        return True
    return bool(
        cand_meta.get("full_version")
        and cand_meta.get("size")
        and cand_meta.get("full_version") == locked_meta.get("full_version")
        and cand_meta.get("size") == locked_meta.get("size")
    )


def _is_video_url(url: str) -> bool:
    return bool(_VIDEO_EXT_RE.search(url or ""))


def _is_launch_window_compatible(
    url: str,
    *,
    now: int,
    preinstall_ts: int | None,
    maint_start_ts: int | None,
    explicit_version_link: bool = False,
    upload_ts: int | None = None,
) -> bool:
    """Reject stale prior-patch backgrounds and Phase II mid-patch background swaps.

    The upload date comes from the CDN path (`/YYYY/MM/DD/`) or, for undated paths, from the
    `upload_ts` the caller learned elsewhere (Kuro: the CDN `Last-Modified` header).
    """
    if upload_ts is None:
        upload_ts = _asset_upload_ts(url)
    anchor_early = preinstall_ts or maint_start_ts
    anchor_maint = maint_start_ts or preinstall_ts
    if upload_ts is not None:
        if anchor_maint and upload_ts > anchor_maint + LAUNCH_MEDIA_MAX_AFTER_S:
            return False
        if not explicit_version_link and anchor_early and upload_ts < anchor_early - LAUNCH_MEDIA_MAX_BEFORE_S:
            return False
    elif not explicit_version_link and maint_start_ts and now > maint_start_ts + LAUNCH_MEDIA_MAX_AFTER_S:
        return False
    return True


def _upcoming_launch_version(plans: dict, live: str, now: int) -> str:
    """Lowest version above `live` whose launch window (-11d pre-load .. +7d maintenance) contains `now`."""
    live_key = version_key(live) if live else (0, 0)
    found = ""
    for ver, plan in plans.items():
        if not isinstance(plan, dict) or version_key(ver) <= live_key:
            continue
        start_ts = plan.get("maint_start_ts")
        early = plan.get("preinstall_ts") or start_ts
        if not start_ts or not early:
            continue
        if early - LAUNCH_MEDIA_MAX_BEFORE_S <= now <= start_ts + LAUNCH_MEDIA_MAX_AFTER_S and (
            not found or version_key(ver) < version_key(found)
        ):
            found = ver
    return found


def _kuro_background_window_open(plans: dict, vinfo: dict, now: int) -> bool:
    """Poll the global Kuro launcher background only while a launch is near (0 requests mid-patch)."""
    if vinfo.get("pre"):
        return True
    return bool(_upcoming_launch_version(plans, str(vinfo.get("live") or ""), now))


def _background_video_ok(background: object) -> bool:
    """Feed-bound video (peebify `?v=` digest) or publisher-media bound to a vault digest."""
    if not isinstance(background, dict):
        return False
    if nte_launcher.valid_video(background.get("video"), background.get("sha256")):
        return True
    return (background.get("source") == "official-vault"
            and nte_official.valid_vault_url(background.get("video"), background.get("sha256")))


def _background_image_ok(background: object) -> bool:
    if not isinstance(background, dict):
        return False
    if nte_launcher.valid_image(background.get("image"), background.get("image_sha256")):
        return True
    return (background.get("source") == "official-vault"
            and nte_official.valid_vault_url(background.get("image"), background.get("image_sha256")))


def _nte_background_observation(record: dict, background: dict | None, now: int) -> bool:
    """Track feed content hashes, rather than mutable mirror pathnames."""
    if not _background_video_ok(background):
        return False
    digest = background["sha256"]
    memo = record.get("nte_background") if isinstance(record.get("nte_background"), dict) else {}
    last = memo.get("last_seen")
    if type(last) is not int or last <= 0 or last > now:
        memo = {}
    if memo.get("sha256") == digest:
        if memo.get("video") != background["video"]:
            return False  # same hash at a different URL is not a new version
        if now - memo["last_seen"] >= 6 * 3600:
            memo["last_seen"] = now
            return True
        return False
    history = memo.get("history") if isinstance(memo.get("history"), list) else []
    history = [v for v in history if isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)][-23:]
    previous = memo.get("sha256")
    reused = digest in history or digest == previous
    if isinstance(previous, str) and re.fullmatch(r"[0-9a-f]{64}", previous) and previous not in history:
        history.append(previous)
    previous_image = memo.get("image_sha256")
    image_history = memo.get("image_history") if isinstance(memo.get("image_history"), list) else []
    image_history = [v for v in image_history if isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)][-23:]
    image_changed = (_background_image_ok(memo)
                     and _background_image_ok(background)
                     and previous_image != background.get("image_sha256")
                     and background.get("image_sha256") not in image_history)
    if _background_image_ok(memo) and previous_image not in image_history:
        image_history.append(previous_image)
    record["nte_background"] = {**background, "first_seen": now, "last_seen": now,
                                "previous_seen": memo.get("last_seen") or 0, "image_changed": image_changed,
                                "image_history": image_history[-24:],
                                "reused": reused, "history": history[-24:], "owner": ""}
    return True


def _nte_background_owner(record: dict, plans: dict, now: int) -> bool:
    """Associate one recent feed change with a unique official launch, as an inference.

    Bounds are evidence-based (NTE 1.6, prod memo 2026-12-24): the launcher feed
    change was first detected 43.5 h after maintenance start, and the previous
    good poll was 67 h before that detection (fetch/persistence lag). So the
    witnessed-change recency and the association-retry window are 7 days, and
    the post-start tail is 4 days — still far inside the next launch (the next
    official window cannot overlap), with uniqueness, official-provenance,
    no-hold and not-reused guards unchanged.
    """
    memo = record.get("nte_background")
    if not isinstance(memo, dict) or memo.get("owner") or memo.get("reused"):
        return False
    first, previous = memo.get("first_seen"), memo.get("previous_seen")
    if (not _background_video_ok(memo)
            or type(first) is not int or type(previous) is not int or previous <= 0 or first <= previous
            or first - previous > 7 * 86400 or not 0 <= now - first <= 7 * 86400):
        return False
    matches = []
    for ver, plan in plans.items():
        if not isinstance(ver, str) or version_key(ver) == (0, 0) or not isinstance(plan, dict):
            continue
        start, pre = plan.get("maint_start_ts"), plan.get("preinstall_ts")
        if type(start) is not int or plan.get("maint_provenance") != "official" or plan.get("timing_hold"):
            continue
        earliest = max(start - 2 * 86400, pre - 6 * 3600) if type(pre) is int and pre <= start else start - 2 * 86400
        if earliest <= first <= start + 4 * 86400:
            matches.append(ver)
    if len(matches) != 1:
        return False
    memo["owner"] = matches[0]
    memo["association"] = "observed-feed-change-and-official-launch-window"
    return True


def _media_vault_webhook(ctx) -> str | None:
    """The DISCORD_WEBHOOK_MEDIA_VAULT secret, shape-checked; unset means vault off."""
    import os as _os

    from .discord import WEBHOOK_RE

    candidates = [getattr(ctx.settings, "media_vault_webhook", None)]
    env = getattr(ctx.settings, "env", None)
    if isinstance(env, dict):
        candidates.append(env.get("DISCORD_WEBHOOK_MEDIA_VAULT"))
    candidates.append(_os.environ.get("DISCORD_WEBHOOK_MEDIA_VAULT"))
    for cand in candidates:
        if isinstance(cand, str) and cand and WEBHOOK_RE.match(cand):
            return cand
    return None


def _bot_token(ctx) -> str | None:
    """DISCORD_BOT_TOKEN (read-only message fetch re-signs vault URLs); unset = no refresh."""
    import os as _os

    candidates = [getattr(ctx.settings, "discord_bot_token", None)]
    env = getattr(ctx.settings, "env", None)
    if isinstance(env, dict):
        candidates.append(env.get("DISCORD_BOT_TOKEN"))
    candidates.append(_os.environ.get("DISCORD_BOT_TOKEN"))
    for cand in candidates:
        if isinstance(cand, str) and cand.strip():
            return cand.strip()
    return None


def _vault_entry_expired(entry: dict, now: int) -> bool:
    """Signed vault URLs live ~24 h (live probe: bare URL 404s). Refresh with margin."""
    expiry = nte_official.vault_expiry(entry.get("url"))
    return expiry == 0 or now >= expiry - 3600


_VAULT_REFRESH_BACKOFF_SECONDS = 6 * 3600


async def _vault_discover_message_id(ctx, channel_id: str, attachment_id: str,
                                     filename: object) -> str | None:
    """Real message id for a legacy ledger entry (no stamped ``message_id``).

    The CDN URL's second path segment is the attachment id, not the message
    id (live probe 2026-12-29: channel-listed messages carry different ids
    and only the listed id fetches HTTP 200; the attachment id 404s
    ``10008 Unknown Message`` under both webhook and bot credentials). One
    bounded bot-token channel list (newest 100) matched on attachment
    filename + attachment-id path recovers it. Best-effort: any failure
    returns None and the caller falls back to the attachment id — the
    pre-fix behavior, never worse than today.
    """
    token = _bot_token(ctx)
    get_json = getattr(ctx.fetcher, "get_json", None)
    if not token or not callable(get_json):
        return None
    try:
        listing = await get_json(
            f"https://discord.com/api/v10/channels/{channel_id}/messages?limit=100",
            source="nte-vault-refresh", headers={"Authorization": f"Bot {token}"}, timeout=15)
    except Exception as exc:  # noqa: BLE001 — discovery is best-effort legacy recovery
        log.info("vault discovery: channel list raised %s", type(exc).__name__)
        return None
    if not isinstance(listing, list):
        # The fetcher already logged the HTTP status; this label marks that
        # discovery (not the later fetch paths) is what failed.
        log.info("vault discovery: channel list unavailable")
        return None
    for message in listing:
        if not isinstance(message, dict):
            continue
        atts = message.get("attachments")
        att = atts[0] if isinstance(atts, list) and atts else None
        if not isinstance(att, dict):
            continue
        att_ids = nte_official.vault_ids(att.get("url"))
        if att_ids is not None and att_ids[0] == channel_id and att_ids[1] == attachment_id \
                and att.get("filename") == filename:
            mid = message.get("id")
            if isinstance(mid, str) and re.fullmatch(r"[0-9]{1,32}", mid):
                log.info("vault discovery: recovered legacy message id for %s", filename)
                return mid
    log.info("vault discovery: no matching message on the newest page for %s", filename)
    return None


async def _vault_refresh_entry(ctx, record: dict, publisher_sha: str) -> dict | None:
    """Re-sign an expired ledger URL by re-reading its vault message; None keeps the old URL.

    Primary path: the media-vault webhook re-reads its own message
    (``DiscordClient.fetch``) — the webhook that uploaded the file can fetch it
    back with a freshly signed attachment URL, no bot guild membership or
    channel permission involved. Fallback: the bot-token channel fetch, for
    the case where the webhook has been rotated since the upload. A failed
    attempt on every available path (e.g. HTTP 403 when the bot cannot read
    the vault channel) stamps ``refresh_failed_at`` on the ledger entry and
    backs off for ``_VAULT_REFRESH_BACKOFF_SECONDS`` instead of re-trying —
    and re-logging — on every monitor run. The stamp lives in the ledger entry
    itself, so both callers' ledger-change detection persists it. An entry
    whose uploading webhook no longer matches the configured secret's webhook
    id (fingerprint drift) skips the doomed webhook re-read and goes straight
    to the bot fallback — that fallback is exactly the rotation-recovery path,
    so drift must never short-circuit past it. Token rotation under the same
    webhook id is not covered here and surfaces via the redacted Discord
    error code in the re-read failure log instead.
    Re-reads target the entry's stamped ``message_id`` (see ``_vault_upload``);
    legacy entries without one recover it via ``_vault_discover_message_id``
    because the CDN URL path segment is the attachment id, not the message id.
    """
    ledger = record.get("media_vault") if isinstance(record.get("media_vault"), dict) else {}
    entry = ledger.get(publisher_sha)
    if not isinstance(entry, dict):
        return None
    ids = nte_official.vault_ids(entry.get("url"))
    if ids is None:
        return None
    failed_at = entry.get("refresh_failed_at")
    if type(failed_at) is int and 0 <= ctx.now - failed_at < _VAULT_REFRESH_BACKOFF_SECONDS:
        return None  # recent failed attempt: keep the stale URL, skip the API call

    def _fresh_attachment(message: object) -> tuple[dict | None, str]:
        """(attachment, "") when the reply carries a usable fresh URL, else (None, reason).

        Reasons are fixed labels only — replies and signed URLs never reach the log,
        so a rejection can be diagnosed from run logs without leaking either.
        """
        attachments = message.get("attachments") if isinstance(message, dict) else None
        att = attachments[0] if isinstance(attachments, list) and attachments else None
        if not isinstance(att, dict):
            return None, "no-attachment"
        if att.get("filename") != entry.get("filename"):
            return None, "filename-mismatch"
        fresh = att.get("url")
        if not isinstance(fresh, str) or not nte_official.valid_vault_url(fresh, entry.get("served_sha256")):
            return None, "url-invalid"
        return att, ""

    attempted = False
    fresh_att = None
    webhook_fetch = getattr(getattr(ctx, "webhook", None), "fetch", None)
    webhook_url = _media_vault_webhook(ctx)
    stored_fp = entry.get("webhook_fp")
    webhook_drifted = bool(isinstance(stored_fp, str) and stored_fp and webhook_url
                           and webhook_fingerprint(webhook_url) != stored_fp)
    if webhook_drifted:
        # The configured media-vault webhook is not the webhook that uploaded
        # this file: its re-read can only fail (the messages belong to another
        # webhook), so skip that path — but still run the bot fallback below,
        # which is exactly the rotation-recovery path. Entries uploaded before
        # fingerprinting carry no stored fp and simply refresh as before.
        log.info("vault refresh: media-vault webhook changed since upload "
                 "(fingerprint mismatch); skipping webhook re-read, bot fallback only — "
                 "re-copy DISCORD_WEBHOOK_MEDIA_VAULT from Discord if the bot path also fails")
    # Resolve the REAL message id: ids[1] from the CDN URL is the attachment
    # id, which fetches 404 (10008) under both credentials (live probe
    # 2026-12-29). Stamped at upload for new entries; legacy entries discover
    # it once via a bot channel list and persist it back onto the entry (the
    # mutation rides the same ledger-change persistence as the backoff stamp).
    message_id = entry.get("message_id")
    if not (isinstance(message_id, str) and re.fullmatch(r"[0-9]{1,32}", message_id)):
        message_id = await _vault_discover_message_id(ctx, ids[0], ids[1], entry.get("filename"))
        if message_id is not None:
            entry["message_id"] = message_id
    target_id = message_id or ids[1]
    if callable(webhook_fetch) and webhook_url and not webhook_drifted:
        attempted = True
        try:
            message = await webhook_fetch(webhook_url, target_id)
        except Exception as exc:  # noqa: BLE001 — best-effort; bot fetch below may still work
            log.info("vault refresh: webhook re-read raised %s", type(exc).__name__)
            message = None
        if isinstance(message, dict):
            if str(message.get("id") or "") == target_id:
                fresh_att, reason = _fresh_attachment(message)
                if fresh_att is None:
                    log.info("vault refresh: webhook re-read rejected (%s)", reason)
            else:
                log.info("vault refresh: webhook re-read id mismatch")
        # A None/non-dict reply already logged its HTTP status (or exception) inside
        # DiscordClient.fetch; logging it again here would only duplicate that line.
    if fresh_att is None:
        token = _bot_token(ctx)
        get_json = getattr(ctx.fetcher, "get_json", None)
        if token and callable(get_json):
            attempted = True
            try:
                message = await get_json(
                    f"https://discord.com/api/v10/channels/{ids[0]}/messages/{target_id}",
                    source="nte-vault-refresh", headers={"Authorization": f"Bot {token}"}, timeout=15)
            except Exception as exc:  # noqa: BLE001 — refresh is best-effort; stale URL then fails closed at verify
                log.info("vault refresh: bot fetch raised %s", type(exc).__name__)
                message = None
            fresh_att, reason = _fresh_attachment(message)
            if fresh_att is None and isinstance(message, dict):
                # HTTP-level failures already logged their status via the fetcher;
                # this covers a 200 reply whose attachment is unusable.
                log.info("vault refresh: bot fetch rejected (%s)", reason)
    if fresh_att is None:
        if attempted:
            entry["refresh_failed_at"] = ctx.now
        return None
    entry = {**entry, "url": fresh_att["url"], "refreshed_at": ctx.now}
    entry.pop("refresh_failed_at", None)
    ledger[publisher_sha] = entry
    return entry


async def _vault_upload(ctx, record: dict, data: bytes, *, filename: str, content_type: str,
                          sha256: str, kind: str) -> tuple[str, str] | None:
    """Upload bytes once into the media vault; ledger-deduped by publisher hash.

    Returns (cdn_url, served_sha256). Discord may sanitize MP4 header bytes on
    upload (live probe 2026-12-26: 53 bytes near offset 44 zeroed, size kept),
    so the identity cards verify against is hashed from a read-back of the CDN
    object itself — never assumed equal to the publisher bytes. The ledger is
    keyed by the publisher SHA-256 (dedupe), and stores the served hash beside it.
    """
    ledger = record.get("media_vault")
    if not isinstance(ledger, dict):
        ledger = {}
        record["media_vault"] = ledger
    entry = ledger.get(sha256)
    if (isinstance(entry, dict) and nte_official.valid_vault_url(entry.get("url"), entry.get("served_sha256"))
            and entry.get("publisher_sha256") == sha256):
        if not _vault_entry_expired(entry, ctx.now):
            return entry["url"], entry["served_sha256"]
        refreshed = await _vault_refresh_entry(ctx, record, sha256)
        chosen = refreshed or entry
        # Ledger hit, expired, refresh unavailable: return the stale tuple as
        # before — downstream verification fails closed to the peebify/direct
        # fallbacks. Deliberately no re-upload here: the bytes are the same
        # publisher media for the same version, so re-uploading would only
        # duplicate the vault message on every refresh outage.
        return chosen["url"], chosen["served_sha256"]
    upload = getattr(ctx.webhook, "upload_file", None)
    webhook_url = _media_vault_webhook(ctx)
    if not callable(upload) or not webhook_url:
        return None
    try:
        result = await upload(webhook_url, filename=filename, data=data, content_type=content_type)
    except Exception:  # noqa: BLE001 — vault is optional; peebify fallback stays
        log.warning("NTE media vault upload raised; keeping peebify fallback")
        return None
    message = getattr(result, "message", None) or {}
    attachments = message.get("attachments") if isinstance(message, dict) else None
    url = attachments[0].get("url") if isinstance(attachments, list) and attachments else None
    if not getattr(result, "ok", False) or not isinstance(url, str) or not url.startswith("https://cdn.discordapp.com/attachments/"):
        log.warning("NTE media vault upload not confirmed; keeping peebify fallback")
        return None
    readback = getattr(ctx.fetcher, "get_bytes", None)
    served = None
    if callable(readback):
        try:
            served = await readback(url, source="nte-vault-readback", max_bytes=64 * 1024 * 1024)
        except Exception:  # noqa: BLE001 — unconfirmed identity must not be ledgered
            served = None
    if not isinstance(served, (bytes, bytearray)) or not served:
        log.warning("NTE media vault read-back failed; keeping peebify fallback")
        return None
    if kind == "video" and served[4:8] != b"ftyp":
        log.warning("NTE media vault read-back is not an MP4; keeping peebify fallback")
        return None
    import hashlib as _hashlib
    served_sha = _hashlib.sha256(bytes(served)).hexdigest()
    if not nte_official.valid_vault_url(url, served_sha):
        log.warning("NTE media vault URL/hash pairing invalid; keeping peebify fallback")
        return None
    new_entry = {"url": url, "filename": filename, "kind": kind,
                 "publisher_sha256": sha256, "served_sha256": served_sha,
                 "size": len(data), "served_size": len(served), "uploaded_at": ctx.now,
                 # Fingerprint of the uploading webhook id (never the secret
                 # URL): refresh compares it against the configured secret so
                 # a replaced/rotated vault webhook is caught immediately
                 # instead of failing every re-read with an unexplained 404.
                 "webhook_fp": webhook_fingerprint(webhook_url)}
    # The real message id from the upload response: refresh re-reads by THIS
    # id. The CDN URL's second segment is the attachment id, not the message
    # id (live probe 2026-12-29) — deriving the message id from the URL 404s.
    if isinstance(result.message_id, str) and re.fullmatch(r"[0-9]{1,32}", result.message_id):
        new_entry["message_id"] = result.message_id
    ledger[sha256] = new_entry
    return url, served_sha


async def _nte_official_background(ctx, record: dict, *, allow_upload: bool) -> dict | None:
    """Publisher launcher background, vault-hosted; None whenever anything is off/unknown.

    Fail-open by design: no vault secret, no fetch support, unchanged config, or
    any verification failure returns None and the peebify feed stays in charge.
    A full manifest read is throttled to once per 6 h of state time; media bytes
    are downloaded only when the publisher config actually changed. Background
    hashes are the *served* (CDN) identities — see `_vault_upload`.
    """
    if _media_vault_webhook(ctx) is None or not callable(getattr(ctx.fetcher, "get_bytes", None)):
        return None
    memo = record.get("nte_official") if isinstance(record.get("nte_official"), dict) else {}
    checked_at = memo.get("checked_at")
    fresh = type(checked_at) is int and 0 <= ctx.now - checked_at < 6 * 3600
    discovered = await nte_official.fetch_version(ctx.fetcher)
    if discovered is None:
        return None
    version, file_list_url = discovered

    async def _from_ledger() -> dict | None:
        ledger = record.get("media_vault") if isinstance(record.get("media_vault"), dict) else {}
        v = ledger.get(memo.get("video_publisher_sha256") or "")
        if isinstance(v, dict) and _vault_entry_expired(v, ctx.now):
            v = await _vault_refresh_entry(ctx, record, memo.get("video_publisher_sha256") or "") or v
        if not (isinstance(v, dict) and nte_official.valid_vault_url(v.get("url"), v.get("served_sha256"))):
            return None
        out = {"video": v["url"], "sha256": v["served_sha256"], "source": "official-vault",
               "image": None, "image_sha256": None}
        i = ledger.get(memo.get("image_publisher_sha256") or "")
        if isinstance(i, dict) and _vault_entry_expired(i, ctx.now):
            i = await _vault_refresh_entry(ctx, record, memo.get("image_publisher_sha256") or "") or i
        if isinstance(i, dict) and nte_official.valid_vault_url(i.get("url"), i.get("served_sha256")):
            out.update(image=i["url"], image_sha256=i["served_sha256"])
        return out

    if fresh and memo.get("version") == version and memo.get("video_publisher_sha256"):
        return await _from_ledger()
    manifest = await nte_official.resolve_manifest(ctx.fetcher, file_list_url, version)
    if manifest is None:
        return None
    config_entry = manifest["files"].get(manifest["config_path"].lower()) or {}
    config_md5 = config_entry.get("md5") or ""
    if memo.get("config_md5") == config_md5 and config_md5 and memo.get("video_publisher_sha256"):
        memo.update(version=version, checked_at=ctx.now)
        record["nte_official"] = memo
        return await _from_ledger()
    if not allow_upload:
        return None  # dry/ephemeral: never download media we may not upload
    media = await nte_official.fetch_media(ctx.fetcher, manifest)
    if media is None:
        return None
    uploaded = await _vault_upload(ctx, record, media["video_bytes"],
                                   filename=f"nte-{media['video_sha256'][:12]}.mp4",
                                   content_type="video/mp4", sha256=media["video_sha256"], kind="video")
    if uploaded is None:
        return None
    video_url, video_served_sha = uploaded
    background = {"video": video_url, "sha256": video_served_sha, "source": "official-vault",
                  "image": None, "image_sha256": None}
    image_publisher_sha = None
    if media.get("image_bytes") is not None and media.get("image_sha256"):
        suffix = "." + media["image_name"].rsplit(".", 1)[-1].lower() if "." in media["image_name"] else ""
        ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".webp": "image/webp"}.get(suffix, "image/webp")
        uploaded_image = await _vault_upload(ctx, record, media["image_bytes"],
                                             filename=f"nte-{media['image_sha256'][:12]}{suffix or '.webp'}",
                                             content_type=ctype, sha256=media["image_sha256"], kind="image")
        if uploaded_image is not None:
            image_url, image_served_sha = uploaded_image
            background.update(image=image_url, image_sha256=image_served_sha)
            image_publisher_sha = media["image_sha256"]
    record["nte_official"] = {"version": version, "config_md5": media["config_md5"],
                              "video_publisher_sha256": media["video_sha256"],
                              "video_served_sha256": video_served_sha,
                              "image_publisher_sha256": image_publisher_sha,
                              "checked_at": ctx.now}
    return background


async def _endfield_official_background(ctx, record: dict, slot: dict | None, *, allow_upload: bool) -> dict | None:
    """Vault-hosted copy of the official GRYPHLINE slot; None keeps direct hg-cdn URLs.

    The slot is unversioned shared launcher art: downloads happen only when the
    (video, image, image_md5) tuple changes, uploads dedupe by content hash in
    the shared media-vault ledger, and association stays with the official memo
    (owner proof needs the hg-cdn content-addressed URL — see the plan-injection
    helper). A slot video over Discord's 24 MiB upload cap skips the vault for
    that slot permanently (fail-open to the direct URL, no re-download loop).
    """
    if _media_vault_webhook(ctx) is None or not callable(getattr(ctx.fetcher, "get_bytes", None)):
        return None
    if not isinstance(slot, dict):
        return None
    slot_key = [str(slot.get("video") or ""), str(slot.get("image") or ""), str(slot.get("image_md5") or "")]
    if not slot_key[0] and not slot_key[1]:
        return None
    memo = record.get("endfield_official_vault") if isinstance(record.get("endfield_official_vault"), dict) else {}
    ledger = record.get("media_vault") if isinstance(record.get("media_vault"), dict) else {}

    async def _entry(pub: object) -> dict | None:
        entry = ledger.get(pub) if isinstance(pub, str) else None
        if isinstance(entry, dict) and _vault_entry_expired(entry, ctx.now):
            entry = await _vault_refresh_entry(ctx, record, pub) or entry
        if isinstance(entry, dict) and nte_official.valid_vault_url(entry.get("url"), entry.get("served_sha256")):
            return entry
        return None

    def _shape(video_entry: dict | None, image_entry: dict | None) -> dict:
        out = {"video": "", "sha256": "", "image": "", "image_sha256": "", "source": "official-vault"}
        if video_entry:
            out.update(video=video_entry["url"], sha256=video_entry["served_sha256"])
        if image_entry:
            out.update(image=image_entry["url"], image_sha256=image_entry["served_sha256"])
        return out

    if memo.get("slot") == slot_key:
        return _shape(await _entry(memo.get("video_publisher_sha256")),
                      await _entry(memo.get("image_publisher_sha256")))
    if not allow_upload:
        return None
    import hashlib as _hashlib

    new_memo: dict = {"slot": slot_key, "video_publisher_sha256": None, "image_publisher_sha256": None}
    entries: dict[str, dict | None] = {}
    for kind, url in (("video", slot_key[0]), ("image", slot_key[1])):
        if not url:
            continue
        try:
            data = await ctx.fetcher.get_bytes(url, source="endfield-official-media", max_bytes=64 * 1024 * 1024)
        except Exception:  # noqa: BLE001 — optional vault path; direct URL stays
            data = None
        if not isinstance(data, (bytes, bytearray)) or not data:
            new_memo[f"{kind}_failed"] = True
            continue
        if len(data) > 24 * 1024 * 1024:
            new_memo[f"{kind}_oversize"] = True
            continue
        if kind == "image" and slot_key[2] and _hashlib.md5(bytes(data)).hexdigest() != slot_key[2].lower():
            log.warning("Endfield official image MD5 mismatch; vault copy skipped")
            new_memo["image_failed"] = True
            continue
        pub = _hashlib.sha256(bytes(data)).hexdigest()
        suffix = "." + url.rsplit(".", 1)[-1].lower().split("?")[0] if "." in url.rsplit("/", 1)[-1] else ""
        if kind == "video":
            suffix = suffix if suffix in (".mp4", ".webm") else ".mp4"
            ctype = "video/webm" if suffix == ".webm" else "video/mp4"
        else:
            suffix = suffix if suffix in (".jpg", ".jpeg", ".png", ".webp") else ".webp"
            ctype = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}.get(suffix, "image/webp")
        uploaded = await _vault_upload(ctx, record, bytes(data), filename=f"endfield-{pub[:12]}{suffix}",
                                       content_type=ctype, sha256=pub, kind=kind)
        if uploaded is None:
            new_memo[f"{kind}_failed"] = True
        if uploaded is not None:
            new_memo[f"{kind}_publisher_sha256"] = pub
            entries[kind] = {"url": uploaded[0], "served_sha256": uploaded[1]}
    has_failure = new_memo.pop("video_failed", False) or new_memo.pop("image_failed", False)
    if entries or new_memo.get("video_oversize") or new_memo.get("image_oversize"):
        if not has_failure:
            record["endfield_official_vault"] = new_memo
        return _shape(entries.get("video"), entries.get("image"))
    return None


def _endfield_plan_background(memo: dict, vault_bg: dict | None, slot_video: str) -> dict:
    """Plan copy of the official memo with vault delivery URLs swapped in.

    Only when the vault copy was built from the very slot the memo proves
    (`slot_video` is the current official URL); identity/owner fields stay.
    """
    injected = copy.deepcopy(memo)
    if (isinstance(vault_bg, dict) and slot_video and slot_video == memo.get("video")
            and vault_bg.get("source") == "official-vault"):
        if vault_bg.get("video"):
            injected.update(video=vault_bg["video"], sha256=vault_bg.get("sha256") or "")
        if vault_bg.get("image"):
            injected.update(image=vault_bg["image"], image_sha256=vault_bg.get("image_sha256") or "")
        injected["source"] = "official-vault"
    return injected


# Launcher background slots per HoYoPlay game. ZZZ's approved gates stay exactly
# fastcdn; Genshin and Star Rail publish the same `backgrounds[]` slots through
# both fastcdn and launcher-webstatic hosts (their 7.1/4.4 launch videos and key
# art shipped on launcher-webstatic.hoyoverse.com, the 3.4/4.7 pairs on fastcdn).
# The map is an allowlist: a slot on any other host is never observed.
_HOYOPLAY_BACKGROUND_HOSTS = {
    "zzz": ("fastcdn.hoyoverse.com",),
    "genshin": ("fastcdn.hoyoverse.com", "launcher-webstatic.hoyoverse.com"),
    "starrail": ("fastcdn.hoyoverse.com", "launcher-webstatic.hoyoverse.com"),
}


def _hoyoplay_background_observation(record: dict, entries: list[dict], now: int, *, key: str) -> bool:
    """Track all launcher assets, but only a new video can announce a dynamic background.

    Still/cover/KV changes remain in the baseline; they are not new animation evidence.
    """
    hosts = _HOYOPLAY_BACKGROUND_HOSTS.get(key) or ("fastcdn.hoyoverse.com",)
    slot = key + "_background"
    candidates = {}
    paired_images = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        video, image = entry.get("video") or "", entry.get("background") or ""
        def allowed(url):
            try:
                p = urlsplit(url)
                return (p.scheme == "https" and p.hostname in hosts
                        and not p.username and not p.password and p.port in (None, 443)
                        and bool(p.path) and not p.fragment)
            except (TypeError, ValueError):
                return False
        video = video if allowed(video) and _is_video_url(video) else ""
        image = image if allowed(image) and re.search(r"\.(?:png|jpe?g|webp)$", urlsplit(image).path, re.I) else ""
        if video:
            video_key = _canonical_url_locator(video)
            candidates[video_key] = {"video": video, "image": image}
            if image:
                paired_images[_canonical_url_locator(image)] = video_key
        if image:
            candidates[_canonical_url_locator(image)] = {"video": "", "image": image}
    if not candidates:
        return False  # unavailable responses do not replace a valid baseline
    memo = record.get(slot)
    memo = memo if isinstance(memo, dict) else {}
    previous, seen = memo.get("last_seen"), memo.get("seen")
    if type(previous) is not int or not 0 < previous <= now or not isinstance(seen, list):
        record[slot] = {"seen": list(candidates)[-100:], "last_seen": now, "image_tracking": True}
        return True
    known = {item for item in seen if isinstance(item, str)}
    # Older snapshots tracked only the video when an entry had both. Seed its
    # paired image once on migration rather than inventing a historical change.
    if not memo.get("image_tracking"):
        known.update(image for image, video in paired_images.items() if video in known)
    new = [locator for locator in candidates if locator not in known and candidates[locator]["video"]]
    combined = list(dict.fromkeys([*seen, *candidates]))[-100:]
    if new:
        # A refreshed cover for an existing video is not a separate dynamic background.
        # Feed order breaks video ties, without pretending it proves phase identity.
        locator = new[0]
        record[slot] = {**candidates[locator], "locator": locator, "first_seen": now,
                        "previous_seen": previous, "last_seen": now, "seen": combined,
                        "image_tracking": True}
        return True
    if now - previous >= 6 * 3600 or not memo.get("image_tracking") or combined != seen:
        memo["last_seen"] = now
        memo["seen"] = combined
        memo["image_tracking"] = True
        return True
    return False


def _zzz_background_observation(record: dict, entries: list[dict], now: int) -> bool:
    return _hoyoplay_background_observation(record, entries, now, key="zzz")


def _endfield_background_observation(record: dict, background: dict | None, now: int) -> bool:
    """Remember a bounded sequence of launcher observations, never infer from first sighting.

    The publisher slot lacks a version/phase. URL changes are evidence of a change,
    not proof of its cause. Missing/invalid reads never refresh the baseline.
    """
    if not isinstance(background, dict):
        return False
    video, image = background.get("video"), background.get("image")
    if not isinstance(video, str) or not isinstance(image, str) or not (video or image):
        return False
    video_locator = _canonical_url_locator(video) if video else ""
    image_locator = _canonical_url_locator(image) if image else ""
    if not (video_locator or image_locator):
        return False
    memo = record.get("endfield_background")
    if not isinstance(memo, dict):
        memo = {}
    last = memo.get("last_seen")
    if type(last) is not int or last <= 0 or last > now:
        memo = {}
    old_video = memo.get("snapshot_video", memo.get("video", "")) or ""
    old_image = memo.get("snapshot_image", memo.get("image", "")) or ""
    old_video_locator = _canonical_url_locator(old_video) if old_video else ""
    old_image_locator = _canonical_url_locator(old_image) if old_image else ""
    image_md5 = background.get("image_md5") or ""
    image_md5 = image_md5.lower() if isinstance(image_md5, str) and re.fullmatch(r"[0-9a-fA-F]{32}", image_md5) else ""
    old_md5 = memo.get("snapshot_image_md5") or ""
    video_changed = bool(video_locator and video_locator != old_video_locator)
    image_changed = bool(image_locator and image_locator != old_image_locator
                         and not (image_md5 and image_md5 == old_md5))
    # An image-only response is a valid launcher snapshot, not a failed read.
    # Retire the old candidate when its video disappears: otherwise it can still
    # be associated or posted after removal, and its later reappearance is not
    # recognized as reuse. A simultaneous image change follows the normal path.
    if old_video_locator and not video_locator and not image_changed:
        history = memo.get("history") if isinstance(memo.get("history"), list) else []
        history = [v for v in history if isinstance(v, str) and len(v) <= 1000][-23:]
        if old_video_locator not in history:
            history.append(old_video_locator)
        hashes = memo.get("image_hash_history") if isinstance(memo.get("image_hash_history"), list) else []
        hashes = [h for h in hashes if isinstance(h, str) and re.fullmatch(r"[0-9a-f]{32}", h)][-24:]
        record["endfield_background"] = {
            "snapshot_video": "", "snapshot_image": image, "snapshot_image_md5": image_md5,
            "last_seen": now, "history": history[-24:], "image_hash_history": hashes,
        }
        return True
    if not video_changed and not image_changed:
        if (now - memo["last_seen"] >= 6 * 3600 or old_image != image
                or (image_md5 and old_md5 != image_md5)):
            memo["last_seen"] = now
            memo["snapshot_image"] = image
            memo["snapshot_image_md5"] = image_md5
            record["endfield_background"] = memo
            return True
        return False
    if not video_changed and image_changed and video_locator:
        # A cover refresh is not a new animation and must not replace a pending
        # genuine video (including its first observation/owner/reuse guards).
        history = memo.get("history") if isinstance(memo.get("history"), list) else []
        history = [v for v in history if isinstance(v, str) and len(v) <= 1000][-23:]
        if old_image_locator and old_image_locator not in history:
            history.append(old_image_locator)
        hashes = memo.get("image_hash_history") if isinstance(memo.get("image_hash_history"), list) else []
        hashes = [h for h in hashes if isinstance(h, str) and re.fullmatch(r"[0-9a-f]{32}", h)][-23:]
        if old_md5 and old_md5 not in hashes:
            hashes.append(old_md5)
        memo.update(image=image, snapshot_image=image, snapshot_image_md5=image_md5, last_seen=now,
                    history=history[-24:], image_hash_history=hashes[-24:])
        record["endfield_background"] = memo
        return True
    # Prefer a newly observed video when both assets change. Image-only snapshots
    # remain tracked, but cannot authorize a dynamic-background notification.
    event_video = video if video_changed else ""
    locator = video_locator if event_video else image_locator
    history = memo.get("history") if isinstance(memo.get("history"), list) else []
    history = [v for v in history if isinstance(v, str) and len(v) <= 1000][-21:]
    image_hash_history = memo.get("image_hash_history") if isinstance(memo.get("image_hash_history"), list) else []
    image_hash_history = [h for h in image_hash_history if isinstance(h, str) and re.fullmatch(r"[0-9a-f]{32}", h)][-23:]
    reused = (locator in history or locator in (old_video_locator, old_image_locator)
              or (not event_video and bool(image_md5) and image_md5 in image_hash_history))
    if old_md5 and old_md5 not in image_hash_history:
        image_hash_history.append(old_md5)
    for previous in (old_video_locator, old_image_locator):
        if previous and previous not in history:
            history.append(previous)
    record["endfield_background"] = {
        "locator": locator, "video": event_video, "image": image, "first_seen": now,
        "snapshot_video": video, "snapshot_image": image, "snapshot_image_md5": image_md5,
        "last_seen": now, "previous_seen": memo.get("last_seen") or 0,
        "reused": reused, "history": history[-24:], "image_hash_history": image_hash_history[-24:], "owner": "",
    }
    return True


def _endfield_launch_name(version: str, plan: dict) -> str:
    """Return a name only for a named identity or an evidence-bound program/version.

    Program identities are not names by themselves. The planner persists the
    reviewed binding receipt after checking the announcement and named notice.
    An incomplete or conflicting receipt cannot authorize launcher association.
    """
    if version.startswith("name:"):
        return version[5:]
    if not re.fullmatch(r"program:[0-9]{10}", version) and version_key(version) == (0, 0):
        return ""
    name, receipt = plan.get("endfield_bound_name"), plan.get("endfield_link_evidence")
    if (not isinstance(name, str) or not name.strip() or name != name.strip()
            or not isinstance(receipt, dict) or receipt.get("name") != name):
        return ""
    hosts = {"announcement_url": {"x.com", "twitter.com"},
             "notice_url": {"endfield.gryphline.com"},
             "proof_url": {"endfield.gryphline.com", "x.com", "twitter.com", "www.youtube.com", "youtu.be"}}
    for key, allowed in hosts.items():
        url = receipt.get(key)
        if not isinstance(url, str):
            return ""
        try:
            parts = urlsplit(url)
            if (parts.scheme != "https" or parts.hostname not in allowed or parts.username or parts.password
                    or parts.port not in (None, 443) or not parts.path or parts.fragment):
                return ""
        except ValueError:
            return ""
    return name


def _endfield_mirror_observation(record: dict, background: dict | None, now: int) -> bool:
    """Track mirror content separately; a first sighting cannot identify a version."""
    if not isinstance(background, dict) or not endfield_launcher_mirror.valid_video(
            background.get("video"), background.get("sha256")):
        return False
    memo = record.get("endfield_mirror_background")
    if not isinstance(memo, dict) or type(memo.get("last_seen")) is not int or not 0 < memo["last_seen"] <= now:
        memo = {}
    if memo.get("sha256") == background["sha256"]:
        if memo.get("video") != background["video"]:
            return False
        if now - memo["last_seen"] >= 6 * 3600:
            memo["last_seen"] = now
            return True
        return False
    history = memo.get("history") if isinstance(memo.get("history"), list) else []
    history = [h for h in history if isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h)][-23:]
    previous = memo.get("sha256")
    reused = background["sha256"] in history
    if isinstance(previous, str) and re.fullmatch(r"[0-9a-f]{64}", previous) and previous not in history:
        history.append(previous)
    record["endfield_mirror_background"] = {**background, "first_seen": now, "last_seen": now,
        "previous_seen": memo.get("last_seen") or 0, "reused": reused, "history": history[-24:], "owner": ""}
    return True


def _endfield_mirror_owner(record: dict, plans: dict, art: dict, now: int) -> bool:
    """Associate a fresh mirror change only to a unique independently named launch."""
    memo = record.get("endfield_mirror_background")
    if not isinstance(memo, dict) or memo.get("owner") or memo.get("reused"):
        return False
    first, previous = memo.get("first_seen"), memo.get("previous_seen")
    if (not endfield_launcher_mirror.valid_video(memo.get("video"), memo.get("sha256"))
            or type(first) is not int or type(previous) is not int or not 0 < previous < first
            or first - previous > 48 * 3600 or not 0 <= now - first <= 48 * 3600):
        return False
    matches = [(ver, _endfield_launch_name(ver, plan)) for ver, plan in plans.items()
               if isinstance(ver, str) and isinstance(plan, dict) and _endfield_launch_name(ver, plan)
               and type(plan.get("maint_start_ts")) is int and plan.get("maint_provenance") == "official"
               and not plan.get("timing_hold") and plan["maint_start_ts"] - 3 * 86400 <= first <= plan["maint_start_ts"] + 86400]
    if len(matches) != 1:
        return False
    linked = art.get(matches[0][1]) if isinstance(art, dict) else None
    if not isinstance(linked, dict) or not linked.get("article_id") or not linked.get("artwork"):
        return False
    memo["owner"] = matches[0][0]
    memo["association"] = "mirror-change-and-named-update-window"
    return True


def _endfield_background_owner(record: dict, plans: dict, art: dict, now: int) -> bool:
    """Associate a recently changed slot heuristically with one official named launch.

    A fresh pre-change observation, a unique short launch window, and an independently
    linked named launcher banner are all required. This is not publisher version or phase
    metadata; no phase-two event is inferred from this slot.
    """
    memo = record.get("endfield_background")
    if not isinstance(memo, dict) or memo.get("owner") or memo.get("reused"):
        return False
    video = memo.get("video")
    first, previous = memo.get("first_seen"), memo.get("previous_seen")
    if (not isinstance(video, str) or not video or type(first) is not int or type(previous) is not int
            or previous <= 0 or first <= previous or first - previous > 48 * 3600
            or now < first or now - first > 48 * 3600):
        return False
    # Only the publisher's content-addressed CDN path is suitable for this heuristic.
    try:
        p = urlsplit(video)
        if (p.scheme != "https" or p.hostname != "gl-utils-public.hg-cdn.com" or p.username or p.password
                or p.port not in (None, 443) or p.query or p.fragment or not re.fullmatch(
                    r"/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/([0-9a-f]{2})/([0-9a-f]{2})/([0-9a-f]{32})\.mp4",
                    p.path)):
            return False
    except ValueError:
        return False
    parts = p.path.split("/")
    if not parts[-1].startswith(parts[-3] + parts[-2]):
        return False
    matches = []
    for ver, plan in plans.items():
        if not isinstance(ver, str) or not isinstance(plan, dict):
            continue
        name = _endfield_launch_name(ver, plan)
        start = plan.get("maint_start_ts")
        if (name and type(start) is int and plan.get("maint_provenance") == "official" and not plan.get("timing_hold")
                and start - 3 * 86400 <= first <= start + 86400):
            matches.append((ver, name))
    if len(matches) != 1:
        return False
    linked = art.get(matches[0][1]) if isinstance(art, dict) else None
    if not isinstance(linked, dict) or not linked.get("article_id") or not linked.get("artwork"):
        return False
    memo["owner"] = matches[0][0]
    memo["association"] = "observed-change-and-named-update-window"
    return True


def _attribute_kuro_background(record: dict, kuro_media: dict, vinfo: dict, plans: dict, now: int) -> tuple[dict, bool]:
    """Bind the global Kuro launcher background to the version it belongs to.

    The legacy `G153/background/<hash>/en.json` slot carries no version or path date, and its
    hash changes without the media changing. Dated new-protocol assets are assigned only when all
    present assets carry the same valid date and exactly one launch window contains it. A date is
    a heuristic, not proof of version identity. For an
    undated legacy asset, the owner is decided from WHEN the
    media changed, memoised in `record["kuro_background"]` so later runs never re-decide:

      * first sighting with no pre-download open -> the live version's background (`live`);
      * first sighting while a pre-download is open -> unknown (`""`), never offered to any card;
        it becomes the new live version's once the launcher flips live without changing it;
      * a changed background -> the launcher `pre` version, else the version whose launch window
        contains `now`, else `live` (mid-patch / Phase II swap).

    Returns `(kuro_media tagged with "version", memo_changed)`; the tag is `""` when unknown.
    """
    video = str(kuro_media.get("video") or "").strip() if isinstance(kuro_media, dict) else ""
    artwork = str(kuro_media.get("artwork") or "").strip() if isinstance(kuro_media, dict) else ""
    if not video and not artwork:
        return {}, False

    # New-protocol Kuro assets identify their publish day in /assets/.../YYYYMMDD/.
    # Dates are a bounded heuristic, not version proof: require a unique launch window and
    # consistent dates for all present assets, never falling through to the legacy memo.
    dated_ts: list[int] = []
    missing_date = False
    invalid_date = False
    for url_key, meta_key in (("video", "video_meta"), ("artwork", "artwork_meta")):
        url = str(kuro_media.get(url_key) or "").strip()
        if not url:
            continue
        meta = kuro_media.get(meta_key) if isinstance(kuro_media.get(meta_key), dict) else {}
        asset_day = str(meta.get("asset_date") or "").strip()
        if asset_day:
            try:
                day = datetime.strptime(asset_day, "%Y-%m-%d").replace(hour=12, tzinfo=timezone.utc)
                dated_ts.append(int(day.timestamp()))
            except ValueError:
                invalid_date = True
        else:
            upload_ts = _asset_upload_ts(url)
            if upload_ts is not None:
                dated_ts.append(upload_ts)
            else:
                missing_date = True
    if dated_ts or invalid_date:
        owner = ""
        if dated_ts and not missing_date and not invalid_date and len(set(dated_ts)) == 1:
            upload_ts = dated_ts[0]
            matches = [
                str(ver) for ver, plan in plans.items()
                if isinstance(plan, dict) and _dated_inside_launch_window(
                    video or artwork,
                    preinstall_ts=plan.get("preinstall_ts"),
                    maint_start_ts=plan.get("maint_start_ts"),
                    upload_ts=upload_ts,
                )
            ]
            if len(matches) == 1:
                owner = matches[0]
        return {**kuro_media, "version": owner}, False

    locator = _canonical_url_locator(video or artwork)
    if not locator:
        return {}, False
    live = str(vinfo.get("live") or "").strip()
    pre = str(vinfo.get("pre") or "").strip()
    memo = record.get("kuro_background") if isinstance(record.get("kuro_background"), dict) else {}
    changed = False
    if memo.get("locator") == locator:
        owner = str(memo.get("owner") or "").strip()
        if not owner and live and not pre and live != str(memo.get("live") or ""):
            owner = live
            memo["owner"] = owner
            changed = True
    else:
        if not memo:
            owner = live if (live and not pre) else ""
        else:
            owner = pre or _upcoming_launch_version(plans, live, now) or live
        record["kuro_background"] = {"locator": locator, "owner": owner, "first_seen": int(now), "live": live, "pre": pre}
        changed = True
    return {**kuro_media, "version": owner}, changed


async def _undated_asset_upload_ts(fetcher, url: str, now: int, *, cache: dict[str, bool] | None) -> int | None:
    """Upload date of an undated CDN path: the `Last-Modified` the (memoised) preflight observed.

    Runs the same verification `resolve_launch_media` performs later (shared `cache`, so no second
    request); an unreachable candidate yields None and is dropped by that verification anyway.
    """
    if _asset_upload_ts(url) is not None or not await _verify_url(fetcher, url, now, cache=cache):
        return None
    dates = getattr(fetcher, "media_dates", None)
    ts = dates.get(url) if isinstance(dates, dict) else None
    return int(ts) if isinstance(ts, int) and ts > 0 else None


async def _verify_url(
    fetcher,
    url: str,
    now: int,
    *,
    cache: dict[str, bool] | None = None,
) -> bool:
    """Validate URL safety, signed-query non-expiry, and per-run memoized CDN preflight."""
    if not url or not url.startswith(("https://", "http://")):
        return False
    exp = _auth_key_expiry(url)
    if exp is not None and exp <= now:
        if cache is not None:
            cache[url] = False
        return False
    if cache is not None and url in cache:
        return cache[url]
    verify = getattr(fetcher, "verify_media", None)
    ok = bool(await verify(url)) if callable(verify) else True
    if not ok and callable(verify):
        # One immediate retry: a single transport blip must not fail the check —
        # the verdict memoizes for the whole run, so an un-retried blip would
        # also poison every later decision sharing this cache (candidate
        # selection, gallery pairing, the stored primary's own verdict).
        ok = bool(await verify(url))
    if cache is not None:
        cache[url] = ok
    return ok


async def _verify_launch_video(fetcher, url: str, now: int, *, cache: dict[str, bool] | None = None,
                               expected_sha256: str = "") -> bool:
    """A tier-1 clip must be a direct MP4/WebM, not just any valid CDN media.

    The shared preflight records the bounded bytes it actually verified. Check
    their kind without another request; a static image served from a `.mp4`
    path must not be locked as a video. Fakes without prefix support retain the
    generic verifier contract; production Fetcher always records a prefix.
    This is a format check, not proof of Discord playback or version identity.
    """
    if url == NTE_REVIEWED_VIDEO:
        if expected_sha256 and expected_sha256 != NTE_REVIEWED_VIDEO_SHA256:
            return False
        if cache is not None and url in cache:
            return cache[url]
        verify = getattr(fetcher, "verify_reviewed_nte_video", None)
        ok = bool(await verify(url)) if callable(verify) else False
        if cache is not None:
            cache[url] = ok
        return ok
    if nte_launcher.valid_video(url, expected_sha256):
        key = f"{url}#sha256={expected_sha256}"
        if cache is not None and key in cache:
            return cache[key]
        verify = getattr(fetcher, "verify_nte_feed_video", None)
        ok = bool(await verify(url, expected_sha256)) if callable(verify) else False
        if cache is not None:
            cache[key] = ok
        return ok
    if endfield_launcher_mirror.valid_video(url, expected_sha256):
        key = f"{url}#sha256={expected_sha256}"
        if cache is not None and key in cache:
            return cache[key]
        verify = getattr(fetcher, "verify_endfield_feed_video", None)
        ok = bool(await verify(url, expected_sha256)) if callable(verify) else False
        if cache is not None:
            cache[key] = ok
        return ok
    if nte_official.valid_vault_url(url, expected_sha256):
        key = f"{url}#sha256={expected_sha256}"
        if cache is not None and key in cache:
            return cache[key]
        verify = getattr(fetcher, "verify_vault_video", None)
        ok = bool(await verify(url, expected_sha256)) if callable(verify) else False
        if cache is not None:
            cache[key] = ok
        return ok
    if url.startswith("https://peebify.net/"):
        return False  # mutable mirror URLs require a pinned or feed SHA-256
    if not _is_video_url(url) or not await _verify_url(fetcher, url, now, cache=cache):
        return False
    prefixes = getattr(fetcher, "media_prefixes", None)
    if not isinstance(prefixes, dict):
        return True
    result = prefixes.get(url)
    if not isinstance(result, tuple) or len(result) != 2:
        return False
    raw, mime = result
    if not isinstance(raw, bytes) or not isinstance(mime, str):
        return False
    mime = mime.strip().lower()
    # AVIF/HEIF also use an ISO-BMFF ftyp box; they are not launch videos.
    mp4 = len(raw) >= 12 and raw[4:8] == b"ftyp" and raw[8:12] not in (b"avif", b"avis", b"heic", b"heix", b"mif1", b"msf1")
    webm = raw.startswith(b"\x1aE\xdf\xa3")
    path = urlsplit(url).path.lower()
    return ((mp4 and path.endswith(".mp4") and mime in ("video/mp4", "application/octet-stream"))
            or (webm and path.endswith(".webm") and mime in ("video/webm", "video/x-matroska", "application/octet-stream")))


async def _verify_launch_artwork(fetcher, url: str, now: int, *, cache: dict[str, bool] | None = None,
                                 expected_sha256: str = "") -> bool:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    if nte_official.valid_vault_url(url, expected_sha256):
        key = f"{url}#sha256={expected_sha256}"
        if cache is not None and key in cache:
            return cache[key]
        verify = getattr(fetcher, "verify_vault_image", None)
        ok = bool(await verify(url, expected_sha256)) if callable(verify) else False
        if cache is not None:
            cache[key] = ok
        return ok
    if url.startswith("https://peebify.net/") or host == "p7m2vn8h.elementagames.com":
        silver = silver_launcher.valid_reviewed_image(url, expected_sha256)
        if not silver and not nte_launcher.valid_image(url, expected_sha256):
            return False
        key = f"{url}#sha256={expected_sha256}"
        if cache is not None and key in cache:
            return cache[key]
        verify = getattr(fetcher, "verify_silver_launch_image" if silver else "verify_nte_feed_image", None)
        ok = bool(await verify(url, expected_sha256)) if callable(verify) else False
        if cache is not None:
            cache[key] = ok
        return ok
    return await _verify_url(fetcher, url, now, cache=cache)


def _repost_matches(repost: str, game_key: str, version: str, kind: str) -> bool:
    """Support explicit operator `REPOST` targets (`zzz:3.3`, `zzz:3.3:preload`, `all`)."""
    if not repost:
        return False
    tokens = {tok.strip().lower() for tok in repost.split(",") if tok.strip()}
    gk = game_key.lower()
    ver = version.lower()
    return bool(
        tokens & {
            "all",
            gk,
            f"{gk}:{ver}",
            f"{gk}:{ver}:{kind}",
        }
    )


_ENDFIELD_REVIEWED_VIDEO = re.compile(
    r"https://gl-utils-public\.hg-cdn\.com/hg-utils/prod/eppcsuwqpaueijqk/"
    r"YDUTE5gscDZ229CW/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{32}\.mp4"
)


def _endfield_reviewed_launch_media(game: Game, version: str, merged: dict, previous: dict,
                                    saved: dict, overrides: dict, explicit: dict, now: int) -> dict:
    """Apply reviewed patch-name media without creating or changing a delivery identity.

    A program identity may use the catalogue only when its persisted or freshly
    reviewed binding identifies one exact name. Conflicting bindings fail closed.
    A direct per-identity override always takes precedence, including an explicit
    empty value. The catalogue supplies media only; existing phase-two guards
    determine whether it may appear on a milestone or on a later silent card.
    """
    result = dict(explicit) if isinstance(explicit, dict) else {}
    catalog = overrides.get("_reviewed_launch_media") if isinstance(overrides, dict) else None
    if game.key != "endfield" or not isinstance(catalog, dict) or len(catalog) > 64:
        return result
    if version.startswith("name:"):
        names = {version[5:]}
    elif version.startswith("program:"):
        names = {data.get("endfield_bound_name") for data in (merged, previous, saved)
                 if isinstance(data, dict) and isinstance(data.get("endfield_bound_name"), str)
                 and data.get("endfield_bound_name")}
    else:
        return result
    if len(names) != 1:
        return result
    record = catalog.get(next(iter(names)))
    if not isinstance(record, dict) or record.get("reviewed") is not True:
        return result
    video = record.get("launch_video")
    observed = record.get("observed_at")
    try:
        at = schedule._to_ts(observed) if not isinstance(observed, bool) else None
    except (TypeError, ValueError, OverflowError):
        at = None
    if at and 0 < at <= now and isinstance(video, str) and _ENDFIELD_REVIEWED_VIDEO.fullmatch(video):
        result.setdefault("launch_video", video)
    phase2 = record.get("phase2_media")
    phase_video = phase2.get("video") if isinstance(phase2, dict) else None
    if (isinstance(phase_video, str) and _ENDFIELD_REVIEWED_VIDEO.fullmatch(phase_video)
            and _reviewed_phase2({"override": {"phase2_media": phase2}}, now)):
        result.setdefault("phase2_media", dict(phase2))
    # The operator-reviewed Servers Live authorization: publisher completion
    # evidence the publisher never published (verified hard-deleted across the
    # live listing, the launcher bulletin archive and the web archives), carried
    # as explicit operator evidence instead of an inference. resolve_version_plans
    # accepts it only for the version this binding names, never during downtime,
    # and always with the reviewed instant and its source kept on the plan.
    review = record.get("servers_live")
    if isinstance(review, dict) and review.get("reviewed") is True:
        result.setdefault("servers_live", dict(review))
    return result


def resolve_version_plans(
    game: Game,
    schedule_records: dict,
    items: list,
    versions_info: dict,
    game_overrides: dict,
    now: int,
    *,
    maintenance_versions: dict | None = None,
) -> dict[str, dict]:
    """Build resolved timing plans `{version: plan}` strictly obeying precedence:

      1. Official published notices / tweets (`rank >= 40`)
      2. Explicit `config/overrides.json` entries (including calendar/holiday shifts)
      3. Stable first-observed launcher availability (`observed_preinstall_ts`, never moving `now`)
      4. Documented `Cadence` predictions (never invented for HNA or unknown end times)
    """
    plans: dict[str, dict] = {}
    maint_vers = maintenance_versions if isinstance(maintenance_versions, dict) else {}
    live_ver = (versions_info or {}).get("live")
    pre_ver = (versions_info or {}).get("pre")

    # Future Silver publisher items cannot supply a milestone until publication.
    # Missing/non-integer timestamps are not evidence for this prospective path.
    inputs = (it for it in (items or []) if game.key != "silverpalace"
              or (type(it.published_ts) is int and 0 < it.published_ts <= now))
    all_extracts = []
    for it in inputs:
        primary = schedule.extract(game, it)
        if primary:
            all_extracts.append(primary)
        notice = schedule.releaseday.extract(game, it)
        if notice:
            all_extracts.append(schedule.Extract(item=it, kind="release", version=notice.pop("version"),
                                                 fields={"release_date_notice": notice}))
    if game.key == "endfield":
        schedule.assign_endfield_identities(game, all_extracts, schedule_records, game_overrides, maint_vers)
    elif game.key == "silverpalace":
        # Maintenance-only runs must apply the same explicit launch identity
        # rules as schedule. Do not depend on schedule having run first.
        schedule.assign_silver_launch_identity(game, all_extracts)
    schedule.infer_versions(all_extracts, live=live_ver, records=schedule_records, pre=pre_ver)
    if not game.released and not live_ver and not schedule_records and game.key != "silverpalace":
        for e in all_extracts:
            if not e.version:
                e.version = str(pre_ver or "1.0")

    by_version: dict[str, list] = {}
    for e in all_extracts:
        if e.version:
            by_version.setdefault(e.version, []).append(e)

    candidate_versions: set[str] = set()
    for ver in (schedule_records or {}):
        if schedule.valid_version_identity(game, ver):
            candidate_versions.add(ver)
    for ver in by_version:
        if schedule.valid_version_identity(game, ver):
            candidate_versions.add(ver)
    for ver in (game_overrides or {}):
        if not str(ver).startswith("_") and isinstance(game_overrides[ver], dict) and schedule.valid_version_identity(game, ver):
            candidate_versions.add(str(ver))
    for ver, m_entry in maint_vers.items():
        if (isinstance(m_entry, dict) and (m_entry.get("observed_preinstall_ts") or m_entry.get("timing_notice"))
                and schedule.valid_version_identity(game, ver)):
            candidate_versions.add(str(ver))
    for field_name in ("live", "pre"):
        ver = (versions_info or {}).get(field_name)
        if ver and version_key(ver) != (0, 0):
            candidate_versions.add(str(ver))

    lead_h = schedule.observed_lead_h(schedule_records) if game.cadence is not None else None

    release_evidence: dict[str, dict] = {}
    for ver in sorted(candidate_versions, key=version_key):
        existing_rec = copy.deepcopy((schedule_records or {}).get(ver) or {})
        ov = copy.deepcopy((game_overrides or {}).get(ver) or {})
        ver_extracts = by_version.get(ver, [])
        persisted_vstate = maint_vers.get(ver) if isinstance(maint_vers.get(ver), dict) else {}

        raw_prev_data = existing_rec.get("data") if isinstance(existing_rec.get("data"), dict) else {}
        raw_prev_prov = existing_rec.get("prov") if isinstance(existing_rec.get("prov"), dict) else {}
        raw_prev_est = set(raw_prev_data.get("estimated") or [])
        official_min_rank = schedule.PRIORITY["reddit"]
        countdown_min_rank = schedule.PRIORITY["countdown"]
        official_seed_data: dict = {}
        official_seed_prov: dict = {}
        for k_field in ("preinstall_ts", "maint_start_ts", "maint_end_ts", "maint_postponed", "images", "version",
                        "preinstall_available", "preinstall_announced_ts", "preinstall_clock_explicit"):
            prov_pair = raw_prev_prov.get(k_field)
            rank_val = prov_pair[0] if isinstance(prov_pair, (list, tuple)) and prov_pair else 0
            if k_field in ("images", "version") and raw_prev_data.get(k_field):
                official_seed_data[k_field] = copy.deepcopy(raw_prev_data[k_field])
            elif k_field not in raw_prev_est and official_min_rank <= rank_val < 100 and raw_prev_data.get(k_field):
                official_seed_data[k_field] = raw_prev_data[k_field]
                official_seed_prov[k_field] = list(prov_pair)
        saved_notice = persisted_vstate.get("timing_notice")
        saved_key = timing_notice_key(saved_notice)
        current_key = max(tuple(official_seed_prov.get("maint_start_ts", [0, 0])),
                          tuple(official_seed_prov.get("maint_postponed", [0, 0])))
        if saved_key > (0, 0) and saved_key >= current_key:
            prior_end, prior_end_prov = official_seed_data.get("maint_end_ts"), official_seed_prov.get("maint_end_ts")
            for key in ("maint_start_ts", "maint_end_ts", "maint_postponed"):
                official_seed_data.pop(key, None)
                official_seed_prov.pop(key, None)
            if saved_notice["postponed"]:
                official_seed_data["maint_postponed"] = True
                official_seed_prov["maint_postponed"] = list(saved_key)
            else:
                official_seed_data["maint_start_ts"] = int(saved_notice["start_ts"])
                official_seed_prov["maint_start_ts"] = list(saved_key)
                if saved_notice.get("end_ts"):
                    official_seed_data["maint_end_ts"] = int(saved_notice["end_ts"])
                    official_seed_prov["maint_end_ts"] = list(saved_key)
                if prior_end and prior_end_prov and tuple(prior_end_prov) >= saved_key:
                    official_seed_data["maint_end_ts"] = prior_end
                    official_seed_prov["maint_end_ts"] = prior_end_prov
        if game.key == "nte":
            saved_hold = int(persisted_vstate.get("nte_timing_hold_day") or 0)
            schedule_hold = int(raw_prev_data.get("nte_timing_hold_day") or 0)
            # A maintenance-only run may already have resolved an older schedule
            # hold with a newer day while schedule itself is not running.
            if schedule_hold and saved_key[0] == schedule.PRIORITY["nte"] and saved_key[1] > schedule_hold:
                schedule_hold = 0
            if saved_hold or schedule_hold:
                official_seed_data["nte_timing_hold_day"] = max(saved_hold, schedule_hold)
        if game.key == "endfield":
            saved_hold = int(persisted_vstate.get("endfield_regional_hold_ts") or 0)
            schedule_hold = int(raw_prev_data.get("endfield_regional_hold_ts") or 0)
            if schedule_hold and saved_key[0] == schedule.PRIORITY["endfield"] and saved_key[1] > schedule_hold:
                schedule_hold = 0
            if saved_hold or schedule_hold:
                official_seed_data["endfield_regional_hold_ts"] = max(saved_hold, schedule_hold)
        for key in ("release_date", "release_date_source", "release_date_conflict", "wiki_release_date"):
            if raw_prev_data.get(key):
                official_seed_data[key] = copy.deepcopy(raw_prev_data[key])
        if raw_prev_prov.get("release_date"):
            official_seed_prov["release_date"] = list(raw_prev_prov["release_date"])
        invalid_publication = persisted_vstate.get("preinstall_publication_ts")
        if (invalid_publication and official_seed_data.get("preinstall_ts") == invalid_publication
                and not raw_prev_data.get("preinstall_clock_explicit")):
            official_seed_data.pop("preinstall_ts", None)
            official_seed_prov.pop("preinstall_ts", None)
        if raw_prev_data.get("preinstall_clock_explicit"):
            official_seed_data["preinstall_clock_explicit"] = True
        official_rec = {"data": official_seed_data, "prov": official_seed_prov}

        # Merge official items ONLY onto official provenance so prior rank-100 overrides can never
        # shadow a newly published official notice, and estimates remain cleanly separated.
        merged_official = schedule.merge(
            game, ver, ver_extracts, official_rec, {}, {}, now, [], lead_h=lead_h
        )
        notice = ov.get("release_date_notice") if isinstance(ov, dict) else None
        if isinstance(notice, dict) and notice.get("reviewed") is True:
            schedule.apply_release_notice(game, merged_official, official_rec["prov"], notice, now)
        release_evidence[ver] = merged_official
        ov = _endfield_reviewed_launch_media(game, ver, merged_official, raw_prev_data,
                                             persisted_vstate, game_overrides or {}, ov, now)
        est_fields = set(merged_official.get("estimated") or [])
        prov = official_rec.get("prov") or {}
        is_postponed = bool(merged_official.get("maint_postponed"))
        notice_prov = prov.get("maint_postponed" if is_postponed else "maint_start_ts")
        timing_notice = None
        if isinstance(notice_prov, (list, tuple)) and len(notice_prov) >= 2:
            timing_notice = {"postponed": is_postponed, "rank": notice_prov[0], "ts": notice_prov[1]}
            if not is_postponed and merged_official.get("maint_start_ts"):
                timing_notice["start_ts"] = int(merged_official["maint_start_ts"])
                timing_notice["end_ts"] = merged_official.get("maint_end_ts")
            if timing_notice_key(timing_notice) == (0, 0):
                timing_notice = None

        pre_ts: int | None = None
        pre_est = False
        pre_obs = False
        pre_prov = ""
        pre_src = ""
        start_ts: int | None = None
        end_ts: int | None = None
        maint_est = False
        maint_prov = ""
        maint_src = ""

        # 1. Official published values (rank >= official_min_rank / non-estimated from official posts).
        raw_pre = merged_official.get("preinstall_ts")
        if raw_pre and "preinstall_ts" not in est_fields and prov.get("preinstall_ts", [50])[0] >= official_min_rank:
            pre_ts = int(raw_pre)
            pre_prov = "official"

        raw_start = merged_official.get("maint_start_ts")
        if raw_start and "maint_start_ts" not in est_fields and prov.get("maint_start_ts", [50])[0] >= official_min_rank:
            start_ts = int(raw_start)
            maint_prov = "official"
            is_postponed = False
            raw_end = merged_official.get("maint_end_ts")
            if raw_end and "maint_end_ts" not in est_fields and int(raw_end) > start_ts:
                end_ts = int(raw_end)

        # 2. Explicit overrides (beat launcher observation & cadence predictions; Official wins
        #    when published, while overrides fill missing fields or shift holiday dates).
        if isinstance(ov, dict) and ov:
            ov_pre = schedule._to_ts(ov.get("preinstall_ts")) if "preinstall_ts" in ov else None
            ov_start = schedule._to_ts(ov.get("maint_start_ts")) if "maint_start_ts" in ov else None
            ov_end = schedule._to_ts(ov.get("maint_end_ts")) if "maint_end_ts" in ov else None
            if pre_ts is None and ov_pre:
                pre_ts = ov_pre
                pre_est = False
                pre_obs = False
                pre_prov = "override"
            if start_ts is None and ov_start:
                start_ts = ov_start
                maint_est = False
                maint_prov = "override"
                is_postponed = False
                if ov_end:
                    end_ts = ov_end
                elif ov.get("maint_hours"):
                    end_ts = int(start_ts + float(ov["maint_hours"]) * 3600)
                else:
                    # Unknown maintenance end time in override must never be invented.
                    end_ts = None
            elif start_ts is not None and end_ts is None:
                if ov_end:
                    end_ts = ov_end
                elif ov.get("maint_hours"):
                    end_ts = int(start_ts + float(ov["maint_hours"]) * 3600)

        # 3. Launcher availability fallback: persist and reuse the FIRST-OBSERVED timestamp
        #    rather than a moving `now`, and mark provenance explicitly as `observed`.
        persisted_obs = int(persisted_vstate.get("observed_preinstall_ts") or 0)
        announced = int(merged_official.get("preinstall_announced_ts") or invalid_publication or 0)
        notice_available = (game.key not in ("nte", "silverpalace", "endfield")
                            and 0 < announced <= now)
        endfield_available = (game.key == "endfield" and start_ts and now < start_ts and any(
            e.item.source == "endfield" and e.item.official and e.item.published_ts <= now
            and e.fields.get("preinstall_available") for e in ver_extracts
        ))
        if pre_ts is None and game.key != "nte" and (pre_ver == ver or persisted_obs > 0 or endfield_available or notice_available):
            pre_ts = persisted_obs if persisted_obs > 0 else (announced if notice_available else int(now))
            pre_obs = True
            pre_est = False
            pre_prov = "observed"
            pre_src = ((persisted_vstate.get("preload") or {}).get("observed_source") if persisted_obs else "") or (
                "official notice observation" if game.key == "endfield" or
                (notice_available and not persisted_obs and pre_ver != ver) else "launcher observation")

        # 4a. Non-cadence schedule estimates (e.g. countdown sites on 5w / 7w shifted patches)
        #     beat generic +42d cadence math while remaining strictly below official/override/observed.
        est_src_label = str((raw_prev_data.get("estimate_sources") or [""])[0] or "countdown")
        prev_start_rank = (raw_prev_prov.get("maint_start_ts") or [0])[0]
        if (
            not is_postponed
            and start_ts is None
            and "maint_start_ts" not in ov
            and countdown_min_rank <= prev_start_rank < official_min_rank
            and raw_prev_data.get("maint_start_ts")
        ):
            start_ts = int(raw_prev_data["maint_start_ts"])
            if raw_prev_data.get("maint_end_ts") and int(raw_prev_data["maint_end_ts"]) > start_ts:
                end_ts = int(raw_prev_data["maint_end_ts"])
            maint_est = True
            maint_prov = "estimated"
            maint_src = est_src_label
        prev_pre_rank = (raw_prev_prov.get("preinstall_ts") or [0])[0]
        if (
            not is_postponed
            and pre_ts is None
            and "preinstall_ts" not in ov
            and (countdown_min_rank <= prev_pre_rank < official_min_rank or (maint_est and raw_prev_data.get("preinstall_ts")))
            and raw_prev_data.get("preinstall_ts")
        ):
            pre_ts = int(raw_prev_data["preinstall_ts"])
            pre_est = True
            pre_obs = False
            pre_prov = "estimated"
            pre_src = est_src_label if prev_pre_rank >= countdown_min_rank else "version cadence"

        # 4b. Documented cadence fallback for preload when maintenance start is known and game has cadence.
        if (
            not is_postponed
            and pre_ts is None
            and start_ts is not None
            and game.cadence is not None
            and raw_pre
            and "preinstall_ts" in est_fields
        ):
            pre_ts = int(raw_pre)
            pre_est = True
            pre_obs = False
            pre_prov = "estimated"
            pre_src = "version cadence"

        live_ts: int | None = None
        live_src = ""
        live_observed = False
        live_provenance = ""
        if start_ts:
            for e in ver_extracts:
                done_ts = (e.fields or {}).get("maint_completed_ts")
                if not done_ts or schedule.PRIORITY.get(e.item.source, 0) < schedule.PRIORITY["x"]:
                    continue
                done_ts = int(done_ts)
                if not (int(start_ts) + LIVE_MIN_DOWNTIME_S <= done_ts <= min(now, int(start_ts) + LIVE_WINDOW_S)):
                    continue
                # Only an explicitly numbered, validated NTE publisher article
                # with a real publication timestamp can use this path. The
                # unnumbered social path is separately identity-checked.
                if (game.key == "nte" and (not nte_maintenance._official(e.item, now) or not e.item.published_ts
                                           or schedule.find_version(e.item.full) != ver
                                           or nte_maintenance.global_reopening_status(e.item) != "complete")):
                    continue
                if live_ts is None or done_ts < live_ts:
                    live_ts = done_ts
                    live_observed = game.key == "nte"
                    live_src = "official completion post" if live_observed else e.item.source
                    live_provenance = "observed" if live_observed else "official"

        timing_hold_key = {"nte": "nte_timing_hold_day", "endfield": "endfield_regional_hold_ts"}.get(game.key)
        timing_hold = int(merged_official.get(timing_hold_key) or 0) if timing_hold_key else 0
        if timing_hold:
            # Keep the retained notice in state for reconciliation, but never
            # send, edit, or seed a milestone using contested timing.
            pre_ts = start_ts = end_ts = live_ts = None
            timing_notice = None
        elif game.key == "endfield" and not live_ts and isinstance(ov.get("servers_live"), dict):
            # The operator-reviewed Servers Live authorization for THIS bound
            # launch: explicit evidence (reviewed instant + source URL), not a
            # gateway inference — accepted like a config override, never inside
            # the maintenance window itself, and never for a future instant.
            review = ov["servers_live"]
            reviewed_ts = review.get("reopening_ts")
            source = str(review.get("source_url") or "")
            try:
                parsed = urlsplit(source)
                source_ok = (parsed.scheme == "https" and parsed.hostname == "endfield.gryphline.com"
                             and not parsed.username and not parsed.password
                             and parsed.port in (None, 443) and not parsed.query and not parsed.fragment
                             and re.fullmatch(r"/en-us/news/[0-9]{1,32}", parsed.path or ""))
            except (TypeError, ValueError):
                source_ok = False
            if (review.get("reviewed") is True and source_ok and start_ts
                    and type(reviewed_ts) is int
                    and int(start_ts) + LIVE_MIN_DOWNTIME_S <= reviewed_ts <= now):
                live_ts = reviewed_ts
                live_src = "reviewed operator authorization"
                live_provenance = "override"

        # A matching official update notice may itself carry artwork. Keep it as
        # a lowest-tier fallback rather than dropping media when the launcher and
        # program photo are unavailable. Never borrow from a different version.
        fallback_images = list(merged_official.get("images") or [])
        if game.key in ("nte", "endfield"):
            for extract in ver_extracts:
                item = extract.item
                published = item.published_ts or item.reference_ts
                if (extract.kind == "maintenance" and item.official and item.source == game.key
                        and type(published) is int and 0 < published <= now):
                    for image in item.images or []:
                        if isinstance(image, str) and image not in fallback_images:
                            fallback_images.append(image)
                        if len(fallback_images) >= 12:
                            break

        bound_name, link_evidence = None, None
        if game.key == "endfield":
            # Identity receipts are not timing fields and therefore are not in
            # the official timing seed above. Carry them from either feature's
            # persisted state as well as fresh extracts, but never reconcile a
            # conflicting name or receipt by choosing one arbitrarily.
            sources = (merged_official, raw_prev_data, persisted_vstate)
            names = {data.get("endfield_bound_name") for data in sources
                     if isinstance(data.get("endfield_bound_name"), str) and data.get("endfield_bound_name")}
            receipts = [data["endfield_link_evidence"] for data in sources
                        if isinstance(data.get("endfield_link_evidence"), dict)]
            if len(names) == 1 and (not receipts or all(r == receipts[0] for r in receipts)):
                bound_name = next(iter(names))
                link_evidence = copy.deepcopy(receipts[0]) if receipts else None

        plans[ver] = {
            "version": ver,
            "endfield_bound_name": bound_name,
            "endfield_link_evidence": link_evidence,
            "timing_hold_key": timing_hold_key,
            "timing_hold": timing_hold,
            "live_ts": live_ts,
            "live_provenance": live_provenance if live_ts else "",
            "live_source": live_src,
            "preinstall_ts": pre_ts,
            "preinstall_estimated": pre_est,
            "preinstall_publication_ts": announced if notice_available else None,
            "preinstall_observed": pre_obs,
            "preinstall_provenance": pre_prov,
            "preinstall_source": pre_src,
            "maint_start_ts": start_ts,
            "maint_end_ts": end_ts if (end_ts and start_ts and end_ts > start_ts) else None,
            "maint_estimated": maint_est,
            "maint_provenance": maint_prov,
            "maint_source": maint_src,
            "postponed": is_postponed,
            "timing_notice": timing_notice,
            "schedule_images": fallback_images,
            "override": ov if isinstance(ov, dict) else {},
        }

    # 5. Full cycle prediction (`predict_cycle`) for the upcoming version when no official/override
    #    record exists yet — evaluated at both `now - ACTIVE_WINDOW_S` (so a cycle whose milestone
    #    just crossed `now` is not rolled +42d past the active trigger window) and `now` (so the
    #    successor cycle is projected immediately once maintenance starts, without a 12h blind spot).
    if game.cadence is not None:
        seen_guesses: set[str] = set()
        for ref_now in (max(1, now - ACTIVE_WINDOW_S), now):
            guess = schedule.predict_cycle(game, schedule_records, ref_now, lead_h=lead_h)
            if not guess or not guess.get("version"):
                continue
            raw_ver = str(guess["version"])
            if raw_ver in seen_guesses:
                continue
            seen_guesses.add(raw_ver)
            major_rollover = f"{version_key(raw_ver)[0] + 1}.0"
            gver = major_rollover if major_rollover in plans else raw_ver
            ov = copy.deepcopy((game_overrides or {}).get(gver) or {})
            existing = plans.get(gver)
            if existing is None:
                plans[gver] = {
                    "version": gver,
                    "preinstall_ts": int(guess["preinstall_ts"]) if guess.get("preinstall_ts") else None,
                    "preinstall_estimated": True,
                    "preinstall_observed": False,
                    "preinstall_provenance": "estimated",
                    "preinstall_source": "version cadence",
                    "maint_start_ts": int(guess["maint_start_ts"]) if guess.get("maint_start_ts") else None,
                    "maint_end_ts": int(guess["maint_end_ts"]) if guess.get("maint_end_ts") else None,
                    "maint_estimated": True,
                    "maint_provenance": "estimated",
                    "maint_source": "version cadence",
                    "schedule_images": [],
                    "override": ov if isinstance(ov, dict) else {},
                }
            elif not existing.get("postponed"):
                if existing["preinstall_ts"] is None and "preinstall_ts" not in ov and guess.get("preinstall_ts"):
                    existing["preinstall_ts"] = int(guess["preinstall_ts"])
                    existing["preinstall_estimated"] = True
                    existing["preinstall_observed"] = False
                    existing["preinstall_provenance"] = "estimated"
                    existing["preinstall_source"] = "version cadence"
                if existing["maint_start_ts"] is None and "maint_start_ts" not in ov and guess.get("maint_start_ts"):
                    existing["maint_start_ts"] = int(guess["maint_start_ts"])
                    existing["maint_end_ts"] = int(guess["maint_end_ts"]) if guess.get("maint_end_ts") else None
                    existing["maint_estimated"] = True
                    existing["maint_provenance"] = "estimated"
                    existing["maint_source"] = "version cadence"

    # A schedule's published release day can disprove timing estimates here too.
    # This planner has its own cadence fallback, independent of the schedule merge;
    # never let that fallback resurrect the very dates the card rejected.
    for ver, plan in plans.items():
        evidence = release_evidence.get(ver) or ((schedule_records or {}).get(ver) or {}).get("data") or {}
        # The day is official, the hours remain pattern estimates. Apply the same
        # release-day anchor as Feature 1 after all independent cadence fallbacks.
        ov = plan.get("override") or {}
        guess = schedule.release_pattern(game, evidence, now, lead_h)
        clock = plan.get("maint_end_ts") or plan.get("maint_start_ts")
        if (guess and not plan.get("postponed")
                and (not clock or schedule.timing_estimate_conflicts(game, evidence, clock))
                and plan.get("maint_provenance") in ("", "estimated")
                and not any(k in ov for k in ("maint_start_ts", "maint_end_ts"))):
            plan.update(maint_start_ts=guess["maint_start_ts"], maint_end_ts=guess["maint_end_ts"],
                        maint_estimated=True, maint_provenance="estimated",
                        maint_source="official release day + version cadence")
            if (guess.get("preinstall_ts") and "preinstall_ts" not in ov
                    and plan.get("preinstall_provenance") in ("", "estimated")):
                plan.update(preinstall_ts=guess["preinstall_ts"], preinstall_estimated=True,
                            preinstall_observed=False, preinstall_provenance="estimated",
                            preinstall_source="official release day + version cadence")
        clock = plan.get("maint_end_ts") or plan.get("maint_start_ts")
        if (plan.get("maint_provenance") == "estimated"
                and schedule.timing_estimate_conflicts(game, evidence, clock)):
            plan.update(maint_start_ts=None, maint_end_ts=None, maint_estimated=False,
                        maint_provenance="", maint_source="")
            if plan.get("preinstall_provenance") == "estimated":
                plan.update(preinstall_ts=None, preinstall_estimated=False,
                            preinstall_provenance="", preinstall_source="")
        pre, start = plan.get("preinstall_ts"), plan.get("maint_start_ts")
        day = schedule.release_day(evidence)
        invalid_pre = type(pre) is int and type(start) is int and pre >= start
        if day and type(pre) is int and schedule.TS_MIN <= pre <= schedule.TS_MAX and game.cadence:
            invalid_pre |= datetime.fromtimestamp(pre, game.cadence.tz).date().isoformat() > day
        invalid_pre |= bool(evidence.get("release_date_conflict"))
        if plan.get("preinstall_provenance") == "estimated" and invalid_pre:
            plan.update(preinstall_ts=None, preinstall_estimated=False,
                        preinstall_provenance="", preinstall_source="")
    return plans


async def resolve_launch_media(
    ctx,
    game: Game,
    version: str,
    plan: dict,
    version_state: dict,
    *,
    basic_info: dict[str, list[dict]],
    program_pins: dict,
    kuro_media: dict | None = None,
    versions_state: dict | None = None,
    verified_cache: dict[str, bool] | None = None,
    get_kuro_notice=None,
    get_endfield_art=None,
) -> tuple[int, str | None]:
    """Select and verify media strictly following priority, identity-lock, and renewal rules:

      Priority 1: Matching-version launch video
      Priority 2: Matching-version launch artwork / WebP; Kuro launchers: the
                  version's official Update Maintenance Notice article art (Feature 3)
      Priority 3: Kuro only — matching-version official X / HoYoLAB Special Program
                  artwork (other launchers return it at Priority 4)
      Priority 4: Matching-version official X / HoYoLAB Special Program artwork (non-Kuro)
      Priority 5: Omit gallery — `(5, None)` non-Kuro, `(4, None)` Kuro

    Launch/version identity (`lock["version"]`) is separated from selected media tier:
      * Locking launch artwork (`tier 2`) binds the card to `version` and rejects Phase II or
        other-version assets, while STILL permitting a matching-version launch video (`tier 1`)
        to upgrade the card inside the bounded late-edit window.
      * When a locked Tier 1 video URL expires (e.g. signed WuWa `auth_key`), same-tier renewal
        is approved ONLY when `_corroborated_same_asset` proves identical launch asset identity;
        otherwise selection falls back cleanly to matching-version artwork / notice art or
        safe omission.
    """
    now = ctx.now
    pre_ts = plan.get("preinstall_ts")
    start_ts = plan.get("maint_start_ts")
    ov = plan.get("override") or {}
    vinfo = ctx.versions.get(game.key) or {}
    lock = version_state.setdefault("launch_media", {})

    # Kuro (WuWa) runs the compact ladder — video → version notice art → program
    # art → omit (tiers 1-4). Every other launcher keeps the original numbering
    # where program art is tier 4 and omission is tier 5 (tier 3 unused).
    is_kuro = game.launcher.get("type") == "kuro"
    program_tier = 3 if is_kuro else 4
    omit_tier = 4 if is_kuro else 5

    locked_ver = str(lock.get("version") or "").strip()
    if locked_ver and locked_ver != version:
        return omit_tier, None

    launcher_matches = (vinfo.get("pre") == version) or (vinfo.get("live") == version)

    # Gather structured fresh candidates with binding identity metadata.
    fresh_videos: list[tuple[str, dict]] = []
    fresh_artworks: list[tuple[str, dict]] = []

    if ov.get("launch_video"):
        u = str(ov["launch_video"]).strip()
        # A pinned SHA-256 (``launch_video_sha256``, parallel to the existing
        # ``launch_image_sha256``) lets a reviewed mutable-mirror pin verify by
        # content digest instead of only the one global reviewed-URL constant;
        # without it the candidate keeps the legacy hash-less behaviour.
        fresh_videos.append(
            (u, _build_asset_meta(u, version, explicit_version_link=True,
                                  extra={"asset_id": f"override:{version}:video",
                                         "hash": str(ov.get("launch_video_sha256") or "")}))
        )
    if ov.get("launch_image"):
        u = str(ov["launch_image"]).strip()
        fresh_artworks.append(
            (u, _build_asset_meta(u, version, explicit_version_link=True,
                                  extra={"asset_id": f"override:{version}:image",
                                         "hash": str(ov.get("launch_image_sha256") or "")}))
        )
    nte_observed = plan.get("nte_observed_background")
    if (game.key == "nte" and "launch_video" not in ov and isinstance(nte_observed, dict)
            and nte_observed.get("owner") == version
            and _background_video_ok(nte_observed)):
        url, digest = nte_observed["video"], nte_observed["sha256"]
        fresh_videos.append((url, _build_asset_meta(
            url, version, extra={"asset_id": f"nte-feed-observed:{version}", "hash": digest,
                                 "slot": "observed-launch-background"})))
    if (game.key == "nte" and "launch_image" not in ov and isinstance(nte_observed, dict)
            and nte_observed.get("owner") == version and nte_observed.get("image_changed") is True
            and _background_image_ok(nte_observed)):
        url, digest = nte_observed["image"], nte_observed["image_sha256"]
        fresh_artworks.append((url, _build_asset_meta(
            url, version, extra={"asset_id": f"nte-feed-observed:{version}", "hash": digest,
                                 "slot": "observed-launch-background"})))
    for observed_background in (plan.get("endfield_observed_background"), plan.get("endfield_mirror_background")):
        if (game.key == "endfield" and "launch_video" not in ov and isinstance(observed_background, dict)
                and observed_background.get("owner") == version and observed_background.get("video")):
            url = observed_background["video"]
            digest = observed_background.get("sha256") or ""
            if not url.startswith("https://peebify.net/") or endfield_launcher_mirror.valid_video(url, digest):
                fresh_videos.append((url, _build_asset_meta(
                    url, version, explicit_version_link=False,
                    extra={"asset_id": f"endfield-observed:{version}", "hash": digest,
                           "slot": "observed-launch-background"})))

    if game.launcher.get("type") == "hoyoplay":
        gid = str(game.launcher.get("game_id") or "")
        live_only_ver = str(vinfo.get("live") or "") if not vinfo.get("pre") else ""
        for entry in basic_info.get(gid) or []:
            links = entry.get("links") or []
            link_versions = [find_version(u) for u in links if find_version(u)]
            if live_only_ver and (not link_versions or live_only_ver in link_versions):
                # Without a `pre` the launcher's un-linked backgrounds are read as the live version's —
                # except an asset dated inside THIS (later) launch's window, which is this launch's
                # even before `pre_download` flips (uploads land days ahead of the pre-load).
                _record_seen_media(
                    versions_state,
                    live_only_ver,
                    [
                        u for u in (entry.get("video"), entry.get("background"))
                        if u and not (
                            version_key(live_only_ver) < version_key(version)
                            and _dated_inside_launch_window(u, preinstall_ts=pre_ts, maint_start_ts=start_ts)
                        )
                    ],
                )
            if link_versions and version not in link_versions:
                continue
            explicit_match = version in link_versions
            if not explicit_match and not launcher_matches:
                continue
            entry_id = str(entry.get("id") or "").strip()
            vid = entry.get("video") or ""
            if (
                vid
                and (
                    explicit_match
                    or not _url_used_by_prior_version(
                        vid, version, versions_state, preinstall_ts=pre_ts, maint_start_ts=start_ts
                    )
                )
                and _is_launch_window_compatible(
                    vid,
                    now=now,
                    preinstall_ts=pre_ts,
                    maint_start_ts=start_ts,
                    explicit_version_link=explicit_match,
                )
            ):
                fresh_videos.append((
                    vid,
                    _build_asset_meta(
                        vid,
                        version,
                        explicit_version_link=explicit_match,
                        extra={"asset_id": entry_id, "hash": entry.get("video_md5") or ""},
                    ),
                ))
            art = entry.get("background") or ""
            if (
                art
                and (
                    explicit_match
                    or not _url_used_by_prior_version(
                        art, version, versions_state, preinstall_ts=pre_ts, maint_start_ts=start_ts
                    )
                )
                and _is_launch_window_compatible(
                    art,
                    now=now,
                    preinstall_ts=pre_ts,
                    maint_start_ts=start_ts,
                    explicit_version_link=explicit_match,
                )
            ):
                fresh_artworks.append((
                    art,
                    _build_asset_meta(
                        art,
                        version,
                        explicit_version_link=explicit_match,
                        extra={"asset_id": entry_id, "hash": entry.get("background_md5") or ""},
                    ),
                ))
    elif game.launcher.get("type") == "kuro":
        slots: list[dict] = []
        for slot_key in ("pre_media", "live_media"):
            slot = vinfo.get(slot_key)
            if isinstance(slot, dict):
                slots.append(slot)
        live_ver_str = str(vinfo.get("live") or "").strip()
        if isinstance(kuro_media, dict) and (kuro_media.get("video") or kuro_media.get("artwork")):
            # Tagged by `_attribute_kuro_background` (`""` = owner unknown: offered to nobody);
            # an untagged dict keeps the legacy reading (the live version's background).
            bg_owner = str(kuro_media["version"] or "").strip() if "version" in kuro_media else live_ver_str
            if bg_owner:
                slots.append({**kuro_media, "version": bg_owner})
        for slot in slots:
            slot_ver = str(slot.get("version") or "").strip()
            if slot_ver and slot_ver != version:
                _record_seen_media(
                    versions_state,
                    slot_ver,
                    [u for u in (slot.get("video"), slot.get("artwork")) if u],
                )
                continue
            if slot_ver != version:
                continue
            # Kuro paths carry no date: the CDN `Last-Modified` (3.7's `.mp4`: 2026-09-30, ~1.5h after
            # 3.7 went live) stands in, so a prior patch's background is rejected by date as well.
            vid = slot.get("video") or ""
            vmeta_raw = dict(slot.get("video_meta")) if isinstance(slot.get("video_meta"), dict) else {}
            if slot.get("video_md5") and not vmeta_raw.get("hash"):
                vmeta_raw["hash"] = str(slot["video_md5"]).strip()
            vid_ts = await _undated_asset_upload_ts(ctx.fetcher, vid, now, cache=verified_cache) if vid else None
            if (
                vid
                and not _url_used_by_prior_version(
                    vid, version, versions_state, preinstall_ts=pre_ts, maint_start_ts=start_ts, upload_ts=vid_ts
                )
                and _is_launch_window_compatible(
                    vid, now=now, preinstall_ts=pre_ts, maint_start_ts=start_ts, upload_ts=vid_ts
                )
            ):
                fresh_videos.append((vid, _build_asset_meta(vid, version, extra=vmeta_raw)))
            art = slot.get("artwork") or ""
            ameta_raw = dict(slot.get("artwork_meta")) if isinstance(slot.get("artwork_meta"), dict) else {}
            if slot.get("artwork_md5") and not ameta_raw.get("hash"):
                ameta_raw["hash"] = str(slot["artwork_md5"]).strip()
            art_ts = await _undated_asset_upload_ts(ctx.fetcher, art, now, cache=verified_cache) if art else None
            if (
                art
                and not _url_used_by_prior_version(
                    art, version, versions_state, preinstall_ts=pre_ts, maint_start_ts=start_ts, upload_ts=art_ts
                )
                and _is_launch_window_compatible(
                    art, now=now, preinstall_ts=pre_ts, maint_start_ts=start_ts, upload_ts=art_ts
                )
            ):
                fresh_artworks.append((art, _build_asset_meta(art, version, extra=ameta_raw)))

    # --- Priority 1: Matching-version launch video ---
    locked_video = str(lock.get("video") or "").strip()
    locked_vmeta = lock.get("video_meta") if isinstance(lock.get("video_meta"), dict) else {}
    if locked_video:
        if await _verify_launch_video(ctx.fetcher, locked_video, now, cache=verified_cache,
                                      expected_sha256=str(locked_vmeta.get("hash") or "")):
            return 1, locked_video
        # Locked video expired / unreachable: approve ONLY a corroborated renewal for the exact
        # same launch asset (never bare host/path equality alone).
        for cand_url, cand_meta in fresh_videos:
            if _corroborated_same_asset(cand_url, cand_meta, locked_video, locked_vmeta, version) and await _verify_launch_video(
                ctx.fetcher, cand_url, now, cache=verified_cache, expected_sha256=str(cand_meta.get("hash") or "")
            ):
                lock["video"] = cand_url
                lock["video_meta"] = cand_meta
                lock["renewed_at"] = now
                return 1, cand_url
    else:
        # No video locked yet: allow matching-version launch video even if Tier 2 artwork was
        # locked earlier, provided the candidate matches this launch identity and launch window.
        locked_ameta = lock.get("artwork_meta") if isinstance(lock.get("artwork_meta"), dict) else {}
        locked_aid = str(locked_ameta.get("asset_id") or "").strip()
        for cand_url, cand_meta in fresh_videos:
            cand_aid = str(cand_meta.get("asset_id") or "").strip()
            # Reject an unrelated undated candidate if an explicit version-linked background
            # was locked first; allow launch-dated shortlink ID rotations (e.g. Oct 19
            # static .webp -> Oct 21 animated .webm inside the launch window).
            if (
                locked_aid
                and cand_aid
                and cand_aid != locked_aid
                and locked_ameta.get("explicit_link")
                and not cand_meta.get("explicit_link")
                and not cand_meta.get("upload_ts")
                and not (game.key in ("endfield", "nte") and cand_meta.get("slot") == "observed-launch-background")
            ):
                continue
            if await _verify_launch_video(ctx.fetcher, cand_url, now, cache=verified_cache,
                                          expected_sha256=str(cand_meta.get("hash") or "")):
                lock["version"] = version
                lock["video"] = cand_url
                lock["video_meta"] = cand_meta
                # Kuro never persists the companion artwork: its tier 2 is the
                # version's notice article, and a first-frame hash would poison
                # re-verification of that article URL.
                if not is_kuro and not lock.get("artwork"):
                    for art_url, art_meta in fresh_artworks:
                        if await _verify_launch_artwork(ctx.fetcher, art_url, now, cache=verified_cache,
                                                        expected_sha256=str(art_meta.get("hash") or "")):
                            lock["artwork"] = art_url
                            lock["artwork_meta"] = art_meta
                            break
                lock["locked"] = True
                lock.setdefault("locked_at", now)
                return 1, cand_url

    if game.key == "endfield" and ("launch_image" not in ov or ov["launch_image"]):
        # The official notice's own article cover (full resolution, the same
        # endfield.gryphline.com news page the notice came from) outranks the
        # launcher's small banner thumb: a 520x292 launcher preview must never
        # stand in for the publisher's 1600x900 article art when both exist.
        for img in plan.get("schedule_images") or []:
            u = upgrade(str(img or "").strip())
            if (u and safe_url(u) == u and not _is_video_url(u)
                    and u not in {existing for existing, _ in fresh_artworks}):
                fresh_artworks.append((u, _build_asset_meta(
                    u, version, explicit_version_link=True,
                    extra={"asset_id": "official-notice", "slot": "notice-article-cover"})))
    # The launcher links banner art to a named update article, not the separate
    # unversioned video. An existing program can use it only with its persisted
    # reviewed name binding; an unbound program must never borrow it by date.
    endfield_name = _endfield_launch_name(version, plan) if game.key == "endfield" else ""
    if (endfield_name and callable(get_endfield_art)
            and ("launch_image" not in ov or ov["launch_image"])
            and (not lock.get("artwork") or not await _verify_url(ctx.fetcher, str(lock["artwork"]), now,
                                                                  cache=verified_cache))):
        data = (await get_endfield_art()).get(endfield_name)
        if isinstance(data, dict) and data.get("artwork") and data.get("article_id"):
            url = data["artwork"]
            fresh_artworks.append((url, _build_asset_meta(
                url, version, explicit_version_link=True,
                extra={"asset_id": f"gryphline-news:{data['article_id']}", "slot": "launcher-banner"})))

    # --- Priority 2 (Kuro): the version's official Update Maintenance Notice art ---
    # Feature 3 already reads this article daily; its title carries the version
    # ("Wuthering Waves Version X.Y Update Maintenance Notice" for every version
    # 1.1-4.0), so identity is exact without any date guess and the art is live
    # days before pre-load. Nothing is locked: the title match re-derives the
    # same answer on every run, and the notice has no hash to persist.
    if is_kuro and callable(get_kuro_notice):
        notice = await get_kuro_notice(version)
        notice_img = str((notice or {}).get("image") or "") if isinstance(notice, dict) else ""
        if notice_img and await _verify_url(ctx.fetcher, notice_img, now, cache=verified_cache):
            return 2, notice_img

    # --- Priority 2: Matching-version launch artwork / WebP (non-Kuro) ---
    # Kuro launch artwork (the launcher's first frame) is not a primary source:
    # it lags the notice article and re-appears only as a companion on video cards.
    if not is_kuro:
        locked_art = str(lock.get("artwork") or "").strip()
        locked_ameta = lock.get("artwork_meta") if isinstance(lock.get("artwork_meta"), dict) else {}
        if locked_art:
            if await _verify_launch_artwork(ctx.fetcher, locked_art, now, cache=verified_cache,
                                            expected_sha256=str(locked_ameta.get("hash") or "")):
                return 2, locked_art
            for cand_url, cand_meta in fresh_artworks:
                if _corroborated_same_asset(cand_url, cand_meta, locked_art, locked_ameta, version) and await _verify_launch_artwork(
                    ctx.fetcher, cand_url, now, cache=verified_cache, expected_sha256=str(cand_meta.get("hash") or "")
                ):
                    lock["artwork"] = cand_url
                    lock["artwork_meta"] = cand_meta
                    lock["renewed_at"] = now
                    return 2, cand_url
        else:
            for cand_url, cand_meta in fresh_artworks:
                if await _verify_launch_artwork(ctx.fetcher, cand_url, now, cache=verified_cache,
                                                expected_sha256=str(cand_meta.get("hash") or "")):
                    lock["version"] = version
                    lock["artwork"] = cand_url
                    lock["artwork_meta"] = cand_meta
                    lock["locked"] = True
                    lock.setdefault("locked_at", now)
                    return 2, cand_url

    # --- Priority 4 (Kuro: 3): Matching-version official X / HoYoLAB Special Program artwork ---
    program_candidates: list[str] = []
    if ov.get("image") and not _is_video_url(str(ov["image"])):
        program_candidates.append(upgrade(str(ov["image"]).strip()))
    pinned_entry = ((program_pins.get(game.key) or {}).get(version) or {})
    if game.key == "endfield" and not pinned_entry:
        # Endfield's launch identities are name-keyed: the reviewed pin is
        # stored under the patch name the identity carries, or under the
        # version number that name resolves to in the reviewed registry.
        name = _endfield_launch_name(version, plan)
        if name:
            pinned_entry = (program_pins.get(game.key) or {}).get(name) or {}
        if not pinned_entry:
            ver_num = str((game.reviewed_display_versions or {}).get(name or "", "") or "")
            if ver_num:
                pinned_entry = (program_pins.get(game.key) or {}).get(ver_num) or {}
    if isinstance(pinned_entry, dict) and pinned_entry.get("image"):
        program_candidates.append(twimg_orig(str(pinned_entry["image"]).strip()))
    for img in plan.get("schedule_images") or []:
        if img and not _is_video_url(img):
            program_candidates.append(upgrade(str(img).strip()))
    seen_prog: set[str] = set()
    for prog_url in program_candidates:
        if not prog_url or prog_url in seen_prog:
            continue
        seen_prog.add(prog_url)
        if await _verify_url(ctx.fetcher, prog_url, now, cache=verified_cache):
            return program_tier, prog_url

    # An unreachable pin or schedule image must not hide an otherwise usable
    # official program image. Keep this lookup after all preferred candidates,
    # and preserve the nonnumeric Endfield identity guard.
    if (not (game.key == "endfield" and version.startswith(("name:", "program:")))
            and callable(getattr(ctx.fetcher, "get_json", None))):
        from .runner import find_program

        hit = await find_program(ctx, game, version)
        for img in (hit or {}).get("images") or []:
            if not img or _is_video_url(img):
                continue
            prog_url = upgrade(str(img).strip())
            if prog_url and prog_url not in seen_prog:
                seen_prog.add(prog_url)
                if await _verify_url(ctx.fetcher, prog_url, now, cache=verified_cache):
                    return program_tier, prog_url

    # --- Priority 5: Omit gallery ---
    return omit_tier, None


async def _ensure_inputs_for_games(ctx, target_games: list[Game]) -> None:
    """Gather ONLY the launcher + official announcement inputs needed by `target_games`.

    When `schedule` or `codes` already gathered them earlier in the same run, reuses
    `ctx.versions` and `ctx.items` with zero duplicate requests. In maintenance-only
    mode, avoids all unrelated sources (`CodeSources`, countdown sites, banner feeds,
    wikis, calendars, and unconfigured games).
    """
    missing_ver_hyp = any(
        g.launcher.get("type") == "hoyoplay" and g.key not in ctx.versions for g in target_games
    )
    missing_ver_kuro = any(
        g.launcher.get("type") == "kuro" and g.key not in ctx.versions for g in target_games
    )
    if missing_ver_hyp or missing_ver_kuro:
        async def _empty() -> dict:
            return {}

        hyp, kr = await asyncio.gather(
            launcher.hoyoplay_versions(ctx.fetcher) if missing_ver_hyp else _empty(),
            kuro.launcher_versions(ctx.fetcher) if missing_ver_kuro else _empty(),
        )
        for g in target_games:
            t = g.launcher.get("type")
            if t == "hoyoplay" and g.launcher.get("game_id") in hyp:
                ctx.versions[g.key] = hyp[g.launcher["game_id"]]
            elif t == "kuro" and kr:
                ctx.versions[g.key] = kr

    since = ctx.now - ctx.settings.lookback_hours * 3600
    missing_item_games = [g for g in target_games if g.key not in ctx.items]
    if missing_item_games:
        async def _collect_one(g: Game) -> None:
            try:
                want = schedule.wants(g)
                probe = Probe(ctx.fetcher)
                x_client = getattr(ctx, "x", None)
                parts = await asyncio.gather(
                    hoyolab.fetch_items(probe, g, want, since),
                    kuro.fetch_items(probe, g, want, since),
                    x_client.items(g, want, since) if x_client is not None else asyncio.sleep(0, result=[]),
                    new_schedule.fetch_items(ctx.fetcher, g, want, since, ctx.now),
                )
                articles = parts[-1]
                items = [it for part in parts if part is not None for it in part]
                x_reachable = getattr(x_client, "reachable", None) if x_client is not None else ()
                x_ok = True if x_reachable is None else any(a.lower() in x_reachable for a in g.x_accounts)
                new_source = g.key in ("nte", "endfield")
                has_primary_api = bool(g.hoyolab_gid or g.kuro_news or new_source)
                primary_ok = (articles is not None if new_source else (not has_primary_api or probe.ok > 0))
                if new_source and articles is None:
                    ctx.warnings.append(RetryableWarning(
                        f"{g.short} maintenance: official article scan incomplete or unavailable"))
                if getattr(ctx, "reddit", None) is not None and ctx.settings.reddit_enabled and (not x_ok or not primary_ok):
                    items.extend(await ctx.reddit.items(g, want, since))
                ctx.items[g.key] = items
            except Exception as exc:  # noqa: BLE001 — isolate standalone collection per game
                log.exception("maintenance input collection failed for %s", g.key)
                message = f"{g.short} maintenance: input collection failed ({type(exc).__name__})"
                ctx.warnings.append(RetryableWarning(message) if isinstance(exc, (OSError, TimeoutError)) else message)
                ctx.items.setdefault(g.key, [])

        await asyncio.gather(*(_collect_one(g) for g in missing_item_games))


async def _resolve_live_signal(ctx, game: Game, ver: str, plan: dict, vstate: dict, record: dict,
                               *, ephemeral: bool) -> tuple[int | None, bool, str, str]:
    """`(live_ts, observed, provenance, source)` for the Servers Live milestone of `ver`.

    Official completion notices/tweets (already window-checked in `resolve_version_plans`) win.
    Otherwise, for HoYoPlay games whose Maintenance Started card this install posted, the cloud
    gateway's `application_maintenance` flag is read once per run while the version is inside
    `[start + LIVE_MIN_DOWNTIME_S, start + LIVE_WINDOW_S]`; the flip from "seen set for this
    version" to `null` is the reopening (`observed`). Unknown answers change nothing, and the
    endpoint is never asked outside that window, so idle days cost zero requests.
    Kuro's official in-game patch-notes start is an earlier, version-matched official
    reopening signal for WW; launcher resource versions alone never count.
    """
    if plan.get("live_ts"):
        if game.key == "nte":
            entry = vstate.get("maintenance") or {}
            start = plan.get("maint_start_ts")
            events = record.get("nte_events") or {}
            event = events.get(nte_maintenance._key(start)) if type(start) is int and isinstance(events, dict) else None
            if (entry.get("status") != "posted" or entry.get("ts") != start or vstate.get("nte_completion_hold")
                    or (isinstance(event, dict) and (event.get("hold") or event.get("completion_hold")))):
                return None, False, "", ""
        provenance = plan.get("live_provenance") or "official"
        return int(plan["live_ts"]), provenance == "observed", provenance, plan.get("live_source") or ""
    entry = vstate.get("live") or {}
    if entry.get("status") in ("posted", "seeded", "ambiguous"):
        return None, False, "", ""
    maint_entry = vstate.get("maintenance") or {}
    start_ts = plan.get("maint_start_ts")
    if maint_entry.get("status") != "posted" or not start_ts:
        return None, False, "", ""
    if not (int(start_ts) + LIVE_MIN_DOWNTIME_S <= ctx.now <= int(start_ts) + LIVE_WINDOW_S):
        return None, False, "", ""
    if not callable(getattr(ctx.fetcher, "get_json", None)):
        return None, False, "", ""
    if game.launcher.get("type") == "kuro":
        notice_ts = await kuro.live_notice_ts(ctx.fetcher, ver)
        if notice_ts is not None and int(start_ts) <= notice_ts <= ctx.now:
            return notice_ts, False, "official", "in-game patch notes"
        return None, False, "", ""
    if game.launcher.get("type") != "hoyoplay" or game.launcher.get("game_id") not in launcher.MAINT_STATUS:
        return None, False, "", ""
    vinfo = ctx.versions.get(game.key) or {}
    tag = str(vinfo.get("live_tag") or "").strip() or (f"{ver}.0" if ver.count(".") == 1 else ver)
    flag = await launcher.hoyoplay_maintenance_status(ctx.fetcher, game.launcher["game_id"], tag)
    api = record.setdefault("maint_api", {})
    if flag is None:
        return None, False, "", ""
    if flag:
        if api.get("version") != ver or not api.get("seen_set_at"):
            api.update(version=ver, seen_set_at=ctx.now)
            if not ephemeral:
                ctx.state.save()
        api["last_set_at"] = ctx.now
        return None, False, "", ""
    # flag is False: the servers answer again. Only the transition counts.
    if api.get("version") == ver and api.get("seen_set_at"):
        return ctx.now, True, "observed", "maintenance status"
    return None, False, "", ""


def _media_inferred(vstate: dict, media_url: str | None) -> bool:
    lock = vstate.get("launch_media") or {}
    return bool(media_url and any(lock.get(kind) == media_url
                and (lock.get(kind + "_meta") or {}).get("slot") == "observed-launch-background"
                for kind in ("video", "artwork")))


async def _hoyoplay_concurrent_video(ctx, game: Game, version: str, plan: dict, primary: str | None,
                                    basic_info: dict, versions_state: dict, cache: dict) -> str | None:
    """One additional launch video only when the same live launcher snapshot contains both.

    A feed change later is handled by the separate background-observation path;
    this function never manufactures a future phase from a URL or an upload date.
    """
    if game.launcher.get("type") != "hoyoplay" or not primary or not _is_video_url(primary):
        return None
    vinfo = ctx.versions.get(game.key) or {}
    launcher_matches = version in (vinfo.get("pre"), vinfo.get("live"))
    entries = basic_info.get(str(game.launcher.get("game_id") or "")) or []
    eligible = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        url = entry.get("video") or ""
        links = entry.get("links") or []
        linked = [find_version(u) for u in links if find_version(u)]
        if (not url or urlsplit(url).hostname not in _HOYOPLAY_BACKGROUND_HOSTS.get(game.key, ())
                or not _is_video_url(url) or (linked and version not in linked) or (not linked and not launcher_matches)
                or not _is_launch_window_compatible(url, now=ctx.now, preinstall_ts=plan.get("preinstall_ts"),
                    maint_start_ts=plan.get("maint_start_ts"), explicit_version_link=version in linked)
                or (version not in linked and _url_used_by_prior_version(url, version, versions_state,
                    preinstall_ts=plan.get("preinstall_ts"), maint_start_ts=plan.get("maint_start_ts")))):
            continue
        if not any(_same_url_locator(url, prior) for prior in eligible):
            eligible.append(url)
    if primary not in eligible:
        return None  # A reviewed/pinned primary is not proof the second was co-observed.
    # A separately delivered/ambiguous later background is not a missing launch
    # gallery. Keep its independent delivery identity instead of duplicating it.
    state = getattr(ctx, "state", None)
    record = ((state.data.get("maintenance") or {}).get(game.key) or {}) if state else {}
    separate = {e.get("media_url") for e in (record.get("observed_background_posts") or {}).values()
                if isinstance(e, dict) and e.get("status") in ("posted", "ambiguous")}
    phase2 = (versions_state.get(version) or {}).get("phase2") or {}
    if phase2.get("status") in ("posted", "ambiguous"):
        separate.add(phase2.get("media_url"))
    for url in eligible:
        if (url != primary and not any(_same_url_locator(url, other) for other in separate if other)
                and await _verify_launch_video(ctx.fetcher, url, ctx.now, cache=cache)):
            return url
    return None


def _display_identity(game: Game, ver: str, plan: dict, vstate: dict) -> str:
    name = plan.get("endfield_bound_name") or vstate.get("endfield_bound_name")
    if game.key == "endfield" and ver.startswith("program:") and name:
        return "name:" + str(name)
    return ver


def _reviewed_phase2(plan: dict, now: int) -> tuple[str, int] | None:
    """A per-version operator assertion, not an automatic classification of a changed feed.

    `observed_at` is the first observation of availability, not the phase start time. Mutable
    third-party mirrors are excluded: a later replacement at the same URL invalidates the
    reviewed association, and the bounded prefix preflight cannot verify a whole-file hash.
    """
    data = (plan.get("override") or {}).get("phase2_media")
    if not isinstance(data, dict) or data.get("reviewed") is not True:
        return None
    video = data.get("video")
    if (not isinstance(video, str) or not video or video != video.strip()
            or safe_url(video) != video or not _is_video_url(video)):
        return None
    try:
        parts = urlsplit(video)
        if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                or parts.port not in (None, 443) or parts.fragment or "\\" in video
                or any(ord(c) <= 32 or ord(c) == 127 for c in video)
                or parts.hostname.lower() == "peebify.net" or parts.hostname.lower().endswith(".peebify.net")):
            return None
        raw_ts = data.get("observed_at")
        if isinstance(raw_ts, bool):
            return None
        ts = schedule._to_ts(raw_ts)
    except (TypeError, ValueError, OverflowError):
        return None
    if not ts or ts <= 0 or ts > now:
        return None
    return video, int(ts)


def _observed_background_version(game: Game, record: dict, plans: dict, now: int,
                                 *, mirror: bool = False) -> tuple[str, dict, str] | None:
    """Associate a current update (never a phase) with a fresh launcher change.

    Bounds are safety policy, not a publisher schedule: stale observations, an imminent
    next update, competing starts, and installs without a posted or seeded milestone are held.
    """
    memo = record.get("endfield_mirror_background" if mirror and game.key == "endfield" else f"{game.key}_background")
    if mirror and game.key != "endfield":
        return None
    if not isinstance(memo, dict) or memo.get("reused") or memo.get("owner"):
        return None
    first, previous = memo.get("first_seen"), memo.get("previous_seen")
    if (type(first) is not int or type(previous) is not int or previous <= 0 or first <= previous
            or first - previous > 48 * 3600 or not 0 <= now - first <= ACTIVE_WINDOW_S
            or first <= int(record.get("seeded_at") or 0)):
        return None
    video, image = memo.get("video") or "", memo.get("image") or ""
    hosts = _HOYOPLAY_BACKGROUND_HOSTS.get(game.key)
    # Refuse persisted image-only candidates too, retaining all history/receipts.
    if not video or not _is_video_url(video):
        return None
    if hosts:
        identity = memo.get("locator") or ""
        try:
            p = urlsplit(video or image)
            if (not identity or identity != _canonical_url_locator(video or image) or p.scheme != "https"
                    or p.hostname not in hosts or p.username or p.password
                    or p.port not in (None, 443) or p.fragment):
                return None
        except (TypeError, ValueError):
            return None
    elif game.key == "endfield" and mirror:
        if not endfield_launcher_mirror.valid_video(video, memo.get("sha256")):
            return None
        identity = "peebify-sha256:" + memo["sha256"]
    elif game.key == "endfield":
        url = video or image
        try:
            p = urlsplit(url)
            match = re.fullmatch(r"/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/([0-9a-f]{2})/([0-9a-f]{2})/([0-9a-f]{32})\.(?:mp4|webm)", p.path)
            if (p.scheme != "https" or p.hostname != "gl-utils-public.hg-cdn.com" or p.username or p.password
                    or p.port not in (None, 443) or p.query or p.fragment or not match
                    or not match[3].startswith(match[1] + match[2])):
                return None
        except (ValueError, TypeError):
            return None
        identity = url
    else:
        return None
    valid = [(ver, plan) for ver, plan in plans.items() if isinstance(ver, str) and isinstance(plan, dict)
             and type(plan.get("maint_start_ts")) is int]
    # A pending next update may have replaced the launcher ahead of maintenance.
    if any(first < p["maint_start_ts"] <= first + 3 * 86400 for _, p in valid):
        return None
    eligible = [(ver, p) for ver, p in valid if p["maint_start_ts"] <= first]
    if not eligible:
        return None
    latest = max(p["maint_start_ts"] for _, p in eligible)
    matches = [(ver, p) for ver, p in eligible if p["maint_start_ts"] == latest]
    if len(matches) != 1 or not 0 <= first - latest <= 60 * 86400:
        return None
    ver, plan = matches[0]
    if plan.get("maint_provenance") != "official" or plan.get("timing_hold"):
        return None
    if hosts and version_key(ver) == (0, 0):
        return None
    if game.key == "endfield" and not (ver.startswith("name:") or ver.startswith("program:")):
        return None
    vstate = (record.get("versions") or {}).get(ver) or {}
    milestones = [vstate.get(k) or {} for k in ("preload", "maintenance")]
    if mirror:
        # A cross-source switch alone must not duplicate the publisher video.
        # Only an already delivered mirror baseline can authorize later mirror
        # changes; SHA-256 history recognizes re-used assets across URLs.
        prior = (vstate.get("launch_media") or {})
        old_video = prior.get("video")
        old_hash = (prior.get("video_meta") or {}).get("hash")
        if (not endfield_launcher_mirror.valid_video(old_video, old_hash)
                or old_hash not in (memo.get("history") or [])
                or not any(entry.get("status") == "posted" and entry.get("media_url") == old_video for entry in milestones)):
            return None
    if not any(entry.get("status") in ("posted", "seeded") for entry in milestones):
        return None
    # A low-tier first card may still be upgraded to its launch video during its
    # 24-hour window. A locked tier-1 video instead gets a separate later post.
    if any(entry.get("status") == "posted" and int(entry.get("media_tier") or 5) > 1
           and 0 <= first - int(entry.get("posted_at") or 0) <= LATE_MEDIA_EDIT_WINDOW_S
           for entry in milestones):
        return None
    return ver, memo, hashlib.sha256(identity.encode()).hexdigest()


async def _send_observed_background(ctx, game: Game, record: dict, plans: dict, hook: str,
                                    *, ephemeral: bool, verified_cache: dict, mirror: bool = False) -> None:
    if game.key == "endfield" and await _send_endfield_phase2_from_change(
            ctx, game, record, plans, hook, ephemeral=ephemeral, verified_cache=verified_cache):
        return
    candidate = _observed_background_version(game, record, plans, ctx.now, mirror=mirror)
    if not candidate:
        return
    ver, memo, key = candidate
    entries = record.setdefault("observed_background_posts", {})
    if key in entries:
        return
    vstate = record["versions"][ver]
    video = memo.get("video") or ""
    shown = {u for k in ("preload", "maintenance", "phase2")
             for u in ((vstate.get(k) or {}).get("media_url"), (vstate.get(k) or {}).get("additional_media_url")) if u}
    if video and video in shown:
        return
    if video and await _verify_launch_video(ctx.fetcher, video, ctx.now, cache=verified_cache,
                                             expected_sha256=str(memo.get("sha256") or "") if mirror else ""):
        media = video
    else:
        return
    payload = maintenance_payload(game, _display_identity(game, ver, plans[ver], vstate), "background",
                                  start_ts=memo["first_seen"], media_url=media)
    result = await ctx.webhook.send(hook, payload, stop_on_ambiguous=True)
    if result.ambiguous or (result.ok and not result.message_id):
        entries[key] = {"status": "ambiguous", "version": ver, "observed_at": memo["first_seen"],
                        "media_url": media}
        ctx.warnings.append(f"{game.short} {ver} background: ambiguous webhook outcome; held to prevent duplicate repost")
    elif result.ok:
        entries[key] = {"status": "posted", "version": ver, "observed_at": memo["first_seen"],
                        "message_id": result.message_id, "media_url": media}
        ctx.report.append(f"🖼️ {game.short} {ver} background: posted silently (observed change; version timing-associated)")
    else:
        ctx.warnings.append(f"{game.short} {ver} background: Discord send failed ({result.status}); retry within active window")
        return
    if not ephemeral:
        ctx.state.save()


async def _send_endfield_phase2_from_change(ctx, game: Game, record: dict, plans: dict, hook: str,
                                            *, ephemeral: bool, verified_cache: dict) -> bool:
    """A later launcher video inside a launch whose phase-1 video this install delivered.

    A fresh change inside the owning version's window after a locked launch clip
    is a new background, not proof of a second patch phase. Keep the legacy phase2
    state slot and delivery guards for compatibility, but use the phase-neutral
    background title. Provenance remains the unique official timing association
    plus the locked-video identity; no phase calendar is manufactured.
    """
    if game.key != "endfield":
        return False
    seeded_at = int(record.get("seeded_at") or 0)
    entries = record.setdefault("observed_background_posts", {})
    for mirror in (False, True):
        memo = record.get("endfield_mirror_background" if mirror else "endfield_background")
        if not isinstance(memo, dict) or memo.get("reused"):
            continue
        video = memo.get("video") or ""
        first, previous = memo.get("first_seen"), memo.get("previous_seen")
        if (type(first) is not int or type(previous) is not int or previous <= 0 or first <= previous
                or first - previous > 48 * 3600 or not 0 <= ctx.now - first <= ACTIVE_WINDOW_S
                or first <= seeded_at):
            continue
        if not video or not _is_video_url(video):
            continue  # a static slot/cover is never evidence of a new animation
        if video:
            if mirror and not endfield_launcher_mirror.valid_video(video, memo.get("sha256")):
                continue
            if not mirror:
                try:
                    p = urlsplit(video)
                    match = re.fullmatch(
                        r"/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/"
                        r"([0-9a-f]{2})/([0-9a-f]{2})/([0-9a-f]{32})\.(?:mp4|webm)", p.path or "")
                    if (p.scheme != "https" or p.hostname != "gl-utils-public.hg-cdn.com"
                            or p.username or p.password or p.port not in (None, 443) or p.query
                            or p.fragment or not match or not match[3].startswith(match[1] + match[2])):
                        continue
                except (ValueError, TypeError):
                    continue
        url = video
        key = ("peebify-sha256:" + memo["sha256"]) if mirror and video else url
        prior = entries.get(key)
        if isinstance(prior, dict) and prior.get("status") in ("posted", "ambiguous"):
            continue
        matches = []
        for ver, plan in plans.items():
            if not isinstance(ver, str) or not isinstance(plan, dict):
                continue
            start = plan.get("maint_start_ts")
            if (type(start) is not int or plan.get("maint_provenance") != "official" or plan.get("timing_hold")):
                continue
            if not (start - 3 * 86400 <= first <= start + 45 * 86400):
                continue
            vstate = (record.get("versions") or {}).get(ver) or {}
            locked = str(((vstate.get("launch_media") or {}).get("video")) or "")
            if not locked or locked == url:
                continue
            if (vstate.get("phase2") or {}).get("status") in ("posted", "ambiguous", "included"):
                continue
            if any(isinstance(entry, dict) and entry.get("status") in ("posted", "ambiguous")
                   and url in (entry.get("media_url"), entry.get("additional_media_url"))
                   for entry in (vstate.get("preload") or {}, vstate.get("maintenance") or {})):
                continue
            matches.append((ver, plan, vstate))
        if len(matches) != 1:
            continue
        ver, plan, vstate = matches[0]
        if not await _verify_launch_video(ctx.fetcher, url, ctx.now, cache=verified_cache,
                                          expected_sha256=str(memo.get("sha256") or "") if mirror else ""):
            continue
        payload = maintenance_payload(game, _display_identity(game, ver, plan, vstate), "background",
                                      start_ts=first, media_url=url)
        result = await ctx.webhook.send(hook, payload, stop_on_ambiguous=True)
        if result.ambiguous or (result.ok and not result.message_id):
            entries[key] = {"status": "ambiguous", "version": ver, "observed_at": first, "media_url": url}
            vstate["phase2"] = {"status": "ambiguous", "observed_at": first, "attempted_at": ctx.now,
                                "media_url": url}
            if not ephemeral:
                ctx.state.save()
            ctx.warnings.append(f"{game.short} {ver} phase2: ambiguous webhook outcome; held to prevent duplicate repost")
            return True
        if not result.ok:
            ctx.warnings.append(f"{game.short} {ver} phase2: Discord send failed ({result.status}); retry within window")
            return True
        entries[key] = {"status": "posted", "version": ver, "observed_at": first,
                        "message_id": result.message_id, "media_url": url}
        vstate["phase2"] = {"status": "posted", "observed_at": first, "posted_at": ctx.now,
                            "message_id": result.message_id, "media_url": url,
                            "source": "observed-launcher-change"}
        if not ephemeral:
            ctx.state.save()
        ctx.report.append(f"🖼️ {game.short} {ver} phase2: posted silently (second launcher video in the launch window)")
        return True
    return False


async def _milestone_additional_media(ctx, game: Game, plan: dict, media_url: str | None,
                                      verified_cache: dict) -> str | None:
    """The milestone card's second gallery: the publisher's other media for this launch.

    A tier-1 launcher video pairs with the feed's own static KV image (the video's
    poster pair); an image-only card pairs the program/notice art with the
    official notice's full-res article cover. Never duplicates the primary, never
    invents a source: every URL comes from this version's plan media and is
    re-verified here at selection time. Kuro cards do not come through here: their
    galleries are the notice/first-frame KV pair plus `_kuro_concurrent_video`.
    """
    if not media_url:
        return None
    if game.key == "nte" and _is_video_url(media_url):
        background = plan.get("nte_observed_background")
        kv = str((background or {}).get("image") or "")
        kv_digest = (background or {}).get("image_sha256") or ""
        if kv and kv != media_url and _background_image_ok(background):
            if nte_official.valid_vault_url(kv, kv_digest):
                if await _verify_launch_artwork(ctx.fetcher, kv, ctx.now, cache=verified_cache,
                                                expected_sha256=kv_digest):
                    return kv
            elif nte_launcher.valid_image(kv, kv_digest) and await _verify_url(
                    ctx.fetcher, kv, ctx.now, cache=verified_cache):
                return kv
    for img in plan.get("schedule_images") or []:
        u = str(img or "").strip()
        if (u and safe_url(u) == u and not _is_video_url(u) and u != media_url
                and await _verify_url(ctx.fetcher, u, ctx.now, cache=verified_cache)):
            return u
    return None


async def _kuro_concurrent_video(ctx, game: Game, ver: str, plans: dict, primary: str | None,
                                 kmedia: dict | None, versions_state: dict, *,
                                 verified_cache: dict) -> str | None:
    """Kuro's dual-video sibling: a second verified launch video on a video card.

    WuWa joins the dual-video family (HoYoPlay's GI/HSR/ZZZ/Endfield pairs):
    collab-era milestones have shipped two video backgrounds, so a version-matched
    second video — from the launcher's live/prefetch media slots or the
    background JSON media block — rides as the card's secondary gallery. Only a
    video primary may gain a sibling, every candidate passes the same identity,
    launch-window and prior-version gates as Priority 1, and the URL must differ
    from the primary itself.
    """
    if not primary or not _is_video_url(primary):
        return None
    plan = (plans or {}).get(ver) if isinstance(plans, dict) else None
    plan = plan if isinstance(plan, dict) else {}
    pre_ts, start_ts = plan.get("preinstall_ts"), plan.get("maint_start_ts")
    vinfo = ctx.versions.get(game.key) or {}
    cands: list[tuple[str, dict]] = []
    for slot_key in ("pre_media", "live_media"):
        slot = vinfo.get(slot_key) if isinstance(vinfo, dict) else None
        if isinstance(slot, dict) and str(slot.get("version") or "") == ver and slot.get("video"):
            cands.append((str(slot["video"]), dict(slot.get("video_meta") or {})))
    if isinstance(kmedia, dict) and str(kmedia.get("version") or "") == ver and kmedia.get("video"):
        cands.append((str(kmedia["video"]), dict(kmedia.get("video_meta") or {})))
    seen: set[str] = {primary}
    for url, meta in cands:
        if not url or url in seen:
            continue
        seen.add(url)
        upload_ts = await _undated_asset_upload_ts(ctx.fetcher, url, ctx.now, cache=verified_cache)
        if _url_used_by_prior_version(url, ver, versions_state,
                                       preinstall_ts=pre_ts, maint_start_ts=start_ts,
                                       upload_ts=upload_ts):
            continue
        if not _is_launch_window_compatible(url, now=ctx.now, preinstall_ts=pre_ts,
                                            maint_start_ts=start_ts, upload_ts=upload_ts):
            continue
        if await _verify_launch_video(ctx.fetcher, url, ctx.now, cache=verified_cache,
                                      expected_sha256=str(meta.get("hash") or "")):
            return url
    return None


async def _send_reviewed_phase2(ctx, game: Game, ver: str, plan: dict, vstate: dict, hook: str,
                                *, seeded_at: int, ephemeral: bool, verified_cache: dict) -> None:
    """One silent later card, only after this installation posted a launch milestone."""
    if vstate.get("phase2"):
        return
    pair = _reviewed_phase2(plan, ctx.now)
    first = next((vstate.get(kind) for kind in ("preload", "maintenance")
                  if (vstate.get(kind) or {}).get("status") == "posted"), None)
    if not pair or not first:
        return
    video, observed_at = pair
    posted_at = int(first.get("posted_at") or 0)
    observed_posts = ctx.state.maintenance_record(game.key).get("observed_background_posts") or {}
    if any(isinstance(entry, dict) and entry.get("media_url") == video
           and entry.get("status") in ("posted", "ambiguous") for entry in observed_posts.values()):
        return
    # No historical backfill or duplicate of media already posted (or possibly
    # posted) on either milestone, including a later media upgrade.
    shown_or_uncertain = any(
        entry.get("status") in ("posted", "ambiguous")
        and video in (entry.get("media_url"), entry.get("additional_media_url"))
        for entry in (vstate.get("preload") or {}, vstate.get("maintenance") or {})
    )
    if (not posted_at or observed_at <= seeded_at
            or ctx.now - observed_at > ACTIVE_WINDOW_S or shown_or_uncertain
            or not await _verify_launch_video(ctx.fetcher, video, ctx.now, cache=verified_cache)):
        return
    payload = maintenance_payload(game, _display_identity(game, ver, plan, vstate), "phase2",
                                  start_ts=observed_at, media_url=video)
    result = await ctx.webhook.send(hook, payload, stop_on_ambiguous=True)
    if result.ambiguous or (result.ok and not result.message_id):
        vstate["phase2"] = {"status": "ambiguous", "observed_at": observed_at,
                            "attempted_at": ctx.now, "media_url": video}
        if not ephemeral:
            ctx.state.save()
        ctx.warnings.append(f"{game.short} {ver} phase2: ambiguous webhook outcome; held to prevent duplicate repost")
    elif result.ok:
        vstate["phase2"] = {"status": "posted", "observed_at": observed_at, "posted_at": ctx.now,
                            "message_id": result.message_id, "media_url": video}
        if not ephemeral:
            ctx.state.save()
        ctx.report.append(f"🖼️ {game.short} {ver} phase2: posted silently ({result.message_id})")
    else:
        ctx.warnings.append(f"{game.short} {ver} phase2: Discord send failed ({result.status}); retry within active window")


async def _correct_maintenance_end(ctx, game: Game, ver: str, plan: dict, vstate: dict, hook: str, ping,
                                   live_ts: int, *, ephemeral: bool) -> None:
    """Rewrite the posted Maintenance Started card's End Time to the actual reopening moment.

    Silent `PATCH` through the timing-correction budget (`timing_edit_*`), marked `end_actual` so a
    later run's official-end comparison never flips it back to the scheduled time.
    """
    entry = vstate.get("maintenance") or {}
    msg_id = entry.get("message_id")
    if entry.get("status") != "posted" or not msg_id:
        return
    prior_end = entry.get("end_ts")
    if prior_end is not None and abs(int(prior_end) - int(live_ts)) < 60:
        entry["end_actual"] = True
        if not ephemeral:
            ctx.state.save()
        return
    timing_attempts = int(entry.get("timing_edit_attempts") or 0)
    timing_edits = int(entry.get("timing_edit_count") or 0)
    if timing_attempts >= MAX_LATE_MEDIA_ATTEMPTS or timing_edits >= MAX_LATE_EDITS:
        ctx.warnings.append(f"{game.short} {ver} maintenance: end-time correction skipped (edit budget exhausted)")
        return
    start_ts = int(entry.get("ts") or plan.get("maint_start_ts") or live_ts)
    if int(live_ts) <= start_ts:
        return
    card = maintenance_payload(
        game, _display_identity(game, ver, plan, vstate), "maintenance", start_ts=start_ts, end_ts=int(live_ts), ping=ping,
        media_url=entry.get("media_url") or None,
        additional_media_url=entry.get("additional_media_url") or None,
        kv_media_urls=entry.get("kv_media_urls"),
        estimated=bool(plan.get("maint_estimated")) and entry.get("provenance") == "estimated",
        estimate_source=plan.get("maint_source") or "",
        media_inferred=bool(entry.get("media_inferred")),
    )
    res = await ctx.webhook.edit(hook, msg_id, card)
    if res.ok:
        entry["end_ts"] = int(live_ts)
        entry["end_actual"] = True
        entry["edited_at"] = ctx.now
        entry["timing_edit_attempts"] = 0
        entry["timing_edit_count"] = timing_edits + 1
        ctx.report.append(
            f"🕒 {game.short} {ver} maintenance: End Time corrected to the actual reopening ({prior_end}->{int(live_ts)})"
        )
    else:
        entry["timing_edit_attempts"] = timing_attempts + 1
        ctx.warnings.append(f"{game.short} {ver} maintenance: end-time correction failed ({res.status}); card unchanged")
    if not ephemeral:
        ctx.state.save()


async def run(ctx) -> None:
    """Execute one maintenance-announcement pass across opted-in games."""
    if "maintenance" not in ctx.settings.features or not ctx.active:
        return
    if ctx.settings.test_mode:
        ctx.warnings.append(
            "Maintenance test-mode posting is disabled; use preview --kind maintenance or run --only maintenance --dry-run"
        )
        return

    ctx.state.prune_maintenance()
    for key, record in (ctx.state.data.get("maintenance") or {}).items():
        if key not in ctx.settings.maintenance_games:
            record["paused"] = True

    routed_games: list[tuple[Game, str, str]] = []
    for game in ctx.games:
        if game.key not in ctx.settings.maintenance_games:
            continue
        hook = ctx.settings.webhook("maintenance", game.key)
        if not hook:
            ctx.warnings.append(f"{game.short} maintenance: missing dedicated webhook; no request or bootstrap")
            continue
        fp = stable_hash([webhook_fingerprint(hook), hook.partition("?")[2]])
        existing = (ctx.state.data.get("maintenance") or {}).get(game.key) or {}
        if existing.get("route") and existing["route"] != fp:
            ctx.warnings.append(
                f"{game.short} maintenance: destination changed; review maintenance state before resuming"
            )
            continue
        routed_games.append((game, hook, fp))

    if not routed_games:
        return

    await _ensure_inputs_for_games(ctx, [g for g, _, _ in routed_games])

    ephemeral = ctx.settings.dry_run or ctx.settings.test_mode
    program_pins = _program_pins()
    basic_info: dict[str, list[dict]] | None = None
    kuro_media_cache: dict | None = None
    verified_cache: dict[str, bool] = {}

    async def get_basic_info() -> dict[str, list[dict]]:
        nonlocal basic_info
        if basic_info is None:
            basic_info = await launcher.hoyoplay_basic_info(ctx.fetcher)
        return basic_info

    async def get_kuro_media(game_key: str = "wuwa") -> dict:
        nonlocal kuro_media_cache
        if kuro_media_cache is None:
            if callable(getattr(ctx.fetcher, "get_json", None)):
                kuro_media_cache = await kuro.launcher_media(ctx.fetcher, ctx.versions.get(game_key) or {})
            else:
                kuro_media_cache = {}
        return kuro_media_cache

    for game, hook, fp in routed_games:
        try:
            await _run_game_maintenance(
                ctx, game, hook, fp, ephemeral=ephemeral,
                program_pins=program_pins, get_basic_info=get_basic_info,
                get_kuro_media=get_kuro_media, verified_cache=verified_cache,
            )
        except Exception as exc:  # noqa: BLE001 — isolate per-game maintenance execution
            log.exception("maintenance run failed for %s", game.key)
            ctx.errors.append(f"{game.short} maintenance failed: {exc}")


def _nte_event_version(plans: dict, start: int) -> str:
    """Identify the active version only from an unambiguous official launch window.

    Mid-version event identity remains its date in the ledger; this association is
    display-only and never turns the event into a launch milestone. Old or tied
    launch windows cannot identify a version safely.
    """
    candidates = [(p["maint_start_ts"], v) for v, p in plans.items()
                  if isinstance(v, str) and version_key(v) != (0, 0) and isinstance(p, dict)
                  and p.get("maint_provenance") == "official" and not p.get("timing_hold")
                  and type(p.get("maint_start_ts")) is int
                  and 0 <= start - p["maint_start_ts"] <= 60 * 86400]
    if not candidates:
        return ""
    latest = max(t for t, _ in candidates)
    matches = {v for t, v in candidates if t == latest}
    return next(iter(matches)) if len(matches) == 1 else ""


def _nte_history_version(game: Game, items: list, start: int, now: int) -> str:
    """Display-only association from a complete bounded official patch-note scan."""
    by_version: dict[str, set[int]] = {}
    if not isinstance(items, list):
        return ""
    for item in items:
        if not nte_maintenance._official(item, now):
            return ""
        extract = schedule.extract(game, item)
        if (extract is None or extract.kind != "maintenance" or not extract.version
                or version_key(extract.version) == (0, 0)
                or type(extract.fields.get("maint_start_ts")) is not int
                or extract.fields.get("maint_postponed")):
            return ""  # an unreadable newer patch must not promote an older one
        by_version.setdefault(extract.version, set()).add(extract.fields["maint_start_ts"])
    if any(len(starts) != 1 for starts in by_version.values()):
        return ""
    plans = {ver: {"maint_start_ts": next(iter(starts)), "maint_provenance": "official"}
             for ver, starts in by_version.items()}
    return _nte_event_version(plans, start)


def _nte_phase2_from_sources(game: Game, event: dict, items: list, records: dict,
                             history: list | None, now: int) -> str:
    """Associate a transition with a uniquely anchored official phase-one board.

    History is a complete bounded publisher scan, used only as a fallback when
    schedule state lacks an anchor. It never reconstructs or posts a schedule.
    """
    start = event.get("start_ts")
    if type(start) is not int:
        return ""
    candidates = []
    for item in items or []:
        if not nte_maintenance._official(item, now) or item.url not in (event.get("urls") or []):
            continue
        for extract in schedule._nte_midversion_board(item):
            if extract.fields.get("nte_transition_start") == start:
                candidates.append(extract)
    if not candidates:
        return ""
    anchors = copy.deepcopy(records) if isinstance(records, dict) else {}
    if history is not None:
        latest = _nte_history_version(game, history, start, now)
        if not latest:
            return ""
        for item in history:
            parts = schedule.extract_all(game, item)
            main = next((e for e in parts if e.kind == "maintenance" and e.version), None)
            if not main:
                return ""
            launch = main.fields.get("maint_start_ts")
            boards = [e.fields.get("banner_five") for e in parts if e.kind == "banner"
                      and e.fields.get("banner_phase") == 1 and e.fields.get("banner_five")]
            old = anchors.get(main.version)
            if old:
                old_data = old.get("data") if isinstance(old, dict) else None
                old_prov = old.get("prov") if isinstance(old, dict) else None
                if (isinstance(old_data, dict) and isinstance(old_prov, dict)
                        and (old_prov.get("maint_start_ts") or [0])[0] == schedule.PRIORITY["nte"]
                        and old_data.get("maint_start_ts") != launch):
                    return ""
                if (len(boards) == 1 and isinstance(old_data, dict) and isinstance(old_prov, dict)
                        and schedule._official_owned(old_prov, "phase1")
                        and not schedule._same_names((old_data.get("banners") or {}).get("phase1"), boards[0])):
                    return ""
                if len(boards) == 1 and (not isinstance(old_prov, dict)
                                         or not schedule._official_owned(old_prov, "phase1")):
                    # Replace only the in-memory research anchor, never the card state.
                    anchors[main.version] = {"data": {"maint_start_ts": launch, "banners": {"phase1": boards[0]}},
                                             "prov": {"maint_start_ts": [schedule.PRIORITY["nte"], 0],
                                                      "b_phase1": [schedule.PRIORITY["nte"], 0]}}
                continue
            if len(boards) == 1:
                anchors[main.version] = {"data": {"maint_start_ts": launch, "banners": {"phase1": boards[0]}},
                                         "prov": {"maint_start_ts": [schedule.PRIORITY["nte"], 0],
                                                  "b_phase1": [schedule.PRIORITY["nte"], 0]}}
            else:
                # Include launches with no board so an older version cannot win.
                anchors[main.version] = {"data": {"maint_start_ts": launch},
                                         "prov": {"maint_start_ts": [schedule.PRIORITY["nte"], 0]}}
    matches = set()
    for extract in candidates:
        claimed = extract.version
        candidate = copy.deepcopy(extract)
        candidate.version = None
        schedule.infer_versions([candidate], None, anchors)
        if candidate.version and (not claimed or claimed == candidate.version):
            matches.add(candidate.version)
        else:
            return ""
    if len(matches) != 1:
        return ""
    result = matches.pop()
    if history is not None and result != latest:
        return ""
    return result


def _apply_nte_numbered_completion(ctx, plans: dict, record: dict) -> bool:
    """Associate verified dated completion posts to one posted official launch.

    The publisher-local event date and a bounded time window must identify one
    official numbered launch, including against other candidate plans. The post
    timestamp is an observation, never an actual end-time correction. Ordinary
    unverified timeline items, scheduled ends, and region-only notices do not
    establish reopening. Holds are sticky and shared with peers.
    """
    versions = record.get("versions") if isinstance(record.get("versions"), dict) else {}
    evidence = {}
    for item in getattr(ctx, "nte_completion_items", []):
        identity = nte_maintenance.completion_identity(item, ctx.now)
        if identity:
            day, observed, kind = identity
            evidence.setdefault(day, []).append((observed, kind, item.url))
    candidates = {}
    for version, plan in plans.items():
        if not isinstance(plan, dict) or plan.get("timing_hold") or plan.get("nte_event_suppressed"):
            continue
        start = plan.get("maint_start_ts")
        notice = plan.get("timing_notice") or {}
        if (type(start) is not int or plan.get("maint_provenance") != "official"
                or not isinstance(notice, dict) or notice.get("rank") != schedule.PRIORITY["nte"]
                or notice.get("start_ts") != start):
            continue
        candidates.setdefault(nte_maintenance._key(start), []).append((version, start, plan))
    changed = False
    for day, matches in candidates.items():
        if len(matches) != 1:
            continue
        version, start, plan = matches[0]
        vstate = versions.get(version)
        entry = vstate.get("maintenance") if isinstance(vstate, dict) else None
        if (not isinstance(entry, dict) or entry.get("status") != "posted" or entry.get("ts") != start):
            continue
        events = record.get("nte_events") or {}
        event = events.get(day) if isinstance(events, dict) else None
        if isinstance(event, dict) and (event.get("hold") or event.get("completion_hold")):
            continue
        selected = [(t, kind, url) for t, kind, url in evidence.get(day, [])
                    if start + LIVE_MIN_DOWNTIME_S <= t <= start + LIVE_WINDOW_S]
        if any(kind == "hold" for _, kind, _ in selected) and not vstate.get("nte_completion_hold"):
            vstate["nte_completion_hold"] = True
            changed = True
        if vstate.get("nte_completion_hold"):
            ctx.warnings.append(f"NTE {version}: completion correction held for review")
            continue
        complete = [(t, url) for t, kind, url in selected if kind == "complete"]
        if complete:
            observed, url = min(complete)
            plan.update(live_ts=observed, live_provenance="observed", live_source="official completion post",
                        nte_completion_url=url)
    return changed


async def _nte_midversion_video(ctx, version: str, start: int, cache: dict) -> str:
    """Optional explicitly reviewed version-level media, never a phase assertion.

    Do not backdate the review, accept unpinned mirror URLs, or use a video for
    an unknown version. A full-file hash check is mandatory for Peebify media.
    """
    game_overrides = (ctx.overrides or {}).get("nte") or {}
    override = game_overrides.get(version) if isinstance(game_overrides, dict) else None
    if not version or not isinstance(override, dict):
        return ""
    reviewed = override.get("midversion_video_reviewed_at")
    if isinstance(reviewed, bool):
        return ""
    try:
        reviewed_at = schedule._to_ts(reviewed)
    except (TypeError, ValueError, OverflowError):
        return ""
    url, digest = override.get("launch_video"), override.get("launch_video_sha256") or ""
    if (type(reviewed_at) is not int or not 0 < reviewed_at <= start <= ctx.now
            or not isinstance(url, str) or not isinstance(digest, str)
            or not (url == NTE_REVIEWED_VIDEO or nte_launcher.valid_video(url, digest))):
        return ""
    return url if await _verify_launch_video(ctx.fetcher, url, ctx.now, cache=cache, expected_sha256=digest) else ""


async def _nte_event_media(ctx, game, version: str, event: dict, video: str, cache: dict) -> tuple[int, str | None, str | None]:
    """Select both galleries for one event, not a launch's borrowed phase-one media.

    A reviewed mid-version video wins; otherwise use matching-version program art
    and this event's notice cover. Call again for reopening to reverify mutable
    assets. A stored notice URL is not the complete selected media ladder.
    """
    images = list(dict.fromkeys([event.get("media_url"), *(event.get("images") or [])]))
    notice = None
    for u in images:
        if (isinstance(u, str) and not _is_video_url(u) and safe_url(u) == u
                and await _verify_url(ctx.fetcher, u, ctx.now, cache=cache)):
            notice = u
            break
    if video:
        return 1, video, notice
    candidates = []
    if version:
        override = ((ctx.overrides or {}).get(game.key) or {}).get(version) or {}
        pin = (_program_pins().get(game.key) or {}).get(version) or {}
        candidates = [override.get("image"), pin.get("image")]
        record = ctx.state.data.get("schedule", {}).get(game.key, {}).get(version) or {}
        data = record.get("data") or {}
        if data.get("program_ts"):
            candidates.extend(data.get("images") or [])
    for image in candidates:
        u = twimg_orig(image) if isinstance(image, str) else ""
        if (u and not _is_video_url(u) and safe_url(u) == u
                and await _verify_url(ctx.fetcher, u, ctx.now, cache=cache)):
            return 4, u, notice if notice != u else None
    return (4, notice, None) if notice else (5, None, None)


def _record_phase2_window(ctx, game, version: str, start: int, end: int) -> None:
    """Mirror a confirmed NTE mid-patch window into the version's schedule record.

    The schedule card's two-window render reads it from there. The maintenance
    event stays the sole owner of the phase-2 timing; this copy is refreshed on
    every confirmed phase-2 delivery and never invents a window."""
    if not (version and type(start) is int and type(end) is int and end > start):
        return
    records = ctx.state.data.get("schedule", {}).get(game.key, {})
    record = records.get(version) if isinstance(records, dict) else None
    data = record.get("data") if isinstance(record, dict) else None
    if not isinstance(data, dict):
        return
    data["maint_phase2_start_ts"] = start
    data["maint_phase2_end_ts"] = end


async def _run_nte_standalone(ctx, game, hook, fp, record, plans, *, ephemeral, verified_cache):
    """Deliver distinct official NTE maintenance events without inventing a version."""
    changed = nte_maintenance.observe(record, ctx.items.get("nte", []), ctx.now)
    events = record["nte_events"]
    seeded_at = ctx.now if "seeded_at" not in record or record.get("paused") else int(record["seeded_at"])
    record.setdefault("route", fp)
    # Only when an imminent/just-posted standalone event lacks an official
    # numbered plan, consult a separate bounded archive scan. These historical
    # items are never added to the schedule or milestone pipeline.
    needs_version = any(isinstance(event, dict) and not event.get("hold")
                        and event.get("status") in (None, "posted") and not event.get("display_version")
                        and type(event.get("start_ts")) is int
                        and 0 <= ctx.now - event["start_ts"] <= ACTIVE_WINDOW_S
                        and not _nte_event_version(plans, event["start_ts"])
                        for event in events.values())
    source_items = ctx.items.get("nte", []) or []
    schedule_records = ctx.state.data.get("schedule", {}).get("nte", {})
    phase_versions = {}
    for key, event in events.items():
        if (isinstance(event, dict) and not event.get("hold") and not event.get("event_phase")
                and event.get("status") in (None, "posted") and type(event.get("start_ts")) is int
                and 0 <= ctx.now - event["start_ts"] <= ACTIVE_WINDOW_S):
            phase_versions[key] = _nte_phase2_from_sources(game, event, source_items, schedule_records, None, ctx.now)
    needs_phase_history = any(
        not phase_versions.get(key) and any(
            nte_maintenance._official(item, ctx.now) and item.url in (events[key].get("urls") or [])
            and schedule._nte_midversion_board(item) for item in source_items)
        for key in phase_versions)
    history = None
    last_probe = record.get("nte_version_probe_at")
    if (needs_version or needs_phase_history) and (type(last_probe) is not int or last_probe > ctx.now
                                                   or ctx.now - last_probe >= 3600):
        record["nte_version_probe_at"] = ctx.now
        changed = True
        try:
            history = await new_schedule.fetch_nte_launch_history(ctx.fetcher, game, ctx.now)
        except Exception as exc:  # noqa: BLE001 — an optional display lookup must not block maintenance
            log.warning("NTE numbered launch history unavailable: %s", type(exc).__name__)
    completions = {}
    for item in getattr(ctx, "nte_completion_items", []):
        identity = nte_maintenance.completion_identity(item, ctx.now)
        if identity:
            day, posted_at, kind = identity
            completions.setdefault(day, []).append((posted_at, kind, item.url))
    for key, event in sorted(events.items()):
        if not isinstance(event, dict):
            raise ValueError("invalid NTE event")
        start, end = event.get("start_ts"), event.get("end_ts")
        if type(start) is not int or type(end) is not int or not 0 < end - start <= 24 * 3600:
            continue
        same_day = [(v, p) for v, p in plans.items() if version_key(v) != (0, 0)
                    and p.get("maint_provenance") == "official" and type(p.get("maint_start_ts")) is int
                    and schedule.TS_MIN <= p["maint_start_ts"] <= schedule.TS_MAX
                    and nte_maintenance._key(p["maint_start_ts"]) == nte_maintenance._key(start)]
        matches = [(v, p) for v, p in same_day if p["maint_start_ts"] == start]
        # Two sources identifying different windows on the same publisher day
        # cannot safely be sent as separate versioned and standalone milestones.
        if len(matches) != len(same_day) or any(
                p.get("maint_end_ts") is not None and p["maint_end_ts"] != end for _, p in matches):
            event["hold"] = True
            changed = True
            for _, plan in same_day:
                plan["nte_event_suppressed"] = True
        display_version = event.get("display_version") or ""
        candidate = (_nte_event_version(plans, start) or _nte_history_version(game, history, start, ctx.now))
        if not display_version and candidate:
            display_version = candidate
        phase_version = phase_versions.get(key) or ""
        if not phase_version and history is not None and key in phase_versions:
            phase_version = _nte_phase2_from_sources(game, event, source_items, schedule_records, history, ctx.now)
        if phase_version and display_version and phase_version != display_version:
            phase_version = ""
        if phase_version and not display_version:
            display_version = phase_version
        phase = event.get("event_phase") or (2 if phase_version else None)
        status = event.get("status")
        if status == "posting":
            event["status"] = status = "ambiguous"
            changed = True
        if len(matches) > 1 or (status == "versioned" and matches and event.get("version") != matches[0][0]):
            event["hold"] = True
            changed = True
        if event.get("hold") or status in ("posted", "ambiguous", "seeded"):
            # Skip milestone handling entirely: clearing planned end times would
            # mistakenly PATCH an already-posted version card to remove its end.
            for _, plan in matches:
                plan["nte_event_suppressed"] = True
        elif matches and status != "versioned":
            # A numbered launch owns this exact window. Preserve that ownership
            # across replays rather than suppressing the version on the next run.
            event["status"] = status = "versioned"
            event["version"] = matches[0][0]
            changed = True
        # Never infer global reopening from a scheduled end. A verified dated
        # official post must match this exact event and the bounded window.
        evidence = [(t, kind, url) for t, kind, url in completions.get(key, [])
                    if start + LIVE_MIN_DOWNTIME_S <= t <= start + LIVE_WINDOW_S]
        if any(kind == "hold" for _, kind, _ in evidence):
            event["completion_hold"] = True
            changed = True
        live_status = event.get("live_status")
        if live_status == "posting":
            event["live_status"] = live_status = "ambiguous"
            changed = True
        if event.get("hold"):
            ctx.warnings.append(f"{game.short} maintenance event {key}: conflicting or postponed notice; held")
            continue
        video = ""
        if (display_version and status in (None, "posted") and not event.get("hold") and not live_status
                and not event.get("midversion_video_url") and 0 <= ctx.now - start <= ACTIVE_WINDOW_S):
            video = await _nte_midversion_video(ctx, display_version, start, verified_cache)
        needs_label = bool(status == "posted" and not event.get("display_version") and display_version)
        needs_phase = bool(status == "posted" and phase == 2 and not event.get("event_phase"))
        needs_video = bool(status == "posted" and video and not event.get("midversion_video_url"))
        if (needs_label or needs_phase or needs_video) and event.get("message_id"):
            # Correct the existing message in place, never repost or re-ping.
            # Retain the official notice art alongside the explicitly version-level
            # video; neither the version nor the clip is presented as phase proof.
            # A label-only edit must not drop a video selected by an earlier run.
            selected_video = video
            if not selected_video and event.get("midversion_video_url"):
                selected_video = await _nte_midversion_video(ctx, display_version, start, verified_cache)
            tier, primary, additional = await _nte_event_media(ctx, game, display_version, event, selected_video, verified_cache)
            payload = maintenance_payload(game, display_version, "maintenance", start_ts=start, end_ts=end,
                                          ping=ctx.settings.ping("maintenance", game.key),
                                          media_url=primary, additional_media_url=additional,
                                          scheduled_end=True, version_inferred=True, media_version_level=bool(selected_video),
                                          event_phase=phase)
            payload["allowed_mentions"] = {"parse": []}
            result = await ctx.webhook.edit(hook, event["message_id"], payload)
            if result.ok:
                event.update(milestone_media_url=primary or "", additional_media_url=additional or "", media_tier=tier)
                if needs_label:
                    event["display_version"] = display_version
                    event["display_version_inferred"] = True
                if video:
                    event["midversion_video_url"] = video
                if needs_phase:
                    event["event_phase"] = 2
                    _record_phase2_window(ctx, game, display_version, start, end)
                changed = True
                if not ephemeral:
                    ctx.state.save()
                ctx.report.append(f"✏️ {game.short} maintenance event {key}: reviewed details updated without ping")
            else:
                ctx.warnings.append(f"{game.short} maintenance event {key}: detail edit failed ({result.status})")
                if needs_label:
                    display_version = ""  # do not claim the edit succeeded
        if event.get("completion_hold"):
            ctx.warnings.append(f"{game.short} maintenance event {key}: completion correction held for review")
        elif status == "posted" and not live_status:
            eligible = [(t, url) for t, kind, url in evidence if kind == "complete"
                        and 0 <= ctx.now - t <= ACTIVE_WINDOW_S]
            if eligible:
                # Official completion evidence posts the Servers Live card as its
                # own message (operator-directed: no Scheduled Maintenance End
                # filler card exists anymore — the Maintenance Started card already
                # carries the scheduled end time). Never a clock-derived claim.
                observed_at, source_url = min(eligible)
                selected_video = video or await _nte_midversion_video(ctx, display_version, start, verified_cache)
                tier, primary, additional = await _nte_event_media(ctx, game, display_version, event, selected_video, verified_cache)
                payload = maintenance_payload(game, display_version, "live", start_ts=observed_at,
                                              live_ping=ctx.settings.ping("servers_live", game.key),
                                              observed=True, observed_source="official completion post",
                                              unversioned=not bool(display_version), version_inferred=bool(display_version),
                                              event_phase=event.get("event_phase"),
                                              media_url=primary, additional_media_url=additional,
                                              media_version_level=bool(selected_video))
                event.update(live_status="posting", live_evidence_url=source_url, live_observed_at=observed_at)
                if not ephemeral:
                    ctx.state.save()
                result = await ctx.webhook.send(hook, payload, stop_on_ambiguous=True)
                if result.ambiguous or (result.ok and not result.message_id):
                    event["live_status"] = "ambiguous"
                    ctx.warnings.append(f"{game.short} maintenance event {key}: ambiguous live delivery; held")
                elif result.ok:
                    event.update(live_status="posted", live_message_id=result.message_id,
                                 live_media_url=primary or "", live_additional_media_url=additional or "", live_media_tier=tier)
                    ctx.report.append(f"🚀 {game.short} maintenance event {key}: servers live ({result.message_id})")
                else:
                    event.pop("live_status", None)
                    ctx.warnings.append(f"{game.short} maintenance event {key}: live delivery failed ({result.status})")
                changed = True
        if status in ("posted", "ambiguous", "seeded", "versioned"):
            continue
        if start <= seeded_at:
            event["status"] = "seeded"
            changed = True
            continue
        if not seeded_at < start <= ctx.now or ctx.now - start > ACTIVE_WINDOW_S:
            continue
        tier, primary, additional = await _nte_event_media(ctx, game, display_version, event, video, verified_cache)
        # media_url remains the event notice, separate from selected primary art.
        media = additional or (primary if primary in (event.get("images") or []) else None)
        payload = maintenance_payload(game, display_version, "maintenance", start_ts=start, end_ts=end,
                                      ping=ctx.settings.ping("maintenance", game.key), media_url=primary,
                                      additional_media_url=additional,
                                      scheduled_end=True, unversioned=not bool(display_version),
                                      version_inferred=bool(display_version), media_version_level=bool(video),
                                      event_phase=phase)
        # A crash or unknown outcome after intent is written is never retried.
        event["status"] = "posting"
        if not ephemeral:
            ctx.state.save()
        result = await ctx.webhook.send(hook, payload, stop_on_ambiguous=True)
        if result.ambiguous or (result.ok and not result.message_id):
            event["status"] = "ambiguous"
            ctx.warnings.append(f"{game.short} maintenance event {key}: ambiguous delivery; held")
        elif result.ok:
            event.update(status="posted", posted_at=ctx.now, message_id=result.message_id, media_url=media or "",
                         display_version=display_version, display_version_inferred=bool(display_version),
                         milestone_media_url=primary or "", additional_media_url=additional or "", media_tier=tier)
            if video:
                event["midversion_video_url"] = video
            if phase == 2:
                event["event_phase"] = 2
                _record_phase2_window(ctx, game, display_version, start, end)
            ctx.report.append(f"🚀 {game.short} maintenance event {key}: posted ({result.message_id})")
        else:
            # A definite rejection is retryable; uncertain outcomes are not.
            event.pop("status", None)
            ctx.warnings.append(f"{game.short} maintenance event {key}: delivery failed ({result.status})")
        changed = True
        if not ephemeral:
            ctx.state.save()
    if changed and not ephemeral:
        ctx.state.save()


async def _run_game_maintenance(
    ctx,
    game: Game,
    hook: str,
    fp: str,
    *,
    ephemeral: bool,
    program_pins: dict,
    get_basic_info,
    get_kuro_media,
    verified_cache: dict[str, bool],
) -> None:
    for _once in (1,):
        record = ctx.state.maintenance_record(game.key)
        versions_state = record.setdefault("versions", {})
        await background_wording.repair(ctx, game, hook, record, ephemeral=ephemeral)
        sched_records = ctx.state.data.get("schedule", {}).get(game.key, {})
        plans = resolve_version_plans(
            game,
            sched_records,
            ctx.items.get(game.key, []),
            ctx.versions.get(game.key, {}),
            (ctx.overrides or {}).get(game.key, {}),
            ctx.now,
            maintenance_versions=versions_state,
        )

        if game.key == "nte":
            await _run_nte_standalone(ctx, game, hook, fp, record, plans,
                                      ephemeral=ephemeral, verified_cache=verified_cache)
            if _apply_nte_numbered_completion(ctx, plans, record) and not ephemeral:
                ctx.state.save()

        # Persist first-observed launcher availability timestamps immediately so repeated runs
        # and restarts never move an observation timestamp forward with `ctx.now`.
        obs_changed = False
        for ver, plan in plans.items():
            bound_name = plan.get("endfield_bound_name")
            if bound_name and not (versions_state.get(ver) or {}).get("endfield_bound_name"):
                versions_state.setdefault(ver, {})["endfield_bound_name"] = bound_name
                obs_changed = True
            receipt = plan.get("endfield_link_evidence")
            if receipt and not (versions_state.get(ver) or {}).get("endfield_link_evidence"):
                versions_state.setdefault(ver, {})["endfield_link_evidence"] = copy.deepcopy(receipt)
                obs_changed = True
            hold_key = plan.get("timing_hold_key")
            hold = int(plan.get("timing_hold") or 0)
            if hold:
                reason = "conflicting day-only notices" if game.key == "nte" else "unresolved regional windows"
                ctx.warnings.append(f"{game.short} {ver}: maintenance timing held due to {reason}")
            previous_hold = int((versions_state.get(ver) or {}).get(hold_key) or 0) if hold_key else 0
            if hold_key and hold != previous_hold:
                vstate = versions_state.setdefault(ver, {})
                if hold:
                    vstate[hold_key] = hold
                else:
                    vstate.pop(hold_key, None)
                obs_changed = True
            notice = plan.get("timing_notice")
            if timing_notice_key(notice) > (0, 0):
                vstate = versions_state.setdefault(ver, {})
                if timing_notice_key(notice) >= timing_notice_key(vstate.get("timing_notice")) and vstate.get("timing_notice") != notice:
                    vstate["timing_notice"] = copy.deepcopy(notice)
                    obs_changed = True
            if plan.get("preinstall_publication_ts"):
                vstate = versions_state.setdefault(ver, {})
                if vstate.get("preinstall_publication_ts") != plan["preinstall_publication_ts"]:
                    vstate["preinstall_publication_ts"] = plan["preinstall_publication_ts"]
                    obs_changed = True
            if game.key != "nte" and plan.get("preinstall_observed") and plan.get("preinstall_ts"):
                vstate = versions_state.setdefault(ver, {})
                if not vstate.get("observed_preinstall_ts"):
                    vstate["observed_preinstall_ts"] = int(plan["preinstall_ts"])
                    obs_changed = True

        # Kuro: the shared launcher background is version-less, so it is attributed when it is seen.
        # Polled only inside a launch window (pre-download open, or -11d/+7d around a planned
        # maintenance) so the mid-patch idle poll still makes zero background requests.
        is_kuro = game.launcher.get("type") == "kuro"
        vinfo_now = ctx.versions.get(game.key) or {}
        kuro_tagged: dict | None = None
        kuro_notice_cache: dict[str, dict | None] = {}
        endfield_art_cache: dict | None = None

        async def get_endfield_art() -> dict:
            nonlocal endfield_art_cache
            if endfield_art_cache is None:
                endfield_art_cache = await launcher.gryphline_version_art(ctx.fetcher, ctx.now)
            return endfield_art_cache

        if game.key in _HOYOPLAY_BACKGROUND_HOSTS and callable(getattr(ctx.fetcher, "get_json", None)):
            info = await get_basic_info()
            changed = _hoyoplay_background_observation(record, info.get(str(game.launcher.get("game_id") or "")) or [],
                                                       ctx.now, key=game.key)
            if changed and not ephemeral:
                ctx.state.save()

        if game.key == "nte":
            ledger_before = copy.deepcopy(record.get("media_vault"))
            background = await nte_launcher.background(ctx.fetcher)
            try:
                official = await _nte_official_background(ctx, record, allow_upload=not ephemeral)
            except Exception:  # noqa: BLE001 — optional publisher path must not stop maintenance
                log.warning("NTE official media read failed; retaining peebify feed")
                official = None
            if official is not None:
                background = official
            changed = _nte_background_observation(record, background, ctx.now)
            changed = _nte_background_owner(record, plans, ctx.now) or changed
            changed = changed or record.get("media_vault") != ledger_before
            memo = record.get("nte_background") or {}
            owner = memo.get("owner")
            if owner in plans:
                plans[owner]["nte_observed_background"] = copy.deepcopy(memo)
            if changed and not ephemeral:
                ctx.state.save()

        if game.key == "endfield":
            background = await launcher.gryphline_main_background(ctx.fetcher)
            vault_before = copy.deepcopy(record.get("endfield_official_vault"))
            ledger_before = copy.deepcopy(record.get("media_vault"))
            try:
                vault_bg = await _endfield_official_background(ctx, record, background, allow_upload=not ephemeral)
            except Exception:  # noqa: BLE001 — optional vault path must not stop maintenance
                log.warning("Endfield official vault read failed; retaining direct publisher URLs")
                vault_bg = None
            vault_changed = (record.get("endfield_official_vault") != vault_before
                             or record.get("media_vault") != ledger_before)
            # Observe the mirror independently, so switching sources is never
            # mistaken for a wallpaper change. A failed optional read leaves its
            # baseline unchanged and never takes down the publisher path.
            try:
                mirror = await endfield_launcher_mirror.background(ctx.fetcher)
            except Exception:  # noqa: BLE001 — optional third-party source must not stop maintenance
                log.warning("Endfield wallpaper mirror read failed; retaining publisher fallback")
                mirror = None
            changed = _endfield_background_observation(record, background, ctx.now) or vault_changed
            changed = _endfield_mirror_observation(record, mirror, ctx.now) or changed
            memo = record.get("endfield_background") or {}
            first = memo.get("first_seen")
            previous = memo.get("previous_seen")
            maybe_launch = (type(first) is int and type(previous) is int and 0 < previous < first
                            and first - previous <= 48 * 3600 and 0 <= ctx.now - first <= 48 * 3600
                            and bool(memo.get("video")) and not memo.get("owner") and not memo.get("reused")
                            and any(isinstance(ver, str) and isinstance(plan, dict)
                                    and _endfield_launch_name(ver, plan)
                                    and type(plan.get("maint_start_ts")) is int
                                    and plan.get("maint_provenance") == "official" and not plan.get("timing_hold")
                                    and plan["maint_start_ts"] - 3 * 86400 <= first <= plan["maint_start_ts"] + 86400
                                    for ver, plan in plans.items()))
            if maybe_launch and isinstance(background, dict) and background.get("video") == memo.get("video"):
                changed = _endfield_background_owner(record, plans, await get_endfield_art(), ctx.now) or changed
            owner = memo.get("owner")
            if (owner in plans and isinstance(background, dict) and background.get("video")
                    and background.get("video") == memo.get("video")):
                plans[owner]["endfield_observed_background"] = _endfield_plan_background(
                    memo, vault_bg, str(background.get("video") or ""))
            mirror_memo = record.get("endfield_mirror_background") or {}
            mirror_first, mirror_previous = mirror_memo.get("first_seen"), mirror_memo.get("previous_seen")
            maybe_mirror = (type(mirror_first) is int and type(mirror_previous) is int and 0 < mirror_previous < mirror_first
                            and mirror_first - mirror_previous <= 48 * 3600 and 0 <= ctx.now - mirror_first <= 48 * 3600
                            and not mirror_memo.get("owner") and not mirror_memo.get("reused")
                            and any(isinstance(ver, str) and isinstance(plan, dict) and _endfield_launch_name(ver, plan)
                                    and type(plan.get("maint_start_ts")) is int and plan.get("maint_provenance") == "official"
                                    and not plan.get("timing_hold")
                                    and plan["maint_start_ts"] - 3 * 86400 <= mirror_first <= plan["maint_start_ts"] + 86400
                                    for ver, plan in plans.items()))
            mirror_current = (isinstance(mirror, dict) and mirror.get("video") == mirror_memo.get("video")
                              and mirror.get("sha256") == mirror_memo.get("sha256"))
            if maybe_mirror and mirror_current:
                changed = _endfield_mirror_owner(record, plans, await get_endfield_art(), ctx.now) or changed
            mirror_owner = mirror_memo.get("owner")
            if mirror_owner in plans and mirror_current:
                plans[mirror_owner]["endfield_mirror_background"] = copy.deepcopy(mirror_memo)
            if changed and not ephemeral:
                ctx.state.save()

        async def get_kuro_notice(_version: str, _game=game, _plans=plans,
                                  _is_kuro=is_kuro, _cache=kuro_notice_cache) -> dict | None:
            """The version's official Update Maintenance Notice article (Feature 3), memoized.

            The maintenance-notice title pattern is exact — one article per version,
            titled "Wuthering Waves Version X.Y Update Maintenance Notice" from 1.1
            through 4.0 — so the title match is the identity proof. Returns
            `{"id", "title", "image"}` (first article image block) or None.
            """
            if not _is_kuro or not callable(getattr(ctx.fetcher, "get_json", None)):
                return None
            if _version in _cache:
                return _cache[_version]
            found: dict | None = None
            rows = await kuro.discover_news(ctx.fetcher, _game, 0)
            match = None
            for row in rows or ():
                title = str(row.get("title") or "")
                if "Maintenance Notice" not in title or find_version(title) != _version:
                    continue
                if match is None or int(row.get("ts") or 0) >= int(match.get("ts") or 0):
                    match = row
            if match:
                item = await kuro.news_article(ctx.fetcher, _game, match)
                for block in (getattr(item, "article_blocks", None) or ()):
                    if block.get("kind") == "image" and block.get("url"):
                        found = {"id": str(match.get("id") or ""),
                                 "title": str(item.title or ""), "image": str(block["url"])}
                        break
            _cache[_version] = found
            return found

        async def kuro_media_tagged(_record=record, _vinfo=vinfo_now, _plans=plans) -> dict:
            nonlocal kuro_tagged
            if kuro_tagged is None:
                raw = await get_kuro_media(game.key)
                kuro_tagged, memo_changed = _attribute_kuro_background(_record, raw or {}, _vinfo, _plans, ctx.now)
                if memo_changed and not ephemeral:
                    ctx.state.save()
            return kuro_tagged

        if is_kuro and _kuro_background_window_open(plans, vinfo_now, ctx.now):
            await kuro_media_tagged()

        # Silent baseline / upgrade migration: mark every historical version & already-elapsed
        # milestone as `seeded` without posting or pinging, leaving future milestones active.
        if "seeded_at" not in record or record.get("paused"):
            record.update(seeded_at=ctx.now, route=fp, paused=False)
            for ver, plan in plans.items():
                vstate = versions_state.setdefault(ver, {})
                for kind, field_name in (("preload", "preinstall_ts"), ("maintenance", "maint_start_ts")):
                    if kind in vstate:
                        continue
                    ev_ts = plan.get(field_name)
                    if ev_ts is not None:
                        if ev_ts <= ctx.now:
                            vstate[kind] = {
                                "status": "seeded",
                                "ts": int(ev_ts),
                                "provenance": plan.get("preinstall_provenance") if kind == "preload" else plan.get("maint_provenance", ""),
                            }
                    elif (
                        (ctx.versions.get(game.key) or {}).get("live") == ver
                        or (kind == "preload" and (ctx.versions.get(game.key) or {}).get("pre") == ver)
                    ):
                        vstate[kind] = {"status": "seeded", "ts": ctx.now}
                # A version whose maintenance already started before this install was enabled is
                # settled for `live` too: the third card is only ever posted for a maintenance this
                # install watched from the start, never back-filled for one it joined midway.
                if "live" not in vstate and (vstate.get("maintenance") or {}).get("status") == "seeded":
                    vstate["live"] = {"status": "seeded", "ts": int(vstate["maintenance"].get("ts") or ctx.now)}
            if not ephemeral:
                ctx.state.save()
            ctx.report.append(f"🌱 {game.short} maintenance: silent baseline; settled milestones not reposted")
            if not ctx.settings.repost:
                continue

        if obs_changed and not ephemeral:
            ctx.state.save()

        record.setdefault("route", fp)
        seeded_at = int(record.get("seeded_at") or 0)
        ping = ctx.settings.ping("maintenance", game.key)
        live_ping = ctx.settings.ping("servers_live", game.key)

        for ver, plan in sorted(plans.items(), key=lambda pair: version_key(pair[0])):
            vstate = versions_state.setdefault(ver, {})
            if plan.get("timing_hold"):
                continue
            live_ts, live_obs, live_prov, live_src = await _resolve_live_signal(
                ctx, game, ver, plan, vstate, record, ephemeral=ephemeral,
            )
            milestones = (
                (
                    "preload",
                    plan.get("preinstall_ts"),
                    None,
                    bool(plan.get("preinstall_estimated")),
                    plan.get("preinstall_source") or "",
                    bool(plan.get("preinstall_observed")),
                    plan.get("preinstall_provenance") or "",
                ),
                (
                    "maintenance",
                    plan.get("maint_start_ts"),
                    plan.get("maint_end_ts"),
                    bool(plan.get("maint_estimated")),
                    plan.get("maint_source") or "",
                    False,
                    plan.get("maint_provenance") or "",
                ),
                ("live", live_ts, None, False, live_src, live_obs, live_prov),
            )
            for kind, start_ts, end_ts, is_est, est_src, is_obs, prov_tag in milestones:
                # NTE pre-load milestones post from real state like every other game
                # (suppression reversed 2026-12-22: official per-version pre-download
                # notices exist since Version 1.6). A version with no preinstall_ts has
                # no preload milestone at all, so no card can appear without real data.
                if plan.get("nte_event_suppressed") and kind in ("maintenance", "live"):
                    continue
                force = _repost_matches(ctx.settings.repost, game.key, ver, kind)
                entry = vstate.get(kind)

                if entry and not force:
                    status = entry.get("status")
                    if status == "ambiguous":
                        ctx.warnings.append(
                            f"{game.short} {ver} {kind}: held due to prior ambiguous webhook outcome"
                        )
                        continue
                    if status in ("posted", "seeded"):
                        posted_at = int(entry.get("posted_at") or 0)
                        cur_tier = int(entry.get("media_tier") or 5)
                        cur_url = str(entry.get("media_url") or "")
                        msg_id = entry.get("message_id")
                        attempts = int(entry.get("edit_attempts") or 0)
                        edit_count = int(entry.get("edit_count") or 0)
                        in_media_window = 0 <= ctx.now - posted_at <= LATE_MEDIA_EDIT_WINDOW_S
                        in_timing_window = 0 <= ctx.now - posted_at <= ACTIVE_WINDOW_S
                        if status == "posted" and msg_id and (in_timing_window or in_media_window):
                            expected_end = int(end_ts) if (kind == "maintenance" and end_ts) else None
                            end_ts_shifted = (
                                kind == "maintenance"
                                and prov_tag in ("official", "override")
                                and not entry.get("end_actual")
                                and (
                                    ("end_ts" in entry and entry.get("end_ts") != expected_end)
                                    or ("end_ts" not in entry and expected_end is not None)
                                )
                            )
                            publication_repair = (
                                kind == "preload" and is_obs and prov_tag == "observed"
                                and entry.get("provenance") == "official"
                                and entry.get("ts") == plan.get("preinstall_publication_ts")
                            )
                            auth_ts_upgrade = (
                                (
                                    entry.get("provenance") in ("observed", "estimated")
                                    and prov_tag in ("official", "override")
                                    and start_ts is not None
                                )
                                or end_ts_shifted or publication_repair
                            )
                            # Media failures must not exhaust the separate official timing correction budget.
                            timing_attempts = int(entry.get("timing_edit_attempts") or 0)
                            timing_edits = int(entry.get("timing_edit_count") or 0)
                            media_allowed = attempts < MAX_LATE_MEDIA_ATTEMPTS and edit_count < MAX_LATE_EDITS
                            timing_allowed = timing_attempts < MAX_LATE_MEDIA_ATTEMPTS and timing_edits < MAX_LATE_EDITS
                            auth_ts_upgrade = auth_ts_upgrade and timing_allowed and in_timing_window
                            presentation_update = (
                                kind == "preload" and entry.get("provenance") == "observed"
                                and not entry.get("preload_note_hidden") and media_allowed and in_media_window
                            )
                            cur_url_unusable = False
                            if media_allowed and in_media_window and cur_tier in (1, 2, 3, 4) and cur_url:
                                # A signed URL past its auth_key expiry and bytes that fetched but are not
                                # the declared format are deterministic verdicts; only a transport-class
                                # failure (nothing usable came back) earns the two-strike debounce below.
                                expiry = _auth_key_expiry(cur_url)
                                expired = expiry is not None and expiry <= ctx.now
                                transport_ok = await _verify_url(ctx.fetcher, cur_url, ctx.now, cache=verified_cache)
                                if cur_tier == 1:
                                    video_meta = (vstate.get("launch_media") or {}).get("video_meta") or {}
                                    cur_url_ok = await _verify_launch_video(
                                        ctx.fetcher, cur_url, ctx.now, cache=verified_cache,
                                        expected_sha256=str(video_meta.get("hash") or ""))
                                elif cur_tier == 2 and game.launcher.get("type") != "kuro":
                                    # Kuro tier 2 is the notice article URL — generic verifier.
                                    artwork_meta = (vstate.get("launch_media") or {}).get("artwork_meta") or {}
                                    cur_url_ok = await _verify_launch_artwork(
                                        ctx.fetcher, cur_url, ctx.now, cache=verified_cache,
                                        expected_sha256=str(artwork_meta.get("hash") or ""))
                                else:
                                    cur_url_ok = transport_ok  # the generic path: the transport verdict from above
                                strike = False
                                if cur_url_ok:
                                    pass
                                elif expired or (cur_tier in (1, 2) and transport_ok):
                                    # Deterministic: an expired signed URL, or bytes that fetched
                                    # but are not the declared format, condemn the primary at once.
                                    cur_url_unusable = True
                                else:
                                    # Two strikes for a transport-class failure: one failed
                                    # preflight may be a CDN/runner blip — an instant same-tier
                                    # swap that duplicates the second gallery slot silently drops
                                    # an image (HSR 4.8 / NTE 1.6, Dec 2026). The first failure
                                    # only stamps the entry; the primary is condemned on the
                                    # next run's fresh failure, and any passing check clears it.
                                    strike = True
                                    cur_url_unusable = bool(entry.get("media_check_failed_at"))
                                    entry["media_check_failed_at"] = ctx.now
                                # The stamp lives in persisted state: a cleared stamp must be
                                # saved too, or a later run would reload it and treat a fresh
                                # first failure as the second strike.
                                if strike:
                                    if not ephemeral:
                                        ctx.state.save()
                                elif entry.pop("media_check_failed_at", None) is not None and not ephemeral:
                                    ctx.state.save()
                            # A same-tier swap that left the second gallery slot pointing at the
                            # primary itself renders one image where the card shipped two: repair
                            # the slot with the publisher's other official media while the
                            # late-media window still allows edits.
                            collapse_repair = None
                            if (media_allowed and in_media_window and cur_url
                                    and game.launcher.get("type") != "kuro" and not _is_video_url(cur_url)
                                    and entry.get("additional_media_url") == cur_url):
                                collapse_repair = await _milestone_additional_media(
                                    ctx, game, plan, cur_url, verified_cache)
                            # ZZZ and Endfield's selected top-tier video is locked: a
                            # later launcher change is a separate phase-two card, not
                            # a replacement of the first milestone's video.
                            locked_video = game.key in ("zzz", "endfield") and cur_tier == 1 and bool(cur_url)
                            want_media_check = media_allowed and in_media_window and not locked_video and (
                                cur_tier > 1 or cur_url_unusable)
                            # A tier-1 primary can still lack its co-observed second
                            # video (including cards written by older code). This
                            # is additive only: never rotate an already retained pair.
                            concurrent = None
                            if (game.launcher.get("type") == "hoyoplay" and media_allowed and in_media_window
                                    and cur_tier == 1 and cur_url and not cur_url_unusable
                                    and not entry.get("additional_media_url")):
                                concurrent = await _hoyoplay_concurrent_video(
                                    ctx, game, ver, plan, cur_url, await get_basic_info(), versions_state, verified_cache)
                            kvs = []
                            if media_allowed and in_media_window and len(entry.get("kv_media_urls") or []) < 2:
                                kvs = await launch_kv.select(
                                    ctx, game, ver, plan, cur_url, concurrent or entry.get("additional_media_url"),
                                    basic_info=(await get_basic_info() if game.launcher.get("type") == "hoyoplay" else {}),
                                    versions_state=versions_state, cache=verified_cache,
                                    kuro_media=(await kuro_media_tagged() if is_kuro else None),
                                    retained=_version_kv_receipts(vstate, kind))
                                if kvs == (entry.get("kv_media_urls") or []):
                                    kvs = []
                            if (want_media_check or auth_ts_upgrade or presentation_update
                                    or concurrent or kvs or bool(collapse_repair)):
                                if in_media_window and media_allowed and not locked_video and want_media_check:
                                    binfo = await get_basic_info() if game.launcher.get("type") == "hoyoplay" else {}
                                    kmedia = await kuro_media_tagged() if is_kuro else {}
                                    staged_vstate = copy.deepcopy(vstate)
                                    staged_all = copy.deepcopy(versions_state)
                                    new_tier, new_url = await resolve_launch_media(
                                        ctx,
                                        game,
                                        ver,
                                        plan,
                                        staged_vstate,
                                        basic_info=binfo,
                                        program_pins=program_pins,
                                        kuro_media=kmedia,
                                        versions_state=staged_all,
                                        verified_cache=verified_cache,
                                        get_kuro_notice=get_kuro_notice if is_kuro else None,
                                        get_endfield_art=get_endfield_art if game.key == "endfield" else None,
                                    )
                                    for s_ver, s_state in staged_all.items():
                                        if isinstance(s_state, dict) and s_state.get("seen_media"):
                                            dst = versions_state.setdefault(s_ver, {})
                                            if dst.get("seen_media") != s_state["seen_media"]:
                                                dst["seen_media"] = s_state["seen_media"]
                                                if not ephemeral:
                                                    ctx.state.save()
                                else:
                                    staged_vstate = vstate
                                    new_tier, new_url = cur_tier, (cur_url or None)
                                if (publication_repair or presentation_update) and not cur_url_unusable and new_tier >= cur_tier:
                                    # A presentation/timing repair must not discard usable
                                    # media when its original source is temporarily unavailable.
                                    staged_vstate = vstate
                                    new_tier, new_url = cur_tier, (cur_url or None)
                                should_edit = (
                                    (in_media_window and bool(new_url) and new_tier < cur_tier)
                                    or (in_media_window and cur_url_unusable and (new_url or "") != cur_url)
                                    or auth_ts_upgrade or presentation_update or bool(concurrent) or bool(kvs)
                                    or bool(collapse_repair)
                                )
                                if should_edit:
                                    effective_ts = (
                                        int(start_ts)
                                        if auth_ts_upgrade and start_ts is not None
                                        else int(entry.get("ts") or start_ts or ctx.now)
                                    )
                                    edit_gallery = concurrent
                                    if (game.launcher.get("type") == "hoyoplay" and new_tier == 1 and new_url
                                            and not entry.get("additional_media_url") and not edit_gallery
                                            and media_allowed and in_media_window):
                                        edit_gallery = await _hoyoplay_concurrent_video(
                                            ctx, game, ver, plan, new_url, await get_basic_info(),
                                            versions_state, verified_cache)
                                    if is_kuro and new_url:
                                        # Fresh every edit: the dual-video sibling is
                                        # re-derived, and legacy secondaries from the
                                        # old artwork pairing never linger.
                                        edit_gallery = await _kuro_concurrent_video(
                                            ctx, game, ver, plans, new_url, await kuro_media_tagged(),
                                            versions_state, verified_cache=verified_cache)
                                    elif (game.key in ("nte", "endfield") and new_url
                                            and not (game.key == "endfield" and locked_video)):
                                        edit_gallery = await _milestone_additional_media(
                                            ctx, game, plan, new_url, verified_cache)
                                    selected_kvs = entry.get("kv_media_urls") or []
                                    if in_media_window and media_allowed:
                                        selected_kvs = await launch_kv.select(
                                            ctx, game, ver, plan, new_url, edit_gallery or entry.get("additional_media_url"),
                                            basic_info=(await get_basic_info() if game.launcher.get("type") == "hoyoplay" else {}),
                                            versions_state=versions_state, cache=verified_cache,
                                            kuro_media=(await kuro_media_tagged() if is_kuro else None),
                                            retained=_version_kv_receipts(vstate, kind),
                                            kind=kind,
                                            kuro_notice=((await get_kuro_notice(ver)) or {}).get("image")
                                            if is_kuro else None)
                                    edit_card = maintenance_payload(
                                        game,
                                        _display_identity(game, ver, plan, vstate),
                                        kind,
                                        start_ts=effective_ts,
                                        end_ts=(
                                            (end_ts if auth_ts_upgrade and not entry.get("end_actual")
                                             else entry.get("end_ts"))
                                            if kind == "maintenance" else None
                                        ),
                                        ping=ping,
                                        live_ping=live_ping,
                                        media_url=new_url,
                                        additional_media_url=(
                                            edit_gallery if is_kuro
                                            else edit_gallery or collapse_repair or entry.get("additional_media_url")
                                        ) or None,
                                        kv_media_urls=selected_kvs,
                                        estimated=is_est if auth_ts_upgrade else entry.get("provenance") == "estimated",
                                        estimate_source=(est_src if auth_ts_upgrade else
                                                         entry.get("estimate_source", est_src)),
                                        observed=(is_obs if auth_ts_upgrade else
                                                  entry.get("provenance") in ("observed", "override")),
                                        observed_source=est_src if auth_ts_upgrade else entry.get("observed_source") or "",
                                        media_inferred=_media_inferred(staged_vstate, new_url),
                                    )
                                    res = await ctx.webhook.edit(hook, msg_id, edit_card)
                                    if res.ok:
                                        vstate["launch_media"] = staged_vstate.get("launch_media", {})
                                        entry["media_tier"] = new_tier
                                        entry["media_url"] = new_url or ""
                                        entry["kv_media_urls"] = selected_kvs
                                        entry["kv_media_tier"] = 1 if selected_kvs else None
                                        entry["media_inferred"] = _media_inferred(staged_vstate, new_url)
                                        entry["ts"] = effective_ts
                                        if (game.key == "zzz" and edit_gallery and _is_video_url(edit_gallery)
                                                and not vstate.get("phase2")):
                                            vstate["phase2"] = {"status": "included", "media_url": edit_gallery,
                                                                "message_id": msg_id, "included_in": kind}
                                        entry["additional_media_url"] = (edit_gallery or collapse_repair
                                                                         or entry.get("additional_media_url") or "")
                                        if auth_ts_upgrade:
                                            entry["provenance"] = prov_tag
                                            entry["estimate_source"] = est_src if is_est else ""
                                            entry["observed_source"] = est_src if is_obs else ""
                                            if kind == "maintenance" and not entry.get("end_actual"):
                                                entry["end_ts"] = expected_end
                                        entry["edited_at"] = ctx.now
                                        if kind == "preload":
                                            entry["preload_note_hidden"] = True
                                        if auth_ts_upgrade:
                                            entry["timing_edit_attempts"] = 0
                                            entry["timing_edit_count"] = timing_edits + 1
                                        else:
                                            entry["edit_attempts"] = 0
                                            entry["edit_count"] = edit_count + 1
                                        if not ephemeral:
                                            ctx.state.save()
                                        ctx.report.append(
                                            f"🖼️ {game.short} {ver} {kind}: updated card silently (tier {cur_tier}->{new_tier})"
                                        )
                                    else:
                                        if auth_ts_upgrade:
                                            entry["timing_edit_attempts"] = timing_attempts + 1
                                        else:
                                            entry["edit_attempts"] = attempts + 1
                                        if not ephemeral:
                                            ctx.state.save()
                                        ctx.warnings.append(
                                            f"{game.short} {ver} {kind}: silent edit failed ({res.status}); preserving prior card state"
                                        )
                        continue

                if start_ts is None:
                    continue
                due = force or (seeded_at < start_ts <= ctx.now and ctx.now - start_ts <= ACTIVE_WINDOW_S)
                if kind == "live" and not force:
                    # Posted only for a maintenance this install announced itself (or saw start).
                    maint_entry = vstate.get("maintenance") or {}
                    due = due and maint_entry.get("status") == "posted"
                if not due:
                    continue

                binfo = await get_basic_info() if game.launcher.get("type") == "hoyoplay" else {}
                kmedia = await kuro_media_tagged() if is_kuro else {}
                staged_vstate = copy.deepcopy(vstate)
                staged_all = copy.deepcopy(versions_state)
                media_tier, media_url = await resolve_launch_media(
                    ctx,
                    game,
                    ver,
                    plan,
                    staged_vstate,
                    basic_info=binfo,
                    program_pins=program_pins,
                    kuro_media=kmedia,
                    versions_state=staged_all,
                    verified_cache=verified_cache,
                    get_kuro_notice=get_kuro_notice if is_kuro else None,
                    get_endfield_art=get_endfield_art if game.key == "endfield" else None,
                )
                seen_changed = False
                for s_ver, s_state in staged_all.items():
                    if isinstance(s_state, dict) and s_state.get("seen_media"):
                        dst = versions_state.setdefault(s_ver, {})
                        if dst.get("seen_media") != s_state["seen_media"]:
                            dst["seen_media"] = s_state["seen_media"]
                            seen_changed = True
                additional = None
                phase2_included = vstate.get("phase2") or {}
                if game.key in ("zzz", "endfield") and kind in ("preload", "maintenance", "live"):
                    if phase2_included.get("status") == "included":
                        additional = phase2_included.get("media_url")
                    elif kind in ("preload", "maintenance") and not phase2_included and (
                        (game.key == "zzz" and kind == "maintenance") or not any(
                            (vstate.get(k) or {}).get("status") in ("posted", "ambiguous")
                            for k in ("preload", "maintenance")
                        )
                    ):
                        additional = await _hoyoplay_concurrent_video(ctx, game, ver, plan, media_url, binfo,
                                                               staged_all, verified_cache)
                        reviewed = _reviewed_phase2(plan, ctx.now)
                        if (not additional and safe_url(media_url) and reviewed and reviewed[0] != safe_url(media_url)
                                and await _verify_launch_video(ctx.fetcher, reviewed[0], ctx.now, cache=verified_cache)):
                            additional = reviewed[0]
                if (additional is None and game.launcher.get("type") == "hoyoplay"
                        and (game.key != "zzz" or kind == "live")):
                    additional = await _hoyoplay_concurrent_video(
                        ctx, game, ver, plan, media_url, binfo, staged_all, verified_cache)
                gallery_additional = None
                if (additional is None and is_kuro
                        and kind in ("preload", "maintenance", "live")):
                    gallery_additional = await _kuro_concurrent_video(
                        ctx, game, ver, plans, media_url, kmedia, staged_all,
                        verified_cache=verified_cache)
                elif (additional is None and game.key in ("nte", "endfield")
                        and kind in ("preload", "maintenance", "live")):
                    gallery_additional = await _milestone_additional_media(
                        ctx, game, plan, media_url, verified_cache)
                selected_kvs = await launch_kv.select(
                    ctx, game, ver, plan, media_url, additional or gallery_additional,
                    basic_info=binfo, versions_state=versions_state, cache=verified_cache, kuro_media=kmedia,
                    retained=_version_kv_receipts(vstate, kind),
                    kind=kind,
                    kuro_notice=((await get_kuro_notice(ver)) or {}).get("image") if is_kuro else None)
                payload = maintenance_payload(
                    game,
                    _display_identity(game, ver, plan, vstate),
                    kind,
                    start_ts=int(start_ts),
                    end_ts=int(end_ts) if (kind == "maintenance" and end_ts) else None,
                    ping=ping,
                    live_ping=live_ping,
                    media_url=media_url,
                    additional_media_url=additional or gallery_additional,
                    kv_media_urls=selected_kvs,
                    estimated=is_est,
                    estimate_source=est_src,
                    observed=is_obs or (kind == "live" and prov_tag == "override"),
                    observed_source=(est_src if (game.key == "nte" and kind == "live")
                                     or (kind == "live" and prov_tag == "override") or is_obs else ""),
                    media_inferred=_media_inferred(staged_vstate, media_url),
                )
                result = await ctx.webhook.send(hook, payload, stop_on_ambiguous=True)
                if result.ambiguous or (result.ok and not result.message_id):
                    if additional and not phase2_included and game.key in ("zzz", "endfield"):
                        vstate["phase2"] = {"status": "ambiguous", "media_url": additional, "attempted_at": ctx.now}
                    vstate[kind] = {
                        "status": "ambiguous",
                        "ts": int(start_ts),
                        "provenance": prov_tag,
                        "attempted_at": ctx.now,
                        "media_tier": media_tier,
                        "media_url": media_url or "",
                    }
                    if not ephemeral:
                        ctx.state.save()
                    ctx.warnings.append(
                        f"{game.short} {ver} {kind}: ambiguous Discord webhook outcome; held to prevent duplicate repost"
                    )
                    continue
                if not result.ok:
                    if seen_changed and not ephemeral:
                        ctx.state.save()
                    ctx.warnings.append(
                        f"{game.short} {ver} {kind}: Discord send failed ({result.status}); will retry within active window"
                    )
                    continue

                vstate["launch_media"] = staged_vstate.get("launch_media", {})
                if additional and not phase2_included and game.key in ("zzz", "endfield"):
                    vstate["phase2"] = {"status": "included", "media_url": additional,
                                        "message_id": result.message_id, "included_in": kind}
                vstate[kind] = {
                    "status": "posted",
                    "ts": int(start_ts),
                    "end_ts": int(end_ts) if (kind == "maintenance" and end_ts) else None,
                    "provenance": prov_tag,
                    **({"preload_note_hidden": True} if kind == "preload" else {}),
                    "estimate_source": est_src if is_est else "",
                    "observed_source": est_src if (is_obs or (kind == "live" and prov_tag == "override")) else "",
                    "posted_at": ctx.now,
                    "message_id": result.message_id,
                    "media_tier": media_tier,
                    "media_url": media_url or "",
                    "media_inferred": _media_inferred(staged_vstate, media_url),
                    "additional_media_url": additional or gallery_additional or "",
                    "kv_media_urls": selected_kvs,
                    "kv_media_tier": 1 if selected_kvs else None,
                    "edit_attempts": 0,
                    "edit_count": 0,
                }
                if not ephemeral:
                    ctx.state.save()
                ctx.report.append(
                    f"🚀 {game.short} {ver} {kind}: posted ({result.message_id}, media tier {media_tier})"
                )
                if kind == "live" and not (game.key == "nte" and is_obs):
                    await _correct_maintenance_end(
                        ctx, game, ver, plan, vstate, hook, ping, int(start_ts), ephemeral=ephemeral,
                    )
            if game.key in ("zzz", "endfield"):
                await _send_reviewed_phase2(ctx, game, ver, plan, vstate, hook, seeded_at=seeded_at,
                                            ephemeral=ephemeral, verified_cache=verified_cache)
        if game.key in _HOYOPLAY_BACKGROUND_HOSTS or (game.key == "endfield" and isinstance(background, dict)):
            await _send_observed_background(ctx, game, record, plans, hook, ephemeral=ephemeral,
                                            verified_cache=verified_cache)
        if game.key == "endfield" and background is None and mirror_current:
            await _send_observed_background(ctx, game, record, plans, hook, ephemeral=ephemeral,
                                            verified_cache=verified_cache, mirror=True)
