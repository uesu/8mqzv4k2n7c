"""Wuthering Waves (Kuro Games) official website news + global launcher index.

Endpoints (from RSSHub's kurogames/wutheringwaves route + WW downloader configs;
verified live 2026-09-25). NOTE: the English article menus are homepage SUBSETS
(they carry the official "Featured Resonator/Weapon Convene" banner notices but
not every announcement) — X stays the primary WW schedule source.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable

from ..config import Game
from ..http import Fetcher
from ..models import Item
from ..textutil import html_to_text, short_version
from ..timeparse import parse_kuro_time

log = logging.getLogger("gamexpress.kuro")

BASE = "https://hw-media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/en/"
MENUS = ("ArticleMenu.json", "MainMenu.json")
DETAIL = BASE + "article/{}.json"
LINK = "https://wutheringwaves.kurogames.com/en/main/news/detail/{}"
LAUNCHER_INDEX = ("https://prod-alicdn-gamestarter.kurogame.com/launcher/game/G153/"
                  "50004_obOHXFrFanqsaIEOmuKroCcbZkQRBC7c/index.json")
LAUNCHER_CONFIG = ("https://prod-alicdn-gamestarter.kurogame.com/launcher/launcher/"
                   "50004_obOHXFrFanqsaIEOmuKroCcbZkQRBC7c/G153/index.json")
LAUNCHER_BACKGROUND = ("https://prod-alicdn-gamestarter.kurogame.com/launcher/"
                       "50004_obOHXFrFanqsaIEOmuKroCcbZkQRBC7c/G153/background/{}/en.json")
_BG_HASH_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
# Kuro "new protocol" launcher (Oct 2025+). The global EN feed is authoritative;
# CN is intentionally not used. Its background assets have dated paths.
_V2_KEY = "50004_P7xcUZnEr1AXIGON25E6KjpOgTlVrg6e"
LAUNCHER_V2_INDEX = (
    f"https://prod-alicdn-gamestarter.kurogame.com/launcher/game/{_V2_KEY}/G153/official/index.json"
)
LAUNCHER_V2_BACKGROUND = (
    f"https://prod-alicdn-gamestarter.kurogame.com/launcher/game/{_V2_KEY}/G153/official/background/{{}}/en.json"
)
LAUNCHER_V2_INFORMATION = (
    f"https://prod-alicdn-gamestarter.kurogame.com/launcher/app/{_V2_KEY}/G153/official/information/en.json"
)
GAME_NOTICE = ("https://aki-gm-resources-back.aki-game.net/gamenotice/G153/"
               "6eb2a235b30d05efd77bedb5cf60999e/notice.json")
_DATED_PATH_RE = re.compile(r"/(20\d{2})(\d{2})(\d{2})/")
_SLIDE_VERSION_RE = re.compile(r"(\d+\.\d+)\s*(?:版本|ver(?:sion)?)?\s*pv", re.I)


async def live_notice_ts(fetcher: Fetcher, version: str) -> int | None:
    """Official in-game patch-notes start for one exact version, if published.

    Unlike launcher resource metadata, this notice is intended for players in the
    reopened game. WW 3.8 started it at 09:00 UTC+8, two hours before the scheduled
    maintenance end, matching independently confirmed player access.
    """
    data = await fetcher.get_json(GAME_NOTICE, source="kuro-live-notice", retries=1)
    if not isinstance(data, dict) or not isinstance(data.get("game"), list):
        return None
    pattern = re.compile(rf"^Patch Notes for Version\s+{re.escape(version)}(?:\s|:|$)", re.I)
    for notice in data["game"]:
        if not isinstance(notice, dict):
            continue
        titles = notice.get("tabTitle")
        title = titles.get("en") if isinstance(titles, dict) else None
        if not isinstance(title, str) or not pattern.match(title.strip()):
            continue
        try:
            milliseconds = int(notice.get("startTimeMs") or 0)
        except (TypeError, ValueError):
            continue
        if milliseconds > 0:
            return milliseconds // 1000
    return None


async def menu_articles(fetcher: Fetcher) -> dict[int, dict]:
    """Every article in the English JSON menus, keyed by articleId (newest menu entry wins)."""
    articles: dict[int, dict] = {}
    menus = await asyncio.gather(*(fetcher.get_json(BASE + m, source="kuro", retries=1) for m in MENUS))
    for data in menus:
        rows = data.get("article") if isinstance(data, dict) else data
        for a in rows or []:
            if isinstance(a, dict) and a.get("articleId"):
                articles.setdefault(int(a["articleId"]), a)
    return articles


async def fetch_items(fetcher: Fetcher, game: Game, want: Callable[[str], bool],
                      since_ts: int) -> list[Item]:
    if not game.kuro_news:
        return []
    articles = await menu_articles(fetcher)
    picked = []
    for aid, a in sorted(articles.items(), reverse=True):
        ts = parse_kuro_time(a.get("createTime") or "") or 0
        title = (a.get("articleTitle") or "").strip()
        if ts >= since_ts and want(f"{title}\n{a.get('articleDesc') or ''}"):
            picked.append((aid, a, ts, title))
    details = await asyncio.gather(*(fetcher.get_json(DETAIL.format(aid), source="kuro", retries=1)
                                     for aid, *_ in picked))
    out: list[Item] = []
    for (aid, a, ts, title), detail in zip(picked, details):
        body = (detail or {}).get("articleContent") or a.get("articleContent") or ""
        text, links, imgs = html_to_text(body)
        cover = a.get("suggestCover") or ""
        out.append(Item(source="kuro", game=game.key, id=str(aid), url=LINK.format(aid), title=title,
                        text=text, published_ts=ts, images=([cover] if cover else []) + imgs, links=links))
    return out


def _extract_media_entry(section: dict, keys: tuple[str, ...]) -> tuple[str, dict]:
    """Return `(raw_url, asset_meta)` preserving query strings and binding metadata."""
    cfg = section.get("config") if isinstance(section.get("config"), dict) else {}
    section_hash = str(
        cfg.get("indexFileMd5")
        or section.get("indexFileMd5")
        or cfg.get("md5")
        or section.get("md5")
        or section.get("hash")
        or section.get("sha256")
        or section.get("etag")
        or ""
    ).strip()
    section_size = str(cfg.get("size") or section.get("size") or section.get("fileSize") or "").strip()
    full_ver = str(section.get("version") or cfg.get("version") or "").strip()

    for key in keys:
        val = section.get(key)
        if isinstance(val, str) and val.strip():
            meta = {
                "full_version": full_ver,
                "hash": str(section.get(f"{key}Md5") or section.get(f"{key}_md5") or section_hash).strip(),
                "size": str(section.get(f"{key}Size") or section.get(f"{key}_size") or section_size).strip(),
                "asset_id": str(section.get(f"{key}Id") or section.get(f"{key}_id") or section.get("id") or "").strip(),
            }
            return val.strip(), {k: v for k, v in meta.items() if v}
        if isinstance(val, dict) and isinstance(val.get("url"), str) and val["url"].strip():
            meta = {
                "full_version": str(val.get("version") or full_ver).strip(),
                "hash": str(val.get("md5") or val.get("hash") or val.get("sha256") or val.get("etag") or section_hash).strip(),
                "size": str(val.get("size") or val.get("fileSize") or section_size).strip(),
                "asset_id": str(val.get("id") or section.get("id") or "").strip(),
            }
            return val["url"].strip(), {k: v for k, v in meta.items() if v}
    return "", {}


def _launcher_media_fields(section: dict | None) -> tuple[str, dict, str, dict]:
    """Extract optional structured video/artwork URLs + metadata without altering signed queries."""
    if not isinstance(section, dict):
        return "", {}, "", {}
    video, video_meta = _extract_media_entry(section, ("bgVideo", "videoUrl", "video_url", "video"))
    artwork, artwork_meta = _extract_media_entry(
        section, ("background", "bgImage", "imageUrl", "image_url", "poster", "cover", "image")
    )
    return video, video_meta, artwork, artwork_meta


def parse_launcher_index(data: dict) -> dict:
    """{'live': '3.6', 'pre': '3.7' | None} (+ optional structured launch media) from index.json."""
    if not isinstance(data, dict):
        return {}
    default = data.get("default") if isinstance(data.get("default"), dict) else {}
    def_cfg = default.get("config") if isinstance(default.get("config"), dict) else {}
    live_tag = default.get("version") or def_cfg.get("version")
    live = short_version(live_tag) if isinstance(live_tag, str) else None
    pre_obj = data.get("predownload") if isinstance(data.get("predownload"), dict) else {}
    pre = None
    if pre_obj:
        pre_cfg = pre_obj.get("config") if isinstance(pre_obj.get("config"), dict) else {}
        pre_tag = pre_obj.get("version") or pre_cfg.get("version")
        pre = short_version(pre_tag) if isinstance(pre_tag, str) else None
    out: dict = {"live": live, "pre": pre}
    pre_video, pre_vmeta, pre_art, pre_ameta = _launcher_media_fields(pre_obj if isinstance(pre_obj, dict) else None)
    live_video, live_vmeta, live_art, live_ameta = _launcher_media_fields(default if isinstance(default, dict) else None)
    top_video, top_vmeta, top_art, top_ameta = _launcher_media_fields(data)
    if pre and (pre_video or pre_art):
        out["pre_media"] = {
            "version": pre,
            "video": pre_video,
            "video_meta": {**pre_vmeta, "version": pre, "slot": "predownload"} if pre_video else {},
            "artwork": pre_art,
            "artwork_meta": {**pre_ameta, "version": pre, "slot": "predownload"} if pre_art else {},
        }
    if live and (live_video or live_art or top_video or top_art):
        chosen_video = live_video or top_video
        chosen_vmeta = live_vmeta if live_video else top_vmeta
        chosen_art = live_art or top_art
        chosen_ameta = live_ameta if live_art else top_ameta
        out["live_media"] = {
            "version": live,
            "video": chosen_video,
            "video_meta": {**chosen_vmeta, "version": live, "slot": "default"} if chosen_video else {},
            "artwork": chosen_art,
            "artwork_meta": {**chosen_ameta, "version": live, "slot": "default"} if chosen_art else {},
        }
    return out


def _pack_version_counts(obj: dict | None) -> dict[str, int]:
    if not isinstance(obj, dict):
        return {}
    packs = obj.get("resourcePacks") if isinstance(obj.get("resourcePacks"), dict) else {}
    seen: dict[str, int] = {}
    for pack in packs.values():
        tag = pack.get("version") if isinstance(pack, dict) else None
        version = short_version(tag) if isinstance(tag, str) else None
        if version:
            seen[version] = seen.get(version, 0) + 1
    return seen


def _pack_versions_ambiguous(obj: dict | None) -> bool:
    counts = _pack_version_counts(obj)
    return bool(counts and sum(n == max(counts.values()) for n in counts.values()) > 1)


def _pack_versions(obj: dict | None) -> str | None:
    """Most common short version across resource packs; tied leaders are unknown."""
    counts = _pack_version_counts(obj)
    return max(counts, key=counts.get) if counts and not _pack_versions_ambiguous(obj) else None


def parse_launcher_index_v2(data: dict) -> dict:
    """Extract live/pre versions and the background function code from the new protocol index."""
    if not isinstance(data, dict) or "resourcePacks" not in data:
        return {}
    if _pack_versions_ambiguous(data) or _pack_versions_ambiguous(data.get("predownload")):
        return {}
    live = _pack_versions(data)
    pre = _pack_versions(data.get("predownload"))
    cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
    function_code = cfg.get("functionCode") if isinstance(cfg.get("functionCode"), dict) else {}
    code = str(function_code.get("background") or "").strip()
    out: dict = {"live": live, "pre": pre if pre and pre != live else None}
    if _BG_HASH_RE.fullmatch(code):
        out["bg_code"] = code
    return out if live else {}


async def launcher_versions(fetcher: Fetcher) -> dict:
    """Prefer the new-protocol index, which receives pre-download state; legacy is fallback."""
    data = await fetcher.get_json(LAUNCHER_V2_INDEX, source="kuro-launcher", retries=1)
    v2 = parse_launcher_index_v2(data) if data else {}
    if v2.get("live"):
        return v2
    # Contradictory pack versions are not an outage. Falling back to an older
    # legacy snapshot here could assign a launch to the wrong version.
    if isinstance(data, dict) and (_pack_versions_ambiguous(data) or
                                   _pack_versions_ambiguous(data.get("predownload"))):
        return {}
    data = await fetcher.get_json(LAUNCHER_INDEX, source="kuro-launcher", retries=1)
    return parse_launcher_index(data) if data else {}


def _asset_date(url: str) -> str:
    match = _DATED_PATH_RE.search(url.split("?", 1)[0])
    return f"{match.group(1)}-{match.group(2)}-{match.group(3)}" if match else ""


def parse_launcher_background(data: dict, bg_hash: str = "", protocol: str = "legacy") -> dict:
    """Extract global launcher video/wallpaper URLs and their source metadata."""
    if not isinstance(data, dict) or data.get("functionSwitch") == 0:
        return {}
    bg_file = str(data.get("backgroundFile") or "").strip()
    first_frame = str(data.get("firstFrameImage") or "").strip()
    slogan = str(data.get("slogan") or "").strip()
    bg_type = data.get("backgroundFileType")
    is_video = bg_type == 2 or bg_file.split("?", 1)[0].lower().endswith((".mp4", ".webm", ".mov"))
    video = bg_file if is_video else ""
    artwork = first_frame if is_video else (bg_file or first_frame)
    if not video and not artwork:
        return {}
    base_meta = {k: v for k, v in (("slot", "background"), ("bg_hash", bg_hash.strip()),
                                   ("slogan", slogan), ("protocol", protocol)) if v}
    video_meta = dict(base_meta)
    art_meta = dict(base_meta)
    if video and _asset_date(video):
        video_meta["asset_date"] = _asset_date(video)
    if artwork and _asset_date(artwork):
        art_meta["asset_date"] = _asset_date(artwork)
    return {
        "video": video,
        "video_meta": video_meta if video else {},
        "artwork": artwork,
        "artwork_meta": art_meta if artwork else {},
    }


async def launcher_media(fetcher: Fetcher, versions: dict | None = None) -> dict:
    """Resolve the dated new-protocol background first, then use the legacy slot as fallback."""
    code = str((versions or {}).get("bg_code") or "").strip()
    if not code:
        index = await fetcher.get_json(LAUNCHER_V2_INDEX, source="kuro-launcher-bg", retries=1)
        code = str(parse_launcher_index_v2(index).get("bg_code") or "") if index else ""
    if code and _BG_HASH_RE.fullmatch(code):
        bg = await fetcher.get_json(LAUNCHER_V2_BACKGROUND.format(code), source="kuro-launcher-bg", retries=1)
        parsed = parse_launcher_background(bg, bg_hash=code, protocol="v2") if bg else {}
        if parsed:
            return parsed

    # Legacy fallback, retained for older launcher manifests and transient v2 failures.
    cfg = await fetcher.get_json(LAUNCHER_CONFIG, source="kuro-launcher-bg", retries=1)
    if not isinstance(cfg, dict):
        return {}
    func = cfg.get("functionCode") if isinstance(cfg.get("functionCode"), dict) else {}
    bg_hash = str(func.get("background") or "").strip()
    if not _BG_HASH_RE.fullmatch(bg_hash):
        return {}
    bg = await fetcher.get_json(LAUNCHER_BACKGROUND.format(bg_hash), source="kuro-launcher-bg", retries=1)
    return parse_launcher_background(bg, bg_hash=bg_hash) if bg else {}


def parse_launcher_slides(data: dict) -> list[dict]:
    """Read image slides from the English launcher carousel, retaining dates and version notes."""
    if not isinstance(data, dict):
        return []
    out = []
    for slide in data.get("slideshow") or []:
        if not isinstance(slide, dict):
            continue
        url = str(slide.get("url") or "").strip()
        if not url.lower().split("?", 1)[0].endswith((".png", ".jpg", ".jpeg", ".webp")):
            continue
        notes = str(slide.get("carouselNotes") or "").strip()
        match = _SLIDE_VERSION_RE.search(notes)
        out.append({
            "url": url,
            "jump": str(slide.get("jumpUrl") or "").strip(),
            "notes": notes,
            "asset_date": _asset_date(url),
            "version": match.group(1) if match else "",
        })
    return out


async def launcher_slides(fetcher: Fetcher) -> list[dict]:
    """Lazily read the global English launcher information carousel."""
    data = await fetcher.get_json(LAUNCHER_V2_INFORMATION, source="kuro-launcher-info", retries=1)
    return parse_launcher_slides(data) if data else []


async def discover_news(fetcher: Fetcher, game: Game, since: int) -> list[dict] | None:
    """Kuro menu discovery; valid empty menus differ from unavailable/malformed responses."""
    if not game.kuro_news:
        return None
    picked = {}
    # English MainMenu.article is the current official index (also used by RSSHub).
    # ArticleMenu is not guaranteed to exist in English; do not require it for a valid baseline.
    for menu in ("MainMenu.json",):
        data = await fetcher.get_json(BASE + menu, source="news-kuro", retries=1)
        rows = data.get("article") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            return None
        for article in rows:
            if not isinstance(article, dict):
                continue
            if article.get("articleType") == 0:
                continue
            aid = str(article.get("articleId") or "")
            # Kuro can create drafts days before their public startTime.
            # Use publication time for freshness; retain legacy menus without it.
            ts = parse_kuro_time(article.get("startTime") or article.get("createTime") or "") or 0
            if aid.isdigit() and ts >= since:
                mod_ts = parse_kuro_time(article.get("updateTime") or article.get("modifyTime") or "") or 0
                prev_mod = int(picked[aid].get("modified_ts") or 0) if aid in picked else 0
                best_mod = max(mod_ts, prev_mod)
                entry: dict[str, int | str] = {"id": aid, "ts": ts, "title": str(article.get("articleTitle") or "")}
                if best_mod > ts:
                    entry["modified_ts"] = best_mod
                picked[aid] = entry
    return sorted(picked.values(), key=lambda row: (row["ts"], row["id"]))


def _discord_image_url(url: str) -> str:
    """Ask Kuro's OSS for a JPEG rendition when its object suffix is not embeddable.

    Renaming the object to .jpg/.png returns NoSuchKey. Alibaba OSS image processing
    works on the original object and gives Discord an image response without a proxy.
    """
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or host != "hw-media-cdn-mingchao.kurogame.com"
            or not parts.path.lower().endswith((".octet-stream", ".jfif"))
            or "x-oss-process=" in parts.query.lower()):
        return url
    query = parts.query + ("&" if parts.query else "") + "x-oss-process=image/format,jpg"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


async def news_article(fetcher: Fetcher, game: Game, row: dict) -> Item | None:
    from ..textutil import news_blocks

    detail = await fetcher.get_json(DETAIL.format(row["id"]), source="news-kuro", retries=1)
    if not isinstance(detail, dict) or not detail.get("articleContent"):
        return None
    if detail.get("articleId") is not None and str(detail["articleId"]) != row["id"]:
        return None
    blocks = news_blocks(detail["articleContent"])
    for block in blocks:
        if block["kind"] == "image":
            block["url"] = _discord_image_url(block["url"])
    title = detail.get("articleTitle") or row.get("title")
    if not blocks or not title:
        return None
    mod_ts = max(
        int(row.get("modified_ts") or 0),
        parse_kuro_time(detail.get("updateTime") or detail.get("modifyTime") or "") or 0,
    )
    return Item(source="kuro", game=game.key, id=row["id"], url=LINK.format(row["id"]),
                title=title, text="", published_ts=row["ts"], article_blocks=blocks, author="Kuro Games",
                modified_ts=mod_ts if mod_ts > row["ts"] else 0)
