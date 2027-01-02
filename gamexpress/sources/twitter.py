"""Official X (Twitter) accounts: nitter RSS fleet for the timeline, FxTwitter → vxTwitter
for full tweet data (text with expanded links, photos, exact timestamp).

Like News-Express twitter_v3, try timeline hosts serially and stop at the first usable
feed. Failures/empty/unusable feeds fall through; this does not prove freshness.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from calendar import timegm
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, urlsplit

import feedparser

from .. import schedule
from ..config import CONFIG_DIR, STATUS_MIRROR_FALLBACKS, STATUS_MIRRORS, Game, Settings
from ..http import Fetcher
from ..media import nitter_pic_to_twimg, sane_aspect
from ..models import Item
from ..textutil import find_urls, find_versions, html_to_text

log = logging.getLogger("gamexpress.x")

# Armed by `NITTER_RSS_TOKEN` (seat 10): the secret is configured in production,
# so the seat answers; without it the request is skipped before any traffic.
TOKEN_ARMED = {"https://nitter.miningtcup.me"}

# --------------------------------------------------------------------------- announcement seed
SEED_PATH = CONFIG_DIR / "program_announcements.json"
_seeds: dict | None = None


def program_seed(game_key: str, version: str) -> dict:
    """config/program_announcements.json -> the recorded X post for game+version ({} if none).

    Committed to the repo and rewritten by the monitor workflow, so the knowledge survives the
    throwaway state of a test run. Keys starting with '_' are comments and are ignored."""
    global _seeds
    if _seeds is None:
        try:
            _seeds = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            _seeds = {}
    per_game = (_seeds or {}).get(game_key)
    if not isinstance(per_game, dict):
        return {}
    hit = per_game.get(version)
    return hit if isinstance(hit, dict) else {}


def save_program_seed(game_key: str, version: str, entry: dict, path: Path | None = None) -> bool:
    """Record a newly discovered announcement. Returns True when the file changed, which is what
    tells the workflow there is something to commit back."""
    global _seeds
    target = SEED_PATH if path is None else path
    data = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    per_game = data.setdefault(game_key, {})
    old = per_game.get(version)
    if isinstance(old, dict) and old.get("id") == entry.get("id"):
        return False
    import time as _t
    per_game[version] = {"found_at": int(_t.time()), **entry}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                      encoding="utf-8")
    if path is None:
        _seeds = None                              # next read picks the new entry up
    log.info("[x:%s] recorded the %s program announcement (%s) in %s",
             game_key, version, entry.get("id"), target.name)
    return True


# FxEmbed API v2 first, v1 kept live behind it under the same "fxtwitter" name (so the
# retry/source_used handling below is unchanged); both shapes are read through _fx_tweet().
# fixupx is the same FxEmbed service on a second domain and has no v2 route (/2/ is served
# only on api.fxtwitter.com), so it stays on v1 and normally falls through after v1 fails.
FX_SOURCES = (("fxtwitter", "https://api.fxtwitter.com/2/status/{id}"),
              ("fxtwitter", "https://api.fxtwitter.com/status/{id}"),
              ("fixupx", "https://api.fixupx.com/status/{id}"))
VXTWITTER_URL = "https://api.vxtwitter.com/Twitter/status/{id}"


def _fx_tweet(data) -> dict | None:
    """FxEmbed payload -> tweet dict: v2 puts it under `status`, v1 under `tweet`.

    Only a dict root is a tweet; anything else (error/scalar shapes) is None so callers
    fall through the chain instead of crashing in _from_fx. The dict-valued root wins:
    a truthy non-dict `status` (v1 string status, or a v2 error body) must not hide a
    real v1 `tweet` (News-Express Round 139 hardening, mirrored)."""
    if not isinstance(data, dict):
        return None
    tweet = data.get("status")
    if not isinstance(tweet, dict):
        tweet = data.get("tweet")
    return tweet if isinstance(tweet, dict) else None


# STATUS_MIRRORS / STATUS_MIRROR_FALLBACKS live in config.py beside DEFAULT_NITTER (one
# fleet file; News-Express Round 138 hand-off) and are imported above.
# After this many failed requests in one run a status mirror is skipped for the rest of the run. Without
# this a dead nitter.cf costs a full NITTER_TIMEOUT on EVERY tweet before FxTwitter is asked.
STATUS_FAIL_LIMIT = 2
TCO_WRAPPED = re.compile(r"/t\.co/", re.I)   # nitter leaves t.co links unexpanded in its RSS
X_UA = "Game-Express"


def _is_card_art(url: str) -> bool:
    """X link / app card artwork (`pbs.twimg.com/card_img/...`), never a tweet's own photo."""
    return isinstance(url, str) and url.lower().startswith(("https://pbs.twimg.com/card_img/",
                                                            "http://pbs.twimg.com/card_img/"))


def _fx_media(t: dict) -> list[str]:
    media = t.get("media") if isinstance(t.get("media"), dict) else {}
    out: list[str] = []
    for p in media.get("photos") or []:
        if isinstance(p, dict) and p.get("url") and sane_aspect(p.get("width"), p.get("height")):
            out.append(p["url"])
    for v in media.get("videos") or []:
        if not isinstance(v, dict) or not sane_aspect(v.get("width"), v.get("height")):
            continue
        url = v.get("url") or v.get("thumbnail_url")
        if url and url not in out:
            out.append(url)
    # FxTwitter folds a link / app card's artwork into `photos` (HonkaiNA 2118221775108771936:
    # the App Store icon, 512x512, next to the real 1920x1080 photo). Card art is never key art
    # when the tweet has media of its own; a card-only tweet keeps it as before.
    native = [u for u in out if not _is_card_art(u)]
    return native if native else out


def _from_fx(t: dict, tweet_id: str) -> dict:
    links = [f.get("replacement") for f in ((t.get("raw_text") or {}).get("facets") or [])
             if f.get("type") == "url" and f.get("replacement")]
    return {"id": str(t.get("id") or tweet_id), "text": t.get("text") or "",
            "ts": int(t.get("created_timestamp") or 0),
            "photos": _fx_media(t),
            "links": links + [u for u in find_urls(t.get("text") or "") if u not in links],
            "author": (t.get("author") or {}).get("screen_name") or "",
            "avatar": (t.get("author") or {}).get("avatar_url") or "",
            "url": t.get("url") or ""}


def _from_vx(vx: dict, tweet_id: str) -> dict:
    media: list[str] = []
    for m in vx.get("media_extended") or []:
        if isinstance(m, dict):
            size = m.get("size") if isinstance(m.get("size"), dict) else {}
            if not sane_aspect(size.get("width") or m.get("width"), size.get("height") or m.get("height")):
                continue
            u = m.get("url") or m.get("thumbnail_url")
            if isinstance(u, str) and u.startswith(("http://", "https://")) and u not in media:
                media.append(u)
    for u in vx.get("mediaURLs") or []:
        if isinstance(u, str) and u.startswith(("http://", "https://")) and u not in media:
            media.append(u)
    return {"id": str(vx.get("tweetID") or tweet_id), "text": vx.get("text") or "",
            "ts": int(vx.get("date_epoch") or 0),
            "photos": media,
            "links": find_urls(vx.get("text") or ""),
            "author": vx.get("user_screen_name") or "",
            "avatar": vx.get("user_profile_image_url") or "",
            "url": vx.get("tweetURL") or ""}

NITTER_TIMEOUT = 12       # per-request seconds; no retries or parallel mirror race
NITTER_HOST_PARALLEL = 2  # polite per-host cap across different accounts, not a mirror batch
STATUS_RE = re.compile(r"/status(?:es)?/(\d{8,25})")


class XClient:
    """Per-run cache so schedule + codes share one timeline fetch per account."""

    def __init__(self, fetcher: Fetcher, settings: Settings) -> None:
        self.fetcher = fetcher
        self.settings = settings
        self._timelines: dict[str, list[dict] | None] = {}
        self._tweets: dict[str, dict | None] = {}
        self._host_sem: dict[str, asyncio.Semaphore] = {}
        self._timeline_tasks: dict[str, asyncio.Task] = {}
        self.avatars: dict[str, str] = {}     # account (lower) -> current avatar url
        self.source_used: dict[str, int] = {}  # tweet-data service that answered, per run
        self._status_locks: dict[str, asyncio.Lock] = {}
        self.status_fails: dict[str, int] = {}  # failed status-feed requests per mirror, this run
        self.reachable: set[str] = set()      # accounts with >= 1 working instance this run

    def _token_armed_request(self, url: str) -> tuple[str, dict, dict] | None:
        """(url, headers, options) for a TOKEN_ARMED instance, or None without a token.

        All three token forms live here only — User-Agent suffix, Bearer header and
        ?token= query, redirects off — shared by the timeline probe and the by-id
        fallbacks so the armed-seat protocol cannot drift between paths. None means
        skip without making a request (the timeline behaviour for a missing token)."""
        token = self.settings.nitter_token
        if not token:
            return None
        return (f"{url}?token={quote(token, safe='')}",
                {"User-Agent": f"Mozilla/5.0 {token}", "Authorization": f"Bearer {token}"},
                {"allow_redirects": False})

    async def _probe(self, inst: str, account: str) -> list | None:
        """One nitter instance -> parsed feed entries, or None (unavailable / empty / bot-check)."""
        url = f"{inst}/{account}/rss"
        headers = {"User-Agent": "Mozilla/5.0"}
        request_options: dict = {}
        if inst in TOKEN_ARMED:
            armed = self._token_armed_request(url)
            if armed is None:
                return None
            url, headers, request_options = armed
        sem = self._host_sem.setdefault(inst, asyncio.Semaphore(NITTER_HOST_PARALLEL))
        async with sem:
            body = await self.fetcher.get_text(url, source="nitter", headers=headers, retries=0,
                                               timeout=NITTER_TIMEOUT, **request_options)
        if not body:
            return None
        feed = await asyncio.to_thread(feedparser.parse, body)
        if not feed.entries:
            log.info("[x:%s] %s: HTTP 200 but 0 entries (bot check / stale) — next", account, inst)
            return None
        return list(feed.entries)

    @staticmethod
    def _timeline_rows(feed_entries: list, account: str) -> list[dict]:
        """Keep usable own-account posts, not arbitrary entries in a 200/challenge feed."""
        rows: dict[str, dict] = {}
        for e in feed_entries:
            try:
                path = urlsplit(e.get("link", "")).path
            except (TypeError, ValueError):
                continue
            match = re.fullmatch(r"/([A-Za-z0-9_]+)/status(?:es)?/(\d{8,25})/?", path)
            creator = (e.get("author") or e.get("dc_creator") or "").lstrip("@").lower()
            if not match or match[1].lower() != account.lower() or (creator and creator != account.lower()):
                continue
            ts = timegm(e.published_parsed) if e.get("published_parsed") else 0
            text, links, imgs = html_to_text(e.get("summary") or e.get("description") or "")
            text = text or e.get("title") or ""
            if not ts or not text.strip():
                continue
            tid = match[2]
            rows.setdefault(tid, {"id": tid, "ts": ts, "title": e.get("title") or "", "text": text,
                                  "links": links, "images": [nitter_pic_to_twimg(i) for i in imgs]})
        return sorted(rows.values(), key=lambda row: row["ts"], reverse=True)

    async def timeline(self, account: str) -> list[dict]:
        """One ordered fallback chain per account/run, shared by concurrent consumers.

        Stop on the first feed with usable own-account posts. Do not ask additional
        mirrors merely because this feed has no matching code/program: a genuine
        empty search is not a broken timeline. No two-feed merge or speculative probe.
        """
        key = account.lower()
        if key in self._timelines:
            return self._timelines[key] or []
        if key not in self._timeline_tasks:
            self._timeline_tasks[key] = asyncio.create_task(self._fetch_timeline(account))
        return await asyncio.shield(self._timeline_tasks[key])

    async def _fetch_timeline(self, account: str) -> list[dict]:
        key = account.lower()
        for inst in self.settings.nitter_instances:
            try:
                feed_entries = await self._probe(inst, account)
                rows = self._timeline_rows(feed_entries, account) if feed_entries else []
            except Exception as exc:
                # Log only the exception type, never a token-bearing request URL.
                log.info("[x:%s] %s: unusable feed (%s) — next", account, inst, type(exc).__name__)
                continue
            if not rows:
                continue
            self.reachable.add(key)
            self._timelines[key] = rows
            log.info("[x:%s] feed OK via %s — %d usable posts", account, inst, len(rows))
            return rows
        log.warning("[x:%s] no working nitter instance this run", account)
        self._timelines[key] = None
        return []

    async def _tweet_from_nitter(self, tweet_id: str, account: str) -> dict | None:
        """One tweet from a nitter status feed, in the same shape as _from_fx. nitter.cf first."""
        for inst in (*STATUS_MIRRORS, *STATUS_MIRROR_FALLBACKS):
            # Many games/statuses resolve concurrently. Check the run budget under
            # the same lock as the request, otherwise all observe zero failures and
            # hammer an already failing mirror before the first two return.
            lock = self._status_locks.setdefault(inst, asyncio.Lock())
            async with lock:
                if self.status_fails.get(inst, 0) >= STATUS_FAIL_LIMIT:
                    continue
                headers = {"User-Agent": "Mozilla/5.0"}
                url = f"{inst}/{account}/status/{tweet_id}/rss"
                request_options = {}
                if inst in TOKEN_ARMED:
                    # The token seat joined the by-id path with the fallbacks: same
                    # _token_armed_request() protocol as the timeline probe, skipped
                    # without a request when no token is configured.
                    armed = self._token_armed_request(url)
                    if armed is None:
                        continue
                    url, headers, request_options = armed
                body = await self.fetcher.get_text(url, source="nitter", headers=headers, retries=0,
                                                   timeout=NITTER_TIMEOUT, **request_options)
                feed = await asyncio.to_thread(feedparser.parse, body) if body else None
                for e in feed.entries if feed else ():
                    m = STATUS_RE.search(e.get("link", ""))
                    if not m or m.group(1) != str(tweet_id):
                        continue
                    text, links, imgs = html_to_text(e.get("summary") or e.get("description") or "")
                    text = text or e.get("title") or ""
                    if not text:
                        continue
                    return {"id": str(tweet_id), "text": text,
                            "ts": timegm(e.published_parsed) if e.get("published_parsed") else 0,
                            "photos": [nitter_pic_to_twimg(i) for i in imgs], "links": links,
                            "author": account, "avatar": "",
                            "url": f"https://x.com/{account}/status/{tweet_id}"}
                # Empty/challenge/unrelated status bodies are failures too, not
                # successful service just because the HTTP response was200.
                self.status_fails[inst] = self.status_fails.get(inst, 0) + 1
        return None

    async def tweet(self, tweet_id: str, account: str | None = None) -> dict | None:
        """One tweet's text, time, photos and links.

        With the account known, nitter.cf (then xitter.cf) answers first. FxTwitter and vxTwitter are
        still consulted when nitter cannot answer, and also when the post carries a t.co link: nitter
        leaves those unexpanded, and the expanded URL (a YouTube stream, say) is what the card reads.
        """
        if tweet_id in self._tweets:
            return self._tweets[tweet_id]
        nitter_hit = await self._tweet_from_nitter(str(tweet_id), account) if account else None
        if nitter_hit and not any(TCO_WRAPPED.search(u) for u in nitter_hit["links"]):
            self.source_used["nitter"] = self.source_used.get("nitter", 0) + 1
            self._tweets[tweet_id] = nitter_hit
            return nitter_hit
        result = None
        for name, url in FX_SOURCES:
            data = await self.fetcher.get_json(url.format(id=tweet_id), source=name,
                                               headers={"User-Agent": X_UA},
                                               retries=1 if name == "fxtwitter" else 0)
            t = _fx_tweet(data)
            if t:
                # A malformed tweet dict (bad timestamp, wrong-typed nested fields) must
                # fall through to the next source, not abort the lookup — same guard as
                # official_post().matched_detail().
                try:
                    result = _from_fx(t, tweet_id)
                except (TypeError, ValueError, AttributeError):
                    continue
                self.source_used[name] = self.source_used.get(name, 0) + 1
                if name == "fxtwitter":
                    # Name the version that answered (v2 asked first, v1 behind it) so a
                    # live run shows which API served the tweet (News-Express PR #211,
                    # mirrored). Logging only: counters and result unchanged.
                    log.info("[x] fxtwitter %s answered for %s",
                             "v2" if "/2/status/" in url else "v1", tweet_id)
                else:
                    log.info("[x] %s answered for %s (fxtwitter could not)", name, tweet_id)
                break
        if not result:
            vx = await self.fetcher.get_json(VXTWITTER_URL.format(id=tweet_id),
                                             source="vxtwitter", retries=1)
            if isinstance(vx, dict) and vx.get("text") is not None:
                result = _from_vx(vx, tweet_id)
                self.source_used["vxtwitter"] = self.source_used.get("vxtwitter", 0) + 1
                log.info("[x] vxtwitter answered for %s (FxEmbed could not)", tweet_id)
        if not result and nitter_hit:
            result = nitter_hit                  # nothing expanded the links, but the text is real
            self.source_used["nitter"] = self.source_used.get("nitter", 0) + 1
        self._tweets[tweet_id] = result
        if result and result.get("author") and result.get("avatar"):
            self.avatars[result["author"].lower()] = result["avatar"]
        return result

    async def program_tweet(self, game: Game, version: str) -> Item | None:
        """THE schedule lookup, X first. Two stages, because the two halves of X age differently:

        1. SEED — config/program_announcements.json maps game+version to a tweet id that a
           previous run discovered. fxtwitter still serves a five-week-old tweet by id (verified:
           the ZZZ 3.2 announcement from 2026-08-24 resolves fine on 2026-09-27), so this is the
           stage that makes a `mode=test` run — whose state is always empty — show the real link
           and the real key art.
        2. TIMELINE — a nitter RSS feed only reaches back a few days (nitter.cf on 2026-09-27
           stopped at 2026-09-23), so it can only ever find an announcement that is still new.
           That is exactly when one first appears, which is when it gets discovered and seeded.
        """
        seed = program_seed(game.key, version)
        if seed and seed.get("id"):
            t = await self.tweet(str(seed["id"]), seed.get("account") or None)
            if t and t.get("text"):
                log.info("[x:%s] %s program announcement from the seed file: %s",
                         game.key, version, t.get("url") or seed["id"])
                return self._program_item(game, str(seed["id"]), seed.get("account") or "", t)
            log.info("[x:%s] seed tweet %s did not resolve — falling back to the timeline",
                     game.key, seed.get("id"))
        # The ANNOUNCEMENT is the OLDEST matching post, not the newest. The timeline is newest-first,
        # and a giveaway or a same-day reminder that repeats the air time matches the same test:
        # taking the first match seeded ZZZ 3.3's 2026-10-09 "Share to Win" post as its
        # announcement, and that seed is what the card then locked onto.
        found: tuple[str, dict] | None = None
        for account in game.x_accounts:
            for e in await self.timeline(account):
                if not schedule.is_program_announcement(game, e["text"]):
                    continue
                mentioned = find_versions(e["text"])
                if version and mentioned and version not in mentioned and version not in e["text"]:
                    continue                      # an announcement for some other version
                if found is None or e["ts"] < found[1]["ts"]:
                    found = (account, e)
        if found is None:
            return None
        account, e = found
        t = await self.tweet(e["id"], account) or e
        log.info("[x:%s] %s program announcement found on the timeline: %s",
                 game.key, version or "?", t.get("url") or e["id"])
        item = self._program_item(game, e["id"], account, t)
        save_program_seed(game.key, version or "?", {
            "id": e["id"], "account": account, "url": item.url,
            "posted_ts": item.published_ts, "image": (item.images or [""])[0],
        })
        return item

    def _program_item(self, game: Game, tid: str, account: str, t: dict) -> Item:
        return Item(source="x", game=game.key, id=tid,
                    url=t.get("url") or f"https://x.com/{account}/status/{tid}",
                    title="", text=t.get("text") or "", published_ts=t.get("ts") or 0,
                    images=t.get("photos") or [], links=t.get("links") or [])

    async def items(self, game: Game, want: Callable[[str], bool], since_ts: int) -> list[Item]:
        if not self.settings.x_enabled:
            return []
        timelines = await asyncio.gather(*(self.timeline(a) for a in game.x_accounts))
        picked = [(account, e) for account, tl in zip(game.x_accounts, timelines) for e in tl
                  if not (e["ts"] and e["ts"] < since_ts) and want(e["text"])]
        details = await asyncio.gather(*(self.tweet(e["id"], account) for account, e in picked))
        out: list[Item] = []
        for (account, e), t in zip(picked, details):
            text = (t or {}).get("text") or e["text"]
            out.append(Item(
                source="x", game=game.key, id=e["id"],
                url=(t or {}).get("url") or f"https://x.com/{account}/status/{e['id']}",
                title="", text=text, published_ts=(t or {}).get("ts") or e["ts"],
                images=(t or {}).get("photos") or e["images"],
                links=(t or {}).get("links") or e["links"]))
        return out


    async def official_post(self, game: Game, account: str, tweet_id: str, since_ts: int = 0) -> Item | None:
        """Read a known official post without trusting inferred timeline authors.

        Useful for attended historical verification; normal discovery still uses
        timelines. No cached ordinary tweet or scheduled time is completion proof.
        """
        if (not self.settings.x_enabled or account.lower() not in {a.lower() for a in game.x_accounts}
                or not re.fullmatch(r"[0-9]{1,25}", str(tweet_id))):
            return None
        async def matched_detail():
            for name, url in FX_SOURCES:
                data = await self.fetcher.get_json(url.format(id=tweet_id), source=name,
                                                   headers={"User-Agent": X_UA}, retries=0)
                tweet = _fx_tweet(data)
                if (isinstance(tweet, dict) and str(tweet.get("id") or "") == str(tweet_id)
                        and isinstance(tweet.get("author"), dict) and tweet["author"].get("screen_name")):
                    try:
                        return _from_fx(tweet, tweet_id)
                    except (TypeError, ValueError, AttributeError):
                        continue
            data = await self.fetcher.get_json(VXTWITTER_URL.format(id=tweet_id), source="vxtwitter",
                                               headers={"User-Agent": X_UA}, retries=0)
            if (isinstance(data, dict) and str(data.get("tweetID") or "") == str(tweet_id)
                    and data.get("user_screen_name")):
                try:
                    return _from_vx(data, tweet_id)
                except (TypeError, ValueError):
                    pass
            return None

        detail = await matched_detail()
        if (not detail or str(detail.get("author") or "").lower() != account.lower()
                or str(detail.get("id") or "") != str(tweet_id)):
            return None
        text, posted_at = detail.get("text") or "", detail.get("ts") or 0
        if (type(posted_at) is not int or posted_at <= 0 or posted_at < since_ts
                or re.match(r"^\s*RT\s+@", text, re.I)):
            return None
        return Item(source="x", game=game.key, id=str(tweet_id),
                    url=f"https://x.com/{account}/status/{tweet_id}", title="", text=text,
                    published_ts=posted_at, images=detail.get("photos") or [], links=detail.get("links") or [])

    async def official_code_items(self, game: Game, want: Callable[[str], bool], since_ts: int) -> list[Item]:
        """Only accept posts whose third-party detail explicitly matches ID and author."""
        if not self.settings.x_enabled:
            return []
        timelines = await asyncio.gather(*(self.timeline(a) for a in game.x_accounts))
        picked = [(account, e) for account, tl in zip(game.x_accounts, timelines) for e in tl
                  if e.get("ts") and e["ts"] >= since_ts and want(e.get("text") or "")][:10]
        details = await asyncio.gather(*(self.official_post(game, account, str(e["id"]), since_ts)
                                         for account, e in picked))
        return [item for item in details if item is not None and want(item.text)]


def item_from_fx_json(game_key: str, data: dict) -> Item:
    """Build an Item from a raw FxTwitter /status response (tests + TEST tools)."""
    t = _fx_tweet(data) or data
    links = [f.get("replacement") for f in ((t.get("raw_text") or {}).get("facets") or [])
             if f.get("type") == "url" and f.get("replacement")]
    return Item(source="x", game=game_key, id=str(t.get("id")), url=t.get("url") or "", title="",
                text=t.get("text") or "", published_ts=int(t.get("created_timestamp") or 0),
                images=_fx_media(t),
                links=links + find_urls(t.get("text") or ""))
