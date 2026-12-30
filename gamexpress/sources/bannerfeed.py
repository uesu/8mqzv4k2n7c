"""Banner feed — 5★ rate-up lineups used to fill empty banner phases.

Four independent sources, merged into one {game_key: [banner, ...]} map:

  * hub.json from ertezy.github.io/Kitsudock-data — rebuilt hourly by GitHub Actions
    from the fandom wikis (CC BY-SA 3.0), no key required, for genshin/hsr/zzz/wuthering.
  * ntebuild.com/banners — NTE's community banner board (JSON-LD ItemList in the page).
    The hub does not carry NTE; this board's "upcoming, from <date>" rows do, dated from
    the official version overview, so NTE gets the same fill the other games get.
  * endfieldtools.dev/banners — Endfield's community toolbox board. Its Chartered
    Headhunting character rows fill the phases; its RE-Factor rows are emitted marked
    and fill the card's RE-Factor (special) line, never a phase. The hub's Endfield rows
    stay unconsumed because they carry no banner type. Official notices remain
    authoritative for Endfield — this is a lowest-priority pre-fill that yields the
    moment they land.
  * irminsul.gg/endfield/banners — Endfield's second board: a structured banner archive
    embedded in the page's flight payload. Backup-tier twin of the endfieldtools fill
    (same Chartered + marked-RE-Factor rules, same hub shape), merged BEHIND it — a
    name+version+kind the primary board already serves is never duplicated from here —
    so Endfield's phases still fill when either board is down.

Rules:
  * banner lineups sit at PRIORITY['bannerfeed'] = 5, the lowest priority in the monitor.
  * fills ONLY empty banner phases (phase1, phase2) and empty special labels (the
    Endfield RE-Factor line). It never overwrites official data or overrides.
  * 4★ rate-ups are not present in the feed and remain TBA.
  * Stale payloads are refused: hub.json by updatedAt, ntebuild by the page's own
    JSON-LD dateModified (both >14 days); both Endfield boards by a content-window
    gate (newest banner date more than 14 days past means the board is frozen).
  * BANNER_FEED=0 switches the fill-in off completely.
  * The sources fail independently — a hub outage must not cost NTE (or Endfield) its fill.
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
ENDFIELDTOOLS_BANNERS_URL = "https://endfieldtools.dev/banners/"
MAX_AGE_SECONDS = 14 * 86400  # 14 days

# Endfield hub rows exist but are consumed nowhere on purpose: the collector drops the
# banner type, so a RE-Factor row would phase-split into a "Chartered" line on the card.
# Endfield's fill comes from endfieldtools.dev (parse_endfieldtools_banners, primary)
# and irminsul.gg (parse_irminsul_banners, backup) instead — both label every row's
# type; official notices (schedule._endfield_update_banners) still outrank both.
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


# --- endfieldtools.dev/banners (Endfield) -------------------------------------------------------
# Community toolbox board (endfieldtools.dev, by WonsoHero — credited in docs/SOURCES.md).
# Captured 2026-12-30 by the endfield-banners probe (retired; evidence on PR #310).
# Version sections (`<h2>…Version 2.0…</h2>`) hold a Characters group of
# `<li class="bn-card char">` rows: <strong>name</strong>, then <small> labels — an optional
# type ("Chartered Headhunting" / "RE-Factor Headhunting"), the issue name, and a date label
# ("Jan 7 – Jan 28", "Starts Jan 28", "Date to be announced"). Weapons live in separate
# `bn-card weapon` rows and never reach this parser; the timeline mini-list uses plain <li>
# rows (no bn-card class) and is likewise ignored.
#
# Chartered character banners are emitted unmarked, hub-shaped like parse_hub's output;
# RE-Factor rows are emitted MARKED (title "RE-Factor — {issue}", or the bare label when
# the card carries no issue name) so banner_feed_for can route them to the card's
# RE-Factor (special) line instead of a Chartered phase — never phase-split by date:
#   * unlabeled dated rows are the site's Chartered rows (corroborated live by its
#     "Next Chartered Headhunting banner: Warfarin" note) — but a version yielding MORE
#     THAN TWO dated Chartered rows is refused whole (its RE-Factor rows with it):
#     ambiguity fails closed, the card simply stays TBA;
#   * dated RE-Factor rows are capped the same way per version (>2 refused);
#   * dateless rows ("Date to be announced") fill nothing and are skipped.
# Official RE-Factor notices outrank this marked fill (tier 50 vs 5) the moment they post.
# Dates carry no year ("Jan 7 – Jan 28"); the year is inferred as the candidate closest to
# `now` (Dec→Jan ranges roll forward). Phase starts use 06:00 UTC+8 (the game's server
# maintenance hour); banner_feed_for's ±3d / +7..35d windows absorb the convention either
# way. Freshness: the page has no dateModified, so a board whose newest banner date is
# more than 14 days past is refused whole rather than served frozen.
_EF_SECTION_RE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.S)
_EF_CARD_RE = re.compile(r'<li class="bn-card char">(.*?)</li>', re.S)
_EF_NAME_RE = re.compile(r"<strong>([^<]{1,60})</strong>")
_EF_SMALL_RE = re.compile(r"<small>([^<]{1,80})</small>")
_EF_HREF_RE = re.compile(r'href="(/characters/[^"]+/)"')
_EF_DATE_RE = re.compile(
    r"^(?:Starts\s+)?([A-Z][a-z]{2})\.?\s+(\d{1,2})(?:,\s*(\d{4}))?"
    r"(?:\s*[–—-]\s*([A-Z][a-z]{2})\.?\s+(\d{1,2})(?:,\s*(\d{4}))?)?$")


def _ef_ts(month_name: str, day: int, year_text: str | None, now: int) -> int:
    """One endfieldtools date label → 06:00 UTC+8 epoch (0 on any miss)."""
    month = _MONTHS.get(month_name[:3].capitalize())
    if not month or not 1 <= day <= 31:
        return 0
    if year_text:
        years = [int(year_text)]
    else:
        base_year = datetime.fromtimestamp(now, tz=_SERVER_TZ).year
        years = [base_year - 1, base_year, base_year + 1]
    best = 0
    for year in years:
        try:
            ts = int(datetime(year, month, day, 6, 0, tzinfo=_SERVER_TZ).timestamp())
        except ValueError:
            continue
        if not best or abs(ts - now) < abs(best - now) or (abs(ts - now) == abs(best - now) and ts > best):
            best = ts
    return best


def _ef_range(label: str, now: int) -> tuple[int, int] | None:
    """A date <small> ("Jan 7 – Jan 28", "Starts Jan 28") → (startsAt, endsAt|0)."""
    m = _EF_DATE_RE.match(label.strip())
    if not m:
        return None
    start = _ef_ts(m.group(1), int(m.group(2)), m.group(3), now)
    if not start:
        return None
    end = 0
    if m.group(4):
        end = _ef_ts(m.group(4), int(m.group(5)), m.group(6), now)
        if end and end < start and not m.group(6):
            # Dec → Jan range with inferred years: roll the end into the next year.
            end_year = datetime.fromtimestamp(start, tz=_SERVER_TZ).year + 1
            end = _ef_ts(m.group(4), int(m.group(5)), str(end_year), now)
        if not end or end < start:
            return None
    return start, end


def parse_endfieldtools_banners(page: str, now: int) -> list[dict]:
    """endfieldtools.dev/banners version sections → hub-shaped entries for `endfield`.

    Chartered rows are emitted unmarked; RE-Factor rows carry their
    `RE-Factor — {issue}` title so banner_feed_for routes them to the card's special
    line, never a Chartered phase. Entry shape matches parse_hub's output (plus
    `version`/`source` for logging). Official notices outrank this fill at
    PRIORITY['bannerfeed'] on every line it writes.
    """
    if not isinstance(page, str) or "bn-card char" not in page:
        return []
    page = page.replace("\xa0", " ")
    out: list[dict] = []
    sections = list(_EF_SECTION_RE.finditer(page))
    for si, sec in enumerate(sections):
        heading = re.sub(r"<[^>]+>", " ", sec.group(1))
        vm = re.search(r"(\d+\.\d+)", heading)
        if not vm:
            continue
        version = vm.group(1)
        seg_end = sections[si + 1].start() if si + 1 < len(sections) else len(page)
        seg = page[sec.start():seg_end]
        chars_at = re.search(r"<h3[^>]*>\s*Characters\s*</h3>", seg)
        if not chars_at:
            continue
        body = seg[chars_at.end():]
        next_h3 = re.search(r"<h3[^>]*>", body)
        if next_h3:
            body = body[:next_h3.start()]
        rows: list[dict] = []
        rf_rows: list[dict] = []
        seen_names: set[str] = set()
        seen_rf: set[str] = set()
        for card in _EF_CARD_RE.findall(body):
            name_m = _EF_NAME_RE.search(card)
            name = name_m.group(1).strip() if name_m else ""
            if not name or len(name) > 40:
                continue
            smalls = [s.strip() for s in _EF_SMALL_RE.findall(card)]
            is_rf = any(s.casefold() == "re-factor headhunting" for s in smalls)
            if is_rf and name in seen_rf:
                continue
            if not is_rf and name in seen_names:
                continue
            rng = None
            for small in smalls:
                rng = _ef_range(small, now)
                if rng:
                    break
            if not rng:
                continue  # "Date to be announced" and friends fill nothing
            href = _EF_HREF_RE.search(card)
            url = f"https://endfieldtools.dev{href.group(1)}" if href else ""
            if is_rf:
                seen_rf.add(name)
                issue = next((s for s in smalls
                              if s.casefold() != "re-factor headhunting" and not _ef_range(s, now)), "")
                rf_rows.append({
                    "title": f"RE-Factor — {issue}" if issue else "RE-Factor Headhunting",
                    "featured": [name],
                    "rarity": 5,
                    "startsAt": rng[0],
                    "endsAt": rng[1],
                    "url": url,
                    "image": None,
                    "version": version,
                    "source": "endfieldtools",
                })
                continue
            seen_names.add(name)
            rows.append({
                "title": "",
                "featured": [name],
                "rarity": 5,
                "startsAt": rng[0],
                "endsAt": rng[1],
                "url": url,
                "image": None,
                "version": version,
                "source": "endfieldtools",
            })
        if len(rows) > 2:
            log.info("endfieldtools: version %s yielded %d dated Chartered rows — refused (ambiguity fails closed)",
                     version, len(rows))
            continue
        if len(rf_rows) > 2:
            log.info("endfieldtools: version %s yielded %d dated RE-Factor rows — refused (ambiguity fails closed)",
                     version, len(rf_rows))
            rf_rows = []
        out.extend(rows)
        out.extend(rf_rows)
    if out and max(max(b["startsAt"], b["endsAt"]) for b in out) < now - MAX_AGE_SECONDS:
        log.info("endfieldtools banner page is stale (newest banner date >14d past) — ignored")
        return []
    return out


# --- irminsul.gg/endfield/banners (Endfield backup) --------------------------------------------
# Multi-game database (irminsul.gg — credited in docs/SOURCES.md). Captured 2026-12-30 by the
# endfield-banners probe v8 (retired; evidence on PR #310). The banner archive rides in the
# Next.js RSC flight payload as JSON-string chunks: decoding each
# `self.__next_f.push([1,"…"])` string (json.loads) and joining yields text holding
# `"banners":{"character":[{id,version,title?,start,end,rateUps}, …], …}` — type-explicit:
# RE-Factor character rows carry title "RE-Factor Headhunting" and are emitted marked
# with that title (the payload has no issue name) for banner_feed_for's special-line
# routing; weapon banners live in the sibling weapon series (ids 20000+, incl.
# "RE-Factor Issue" rows) and are excluded by the id guard; untitled 10000-series rows
# are the Chartered banners. Extraction is context-first (the character array inside "banners"),
# then the same objects must still pass the title/id guards (defense in depth); a regex
# fallback over the whole flight text applies when the context key shape changes.
# Dates are server wall-clock stamps: phase-1 starts stamp 11:00, phase-2 12:00, ends
# 11:59:59 / 16:59:59 (UTC+8; the suffix appears on phase-1 starts only — suffixless stamps
# are UTC+8 too, while any OTHER suffix refuses the row). EndfieldTools' labels are
# date-only (parsed at 06:00+8); banner_feed_for's ±3d / +7..35d windows absorb the
# convention difference, and merge_endfield_backup dedups by name+version, never by
# timestamp. Fail-closed throughout: two distinct Chartered rows sharing one exact version
# code refuses that group, and a board whose newest banner date is >14 days past refuses
# the payload rather than serving a frozen schedule.
_IRMINSUL_BANNERS_URL = "https://irminsul.gg/endfield/banners"
_IR_FLIGHT_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"\]\)')
_IR_BANNER_OBJ_RE = re.compile(r'\{[^{}]*"rateUps"\s*:\[[^\]]*\][^{}]*\}')
_IR_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_IR_STAMP_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\s*([A-Za-z][A-Za-z0-9:+-]*))?$")
_IR_OK_SUFFIXES = {"utc+8", "utc+08", "utc+08:00", "utc+0800", "+08:00", "+0800",
                   "gmt+8", "gmt+08", "gmt+08:00"}
_MIN_BANNER_TS = 1577836800  # 2020-01-01 UTC — corruption floor for banner stamps


def _ir_stamp_ts(text: Any) -> int:
    """One irminsul stamp (`2027-01-07 11:00:00 UTC+8` / suffixless) → UTC+8 epoch (0 on miss)."""
    if not isinstance(text, str):
        return 0
    m = _IR_STAMP_RE.match(text.strip())
    if not m:
        return 0
    suffix = (m.group(7) or "").casefold()
    if suffix and suffix not in _IR_OK_SUFFIXES:
        return 0  # a foreign offset is a corruption signal, never a guess
    try:
        ts = int(datetime(*map(int, m.groups()[:6]), tzinfo=_SERVER_TZ).timestamp())
    except (ValueError, OverflowError):
        return 0
    return ts if ts >= _MIN_BANNER_TS else 0


def _ir_flight_text(page: str) -> str:
    """Join the page's RSC flight chunks into their decoded text ('' when none decode)."""
    texts: list[str] = []
    for chunk in _IR_FLIGHT_RE.findall(page):
        try:
            decoded = json.loads('"' + chunk + '"')
        except ValueError:
            continue
        if isinstance(decoded, str):
            texts.append(decoded)
    return "".join(texts)


def _ir_character_rows(text: str) -> list[Any]:
    """Banner objects of the character array inside `"banners":{"character":[…]}`.

    raw_decode from each `"banners":{` anchor gives exact JSON nesting; the first anchor
    yielding a character list of dicts wins. Returns [] when the context key shape is gone
    (the caller then falls back to the guarded regex scan).
    """
    decoder = json.JSONDecoder()
    for anchor in re.finditer(r'"banners"\s*:\s*\{', text):
        try:
            value, _ = decoder.raw_decode(text, anchor.end() - 1)
        except ValueError:
            continue
        if not isinstance(value, dict):
            continue
        rows = value.get("character")
        if isinstance(rows, list) and rows and all(isinstance(r, dict) for r in rows):
            return rows
    return []


def _ir_regex_rows(text: str) -> list[Any]:
    """Fallback scan: every banner-shaped object in the flight text (guards decide)."""
    rows: list[Any] = []
    for m in _IR_BANNER_OBJ_RE.finditer(text):
        try:
            obj = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def parse_irminsul_banners(page: str, now: int) -> list[dict]:
    """irminsul.gg banner archive → hub-shaped Chartered entries for `endfield` (backup fill).

    Backup-tier twin of parse_endfieldtools_banners: same output shape and freshness gate,
    independently refusable. Precedence lives in merge_endfield_backup (called by
    fetch_banners) — this parser only describes what the board says.
    """
    if not isinstance(page, str) or "__next_f" not in page:
        return []
    text = _ir_flight_text(page)
    rows = _ir_character_rows(text) if text else []
    if not rows and text:
        rows = _ir_regex_rows(text)
    if not rows and text:
        # One extra unescape layer covers a double-encoded payload; the shape/id/date
        # guards below still decide what may surface, so a miss here stays empty.
        unescaped = text.replace('\\"', '"').replace("\\n", "\n")
        rows = _ir_character_rows(unescaped) or _ir_regex_rows(unescaped)
    by_version: dict[str, list[dict]] = {}
    seen_rows: set[tuple] = set()
    for obj in rows:
        if not isinstance(obj, dict):
            continue
        bid = obj.get("id")
        if type(bid) is not int or not 10000 <= bid <= 19999:
            continue  # 20000-series = weapon banners (incl. RE-Factor Issue rows)
        title = obj.get("title")
        title = title.casefold() if isinstance(title, str) else ""
        if "arsenal" in title:
            continue
        if "re-factor" in title:
            out_title = "RE-Factor Headhunting"  # marked: routes to the special line, never a phase
        elif title and "chartered" not in title:
            continue  # unknown titled banner: refuse rather than guess its type
        else:
            out_title = ""
        ver_m = _IR_VERSION_RE.match(str(obj.get("version") or ""))
        if not ver_m:
            continue
        start = _ir_stamp_ts(obj.get("start"))
        end = _ir_stamp_ts(obj.get("end"))
        if not start or not end or end <= start or end - start > 180 * 86400:
            continue
        if start > now + 366 * 86400:
            continue  # corruption horizon: a banner starting >1y out is not a schedule
        ups = obj.get("rateUps")
        featured = ([n.strip() for n in ups
                     if isinstance(n, str) and n.strip() and len(n.strip()) <= 64]
                    if isinstance(ups, list) else [])
        if not featured or len(featured) > 8:
            continue
        exact_version = str(obj.get("version"))
        dedup_key = (exact_version, tuple(featured), start)
        if dedup_key in seen_rows:
            continue  # the same object twice (array + scan overlap) is one banner
        seen_rows.add(dedup_key)
        by_version.setdefault(exact_version, []).append({
            "title": out_title,
            "featured": featured,
            "rarity": 5,
            "startsAt": start,
            "endsAt": end,
            "url": _IRMINSUL_BANNERS_URL,
            "image": None,
            "version": f"{ver_m.group(1)}.{ver_m.group(2)}",
            "source": "irminsul",
        })
    out: list[dict] = []
    for exact_version, group in by_version.items():
        if len(group) > 1:
            log.info("irminsul: version %s yielded %d distinct Chartered rows — refused "
                     "(ambiguity fails closed)", exact_version, len(group))
            continue
        out.extend(group)
    if out and max(max(b["startsAt"], b["endsAt"]) for b in out) < now - MAX_AGE_SECONDS:
        log.info("irminsul banner page is stale (newest banner date >14d past) — ignored")
        return []
    out.sort(key=lambda b: b["startsAt"])
    return out


def _ef_names(row: dict) -> set[str]:
    return {re.sub(r"[^a-z0-9]", "", n.casefold()) for n in (row.get("featured") or [])
            if isinstance(n, str) and n}


def _ef_kind(row: dict) -> str:
    """Banner family of a fill row: marked RE-Factor rows ride the special line only."""
    return "rf" if "re-factor" in str(row.get("title") or "").casefold() else "chartered"


def merge_endfield_backup(primary: list[dict], backup: list[dict]) -> list[dict]:
    """Endfield fill precedence: endfieldtools rows first, irminsul rows fill the gaps.

    A backup row is dropped when it shares any featured name with a primary row of the
    same kind (Chartered vs RE-Factor never dedup against each other) and version —
    the same banner read by both boards; timestamps legitimately differ (date-only
    labels vs stamped times) — or the same name+kind within a day either way.
    Primary order is preserved; surviving backup rows append in board order.
    """
    if not backup:
        return list(primary)
    out = list(primary)
    primary_by_key: dict[tuple[str, str], set[str]] = {}
    for row in primary:
        primary_by_key.setdefault((_ef_kind(row), str(row.get("version") or "")), set()).update(_ef_names(row))
    for row in backup:
        names = _ef_names(row)
        if not names:
            continue
        kind = _ef_kind(row)
        if names & primary_by_key.get((kind, str(row.get("version") or "")), set()):
            continue
        if any(kind == _ef_kind(p) and names & _ef_names(p)
               and abs(int(p.get("startsAt") or 0) - int(row.get("startsAt") or 0)) <= 86400
               for p in primary):
            continue
        out.append(row)
    return out


def banner_feed_for(banners: list[dict], release_ts: int | None) -> dict[str, list[str]]:
    """Phase-split banner lineups for one version around its release / maintenance timestamp.

    Phase 1: banners starting at release_ts (± 3 days).
    Phase 2: banners starting 1 to 5 weeks after release_ts (+7d to +35d).
    RE-Factor-marked entries (title) never enter the phases: starting within
    [release−3d, release+45d] they ride `special` {label: featured} for the
    card's RE-Factor line, whose schedule is independent of the Chartered phases.
    """
    if not isinstance(banners, list) or not banners or not release_ts:
        return {}
    banners = [dict(b, featured=[n for n in b["featured"] if isinstance(n, str) and n])
               for b in banners if isinstance(b, dict) and type(b.get("startsAt")) is int
               and b["startsAt"] > 0 and isinstance(b.get("featured"), list)]
    rf_banners = [b for b in banners if "re-factor" in str(b.get("title") or "").casefold()]
    if rf_banners:
        banners = [b for b in banners if "re-factor" not in str(b.get("title") or "").casefold()]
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
    res: dict = {}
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
    special: dict[str, list[str]] = {}
    for b in sorted(rf_banners, key=lambda x: x["startsAt"]):
        if not release_ts - 3 * 86400 <= b["startsAt"] <= release_ts + 45 * 86400:
            continue  # another version's RE-Factor, not this card's
        label = str(b.get("title") or "").strip() or "RE-Factor Headhunting"
        slot = special.setdefault(label, [])
        for n in b.get("featured") or []:
            if isinstance(n, str) and n and n not in slot:
                slot.append(n)
    if special:
        res["special"] = special
    titles = [str(b.get("title")) for b in banners if b.get("title")]
    if titles:
        res["titles"] = list(dict.fromkeys(titles))
    return res


async def fetch_banners(fetcher: Fetcher, now: int) -> dict[str, list[dict]]:
    """Fetch and parse hub.json, ntebuild.com/banners and the two Endfield boards.

    Returns {game_key: [banners...]}. The sources fail independently: a hub outage
    must not cost NTE (or Endfield) its fill, and a board outage must not cost the
    hub games theirs. Endfield's fill is endfieldtools first, irminsul behind it
    (merge_endfield_backup) — either board alone still fills the phases, and both
    boards failing simply leaves the phases TBA for the official notices.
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
    ef: list[dict] = []
    try:
        page = await fetcher.get_text(ENDFIELDTOOLS_BANNERS_URL, source="bannerfeed:endfieldtools",
                                      retries=1)
        ef = parse_endfieldtools_banners(page or "", now)
    except Exception as e:
        log.warning("endfieldtools banner request failed: %s", e)
    ir: list[dict] = []
    try:
        page = await fetcher.get_text(_IRMINSUL_BANNERS_URL, source="bannerfeed:irminsul",
                                      retries=1)
        ir = parse_irminsul_banners(page or "", now)
    except Exception as e:
        log.warning("irminsul banner request failed: %s", e)
    endfield = merge_endfield_backup(ef, ir)
    if endfield:
        out["endfield"] = endfield
    return out
