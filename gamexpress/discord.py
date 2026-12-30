"""Discord webhook client for Components V2 payloads.

POST  /webhooks/{id}/{token}?wait=true&with_components=true      -> message (id kept for edits)
PATCH /webhooks/{id}/{token}/messages/{mid}?with_components=true -> in-place card update
`with_components=true` is REQUIRED for non-application webhooks to send (non-interactive)
components — link buttons are non-interactive, so channel webhooks work.
A ?thread_id=… already present in the webhook URL (forum / thread channels) is preserved.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit

import aiohttp

from .cards import validate_payload

log = logging.getLogger("gamexpress.discord")

WEBHOOK_RE = re.compile(r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api(?:/v\d+)?/webhooks/(\d+)/([\w-]+)")
WEBHOOK_SPACING = 1.2   # local conservative spacing, not a published Discord quota


@dataclass
class SendResult:
    ok: bool
    status: int
    message_id: str | None = None
    error: str = ""
    ambiguous: bool = False
    # The message Discord returned (`?wait=true` POST / PATCH body), when it was JSON. Read by
    # the media heal only; never persisted.
    message: dict | None = field(default=None, repr=False, compare=False)


def webhook_fingerprint(url: str) -> str:
    """Short, non-reversible id of a webhook (stored in state instead of the secret URL)."""
    m = WEBHOOK_RE.match(url or "")
    return hashlib.sha256((m.group(1) if m else url or "").encode()).hexdigest()[:12]


def _positive(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _non_positive(value: object) -> bool:
    """Only a returned number <= 0 is evidence; None/missing is unknown."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value <= 0


def unresolved_media_urls(message: object) -> list[str]:
    """Media tiles that Discord returned with an attempted-but-cold proxy.

    Walk every Components V2 container (gallery items and section thumbnails). A tile is
    *unresolved* when Discord already minted a ``proxy_url`` for it but returned neither both
    positive dimensions nor an ``image/`` / ``video/`` content type (the WW 3.8 "Update Content"
    card, Monitor #4909: three of four Kuro strips came back ``1080 x N image/png``, the fourth with
    only ``url`` + ``proxy_url`` and rendered as "Image not found"), or when it reports an explicit
    ``0 x 0``. Missing metadata WITHOUT a proxy attempt is unknown, not evidence, and an
    ``attachment://`` tile is never inspected. Duplicates collapse; order is first appearance.
    """
    if not isinstance(message, dict):
        return []
    found: list[str] = []

    def inspect(media: object) -> None:
        if not isinstance(media, dict):
            return
        url = media.get("url")
        if not isinstance(url, str) or not url or url.startswith("attachment://"):
            return
        content_type = str(media.get("content_type") or "").strip().lower()
        width, height = media.get("width"), media.get("height")
        explicit_zero = _non_positive(width) or _non_positive(height)
        cold_proxy = bool(media.get("proxy_url")) and not (
            _positive(width) and _positive(height)
            and content_type.startswith(("image/", "video/"))
        )
        if (explicit_zero or cold_proxy) and url not in found:
            found.append(url)

    def walk(node: object) -> None:
        if isinstance(node, list):
            for child in node:
                walk(child)
            return
        if not isinstance(node, dict):
            return
        for item in node.get("items") or []:
            if isinstance(item, dict):
                inspect(item.get("media"))
        inspect(node.get("media"))
        walk(node.get("components") or [])
        walk(node.get("accessory"))

    walk(message.get("components") or [])
    return found


def payload_media_urls(payload: object) -> set[str]:
    """Every media URL an outgoing card carries (galleries + section thumbnails)."""
    urls: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, list):
            for child in node:
                walk(child)
            return
        if not isinstance(node, dict):
            return
        for item in node.get("items") or []:
            if isinstance(item, dict) and isinstance(item.get("media"), dict):
                url = item["media"].get("url")
                if isinstance(url, str) and url:
                    urls.add(url)
        media = node.get("media")
        if isinstance(media, dict) and isinstance(media.get("url"), str) and media["url"]:
            urls.add(media["url"])
        walk(node.get("components") or [])
        walk(node.get("accessory"))

    walk((payload or {}).get("components") if isinstance(payload, dict) else None)
    return urls


def media_tiles(message: object) -> list[dict]:
    """Every media dict a Components V2 message carries, deduped by URL, in first-appearance
    order — the complete tile set a whole-media heal pass validates."""
    if not isinstance(message, dict):
        return []
    tiles: list[dict] = []
    seen: set[str] = set()

    def visit(media: object) -> None:
        if not isinstance(media, dict):
            return
        url = media.get("url")
        if not isinstance(url, str) or not url or url in seen:
            return
        seen.add(url)
        tiles.append(media)

    def walk(node: object) -> None:
        if isinstance(node, list):
            for child in node:
                walk(child)
            return
        if not isinstance(node, dict):
            return
        for item in node.get("items") or []:
            if isinstance(item, dict):
                visit(item.get("media"))
        visit(node.get("media"))
        walk(node.get("components") or [])
        walk(node.get("accessory"))

    walk(message.get("components") or [])
    return tiles


def _response_ctype(response: object) -> str:
    return str((getattr(response, "headers", None) or {}).get("Content-Type") or "").lower()


def _probe_verdict(status: int, ctype: str) -> bool | None:
    """True = serving media bytes, False = definitely broken, None = unknown."""
    if 200 <= status < 300:
        if not ctype:
            return None                    # a 200 without a type proves nothing
        return ctype.startswith(("image/", "video/", "application/octet-stream"))
    if status in (400, 403, 404, 410, 451) or 500 <= status < 600:
        return False                       # the proxy/origin refuses or lost the object
    return None                            # 429 and friends: no evidence either way


def _split(url: str) -> tuple[str, dict]:
    parts = urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}{parts.path}".rstrip("/")
    params = dict(parse_qsl(parts.query))
    keep = {k: v for k, v in params.items() if k == "thread_id"}
    return base, keep


def _redact_webhook(value: object) -> str:
    """Redact `/webhooks/<id>/<token>` path secrets in logs and persisted error strings."""
    return re.sub(r"/webhooks/[^/\s?#]+/[^\s/?#)'\"]+", "/webhooks/…", str(value))


def _discord_error_detail(body: object) -> str:
    """Redacted `` (code 10015: Unknown Webhook)`` suffix for a Discord error body.

    Discord error JSON is ``{"code": int, "message": str, ...}``; anything else
    (HTML error pages, truncated or non-JSON bodies) yields "". The message is
    webhook-redacted, control-character-collapsed and length-capped, so an
    unexpected body can never leak a credential or flood the log. The code is
    what separates "Unknown Webhook" (10015: wrong/rotated webhook credential)
    from "Unknown Message" (10008: the message itself is gone).
    """
    try:
        parsed = json.loads(body) if isinstance(body, (str, bytes)) else None
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    code = parsed.get("code")
    message = parsed.get("message")
    if type(code) is not int or not isinstance(message, str) or not message:
        return ""
    cleaned = _redact_webhook(message)
    cleaned = " ".join("".join(ch if ch >= " " else " " for ch in cleaned).split())
    if not cleaned:
        return ""
    return f" (code {code}: {cleaned[:80]})"


def _is_non_retryable_pre_send_error(exc: BaseException) -> bool:
    """True when URL validation fails locally before opening any network connection."""
    return isinstance(exc, (aiohttp.InvalidURL, aiohttp.NonHttpUrlClientError)) and not isinstance(
        exc, aiohttp.RedirectClientError
    )


def _is_definite_pre_send_error(exc: BaseException) -> bool:
    """True only when failure occurred strictly during connection/TLS/tunnel setup before
    any HTTP request bytes could reach the target origin."""
    return isinstance(
        exc,
        (
            aiohttp.ClientConnectorError,
            aiohttp.ConnectionTimeoutError,
            aiohttp.ServerFingerprintMismatch,
            aiohttp.ClientHttpProxyError,
        ),
    )


MENTION_PARSE = ("roles", "users", "everyone")


def _edit_allowed_mentions(source: object) -> dict:
    """The mention permissions the card was POSTED with, re-sanitised for a PATCH.

    Editing never notifies — Discord decides that from the request type, not from
    `allowed_mentions` — so the only thing this field changes on a PATCH is whether a mention
    still RENDERS. Blanking it to `{"parse": []}` demoted the card's `<@&…>` to plain text on its
    first edit and silently dropped the role-colour highlight it had carried since it was posted.
    Seen live on WuWa 3.8, 2026-10-30: posted 11:00, edited 15:25 to add the Watch button, and the
    orange highlight was gone while the mention text stayed.

    Deliberately not "allow everything": `parse` is filtered to the three documented keys and only
    ids the card itself declared are carried, so a scraped `@everyone`, `@here` or `@username`
    inside a title can never become a live mention by way of an edit.
    """
    am = source if isinstance(source, dict) else {}
    out: dict = {"parse": [p for p in (am.get("parse") or []) if p in MENTION_PARSE]}
    for key in ("roles", "users"):
        raw = am.get(key)
        ids = [str(i) for i in (raw if isinstance(raw, (list, tuple)) else [])
               if str(i).strip().isdigit()]
        if ids:
            out[key] = ids[:100]
    return out


class WebhookClient:
    def __init__(self, session: aiohttp.ClientSession, dry_run: bool = False) -> None:
        self.session = session
        self.dry_run = dry_run
        self.sent: list[dict] = []   # dry-run / audit log
        self._next_slot = 0.0        # monotonic time the next request is allowed to go out
        self.strict_posts = False  # shared-state runs retain a durable hold on uncertainty
        self.unconfirmed_post = False

    async def _pace(self) -> None:
        """Space requests out WITHOUT paying for the gap after the last one.

        This local conservative pacer is not a guarantee of Discord capacity.
        Route/resource limits can change; 429 handling remains necessary. There used to
        be an unconditional `sleep(WEBHOOK_SPACING)` *after* every successful send — including
        after the final one, where there is nothing left to space against, so every posting run
        ended with 1.2 s of dead time (and n posts cost n gaps instead of n-1). Waiting *before*
        a request keeps exactly the same distance between two real requests and gives the rest
        of the time back. Deliberately one global pacer, matching the old behaviour: it is also
        correct when two games share a webhook.
        """
        now = time.monotonic()
        if now < self._next_slot:
            await asyncio.sleep(self._next_slot - now)
        self._next_slot = time.monotonic() + WEBHOOK_SPACING

    async def _request(
        self,
        method: str,
        url: str,
        payload: dict,
        *,
        stop_on_ambiguous: bool = False,
        files: dict[str, bytes] | None = None,
        plain: bool = False,
    ) -> SendResult:
        if plain:
            valid_plain = (set(payload) == {"content", "allowed_mentions"}
                           and isinstance(payload["content"], str) and 0 < len(payload["content"]) <= 2000
                           and payload["allowed_mentions"] == {"parse": []})
            problems = [] if valid_plain else ["invalid plain-link payload"]
        else:
            problems = validate_payload(payload)
        if problems:
            return SendResult(False, 0, error="invalid payload: " + "; ".join(problems))
        if files is not None:
            from .news_animation import multipart_form

            try:
                multipart_form(payload, files)  # validate before opening a connection
            except (ValueError, TypeError, KeyError):
                return SendResult(False, 0, error="invalid GIF attachment plan")
        elif payload.get("attachments"):
            return SendResult(False, 0, error="missing GIF attachment bytes")
        if self.dry_run:
            # The fingerprint, never the URL: it is enough to tell two destinations apart (which
            # is what the fan-out tests assert) and it cannot be turned back into a secret.
            self.sent.append({"method": method, "payload": payload, "fp": webhook_fingerprint(url)})
            log.info("DRY RUN %s %s\n%s", method, _redact_webhook(url),
                     json.dumps(payload, ensure_ascii=False)[:1500])
            return SendResult(True, 200, message_id="dry-run")
        await self._pace()
        delay = 1.0
        for attempt in range(5):
            try:
                request_data = {"json": payload} if files is None else {"data": multipart_form(payload, files)}
                request_options = {} if files is None and not plain else {"allow_redirects": False}
                async with self.session.request(method, url, **request_data, **request_options,
                                                timeout=aiohttp.ClientTimeout(total=120 if files else 30)) as r:
                    status = int(getattr(r, "status", 0) or 0)
                    try:
                        body = await r.text()
                    except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeDecodeError) as e:
                        safe_err = _redact_webhook(e)
                        if (stop_on_ambiguous or files is not None) and method == "POST" and (status == 0 or 200 <= status < 400):
                            log.warning(
                                "Discord POST response body read failed after HTTP %s (%s)"
                                " — holding as ambiguous without retry",
                                status,
                                safe_err,
                            )
                            return SendResult(
                                False,
                                status,
                                error=f"response body read failed after HTTP {status}: {safe_err}",
                                ambiguous=True,
                            )
                        if isinstance(e, UnicodeDecodeError):
                            body = ""
                        else:
                            raise
                    if status in (200, 204):
                        mid = None
                        message = None
                        if body:
                            try:
                                parsed = json.loads(body)
                            except json.JSONDecodeError:
                                parsed = None
                            if isinstance(parsed, dict):
                                message = parsed
                                mid = str(parsed.get("id") or "") or None
                        return SendResult(
                            True,
                            status,
                            message_id=mid,
                            ambiguous=((stop_on_ambiguous or files is not None) and method == "POST" and mid is None),
                            message=message,
                        )
                    if files is not None and method == "POST":
                        return SendResult(False, status, error="GIF attachment POST not confirmed", ambiguous=True)
                    if status == 429 and plain:
                        return SendResult(False, status, error="rate limited; defer to next run")
                    if status == 429:
                        try:
                            retry = float(json.loads(body).get("retry_after", 1.0))
                        except (json.JSONDecodeError, TypeError, ValueError):
                            try:
                                retry = float(r.headers.get("Retry-After", 1.0))
                            except (TypeError, ValueError):
                                retry = 1.0
                        log.warning("Discord 429 — retrying in %.2fs", retry)
                        await asyncio.sleep(min(retry, 30) + 0.25)
                        continue
                    if status >= 500 and method == "POST" and (stop_on_ambiguous or self.strict_posts):
                        # A proxy or server error does not prove that Discord did not create the
                        # message. Opt-in callers must hold instead of retrying an uncertain POST.
                        return SendResult(False, status, error="POST outcome not confirmed", ambiguous=True)
                    if status >= 500 and plain:
                        return SendResult(False, status, error="plain edit not confirmed")
                    if status >= 500:
                        log.warning("Discord %s — retry %d", status, attempt + 1)
                        await asyncio.sleep(delay)
                        delay *= 2
                        continue
                    return SendResult(False, status, error=_redact_webhook(body)[:500])
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                safe_err = _redact_webhook(e)
                if stop_on_ambiguous or files is not None:
                    if _is_non_retryable_pre_send_error(e):
                        return SendResult(False, 0, error=safe_err, ambiguous=False)
                    if method == "POST" and not _is_definite_pre_send_error(e):
                        log.warning(
                            "Discord POST outcome indeterminate (%s) — holding as ambiguous without retry",
                            safe_err,
                        )
                        return SendResult(
                            False,
                            0,
                            error=f"indeterminate POST outcome: {safe_err}",
                            ambiguous=True,
                        )
                if plain and method == "PATCH":
                    return SendResult(False, 0, error="plain edit not confirmed")
                log.warning("Discord request error %s — retry %d", safe_err, attempt + 1)
                await asyncio.sleep(delay)
                delay *= 2
        return SendResult(False, 0, error="gave up after retries")

    async def send(
        self,
        webhook_url: str,
        payload: dict,
        *,
        stop_on_ambiguous: bool = False,
        files: dict[str, bytes] | None = None,
    ) -> SendResult:
        if self.strict_posts and self.unconfirmed_post:
            # This request was blocked locally; only the earlier POST is uncertain.
            return SendResult(False, 0, error="shared run held after unconfirmed POST", ambiguous=False)
        base, keep = _split(webhook_url)
        q = urlencode({"wait": "true", "with_components": "true", **keep})
        result = await self._request(
            "POST",
            f"{base}?{q}",
            payload,
            stop_on_ambiguous=stop_on_ambiguous or self.strict_posts,
            files=files,
        )
        if self.strict_posts and (not result.ok or result.ambiguous or not isinstance(result.message_id, str)
                                  or not re.fullmatch(r"[0-9]{1,32}", result.message_id)):
            self.unconfirmed_post = True
            return SendResult(False, result.status, error="shared POST not confirmed", ambiguous=True)
        return result

    async def send_plain(self, webhook_url: str, payload: dict) -> SendResult:
        """One native-link message; uncertain POSTs never retry or fall back to media."""
        if self.unconfirmed_post:
            return SendResult(False, 0, error="earlier POST unconfirmed", ambiguous=True)
        base, keep = _split(webhook_url)
        result = await self._request("POST", f"{base}?{urlencode({**keep, 'wait': 'true'})}", payload,
                                     plain=True, stop_on_ambiguous=True)
        if result.ambiguous or (result.ok and not re.fullmatch(r"[0-9]{1,32}", result.message_id or "")):
            self.unconfirmed_post = True
            return SendResult(False, result.status, error="plain POST unconfirmed", ambiguous=True)
        return result

    async def upload_file(self, webhook_url: str, *, filename: str, data: bytes,
                          content_type: str) -> SendResult:
        """Upload ONE arbitrary file to a webhook channel; returns the message JSON.

        The media vault's only write path: result.message carries
        attachments[0].url (the durable CDN link). Fails closed on any
        irregularity; never retried blindly (an uncertain POST could upload
        twice, which is harmless — ledger dedupe by hash covers it).
        """
        if not isinstance(data, (bytes, bytearray)) or not data or len(data) > 24 * 1024 * 1024:
            return SendResult(False, 0, error="vault upload: invalid size")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", filename or ""):
            return SendResult(False, 0, error="vault upload: invalid filename")
        if self.dry_run:
            self.sent.append({"method": "UPLOAD", "payload": {"filename": filename},
                              "fp": webhook_fingerprint(webhook_url)})
            return SendResult(True, 200, message_id="dry-run")
        base, keep = _split(webhook_url)
        url = f"{base}?{urlencode({**keep, 'wait': 'true'})}"
        payload = json.dumps({"content": "", "attachments": [{"id": 0, "filename": filename}]})
        form = aiohttp.FormData()
        form.add_field("payload_json", payload, content_type="application/json")
        form.add_field("files[0]", bytes(data), filename=filename, content_type=content_type)
        await self._pace()
        try:
            async with self.session.request(
                    "POST", url, data=form, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=120)) as r:
                status = int(getattr(r, "status", 0) or 0)
                try:
                    body = await r.json(content_type=None)
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                    return SendResult(False, status, error="vault upload: unreadable response",
                                      ambiguous=status == 0 or 200 <= status < 400)
                att = ((body or {}).get("attachments") or [{}])[0] if isinstance(body, dict) else {}
                if status // 100 == 2 and isinstance(att, dict) and att.get("url"):
                    return SendResult(True, status, message_id=str(body.get("id") or ""),
                                      message=body if isinstance(body, dict) else None)
                return SendResult(False, status, error=f"vault upload: rejected ({status})")
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            return SendResult(False, 0, error=f"vault upload failed: {_redact_webhook(e)}",
                              ambiguous=True)

    async def edit_plain(self, webhook_url: str, message_id: str, payload: dict) -> SendResult:
        """PATCH only the existing message; no replacement POST after deletion/failure."""
        if not re.fullmatch(r"[0-9]{1,32}", message_id):
            return SendResult(False, 0, error="invalid message ID")
        base, keep = _split(webhook_url)
        return await self._request("PATCH", f"{base}/messages/{message_id}?{urlencode(keep)}", payload, plain=True)

    async def edit(self, webhook_url: str, message_id: str, payload: dict) -> SendResult:
        base, keep = _split(webhook_url)
        q = urlencode({"with_components": "true", **keep})
        body = {k: v for k, v in payload.items() if k in ("components", "flags")}
        # The permissions the card was POSTED with, not a blank. An edit cannot notify (that is
        # Discord's rule, independent of `allowed_mentions`), so all this decides is whether the
        # mention still renders -- see `_edit_allowed_mentions`.
        body["allowed_mentions"] = _edit_allowed_mentions(payload.get("allowed_mentions"))
        return await self._request("PATCH", f"{base}/messages/{message_id}?{q}", body)

    async def fetch(self, webhook_url: str, message_id: str) -> dict | None:
        """Re-read one webhook message; None on any failure.

        No ``with_components`` here: that parameter belongs to POST/PATCH, and
        upstream discord.py's GET sends none (live probe 2026-12-29 exonerated
        it as harmless, but the upstream-exact form removes a needless suspect)."""
        if self.dry_run or not message_id:
            return None
        base, keep = _split(webhook_url)
        q = urlencode(keep)
        try:
            async with self.session.get(f"{base}/messages/{message_id}" + (f"?{q}" if q else ""),
                                        timeout=aiohttp.ClientTimeout(total=15)) as r:
                status = int(getattr(r, "status", 0) or 0)
                if status != 200:
                    # Status plus Discord's redacted error code/message — never the
                    # URL, which carries the webhook token. The code separates an
                    # unknown webhook (wrong/rotated credential) from an unknown
                    # message in run logs, without leaking anything secret.
                    detail = ""
                    try:
                        detail = _discord_error_detail(await r.text())
                    except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeDecodeError):
                        detail = ""
                    log.info("Discord message re-read failed: HTTP %s%s", status, detail)
                    return None
                body = await r.text()
        except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeDecodeError) as e:
            log.info("Discord message re-read failed: %s", _redact_webhook(e))
            return None
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    async def _probe_media(self, media: dict) -> bool | None:
        """Actively check one tile: True = serving media bytes, False = broken, None = unknown.

        Discord's metadata can claim a tile loaded while the client still renders it
        broken (Monitor #2307): the proxy URL is what the client actually fetches, so
        the proxy is what gets probed — HEAD first, a zero-byte ranged GET when the host
        refuses HEAD. A probe failure is unknown, never evidence; only a definite
        non-media response marks a tile cold. No probe transport (older test doubles)
        also means unknown, so metadata stays the fallback.
        """
        origin = media.get("url")
        target = media.get("proxy_url") or origin
        if not isinstance(target, str) or not target or target.startswith("attachment://"):
            return None
        session = self.session
        head = getattr(session, "head", None)
        if head is None:
            return None
        timeout = aiohttp.ClientTimeout(total=10)
        try:
            async with head(target, allow_redirects=True, timeout=timeout) as r:
                status = int(getattr(r, "status", 0) or 0)
                if status in (405, 501):
                    getter = getattr(session, "get", None)
                    if getter is None:
                        return None
                    async with getter(target, headers={"Range": "bytes=0-0"},
                                      allow_redirects=True, timeout=timeout) as g:
                        return _probe_verdict(int(getattr(g, "status", 0) or 0),
                                              _response_ctype(g))
                return _probe_verdict(status, _response_ctype(r))
        except Exception:  # noqa: BLE001 — a probe never breaks a heal
            return None

    async def heal_media(self, webhook_url: str, message_id: str, payload: dict | None,
                         queued_urls: list[str] | tuple[str, ...] | set[str] | None) -> str:
        """Whole-set revalidation, then one IDENTICAL re-send if any owned tile is cold.

        Discord's create response is an early signal, not proof that a client still sees a
        broken tile: metadata may look perfect while the proxy tile fails (Monitor #2307),
        so the complete live tile set is checked — metadata evidence from the re-read PLUS
        an active probe of every tile — and only a definite cold tile earns one same-payload
        PATCH, the manual "edit without changing anything" cure, automated. ``queued_urls``
        is the card's owned media set (the runner passes the whole payload set); an empty
        collection means the card owns no tiles (nothing to do, no request), while ``None``
        means "whatever the live message carries" — the later-run recheck path, which
        re-sends the live components themselves because the original payload is gone.
        Outcomes: ``"edited"``, ``"resolved"`` (healthy), ``"unverified"`` (re-read failed;
        no blind edit), ``"failed"`` (edit rejected). A heal never fails a delivered card.
        """
        expected: set[str] | None
        if queued_urls is None:
            expected = None
        else:
            expected = {str(u).strip() for u in queued_urls if u}
            if not expected:
                return "resolved"
        if not message_id or message_id == "dry-run":
            return "resolved"
        current = await self.fetch(webhook_url, message_id)
        if current is None:
            return "unverified"
        cold = set(unresolved_media_urls(current))
        probed: list[tuple[str, dict]] = []
        for tile in media_tiles(current):
            url = str(tile.get("url") or "")
            if not url or url in cold or url.startswith("attachment://"):
                continue
            if expected is not None and url not in expected:
                continue                  # a foreign tile is never this card's to heal
            probed.append((url, tile))
        if probed:
            verdicts = await asyncio.gather(*(self._probe_media(tile) for _, tile in probed))
            for (url, _tile), verdict in zip(probed, verdicts):
                if verdict is False:
                    cold.add(url)
        if expected is not None:
            cold &= expected
        if not cold:
            return "resolved"
        res = await self.edit(webhook_url, message_id, payload if payload else current)
        return "edited" if res.ok else "failed"
