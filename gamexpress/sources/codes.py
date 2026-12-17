"""Redemption-code sources; availability and freshness are checked per response.

  hoyolab       official HoYoLAB game-page module — codes appear ONLY during livestreams
                .../circle/channel/guide/material?game_id=2 -> data.modules[].exchange_group.bonuses[]
  seria         https://hoyo-codes.seria.moe/codes?game=genshin|hkrpg|nap   (redeem-validated OK / NOT_OK)
  humbao        github.com/Hum-Bao/hoyoverse-codes  GENSHIN|HSR|ZZZ.txt  (redeem-validated daily, US region)
  ogc           Open Gacha Codes  https://api.ennead.cc/codes/genshin|starrail|zenless|wuwa
                (NEW 2026: multi-source collector by the ennead author — the only JSON API with
                Wuthering Waves; can contain stale/concatenated entries, so parser and
                expiry checks still apply; this is a listing, not redemption proof)
  ennead        https://api.ennead.cc/mihoyo/{genshin|starrail|zenless}/codes  ({active, inactive})
  fandom        MediaWiki API wikitext (same query seria + PromoGacha use); 'valid until' dates
                are parsed — a passed date marks the code expired even under 'Active'
  wiki.gg       WuWa community MediaWiki revision JSON, distinct source label; shares
                conservative wiki ancestry with Fandom, not redemption validation
  codehub       PromoGacha's GitHub-hosted data/codes.json — an AGGREGATOR of seria + the wikis
                that never deletes entries: attribution only until another current source reports it
  wuthering.gg  https://wuthering.gg/codes  (HTML table; marks expired codes explicitly)
  x             official tweets (codes are extracted only with explicit code wording)

Every parser also reports codes a source explicitly marks EXPIRED (seria NOT_OK, ennead
`inactive`, fandom expired rows, wuthering.gg "Expired") as CodeHit(expired=True): the
shared code gate requires a current active non-Reddit report before a Reddit-only candidate can
post. Official Reddit, multiple posts and citations cannot self-confirm. Non-Reddit adapters
retain single-report admission except historical CodeHub copies. Expiry conflicts follow codeposter.run/gate, including the
existing guarded NTE/Endfield/Silver TBA policy; validator metadata is not a bypass.
"""

from __future__ import annotations

import asyncio
import calendar
import json
import logging
import re
import time
from dataclasses import replace
from datetime import datetime, timezone
from html.parser import HTMLParser

from ..http import Fetcher
from ..models import CodeHit

log = logging.getLogger("gamexpress.codes")

HOYOLAB_MATERIAL = "https://bbs-api-os.hoyolab.com/community/painter/wapi/circle/channel/guide/material"
SERIA = "https://hoyo-codes.seria.moe/codes"
ENNEAD = "https://api.ennead.cc/mihoyo/{}/codes"
OGC = "https://api.ennead.cc/codes/{}"
FANDOM = ("https://{wiki}.fandom.com/api.php?action=query&prop=revisions&titles={page}"
          "&rvprop=content&rvslots=main&format=json")
WIKIGG_WUWA = ("https://wutheringwaves.wiki.gg/api.php?action=query&prop=revisions&titles=Redemption_Code"
               "&rvprop=ids%7Ctimestamp%7Ccontent&rvslots=main&format=json")
WIKIGG_WUWA_PAGE = "https://wutheringwaves.wiki.gg/wiki/Redemption_Code"
WUTHERING_GG = "https://wuthering.gg/codes"
# GitHub-hosted data: raw.githubusercontent.com first, jsDelivr's GitHub mirror as the fallback
CODEHUB = ("gripcrip-blip/codehub", "main", "data/codes.json")
HUMBAO = ("Hum-Bao/hoyoverse-codes", "main", "{}.txt")

# Real codes are 5-20 chars (longest known: WUTHERINGWAVESGIFT = 18). Longer tokens are
# scraper artifacts such as two codes glued together (seen live in the OGC feed).
CODE_SHAPE = re.compile(r"^[A-Z0-9]{5,20}$")
JUNK_CODES = {"TEST", "TESTCODE", "EXAMPLE", "SAMPLE", "CODE", "REDEEM", "EXPIRED", "COPY", "NEW"}

# Shared ancestry is diagnostic, not an admission quorum or a Reddit confirmation bypass.
SOURCE_FAMILY = {"ogc": "ennead", "ogc-case": "ennead", "ennead": "ennead", "wiki.gg": "fandom"}
VALIDATORS = {"seria", "humbao", "hoyolab"}      # a real redemption attempt / the official module


def family(source: str) -> str:
    return SOURCE_FAMILY.get(source, source)


def sanitize(code: str) -> str:
    code = (code or "").split("/")[0].split(";")[0]
    code = re.sub(r"\[\d+\]", "", code).replace("NEW!", "").replace("Quick Redeem", "")
    code = re.sub(r"[^A-Za-z0-9]", "", code).upper()
    if code in JUNK_CODES:
        return ""
    return code if CODE_SHAPE.match(code) and re.search(r"[A-Z]", code) else ""


def exact_code(value) -> str:
    """Preserve a case-sensitive token verbatim; never repair punctuation or join words."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9]{5,20}", value) or not re.search(r"[A-Za-z]", value):
        return ""
    return "" if value.upper() in JUNK_CODES else value


def drop_concatenations(hits: list[CodeHit]) -> list[CodeHit]:
    """Remove 'AAAA…BBBB…' entries that are two other codes from the same batch glued
    together (a known collector artifact: XVIZDH2B9WGX + EHVE2TEAFY6O)."""
    codes = {h.code for h in hits}
    out = []
    for h in hits:
        glued = any(h.code.startswith(a) and h.code[len(a):] in codes
                    for a in codes if a != h.code and len(a) < len(h.code))
        if not glued:
            out.append(h)
    return out


# ------------------------------------------------------------------ parsers (pure, tested)
def parse_hoyolab_material(data: dict) -> list[CodeHit]:
    if not isinstance(data, dict):
        return []
    inner = data.get("data")
    modules = inner.get("modules") if isinstance(inner, dict) else None
    hits = []
    for module in modules or []:
        if not isinstance(module, dict):
            continue
        group = module.get("exchange_group")
        if not isinstance(group, dict):
            continue
        for bonus in group.get("bonuses") or []:
            if not isinstance(bonus, dict):
                continue
            code = sanitize(bonus.get("exchange_code") or "")
            if not code:
                continue
            if str(bonus.get("code_status") or "ON").upper() in ("OFF", "EXPIRED", "INVALID"):
                continue
            rewards = [
                f"×{b.get('bonus_num')}"
                for b in (bonus.get("icon_bonuses") or [])
                if isinstance(b, dict) and b.get("bonus_num")
            ]
            hits.append(CodeHit(code, "hoyolab", rewards or None, verified=True))
    return hits


def parse_seria(data: dict) -> list[CodeHit]:
    if not isinstance(data, dict):
        return []
    hits = []
    for c in data.get("codes") or []:
        if not isinstance(c, dict):
            continue
        code = sanitize(c.get("code") or "")
        if not code:
            continue
        status = str(c.get("status")).upper()
        if status == "OK":
            hits.append(CodeHit(code, "seria", c.get("rewards") or None, verified=True))
        elif status in ("NOT_OK", "EXPIRED", "INVALID"):
            hits.append(CodeHit(code, "seria", None, expired=True))
    return hits


def parse_ennead(data: dict) -> list[CodeHit]:
    if not isinstance(data, dict):
        return []
    hits = []
    for c in data.get("active") or []:
        if not isinstance(c, dict):
            continue
        code = sanitize(c.get("code") or "")
        rewards = [r for r in (c.get("rewards") or []) if r and isinstance(r, str) and r.lower() != "free items"]
        if code:
            hits.append(CodeHit(code, "ennead", rewards or None))
    for c in data.get("inactive") or []:
        if not isinstance(c, dict):
            continue
        code = sanitize(c.get("code") or "")
        if code:
            hits.append(CodeHit(code, "ennead", None, expired=True))
    return hits


def parse_ogc(data, *, preserve_case: bool = False) -> list[CodeHit]:
    """Open Gacha Codes: [{"code": "...", "rewards": ["Astrite x50", ...]}]  (active only)."""
    hits: list[CodeHit] = []
    seen: set[str] = set()
    for c in data if isinstance(data, list) else []:
        if not isinstance(c, dict):
            continue
        raw = c.get("code") or ""
        code = exact_code(raw) if preserve_case else sanitize(raw)
        if not code or code in seen:
            continue
        seen.add(code)
        hits.append(CodeHit(code, "ogc", clean_reward_list(c.get("rewards") or []) or None))
    return drop_concatenations(hits)


def clean_reward_list(rewards: list) -> list[str]:
    """['Credit x50,000', 'Credit x50000', 'Unknown reward (77cb..._640...) x100'] -> ['Credit ×50,000']
    (Open Gacha Codes merges several scrapers: it repeats items and leaves unmapped icon hashes)."""
    out: list[str] = []
    seen: set[str] = set()
    for r in rewards:
        text = re.sub(r"\s+", " ", str(r or "")).strip()
        if not text or "File:" in text or re.match(r"unknown\s+(?:reward|item)", text, re.I):
            continue
        text = re.sub(r"\s[x×]\s?(?=[\d,]+$)", " ×", text)
        key = re.sub(r"[^a-z0-9]", "", text.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def parse_humbao(text: str) -> list[CodeHit]:
    """Hum-Bao/hoyoverse-codes: one redeem-validated code per line."""
    hits = []
    for line in (text or "").splitlines():
        code = sanitize(line.strip())
        if code and not line.lstrip().startswith("#"):
            hits.append(CodeHit(code, "humbao", None, verified=True))
    return hits


# ----------------------------------------------------------------------------- expiry dates
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_ISO_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T]+(\d{1,2}):(\d{2}))?")
_NAMED_DATE = re.compile(r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})(?:[, ]+(?:at\s+)?(\d{1,2}):(\d{2}))?")
_NO_EXPIRY = re.compile(r"(?:unknown|indef(?:inite)?|none|n/?a|tba|permanent|\?+|-+)\.?")
_EXPIRED_WORD = re.compile(r"(?:exp(?:ired)?|ended|invalid)\.?")
_WIKI_MARKUP = re.compile(r"<[^>]+>|'{2,3}")


def _us_dst(y: int, m: int, d: int, hh: int) -> bool:
    """US daylight time: 2nd Sunday of March 02:00 -> 1st Sunday of November 02:00 (local)."""
    def nth_sunday(month: int, n: int) -> int:
        return 1 + (6 - calendar.weekday(y, month, 1)) % 7 + 7 * (n - 1)
    return (3, nth_sunday(3, 2), 2) <= (m, d, hh) < (11, nth_sunday(11, 1), 2)


def _tz_offset(text: str, y: int, m: int, d: int, hh: int) -> float:
    if re.search(r"\bPDT\b", text):
        return -7
    if re.search(r"\bPST\b", text):
        return -8
    if re.search(r"\bPT\b|Pacific", text, re.I):
        return -7 if _us_dst(y, m, d, hh) else -8
    if re.search(r"\bE[DS]?T\b|Eastern", text):
        return -4 if _us_dst(y, m, d, hh) else -5
    off = re.search(r"\b(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?", text)
    if off:
        sign = 1 if off.group(1) == "+" else -1
        return sign * (int(off.group(2)) + int(off.group(3) or 0) / 60)
    return 0.0                                  # the wiki tables say "All times ... are UTC"


def looks_like_expiry(text: str) -> bool:
    t = _WIKI_MARKUP.sub(" ", text or "").strip().lower()
    return bool(_ISO_DATE.search(t) or _NAMED_DATE.search(t) or _NO_EXPIRY.fullmatch(t)
                or _EXPIRED_WORD.fullmatch(t))


def parse_expiry(text: str, now: float | None = None) -> tuple[bool, int | None]:
    """'2026-09-21' / '2025-08-03 23:59' / 'September 21, 2026 08:59 (PT)' / 'unknown' / 'exp'
    -> (expired?, valid-until unix time or None). A bare date means the END of that day."""
    now = time.time() if now is None else now
    t = _WIKI_MARKUP.sub(" ", text or "").strip()
    low = t.lower()
    if not t or _NO_EXPIRY.fullmatch(low):
        return False, None
    if _EXPIRED_WORD.fullmatch(low):
        return True, None
    m = _ISO_DATE.search(t)
    if m:
        y, mo, d = int(m[1]), int(m[2]), int(m[3])
        hh, mi = (int(m[4]), int(m[5])) if m[4] else (23, 59)
    else:
        m = _NAMED_DATE.search(t)
        if not m or m[1][:3].lower() not in _MONTHS:
            return False, None
        y, mo, d = int(m[3]), _MONTHS[m[1][:3].lower()], int(m[2])
        hh, mi = (int(m[4]), int(m[5])) if m[4] else (23, 59)
    if not (2020 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31 and 0 <= hh <= 23 and 0 <= mi <= 59):
        return False, None
    ts = int(calendar.timegm((y, mo, d, hh, mi, 59, 0, 0, 0)) - _tz_offset(t, y, mo, d, hh) * 3600)
    return ts <= now, ts


# ----------------------------------------------------------------------------- fandom wikitext
_NAMED_FIELD = re.compile(r"^\s*[A-Za-z_][\w ]*=")
_LIST_TEMPLATE = re.compile(r"\{\{\s*(?:Item|Card)\s+List\s*\|([^|}]+)", re.I)


def _templates(wikitext: str, name_re: str):
    """(position, body) of every {{Name|...}} template. Nested templates such as
    {{Item List|...}} stay inside the body (a plain regex would stop at their closing braces)."""
    for m in re.finditer(r"\{\{\s*(?:" + name_re + r")\s*\|", wikitext, re.I):
        depth, i = 1, m.end()
        while i < len(wikitext) and depth:
            if wikitext.startswith("{{", i):
                depth, i = depth + 1, i + 2
            elif wikitext.startswith("}}", i):
                depth, i = depth - 1, i + 2
            else:
                i += 1
        if depth == 0:
            yield m.start(), wikitext[m.end():i - 2]


def _split_top(body: str) -> list[str]:
    """Split template fields on '|' that are not inside {{...}} or [[...]]."""
    out, cur, depth, i = [], [], 0, 0
    while i < len(body):
        two = body[i:i + 2]
        if two in ("{{", "[["):
            depth, i = depth + 1, i + 2
            cur.append(two)
            continue
        if two in ("}}", "]]"):
            depth, i = max(0, depth - 1), i + 2
            cur.append(two)
            continue
        if body[i] == "|" and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(body[i])
        i += 1
    out.append("".join(cur))
    return [x.strip() for x in out]


def _wiki_rewards(fields: list[str]) -> str | None:
    for f in fields:
        m = _LIST_TEMPLATE.search(f)
        if m:
            return m.group(1).strip()
    for f in fields:
        if re.search(r"[A-Za-z][^*|]*\*\s*[\d,]+", f) and "{{" not in f and "=" not in f:
            return f.strip()
    return None


def parse_fandom(data: dict, now: float | None = None) -> list[CodeHit]:
    """Fandom wiki code tables (MediaWiki API wikitext).

    * template rows: {{Code Row|CODE[;CODE2...]|server|rewards|discovered|valid-until}} (Genshin)
      and {{Redemption Code Row|CODE|ref=...|server|{{Item List|...}}|discovered|valid-until}}
      (Star Rail / ZZZ). Several codes may share one row.
    * plain wikitable rows (Wuthering Waves): |CODE||server||{{Card List|...}} ... Valid until: <date>
    A row is EXPIRED when it sits under an Expired heading / comment, says 'exp', or its
    valid-until date has passed. Wiki editors often leave dead livestream codes under
    'Active' for days, so the date is what counts."""
    now = time.time() if now is None else now
    if not isinstance(data, dict):
        return []
    query = data.get("query")
    pages = query.get("pages") if isinstance(query, dict) else None
    wikitext = ""
    for page in (pages.values() if isinstance(pages, dict) else ()):
        if not isinstance(page, dict):
            continue
        revs = page.get("revisions") or []
        if revs and isinstance(revs[0], dict):
            slots = revs[0].get("slots")
            main_slot = slots.get("main") if isinstance(slots, dict) else None
            wikitext = (main_slot.get("*") if isinstance(main_slot, dict) else None) or revs[0].get("*") or ""
            break
    if not isinstance(wikitext, str) or not wikitext:
        return []
    # MediaWiki ignores comments even between a template name and its pipe.
    # Keep only explicit legacy status markers; editor examples, commented-out
    # rows and headings are not published codes or expiry evidence.
    wikitext = re.sub(
        r"<!--.*?(?:-->|$)",
        lambda match: match[0] if re.fullmatch(r"<!--\s*(?:active|expired)(?:\s+codes?)?\s*-->", match[0], re.I) else "",
        wikitext, flags=re.S,
    )
    hits: list[CodeHit] = []

    # 1) template rows, honoring <!-- active --> / <!-- expired --> comments and headings
    markers = sorted(
        [(m.start(), "expired" not in m.group(0).lower()) for m in
         re.finditer(r"<!--[^>]*?(active|expired)[^>]*?-->", wikitext, re.I)]
        # (?m)^ not \n: the API returns the page from its first byte, so a page whose very
        # first line is "==Expired Codes==" has no newline in front of it -- the old anchor
        # skipped it and every dead code on that page was read as ACTIVE.
        + [(m.start(), not re.search(r"expired|inactive|invalid", m.group(0), re.I)) for m in
           re.finditer(r"(?m)^=+[^=\n]*(?:active|expired|inactive|invalid)[^=\n]*=+",
                       wikitext, re.I)])
    active = True
    for pos, body in _templates(wikitext, r"(?:Redemption\s+)?Code\s+Row"):
        while markers and markers[0][0] < pos:
            active = markers.pop(0)[1]
        fields = _split_top(body)
        named = {k.strip().lower(): v.strip() for k, _, v in
                 (f.partition("=") for f in fields if _NAMED_FIELD.match(f))}
        positional = [f for f in fields if not _NAMED_FIELD.match(f)]
        if not positional or named.get("notacode", "").lower() == "yes":
            continue
        if any(f.strip().upper() == "CN" for f in positional[1:3]):
            continue                                          # China-only code
        codes = [c for c in (sanitize(x) for x in re.split(r"[;,/]", positional[0])) if c]
        if not codes:
            continue
        # fields: code | server | rewards | discovered | valid-until. Only the 5th field is an expiry:
        # when editors leave it out, the last field is the DISCOVERED date, which must not expire a code.
        tail = next((named[k] for k in ("expiry", "expires", "valid", "until", "end") if named.get(k)),
                    positional[4] if len(positional) > 4 else "")
        date_expired, valid_until = parse_expiry(tail, now) if looks_like_expiry(tail) else (False, None)
        flagged = any(named.get(k, "").lower() in ("yes", "true", "1") for k in ("expired", "ended"))
        rewards = _wiki_rewards(fields)
        for code in codes:
            hits.append(CodeHit(code, "fandom", rewards, expired=(not active) or date_expired or flagged,
                                expires_at=valid_until))

    # 2) plain wikitable rows (Wuthering Waves page — strictly inside {| ... |} wikitables so
    # top-of-page {{Terminology Infobox | ...}} templates never emit fake codes)
    if not hits:
        heading = re.search(r"(?m)^=+\s*(?:Expired|Inactive|Invalid)\b[^\n]*", wikitext, re.I)
        expired_from = heading.start() if heading else len(wikitext)
        for tbl in re.finditer(r"\{\|.*?\|\}", wikitext, re.S):
            offset = tbl.start()
            for chunk in re.split(r"(\n\|-|\n\|\})", tbl.group(0)):
                pos, offset = offset, offset + len(chunk)
                m = re.search(r"(?m)^\|(?![-}+])([^\n]*)", chunk)
                if not m:
                    continue
                cleaned = re.sub(r"<ref\b[^>]*>.*?</ref>", "", m.group(1), flags=re.I | re.S)
                cleaned = re.sub(r"\{\{\s*(?:Code|Copy|Tt)\s*\|\s*([A-Za-z0-9]+)(?:\|[^}]*)?\}\}",
                                 r"\1", cleaned, flags=re.I)
                cell0 = cleaned.split("||", 1)[0].rsplit("|", 1)[-1]
                raw = re.sub(r"'{2,3}|<[^>]+>|\[\[|\]\]", "", cell0).strip(" *")
                if not re.fullmatch(r"[A-Z0-9]{5,20}", raw):     # headers, templates, prose
                    continue
                code = sanitize(raw)
                if not code:
                    continue
                until = re.search(r"Valid\s+until:?\s*(.+?)(?:'{2,3}|\n|$)", chunk, re.I)
                date_expired, valid_until = parse_expiry(until.group(1), now) if until else (False, None)
                hits.append(CodeHit(code, "fandom", _wiki_rewards([chunk]),
                                    expired=pos >= expired_from or date_expired, expires_at=valid_until))
    return hits


def parse_wikigg_wuwa(data: dict, now: float | None = None) -> list[CodeHit] | None:
    """Reviewed WuWa community MediaWiki endpoint; malformed/missing is unavailable.

    Reuse the existing wikitext row/expiry parser, but never label wiki.gg as Fandom
    or in-game validated. The two community mirrors do not imply independence.
    """
    if not isinstance(data, dict) or "error" in data:
        return None
    query = data.get("query")
    pages = query.get("pages") if isinstance(query, dict) else None
    if not isinstance(pages, dict) or len(pages) != 1:
        return None
    page = next(iter(pages.values()))
    if (not isinstance(page, dict) or "missing" in page or "invalid" in page
            or type(page.get("ns")) is not int or page["ns"] != 0 or page.get("title") != "Redemption Code"
            or type(page.get("pageid")) is not int or page["pageid"] <= 0):
        return None
    revisions = page.get("revisions")
    if not isinstance(revisions, list) or len(revisions) != 1 or not isinstance(revisions[0], dict):
        return None
    revision = revisions[0]
    slots = revision.get("slots")
    slot = slots.get("main") if isinstance(slots, dict) else None
    if (not isinstance(slot, dict) or slot.get("contentmodel") != "wikitext"
            or not isinstance(slot.get("*"), str) or not 0 < len(slot["*"]) <= 512 * 1024
            or type(revision.get("revid")) is not int or revision["revid"] <= 0
            or _iso_timestamp(revision.get("timestamp")) is None):
        return None
    text = slot["*"]
    if not all(re.search(r"(?mi)^=+\s*" + heading + r"\s*=+\s*$", text) for heading in ("Active", "Expired")):
        return None
    hits = parse_fandom(data, now)
    if not hits:
        return None  # do not turn changed layout/challenge/empty scrape into an empty vote
    return [replace(hit, source="wiki.gg", origin="fandom", url=WIKIGG_WUWA_PAGE) for hit in hits]


def parse_codehub(data: dict, slug: str) -> list[CodeHit]:
    """PromoGacha's data/codes.json is an AGGREGATOR: every entry names where it was copied
    from (hoyo-codes = seria, Fandom Wiki) and entries are never removed. It therefore only
    retains that upstream attribution, but is not current-activity evidence on its own:
    foundAt is discovery time, not expiry or last verification. Admission checks
    require a current non-Reddit peer; absence does not fabricate an expired report."""
    if not isinstance(data, dict):
        return []
    hits = []
    for c in data.get("codes") or []:
        if not isinstance(c, dict) or c.get("game") != slug:
            continue
        code = sanitize(c.get("code") or "")
        if not code:
            continue
        src_obj = c.get("source")
        upstream = str((src_obj.get("name") if isinstance(src_obj, dict) else None) or "").lower()
        # Same rule for every known upstream, so a copy can never be counted as a SECOND
        # independent source: hoyo-codes = seria, a wiki = fandom, Open Gacha Codes /
        # api.ennead.cc = ennead (ogc and ennead are already one family).
        origin = "seria" if "hoyo-codes" in upstream or "seria" in upstream else (
            "fandom" if "fandom" in upstream or "wiki" in upstream else (
                "ennead" if "ennead" in upstream or "open gacha" in upstream
                or "ogc" in upstream else ""))
        hits.append(CodeHit(code, "codehub", c.get("reward") or None, origin=origin))
    return hits


_TR = re.compile(r"<tr\b([^>]*)>(.*?)</tr>", re.I | re.S)
_TD = re.compile(r"<td\b[^>]*>(.*?)</td>", re.I | re.S)
_LI = re.compile(r"<li\b[^>]*>(.*?)</li>", re.I | re.S)
_TAGS = re.compile(r"<[^>]+>")


def parse_wuthering_gg(html: str) -> list[CodeHit]:
    """wuthering.gg/codes table rows: code | COPY button (active) or 'Expired' badge | rewards."""
    hits: list[CodeHit] = []
    seen: set[str] = set()
    for attrs, body in _TR.findall(html or ""):
        cells = _TD.findall(body)
        if len(cells) < 2:
            continue
        code = sanitize(_TAGS.sub("", cells[0]).strip())
        if not code or code in seen:
            continue
        row_text = _TAGS.sub(" ", body)
        cls = (re.search(r'class\s*=\s*"([^"]*)"', attrs) or [None, ""])[1].lower()
        if "expired" in cls or re.search(r"\bexpired\b", row_text, re.I):
            expired = True
        elif "active" in cls or re.search(r"\bcopy\b", row_text, re.I):
            expired = False
        else:
            continue                                      # unknown status -> ignore
        seen.add(code)
        rewards = None
        if not expired and len(cells) >= 3:
            items = [re.sub(r"\s+", " ", _TAGS.sub("", li)).strip() for li in _LI.findall(cells[2])]
            rewards = [i for i in items if i] or None
        hits.append(CodeHit(code, "wuthering.gg", rewards, expired=expired))
    return hits


_CODE_CONTEXT = re.compile(r"(?:redemption|redeem|promo|gift|exchange)\s*codes?|\bcodes?\s*[:：]|\bcode\s*>>", re.I)
_TOKEN = re.compile(r"(?<![#@/\w.])([A-Z0-9]{6,20})(?![\w/.])")
_STOP = {
    "YOUTUBE", "TWITCH", "TIKTOK", "HOYOVERSE", "HOYOLAB", "VERSION", "SPECIAL", "PROGRAM",
    "BROADCAST", "PREVIEW", "OFFICIAL", "LIVESTREAM", "REDEEM", "REDEMPTION", "EXPIRE", "EXPIRES",
    "REWARDS", "PRIMOGEMS", "POLYCHROME", "ASTRITE", "GENSHIN", "HONKAI", "ZENLESS", "WUTHERING",
    "WAVES", "ANANTA", "IMPORTANT", "REMINDER", "UPDATE", "ANNIVERSARY", "CONGRATULATIONS",
    "NETEASE", "NEXUS", "ANIMA", "TRAILER", "TEASER", "GIVEAWAY", "WINNERS",
}


def extract_codes_from_text(text: str) -> list[str]:
    """Codes from an OFFICIAL post. Requires explicit code wording; tokens must follow it
    within 400 chars, be ALL-CAPS/digits (6-20), not hashtags/URLs/stop-words."""
    m = _CODE_CONTEXT.search(text or "")
    if not m:
        return []
    window = text[m.start(): m.start() + 400]
    explicit = bool(re.search(r"redemption\s+codes?|redeem\s+codes?", text, re.I))
    out: list[str] = []
    for tok in _TOKEN.findall(window):
        if tok in _STOP or tok in JUNK_CODES or not re.search(r"[A-Z]", tok) or tok.isdigit():
            continue
        if not explicit and not re.search(r"\d", tok):
            continue
        if tok not in out:
            out.append(tok)
    return out[:10]


_SOCIAL_CODE_QUALIFIER = (
    r"(?:redeem|redemption|promo|promotional|gift|exchange|launch|"
    r"live\s*stream|stream|special\s+(?:preview\s+)?program|special\s+broadcast|"
    r"version\s+preview(?:\s+program)?|preview|active|working|new)"
)
_SOCIAL_LABEL = re.compile(
    rf"(?i)^(?:[-*•✦]\s*)?(?:new\s+)?(?:{_SOCIAL_CODE_QUALIFIER}\s+)?codes?\s*[:：-]\s*(.*)$"
)
_SOCIAL_TOKEN = re.compile(r"^[`*\"]*\s*([A-Za-z0-9]{5,20})\s*[`*\"]*$")
_SOCIAL_HEADING = re.compile(
    rf"(?i)^(?:▼\s*//\s*)?(?:here\s+(?:are|is)\s+)?(?:the\s+|all\s+|today['’]s\s+)?"
    rf"(?:(?:nte|endfield|arknights\s*:?\s*endfield|neverness\s+to\s+everness)\s+)?"
    rf"(?:v(?:ersion)?\s*\d{{1,2}}\.\d{{1,2}}\s+|\d{{1,2}}\.\d{{1,2}}\s+)?"
    rf"{_SOCIAL_CODE_QUALIFIER}\s+codes?\s*:?$"
)


def extract_exact_social_codes(text: str) -> list[str]:
    """Extract only explicitly labelled tokens or consecutive lines below a codes heading.

    Preserve case; never turn prose, URLs or punctuation into a code. This intentionally
    misses image-only and ambiguously formatted posts. An explicit expired notice is ignored.
    """
    text = text or ""
    if re.search(r"\b(?:expired|no longer (?:works?|valid)|invalid codes?)\b", text, re.I):
        return []
    out = []
    in_list = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        label = _SOCIAL_LABEL.fullmatch(line)
        if _SOCIAL_HEADING.fullmatch(line):
            in_list = True
            continue
        if label:
            value = label.group(1).strip()
            in_list = not value
        elif in_list:
            value = re.sub(r"^(?:[-*•✦]|\d+[.)])\s*", "", line)
        else:
            continue
        if not value:
            continue
        match = _SOCIAL_TOKEN.fullmatch(value)
        if not match:
            in_list = False
            continue
        code = exact_code(match.group(1))
        if (not code or code.upper() in _STOP or
                not (code.isupper() or re.search(r"\d", code) or sum(c.isupper() for c in code) >= 2)):
            in_list = False
            continue
        if code not in out:
            out.append(code)
    return out[:10]


_REDDIT_STREAM_PREFIX = (
    r"(?:preview(?:\s+special\s+program)?|special\s+(?:preview\s+)?program|"
    r"special\s+broadcast|version\s+preview(?:\s+program)?|live\s*stream|stream|launch)"
)
_REDDIT_LIST_TITLE = re.compile(
    rf"(?i)^(?:(?:(?:nte|endfield|arknights\s*:?\s*endfield|neverness\s+to\s+everness)\s+)?"
    rf"(?:today['’]s\s+|new\s+|latest\s+)?"
    rf"(?:(?:(?:v(?:ersion)?\s*)?\d{{1,2}}\.\d{{1,2}}\s+)?(?:{_REDDIT_STREAM_PREFIX}\s+)?(?:new\s+)?{_SOCIAL_CODE_QUALIFIER}|"
    rf"(?:v(?:ersion)?\s*)?\d{{1,2}}\.\d{{1,2}}(?:\s+{_REDDIT_STREAM_PREFIX})?|"
    rf"{_REDDIT_STREAM_PREFIX})\s+codes?\s*[!.]?|"
    rf"all(?:\s+\d+)?\s+(?:currently\s+)?(?:active|working)\s+codes?(?:\s+to\s+redeem)?\s*[!.]?)$"
)
_REDDIT_NEW_CODE_REWARD_TITLE = re.compile(
    r"(?i)^new\s+code\s*[-:：]\s*([A-Za-z0-9]{5,20})\s+for\s+\d[^\n]{0,100}$"
)


def extract_reddit_code_candidates(title: str, body: str) -> list[str]:
    """Bounded community code patterns; results remain unverified, never official votes.

    A real NTE title can be '1.5 Preview Redeem Codes' followed by bare code lines;
    an Endfield post can say 'New code: **TOKEN**'. Do not mine arbitrary prose,
    comments, links, image text, questions, or mixed/expired lists.
    """
    title, body = (title or "").strip(), (body or "").strip()
    text = f"{title}\n{body}"
    if (len(text) > 100_000 or re.search(r"\b(?:expired|no longer (?:works?|valid)|invalid codes?)\b", text, re.I)
            or re.search(r"(?i)(?:\?|\b(?:can(?:not|'t)|not working|does(?:n't| not) work|help)\b)", title)):
        return []
    labelled = extract_exact_social_codes(text)
    reward_title = _REDDIT_NEW_CODE_REWARD_TITLE.fullmatch(title)
    if reward_title:
        code = exact_code(reward_title.group(1))
        if code and code.upper() not in _STOP and (code.isupper() or re.search(r"\d", code)
                                                   or sum(c.isupper() for c in code) >= 2):
            labelled = list(dict.fromkeys([code, *labelled]))[:10]
    if not _REDDIT_LIST_TITLE.fullmatch(title):
        return labelled
    candidates, intro = [], 0
    for line in body.splitlines():
        value = re.sub(r"^(?:[-*•✦]|\d+[.)])\s+", "", line.strip())
        if not value:
            continue
        match = _SOCIAL_TOKEN.fullmatch(value)
        code = exact_code(match.group(1)) if match else ""
        if code and code.upper() not in _STOP and (code.isupper() or re.search(r"\d", code)
                                                   or sum(c.isupper() for c in code) >= 2):
            candidates.append(code)
            if len(candidates) == 10:
                break
        elif candidates:
            break
        else:
            intro += 1
            if intro > 3:
                break
    # A lone token following prose is too ambiguous; a pure one-line body is fine.
    if len(candidates) >= 2 or (len(candidates) == 1 and intro == 0):
        return list(dict.fromkeys(labelled + candidates))[:10]
    return labelled


def _strict_zoned_expiry(text: str, now: float) -> tuple[bool, int | None]:
    """Parse a single unambiguous 24-hour date and UTC/GMT offset, or reject it."""
    dates = list(_ISO_DATE.finditer(text)) + list(_NAMED_DATE.finditer(text))
    zones = list(re.finditer(r"\b(?:UTC|GMT)(?:\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?)?\b", text, re.I))
    if (len(dates) != 1 or len(zones) != 1 or re.search(
            r"\b(?:AM|PM|PST|PDT|PT|EST|EDT|ET|Pacific|Eastern)\b", text, re.I)):
        return True, None
    zone = zones[0]
    if re.match(r"\s*[+\-:]", text[zone.end():]):
        return True, None  # malformed or truncated offset, not plain UTC
    if zone.group(2) and (int(zone.group(2)) > 14 or int(zone.group(3) or 0) > 59
                          or (int(zone.group(2)) == 14 and int(zone.group(3) or 0))):
        return True, None
    date = dates[0]
    try:
        if date.re is _ISO_DATE:
            y, month, day = map(int, date.group(1, 2, 3))
        else:
            y, month, day = int(date[3]), _MONTHS[date[1][:3].lower()], int(date[2])
        if not date[4]:
            return True, None  # do not invent a date-only end-of-day convention
        hh, minute = int(date[4]), int(date[5])
        if not 2020 <= y <= 2100:
            return True, None
        datetime(y, month, day, hh, minute)
    except (ValueError, KeyError):
        return True, None
    offset = 0
    if zone.group(2):
        offset = (int(zone.group(2)) * 60 + int(zone.group(3) or 0)) * (1 if zone.group(1) == "+" else -1)
    until = int(calendar.timegm((y, month, day, hh, minute, 59, 0, 0, 0)) - offset * 60)
    return until <= now, until


def _endfield_redemption_period(text: str, now: float) -> tuple[bool, int | None]:
    """Recognize GRYPHLINE's two equivalent server windows, never infer a region."""
    sections = re.findall(r"(?im)^\s*(?:▼\s*//\s*)?Redemption Time\s*$", text)
    if len(sections) != 1:
        return True, None
    header = re.search(r"(?im)^\s*(?:▼\s*//\s*)?Redemption Time\s*$", text)
    lines = [line.strip() for line in text[header.end():].splitlines() if line.strip()]
    if len(lines) < 2:
        return True, None
    pattern = (r"(?i)^(Asia Server|Americas\s*/\s*Europe Server):\s*"
               r"(.+?)\s*[–—-]\s*(.+?)\s*\((UTC[+-]\d{1,2}(?::\d{2})?)\)\s*$")
    # Any additional server window could have different eligibility or timing.
    for line in lines[2:]:
        if re.match(r"^(?:▼\s*//|#{1,3}\s)", line):
            break
        if re.search(r"(?i)\bserver\s*:", line):
            return True, None
    rows = [re.fullmatch(pattern, line) for line in lines[:2]]
    if not all(rows) or {r.group(1).lower().replace(" ", "") for r in rows} != {
            "asiaserver", "americas/europeserver"}:
        return True, None
    starts, ends = [], []
    for row in rows:
        _, start = _strict_zoned_expiry(row.group(2) + " " + row.group(4), now)
        _, end = _strict_zoned_expiry(row.group(3) + " " + row.group(4), now)
        if start is None or end is None or end <= start:
            return True, None
        starts.append(start - 59)  # start of the stated minute; deadlines include its last second
        ends.append(end)
    if len(set(starts)) != 1 or len(set(ends)) != 1 or now < starts[0]:
        return True, None
    return ends[0] <= now, ends[0]


def unsupported_social_restriction(text: str, game: str, code: str) -> bool:
    """Only ENDFIELD4PC's explicit PC restriction has a supported card label."""
    text = text or ""
    other = re.search(
        r"\b(?:region[- ](?:locked|only)|server[- ](?:locked|only)|"
        r"(?:mobile|Android|iOS|PS5|Asia|Europe|Americas?|NA|EU|CN)(?:\s+(?:region|server))?\s+(?:only|exclusive)|"
        r"only\s+(?:available|valid|redeemable)\s+(?:in|on|for)|"
        r"(?:only|exclusive)\s+(?:available\s+|valid\s+|redeemable\s+)?(?:in|on|for|to)\s+"
        r"(?:the\s+)?(?:mobile|Android|iOS|PS5|Asia|Europe|Americas?|NA|EU|CN))\b", text, re.I)
    if other:
        return True
    pc = re.search(r"\b(?:PC\s+(?:only|exclusive)|(?:only|exclusive)\s+(?:on|for|to)\s+(?:the\s+)?PC)\b", text, re.I)
    return bool(pc) and not (game == "endfield" and code == "ENDFIELD4PC")


def _yearless_social_expiry(value: str, now: float, published_ts) -> tuple[bool, int | None]:
    """Resolve a narrowly shaped yearless deadline from the post date, not today's date.

    Only a deadline from publication through 180 days later is supported. If the post
    date, time zone or range is ambiguous, treat it as unavailable rather than guessing.
    """
    match = re.fullmatch(
        r"\s*:?\s*([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(?:at\s+)?(\d{1,2}):(\d{2})\s*"
        r"\(((?:UTC|GMT)(?:[+-]\d{1,2}(?::\d{2})?)?)\)\s*[.!]?\s*", value, re.I)
    if not match or type(published_ts) not in (int, float) or not 0 < published_ts <= now + 3600:
        return True, None
    try:
        year = datetime.fromtimestamp(published_ts, timezone.utc).year
    except (ValueError, OverflowError, OSError):
        return True, None
    deadlines = []
    for candidate in (year, year + 1):
        date = f"{match[1]} {match[2]}, {candidate} {match[3]}:{match[4]} {match[5]}"
        _, until = _strict_zoned_expiry(date, now)
        if until is not None and published_ts <= until <= published_ts + 180 * 86400:
            deadlines.append(until)
    if len(deadlines) != 1:
        return True, None
    return deadlines[0] <= now, deadlines[0]


def social_expiry(text: str, now: float, published_ts=None) -> tuple[bool, int | None]:
    """Require a parseable explicitly zoned deadline; bounded year inference needs a post date."""
    text = text or ""
    if re.search(r"(?i)\bredemption\s+time\b", text):
        # Other kinds of end date mixed with server windows remain ambiguous.
        if re.search(r"(?i)\b(?:expires?|expir(?:ation|y)|deadline|valid (?:until|through|to)|"
                     r"available until|redeem (?:before|by)|ends?)\b", text):
            return True, None
        return _endfield_redemption_period(text, now)
    matches = list(re.finditer(
        r"(?i)\b(?:expires?|expir(?:ation|y)|deadline|valid (?:until|through|to)|available until|"
        r"redeem (?:before|by)|ends?)\b([^\n]{0,120})", text))
    if not matches:
        return False, None
    if len(matches) != 1:
        return True, None
    value = matches[0].group(1)
    result = _strict_zoned_expiry(value, now)
    return result if result[1] is not None else _yearless_social_expiry(value, now, published_ts)


def parse_nte_fandom(data, now: float | None = None) -> list[CodeHit] | None:
    """Strict NTE wiki table reader. An old/undated revision is unavailable, not empty."""
    now = time.time() if now is None else now
    try:
        pages = data["query"]["pages"]
        if not isinstance(pages, dict) or len(pages) != 1:
            return None
        page = next(iter(pages.values()))
        rev = page["revisions"][0]
        modified = _iso_timestamp(rev["timestamp"])
        text = rev["slots"]["main"]["*"]
    except (TypeError, KeyError, IndexError, StopIteration):
        return None
    if modified is None or modified > now + 3600 or now - modified > 7 * 86400 or not isinstance(text, str):
        return None
    headings = list(re.finditer(r"(?mi)^==\s*(Active|Expired) Codes\s*==\s*$", text))
    if len(headings) != 2 or [m.group(1).lower() for m in headings] != ["active", "expired"]:
        return None
    hits, seen = [], set()
    for index, heading in enumerate(headings):
        segment = text[heading.end():headings[index + 1].start() if index + 1 < len(headings) else len(text)]
        table = re.search(r"\{\|[^\n]*\n(.*?)\n\|\}", segment, re.S)
        if not table:
            return None
        for row in re.split(r"(?m)^\|-\s*$", table.group(1))[1:]:
            lines = [line[1:].strip() for line in row.splitlines() if line.startswith("|")]
            cells = []
            for line in lines:
                # Double pipes separate table cells, but template pipes do not.
                cells.extend(re.split(r"\|\|", line))
            if len(cells) != 4:
                return None
            raw = re.sub(r"^'{2,3}|'{2,3}$", "", cells[0].strip()).strip()
            code = exact_code(raw)
            flag = cells[3].strip().lower()
            if not code or code in seen or flag not in {"yes", "no"}:
                return None
            seen.add(code)
            expiry = cells[2].strip()
            if expiry and not looks_like_expiry(expiry):
                return None
            if (_ISO_DATE.search(expiry) or _NAMED_DATE.search(expiry)) and not re.search(r"\b(?:UTC|GMT)\b", expiry, re.I):
                return None  # the NTE wiki does not establish a default time zone
            if _ISO_DATE.search(expiry) or _NAMED_DATE.search(expiry):
                expired, until = _strict_zoned_expiry(expiry, now)
                if until is None:
                    return None
            else:
                expired, until = parse_expiry(expiry.upper(), now)
            hits.append(CodeHit(code, "fandom", _wiki_rewards([cells[1]]),
                                expired=index == 1 or flag == "yes" or expired, expires_at=until,
                                url="https://neverness-to-everness.fandom.com/wiki/Redemption_Codes"))
    return hits


GACHAFEED = "https://gachafeed.moe/{}/codes/"
GACHAFEED_GAMES = {"nte", "endfield", "silverpalace", "genshin", "hsr", "zzz", "wuwa"}
NTEBUILD = "https://www.ntebuild.com/codes"
# Observed publisher navigation, not generated slugs. ZZZ coverage exists but its
# sampled page is stale, so do not enable it or weaken the seven-day freshness gate.
PRYDWEN_URLS = {
    "genshin": "https://www.prydwen.gg/genshin-impact/codes",
    "starrail": "https://www.prydwen.gg/star-rail/codes",
    "wuwa": "https://www.prydwen.gg/wuthering-waves/codes",
    "nte": "https://www.prydwen.gg/neverness-to-everness/codes",
    "endfield": "https://www.prydwen.gg/arknights-endfield/codes",
    "silverpalace": "https://www.prydwen.gg/silver-palace/codes",
}
PRYDWEN_NTE = PRYDWEN_URLS["nte"]


def _tracker_code(value, game: str) -> str:
    """Match established-game ledger casing; retain NTE/Endfield/Silver exact tokens."""
    code = exact_code(value)
    return code.upper() if game in {"genshin", "hsr", "starrail", "zzz", "wuwa"} else code


def _iso_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return int(parsed.timestamp()) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


class _PrydwenActive(HTMLParser):
    """Recognize only the public active/program/livestream card sections and update-date marker."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.dates = []
        self.program_deadlines = []
        self.sections = 0
        self.livestream_sections = 0
        self.section_kind = ""
        self.depth = 0
        self.edited = False
        self.in_card = False
        self.reward_depth = 0
        self.reward_parts: list[str] = []
        self.rows = []
        self.invalid = False

    def handle_starttag(self, tag, attrs):
        names = [key for key, _ in attrs]
        if len(set(names)) != len(names):
            self.invalid = True
        data = dict(attrs)
        classes = (data.get("class") or "").split()
        if tag == "p" and "codes-edited" in classes:
            self.edited = True
        if tag == "p" and "program-expiration" in classes:
            raw_deadline = data.get("data-program-deadline")
            if raw_deadline:
                self.program_deadlines.append(raw_deadline)
        if tag == "time" and self.edited:
            self.dates.append(data.get("datetime"))
        if tag == "div":
            if self.depth:
                self.depth += 1
            elif data.get("id") == "active-code-list":
                self.sections += 1
                self.section_kind = "general"
                self.depth = 1
            elif data.get("id") in {"program-code-list", "livestream-code-list"}:
                self.livestream_sections += 1
                self.section_kind = "livestream"
                self.depth = 1
        if tag == "article" and self.depth:
            if "code-card" not in classes or self.in_card:
                self.invalid = True
            rewards: list[str] = []
            self.rows.append((self.section_kind, data, rewards))
            self.in_card = True
            self.reward_depth = 0
            self.reward_parts = []
            if len(self.rows) > 100:
                self.invalid = True
        if tag == "span" and self.in_card:
            if self.reward_depth:
                self.reward_depth += 1
            elif "code-reward" in classes:
                self.reward_depth = 1
                self.reward_parts = []

    def handle_data(self, text):
        if self.reward_depth:
            self.reward_parts.append(text)

    def handle_endtag(self, tag):
        if tag == "p" and self.edited:
            self.edited = False
        if tag == "span" and self.reward_depth:
            self.reward_depth -= 1
            if not self.reward_depth and self.rows:
                cleaned = re.sub(r"×\s+(?=\d)", "×", " ".join("".join(self.reward_parts).split()))
                self.reward_parts = []
                if cleaned:
                    if len(cleaned) > 200 or len(self.rows[-1][2]) >= 20:
                        self.invalid = True
                    else:
                        self.rows[-1][2].append(cleaned)
        if tag == "article" and self.in_card:
            if self.reward_depth:
                self.invalid = True
            self.in_card = False
            self.reward_depth = 0
            self.reward_parts = []
        if tag == "div" and self.depth:
            self.depth -= 1
            if not self.depth:
                if self.in_card:
                    self.invalid = True
                self.section_kind = ""


_PrydwenNteActive = _PrydwenActive


def parse_prydwen(page: str, game: str, now: float | None = None) -> list[CodeHit] | None:
    """Fresh, explicitly active cards only; all tracker ancestry remains unverified."""
    if game not in PRYDWEN_URLS or not isinstance(page, str) or len(page) > 2 * 1024 * 1024:
        return None
    url = PRYDWEN_URLS[game]
    now = time.time() if now is None else now
    parser = _PrydwenActive()
    try:
        parser.feed(page)
        parser.close()
    except (ValueError, AssertionError, RecursionError):
        return None
    if (parser.invalid or parser.sections != 1 or parser.livestream_sections > 1
            or parser.depth or parser.in_card or len(parser.dates) != 1
            or len(set(parser.program_deadlines)) > 1):
        return None
    program_until = None
    if parser.program_deadlines:
        program_until = _iso_timestamp(parser.program_deadlines[0])
        if program_until is None:
            return None
    date = parser.dates[0]
    if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return None
    try:
        updated = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
    if updated > now or now - updated > 7 * 86400:
        return None
    hits, seen = [], set()
    for section_kind, row, rewards in parser.rows:
        code = _tracker_code(row.get("data-code"), game)
        if section_kind == "livestream":
            if (not code or code in seen or row.get("data-code-group") not in {"program", "livestream", "general"}
                    or row.get("data-state") not in {"active", "expired"}
                    or row.get("data-manually-expired") not in {"false", "true"}):
                return None
            raw_until = row.get("data-expires-at")
            until = _iso_timestamp(raw_until) if raw_until else program_until
            if raw_until and until is None:
                return None
            seen.add(code)
            is_expired = (row.get("data-state") == "expired" or row.get("data-manually-expired") == "true"
                          or bool(until and until <= now))
            hits.append(CodeHit(code, "prydwen", rewards or None, url=url, expired=is_expired, expires_at=until))
            continue
        if (not code or code in seen or row.get("data-code-group") != "general"
                or row.get("data-state") != "active" or row.get("data-manually-expired") != "false"):
            return None
        seen.add(code)
        raw_until = row.get("data-expires-at")
        until = _iso_timestamp(raw_until) if raw_until else None
        if raw_until and until is None:
            return None
        hits.append(CodeHit(code, "prydwen", rewards or None, url=url,
                            expired=bool(until and until <= now), expires_at=until))
    return hits


def parse_prydwen_nte(page: str, now: float | None = None) -> list[CodeHit] | None:
    return parse_prydwen(page, "nte", now)


def parse_gachafeed(page: str, game: str, now: float | None = None) -> list[CodeHit] | None:
    """Read the game-specific embedded JSON, not surrounding advertising or article text.

    The site is community evidence, never an official/validator vote. Unknown/malformed
    markup is unreachable rather than an empty successful baseline.
    """
    if game not in GACHAFEED_GAMES or not isinstance(page, str) or len(page) > 2 * 1024 * 1024:
        return None
    section = re.search(r'<section\b[^>]*\bdata-codes=["\']' + game + r'["\'][^>]*>(.*?)</section>',
                        page, re.I | re.S)
    if not section:
        return None
    scripts = re.findall(r'<script\b[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
                         section.group(1), re.I | re.S)
    if len(scripts) != 1:
        return None
    try:
        data = json.loads(scripts[0])
    except (ValueError, TypeError):
        return None
    if not isinstance(data, list) or len(data) > 500:
        return None
    now = time.time() if now is None else now
    hits = []
    seen = set()
    for row in data:
        if not isinstance(row, dict) or row.get("game") != game:
            return None
        code = _tracker_code(row.get("code"), game)
        status = row.get("status")
        if not code or status not in {"active", "expired"} or code in seen:
            return None
        seen.add(code)
        region = str(row.get("region") or "").strip().lower()
        if region and region not in {"global", "all", "worldwide"}:
            continue
        until = _iso_timestamp(row.get("expiresAt"))
        if row.get("expiresAt") and until is None:
            return None
        last = _iso_timestamp(row.get("lastSeenAt"))
        if status == "active" and not (until and until > now) and (not last or last > now + 3600 or now - last > 7 * 86400):
            continue
        expired = status == "expired" or bool(until and until <= now)
        # A source-marked expiry may record a discovery timestamp rather than an announced end.
        hard_until = until if status == "active" or row.get("expiredReason") == "date" else None
        reward = row.get("rewards")
        if not isinstance(reward, str) or len(reward) > 1000:
            reward = None
        # Gachafeed says a code can be marked expired merely because it dropped
        # off its source list. An undated label can hold a candidate but does not
        # establish expiry on an already posted card.
        hits.append(CodeHit(code, "gachafeed", reward, url=GACHAFEED.format(game),
                            expired=expired, expires_at=hard_until,
                            expiry_unconfirmed=expired and not (hard_until and hard_until <= now)))
    return hits


def parse_ntebuild(page: str, now: float | None = None) -> list[CodeHit] | None:
    """Conservative structured tracker: an old or inconsistent verification date is not current evidence."""
    if not isinstance(page, str) or len(page) > 2 * 1024 * 1024:
        return None
    now = time.time() if now is None else now
    candidates = []
    for script in re.findall(r'<script\b[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                             page or "", re.I | re.S):
        try:
            data = json.loads(script)
        except (TypeError, ValueError):
            continue
        graph = data.get("@graph", []) if isinstance(data, dict) else []
        for item in graph if isinstance(graph, list) else []:
            if isinstance(item, dict) and item.get("@type") == "ItemList" and "NTE Redeem Codes" in str(item.get("name")):
                candidates.append(item)
    if len(candidates) != 1:
        return None
    listing = candidates[0]
    match = re.search(r"verified ([A-Za-z]{3} \d{1,2}, \d{4})", str(listing.get("name")), re.I)
    if not match:
        return None
    try:
        verified_at = datetime.strptime(match.group(1), "%b %d, %Y").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None
    # Date-only verification is never a real-time redeem validator.
    if verified_at > now + 86400 or now - verified_at > 7 * 86400:
        return None
    rows = listing.get("itemListElement")
    if not isinstance(rows, list) or len(rows) != listing.get("numberOfItems") or len(rows) > 100:
        return None
    hits, seen = [], set()
    for row in rows:
        item = row.get("item") if isinstance(row, dict) else None
        if not isinstance(item, dict):
            return None
        code = exact_code(item.get("name"))
        if not code or code in seen:
            return None
        seen.add(code)
        description = str(item.get("description") or "")
        reward = re.search(r"^Rewards:\s*(.*?)\.(?:\s|$)", description)
        end_day = ""
        if "→" in description:
            window = re.search(r"([A-Za-z]{3} \d{1,2}, \d{4}) → ([A-Za-z]{3} \d{1,2}, \d{4})", description)
            if not window:
                return None
            try:
                start, end = [datetime.strptime(v, "%b %d, %Y").date() for v in window.groups()]
            except ValueError:
                return None
            if end < start:
                return None
            # No timezone/clock is published. Use this report only on days fully
            # inside the window in ALL civil timezones (UTC-12 through UTC+14).
            # This conservative eligibility bound is not a claimed expiry time.
            earliest = datetime.fromtimestamp(now - 12 * 3600, timezone.utc).date()
            latest = datetime.fromtimestamp(now + 14 * 3600, timezone.utc).date()
            if earliest < start or latest >= end:
                continue
            end_day = end.isoformat()
        hits.append(CodeHit(code, "ntebuild", reward.group(1) if reward else None,
                            url=NTEBUILD, expires_on=end_day))
    return hits


# ------------------------------------------------------------------ fetchers
class CodeSources:
    """Per-run cache + in-flight de-duplication: every spec is fetched at most once per
    run even when all games prefetch concurrently (codehub's JSON is shared by 4 games)."""

    def __init__(self, fetcher: Fetcher, reddit=None, *, lookback_hours: int = 72) -> None:
        self.fetcher = fetcher
        self._reddit = reddit
        self._lookback_hours = lookback_hours
        self._inflight: dict[str, asyncio.Task] = {}

    async def _once(self, key: str, factory):
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.ensure_future(factory())
            self._inflight[key] = task
        return await task

    async def _github_raw(self, repo_ref_path: tuple[str, str, str], arg: str = "", *, source: str,
                          as_json: bool = False):
        repo, ref, path = repo_ref_path
        path = path.format(arg) if "{}" in path else path
        urls = (f"https://raw.githubusercontent.com/{repo}/{ref}/{path}",
                f"https://cdn.jsdelivr.net/gh/{repo}@{ref}/{path}")
        for url in urls:
            if as_json:
                d = await self.fetcher.get_json(url, source=source, retries=1)
            else:
                d = await self.fetcher.get_text(url, source=source, retries=1)
            if d is not None:
                return d
        return None

    async def fetch(self, spec: str) -> list[CodeHit] | None:
        """spec examples: 'hoyolab:2' 'seria:genshin' 'ogc:wuwa' 'ennead:starrail' 'humbao:HSR'
        'fandom:genshin-impact/Promotional_Code' 'codehub:genshin-impact' 'wuthering.gg'.
        None = source unreachable this run."""
        return await self._once(f"spec:{spec}", lambda: self._fetch(spec))

    async def _fetch(self, spec: str) -> list[CodeHit] | None:
        kind, _, arg = spec.partition(":")
        f = self.fetcher
        if kind == "hoyolab":
            d = await f.get_json(HOYOLAB_MATERIAL, source="codes:hoyolab", params={"game_id": arg},
                                 headers={"Origin": "https://www.hoyolab.com", "x-rpc-language": "en-us"})
            return parse_hoyolab_material(d) if d is not None else None
        if kind == "seria":
            d = await f.get_json(SERIA, source="codes:seria", params={"game": arg})
            return parse_seria(d) if d is not None else None
        if kind in {"ogc", "ogc-case"}:
            d = await f.get_json(OGC.format(arg), source="codes:ogc")
            return parse_ogc(d, preserve_case=kind == "ogc-case") if d is not None else None
        if kind == "endfield-news" and not arg:
            from .endfield_codes import fetch_codes
            return await fetch_codes(f, lookback_hours=self._lookback_hours)
        if kind == "gachafeed" and arg in GACHAFEED_GAMES:
            text = await f.get_text(GACHAFEED.format(arg), source="codes:gachafeed", retries=1,
                                    allow_redirects=False)
            return parse_gachafeed(text, arg) if text is not None else None
        if kind == "ntebuild" and arg == "nte":
            text = await f.get_text(NTEBUILD, source="codes:ntebuild", retries=1, allow_redirects=False)
            return parse_ntebuild(text) if text is not None else None
        if kind == "prydwen" and arg in PRYDWEN_URLS:
            text = await f.get_text(PRYDWEN_URLS[arg], source="codes:prydwen", retries=1, allow_redirects=False)
            return parse_prydwen(text, arg) if text is not None else None
        if kind == "ennead":
            d = await f.get_json(ENNEAD.format(arg), source="codes:ennead")
            return parse_ennead(d) if d is not None else None
        if kind == "humbao":
            t = await self._once(f"humbao:{arg}", lambda: self._github_raw(HUMBAO, arg, source="codes:humbao"))
            return parse_humbao(t) if t is not None else None
        if kind == "fandom-nte" and arg == "Redemption_Codes":
            url = FANDOM.format(wiki="neverness-to-everness", page=arg).replace("rvprop=content", "rvprop=timestamp%7Ccontent")
            data = await f.get_json(url, source="codes:fandom", headers={"User-Agent": "Game-Express (code monitor)"})
            return parse_nte_fandom(data) if data is not None else None
        if kind == "wiki.gg" and arg == "wutheringwaves/Redemption_Code":
            data = await f.get_json(WIKIGG_WUWA, source="codes:wiki.gg", retries=1,
                                    headers={"User-Agent": "Game-Express (code monitor)"}, allow_redirects=False)
            return parse_wikigg_wuwa(data) if data is not None else None
        if kind == "fandom":
            wiki, _, page = arg.partition("/")
            d = await f.get_json(FANDOM.format(wiki=wiki, page=page or "Redemption_Code"),
                                 source="codes:fandom", headers={"User-Agent": "Game-Express (code monitor)"})
            return parse_fandom(d) if d is not None else None
        if kind == "codehub":
            d = await self._once("codehub", lambda: self._github_raw(CODEHUB, source="codes:codehub", as_json=True))
            return parse_codehub(d, arg) if d is not None else None
        if kind == "wuthering.gg":
            t = await f.get_text(WUTHERING_GG, source="codes:wuthering.gg", retries=1,
                                 headers={"Accept": "text/html,application/xhtml+xml"})
            return parse_wuthering_gg(t) if t is not None else None
        if kind in {"reddit", "reddit-case"}:
            if self._reddit is None:
                from ..config import load_settings
                from .reddit import RedditClient
                self._reddit = RedditClient(f, load_settings({}))
            if kind == "reddit-case":
                return await self._reddit.community_codes(arg, preserve_case=True)
            return await self._reddit.community_codes(arg)
        log.warning("unknown code source spec %r", spec)
        return None
