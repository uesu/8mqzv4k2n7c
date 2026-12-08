"""Official YouTube Data API discovery. No XML, scraping, media or Discord access.

Channel and video identity are validated independently. Only documented uploads
playlists/video IDs are used; thumbnails and mutable titles are never cursors.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..models import SourceUnavailable

MANIFEST = Path(__file__).resolve().parents[2] / "config" / "youtube_channels.json"
CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}\Z")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
KEY = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")
PLAYLIST_ID = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
API = "https://www.googleapis.com/youtube/v3/"
BACKEND = "youtube-data-api-v3"
MAX_PAGES = 3
PAGE_SIZE = 50
MAX_PENDING_CHECKS = 50


@dataclass(frozen=True)
class Channel:
    key: str
    name: str
    channel_id: str

    @property
    def webhook_secret(self) -> str:
        return f"DISCORD_WEBHOOK_YOUTUBE_{self.key.upper()}"


@dataclass(frozen=True)
class Upload:
    video_id: str
    title: str
    published_ts: int
    ready: bool = True  # Public, not upcoming; never a Discord-playback guarantee.

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


@dataclass(frozen=True)
class Discovery:
    channel: Channel
    uploads: tuple[Upload, ...] | None
    error: str = ""
    checked_ts: int | None = None
    playlist_id: str | None = None
    pages: int = 0
    observed_count: int = 0


def load_channels(path: Path = MANIFEST) -> tuple[Channel, ...]:
    """Validate the whole manifest before discovery; never quietly drop a bad row."""
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError("YouTube manifest must contain a list of at most 100 channels")
    channels = []
    keys: set[str] = set()
    ids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"key", "name", "channel_id"}:
            raise ValueError("YouTube channel needs key, name and channel_id only")
        key, name, channel_id = row["key"], row["name"], row["channel_id"]
        if (not isinstance(key, str) or not KEY.fullmatch(key)
                or not isinstance(name, str) or not name.strip() or len(name) > 100
                or name != name.strip() or any(ord(c) < 32 for c in name)
                or not isinstance(channel_id, str) or not CHANNEL_ID.fullmatch(channel_id)):
            raise ValueError("Invalid YouTube channel identity")
        if key in keys or channel_id in ids:
            raise ValueError("Duplicate YouTube channel key or ID")
        channels.append(Channel(key, name, channel_id))
        keys.add(key)
        ids.add(channel_id)
    return tuple(channels)


def configured_channels(channels: Sequence[Channel], env: Mapping[str, str]) -> tuple[Channel, ...]:
    """Dedicated route only; retirement wins over credentials and other switches."""
    from ..lifecycle import retired_games

    retired = retired_games()
    return tuple(channel for channel in channels
                 if channel.key not in retired and isinstance(env.get(channel.webhook_secret), str)
                 and env[channel.webhook_secret].strip())


def published_ts(value) -> int:
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.timestamp() <= 0:
            raise ValueError
        return int(stamp.timestamp())
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        raise SourceUnavailable("YouTube API publication time invalid") from None


async def api_get(fetcher, key: str, resource: str, *, deadline=None, **params) -> dict:
    """Credential in a header, fixed endpoints, no redirects/retries or raw errors."""
    if not isinstance(key, str) or not key.strip():
        raise SourceUnavailable("YouTube API key not configured")
    if resource not in ("channels", "playlistItems", "videos"):
        raise SourceUnavailable("YouTube API resource invalid")
    if deadline is not None and time.monotonic() + 10 >= deadline:
        raise SourceUnavailable("YouTube API run budget exhausted")
    try:
        data = await fetcher.get_json(
            API + resource, source=f"youtube:api:{resource}", params=params,
            headers={"X-Goog-Api-Key": key.strip(), "Accept": "application/json",
                     "Cache-Control": "no-cache", "Pragma": "no-cache"},
            retries=0, timeout=8, allow_redirects=False)
    except Exception:
        raise SourceUnavailable("YouTube API request unavailable") from None
    if (not isinstance(data, dict) or "error" in data
            or not isinstance(data.get("items"), list) or len(data["items"]) > PAGE_SIZE):
        raise SourceUnavailable("YouTube API response unavailable/invalid")
    return data


async def video_metadata(fetcher, key, channel, ids, *, deadline=None) -> tuple[Upload, ...]:
    """Omitted/private IDs remain unavailable, not deleted or permission to send."""
    uploads = {}
    for offset in range(0, len(ids), PAGE_SIZE):
        batch = ids[offset:offset + PAGE_SIZE]
        data = await api_get(fetcher, key, "videos", deadline=deadline,
                             part="snippet,status,liveStreamingDetails", id=",".join(batch))
        for item in data["items"]:
            try:
                vid, snippet, status = item["id"], item["snippet"], item["status"]
                if (vid not in batch or vid in uploads or snippet["channelId"] != channel.channel_id
                        or not VIDEO_ID.fullmatch(vid)):
                    raise ValueError
                stamp = published_ts(snippet["publishedAt"])
                title = snippet.get("title", "")
                live = snippet["liveBroadcastContent"]
                if not isinstance(title, str) or live not in ("none", "live", "upcoming"):
                    raise ValueError
                if status.get("privacyStatus") != "public" or status.get("uploadStatus") in ("failed", "rejected", "deleted"):
                    continue
                uploads[vid] = Upload(vid, title, stamp, ready=live != "upcoming")
            except (KeyError, TypeError, ValueError):
                raise SourceUnavailable("YouTube API video identity/metadata invalid") from None
    return tuple(sorted(uploads.values(), key=lambda u: (u.published_ts, u.video_id)))


def pending_ids(known) -> list[str]:
    return [vid for vid, row in sorted((known or {}).items(), key=lambda pair: (pair[1]["published_ts"], pair[0]))
            if row["status"] == "pending"][:MAX_PENDING_CHECKS]


async def fetch_pending(fetcher, key, channel, known, *, deadline=None) -> tuple[Upload, ...]:
    """Established pending IDs can validate even when playlist enumeration fails."""
    return await video_metadata(fetcher, key, channel, pending_ids(known), deadline=deadline)


async def fetch_uploads(fetcher, channel: Channel, key: str, *, known=None, playlist_id=None,
                        deadline=None) -> Discovery:
    """Bounded recent-window discovery with pagination to an established overlap.

    Existing receipts are not reset. Scheduled/upcoming IDs remain pending.
    A missing overlap after three pages is unavailable, never an empty baseline.
    """
    checked = int(time.time())
    try:
        if not key or not key.strip():
            raise SourceUnavailable("YouTube API key not configured")
        if playlist_id is None:
            data = await api_get(fetcher, key, "channels", deadline=deadline,
                                 part="contentDetails", id=channel.channel_id)
            if len(data["items"]) != 1 or data["items"][0].get("id") != channel.channel_id:
                raise SourceUnavailable("YouTube API channel identity invalid")
            playlist_id = data["items"][0].get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
        if not isinstance(playlist_id, str) or not PLAYLIST_ID.fullmatch(playlist_id):
            raise SourceUnavailable("YouTube API uploads playlist invalid")
        ids, listing, tokens = [], {}, set()
        token = None
        for _page in range(1, MAX_PAGES + 1):
            params = {"part": "snippet,contentDetails", "playlistId": playlist_id, "maxResults": PAGE_SIZE}
            if token:
                params["pageToken"] = token
            data = await api_get(fetcher, key, "playlistItems", deadline=deadline, **params)
            for item in data["items"]:
                snippet, details = item.get("snippet", {}), item.get("contentDetails", {})
                vid = details.get("videoId")
                if (snippet.get("channelId") != channel.channel_id or not isinstance(vid, str)
                        or not VIDEO_ID.fullmatch(vid) or snippet.get("resourceId", {}).get("videoId") != vid):
                    raise SourceUnavailable("YouTube API playlist identity invalid")
                if vid not in listing:
                    ids.append(vid)
                    listing[vid] = details.get("videoPublishedAt")
            token = data.get("nextPageToken")
            if known is None or not token or (known and any(vid in known for vid in ids)):
                break
            if not isinstance(token, str) or token in tokens:
                raise SourceUnavailable("YouTube API pagination invalid")
            tokens.add(token)
        if known is not None and token and not any(vid in (known or {}) for vid in ids):
            raise SourceUnavailable("YouTube API catch-up exceeds bounded window")
        validate = []
        for vid in ids:
            if vid in (known or {}):
                continue
            validate.append(vid)
        validate = list(dict.fromkeys(validate + pending_ids(known)))
        uploads = list(await video_metadata(fetcher, key, channel, validate, deadline=deadline))
        # Known non-pending records need no metadata re-query, but remain visible in diagnostics.
        uploads += [Upload(vid, "", known[vid]["published_ts"], ready=False) for vid in ids
                    if vid in (known or {}) and known[vid]["status"] != "pending"]
        if known is None and ids and not uploads:
            raise SourceUnavailable("YouTube API public metadata unavailable for initial baseline")
        uploads = tuple(sorted(uploads, key=lambda u: (u.published_ts, u.video_id)))
        return Discovery(channel, uploads, checked_ts=int(time.time()), playlist_id=playlist_id,
                         pages=_page, observed_count=len(ids))
    except (SourceUnavailable, KeyError, TypeError, ValueError, AttributeError) as exc:
        # Do not reflect raw third-party data or credential-bearing exception strings.
        reason = str(exc) if isinstance(exc, SourceUnavailable) else "YouTube API response invalid"
        return Discovery(channel, None, reason, checked_ts=checked)
