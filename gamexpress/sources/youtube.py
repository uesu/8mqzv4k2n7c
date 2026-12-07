"""Keyless YouTube upload discovery; no extraction, posting, or runtime state writes.

The finite public Atom feed is not a complete channel archive or a stream lifecycle
API. An entry's video ID is the identity, never its timestamp or mutable title.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET

from ..models import SourceUnavailable

MANIFEST = Path(__file__).resolve().parents[2] / "config" / "youtube_channels.json"
CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}\Z")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
KEY = re.compile(r"[a-z][a-z0-9_]{0,47}\Z")
ATOM = "{http://www.w3.org/2005/Atom}"
YT = "{http://www.youtube.com/xml/schemas/2015}"
MAX_FEED_BYTES = 1024 * 1024
MAX_FEED_ENTRIES = 100


@dataclass(frozen=True)
class Channel:
    key: str
    name: str
    channel_id: str

    @property
    def webhook_secret(self) -> str:
        return f"DISCORD_WEBHOOK_YOUTUBE_{self.key.upper()}"

    @property
    def feed_url(self) -> str:
        return f"https://www.youtube.com/feeds/videos.xml?channel_id={self.channel_id}"


@dataclass(frozen=True)
class Upload:
    video_id: str
    title: str
    published_ts: int

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


@dataclass(frozen=True)
class Discovery:
    channel: Channel
    uploads: tuple[Upload, ...] | None
    error: str = ""
    checked_ts: int | None = None
    cache_age: int | None = None
    response_date_ts: int | None = None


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
    """Dedicated secret only: no NEWS, URL, FORCE_WEBHOOK or shared fallback."""
    from ..lifecycle import retired_games

    retired = retired_games()
    return tuple(channel for channel in channels
                 if channel.key not in retired and isinstance(env.get(channel.webhook_secret), str)
                 and env[channel.webhook_secret].strip())


def parse_feed(text: str, channel: Channel) -> tuple[Upload, ...]:
    """Fail closed on wrong-channel/malformed responses, including partial bad feeds."""
    if (len(text.encode("utf-8")) > MAX_FEED_BYTES
            or "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper()):
        raise SourceUnavailable("YouTube feed exceeded limits or contained an XML declaration")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise SourceUnavailable("YouTube returned invalid Atom XML") from exc
    # Live channel feeds use the 22-character channel body (without UC) in
    # yt:channelId/id; other Atom variants include UC. Both must bind exactly to
    # the configured channel, never accept an arbitrary or merely present ID.
    channel_forms = (channel.channel_id, channel.channel_id[2:])
    feed_id = root.findtext(ATOM + "id")
    if (root.tag != ATOM + "feed" or root.findtext(YT + "channelId") not in channel_forms
            or (feed_id is not None and feed_id not in tuple(f"yt:channel:{value}" for value in channel_forms))):
        observed = (root.findtext(YT + "channelId") or "")[:80]
        feed_id = (root.findtext(ATOM + "id") or "")[:100]
        raise SourceUnavailable(f"YouTube feed channel identity did not match (channel={observed!r}, id={feed_id!r})")
    entries = root.findall(ATOM + "entry")
    if len(entries) > MAX_FEED_ENTRIES:
        raise SourceUnavailable("YouTube feed entry limit exceeded")
    uploads: dict[str, Upload] = {}
    for entry in entries:
        video_id = entry.findtext(YT + "videoId") or ""
        if (not VIDEO_ID.fullmatch(video_id)
                or entry.findtext(YT + "channelId") not in channel_forms
                or entry.findtext(ATOM + "id") != f"yt:video:{video_id}"):
            raise SourceUnavailable("YouTube feed entry identity did not match")
        try:
            published = datetime.fromisoformat((entry.findtext(ATOM + "published") or "").replace("Z", "+00:00"))
            if published.tzinfo is None:
                raise ValueError("Missing timezone")
            timestamp = int(published.timestamp())
            if timestamp <= 0:
                raise ValueError("Invalid publication time")
        except (ValueError, OverflowError, OSError) as exc:
            raise SourceUnavailable("YouTube feed entry has invalid publication time") from exc
        upload = Upload(video_id, entry.findtext(ATOM + "title") or "", timestamp)
        if video_id in uploads and uploads[video_id] != upload:
            raise SourceUnavailable("YouTube feed contains conflicting video identities")
        uploads[video_id] = upload
    return tuple(sorted(uploads.values(), key=lambda upload: (upload.published_ts, upload.video_id)))


async def discover(fetcher, env: Mapping[str, str], *, channels: Sequence[Channel] | None = None) -> dict[str, Discovery]:
    """Zero HTTP calls for absent/removed/blank webhooks, even with fallback secrets.

    All-channel pause/failover and delivery/state decisions belong to the runner.
    One bounded feed request per selected channel; failures cannot become empty baselines.
    """
    if not any(key.startswith("DISCORD_WEBHOOK_YOUTUBE_") and isinstance(value, str) and value.strip()
               for key, value in env.items()):
        return {}
    channels = load_channels() if channels is None else channels
    results = {}
    for channel in configured_channels(channels, env):
        results[channel.key] = await fetch_feed(fetcher, channel)
    return results


async def fetch_feed(fetcher, channel: Channel) -> Discovery:
    """One bounded revalidation request; cache hints are observations, not freshness proof."""
    headers: dict[str, str] = {}
    text = await fetcher.get_text(channel.feed_url, source=f"youtube:{channel.key}", retries=0,
                                  headers={"Accept": "application/atom+xml", "Cache-Control": "no-cache",
                                           "Pragma": "no-cache"}, allow_redirects=False, timeout=8,
                                  response_headers=headers)
    age = headers.get("Age", "")
    cache_age = int(age) if re.fullmatch(r"[0-9]{1,10}", age) else None
    response_date_ts = None
    try:
        date = parsedate_to_datetime(headers.get("Date", ""))
        if date.tzinfo is not None:
            response_date_ts = int(date.timestamp())
    except (ValueError, TypeError, OverflowError):
        pass
    observations = {"checked_ts": int(time.time()), "cache_age": cache_age, "response_date_ts": response_date_ts}
    if text is None:
        return Discovery(channel, None, "YouTube feed unavailable", **observations)
    try:
        return Discovery(channel, parse_feed(text, channel), **observations)
    except SourceUnavailable as exc:
        return Discovery(channel, None, str(exc), **observations)


def canonical_video_url(value: str) -> str:
    """Heal known watch/share/Shorts/live URL shapes to HTTPS without tracking.

    This changes URL syntax only. It cannot warm or invalidate Discord's cache.
    Arbitrary hosts, credentials, ports and ambiguous video IDs fail before HTTP.
    """
    if not isinstance(value, str):
        raise ValueError("Invalid YouTube video URL")
    value = value.strip()
    if VIDEO_ID.fullmatch(value):
        return f"https://www.youtube.com/watch?v={value}"
    try:
        parts = urlsplit(value)
        if (parts.scheme not in ("https", "http") or parts.username or parts.password
                or parts.port is not None or not parts.hostname):
            raise ValueError("Invalid YouTube video URL")
        host = parts.hostname.lower()
        path = parts.path.strip("/").split("/")
        video_id = ""
        if host in ("youtu.be", "www.youtu.be") and len(path) == 1:
            video_id = path[0]
        elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
            if path == ["watch"]:
                ids = parse_qs(parts.query).get("v", [])
                video_id = ids[0] if len(ids) == 1 else ""
            elif len(path) == 2 and path[0] in ("shorts", "live", "embed"):
                video_id = path[1]
        elif host in ("youtube-nocookie.com", "www.youtube-nocookie.com") and len(path) == 2 and path[0] == "embed":
            video_id = path[1]
        if not VIDEO_ID.fullmatch(video_id):
            raise ValueError("Invalid YouTube video ID")
        return f"https://www.youtube.com/watch?v={video_id}"
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid YouTube video URL") from exc


class _Iframe(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.sources: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "iframe":
            self.sources.extend(value for key, value in attrs if key == "src" and value)


@dataclass(frozen=True)
class PreviewCheck:
    url: str
    status: str  # metadata_ready | metadata_unavailable; NEVER Discord-playback proof
    attempts: int
    title: str = ""
    author: str = ""
    reason: str = ""


def _valid_oembed(data, expected_url: str) -> bool:
    if (not isinstance(data, dict) or data.get("type") != "video"
            or data.get("provider_name") != "YouTube"
            or not isinstance(data.get("html"), str) or len(data["html"]) > 16384):
        return False
    parser = _Iframe()
    try:
        parser.feed(data["html"])
        parser.close()
        return len(parser.sources) == 1 and canonical_video_url(parser.sources[0]) == expected_url
    except (AssertionError, ValueError):
        # HTMLParser raises AssertionError for malformed marked declarations.
        # Third-party HTML must stay a retryable metadata miss, not abort the run.
        return False


async def check_preview(fetcher, value: str) -> PreviewCheck:
    """Canonicalize, then retry cold/unavailable YouTube oEmbed once, not a POST.

    The result describes YouTube metadata only, not Discord's native embed/cache.
    No cache-busting URL, external proxy, cookies, thumbnail or media download.
    """
    url = canonical_video_url(value)
    source = "youtube:oembed:" + parse_qs(urlsplit(url).query)["v"][0]
    reason = ""
    for attempt in (1, 2):
        data = await fetcher.get_json(
            "https://www.youtube.com/oembed", source=source,
            params={"url": url, "format": "json"}, retries=0, timeout=8, allow_redirects=False,
        )
        if _valid_oembed(data, url):
            # Upcoming streams can omit the optional top-level title while
            # returning a valid same-video iframe. Notification text needs no title.
            return PreviewCheck(url, "metadata_ready", attempt, data.get("title") if isinstance(data.get("title"), str) else "",
                                data.get("author_name") if isinstance(data.get("author_name"), str) else "")
        health = getattr(fetcher, "health", {}).get(source)
        reason = (getattr(health, "last_error", "") or "request_unavailable") if data is None else "invalid_oembed_metadata"
        if attempt == 1:
            await asyncio.sleep(1)
    return PreviewCheck(url, "metadata_unavailable", 2, reason=reason)


@dataclass(frozen=True)
class PreparedNotification:
    preview: PreviewCheck
    payload: dict | None


async def prepare_notification(fetcher, env: Mapping[str, str], channel: Channel,
                               upload: Upload) -> PreparedNotification | None:
    """No route -> zero requests. Metadata cold -> defer, never call it deleted.

    Delivery orchestration persists pending IDs, respects the global pause and handles
    delivery ambiguity. This helper does not send or advance any ledger.
    """
    if not configured_channels((channel,), env):
        return None
    preview = await check_preview(fetcher, upload.url)
    payload = None
    if preview.status == "metadata_ready":
        payload = {"content": f"New upload from {channel.name}! {preview.url}", "allowed_mentions": {"parse": []}}
    return PreparedNotification(preview, payload)
