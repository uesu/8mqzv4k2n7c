"""Tiny resilient HTTP layer: timeouts, retries with backoff, per-source health log."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field

import aiohttp

log = logging.getLogger("gamexpress.http")

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
# No version in the User-Agent, on purpose. It used to include the old "/1.1" suffix — a
# hand-maintained number that stopped being maintained the day `__version__` was retired in
# favour of build_id() (see __init__.py), so it sat frozen, announcing something to every site
# the monitor touches that had not been true for a long time. A bare product token is valid
# (RFC 9110: the "/version" part is optional) and can never go stale. The contact URL is the
# half that actually matters to anyone reading a log. Same string in sources/codes.py and
# sources/twitter.py.
BOT_UA = "Game-Express (+https://github.com/uesu/Game-Express)"


def _user_agent_for(url: str) -> str:
    """User-Agent for a Fetcher request.

    Discord's API rejects browser-impersonating user agents outright (HTTP 403,
    Discord error code 40333 — live probe 2026-12-30 from Actions: the Chrome
    ``BROWSER_UA`` below got 403 on every call while an honest client UA got
    200). That silently broke every Fetcher-based Discord API reader (media
    vault refresh/discovery, Reddit intake history). Discord API hosts
    therefore declare ``BOT_UA``; everywhere else the browser UA stays, as
    feed hosts expect it. A caller-supplied User-Agent still wins.
    """
    from urllib.parse import urlsplit

    host = (urlsplit(url).hostname or "").lower()
    if host in ("discord.com", "discordapp.com") or host.endswith((".discord.com", ".discordapp.com")):
        return BOT_UA
    return BROWSER_UA
MAX_PARALLEL = 12          # polite global cap on simultaneous requests (all games fetch in parallel)
MAX_BYTES = 8 * 1024 * 1024
"""Hard cap on one response body (8 MiB).

Almost everything this monitor reads belongs to a third party nobody here controls: community
nitter and Redlib mirrors, rich-embed proxies, wikis, and code APIs. A hostile or broken host
can answer with an endless stream, and `resp.text()` would buffer all of it until the runner
runs out of memory or the job hits its timeout. Reading a bounded number of bytes turns that
into one ordinary source failure instead. The largest real body seen in production is ~1.3 MB.
"""
NTE_REVIEWED_VIDEO = "https://peebify.net/launcher/wallpaper/neverness-to-everness/wallpaper-custom.mp4?v=eb075979"
NTE_REVIEWED_VIDEO_SHA256 = "eb07597926ca3dc1f49da3926e4b66df337febde5690728d77fce837f9db955f"
NTE_REVIEWED_VIDEO_LIMIT = 48 * 1024 * 1024

CHUNK_BYTES = 64 * 1024
"""Read size per iteration while streaming a body (see get_text)."""


@dataclass
class SourceHealth:
    ok: int = 0
    fail: int = 0
    last_error: str = ""


def http_date_ts(value: str) -> int | None:
    """RFC 7231 `Last-Modified` -> unix ts; None for an absent or malformed header."""
    if not value or not value.strip():
        return None
    try:
        from email.utils import parsedate_to_datetime

        parsed = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        from datetime import timezone

        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


# Round GX-relay-diag (News-Express round 116 / PR #146): a `429` answers with the only
# rate-limit evidence the source offers. It belongs in the failure line so the step summary can
# name it — diagnostic only. Nothing retries differently, waits longer or bypasses the limit
# because of these values; `get_text()`'s retry policy below is unchanged.
_RATE_LIMIT_HEADERS = ("Retry-After", "X-RateLimit-Scope", "X-RateLimit-Global",
                       "X-RateLimit-Remaining", "X-RateLimit-Bucket")


def rate_limit_note(headers) -> str:
    """` (retry-after=5, x-ratelimit-scope=user, …)` from a 429's headers, `""` when none."""
    parts = []
    for name in _RATE_LIMIT_HEADERS:
        value = str((headers.get(name) if headers is not None else "") or "").strip()
        if value:
            parts.append(f"{name.lower()}={value}")
    return f" ({', '.join(parts)})" if parts else ""


@dataclass
class Fetcher:
    session: aiohttp.ClientSession
    timeout: int = 20
    health: dict[str, SourceHealth] = field(default_factory=dict)
    parallel: int = MAX_PARALLEL
    _sem: asyncio.Semaphore | None = field(default=None, repr=False)
    # `Last-Modified` (unix ts) of media URLs seen by `verify_media`, keyed by the URL asked for.
    # Undated CDN paths (Kuro `clientUpload/<slug>.mp4`) get their upload date from here.
    media_dates: dict[str, int] = field(default_factory=dict, repr=False)
    # Most recent bounded signature result from each real media preflight.
    media_prefixes: dict[str, tuple[bytes, str]] = field(default_factory=dict, repr=False)

    def _gate(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.parallel)
        return self._sem

    def _mark(self, source: str, ok: bool, err: str = "") -> None:
        h = self.health.setdefault(source, SourceHealth())
        if ok:
            h.ok += 1
        else:
            h.fail += 1
            h.last_error = err[:200]

    async def get_text(self, url: str, *, source: str, headers: dict | None = None,
                       params: dict | None = None, retries: int = 2,
                       ok_statuses: tuple[int, ...] = (200,), timeout: float | None = None,
                       allow_redirects: bool = True,
                       response_headers: dict[str, str] | None = None) -> str | None:
        # Opt-in public cache diagnostics only; never capture cookies/authentication.
        if response_headers is not None:
            response_headers.clear()
        hdrs = {"User-Agent": _user_agent_for(url), "Accept": "*/*"}
        if headers:
            hdrs.update(headers)
        delay = 1.5
        last = ""
        for attempt in range(retries + 1):
            try:
                redirect_options = {} if allow_redirects else {"allow_redirects": False}
                async with self._gate(), self.session.get(url, headers=hdrs, params=params,
                                            timeout=aiohttp.ClientTimeout(total=timeout or self.timeout),
                                            **redirect_options) as r:
                    if r.status in ok_statuses:
                        if response_headers is not None:
                            response_headers.update({name: str(value)[:128] for name in ("Age", "Date")
                                                     if (value := getattr(r, "headers", {}).get(name)) is not None})
                        # read in chunks, NOT `content.read(MAX_BYTES + 1)`: aiohttp's read(n)
                        # returns whatever is buffered RIGHT NOW (up to n), so a body that
                        # arrives in several TCP reads came back truncated — a valid feed then
                        # failed as "invalid JSON" / "0 entries". Loop until EOF or the cap.
                        raw = bytearray()
                        oversize = False
                        async for part in r.content.iter_chunked(CHUNK_BYTES):
                            raw += part
                            if len(raw) > MAX_BYTES:
                                oversize = True
                                break
                        if oversize:
                            last = f"response larger than {MAX_BYTES // (1024 * 1024)} MiB"
                            break   # a source this broken will not fix itself on a retry
                        body = bytes(raw).decode(r.charset or "utf-8", errors="replace")
                        self._mark(source, True)
                        return body
                    last = f"HTTP {r.status}"
                    if r.status == 429:
                        last += rate_limit_note(r.headers)  # diagnostics, never a retry hint
                    if r.status in (400, 401, 403, 404, 410):
                        break  # permanent for this run — don't hammer
            except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeDecodeError) as e:
                last = re.sub(r"\?[^\s)'\"]+", "", f"{type(e).__name__}: {e}")
            if attempt < retries:
                await asyncio.sleep(delay)
                delay *= 2
        log.info("[%s] %s -> %s", source, url.split("?")[0], last)
        self._mark(source, False, last)
        return None

    async def get_bytes(self, url: str, *, source: str, max_bytes: int = MAX_BYTES,
                        headers: dict | None = None, retries: int = 1,
                        timeout: float | None = None, host_re: str | None = None) -> bytes | None:
        """Bounded binary read for manifest/ZIP artifacts (text path cannot serve these).

        Optional `host_re` pins the URL host before any request; `max_bytes` is a
        hard streaming cap — an oversize body fails instead of buffering.
        """
        from urllib.parse import urlsplit

        if host_re and not re.fullmatch(host_re, urlsplit(url).hostname or ""):
            self._mark(source, False, "host not allowlisted")
            return None
        if not (0 < max_bytes <= 64 * 1024 * 1024):
            self._mark(source, False, "invalid max_bytes")
            return None
        hdrs = {"User-Agent": _user_agent_for(url), "Accept": "*/*"}
        if headers:
            hdrs.update(headers)
        delay = 1.5
        last = ""
        for attempt in range(retries + 1):
            try:
                async with self._gate(), self.session.get(
                        url, headers=hdrs, allow_redirects=True,
                        timeout=aiohttp.ClientTimeout(total=timeout or self.timeout)) as r:
                    if r.status == 200:
                        raw = bytearray()
                        oversize = False
                        async for part in r.content.iter_chunked(CHUNK_BYTES):
                            raw += part
                            if len(raw) > max_bytes:
                                oversize = True
                                break
                        if oversize:
                            last = f"response larger than {max_bytes // (1024 * 1024)} MiB"
                            break
                        self._mark(source, True)
                        return bytes(raw)
                    last = f"HTTP {r.status}"
                    if r.status in (400, 401, 403, 404, 410):
                        break
            except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeDecodeError) as e:
                last = re.sub(r"\?[^\s)'\"]+", "", f"{type(e).__name__}: {e}")
            if attempt < retries:
                await asyncio.sleep(delay)
                delay *= 2
        log.info("[%s] %s -> %s", source, url.split("?")[0], last)
        self._mark(source, False, last)
        return None

    async def get_json(self, url: str, *, source: str, headers: dict | None = None,
                       params: dict | None = None, retries: int = 2, timeout: float | None = None,
                       allow_redirects: bool = True):
        redirect_options = {} if allow_redirects else {"allow_redirects": False}
        body = await self.get_text(url, source=source, headers=headers, params=params, retries=retries,
                                   timeout=timeout, **redirect_options)
        if body is None:
            return None
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            # some mirrors prepend comments/BOMs
            start = min([i for i in (body.find("{"), body.find("[")) if i >= 0], default=-1)
            if start > 0:
                try:
                    return json.loads(body[start:])
                except json.JSONDecodeError:
                    pass
            self._mark(source, False, "invalid JSON")
            log.info("[%s] invalid JSON from %s", source, url.split("?")[0])
            return None

    async def post_json_readonly(self, url: str, *, source: str, payload: dict,
                                 timeout: float = 15, max_bytes: int = 1024 * 1024):
        """One bounded, non-redirecting JSON metadata query; caller supplies a fixed endpoint.

        This is for read-only APIs that use POST as a query, not Discord or state writes.
        Unlike get_json it deliberately does not retry an ambiguous response.
        """
        try:
            async with self._gate(), self.session.post(
                    url, json=payload, headers={"User-Agent": _user_agent_for(url)}, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=timeout)) as response:
                if response.status != 200:
                    self._mark(source, False, f"HTTP {response.status}")
                    return None
                raw = bytearray()
                async for chunk in response.content.iter_chunked(CHUNK_BYTES):
                    raw.extend(chunk)
                    if len(raw) > max_bytes:
                        self._mark(source, False, "response too large")
                        return None
                try:
                    value = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    self._mark(source, False, "invalid JSON")
                    return None
                self._mark(source, True)
                return value
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError) as exc:
            self._mark(source, False, type(exc).__name__)
            return None

    async def verify_reviewed_nte_video(self, url: str) -> bool:
        """Hash the one user-confirmed NTE 1.5 MP4, without saving or following redirects.

        The direct URL can change after this check and before Discord fetches it; the
        digest establishes only the bytes received now, not immutable hosting.
        """
        if url != NTE_REVIEWED_VIDEO:
            return False
        return await self._verify_nte_video_digest(url, NTE_REVIEWED_VIDEO_SHA256, "nte-reviewed-media")

    async def verify_nte_feed_video(self, url: str, digest: str) -> bool:
        """Verify the full feed-advertised bytes; this does not establish their version or phase."""
        from .sources.nte_launcher import valid_video

        if not valid_video(url, digest):
            return False
        return await self._verify_nte_video_digest(url, digest, "nte-feed-media")

    async def verify_endfield_feed_video(self, url: str, digest: str) -> bool:
        """Hash the entire constrained third-party Endfield video, without asserting identity."""
        from .sources.endfield_launcher_mirror import valid_video

        if not valid_video(url, digest):
            return False
        return await self._verify_nte_video_digest(url, digest, "endfield-feed-media")

    async def verify_nte_feed_image(self, url: str, expected: str) -> bool:
        """Hash a bounded Peebify still in full; the feed supplies no version identity."""
        from .sources.nte_launcher import valid_image

        if not valid_image(url, expected):
            return False
        return await self._verify_wallpaper_image(url, expected, "nte-feed-image")

    async def verify_vault_video(self, url: str, expected: str) -> bool:
        """Hash a vault-hosted MP4 in full; the ledger SHA-256 is the identity."""
        from .sources.nte_official import valid_vault_url

        if not valid_vault_url(url, expected):
            return False
        return await self._verify_nte_video_digest(url, expected, "vault-video")

    async def verify_vault_image(self, url: str, expected: str) -> bool:
        """Hash a vault-hosted still in full against its ledger SHA-256."""
        from .sources.nte_official import valid_vault_url

        if not valid_vault_url(url, expected):
            return False
        return await self._verify_wallpaper_image(url, expected, "vault-image")

    async def verify_silver_launch_image(self, url: str, expected: str) -> bool:
        """Verify only the reviewed Silver launch still, never arbitrary mirror media."""
        from .sources.silver_launcher import valid_reviewed_image

        if not valid_reviewed_image(url, expected):
            return False
        return await self._verify_wallpaper_image(url, expected, "silver-reviewed-image")

    async def _verify_wallpaper_image(self, url: str, expected: str, source: str) -> bool:
        """Shared bounded full-byte verification after a caller's exact URL policy."""
        try:
            async with self._gate(), self.session.get(
                    url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=30),
                    headers={"User-Agent": BROWSER_UA, "Referer": "https://peebify.net/",
                             "Accept-Encoding": "identity"}) as response:
                mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
                declared = response.headers.get("Content-Length")
                if (response.status != 200 or mime not in ("image/webp", "image/png", "image/jpeg", "application/octet-stream")
                        or encoding not in ("", "identity")
                        or (declared and (not declared.isdecimal() or int(declared) > MAX_BYTES))):
                    self._mark(source, False, "unexpected response or headers")
                    return False
                digest, prefix, count = hashlib.sha256(), bytearray(), 0
                async for chunk in response.content.iter_chunked(CHUNK_BYTES):
                    count += len(chunk)
                    if count > MAX_BYTES:
                        self._mark(source, False, "response too large")
                        return False
                    if len(prefix) < 12:
                        prefix.extend(chunk[:12 - len(prefix)])
                    digest.update(chunk)
                path = url.split("?", 1)[0]
                webp = path.endswith(".webp") and prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP"
                png = path.endswith(".png") and prefix.startswith(b"\x89PNG\r\n\x1a\n")
                jpeg = path.endswith((".jpg", ".jpeg")) and prefix.startswith(b"\xff\xd8\xff")
                good = (count >= 12 and (not declared or count == int(declared)) and (webp or png or jpeg)
                        and digest.hexdigest() == expected)
                self._mark(source, good, "" if good else "invalid format, length or digest")
                return good
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError) as exc:
            self._mark(source, False, type(exc).__name__)
            return False

    async def _verify_nte_video_digest(self, url: str, expected: str, source: str) -> bool:
        try:
            async with self._gate(), self.session.get(
                    url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=45),
                    headers={"User-Agent": BROWSER_UA, "Referer": "https://peebify.net/",
                             "Accept-Encoding": "identity"}) as response:
                if response.status != 200:
                    self._mark(source, False, f"HTTP {response.status}")
                    return False
                mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
                declared = response.headers.get("Content-Length")
                if (mime not in ("video/mp4", "application/octet-stream") or encoding not in ("", "identity")
                        or (declared and (not declared.isdecimal() or int(declared) > NTE_REVIEWED_VIDEO_LIMIT))):
                    self._mark(source, False, "unexpected headers")
                    return False
                digest = hashlib.sha256()
                prefix = bytearray()
                count = 0
                async for chunk in response.content.iter_chunked(CHUNK_BYTES):
                    count += len(chunk)
                    if count > NTE_REVIEWED_VIDEO_LIMIT:
                        self._mark(source, False, "response too large")
                        return False
                    if len(prefix) < 12:
                        prefix.extend(chunk[:12 - len(prefix)])
                    digest.update(chunk)
                good = (count >= 12 and (not declared or count == int(declared)) and prefix[4:8] == b"ftyp"
                        and prefix[8:12] not in (b"avif", b"avis", b"heic", b"heix", b"mif1", b"msf1")
                        and digest.hexdigest() == expected)
                self._mark(source, good, "" if good else "invalid format, length or digest")
                return good
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError) as exc:
            self._mark(source, False, type(exc).__name__)
            return False

    async def _news_media_prefix(self, url: str, *, dimensions: bool = False):
        """Allowlisted HTTPS GET, <=4 hops, <=256 KiB, bounded by the caller.

        Stop as soon as dimensions are known; do not decode or transform images.
        Unknown/unsupported formats are not evidence for grouping.
        """
        import re
        from urllib.parse import urljoin, urlsplit

        from .media import image_dimensions

        hosts = ("hoyolab.com", "hoyoverse.com", "hoyocdn.com", "mihoyo.com",
                 "mihoyocdn.com", "kurogame.com", "kurogames.com", "aki-game.net",
                 "aki-game.com", "easebar.com", "anantagame.com", "netease.com", "nami-game.com", "nami-game.net",
                 "163.com", "ytimg.com", "twimg.com", "redd.it", "redditmedia.com",
                 "vxreddit.com", "embedez.com", "deltandy.me")
        # Only the observed official candidate image hosts, not their entire
        # parent namespaces. Every redirect still passes this same policy.
        exact_hosts = ("web-static.hg-cdn.com", "gl-utils-public.hg-cdn.com",
                       "ntevmg.perfectworld.com", "s.elementagames.com",
                       # the NTE launcher feed host: the feed's own sha-validated
                       # static KV image is the tier-1 clip's poster pair and a
                       # candidate card gallery (2026-12-04 delivery review)
                       "peebify.net")
        asked = url
        try:
            for _ in range(4):
                parts = urlsplit(url)
                host = (parts.hostname or "").lower()
                if (parts.scheme != "https" or parts.username or parts.password
                        or parts.port not in (None, 443)
                        or not (host in exact_hosts or any(host == h or host.endswith("." + h) for h in hosts))):
                    log.warning("news media rejected: host=%s reason=URL policy", host)
                    return None
                async with self._gate(), self.session.get(
                        url, headers={"User-Agent": BROWSER_UA}, allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=8)) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.headers.get("Location")
                        if not location:
                            return None
                        url = urljoin(url, location)
                        continue
                    if response.status == 206:
                        # Some CDNs return partial media even for an ordinary GET.
                        # Only a declared prefix from offset zero can be sniffed.
                        content_range = response.headers.get("Content-Range", "")
                        match = re.fullmatch(r"bytes 0-(\d+)/(\d+|\*)", content_range.strip())
                        if (not match or (match[2] != "*" and int(match[2]) <= int(match[1]))):
                            log.warning("news media rejected: host=%s status=206 reason=non-prefix/invalid range", host)
                            return None
                    elif response.status != 200:
                        log.warning("news media rejected: host=%s status=%s", host, response.status)
                        return None
                    modified = http_date_ts(response.headers.get("Last-Modified", ""))
                    if modified:
                        self.media_dates[asked] = modified
                    cap = 256 * 1024 if dimensions else 64
                    prefix = bytearray()
                    async for chunk in response.content.iter_chunked(2048 if dimensions else 64):
                        prefix += chunk[:cap - len(prefix)]
                        if len(prefix) >= cap or (dimensions and image_dimensions(prefix)):
                            break
                    mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                    # HoYoLAB CDN can label real GIFs as bare "gif" (#205,
                    # HSR 47141115). Normalize only this observed alias, and
                    # only with GIF magic; never trust an extension/header alone.
                    # Shared here so availability and dimensions agree.
                    if mime == "gif" and prefix.startswith((b"GIF87a", b"GIF89a")):
                        mime = "image/gif"
                    return bytes(prefix), mime
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.warning("news media rejected: reason=%s", type(exc).__name__)
        return None

    async def verify_media(self, url: str) -> bool:
        """Bounded GET/status/signature preflight; never a Discord decode guarantee."""
        result = await self._news_media_prefix(url)
        if result:
            self.media_prefixes[url] = result
            raw, mime = result
            image = (raw.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a"))
                     or (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"))
            video = raw[4:8] == b"ftyp" or raw.startswith(b"\x1aE\xdf\xa3")
            # Binary MIME is used by some object-storage CDNs. Still require
            # recognized bytes: octet-stream alone is never proof of media.
            binary = mime.strip() == "application/octet-stream"
            if (image and (mime.startswith("image/") or binary)) or (
                    video and (mime.startswith(("video/", "image/avif")) or binary)):
                self._mark("news-media", True)
                return True
            from urllib.parse import urlsplit

            log.warning("news media rejected: host=%s mime=%s prefix=%s reason=signature/MIME",
                        urlsplit(url).hostname, mime, raw[:12].hex())
        self._mark("news-media", False, "media GET/status/signature validation failed")
        return False

    async def media_dimensions(self, url: str) -> tuple[int, int] | None:
        """Optional measurement: <=8s total including redirects; failures are unknown."""
        from .media import image_dimensions

        try:
            result = await asyncio.wait_for(self._news_media_prefix(url, dimensions=True), timeout=8)
            if result and result[1].startswith("image/"):
                return image_dimensions(result[0])
        except asyncio.TimeoutError:
            pass
        return None

    def summary(self) -> str:
        parts = []
        for name, h in sorted(self.health.items()):
            parts.append(f"{name}: {h.ok} ok / {h.fail} fail" + (f" ({h.last_error})" if h.fail and not h.ok else ""))
        return "; ".join(parts) if parts else "no requests"


class Probe:
    """Wraps the shared Fetcher for ONE game so 'did any of this game's sources answer?'
    stays correct while every game is gathered concurrently."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.ok = 0

    async def get_text(self, *a, **k):
        r = await self.inner.get_text(*a, **k)
        if r is not None:
            self.ok += 1
        return r

    async def get_json(self, *a, **k):
        r = await self.inner.get_json(*a, **k)
        if r is not None:
            self.ok += 1
        return r

    def __getattr__(self, name):          # health / summary / session … pass through
        return getattr(self.inner, name)
