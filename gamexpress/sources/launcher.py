"""HoYoPlay launcher API — the exact live version + pre-install availability.

getGameBranches (Sophon) is the current source of truth; the legacy
getGamePackages list is stale for games that moved to Sophon (verified: it
still reports GI 5.5.0 while the live game is 7.1). Same endpoint seria's
hoyo-update-notifier uses. Verified live 2026-09-25 (ZZZ main tag 3.2.0).
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from ..http import Fetcher
from ..textutil import short_version

BRANCHES_URL = "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getGameBranches?launcher_id=VYTpXlbWo8"
BASIC_INFO_URL = (
    "https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api/getAllGameBasicInfo"
    "?launcher_id=VYTpXlbWo8&language=en-us"
)

# Server maintenance status — the cloud-gaming gateway every HoYoverse client asks before it logs
# in. `data.application_maintenance` is an object while the servers are closed and `null` once
# they reopen; that `object -> null` flip is the moment the version goes live (the launcher's
# `main.tag` flips at maintenance START, so it can never tell when servers reopen). Same endpoint,
# headers and game_biz values as seria's hoyo-update-notifier (`hun/utils.py`) and yeci226/ZZZ
# (`news/sources.ts`), both of which run it in production. Star Rail's global cloud gateway is the
# shared `hkrpg_cn` host in both projects; HoYoverse maintains every region in one window, so the
# flag is still the global answer.
MAINT_STATUS = {
    "gopR6Cufr3": ("https://sg-cg-api.hoyoverse.com/hk4e_global/cg/gamer/api/getGlobalApplicationMaintenance",
                   "hk4e_global"),
    "4ziysqXOQ8": ("https://cg-hkrpg-api.mihoyo.com/hkrpg_cn/cg/gamer/api/getGlobalApplicationMaintenance",
                   "hkrpg_cn"),
    "U5hbdsT9W7": ("https://sg-cg-nap-api.hoyoverse.com/nap_global/cg/gamer/api/getGlobalApplicationMaintenance",
                   "nap_global"),
}


def _successful_envelope(data: object) -> bool:
    """Reject explicit API errors; trimmed fixtures may omit the response code."""
    if not isinstance(data, dict):
        return False
    code = data.get("retcode")
    return code is None or (not isinstance(code, bool) and code in (0, "0"))


def _string(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def parse_branches(data: dict) -> dict[str, dict]:
    """{game_id: {'live': '7.1', 'pre': '7.2' | None, 'live_tag': '7.1.0'}}"""
    if not _successful_envelope(data):
        return {}
    inner = data.get("data")
    branches = inner.get("game_branches") if isinstance(inner, dict) else None
    if not isinstance(branches, list):
        return {}
    out: dict[str, dict] = {}
    for b in branches:
        if not isinstance(b, dict):
            continue
        game_obj = b.get("game")
        gid = _string(game_obj.get("id")) if isinstance(game_obj, dict) else ""
        if not gid:
            continue
        main = b.get("main") if isinstance(b.get("main"), dict) else {}
        pre = b.get("pre_download") if isinstance(b.get("pre_download"), dict) else None
        live_tag = _string(main.get("tag"))
        pre_tag = _string(pre.get("tag")) if pre else ""
        out[gid] = {"live": short_version(live_tag),
                    "pre": short_version(pre_tag),
                    "live_tag": live_tag}
    return out


def parse_maintenance_status(data) -> bool | None:
    """True while `application_maintenance` is an object, False once it is `null`, None otherwise.

    Anything that is not the documented shape (non-zero `retcode`, missing key, a list or a string
    where the object should be) is *unknown*, never "servers open": a transient gateway error must
    not be read as the end of maintenance.
    """
    if not isinstance(data, dict):
        return None
    try:
        if int(data.get("retcode", 0) or 0) != 0:
            return None
    except (TypeError, ValueError):
        return None
    inner = data.get("data")
    if not isinstance(inner, dict) or "application_maintenance" not in inner:
        return None
    flag = inner.get("application_maintenance")
    if flag is None:
        return False
    return True if isinstance(flag, dict) else None


def parse_basic_info(data: dict) -> dict[str, list[dict]]:
    """Structured HoYoPlay game backgrounds keyed by both `game.id` and `game.biz`.

    Each entry contains raw URLs from `backgrounds[]`: `video`, `background` (WebP/image),
    `theme`, and associated structured `links` without modifying query strings.
    """
    if not _successful_envelope(data):
        return {}
    inner = data.get("data")
    info_list = inner.get("game_info_list") if isinstance(inner, dict) else None
    if not isinstance(info_list, list):
        return {}
    out: dict[str, list[dict]] = {}
    for info in info_list:
        if not isinstance(info, dict):
            continue
        game = info.get("game") if isinstance(info.get("game"), dict) else {}
        keys = [value for v in (game.get("id"), game.get("biz")) if (value := _string(v))]
        if not keys:
            continue
        entries: list[dict] = []
        backgrounds = info.get("backgrounds")
        for bg in backgrounds if isinstance(backgrounds, list) else []:
            if not isinstance(bg, dict):
                continue
            video_obj = bg.get("video") if isinstance(bg.get("video"), dict) else {}
            bg_obj = bg.get("background") if isinstance(bg.get("background"), dict) else {}
            theme_obj = bg.get("theme") if isinstance(bg.get("theme"), dict) else {}
            icon_obj = bg.get("icon") if isinstance(bg.get("icon"), dict) else {}
            video = _string(video_obj.get("url"))
            image = _string(bg_obj.get("url"))
            theme = _string(theme_obj.get("url"))
            links = [value for u in (bg_obj.get("link"), icon_obj.get("link")) if (value := _string(u))]
            if video or image or theme:
                entries.append({
                    "id": str(bg.get("id") or ""),
                    "type": str(bg.get("type") or ""),
                    "video": video,
                    "video_md5": _string(video_obj.get("md5")) or _string(video_obj.get("hash")),
                    "background": image,
                    "background_md5": _string(bg_obj.get("md5")) or _string(bg_obj.get("hash")),
                    "theme": theme,
                    "links": links,
                })
        for key in keys:
            out[key] = entries
    return out


async def hoyoplay_versions(fetcher: Fetcher) -> dict[str, dict]:
    data = await fetcher.get_json(BRANCHES_URL, source="hoyoplay", retries=1)
    return parse_branches(data) if data else {}


async def hoyoplay_basic_info(fetcher: Fetcher) -> dict[str, list[dict]]:
    data = await fetcher.get_json(BASIC_INFO_URL, source="hoyoplay-media", retries=1)
    return parse_basic_info(data) if data else {}


async def hoyoplay_maintenance_status(fetcher: Fetcher, game_id: str, version_tag: str) -> bool | None:
    """One `getGlobalApplicationMaintenance` read for `game_id`; None when unsupported or unknown."""
    entry = MAINT_STATUS.get(str(game_id or ""))
    if not entry:
        return None
    url, biz = entry
    headers = {"x-rpc-app_version": str(version_tag or "").strip() or "1.0.0",
               "x-rpc-client_type": "1", "x-rpc-cg_game_biz": biz}
    data = await fetcher.get_json(url, source="hoyo-maint", headers=headers, retries=1)
    return parse_maintenance_status(data)


# Exact host observed in the English global launcher archive, not the entire CDN.
_GRYPHLINE_BACKGROUND_HOST = "gl-utils-public.hg-cdn.com"


def _gryphline_asset_url(value: object, suffixes: tuple[str, ...]) -> str:
    if (not isinstance(value, str) or not value or value != value.strip()
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value) or "\\" in value):
        return ""
    try:
        parts = urlsplit(value)
        if (parts.scheme != "https" or parts.hostname != _GRYPHLINE_BACKGROUND_HOST or parts.username or parts.password
                or parts.port not in (None, 443) or parts.fragment
                or not parts.path.lower().endswith(suffixes)):
            return ""
    except ValueError:
        return ""
    return value


def parse_gryphline_main_background(response: object) -> dict[str, str] | None:
    """Parse the inner ``get_main_bg_image_rsp`` object, preserving opaque URLs.

    Return only syntactically safe observed CDN candidates, without inventing a
    version or claiming reachability, file type, or Discord playback. Reject a
    malformed response rather than guessing; an empty video is valid.
    """
    if not isinstance(response, dict) or not isinstance(response.get("main_bg_image"), dict):
        return None
    background = response["main_bg_image"]
    image = background.get("url")
    video = background.get("video_url")
    if not isinstance(image, str) or not isinstance(video, str):
        return None
    safe_image = _gryphline_asset_url(image, (".jpg", ".jpeg", ".png", ".webp")) if image else ""
    safe_video = _gryphline_asset_url(video, (".mp4", ".webm")) if video else ""
    if (image and not safe_image) or (video and not safe_video):
        return None
    result = {"image": safe_image, "video": safe_video}
    image_md5 = background.get("md5")
    if safe_image and isinstance(image_md5, str) and re.fullmatch(r"[0-9a-fA-F]{32}", image_md5):
        result["image_md5"] = image_md5.lower()
    return result


GRYPHLINE_WEB_PROXY = "https://launcher.gryphline.com/api/proxy/web/batch_proxy"
_GRYPHLINE_APP = "YDUTE5gscDZ229CW"
_ENDFIELD_UPDATE_TITLE = re.compile(
    r"\[([^\[\]\r\n]{2,80})\]\s+Version\s+(?:Update\s+(?:Notes|Notice)|"
    r"Pre-?Download\s*(?:&|and)\s*Update\s+Notice)\s*\Z", re.I)


def _endfield_news_id(value: object) -> str:
    """Only publisher article links, with no ambiguous URL components."""
    if not isinstance(value, str) or value != value.strip() or any(ord(c) < 33 or ord(c) == 127 for c in value):
        return ""
    try:
        p = urlsplit(value)
        if (p.scheme != "https" or p.hostname != "endfield.gryphline.com" or p.username or p.password
                or p.port not in (None, 443) or p.query or p.fragment):
            return ""
    except ValueError:
        return ""
    m = re.fullmatch(r"/(?:en-us/)?news/([0-9]{1,32})", p.path)
    return m.group(1) if m else ""


def parse_gryphline_version_art(value: object, now: int) -> dict[str, dict[str, str]]:
    """Join launcher art to explicitly named update announcements by exact article ID.

    This does not bind the separate, unversioned main-background video to a patch or
    phase. Ambiguous IDs or multiple distinct artwork candidates for one name hold.
    """
    if not isinstance(value, dict) or not isinstance(value.get("proxy_rsps"), list):
        return {}
    rows = value["proxy_rsps"]
    if len(rows) > 8 or any(not isinstance(row, dict) for row in rows):
        return {}
    found = {}
    for kind in ("get_banner", "get_announcement"):
        matched = [row for row in rows if row.get("kind") == kind]
        if len(matched) != 1 or not isinstance(matched[0].get(kind + "_rsp"), dict):
            return {}
        found[kind] = matched[0][kind + "_rsp"]
    banners, tabs = found["get_banner"].get("banners"), found["get_announcement"].get("tabs")
    if not isinstance(banners, list) or len(banners) > 100 or not isinstance(tabs, list) or len(tabs) > 16:
        return {}
    names_by_id: dict[str, set[str]] = {}
    for tab in tabs:
        if not isinstance(tab, dict) or not isinstance(tab.get("announcements"), list) or len(tab["announcements"]) > 100:
            return {}
        for row in tab["announcements"]:
            if not isinstance(row, dict) or row.get("need_token") is not False:
                continue
            news_id = _endfield_news_id(row.get("jump_url"))
            title = row.get("content")
            match = _ENDFIELD_UPDATE_TITLE.fullmatch(title.strip()) if isinstance(title, str) else None
            start = row.get("start_ts")
            # Publisher timestamps are milliseconds; missing/future publication is not evidence.
            if (not news_id or not match or not isinstance(start, str) or not re.fullmatch(r"[0-9]{13}", start)
                    or int(start) <= 0 or int(start) > now * 1000):
                continue
            name = match.group(1).strip()
            if not name or any(ord(c) < 32 or ord(c) == 127 for c in name):
                continue
            names_by_id.setdefault(news_id, set()).add(name)
    candidates: dict[str, set[tuple[str, str]]] = {}
    for row in banners:
        if not isinstance(row, dict) or row.get("need_token") is not False:
            continue
        news_id = _endfield_news_id(row.get("jump_url"))
        names = names_by_id.get(news_id, set())
        url = _gryphline_asset_url(row.get("url"), (".jpg", ".jpeg", ".png", ".webp"))
        if len(names) == 1 and url:
            candidates.setdefault(next(iter(names)), set()).add((url, news_id))
    return {name: {"artwork": next(iter(values))[0], "article_id": next(iter(values))[1]}
            for name, values in candidates.items() if len(values) == 1}


async def gryphline_main_background(fetcher) -> dict[str, str] | None:
    """Read the global launcher background; None means unavailable or malformed.

    This slot is unversioned: callers must not treat its current contents as proof
    that it belongs to an upcoming patch or a particular phase.
    """
    post = getattr(fetcher, "post_json_readonly", None)
    if not callable(post):
        return None
    req = {"appcode": _GRYPHLINE_APP, "channel": "6", "sub_channel": "6",
           "language": "en-us", "platform": "Windows", "source": "launcher"}
    payload = {"proxy_reqs": [{"kind": "get_main_bg_image", "get_main_bg_image_req": req}]}
    result = await post(GRYPHLINE_WEB_PROXY, source="gryphline-launcher-background", payload=payload)
    rows = result.get("proxy_rsps") if isinstance(result, dict) else None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    if row.get("kind") != "get_main_bg_image":
        return None
    return parse_gryphline_main_background(row.get("get_main_bg_image_rsp"))


async def gryphline_version_art(fetcher, now: int) -> dict[str, dict[str, str]]:
    """Query two public global launcher metadata slots in one bounded read-only POST."""
    post = getattr(fetcher, "post_json_readonly", None)
    if not callable(post):
        return {}
    req = {"appcode": _GRYPHLINE_APP, "channel": "6", "sub_channel": "6",
           "language": "en-us", "platform": "Windows", "source": "launcher"}
    payload = {"proxy_reqs": [{"kind": kind, kind + "_req": dict(req)}
                              for kind in ("get_banner", "get_announcement")]}
    result = await post(GRYPHLINE_WEB_PROXY, source="gryphline-launcher", payload=payload)
    return parse_gryphline_version_art(result, now)
