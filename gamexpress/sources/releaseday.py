"""Day-only publisher announcements. No HTTP, clocks, cadence or live-server inference.

Uses the ordinary official intake; reviewed historical notices may be retained in
config/overrides.json when they have aged out of that intake. Missing wiki data
must not let a cadence estimate contradict a publisher's explicit release day.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse

from ..textutil import find_versions
from ..timeparse import MONTHS, find_datetimes

HOSTS = {"genshin": "genshin.hoyoverse.com", "starrail": "hsr.hoyoverse.com",
         "zzz": "zenless.hoyoverse.com", "wuwa": "wutheringwaves.kurogames.com"}
_MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
_DAY = (r"(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|(?:" + _MONTH + r")\.?\s+\d{1,2}(?:st|nd|rd|th)?"
        r"(?:\s*,?\s*\d{4})?|\d{1,2}(?:st|nd|rd|th)?\s+(?:" + _MONTH + r")\.?"
        r"(?:\s*,?\s*\d{4})?)")
_LAUNCH = re.compile(r"\b(?:arrives?|launch(?:es)?|releases?|go(?:es)?\s+live|coming)\s+"
                     r"(?:on\s+)?(?P<day>" + _DAY + r")\s*\(UTC\+0?8(?::00)?\)", re.I)
_EXCLUDE = re.compile(r"\b(?:character|resonator|agent|banner|event|pre-?install(?:ation)?|pre-?download|"
                      r"program|broadcast|livestream|trailer|video|premiere|registration|test|beta|"
                      r"maintenance|not|never|rumou?red|rumou?rs?|unconfirmed|expected|might|maybe|could|would|may|leak|delayed|postponed|incorrect|retracted|cancelled|canceled)\b", re.I)


def source_kind(game, url) -> str:
    """Only this game's configured official account/site, not a similarly named fan URL."""
    if game.key not in HOSTS or not isinstance(url, str):
        return ""
    try:
        u = urlparse(url)
        if u.scheme != "https" or u.username or u.password or u.port not in (None, 443) or u.fragment:
            return ""
        host = (u.hostname or "").lower()
        if host in ("x.com", "twitter.com") and not u.query:
            m = re.fullmatch(r"/([A-Za-z0-9_]+)/status/([0-9]{10,25})", u.path)
            if m and m.group(1).casefold() in {a.casefold() for a in game.x_accounts}:
                return "x"
        if host in ("hoyolab.com", "www.hoyolab.com") and game.official_uid and re.fullmatch(r"/article/\d+", u.path):
            return "hoyolab"  # intake verifies official_uid; reviewed seeds require explicit review
        if host == HOSTS[game.key] and re.search(r"/news(?:/|$)", u.path):
            return "kuro" if game.key == "wuwa" else "news"
    except ValueError:
        pass
    return ""


def valid_notice(game, notice, now: int) -> dict | None:
    """Validate retained evidence without ever promoting its day to a timestamp."""
    if not isinstance(notice, dict) or not source_kind(game, notice.get("url")):
        return None
    day, published = notice.get("day"), notice.get("published_ts")
    if (not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)
            or type(published) is not int or not 1_000_000_000 <= published <= min(now, 4_102_444_800)):
        return None
    try:
        parsed = date.fromisoformat(day)
        ref = datetime.fromtimestamp(published, timezone(timedelta(hours=8))).date()
    except (ValueError, OverflowError, OSError):
        return None
    if not -3 <= (parsed - ref).days <= 180:
        return None
    return {"day": day, "url": notice["url"], "published_ts": published}


def extract(game, item) -> dict | None:
    """An explicit single-version, single-day launch statement in UTC+8 only.

    Keep locale ambiguity, promotional schedules, conditional language, mixed
    versions and multiple launch dates out. Infer a missing year from publication,
    never the wall clock. Unicode version dots are normalized only locally.
    """
    if (not item.official or item.game != game.key or game.key not in HOSTS
            or item.source not in ("x", "hoyolab", "kuro", "news")
            or source_kind(game, item.url) != item.source
            or type(item.published_ts) is not int or not 1_000_000_000 <= item.published_ts <= 4_102_444_800):
        return None
    text = item.full.replace("ꓸ", ".").replace("．", ".")
    versions = set(find_versions(text))
    accounts = "|".join(re.escape(a.replace("_", "")) for a in game.x_accounts)
    if accounts:
        versions.update(re.findall(r"#(?:" + accounts + r")(\d{1,2}\.\d{1,2})(?![\d.])", text, re.I))
    if len(versions) != 1:
        return None
    version = next(iter(versions))
    days = set()
    for line in text.splitlines():
        for match in _LAUNCH.finditer(line):
            subject = line[:match.start()]
            if ("?" in line or re.search(r"\b(?:if|pending)\b", line, re.I)
                    or _EXCLUDE.search(line) or len(re.findall(r"\b" + _DAY + r"\b", line, re.I)) != 1
                    or not (game.name.casefold() in subject.casefold()
                    or re.search(r"\b(?:Version|Ver\.?|V)\s*" + re.escape(version) + r"\b", subject, re.I))):
                continue
            found = find_datetimes(match.group("day") + " 00:00 (UTC+8)", item.published_ts)
            if len(found) != 1:
                return None
            days.add(datetime.fromtimestamp(found[0].ts, timezone(timedelta(hours=8))).date().isoformat())
    if len(days) != 1:
        return None
    notice = valid_notice(game, {"day": days.pop(), "url": item.url, "published_ts": item.published_ts},
                          item.published_ts)
    return {"version": version, **notice} if notice else None
