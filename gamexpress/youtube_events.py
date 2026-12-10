"""Feature 6 Discord Guild Scheduled Events for official YouTube broadcasts.

Creates external server events ahead of time when YouTube exposes an upcoming
livestream/premiere, promotes early go-lives, and marks events completed as
soon as the broadcast ends. Errors stay isolated as RetryableWarning so event
API issues never block webhook notifications or hold the shared monitor.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import aiohttp

from .http import BOT_UA, BROWSER_UA, CHUNK_BYTES
from .models import RetryableWarning
from .sources import youtube as source

log = logging.getLogger("gamexpress.youtube_events")

DISCORD_API = "https://discord.com/api/v10"
SNOWFLAKE_RE = re.compile(r"[0-9]{1,32}\Z")
GUILD_SNOWFLAKE_RE = re.compile(r"[0-9]{15,25}\Z")
EVENT_STATUSES = frozenset({"scheduled", "active", "completed", "canceled"})
SPECULATIVE_DURATION_S = 4 * 3600
MIN_FUTURE_START_S = 60
MAX_COVER_BYTES = 7 * 1024 * 1024
MIN_COVER_WIDTH = 320
MIN_COVER_HEIGHT = 180
MISSING_CANCEL_CHECKS = 2

_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
})

DISCORD_SCHEDULED = 1
DISCORD_ACTIVE = 2
DISCORD_COMPLETED = 3
DISCORD_CANCELED = 4
DISCORD_PRIVACY_GUILD_ONLY = 2
DISCORD_ENTITY_EXTERNAL = 3

_DIVIDER_LINE_RE = re.compile(r"^[-=_─━~*•·✦✧★☆]{4,}\Z")
_FOOTER_HEADER_RE = re.compile(
    r"^[\s✦✧★☆◆◇■□▸►▶»【\[#*~—–-]*(?:"
    r"follow\s+(?:us|our\b)|"
    r"stay\s+(?:tuned|connected)\b|"
    r"official\s+(?:links?|channels?|social\s+media|communities)\b|"
    r"download\s+(?:[\w\s:'’-]{1,40}\s+)?(?:now|here|for\s+free|free|the\s+game)\b|"
    r"pre-?register\s+(?:[\w\s:'’-]{1,40}\s+)?(?:now|here|today)\b|"
    r"find\s+us\s+on\b|"
    r"subscribe\s+to\s+our\b|"
    r"social\s+media\s*:"
    r")",
    re.IGNORECASE,
)
_SOCIAL_LINK_LINE_RE = re.compile(
    r"^(?:[-*•▸►▶»✦✧★☆]+\s*)?(?:watch\s+on\s+|join\s+(?:our\s+)?)?(?:"
    r"(?:x\s*/\s*twitter|twitter\s*/\s*x|youtube|twitch|x|twitter|facebook|instagram|tiktok|"
    r"discord|reddit|hoyolab|skport|telegram|vk|bilibili|official\s+(?:website|site|page)|"
    r"pre-?register|download(?:\s+now)?)"
    r"\s*(?:\([^)]*\))?\s*(?:[:»>-]+|>>)\s*https?://\S+"
    r"|https?://(?:hoyo\.link|linktr\.ee|bit\.ly)/\S+"
    r")\Z",
    re.IGNORECASE,
)
_PURE_HASHTAGS_LINE_RE = re.compile(r"^(?:#[^\s#]+\s*)+\Z")
_TRAILING_HASHTAGS_RE = re.compile(r"(?:\s+#[^\s#\d]\S*)+\s*\Z")


def iso_utc(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _parse_iso_ts(value: object) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.timestamp() <= 0:
            return None
        return int(parsed.timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def format_event_name(title: str, channel_name: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", title or "").strip()
    if len(cleaned) < 2:
        cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", f"{channel_name} Livestream").strip()
    if len(cleaned) < 2:
        cleaned = "YouTube Livestream"
    if len(cleaned) > 100:
        cut = cleaned[:99].rstrip()
        cleaned = (cut or cleaned[:99]) + "…"
    return cleaned


def format_event_description(raw: str) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    normalized = "".join(ch for ch in normalized if ch == "\n" or ord(ch) >= 32)
    kept: list[str] = []
    for line in normalized.split("\n"):
        stripped = line.strip()
        if not stripped:
            kept.append("")
            continue
        if _DIVIDER_LINE_RE.match(stripped) or _FOOTER_HEADER_RE.match(stripped):
            break
        if _SOCIAL_LINK_LINE_RE.match(stripped) or _PURE_HASHTAGS_LINE_RE.match(stripped):
            continue
        kept.append(stripped)
    text = "\n".join(kept).strip()
    text = _TRAILING_HASHTAGS_RE.sub("", text).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    if not text:
        return None
    if len(text) > 1000:
        head = text[:999]
        split_at = max(head.rfind("\n"), head.rfind(" "))
        if split_at >= 600:
            head = head[:split_at]
        text = head.rstrip() + "…"
    return text or None


def image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Parse (width, height) from JPEG, PNG, or GIF headers without external libraries."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 10:
        return None
    raw = memoryview(data)
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        if len(raw) < 24 or raw[12:16] != b"IHDR":
            return None
        w = int.from_bytes(raw[16:20], "big")
        h = int.from_bytes(raw[20:24], "big")
        return (w, h) if w > 0 and h > 0 else None
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        w = int.from_bytes(raw[6:8], "little")
        h = int.from_bytes(raw[8:10], "little")
        return (w, h) if w > 0 and h > 0 else None
    if raw[:2] == b"\xff\xd8":
        idx = 2
        n = len(raw)
        while idx + 1 < n:
            if raw[idx] != 0xFF:
                idx += 1
                continue
            while idx < n and raw[idx] == 0xFF:
                idx += 1
            if idx >= n:
                break
            marker = raw[idx]
            idx += 1
            if marker == 0x00 or marker == 0x01 or 0xD0 <= marker <= 0xD8:
                continue
            if marker in (0xD9, 0xDA):
                break
            if idx + 2 > n:
                break
            seg_len = int.from_bytes(raw[idx : idx + 2], "big")
            if seg_len < 2 or idx + seg_len > n:
                break
            if marker in _JPEG_SOF_MARKERS:
                if seg_len < 7:
                    return None
                h = int.from_bytes(raw[idx + 3 : idx + 5], "big")
                w = int.from_bytes(raw[idx + 5 : idx + 7], "big")
                return (w, h) if w > 0 and h > 0 else None
            idx += seg_len
    return None


def image_data_uri(
    data: bytes,
    *,
    min_width: int = MIN_COVER_WIDTH,
    min_height: int = MIN_COVER_HEIGHT,
) -> str | None:
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MAX_COVER_BYTES:
        return None
    raw = bytes(data)
    if raw.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif raw.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    else:
        return None
    dims = image_dimensions(raw)
    if dims is None or dims[0] < min_width or dims[1] < min_height:
        return None
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


async def resolve_working_thumbnail(
    session,
    candidates: Sequence[str],
    *,
    deadline: float | None = None,
) -> tuple[str | None, str | None, tuple[int, int] | None]:
    """Walk candidate YouTube thumbnail URLs (1280x720 maxres first) and return the first real image.

    Verifies HTTP 200, image magic bytes, payload size, and decoded pixel dimensions (`>= 320x180`)
    so `maxresdefault.jpg` (1280x720) is chosen immediately when present and automatically steps
    down (`sddefault.jpg` -> `hqdefault.jpg` -> `mqdefault.jpg`) if a tier serves a 120x90 placeholder.
    """
    if session is None or not hasattr(session, "request"):
        return None, None, None
    seen: set[str] = set()
    for url in candidates:
        if not isinstance(url, str) or not url or url in seen:
            continue
        seen.add(url)
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname not in source.THUMBNAIL_HOSTS:
            continue
        if deadline is not None and time.monotonic() + 15 >= deadline:
            break
        try:
            async with session.request(
                "GET",
                url,
                headers={"User-Agent": BROWSER_UA, "Accept": "image/jpeg,image/png,image/gif"},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if int(getattr(resp, "status", 0) or 0) != 200:
                    continue
                raw = bytearray()
                too_large = False
                async for chunk in resp.content.iter_chunked(CHUNK_BYTES):
                    raw.extend(chunk)
                    if len(raw) > MAX_COVER_BYTES:
                        too_large = True
                        break
                if too_large:
                    continue
                body = bytes(raw)
                dims = image_dimensions(body)
                uri = image_data_uri(body)
                if uri is not None and dims is not None:
                    return url, uri, dims
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
            continue
    return None, None, None


def extract_youtube_id(location: object) -> str | None:
    if not isinstance(location, str) or not location.strip():
        return None
    try:
        parsed = urlsplit(location.strip())
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    candidate = None
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        if parsed.path == "/watch":
            vals = parse_qs(parsed.query).get("v") or []
            candidate = vals[0] if vals else None
        elif parsed.path.startswith(("/live/", "/shorts/")):
            parts = [p for p in parsed.path.split("/") if p]
            candidate = parts[1] if len(parts) >= 2 else None
    elif host == "youtu.be":
        parts = [p for p in parsed.path.split("/") if p]
        candidate = parts[0] if parts else None
    if isinstance(candidate, str) and source.VIDEO_ID.fullmatch(candidate):
        return candidate
    return None


GUILD_HASH_RE = re.compile(r"[0-9a-f]{16}\Z")


def valid_event_record(ev: object) -> bool:
    if not isinstance(ev, dict):
        return False
    allowed = {
        "id", "guild", "guild_id", "status", "scheduled_start_ts", "scheduled_end_ts",
        "saw_live", "missing_checks",
    }
    if not set(ev).issubset(allowed):
        return False
    has_hash = "guild" in ev
    has_raw = "guild_id" in ev
    if has_hash == has_raw:
        return False
    if has_hash and (not isinstance(ev.get("guild"), str) or not GUILD_HASH_RE.fullmatch(ev["guild"])):
        return False
    if has_raw and (not isinstance(ev.get("guild_id"), str) or not SNOWFLAKE_RE.fullmatch(ev["guild_id"])):
        return False
    if (ev.get("status") not in EVENT_STATUSES
            or not isinstance(ev.get("id"), str) or not SNOWFLAKE_RE.fullmatch(ev["id"])
            or type(ev.get("scheduled_start_ts")) is not int or ev["scheduled_start_ts"] <= 0
            or type(ev.get("scheduled_end_ts")) is not int
            or ev["scheduled_end_ts"] <= ev["scheduled_start_ts"]):
        return False
    if "saw_live" in ev and type(ev["saw_live"]) is not bool:
        return False
    return not ("missing_checks" in ev and (type(ev["missing_checks"]) is not int or ev["missing_checks"] < 0))


def build_create_payload(
    upload: source.Upload,
    channel_name: str = "",
    *,
    start_ts: int | None = None,
    end_ts: int | None = None,
    now_ts: int | None = None,
    cover_data_uri: str | None = None,
) -> dict:
    clock = int(time.time()) if now_ts is None else int(now_ts)
    if start_ts is None:
        raw_start = upload.scheduled_start_ts or upload.actual_start_ts or upload.published_ts or clock
        start_ts = max(int(raw_start), clock + MIN_FUTURE_START_S)
    if end_ts is None:
        end_ts = max(int(start_ts) + 300, int(start_ts) + SPECULATIVE_DURATION_S)
    payload: dict = {
        "channel_id": None,
        "name": format_event_name(upload.title, channel_name),
        "privacy_level": DISCORD_PRIVACY_GUILD_ONLY,
        "scheduled_start_time": iso_utc(start_ts),
        "scheduled_end_time": iso_utc(end_ts),
        "entity_type": DISCORD_ENTITY_EXTERNAL,
        "entity_metadata": {"location": upload.url},
    }
    desc = format_event_description(upload.description)
    if desc:
        payload["description"] = desc
    if cover_data_uri:
        payload["image"] = cover_data_uri
    return payload


class DiscordEventManager:
    """Lazy, single-guild Discord Scheduled Event coordinator for one monitor run."""

    def __init__(self, ctx) -> None:
        self.ctx = ctx
        s = ctx.settings
        self.enabled = bool(getattr(s, "youtube_events_enabled", True))
        self.guild_id = str(getattr(s, "discord_guild_id", "") or "").strip()
        self.guild_hash = source.guild_fingerprint(self.guild_id) if self.guild_id else ""
        self.token = str(getattr(s, "discord_bot_token", "") or "").strip()
        self.configured = False
        self._loaded = False
        self._list_failed = False
        self.by_id: dict[str, dict] = {}
        self.by_video_id: dict[str, dict] = {}
        self._next_slot = 0.0

        if not self.enabled or not self.guild_id:
            return
        if not GUILD_SNOWFLAKE_RE.fullmatch(self.guild_id):
            ctx.warnings.append(RetryableWarning(
                "YouTube Discord events: DISCORD_GUILD_ID is not a numeric snowflake; events skipped"
            ))
            return
        if not self.token:
            ctx.warnings.append(RetryableWarning(
                "YouTube Discord events: DISCORD_GUILD_ID is set without DISCORD_BOT_TOKEN; events skipped"
            ))
            return
        self.configured = True

    def _session(self) -> aiohttp.ClientSession | None:
        for owner in (getattr(self.ctx, "fetcher", None), getattr(self.ctx, "webhook", None)):
            sess = getattr(owner, "session", None)
            if sess is not None and hasattr(sess, "request"):
                return sess
        return None

    def _mark_health(self, ok: bool, err: str = "") -> None:
        mark = getattr(getattr(self.ctx, "fetcher", None), "_mark", None)
        if callable(mark):
            mark("discord:events", ok, err)

    async def _pace(self) -> None:
        now = time.monotonic()
        if now < self._next_slot:
            await asyncio.sleep(self._next_slot - now)
        self._next_slot = time.monotonic() + 0.5

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: dict | None = None,
        deadline: float | None = None,
    ) -> tuple[int, object, str]:
        if deadline is not None and time.monotonic() + 15 >= deadline:
            return 0, None, "run budget exhausted"
        session = self._session()
        if session is None:
            return 0, None, "HTTP session unavailable"
        headers = {
            "Authorization": f"Bot {self.token}",
            "User-Agent": BOT_UA,
            "Accept": "application/json",
        }
        url = f"{DISCORD_API}{path}"
        timeout_s = 30 if (payload and "image" in payload) else 15
        for attempt in range(2):
            if method != "GET":
                await self._pace()
            try:
                kwargs: dict = {
                    "headers": headers,
                    "allow_redirects": False,
                    "timeout": aiohttp.ClientTimeout(total=timeout_s),
                }
                if payload is not None:
                    kwargs["json"] = payload
                async with session.request(method, url, **kwargs) as resp:
                    status = int(getattr(resp, "status", 0) or 0)
                    raw_text = await resp.text()
                    parsed = None
                    if raw_text:
                        try:
                            parsed = json.loads(raw_text)
                        except json.JSONDecodeError:
                            parsed = None
                    if 200 <= status < 300:
                        self._mark_health(True)
                        return status, parsed, ""
                    if status == 429 and attempt == 0:
                        retry_after = 1.5
                        if isinstance(parsed, dict) and isinstance(parsed.get("retry_after"), (int, float)):
                            retry_after = float(parsed["retry_after"])
                        else:
                            hdr = getattr(resp, "headers", {}).get("Retry-After", "")
                            try:
                                retry_after = float(hdr)
                            except (TypeError, ValueError):
                                retry_after = 1.5
                        if 0 <= retry_after <= 5.0:
                            await asyncio.sleep(max(retry_after, 0.25))
                            continue
                    detail = {
                        401: "HTTP 401 (bot token rejected)",
                        403: "HTTP 403 (bot lacks Create/Manage Events permission in guild)",
                        404: "HTTP 404 (guild or scheduled event not found)",
                        429: "HTTP 429 (rate limited)",
                    }.get(status, f"HTTP {status}")
                    self._mark_health(False, detail)
                    return status, parsed, detail
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError, UnicodeDecodeError) as exc:
                err = type(exc).__name__
                self._mark_health(False, err)
                return 0, None, err
        return 0, None, "request failed"

    def _now(self) -> int:
        sess = self._session()
        if isinstance(sess, aiohttp.ClientSession):
            return int(time.time())
        return int(getattr(self.ctx, "now", 0) or time.time())

    async def _fetch_cover_data_uri(self, upload: source.Upload, *, deadline: float | None = None) -> str | None:
        candidates = upload.thumbnail_urls or ((upload.thumbnail_url,) if upload.thumbnail_url else ())
        if not candidates:
            return None
        _, uri, _ = await resolve_working_thumbnail(self._session(), candidates, deadline=deadline)
        return uri

    def _index_remote_event(self, item: Mapping) -> None:
        eid = str(item.get("id") or "")
        if not SNOWFLAKE_RE.fullmatch(eid):
            return
        entry = dict(item)
        self.by_id[eid] = entry
        if entry.get("status") not in (DISCORD_SCHEDULED, DISCORD_ACTIVE):
            return
        meta = item.get("entity_metadata")
        loc = meta.get("location") if isinstance(meta, Mapping) else None
        vid = extract_youtube_id(loc)
        if vid:
            prev = self.by_video_id.get(vid)
            if prev is None or (entry.get("status") == DISCORD_ACTIVE and prev.get("status") != DISCORD_ACTIVE):
                self.by_video_id[vid] = entry

    async def _ensure_guild_events(self, deadline: float | None) -> bool:
        if self._loaded:
            return not self._list_failed
        self._loaded = True
        status, data, detail = await self._request_json(
            "GET", f"/guilds/{self.guild_id}/scheduled-events", deadline=deadline
        )
        if status != 200 or not isinstance(data, list):
            self._list_failed = True
            self.ctx.warnings.append(RetryableWarning(
                f"YouTube Discord events: could not list guild scheduled events ({detail or 'invalid response'})"
            ))
            return False
        for item in data:
            if isinstance(item, Mapping):
                self._index_remote_event(item)
        return True

    def _adopt_record(self, remote: Mapping, *, fallback_now: int, saw_live: bool) -> dict | None:
        eid = str(remote.get("id") or "")
        if not SNOWFLAKE_RE.fullmatch(eid):
            return None
        r_status = remote.get("status")
        status_str = "active" if r_status == DISCORD_ACTIVE else "scheduled"
        start_ts = _parse_iso_ts(remote.get("scheduled_start_time")) or fallback_now
        end_ts = _parse_iso_ts(remote.get("scheduled_end_time")) or (start_ts + SPECULATIVE_DURATION_S)
        if end_ts <= start_ts:
            end_ts = start_ts + SPECULATIVE_DURATION_S
        rec: dict = {
            "id": eid,
            "guild": self.guild_hash,
            "status": status_str,
            "scheduled_start_ts": start_ts,
            "scheduled_end_ts": end_ts,
        }
        if saw_live or status_str == "active":
            rec["saw_live"] = True
        return rec

    async def _close_remote_event(
        self,
        channel_key: str,
        vid: str,
        ev: dict,
        remote_status: int | None,
        *,
        aired: bool,
        deadline: float | None,
    ) -> bool:
        eid = ev["id"]
        path = f"/guilds/{self.guild_id}/scheduled-events/{eid}"
        if remote_status in (DISCORD_COMPLETED, DISCORD_CANCELED):
            ev["status"] = "completed" if remote_status == DISCORD_COMPLETED else "canceled"
            self.by_id.pop(eid, None)
            return True
        if remote_status == DISCORD_ACTIVE:
            st, _, detail = await self._request_json(
                "PATCH", path, payload={"status": DISCORD_COMPLETED}, deadline=deadline
            )
            if st in (200, 404):
                ev["status"] = "completed"
                self.by_id.pop(eid, None)
                return True
            if st == 400:
                gst, gdata, _ = await self._request_json("GET", path, deadline=deadline)
                if gst == 404 or (isinstance(gdata, Mapping) and gdata.get("status") in (DISCORD_COMPLETED, DISCORD_CANCELED)):
                    ev["status"] = "completed"
                    self.by_id.pop(eid, None)
                    return True
            self.ctx.warnings.append(RetryableWarning(
                f"YouTube {channel_key}: could not complete Discord event for {vid} ({detail})"
            ))
            return False
        if aired:
            # Discord requires SCHEDULED (1) -> ACTIVE (2) -> COMPLETED (3).
            st1, _, detail1 = await self._request_json(
                "PATCH", path, payload={"status": DISCORD_ACTIVE}, deadline=deadline
            )
            if st1 == 404:
                ev["status"] = "completed"
                self.by_id.pop(eid, None)
                return True
            if st1 != 200:
                self.ctx.warnings.append(RetryableWarning(
                    f"YouTube {channel_key}: could not transition Discord event active for {vid} ({detail1})"
                ))
                return False
            st2, _, detail2 = await self._request_json(
                "PATCH", path, payload={"status": DISCORD_COMPLETED}, deadline=deadline
            )
            if st2 in (200, 404):
                ev["status"] = "completed"
                self.by_id.pop(eid, None)
                return True
            ev["status"] = "active"
            self.ctx.warnings.append(RetryableWarning(
                f"YouTube {channel_key}: could not complete Discord event for {vid} ({detail2})"
            ))
            return False
        st, _, detail = await self._request_json(
            "PATCH", path, payload={"status": DISCORD_CANCELED}, deadline=deadline
        )
        if st in (200, 404):
            ev["status"] = "canceled"
            self.by_id.pop(eid, None)
            return True
        if st == 400:
            gst, gdata, _ = await self._request_json("GET", path, deadline=deadline)
            if gst == 404 or (isinstance(gdata, Mapping) and gdata.get("status") in (DISCORD_COMPLETED, DISCORD_CANCELED)):
                ev["status"] = "canceled"
                self.by_id.pop(eid, None)
                return True
        self.ctx.warnings.append(RetryableWarning(
            f"YouTube {channel_key}: could not cancel Discord event for {vid} ({detail})"
        ))
        return False

    def _matches_guild(self, ev: Mapping) -> bool:
        return source.event_matches_guild(ev, self.guild_id)

    def _normalize_guild_field(self, ev: dict) -> bool:
        if "guild_id" in ev and self.guild_hash:
            ev.pop("guild_id", None)
            ev["guild"] = self.guild_hash
            return True
        return False

    def open_count(self, videos: Mapping[str, dict]) -> int:
        if not self.configured:
            return 0
        return sum(
            1 for row in videos.values()
            if isinstance(row.get("event"), dict)
            and self._matches_guild(row["event"])
            and row["event"].get("status") in ("scheduled", "active")
        )

    async def sync_channel(
        self,
        channel: source.Channel,
        videos: dict[str, dict],
        uploads: Sequence[source.Upload],
        checked_ids: Sequence[str],
        *,
        activity: dict,
        save_fn: Callable[[], None],
        baseline_seed: bool = False,
    ) -> None:
        if not self.configured:
            return
        candidates = [
            u for u in uploads
            if u.live_broadcast in ("upcoming", "live")
            and (not baseline_seed or u.live_broadcast == "upcoming" or channel.events_only)
            and u.video_id in videos
            and videos[u.video_id].get("status") != "seeded"
        ]
        open_rows = [
            (vid, row) for vid, row in sorted(videos.items(), key=lambda pair: (pair[1]["published_ts"], pair[0]))
            if isinstance(row.get("event"), dict)
            and self._matches_guild(row["event"])
            and row["event"].get("status") in ("scheduled", "active")
        ]
        needs_create = [
            u for u in candidates
            if not (isinstance(videos[u.video_id].get("event"), dict)
                    and self._matches_guild(videos[u.video_id]["event"]))
            and (u.live_broadcast == "live" or u.scheduled_start_ts is not None)
        ]
        if not open_rows and not needs_create:
            return

        if self.ctx.settings.dry_run:
            activity["events_planned"] = activity.get("events_planned", 0) + len(needs_create)
            activity["open_events"] = len(open_rows)
            return

        deadline = self.ctx.candidate_deadline
        if not await self._ensure_guild_events(deadline):
            activity["open_events"] = self.open_count(videos)
            return

        checked = set(checked_ids)
        upload_map = {u.video_id: u for u in uploads if not u.diagnostic_stub}
        now = self._now()
        changed = False

        # 1. Reconcile already-recorded open events for this guild.
        for vid, row in open_rows:
            ev = row["event"]
            if self._normalize_guild_field(ev):
                changed = True
            remote = self.by_id.get(ev["id"])
            if remote is None:
                # Discord already auto-completed, auto-canceled, or an admin closed/deleted it.
                ev["status"] = "completed" if (ev.get("saw_live") or ev["status"] == "active") else "canceled"
                ev.pop("missing_checks", None)
                changed = True
                continue

            remote_status = remote.get("status")
            if remote_status in (DISCORD_COMPLETED, DISCORD_CANCELED):
                ev["status"] = "completed" if remote_status == DISCORD_COMPLETED else "canceled"
                ev.pop("missing_checks", None)
                changed = True
                continue
            if remote_status == DISCORD_ACTIVE and ev["status"] != "active":
                ev["status"] = "active"
                changed = True

            u = upload_map.get(vid)
            if u is not None:
                if "missing_checks" in ev:
                    ev.pop("missing_checks", None)
                    changed = True
                if u.live_broadcast == "upcoming":
                    if (remote_status == DISCORD_SCHEDULED
                            and u.scheduled_start_ts is not None
                            and u.scheduled_start_ts > now + 60
                            and abs(u.scheduled_start_ts - ev["scheduled_start_ts"]) >= 60):
                        new_start = u.scheduled_start_ts
                        new_end = new_start + SPECULATIVE_DURATION_S
                        st, _, detail = await self._request_json(
                            "PATCH",
                            f"/guilds/{self.guild_id}/scheduled-events/{ev['id']}",
                            payload={
                                "scheduled_start_time": iso_utc(new_start),
                                "scheduled_end_time": iso_utc(new_end),
                            },
                            deadline=deadline,
                        )
                        if st == 200:
                            ev["scheduled_start_ts"] = new_start
                            ev["scheduled_end_ts"] = new_end
                            changed = True
                            activity["events_updated"] = activity.get("events_updated", 0) + 1
                            self.ctx.report.append(
                                f"📅 YouTube {channel.key}: updated Discord event schedule for {vid}"
                            )
                        elif st == 404:
                            ev["status"] = "canceled"
                            changed = True
                        else:
                            self.ctx.warnings.append(RetryableWarning(
                                f"YouTube {channel.key}: could not reschedule Discord event for {vid} ({detail})"
                            ))
                elif u.live_broadcast == "live":
                    if not ev.get("saw_live"):
                        ev["saw_live"] = True
                        changed = True
                    if remote_status == DISCORD_SCHEDULED:
                        st, _, detail = await self._request_json(
                            "PATCH",
                            f"/guilds/{self.guild_id}/scheduled-events/{ev['id']}",
                            payload={"status": DISCORD_ACTIVE},
                            deadline=deadline,
                        )
                        if st == 200:
                            ev["status"] = "active"
                            remote["status"] = DISCORD_ACTIVE
                            changed = True
                            activity["events_updated"] = activity.get("events_updated", 0) + 1
                            self.ctx.report.append(
                                f"📅 YouTube {channel.key}: started Discord event for live stream {vid}"
                            )
                        elif st == 404:
                            ev["status"] = "completed"
                            changed = True
                        else:
                            self.ctx.warnings.append(RetryableWarning(
                                f"YouTube {channel.key}: could not activate Discord event for {vid} ({detail})"
                            ))
                    elif remote_status == DISCORD_ACTIVE and ev["scheduled_end_ts"] - now < 3600:
                        ext_end = now + SPECULATIVE_DURATION_S
                        st_ext, _, _ = await self._request_json(
                            "PATCH",
                            f"/guilds/{self.guild_id}/scheduled-events/{ev['id']}",
                            payload={"scheduled_end_time": iso_utc(ext_end)},
                            deadline=deadline,
                        )
                        if st_ext == 200:
                            ev["scheduled_end_ts"] = ext_end
                            changed = True
                else:
                    # live_broadcast == "none": broadcast finished on YouTube.
                    aired = bool(u.actual_end_ts or u.actual_start_ts or ev.get("saw_live")
                                 or remote_status == DISCORD_ACTIVE or row.get("status") == "posted")
                    if await self._close_remote_event(
                        channel.key, vid, ev, remote_status, aired=aired, deadline=deadline
                    ):
                        changed = True
                        counter_key = "events_completed" if ev.get("status") == "completed" else "events_canceled"
                        activity[counter_key] = activity.get(counter_key, 0) + 1
                        self.ctx.report.append(
                            f"📅 YouTube {channel.key}: closed Discord event for finished broadcast {vid}"
                        )
            elif vid in checked:
                # videos.list succeeded and omitted/privated this ID.
                if ev.get("saw_live") or row.get("status") == "posted":
                    if await self._close_remote_event(
                        channel.key, vid, ev, remote_status, aired=True, deadline=deadline
                    ):
                        ev.pop("missing_checks", None)
                        changed = True
                        counter_key = "events_completed" if ev.get("status") == "completed" else "events_canceled"
                        activity[counter_key] = activity.get(counter_key, 0) + 1
                        self.ctx.report.append(
                            f"📅 YouTube {channel.key}: closed Discord event after live broadcast {vid} ended"
                        )
                else:
                    ev["missing_checks"] = ev.get("missing_checks", 0) + 1
                    changed = True
                    if ev["missing_checks"] >= MISSING_CANCEL_CHECKS and await self._close_remote_event(
                        channel.key, vid, ev, remote_status, aired=(remote_status == DISCORD_ACTIVE), deadline=deadline
                    ):
                        ev.pop("missing_checks", None)
                        counter_key = "events_completed" if ev.get("status") == "completed" else "events_canceled"
                        activity[counter_key] = activity.get(counter_key, 0) + 1
                        self.ctx.report.append(
                            f"📅 YouTube {channel.key}: canceled Discord event for unavailable broadcast {vid}"
                        )

        if changed:
            save_fn()

        # 2. Create (or adopt) events for newly observed upcoming/live broadcasts.
        for u in needs_create:
            if deadline is not None and time.monotonic() + 20 >= deadline:
                break
            row = videos[u.video_id]
            existing_remote = self.by_video_id.get(u.video_id)
            if existing_remote is not None:
                adopted = self._adopt_record(
                    existing_remote, fallback_now=max(now, 1), saw_live=(u.live_broadcast == "live")
                )
                if adopted is not None:
                    row["event"] = adopted
                    save_fn()
                    if u.live_broadcast == "live" and existing_remote.get("status") == DISCORD_SCHEDULED:
                        st, _, _ = await self._request_json(
                            "PATCH",
                            f"/guilds/{self.guild_id}/scheduled-events/{adopted['id']}",
                            payload={"status": DISCORD_ACTIVE},
                            deadline=deadline,
                        )
                        if st == 200:
                            adopted["status"] = "active"
                            existing_remote["status"] = DISCORD_ACTIVE
                            save_fn()
                continue

            cover = await self._fetch_cover_data_uri(u, deadline=deadline)
            ref_now = self._now()
            if (u.live_broadcast == "upcoming"
                    and u.scheduled_start_ts is not None
                    and u.scheduled_start_ts > ref_now + MIN_FUTURE_START_S):
                start_ts = u.scheduled_start_ts
            else:
                start_ts = ref_now + 90
            end_ts = start_ts + SPECULATIVE_DURATION_S
            payload = build_create_payload(
                u, channel.name, start_ts=start_ts, end_ts=end_ts, cover_data_uri=cover
            )
            st, created, detail = await self._request_json(
                "POST", f"/guilds/{self.guild_id}/scheduled-events", payload=payload, deadline=deadline
            )
            if st == 400 and "image" in payload:
                payload_no_img = {k: v for k, v in payload.items() if k != "image"}
                st, created, detail = await self._request_json(
                    "POST", f"/guilds/{self.guild_id}/scheduled-events", payload=payload_no_img, deadline=deadline
                )
            created_id = str(created.get("id") or "") if isinstance(created, Mapping) else ""
            if st not in (200, 201) or not SNOWFLAKE_RE.fullmatch(created_id):
                self.ctx.warnings.append(RetryableWarning(
                    f"YouTube {channel.key}: could not create Discord event for {u.video_id} ({detail or 'missing event ID'})"
                ))
                continue

            ev_record: dict = {
                "id": created_id,
                "guild": self.guild_hash,
                "status": "scheduled",
                "scheduled_start_ts": start_ts,
                "scheduled_end_ts": end_ts,
            }
            if u.live_broadcast == "live":
                ev_record["saw_live"] = True
            row["event"] = ev_record
            save_fn()
            if isinstance(created, Mapping):
                self._index_remote_event(created)
            activity["events_created"] = activity.get("events_created", 0) + 1

            if u.live_broadcast == "live":
                st_act, _, detail_act = await self._request_json(
                    "PATCH",
                    f"/guilds/{self.guild_id}/scheduled-events/{created_id}",
                    payload={"status": DISCORD_ACTIVE},
                    deadline=deadline,
                )
                if st_act == 200:
                    ev_record["status"] = "active"
                    if created_id in self.by_id:
                        self.by_id[created_id]["status"] = DISCORD_ACTIVE
                    save_fn()
                    activity["events_updated"] = activity.get("events_updated", 0) + 1
                else:
                    self.ctx.warnings.append(RetryableWarning(
                        f"YouTube {channel.key}: created Discord event for {u.video_id} but could not set active ({detail_act})"
                    ))
            self.ctx.report.append(
                f"📅 YouTube {channel.key}: {'started' if ev_record['status'] == 'active' else 'scheduled'} "
                f"Discord event for {u.video_id}"
            )

        activity["open_events"] = self.open_count(videos)
