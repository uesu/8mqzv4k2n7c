"""Banner feed — 5★ rate-up lineups used to fill empty banner phases.

Two independent sources, merged into one {game_key: [banner, ...]} map:

  * hub.json from ertezy.github.io/Kitsudock-data — rebuilt hourly by GitHub Actions
    from the fandom wikis (CC BY-SA 3.0), no key required, for genshin/hsr/zzz/wuthering.
  * ntebuild.com/banners — NTE's community banner board (JSON-LD ItemList in the page).
    The hub does not carry NTE; this board's "upcoming, from <date>" rows do, dated from
    the official version overview, so NTE gets the same fill the other games get.

Rules:
  * banner lineups sit at PRIORITY['bannerfeed'] = 5, the lowest priority in the monitor.
  * fills ONLY empty banner phases (phase1, phase2). It never overwrites official data or overrides.
  * 4★ rate-ups and re-runs are not present in the feed and remain TBA.
  * Stale payloads are refused: hub.json by updatedAt, ntebuild by the page's own
    JSON-LD dateModified (both >14 days).
  * BANNER_FEED=0 switches the fill-in off completely.
  * The two sources fail independently — a hub outage must not cost NTE its fill.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ..http import Fetcher

log = logging.getLogger("gamexpress.sources.bannerfeed")

HUB_URL = "https://ertezy.github.io/Kitsudock-data/hub.json"
NTEBUILD_BANNERS_URL = "https://www.ntebuild.com/banners"
MAX_AGE_SECONDS = 14 * 86400  # 14 days

# Endfield hub rows exist but are consumed nowhere on purpose: the collector drops the
# banner type, so a RE-Factor row would phase-split into a "Chartered" line on the card.
# Endfield phases come only from the official notices (schedule._endfield_update_banners).
GAME_MAP: dict[str, str] = {
    "genshin": "genshin",
    "starrail": "hsr",
    "zzz": "zzz",
    "wuwa": "wuthering",
}


def parse_hub(data: dict[str, Any], now: int) -> dict[str, list[dict]]:
    """Parse hub.json into {game_key: [banner, ...]}. Drop stale payloads (>14 days)."""
    if not isinstance(data, dict):
        return {}
    updated_at = data.get("updatedAt")
    try:
        updated_ts = int(updated_at) if updated_at else 0
    except (TypeError, ValueError):
        return {}
    if updated_ts and (now - updated_ts > MAX_AGE_SECONDS):
        log.warning("banner feed is stale (updatedAt: %s, now: %s) — ignored", updated_at, now)
        return {}
    rev_map = {v: k for k, v in GAME_MAP.items()}
    out: dict[str, list[dict]] = {}
    for b in data.get("banners") or []:
        if not isinstance(b, dict):
            continue
        gid = b.get("gameId")
        if gid not in rev_map:
            continue
        gk = rev_map[gid]
        rarity = b.get("rarity")
        if rarity is not None and (not isinstance(rarity, int | float) or rarity < 5):
            continue
        starts_at = b.get("startsAt")
        if not starts_at:
            continue
        try:
            starts_ts = int(starts_at)
            ends_ts = int(b.get("endsAt") or 0)
        except (TypeError, ValueError):
            continue
        featured = [n for n in (b.get("featured") or []) if n and isinstance(n, str)]
        if not featured:
            continue
        out.setdefault(gk, []).append({
            "title": str(b.get("title") or ""),
            "featured": featured,
            "rarity": rarity,
            "startsAt": starts_ts,
            "endsAt": ends_ts,
            "url": str(b.get("url") or ""),
            "image": b.get("image"),
        })
    return out


# --- ntebuild.com/banners (NTE) -------------------------------------------------------------
# Captured 2026-12-22 by the nte_sources probe (retired; YAML handout in PR #293) — JSON-LD block, verbatim:
#   {"@type":"ItemList","name":"NTE Banner Schedule","itemListElement":[
#     {"@type":"ListItem","position":3,"name":"Nitsa banner (Version 1.6 Phase 1), upcoming,
#      from Dec 23, 2026 per the official Version 1.6 overview (UTC+8).","url":"..."},
#     ...]}
# "live now" rows carry an `ends` clause and no start; window matching needs a start, so
# they are skipped (they belong to the previous phase, already settled in state).
_LISTITEM_RE = re.compile(
    r"^(?P<name>.+?) banner \((?P<version>Version [\d.]+) (?P<phase>Phase \d)\), "
    r"(?:upcoming, from (?P<start>[A-Za-z]+ \d{1,2}, \d{4})"
    r"|live now, ends (?P<end>[A-Za-z]+ \d{1,2}, \d{4}))")
_MONTHS = {name[:3]: i for i, name in enumerate(
    ("January", "February", "March", "April", "May", "June",
     "July", "August", "September", "October", "November", "December"), 1)}
_SERVER_TZ = timezone(timedelta(hours=8))  # ntebuild dates are UTC+8, like the game server


def _server_day_ts(text: str) -> int:
    """`Dec 23, 2026` / `December 23, 2026` → UTC+8 midnight as a unix timestamp (0 on miss).

    Month lookup is hand-rolled on purpose: strptime's %b/%B follows the locale, and this
    parser must behave identically on the runner and in every offline test environment.
    """
    m = re.fullmatch(r"([A-Za-z]+) (\d{1,2}), (\d{4})", text.strip())
    if not m:
        return 0
    month = _MONTHS.get(m.group(1)[:3].capitalize())
    if not month:
        return 0
    try:
        return int(datetime(int(m.group(3)), month, int(m.group(2)),
                            tzinfo=_SERVER_TZ).timestamp())
    except ValueError:
        return 0


def _jsonld_itemlist_elements(node: Any, depth: int = 0) -> list[dict]:
    """Every ItemList's `itemListElement` rows in a JSON-LD tree (root, list, or @graph)."""
    if depth > 4:
        return []
    if isinstance(node, list):
        return [el for child in node for el in _jsonld_itemlist_elements(child, depth + 1)]
    if not isinstance(node, dict):
        return []
    rows: list[dict] = []
    if node.get("@type") == "ItemList":
        rows.extend(i for i in (node.get("itemListElement") or []) if isinstance(i, dict))
    graph = node.get("@graph")
    if isinstance(graph, (list, dict)):
        rows.extend(_jsonld_itemlist_elements(graph, depth + 1))
    return rows


def parse_ntebuild_banners(page: str, now: int) -> list[dict]:
    """ntebuild.com/banners JSON-LD ItemList → hub-shaped 5★ entries for game `nte`.

    Entry shape matches parse_hub's output so banner_feed_for treats both sources alike.
    Freshness: the Article's own `dateModified`, mirroring hub.json's updatedAt rule —
    a board frozen for >14 days is refused rather than served as this month's lineup.
    Window matching in banner_feed_for (release ±3d / +7..35d) makes old rows inert
    anyway; this gate just keeps the payload honest.
    """
    if not isinstance(page, str) or "application/ld+json" not in page:
        return []
    modified = re.search(r'"dateModified"\s*:\s*"(\d{4}-\d{2}-\d{2})"', page)
    if modified:
        try:
            ts = int(datetime.strptime(modified.group(1), "%Y-%m-%d")
                     .replace(tzinfo=_SERVER_TZ).timestamp())
        except ValueError:
            ts = 0
        if ts and now - ts > MAX_AGE_SECONDS:
            log.info("ntebuild banner page is stale (dateModified %s) — ignored",
                     modified.group(1))
            return []
    out: list[dict] = []
    for block in re.findall(
            r'<script type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for row in _jsonld_itemlist_elements(data):
            name = _LISTITEM_RE.match(str(row.get("name") or "").strip())
            if not name or not name.group("start"):
                continue
            start = _server_day_ts(name.group("start"))
            if not start:
                continue
            out.append({
                "title": "",
                "featured": [name.group("name").strip()],
                "rarity": 5,
                "startsAt": start,
                "endsAt": 0,
                "url": str(row.get("url") or ""),
                "image": None,
            })
    return out


def banner_feed_for(banners: list[dict], release_ts: int | None) -> dict[str, list[str]]:
    """Phase-split banner lineups for one version around its release / maintenance timestamp.

    Phase 1: banners starting at release_ts (± 3 days).
    Phase 2: banners starting 1 to 5 weeks after release_ts (+7d to +35d).
    """
    if not isinstance(banners, list) or not banners or not release_ts:
        return {}
    banners = [dict(b, featured=[n for n in b["featured"] if isinstance(n, str) and n])
               for b in banners if isinstance(b, dict) and type(b.get("startsAt")) is int
               and b["startsAt"] > 0 and isinstance(b.get("featured"), list)]
    p1: list[str] = []
    p2: list[str] = []
    for b in banners:
        if not isinstance(b, dict):
            continue
        starts = b.get("startsAt", 0)
        featured = b.get("featured", [])
        if abs(starts - release_ts) <= 3 * 86400:
            for name in featured:
                if name not in p1:
                    p1.append(name)
        elif release_ts + 7 * 86400 < starts <= release_ts + 35 * 86400:
            for name in featured:
                if name not in p2:
                    p2.append(name)
    res: dict[str, list[str]] = {}
    if p1:
        res["phase1"] = p1
    if p2:
        res["phase2"] = p2
    # Duration requires an observed phase-II window, not an assumed 21-day midpoint.
    # Require coverage to the latest phase-II end (one minute endpoint tolerance).
    later = [b for b in banners if release_ts + 7 * 86400 < b["startsAt"] <= release_ts + 35 * 86400]
    second = [b for b in banners if isinstance(b, dict)
              and type(b.get("startsAt")) is int
              and release_ts + 7 * 86400 < b["startsAt"] <= release_ts + 35 * 86400
              and type(b.get("endsAt")) is int and b["endsAt"] > b["startsAt"]]
    if second and len(second) == len(later):
        end = max(b["endsAt"] for b in second)
        whole = [n for b in banners if isinstance(b, dict)
                 and type(b.get("startsAt")) is int and abs(b["startsAt"] - release_ts) <= 3 * 86400
                 and type(b.get("endsAt")) is int and abs(b["endsAt"] - end) <= 60
                 for n in b.get("featured", []) if isinstance(n, str) and n]
        first = [b for b in banners if abs(b["startsAt"] - release_ts) <= 3 * 86400]
        if whole or (first and all(type(b.get("endsAt")) is int and b["endsAt"] > b["startsAt"] for b in first)):
            res["whole_version"] = list(dict.fromkeys(whole))
    # Every banner NAME this game is running. The hub is the only source that tells a banner's
    # title apart from the character featured on it, so callers use this as a reject-list.
    titles = [str(b.get("title")) for b in banners if b.get("title")]
    if titles:
        res["titles"] = list(dict.fromkeys(titles))
    return res


async def fetch_banners(fetcher: Fetcher, now: int) -> dict[str, list[dict]]:
    """Fetch and parse hub.json plus ntebuild.com/banners. Returns {game_key: [banners...]}.

    The two sources fail independently: a hub outage must not cost NTE its fill, and a
    ntebuild outage must not cost the other games theirs.
    """
    if not fetcher:
        return {}
    out: dict[str, list[dict]] = {}
    try:
        data = await fetcher.get_json(HUB_URL, source="bannerfeed", retries=1)
        if isinstance(data, dict):
            out.update(parse_hub(data, now))
    except Exception as e:
        log.warning("banner feed request failed: %s", e)
    try:
        page = await fetcher.get_text(NTEBUILD_BANNERS_URL, source="bannerfeed:ntebuild",
                                      retries=1)
        nte = parse_ntebuild_banners(page or "", now)
        if nte:
            out["nte"] = nte
    except Exception as e:
        log.warning("ntebuild banner request failed: %s", e)
    return out
