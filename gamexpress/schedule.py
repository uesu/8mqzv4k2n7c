"""Version-schedule announcements: detect → extract → merge → post once → keep the card accurate.

Posting only happens on a keyword/pattern match (special program / special broadcast /
livestream announcement, or an official update-maintenance notice) — never daily.

Accuracy rules:
  * official posts (HoYoLAB / official X / Kuro) and config/overrides.json always win;
    countdown and learned-cadence fallbacks are visibly labelled estimated.
  * unknown values render as TBA; banners always carry (STC).
  * one card per game+version; later official info (maintenance notice, pre-install,
    banner notice, overrides edits) EDITS the same message silently (no re-ping).
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import median
from urllib.parse import urlparse

from .cards import ESTIMATE_LABELS, mark_test, schedule_payload
from .config import CONFIG_DIR, Cadence, Game, Ping
from .discord import webhook_fingerprint
from .media import rank, youtube_thumb
from .models import Item
from .sources import calendarfeed, gachawiki, releaseday
from .sources.bannerfeed import banner_feed_for
from .sources.codes import extract_codes_from_text
from .state import stable_hash
from .textutil import (
    bump_minor,
    find_version,
    find_version_name,
    sentences,
    twitch_url,
    version_key,
    youtube_video_url,
)
from .timeparse import find_datetimes, find_duration_hours, find_time_ranges, parse_iso

log = logging.getLogger("gamexpress.schedule")

MAINT_RE = re.compile(
    r"update\s+(?:and\s+)?maintenance|maintenance\s+(?:notice|preview|details|announcement|time|"
    r"exten(?:ded|sion)|postpone(?:d|ment)|delay(?:ed)?|reschedul(?:ed|ing)|adjust(?:ed|ment))|"
    r"(?:version\s+)?update\s+(?:time\s+)?(?:postpone(?:d|ment)|delay(?:ed)?|reschedul(?:ed|ing)|"
    r"adjust(?:ed|ment)|exten(?:ded|sion))|"
    r"update\s+details|version\s+update\s+(?:notice|details)|pre-?install(?:ation)?|pre-?download|pre-?load",
    re.I)
# The publisher saying the servers are back: "Version 7.2 update maintenance has been completed",
# "Update Completion Notice", "servers are now online", "Travelers can now log in". The clause check
# below drops the future-tense quotes every maintenance PREVIEW carries ("compensation ... within
# 5 hours after the update maintenance is finished", "once the maintenance is complete").
# Feature 4 additionally accepts a match only between the version's maintenance start and +24 h.
MAINT_COMPLETE_RE = re.compile(
    r"\b(?:update\s+)?maintenance\s+(?:has\s+(?:now\s+)?(?:been\s+)?|is\s+(?:now\s+)?|was\s+)?"
    r"(?:completed?|concluded|finished|ended|over)\b"
    r"|\b(?:update|maintenance)\s+complet(?:ion|ed)\s+notice\b"
    r"|\bservers?\s+(?:are|is|have|has)\s+(?:now\s+)?(?:back\s+)?(?:online|open|live|reopened)\b"
    r"|\b(?:version\s+\d+\.\d+\s+)?update\s+(?:has\s+(?:now\s+)?been\s+|is\s+(?:now\s+)?|was\s+)"
    r"(?:completed?|concluded|finished)\b"
    r"|\bcan\s+now\s+(?:log\s*in|log\s+into|enter\s+the\s+game)\b",
    re.I,
)
# "... after the update maintenance is finished" / "once the maintenance is complete": a clause
# that merely conditions on the end of maintenance, checked on the words right before the match.
_COMPLETE_CONDITIONAL_RE = re.compile(
    r"\b(?:after|once|when|until|before|if|should|as soon as)\s+(?:the\s+)?"
    r"(?:(?:version|update|server|client|game|\d+\.\d+)\s+)*$", re.I)


def _completion_match(text: str):
    for m in MAINT_COMPLETE_RE.finditer(text or ""):
        if not _COMPLETE_CONDITIONAL_RE.search(text[max(0, m.start() - 48):m.start()]):
            return m
    return None


# Sub-system / store / web / returnee-event maintenance notices that mention "Version X.Y" in
# passing (e.g. Kuro #3691 `[Reprise of Tides] Returnee Event`, PlayStation Store payment notices)
# must never overwrite the version's client-update maintenance window.
SUBSYSTEM_MAINT_TITLE = re.compile(
    r"\b(?:payment(?:\s+system)?|playstation\s*®?\s*store|top-?up(?:\s+center)?|returnee\s+event|"
    r"serenitea\s+pot|miliastra|hoyolab|web\s+event|account\s+(?:system|center)|forum|"
    r"customer\s+service|co-?op\s+mode)\b|^\s*\[[^\]]+\]\s*maintenance\s+notice\s*$",
    re.I,
)
MAINT_EXTEND_RE = re.compile(
    r"\b(?:maintenance[^\n.]{0,80}?exten(?:ded|sion)\s+(?:until|to)|"
    r"will\s+be\s+extended\s+(?:until|to)|"
    r"(?:expected|scheduled|estimated)\s+(?:maintenance\s+)?(?:completion|end)\s+time[^\n.]{0,50}?"
    r"(?:extended|adjusted|changed|updated)\s+(?:until|to)|"
    r"now\s+(?:expected|scheduled|estimated)\s+to\s+(?:end|conclude|finish)\s+(?:at|around))\b",
    re.I,
)
MAINT_POSTPONE_RE = re.compile(
    r"\b(?:(?:version\s+(?:\d+\.\d+\s+)?update|update\s+(?:and\s+)?maintenance|maintenance)"
    r"[^\n.]{0,70}?(?:postpone(?:d|ment)|delay(?:ed)?)(?:\s+(?:until\s+further\s+notice|to\s+a\s+later\s+date))?|"
    r"(?:postpone|delay)\s+the\s+version\s+(?:\d+\.\d+\s+)?update)\b",
    re.I,
)
# A postponement that DOES name the replacement moment (`postponed to 2026/10/01 11:00 (UTC+8)`).
MAINT_POSTPONE_TO_RE = re.compile(
    r"\b(?:(?:version\s+(?:\d+\.\d+\s+)?update|update|maintenance|reschedul\w*)"
    r"[^\n.]{0,70}?(?:postpon(?:ed|ement)|delay(?:ed)?|reschedul(?:ed|ing)))\s*(?:to|until)\b",
    re.I,
)
PROGRAM_EXCLUDE = re.compile(
    r"\b(recap|replay|re-?watch|highlights?|vod|thank(?:s| you) for (?:watching|tuning)|"
    r"has (?:ended|concluded)|"
    r"codes? (?:are|is) (?:now )?(?:live|available|here))\b", re.I)
NOT_PROGRAM_TITLE = re.compile(
    r"\b(?:(?:prize|sharing|fan[- ]?art|creation|community|login|check-?in|web|in-?game|"
    r"time-?limited|lucky|anniversary|redeem(?:ption)?)\s+events?|event\s+prizes?|participate|"
    r"winners?|giveaway|redemption\s+cod(?:e|es)|update\s+(?:details|and\s+maintenance)|"
    r"maintenance\s+notice|version\s+update|hotfix|bug\s+fix(?:es)?|compensation\s+"
    r"(?:notice|details)|merchandise|recap|replay|vod|survey|questionnaire|"
    r"thank(?:s| you) for (?:watching|tuning)|"
    r"collaboration|insider\s+channel|combat\s+intro|character\s+demo|hoyofair|"
    r"fan[- ]?(?:art|creation|made|created)\s+(?:special\s+)?program)\b", re.I)
# A *fan* special program showcases community works — HoYoFair's Fan Art Special Program
# (Genshin), Kuro's Fan Creation Special Program (Wuthering Waves: Solaris Stage/Supercup),
# Gryphline's Endfield Industries Fan Creation Special Program. Publishers state it outright
# ("fan-created content; does not represent actual in-game lore/content"): it announces no
# version, no banners, no maintenance. The headline screen above used to catch only
# "fan art/creation *event*", so Endfield's 2026-12-30 tweet ("2027 Fan Creation Special
# Program ... premieres on Jan. 9") passed the air-time test and opened a bogus
# `program:<air-time>` version card. Screened on the headline only, like the rest of
# NOT_PROGRAM_TITLE — a real announcement may still mention fan events in its body.
FAN_PROGRAM_RE = re.compile(
    r"\b(?:fan[- ]?(?:art|creation|made|created)\s+(?:special\s+)?program|hoyofair)\b", re.I)
DEFAULT_BANNER_RE = (r"event\s+wish|event\s+warp|signal\s+search|exclusive\s+channel|featured\s+resonator|"
                     r"resonator\s+convene|character\s+event|limited[-\s]time\s+(?:character|agent|channels?)")

# --------------------------------------------------------------------- X-first announcement test
# X is the PRIMARY schedule source, so this test has to be tight. One positive requirement does
# most of the work: an announcement says WHEN it airs. That is what separates a real announcement
# from the posts that merely mention one —
#   "Insider Channel: Special Program | Signs of Imprisonment: Part Three"  -> no air time (lore)
#   "[Prize Event] ... the Version 3.2 Special Program will air on August 28" -> prize-event title
#   "Follow @Wuthering_Waves and repost. 10 winners will be chosen..."        -> giveaway INSIDE the
#        real 3.7 announcement, so the giveaway words must not be allowed to veto it
PROGRAM_AIR = re.compile(
    r"\b(?:will\s+(?:premiere|begin|air|release|start|go\s+live|be\s+broadcast|be\s+available)|"
    r"is\s+(?:scheduled|set)\s+to\s+(?:air|begin|start|premiere|broadcast|go\s+live)|"
    r"scheduled\s+for|airing\s+on|airs\s+on|premieres?\s+on|goes\s+live\s+on|"
    r"(?:broadcast|livestream|live\s+stream)\s+time\s*[:：]|"
    r"livestream\s+starts?|tune\s+in\s+(?:on|at)|starts?\s+(?:on|at)\b)", re.I)
AIR_DATE = re.compile(
    r"\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{4}-\d{1,2}-\d{1,2}|"
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}", re.I)
# Only the HEADLINE is screened for "this is some other kind of post". Every real announcement
# quotes its own giveaways and redemption codes in the body, so screening the whole text would
# reject all four of them (GI drops codes, WW runs a gift-card draw, ZZZ drops a code).
HEADLINE_LEN = 160


def is_program_announcement(game: Game, text: str, title: str = "") -> bool:
    """Strict positive test for 'this post IS the version's Special Program announcement'.

    Three things must all hold: the game's own phrase for its livestream, a stated air time, and
    a headline that is not some other kind of post. Verified against the four real 2026-09
    announcements (GI 7.1, HSR 4.6, ZZZ 3.2, WW 3.7) and against the three posts that used to
    steal the card's link."""
    body = text or ""
    if not _any(program_patterns(game), f"{title}\n{body}"):
        return False
    if title:
        if NOT_PROGRAM_TITLE.search(title):
            return False
    elif NOT_PROGRAM_TITLE.search(body[:HEADLINE_LEN]):
        return False
    if PROGRAM_EXCLUDE.search(body):
        return False
    # NTE's official 1.5 announcement says "airs October 28", without "on".
    # Keep this additional wording game-scoped so other games' filters do not change.
    air = PROGRAM_AIR.search(body) or (game.key == "nte" and re.search(r"\bairs\s+(?=\w)", body, re.I))
    return bool(air) and bool(AIR_DATE.search(body))


PRE_WORDS = re.compile(r"pre-?install|pre-?download|pre-?installation|pre-?load", re.I)
# `maintained` matters: HoYoverse writes the standard HSR/GI reminder as "The game will be updated
# and maintained at 2026/11/05 06:00 (UTC+8)", which names no "maintenance" noun at all. Before
# this, that sentence was dropped and the window fell back to an estimate or TBA.
MAINT_WORDS = re.compile(
    r"maintenance|maintain(?:ed|s)?|update\s+time|update\s+schedule|^begins?\s+at|^starts?\s+at|downtime", re.I)
# Sentences about something else entirely (compensation, claims, events, deadlines).
MAINT_EXCLUDE = re.compile(
    r"compensation|claim|eligib|reached|reach\s|purchase|top-?up|expire|event\s+(?:period|duration)|"
    r"closed|deadline|reset", re.I)
# Words that describe the END of a window. They disqualify a sentence only when no start cue comes
# first: `The event will end at 03:59` is not a maintenance start, but `Maintenance begins at 06:00
# and ends at 11:00` is the window itself. ZZZ and HoYoverse routinely write the second form.
MAINT_END_ONLY = re.compile(r"will\s+end|ends?\s+at|until", re.I)
MAINT_START_CUE = re.compile(r"maintenance|maintain|update|begins?|starts?|undergo", re.I)
# `HH:MM (UTC±N)` without a date — the form used by extension notices ("extended to 14:00 (UTC+8)").
_CLOCK_TZ_RE = re.compile(
    r"\b(?P<h>\d{1,2}):(?P<mi>[0-5]\d)\s*[\(（]?\s*(?:UTC|GMT)\s*(?P<sign>[+\-−–])\s*"
    r"(?P<zh>\d{1,2})(?::?(?P<zm>\d{2}))?\s*[\)）]?", re.I)
COMP_RE = re.compile(r"(?:Maintenance\s+)?Compensation\s*[:：]\s*([^\n(（]{3,80})", re.I)
# The optional collab infix: HoYoverse's ZZZ-crossover notices write "the limited 5-star
# collaboration character Ellen (Destruction: Ice)" (HSR 4.8 Event Warp, 2026-12-22). Without
# it only the plain "5-star character Robin • Summeretto" sentence matched, the official write
# carried a Robin-only list into phase1, and Ellen + Astra Yao were dropped from the card
# (X 2135254004980392368; state commit 98e6b66d).
FIVE_RE = re.compile(r"(?:5[-\s]?star|5\s?★|★\s?5|S[-\s]?Rank)\s+(?:limited[-\s]?(?:time\s+)?)?(?:event[-\s]exclusive\s+)?"
                     r"(?:(?:collab(?:oration)?)\s+)?"
                     r"(?:character|resonator|agent)s?", re.I)
FOUR_RE = re.compile(r"(?:4[-\s]?star|4\s?★|★\s?4|A[-\s]?Rank)\s+(?:character|resonator|agent)s?", re.I)
QUOTED = re.compile(r"[\"“「『]([^\"”」』\n]{2,40})[\"”」』]")
PHASE1 = re.compile(r"phase\s*(?:[IⅠⅰ]|1)\b(?![IⅠⅰ])|first\s+(?:half|phase)|1st\s+(?:half|phase)", re.I)
PHASE2 = re.compile(r"phase\s*(?:II|[Ⅱⅱ]|2)\b|second\s+(?:half|phase)|2nd\s+(?:half|phase)", re.I)

# HoYoverse notices name CHARACTERS bare and put WEAPONS in quotes:
#     the limited 5-star character Pearl (Elation: Ice) and the limited 5-star Light Cone
#     "Colors for Tomorrow (Elation)" will be boosted ...
#     the 4-star characters Qingque (Erudition: Quantum), Xueyi (Destruction: Quantum), and
#     Misha (Destruction: Ice), as well as the 4-star Light Cones "Post-Op Conversation ..."
# Until 2026-09-27 extract_banner read ONLY the quoted names, so HSR 4.6 shipped with phase1 =
# ["Celestial Invitation", "An Ocean in a Pearl", "The Demoiselle in Charge"] -- three banner
# TITLES -- while the real 5-stars (Pearl, Evanescia) and every 4-star were dropped, and
# phase1_4 held three 4-star LIGHT CONES. Source: HoYoLAB post 46851682, "Version 4.6 Event
# Warp: Phase I". The plural matters: `light\s+cone\b` never matched "Light Cones", so the
# guard that was supposed to cut the weapon clause off did not fire at all.
TIER_STOP = re.compile(
    r"\b(?:light\s+cones?|weapons?|w-engines?|as\s+well\s+as|will\s+(?:be|return|receive)|"
    r"and\s+the\s+limited|drop[-\s]rates?|receives?|significantly|"
    r"(?:can|may)\s+be\s+(?:chosen|selected|designated)|as\s+(?:your|the)\s+designated|"
    r"(?:is|are|have|has)\s+(?:significantly\s+|now\s+)?(?:boosted|available))\b",
    re.I)                       # "Sanhua receive boosted" (WuWa), "Phoenix (...)is significantly boosted" / "Nicole have significantly boosted" (ZZZ),
                                # "Mualani, and Kinich can be chosen as your designated 5-star character" (Chronicled Wish)
NAME_SPLIT = re.compile(r",\s*(?:and\s+)?|\s+and\s+|\s*;\s*")
# A star-tier phrase is often followed by an article before the name ("5-star character \"Pearl\"",
# "…and the 4-star characters …"), and truncating at the NEXT tier leaves a dangling "the". Those
# pass plausible_name(), so they have to be dropped here rather than trusted as a name.
NAME_FILLER = {"the", "a", "an", "and", "as", "of", "for", "will", "is", "are", "its", "both"}
QUOTED_FIRST = re.compile(r"\s*[\"“「『]")
OPEN_QUOTE = re.compile(r"[\"“「『]")
# A wish notice TITLES the banner and then names the character:
#     the event-exclusive 5-star character "Tasteful Excellence" Escoffier (Cryo)
#     the 4-star characters "Ode and Oblation" Dahlia (Hydro), "Golden Vow" Candace (Hydro), ...
# The quoted span is the BANNER's name; the character is the bare word straight after it. Because
# the quote comes first, QUOTED_FIRST used to claim the whole clause and the real name was thrown
# away -- Genshin 7.1 shipped phase2 = ["Tasteful Excellence"] and phase2_4 = ["Ode and Oblation",
# "Golden Vow", "Coordinates of Clear Frost"] instead of Escoffier / Dahlia, Candace, Mika
# (HoYoLAB 47010361, seen live 2026-10-08). Those strings pass plausible_name(), so no amount of
# name screening can catch them; only the SHAPE of the sentence distinguishes them.
# A closing quote followed immediately by a capitalised bare word is always this shape -- when the
# quotes really do hold the character, what follows is punctuation, a conjunction, or prose.
EPITHET_NAME = re.compile(
    r"[\"“「『][^\"”」』\n]{2,40}[\"”」』]\s+([A-Z][\w'’.\-]*(?:[ •·&★]+[A-Z0-9][\w'’.\-]*){0,3})")
# A name list follows the star-tier phrase IMMEDIATELY. When prose comes first, the quoted span
# that follows belongs to a DIFFERENT clause -- and in a HoYoverse notice that clause names a
# BANNER, not a character:
#     ※ obtainable 5-star characters include the featured 5-star characters and the
#       custom-selected characters from "Celestial Invitation."
#     ※ the limited 5-star character Pearl (Elation: Ice) can only be obtained from the
#       "An Ocean in a Pearl" Character Event Warp
# Both sentences made extract_banner return banner TITLES as 5-stars on the real post 46851682
# (verified 2026-09-27 against getPostFull: five = Pearl, Evanescia, Celestial Invitation,
# An Ocean in a Pearl). Because the hub knows those strings as banner titles, the cross-check in
# apply_banner_feed then replaced the whole phase on EVERY run -- so phase1 was carried by the
# community feed at priority 5 instead of by the official notice at 50, and in the feed's order.
# The quoted fallback is therefore only trusted when nothing but a name can sit between the
# star-tier phrase and the opening quote.
PROSE_BETWEEN = re.compile(
    r"\b(?:can|could|will|would|shall|may|is|are|was|were|be|been|being|include[sd]?|including|"
    r"obtain(?:s|ed|able)?|only|from|during|that|which|who|such|boosted|returns?|available|"
    r"features?|featured|following|below|above)\b", re.I)
# The gacha-mode phrase names the CHANNEL (the banner), never the character:
#     S-Rank Agent Phoenix Signal Search "Into the Flames of Life"
# Phoenix is the agent; "Into the Flames of Life" is the channel. ZZZ posts its channels on X in
# exactly this shape (V3.3, 2026-10-09: tweets 2108524400761061839 / 2108524541022818638), and the
# first 3.3 run read the quoted CHANNEL TITLE as the 5-star agent — the card showed "Into the
# Flames of Life, Graceful Gale" instead of Phoenix, Velina. Two consequences, both game-wide:
# a bare name ends where the mode phrase begins, and a quote that follows a mode phrase is a
# channel title, never a character. The vocabulary is the games' own (config/games.json
# `banner_patterns`): event wish(es), event warp / character event, signal search / exclusive
# channel(s) / limited-time channels, featured resonator / resonator / weapon convene.
CHANNEL_MODE = re.compile(
    r"\b(?:signal\s+search|exclusive\s+channels?|exclusive\s+rescreening|limited[-\s]time\s+channels?|"
    r"event\s+wishes?|event\s+warp|character\s+event|featured\s+resonators?|resonator\s+convenes?|"
    r"weapon\s+convenes?|convenes?)\b", re.I)


def _cut_channel_mode(run: str) -> str:
    """Cut `run` where the gacha-mode phrase begins — but only OUTSIDE quotes. A quoted span that
    FOLLOWS the mode phrase is the CHANNEL's name ('Agent "Phoenix" Signal Search "Into the
    Flames of Life"': the first quote holds the agent, the second the channel), while a quoted
    span that merely CONTAINS a mode word ("Event Wish" fed as a name) is a name, not prose,
    and must survive the cut."""
    spans = [(m.start(), m.end()) for m in QUOTED.finditer(run)]
    for m in CHANNEL_MODE.finditer(run):
        if not any(m.start() < e and s < m.end() for s, e in spans):
            return run[: m.start()]
    return run


# Every word of a real character name is capitalised or starts with a digit ("Ben Bigger",
# "Dan Heng • Imbibitor Lunae", "March 7th", "Topaz & Numby"). A bare run is raw prose, so a
# trailing clause TIER_STOP does not know ("... character Pearl debuts soon.") would otherwise
# pass plausible_name() and be posted as a 5-star -- a wrong name where the quoted-only reader
# used to post nothing. Quoted names are exempt: the quotes are the author saying where the
# name ends, so this rule is applied ONLY to bare runs.
NAME_CAPPED = re.compile(r"[A-Z0-9]")


def bare_names(tail: str) -> list[str]:
    """Character names written WITHOUT quotes after a star-tier phrase, in order."""
    run = TIER_STOP.split(tail, maxsplit=1)[0]
    # A bare name ends where the channel begins: 'S-Rank Agent Phoenix Signal Search "Into the
    # Flames of Life"' names the agent Phoenix and the channel "Into the Flames of Life" — reading
    # past the mode phrase would glue the quoted channel title onto the name and reject it whole
    # (ZZZ 3.3, 2026-10-09). The same cut at the first opening quote keeps a quoted span out of a
    # bare name ("Agent Phoenix "Into the Flames of Life" will ...").
    run = _cut_channel_mode(run)
    q = OPEN_QUOTE.search(run)
    if q:
        run = run[: q.start()]
    # ZZZ writes two default agents as "Anton (Electric - Attack) & Nicole (Ether - Support)". A
    # ')' before the '&' means two annotated names, so it is split. "Topaz & Numby" has no ')'
    # and stays one name.
    run = re.sub(r"\)\s*&\s*", "), ", run)
    out: list[str] = []
    for piece in NAME_SPLIT.split(run):
        n = _clean_name(piece)
        if not n or n.lower() in NAME_FILLER or n in out:
            continue
        # Hyphen-separated aliases can be written with spaces, e.g. the
        # official ZZZ 2.8 notice names "Starlight - Billy". Check the
        # surrounding words without treating the punctuation as a word.
        cap_check = re.sub(r"(?<=\w)\s+-\s+(?=\w)", "-", n)
        if not all(NAME_CAPPED.match(w) for w in NAME_WORDS.split(cap_check) if w):
            continue                                # prose tail, not a name
        out.append(n)
    return out

# HoYoverse notices label their numbers with bracketed section headers and put the VALUE ON THE
# NEXT LINE, so a sentence scanner sees "2026-09-09 06:00 (UTC+8) : We estimate this will take five
# hours." with no "maintenance" anywhere in it and throws the time away. Read label+value as a pair.
# Reference: ZZZ 3.2 (HoYoLAB 46604333) -- "[Version Update Time]" / "[Pre-Download Period]".
LABELLED = re.compile(
    r"[\[【〓]?\s*(pre-?download\s+period|pre-?install(?:ation)?\s+(?:period|time)|"
    r"version\s+update\s+time|update\s+maintenance\s+(?:time|information)|maintenance\s+time)"
    r"\s*[\]】〓]?\s*[:：]?\s*([^\n]{0,140})", re.I)
# "[Pre-Installation Details]" is followed by storage sizes, not a clock -- never read those.
LABEL_NO_TIME = re.compile(r"storage|space|GB|file\s+size|download\s+size", re.I)

# precedence of sources for a field (higher wins). Derived values are below external countdown
# estimates; the banner feed is the lowest (5). Any official source or override replaces both.
PRIORITY = {"override": 100, "hoyolab": 50, "kuro": 50, "nte": 50, "endfield": 50,
            "news": 45, "steam": 45, "x": 40, "reddit": 38, "launcher": 20,
            "countdown": 10, "pattern": 9, "gachawiki": 6, "bannerfeed": 5}
# Which program post may HOLD the card's link and key art (the lock). X first: its post carries the
# announcement's own URL and its photo at full size. HoYoLAB and the official sites hold the card
# when X cannot be read (nitter and the tweet-data services all down). A card locked to one of
# them is upgraded once X shows the same announcement -- see _upgrade_announcement().
LOCK_RANK = {"x": 3, "hoyolab": 2, "kuro": 2, "nte": 2, "endfield": 2, "news": 1, "reddit": 1}
ESTIMATED_KEYS = ("program_ts", "preinstall_ts", "maint_start_ts", "maint_end_ts")
MAINT_HOURS_ESTIMATE = 5          # typical HoYoverse / Kuro maintenance window
WIKI_RECHECK_H = 6                  # a complete banner block with unconfirmed names is re-read this often
WIKI_INCOMPLETE_H = 3               # a banner block that still has TBA is re-read this often (not every run)
CARD_FREEZE_D = 45                 # after this many days past maintenance a card is never edited
PROGRAM_FRESH_H = 36              # how long after the air time a program still counts as news

# Cold-start pre-install leads, measured from maintenance START. Once this installation has seen
# a real pre-install + maintenance pair for a game, observed_lead_h() supplies that game's median
# instead. A derived value is never recorded as an observation, so the fallback cannot teach itself.
# Measured over 10-18 published versions per game, not over the single latest one: a lead taken
# from one version happens to pick up that version's slip. Modal value, with the count that agreed.
PREINSTALL_LEAD_H = {
    "genshin": 43,                 # Mon 11:00 -> Wed 06:00 (UTC+8); 10 of 10 versions identical
    "starrail": 40,                # Mon 14:00 -> Wed 06:00 (UTC+8);  8 of 11 (4.6 alone was 88 h)
    "zzz": 42,                     # Mon 12:00 -> Wed 06:00 (UTC+8);  9 of 10
    "wuwa": 42,                    # Tue 10:00 -> Thu 04:00 (UTC+8); 17 of 18
    "endfield": 66,                # Mon 12:00 -> Thu 06:00 (UTC+8); T-3 d pre-download (1.3-1.6),
                                   #   the publisher states no exact clock, so the window's late edge
    "nte": 39,                     # Mon 15:00 -> Wed 06:00 (UTC+8); the 1.6 official pair
                                   #   (pre-download notices exist since 1.6, none for <=1.5)
}
MAX_LEAD_H = 14 * 24               # reject corrupt/outlier observations (e.g. a mis-parsed 700 h)

# Speculation guard rails. A predicted cycle is only believable near the present: anything already
# past, or further out than one-and-a-bit cycles, is dropped rather than shown to readers.
SPECULATE_MIN_HISTORY = 2          # real maintenance dates needed before the shipped cadence is replaced
SPECULATE_MAX_AHEAD_D = 120        # same horizon apply_estimates() allows for countdown sites
CADENCE_MIN_D, CADENCE_MAX_D = 14, 120   # plausible gap between two versions of a live service
# State is long-lived and hand-editable, so a stored timestamp can be anything. Values outside a
# plausible calendar window are ignored rather than fed to datetime.fromtimestamp(), which raises
# ValueError past year 9999 -- and an exception here would abort the whole schedule run.
TS_MIN, TS_MAX = 1_000_000_000, 4_102_444_800        # 2001-09-09 .. 2100-01-01


@dataclass
class Extract:
    item: Item
    kind: str                         # program | maintenance | banner
    version: str | None
    version_inferred: bool = False
    fields: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- classification
def _any(patterns: list[str], text: str) -> bool:
    return any(re.search(p, text, re.I) for p in patterns if p)


def program_patterns(game: Game) -> list[str]:
    return [re.escape(p) if not any(ch in p for ch in "\\[]()?*+|") else p for p in game.program_patterns]


def wants(game: Game):
    """Combined pre-filter used before fetching full posts (schedule + codes share it)."""
    pats = program_patterns(game) + [MAINT_RE.pattern, DEFAULT_BANNER_RE] + game.banner_patterns + \
        [r"redemption\s+codes?|redeem\s+codes?|\bcodes?\s*[:：]"]
    if game.key == "nte":
        # The publisher titles version notices either "… Patch Notes" or "… Update Notice"
        # (both carry the maintenance window; 1.6 shipped the latter on 2026-12-21/22).
        pats.append(r"\b(?:version|ver\.?)\s+\d+\.\d+\b[^\n]{0,100}\b(?:patch|update)\s+(?:notes|notice)\b")
    elif game.key == "endfield":
        pats.append(r"\bversion\s+update\s+notes\b")
    rx = re.compile("|".join(f"(?:{p})" for p in pats), re.I)
    return lambda text: bool(rx.search(text or ""))


def classify(game: Game, item: Item) -> str | None:
    lead = f"{item.title}\n{item.text[:400]}"
    title_str = item.title or ""
    is_subsys_maint = bool(
        title_str
        and SUBSYSTEM_MAINT_TITLE.search(title_str)
        and not re.search(r"\bversion\s+\d+\.\d+\s+(?:update|maintenance)", title_str, re.I)
    )
    # The NTE 1.5 publisher patch notes contain the version maintenance window even
    # though their title is only "Version 1.5 [...] Patch Notes". Require an
    # official item and maintenance in the opening, not an arbitrary event patch.
    nte_patch = (game.key == "nte" and item.official
                 and re.search(r"\b(?:version|ver\.?)\s+\d+\.\d+\b[^\n]{0,100}\b(?:patch|update)\s+(?:notes|notice)\b", title_str, re.I)
                 and re.search(r"\b(?:undergo|undergoing|begin|start)\s+(?:version\s+|server\s+)?maintenance\b", lead, re.I))
    endfield_patch = (game.key == "endfield" and item.official
                      and re.search(r"\bversion\s+update\s+notes\b", title_str, re.I))
    if not is_subsys_maint and (nte_patch or endfield_patch or MAINT_RE.search(title_str) or (item.source == "x" and MAINT_RE.search(lead))):
        return "maintenance"
    if not is_subsys_maint and maintenance_completed(item):
        return "maintenance"
    if _any(program_patterns(game), lead) and not PROGRAM_EXCLUDE.search(lead) \
            and not NOT_PROGRAM_TITLE.search(title_str) \
            and not extract_codes_from_text(lead):      # a codes post is not an announcement
        return "program"
    banner_rx = "|".join([DEFAULT_BANNER_RE] + game.banner_patterns)
    if re.search(banner_rx, f"{title_str}\n{item.text[:200]}", re.I):
        return "banner"
    if not is_subsys_maint and MAINT_RE.search(lead):
        return "maintenance"
    return None


# --------------------------------------------------------------------------- extraction
def extract_program(game: Game, item: Item) -> dict:
    text = item.full
    ref = item.published_ts or item.reference_ts or None
    prog_rx = re.compile("|".join(program_patterns(game) + [r"premiere", r"\bair\b", r"livestream", r"broadcast",
                                                           r"will (?:begin|release|start)"]), re.I)
    ts = None
    for s in sentences(text):
        if prog_rx.search(s):
            found = find_datetimes(s, ref)
            if found:
                ts = found[0].ts
                break
    head = item.title if item.title else item.text[:240]
    if ts is None and _any(program_patterns(game), head):
        found = find_datetimes(text, ref)            # the post IS the announcement
        ts = found[0].ts if found else None
    if ts and item.published_ts and not (item.published_ts - 86400 <= ts <= item.published_ts + 45 * 86400):
        ts = None  # a date far from the post date is not this program's air time
    f: dict = {}
    if ts:
        f["program_ts"] = ts
    m = None
    # The noun that names the livestream, in priority order: an explicit
    # program phrase always wins over the bare word "showcase", which real
    # announcements also use as a VERB ("will showcase the new content") —
    # the Endfield 1.5 announcement (August 2026) named its stream "version
    # preview program" and used "showcase" only as the verb.
    for noun_pat in (r"special\s+broadcast", r"special\s+program", r"preview\s+program",
                     r"livestream", r"showcase"):
        m = re.search(noun_pat, text, re.I)
        if m:
            break
    if m:
        f["program_name"] = " ".join(w.capitalize() for w in m.group(0).split())
    yt = youtube_video_url(item.links, text)
    if yt:
        f["youtube_video"] = yt
    tw = twitch_url(item.links, text)
    if tw:
        f["twitch_live"] = tw
    if item.images:
        f["images"] = item.images[:4]
    return f


def extract_labelled(text: str, ref: int | None) -> dict:
    """Times that sit UNDER a bracketed section header instead of inside their own sentence.

    ZZZ 3.2 (HoYoLAB 46604333) is the case that motivated this: its maintenance start and its
    whole pre-download window are label/value pairs, so the sentence scanner saw neither and the
    card showed TBA for both even though the official notice stated them plainly.
    """
    f: dict = {}
    for m in LABELLED.finditer(text):
        label, value = m.group(1).lower(), m.group(2)
        if LABEL_NO_TIME.search(value):
            continue
        if label.startswith("pre-"):
            rngs = find_time_ranges(value, ref)
            if rngs:
                f.setdefault("preinstall_ts", rngs[0][0])
                continue
            found = find_datetimes(value, ref)
            if found:
                f.setdefault("preinstall_ts", found[0].ts)
        else:
            rngs = find_time_ranges(value, ref)
            if rngs:
                f.setdefault("maint_start_ts", rngs[0][0])
                f.setdefault("maint_end_ts", rngs[0][1])
                continue
            found = find_datetimes(value, ref)
            if found:
                f.setdefault("maint_start_ts", found[0].ts)
                if (
                    len(found) > 1
                    and found[1].ts > found[0].ts
                    and re.search(r"[-–—~〜]|\bto\b|\buntil\b", value[found[0].end:found[1].start], re.I)
                ):
                    f.setdefault("maint_end_ts", found[1].ts)
    return f


def _starts_window(sentence: str) -> bool:
    """True when a sentence describes a window OPENING, even if it also names the end.

    `MAINT_END_ONLY` keeps end-only sentences out (`The event will end at 03:59 (UTC+8)`), but a
    start cue before the end phrase means the same sentence carries the whole window.
    """
    end = MAINT_END_ONLY.search(sentence or "")
    if end is None:
        return True
    return bool(MAINT_START_CUE.search(sentence[:end.start()]))


def _clock_ts_after(text: str, start: int, anchor: int | None) -> int | None:
    """Resolve a bare `HH:MM (UTC±N)` after `start` against the anchor's own calendar day.

    Extension notices often name only the new end clock (`Maintenance has been extended to 14:00
    (UTC+8)`); `begins at 06:00 and ends at 11:00 (UTC+8)` does the same for the end. The date is
    anchored to `anchor` (`ref` for extensions, the start for a same-day end); a clock more than
    six hours behind the anchor rolls to the next day so a window crossing midnight stays ordered.
    """
    if not anchor or anchor <= 0:
        return None
    m = _CLOCK_TZ_RE.search(text or "", max(0, start))
    if not m:
        return None
    hours, minutes = int(m.group("h")), int(m.group("mi"))
    zh, zm = int(m.group("zh")), int(m.group("zm") or 0)
    if hours > 23 or zh > 14 or zm >= 60:
        return None
    offset = (-1 if m.group("sign") in "-−–" else 1) * (zh + zm / 60)
    tz = timezone(timedelta(hours=offset))
    base = datetime.fromtimestamp(int(anchor), tz)
    try:
        ts = int(base.replace(hour=hours, minute=minutes, second=0, microsecond=0).timestamp())
    except ValueError:
        return None
    return ts + 86400 if ts <= int(anchor) - 6 * 3600 else ts


def maintenance_completed(item: Item):
    """The completion phrase in the title, or in the opening of a post (tweets have no title)."""
    return _completion_match(item.title or "") or _completion_match((item.text or item.full or "")[:240])


def extract_completion(item: Item, match) -> dict:
    """`maint_completed_ts`: the stated completion clock when the sentence names one, else the
    post's own timestamp (the publisher posts "maintenance has been completed" as the doors open)."""
    text = item.full or item.text or ""
    ref = item.published_ts or item.reference_ts or None
    completed_ts = None
    for s in sentences(text):
        inner = _completion_match(s)
        if not inner:
            continue
        after = [dt for dt in find_datetimes(s, ref) if dt.start >= inner.end()]
        # A listing day does not establish the day of a bare completion clock.
        completed_ts = after[0].ts if after else _clock_ts_after(s, inner.end(), item.published_ts or None)
        if completed_ts:
            break
    if not completed_ts:
        completed_ts = item.published_ts or None
    return {"maint_completed_ts": int(completed_ts)} if completed_ts else {}


def extract_maintenance(item: Item) -> dict:
    text = item.full
    ref = item.published_ts or item.reference_ts or None
    completed = maintenance_completed(item)
    if completed:
        # A completion post may quote the window it just closed; those are not a new schedule.
        return extract_completion(item, completed)
    f: dict = extract_labelled(text, ref)   # labelled values win; the loop only setdefaults
    if item.game == "nte" and item.official:
        # Earlier publisher notes label the first line merely `Duration` under
        # [Maintenance & Compensation], not `Maintenance Period`.
        section = re.search(r"(?:\[)?Maintenance(?:\s+Window)?\s*&\s*Compensation(?:\])?\s*"
                            r"(?:●\s*)?Duration\s*:\s*([^\n]+)", text, re.I)
        ranges = find_time_ranges(section.group(1), ref) if section else []
        if len(ranges) == 1:
            f.setdefault("maint_start_ts", ranges[0][0])
            f.setdefault("maint_end_ts", ranges[0][1])
    for s in sentences(text):
        extension = MAINT_EXTEND_RE.search(s)
        if extension:
            # Only a timestamp following the extension phrase is evidence of the new end;
            # the sentence may also quote the original window or later unrelated dates.
            after = [dt for dt in find_datetimes(s, ref) if dt.start >= extension.end()]
            new_end = after[0].ts if after else _clock_ts_after(s, extension.end(), item.published_ts or None)
            if new_end:
                f["maint_end_ts"] = new_end
                f["maint_extended"] = True
            continue
        rngs = find_time_ranges(s, ref)
        if (rngs and (MAINT_WORDS.search(s) or "maintenance" in s.lower())
                and not MAINT_EXCLUDE.search(s) and _starts_window(s)):
            f.setdefault("maint_start_ts", rngs[0][0])
            f.setdefault("maint_end_ts", rngs[0][1])
            continue
        found = find_datetimes(s, ref)
        if not found:
            continue
        if PRE_WORDS.search(s) and not re.search(r"\b(?:end|ends|until|close|closes)\b", s, re.I):
            f.setdefault("preinstall_ts", found[0].ts)
            continue
        if MAINT_WORDS.search(s) and not MAINT_EXCLUDE.search(s) and _starts_window(s):
            f.setdefault("maint_start_ts", found[0].ts)
            if len(found) > 1 and found[1].ts > found[0].ts and \
                    re.search(r"[-–—~〜]|\bto\b|\buntil\b|\band\s+(?:then\s+)?(?:ends?|concludes?|finishes?)\b",
                              s[found[0].end:found[1].start], re.I):
                f.setdefault("maint_end_ts", found[1].ts)
            elif "maint_end_ts" not in f and "maint_start_ts" in f:
                # `begins at 06:00 (UTC+8) and ends at 11:00 (UTC+8)` names the end as a clock only.
                end_words = re.search(
                    r"\b(?:and\s+(?:then\s+)?(?:ends?|concludes?|finishes?)|until|to)\b", s[found[0].end:], re.I)
                if end_words:
                    end_clock = _clock_ts_after(s, found[0].end + end_words.end(), f["maint_start_ts"])
                    if end_clock and int(end_clock) > int(f["maint_start_ts"]):
                        f.setdefault("maint_end_ts", end_clock)
    if item.game == "endfield":
        # The publisher prints Asia and Americas/Europe windows separately. A
        # single global card is safe only when both explicit windows agree in UTC.
        asia = re.search(r"\bAsia\s+Server\s*:", text, re.I)
        west = re.search(r"\bAmericas\s*/\s*Europe\s+Server\s*:", text, re.I)
        if asia or west:
            ar = find_time_ranges(text[asia.end():west.start()], ref) if asia and west and asia.end() < west.start() else []
            wr = find_time_ranges(re.split(r"▼//|■", text[west.end():], maxsplit=1)[0], ref) if west else []
            if len(ar) == len(wr) == 1 and ar[0] == wr[0]:
                f["maint_start_ts"], f["maint_end_ts"] = ar[0]
                f["regional_windows_agree"] = True
            else:
                f.pop("maint_start_ts", None)
                f.pop("maint_end_ts", None)
                f["regional_windows_unresolved"] = True
    postponed_to = None
    for s in sentences(text):
        check = MAINT_POSTPONE_TO_RE.search(s)
        if check:
            after = [dt for dt in find_datetimes(s, ref) if dt.start >= check.end()]
            if after:
                postponed_to = after[0].ts
                break
    postpone_text = f"{item.title or ''}\n{text[:500]}"
    postponed = MAINT_POSTPONE_RE.search(postpone_text)
    if postponed and re.search(r"\b(?:not|never)\s+(?:(?:be|been)\s+)?(?:postponed|delayed)\b", postponed.group(), re.I):
        postponed = None
    if postponed_to and postponed:
        # A rescheduled notice may quote the abandoned window first. The replacement date is the
        # only start it establishes; an end that no longer follows it is dropped.
        f["maint_start_ts"] = postponed_to
        if f.get("maint_end_ts") is not None and int(f["maint_end_ts"]) <= postponed_to:
            f.pop("maint_end_ts", None)
        postponement_moved = True
    else:
        postponement_moved = False
    # A TBA notice can quote the original window; those dates are not a replacement.
    tba = postponed and re.search(r"\b(?:until further notice|to a later date)\b", postpone_text, re.I)
    if postponed and not postponement_moved and (
            tba or ("maint_start_ts" not in f and "maint_end_ts" not in f)):
        if tba:
            for key in ("maint_start_ts", "maint_end_ts", "preinstall_ts"):
                f.pop(key, None)
        f["maint_postponed"] = True
    if "maint_start_ts" in f and "maint_end_ts" not in f:
        hours = find_duration_hours(text)
        if hours:
            f["maint_end_ts"] = int(f["maint_start_ts"] + hours * 3600)
    # "Now available" establishes availability BY publication, never an exact
    # opening clock. Preserve the evidence separately; explicit body clocks win.
    if item.game not in ("endfield", "nte", "silverpalace") and "preinstall_ts" not in f and item.published_ts and \
            PRE_WORDS.search(f"{item.title or ''}\n{text[:400]}") and \
            re.search(r"now\s+(?:available|open)|has\s+(?:begun|started)|is\s+now\s+live", text, re.I):
        f["preinstall_available"] = True
        f["preinstall_announced_ts"] = int(item.published_ts)
    # An Endfield notice may say it is already available without a start clock.
    # Preserve this as availability evidence, never as an exact opening time.
    if item.game == "endfield" and item.official and item.source == "endfield" and re.search(
        r"\bpre-?download\b[^.\n]{0,200}\bis\s+now\s+available\b", text, re.I
    ):
        f["preinstall_available"] = True
    m = COMP_RE.search(text)
    if m:
        comp = m.group(1).strip(" .;,")
        if re.search(r"\d", comp):
            f["compensation"] = comp
    if item.game == "endfield":
        comp = re.search(
            r"\bUpdate\s*&\s*Maintenance\s+Compensation\b\s*"
            r"(?::\s*|[\s\S]{0,150}?Compensation\s+Details\s*:\s*)"
            r"\[([^\]\n]{2,40})\]\s*[×x]\s*([\d,]+)", text, re.I)
        if comp:
            f["compensation"] = f"{comp.group(1).strip()} ×{comp.group(2)}"
    if item.images:
        f["notice_images"] = item.images[:1]
    return f


# What separates the words of a name: space, the SP-variant dot (Dan Heng • Imbibitor Lunae), '&'
# (Topaz & Numby), ':' and the star HoYoverse put INSIDE a name in HSR 4.7 — "Aeon ★ Aha" is the
# character's name as the notice, the calendar and the wiki all write it (HoYoLAB 47385253 /
# X 2119988418708955289, 2026-11-10). Read with the old class the star was a foreign character,
# plausible_name() refused the whole name and the card's phase 1 lost its debut 5★.
NAME_WORDS = re.compile(r"[\s•·&:★☆]+")
# A 3+ digit run is a year, a post id or a timestamp glued to a name, never part of one — except
# the level tag HSR 4.7 made part of one: "Silver Wolf LV.999" (same notice). The tag is cut
# before the test, so any OTHER long number still disqualifies the name ("2026", "47385253").
_LEVEL_TAG = re.compile(r"\bLV\.?\s?\d{1,4}\b", re.I)


def _long_number(name: str) -> bool:
    """True when `name` carries a 3+ digit run that is not a level tag."""
    return bool(re.search(r"\d{3,}", _LEVEL_TAG.sub("", name)))


def _clean_name(raw: str) -> str:
    name = re.sub(r"\s+", " ", re.sub(r"\s*[\(（][^)）]*[\)）]\s*", " ", raw)).strip(" .,;:!")
    return name if 1 < len(name) <= 40 and not (re.search(r"https?://", name) or _long_number(name)) else ""


# words that never appear in a character name — a "name" containing one is an extraction slip
NOT_A_NAME = {
    "character", "characters", "resonator", "resonators", "agent", "agents", "banner", "banners",
    "wish", "wishes", "warp", "warps", "convene", "convenes", "signal", "search", "event", "events",
    "weapon", "weapons", "cone", "cones", "w-engine", "w-engines", "engine", "version", "phase", "half",
    "tba", "tbd", "unknown", "rerun", "re-run", "reruns", "boosted", "rate", "rates", "drop", "limited",
    "star", "stars", "rank", "s-rank", "a-rank", "exclusive", "featured", "promotional", "reward", "rewards",
    "update", "maintenance", "livestream", "program", "broadcast", "http", "https", "www",
}
_NAME_CHARS = re.compile(r"[^\W\d_][\w'’.\-&•·:★☆ ]*")


def plausible_name(name: str) -> bool:
    """True for something that can be a character name: starts with a letter, ≤ 32 chars,
    1-6 words, letters/digits/space/'-.&•·: only, no 3+ digit runs, no generic words
    ('Event', 'Wish', 'Character' …). 'March 7th', 'Soldier 11', 'Topaz & Numby',
    'Dan Heng • Imbibitor Lunae', 'Aeon ★ Aha', 'Silver Wolf LV.999' pass; 'Event Wish', '2026',
    'Character Event' don't."""
    if not name or len(name) > 32 or _long_number(name) or not _NAME_CHARS.fullmatch(name):
        return False
    words = [w for w in NAME_WORDS.split(name) if w]
    if not 1 <= len(words) <= 6 or all(_LEVEL_TAG.fullmatch(w) for w in words):
        return False                                    # a level tag is part of a name, not one
    return not any(w.lower().strip(".'’-") in NOT_A_NAME for w in words)


# A banner notice that announces NO phase banner: WuWa's Reverb Convene ("[Starpath Reverbs]
# Reverb Resonator Convene", Kuro 5065; "Starpath Reverbs II" in 3.8) and Genshin's Chronicled
# Wish. The card lists such a banner on its own `※ <label>: names` line (cards.banners_block),
# under the same label the wiki reader uses (gachawiki.SPECIAL_KIND) so both sources meet on
# one line: the banner's own bracketed name for WuWa, the kind "Chronicled Wish" for Genshin.
# What the notice is ABOUT decides, never a passing mention: the title names the banner, or
# — for an untitled X post — its first sentence does, and the notice is then no phase notice
# (no Phase I/II marker, no Event Wish / Featured Resonator Convene in that same opening). A
# phase notice that lists the Chronicled Wish next to its Event Wishes ("Event Wishes Notice -
# Phase II ... The Chronicled Wish will also be available"), a post announcing both, or a
# Special Program recap ("Second Half/Phase: Zibai, Linnea, Chronicled Wish") all keep their
# phase — read as special, their 5★ would have left the phase line for the `※` line.
SPECIAL_NOTICE = re.compile(r"\breverbs?\s+(?:resonator\s+)?convene\b|\bchronicled\s+wish\b", re.I)
# The ordinary banner kinds in the same opening: then the special banner is a side note.
ORDINARY_NOTICE = re.compile(r"\bevent\s+wish(?:es)?\b|\bfeatured\s+(?:resonator|weapon)\s+convene\b|"
                             r"\bcharacter\s+event\b", re.I)
_BRACKET_TITLE = re.compile(r"[\[【]([^\]】\n]{2,60})[\]】]")


def _notice_lead(item: Item) -> str:
    """The title and the first sentence (or line) of the body: what the notice is about."""
    text = (item.text or "").lstrip()
    first = re.split(r"(?<=[.!?。！])\s|\n", text, maxsplit=1)[0][:240]
    return f"{item.title or ''}\n{first}"


# An untitled post names the Reverb Convene in prose: "Starpath Reverbs II is a Reverb Resonator
# Convene!" — the Title Case run before "is a Reverb" is the banner's name (the card's label).
_PROSE_REVERB = re.compile(
    r"(?:^|[\n.!?,:;—–-]\s*)(?:[Tt]he\s+)?((?:[A-Z\d\u2160-\u217f][\w'’:-]*|of|the|and|in)"
    r"(?:\s+(?:[A-Z\d\u2160-\u217f][\w'’:-]*|of|the|and|in)){0,5}?)"
    r"\s+(?i:is\s+(?:an?\s+)?(?:new\s+)?reverb)")


def _special_banner_label(item: Item, phase: int | None = None) -> str:
    """'' for an ordinary phase notice; the card label for a special one. `phase` is the
    notice's own Phase I/II reading (kept for the caller's record). The title decides when it
    names the special banner; otherwise the opening sentence does, and only when the special
    banner is the FIRST kind it names — before any Phase I/II or Event Wish / Featured
    Resonator Convene. "Chronicled Wish "X" is now available in Phase II!" is about the
    Chronicled Wish; "Phase II: Zibai, Linnea, Chronicled Wish" is about the phase."""
    m = SPECIAL_NOTICE.search(item.title or "")
    if not m:
        lead = _notice_lead(item)
        m = SPECIAL_NOTICE.search(lead)
        if not m:
            return ""
        others = [x.start() for rx in (ORDINARY_NOTICE, PHASE1, PHASE2) for x in [rx.search(lead)] if x]
        if others and min(others) < m.start():
            return ""
    if m.group().lower().startswith("chronicled"):
        return "Chronicled Wish"
    head = f"{item.title or ''}\n{(item.text or '')[:400]}"
    b = (_BRACKET_TITLE.search(item.title or "") or _BRACKET_TITLE.search(head)
         or re.search(r"[\[【]([^\]】\n]{2,60})[\]】]\s+is\s+an?\s+reverb", item.text or "", re.I)
         or _PROSE_REVERB.search(head))
    name = _clean_name(unicodedata.normalize("NFKC", b.group(1))) if b else ""
    return name if name and not SPECIAL_NOTICE.search(name) and plausible_name(name) else "Reverb Convene"


def extract_banner(item: Item) -> dict:
    """Conservative: only quoted names that directly follow '5-star character' /
    'S-Rank Agent' / '5-star Resonator' (and 4★ equivalents). Weapons never match.
    A 4★ list that contains anything implausible (or a name that is also a 5★) is flagged
    `banner_four_unsure` -> the card shows TBA instead of a possibly wrong list."""
    text = item.full
    five: list[str] = []
    four: list[str] = []
    four_unsure = False
    for s in sentences(text):
        for rx, bucket in ((FIVE_RE, five), (FOUR_RE, four)):
            m = rx.search(s)
            if not m:
                continue
            tail = s[m.end(): m.end() + 260]
            # Publisher's ZZZ channel notice explicitly introduces the selectable
            # rescreening roster this way (3.1 HoYoLAB 46329735). Strip only
            # this exact lead; otherwise the first agent is mistaken for prose.
            if (rx is FIVE_RE and item.game == "zzz" and item.source == "hoyolab" and item.official
                    and re.search(r"\blimited[-\s]time\s+channels?\b", item.title or "", re.I)):
                tail = re.sub(r"^\s+available\s+for\s+selection\s+include\s*:\s*", " ", tail, flags=re.I)
            other = (FOUR_RE if rx is FIVE_RE else FIVE_RE).search(tail)
            if other:                                   # stop at the next star tier
                tail = tail[: other.start()]
            # Which style is this notice? HoYoverse writes characters bare and quotes the
            # weapons; other official posts quote the characters too. The first character after
            # the star-tier phrase decides, so a quoted name is never read as a bare one.
            run = TIER_STOP.split(tail, maxsplit=1)[0]
            # A quote that follows the gacha-mode phrase is the CHANNEL's name, not a
            # character's (see CHANNEL_MODE) — the run ends where the mode phrase begins, so a
            # quoted agent followed by its channel reads as the agent alone.
            run = _cut_channel_mode(run)
            quoted = [_clean_name(q) for q in QUOTED.findall(run)]
            # `"Epithet" Name` beats every other reading: the bare name after a closing quote is
            # the character, and the quote is the banner it is featured on. Strictly additive --
            # when no quote is followed by a usable name this list is empty and the original
            # bare/quoted decision below runs exactly as before.
            titled = [n for n in (_clean_name(p) for p in EPITHET_NAME.findall(run))
                      if plausible_name(n) and n.lower() not in NAME_FILLER]
            if titled:
                names = titled
            elif QUOTED_FIRST.match(tail):
                names = quoted
            else:
                names = [n for n in bare_names(tail) if plausible_name(n)]
                if not names and quoted:
                    # Fallback for notices that quote their characters. Only when a NAME could
                    # sit between the tier phrase and the quote -- prose there means the quote is
                    # a banner title from another clause (see PROSE_BETWEEN), and so does a
                    # gacha-mode phrase: 'Agent Phoenix Signal Search "Into the Flames of Life"'
                    # quotes the CHANNEL, the agent is the bare word before it (see CHANNEL_MODE).
                    q = OPEN_QUOTE.search(tail)
                    between = tail[: q.start()] if q else ""
                    names = [] if (PROSE_BETWEEN.search(between) or CHANNEL_MODE.search(between)) else quoted
            for n in names:
                if not n:
                    continue
                if not plausible_name(n):
                    if bucket is four:
                        four_unsure = True
                    continue
                if n not in bucket:
                    bucket.append(n)
    if any(n in five for n in four):
        four_unsure = True
        four = [n for n in four if n not in five]
    if not five and not four and not four_unsure:
        return {}
    phase = 1 if PHASE1.search(item.full[:600]) else 2 if PHASE2.search(item.full[:600]) else None
    out = {"banner_five": five, "banner_four": four, "banner_four_unsure": four_unsure, "banner_phase": phase}
    special = _special_banner_label(item, phase)
    if special:
        # A banner outside the phases (see SPECIAL_NOTICE). Its names are the card's
        # `※ <label>:` line and never a phase list — read as a phase, Kuro 5065 ("[Starpath
        # Reverbs] Reverb Resonator Convene", six selectable 5★, posted the day before 3.5
        # went live) was a phase-1 notice naming six characters.
        out["banner_special"] = special
        out["banner_phase"] = None
    # Official Convene / Wish posts on X often omit "Version X.Y" and state only a duration window
    # (e.g. WuWa tweet 2112740670930604168: "2026-10-22 10:00 - 2026-11-11 11:59 (server time)").
    # Never rendered as a clock timestamp; used solely to match the active version/phase window.
    bts = next(
        (t.ts for t in find_datetimes(item.full, ref_ts=item.published_ts or None, default_offset=8.0)
         if not item.published_ts or item.published_ts - 7 * 86400 <= t.ts <= item.published_ts + 45 * 86400),
        0,
    )
    if TS_MIN <= bts <= TS_MAX:
        out["banner_start_ts"] = bts
    return out


_ENDFIELD_RATEUP = re.compile(
    r"(?:Rate[- ]?UP\s+6\s*[★⭐]\s+operator\s+\[([^\]\n]{1,60})\]|"
    r"6\s*[★⭐]\s+operator\s+\[([^\]\n]{1,60})\]\s+is\s+(?:on\s+)?Rate[- ]?UP)", re.I)
_ENDFIELD_BANNER_VERSION = re.compile(
    r"\bAvailability\s*:\s*(?:opens\s+)?after\s+\[([^\]\n]{2,80})\]\s+version\s+(?:update|release)\b", re.I)


def _extract_endfield_banner(item: Item) -> dict:
    if (not item.official or not re.search(r"\bchartered\s+headhunting\b", item.title or "", re.I)):
        return {}
    matches = {_clean_name(m.group(1) or m.group(2)) for m in _ENDFIELD_RATEUP.finditer(item.full)}
    if len(matches) != 1 or not all(plausible_name(n) for n in matches):
        return {}
    association = _ENDFIELD_BANNER_VERSION.search(item.full)
    if association:
        return {"banner_five": list(matches), "banner_four": [], "banner_four_unsure": False,
                "banner_phase": 1, "version_name": association.group(1).strip()}
    # A mid-version Chartered notice anchors to the calendar instead of the
    # version ("Availability: Nov. 5, 2026 at 12:00 (server time) – Before
    # version update and maintenance" — 1.6's second banner). Its own words
    # prove it is not a launch banner; the merge phases it by timing against
    # the official window it lands in (1.7's gold-standard card kept the same
    # rule for its RE-Factor rows). A bare server-time date without that
    # closing phrase still proves nothing and is dropped.
    availability = re.search(r"\bAvailability\s*:\s*([^·\n]{1,250})", item.full, re.I)
    if (not availability
            or not re.search(r"\bbefore\s+(?:the\s+)?(?:next\s+)?version\s+update\s+and\s+maintenance\b",
                             availability.group(1), re.I)
            or _ENDFIELD_BANNER_VERSION.search("Availability: " + availability.group(1))):
        return {}
    if not re.fullmatch(r"\[[^\]\n]{2,80}\]\s+Chartered\s+Headhunting", str(item.title or "").strip(), re.I):
        return {}
    bts = next(
        (t.ts for t in find_datetimes(availability.group(1), ref_ts=item.published_ts or None,
                                      default_offset=8.0, require_tz=False)
         if not item.published_ts or item.published_ts - 7 * 86400 <= t.ts <= item.published_ts + 45 * 86400),
        0,
    )
    # This server-local date is an internal phase/window association anchor,
    # never a globally asserted start or a rendered maintenance timestamp.
    out = {"banner_five": list(matches), "banner_four": [], "banner_four_unsure": False,
           "banner_phase": None}
    if TS_MIN <= bts <= TS_MAX:
        out["banner_start_ts"] = bts
    return out


_ENDFIELD_UPDATE_TITLE = re.compile(r"^\s*\[([^\]\n]{2,80})\]\s+version\s+update\s+notes\b", re.I)
_ENDFIELD_SECTION = re.compile(r"(?<!\d)\d+\.\s*\[([^\]\n]{1,100})\]\s+"
                               r"(Chartered\s+Headhunting|RE-Factor\s+Headhunting(?:\s*#\d+)?)\b", re.I)
_ENDFIELD_ANY_SECTION = re.compile(r"(?<!\d)\d+\.\s*\[[^\]\n]{1,100}\]|■|▼//", re.I)


def _endfield_update_banners(item: Item) -> list[Extract]:
    """Read explicitly rate-up operators from the publisher's numbered update sections.

    Chartered banners and RE-Factor banners have separate schedules. Do not use
    operator-pool lists, weapons, or assume a RE-Factor shares the Chartered phase.
    """
    title = _ENDFIELD_UPDATE_TITLE.search(item.title or "")
    if not item.official or not title:
        return []
    version_name = title.group(1).strip()
    text = item.text or ""
    head = re.search(r"\bNew\s+Headhunting\s+Events\s+and\s+Issues\b", text, re.I)
    if not head:
        return []
    text = text[head.end():]
    end = re.search(r"■\s*New\s+Events\b|▼//", text, re.I)
    if end:
        text = text[:end.start()]
    found = []
    for section in _ENDFIELD_SECTION.finditer(text):
        stop = _ENDFIELD_ANY_SECTION.search(text, section.end())
        body = text[section.end():stop.start() if stop else len(text)]
        rateups = {_clean_name(m.group(1) or m.group(2)) for m in _ENDFIELD_RATEUP.finditer(body)}
        if len(rateups) != 1 or not all(plausible_name(n) for n in rateups):
            continue
        # The rate-up must be stated as details for this exact banner, not a
        # quoted operator appearing later in an unrelated description.
        details = re.search(r"\bHeadhunting\s+Details\s*:\s*\[([^\]\n]+)\]", body, re.I)
        if not details or details.group(1).strip().casefold() != section.group(1).strip().casefold():
            continue
        availability = re.search(r"\bAvailability\s*:\s*([^·\n]{1,250})", body, re.I)
        if not availability:
            continue
        association = _ENDFIELD_BANNER_VERSION.search("Availability: " + availability.group(1))
        first = bool(association and association.group(1).strip().casefold() == version_name.casefold())
        before_update = bool(re.search(r"\bbefore\s+(?:the\s+)?(?:next\s+)?version\s+update\s+and\s+maintenance\b",
                                       availability.group(1), re.I))
        found.append((section.group(1).strip(), section.group(2).lower(), next(iter(rateups)), first, before_update))
    chartered = [row for row in found if row[1].startswith("chartered")]
    out = []
    if len(chartered) in (1, 2) and chartered[0][3] and (len(chartered) == 1 or chartered[1][4]):
        for phase, row in enumerate(chartered, 1):
            out.append(Extract(item=item, kind="banner", version=None,
                               fields={"banner_five": [row[2]], "banner_four": [], "banner_phase": phase,
                                       "banner_four_unsure": False, "version_name": version_name}))
    declared = [m for m in _ENDFIELD_SECTION.finditer(text) if m.group(2).lower().startswith("chartered")]
    if end and len(chartered) in (1, 2) and len(declared) == len(chartered) and out:
        # This is the published inventory, not proof a later notice cannot add
        # another banner. Keep discovery open; don't fabricate an empty slot.
        out[0].fields["endfield_chartered_count"] = len(chartered)
    for banner_name, family, operator, _, _ in found:
        if family.startswith("re-factor"):
            out.append(Extract(item=item, kind="banner", version=None,
                               fields={"banner_five": [operator], "banner_special": f"RE-Factor — {banner_name}",
                                       "version_name": version_name}))
    return out


def _endfield_event_operator_rewards(item: Item) -> list[Extract]:
    """Extract explicit new event-claim operators, never a headhunting rate-up.

    Only official named update notes and a bounded New Events section count. An
    operator-pool listing, banner, weapon or speculative claim is not a reward.
    """
    title = _ENDFIELD_UPDATE_TITLE.search(item.title or "")
    if (not item.official or item.game != "endfield" or item.source != "endfield" or not title
            or type(item.published_ts) is not int or item.published_ts <= 0
            or not re.fullmatch(r"[0-9]{1,32}", str(item.id or ""))):
        return []
    try:
        url = urlparse(item.url or "")
        if (url.scheme != "https" or url.hostname != "endfield.gryphline.com" or url.username or url.password
                or url.port not in (None, 443) or url.query or url.fragment
                or url.path != f"/en-us/news/{item.id}"):
            return []
    except ValueError:
        return []
    text = item.text or ""
    section = re.search(r"■\s*New\s+Events\b", text, re.I)
    if not section:
        return []
    body = text[section.end():]
    end = re.search(r"▼//", body, re.I)
    if end:
        body = body[:end.start()]
    rewards = {"5": [], "4": []}
    pattern = re.compile(
        r"\bEvent\s+Details\s*:[^\n]{0,300}?\b(?:to\s+claim|can\s+claim)\s+(?:the\s+)?new\s+"
        r"(?:max[- ]potential\s+)?([45])\s*[★⭐]\s+operator\s+\[([^\]\n]{1,60})\]", re.I)
    for match in pattern.finditer(body):
        if re.search(r"\b(?:not|never|cannot|can't|may|might|could)\b", match.group(0), re.I):
            continue
        name = _clean_name(match.group(2))
        if plausible_name(name) and gachawiki.publishable_name(name) and name not in rewards[match.group(1)]:
            rewards[match.group(1)].append(name)
    if not any(rewards.values()):
        return []
    return [Extract(item=item, kind="event_operator_reward", version=None,
                    fields={"version_name": title.group(1).strip(), "endfield_event_rewards": rewards})]


def _endfield_new_operators(item: Item) -> list[Extract]:
    """Read the version's debut operators from the publisher's own section.

    The numbered update notes carry an explicit `■ New Operators` section whose
    line names every debut with its rarity ("6★ operator [Kay], 5★ operator
    [Mimino]" — 1.7). Endfield's top rarity is 6★ (the Chartered rate-up slot,
    rendered by the banner phases), so a debut 5★ is the four-equivalent and
    must reach the card on its own line; nothing is inferred from pool lists,
    weapons, or the program tweet.
    """
    title = _ENDFIELD_UPDATE_TITLE.search(item.title or "")
    if (not item.official or item.game != "endfield" or item.source != "endfield" or not title
            or type(item.published_ts) is not int or item.published_ts <= 0
            or not re.fullmatch(r"[0-9]{1,32}", str(item.id or ""))):
        return []
    try:
        url = urlparse(item.url or "")
        if (url.scheme != "https" or url.hostname != "endfield.gryphline.com" or url.username or url.password
                or url.port not in (None, 443) or url.query or url.fragment
                or url.path != f"/en-us/news/{item.id}"):
            return []
    except ValueError:
        return []
    text = item.text or ""
    section = re.search(r"■\s*New\s+Operators\b", text, re.I)
    if not section:
        return []
    body = text[section.end():]
    end = re.search(r"■|▼//", body, re.I)
    if end:
        body = body[:end.start()]
    debuts: dict[str, list[str]] = {"6": [], "5": []}
    for rarity, name in re.findall(r"([56])\s*[★⭐]\s*operator\s+\[([^\]\n]{1,60})\]", body, re.I):
        clean = _clean_name(name)
        if plausible_name(clean) and gachawiki.publishable_name(clean) and clean not in debuts[rarity]:
            debuts[rarity].append(clean)
    if not any(debuts.values()):
        return []
    return [Extract(item=item, kind="event_operator_reward", version=None,
                    fields={"version_name": title.group(1).strip(), "endfield_new_operators": debuts})]


def extract(game: Game, item: Item) -> Extract | None:
    if game.key == "silverpalace" and not item.official:
        return None
    if game.key == "nte" and maintenance_completed(item):
        # A regional-only completion is not proof of a global reopening. This
        # applies to numbered launches too, not just standalone events. Also
        # reject explicit correction/denial language in the notice opening.
        lead = f"{item.title or ''}\n{(item.text or '')[:400]}"
        if re.search(r"\b(?:asia|sea|europe|european|americas?|japan|regional|region|"
                     r"only|some|not|never|incorrect|mistake|retracted|withdrawn|"
                     r"offline|unavailable|closed|postponed|delayed|extended)\b", lead, re.I):
            return None
    kind = classify(game, item)
    if not kind:
        return None
    version = find_version(f"{item.title}\n{item.text}")
    if kind == "program":
        if game.key in ("nte", "endfield", "silverpalace") and not is_program_announcement(game, item.text, item.title):
            return None
        fields = extract_program(game, item)
        if "program_ts" not in fields:
            return None                       # no air time -> not an announcement we can post
        vn = find_version_name(item.full, version)
        if vn:
            fields["version_name"] = vn
    elif kind == "maintenance":
        if (game.key == "nte" and item.official and not maintenance_completed(item)
                and not re.search(r"\b(?:version|ver\.?)\s+\d+\.\d+\b[^\n]{0,100}\b(?:patch|update)\s+(?:notes|notice)\b",
                                  item.title or "", re.I)
                and re.search(r"\bbefore\s+(?:the\s+)?version\s+\d+\.\d+\s+ends\b", item.full[:5000], re.I)):
            # NTE's publisher also schedules maintenance INSIDE an existing
            # version (e.g. Oct 21 in v1.4). It must not replace that version's
            # launch window or be posted as a new version's maintenance.
            return None
        fields = extract_maintenance(item)
        if (
            not fields.get("maint_start_ts")
            and not fields.get("preinstall_ts")
            and not fields.get("preinstall_available")
            and not fields.get("regional_windows_unresolved")
            and not (fields.get("maint_extended") and fields.get("maint_end_ts"))
            and not fields.get("maint_postponed")
            and not fields.get("maint_completed_ts")
        ):
            return None
    else:
        fields = _extract_endfield_banner(item) if game.key == "endfield" else extract_banner(item)
        if not fields:
            return None
    return Extract(item=item, kind=kind, version=version, fields=fields)


_NTE_BOARD = re.compile(
    r"\bLimited\s+Board\s+features\s+(?:the\s+)?(?:(?:exclusive|limited)\s+)?"
    r"S[-\s]class\s+character\s+([^,.;\n]{1,60}),\s*(?:along\s+with|alongside|with)\s+"
    r"A[-\s]class\s+characters\s+([^.;\n]{1,100})", re.I)


def _nte_midversion_board(item: Item) -> list[Extract]:
    """Accept the publisher's mid-version board only with an explicit transition.

    A maintenance notice that says the current version has not ended is not
    that version's launch maintenance. Preserve the board as a candidate; merge
    requires its ending board's operator to match the locked phase-one roster.
    """
    if not item.official or item.source != "nte" or not re.search(r"\bmaintenance\b", item.title or "", re.I):
        return []
    version = re.search(r"\bbefore\s+(?:the\s+)?version\s+(\d+\.\d+)\s+ends\b", item.full, re.I)
    previous = re.search(
        r"(?:^|\n)\s*(?:※\s*)?(?:the\s+current\s+)?([A-Za-z][A-Za-z -]{0,40})['’]s\s+"
        r'["“][^"”\n]+["”]\s+Limited\s+Board\s+(?:is\s+)?(?:available\s+until|ends?\s+on)\s+([^\n]+)',
        item.text or "", re.I)
    if not previous:
        return []
    window = extract_maintenance(item)
    start, end = window.get("maint_start_ts"), window.get("maint_end_ts")
    prior_times = find_datetimes(previous.group(2), item.published_ts or item.reference_ts or None)
    if not start or len(prior_times) != 1 or not (0 <= start - prior_times[0].ts <= 2 * 3600):
        return []
    leads, fours = [], None
    for match in _NTE_BOARD.finditer(item.text or ""):
        before = (item.text or "")[max(0, match.start() - 450):match.start()]
        section = re.split(r"\b(?:New|Limited|Returning)\s+(?:Limited\s+)?S[-\s]Class\s+(?:Character|Arc)\b",
                           before, flags=re.I)[-1]
        available = re.search(r"\b(?:Available|Availability)\s*:\s*([A-Za-z]+\.?\s+\d{1,2})\s*"
                              r"\(after\s+(?:the\s+)?update\)", section, re.I)
        dates = find_datetimes(f"{available.group(1)} 00:00 (UTC+8)", item.published_ts or item.reference_ts or None) if available else []
        if len(dates) != 1 or datetime.fromtimestamp(dates[0].ts, timezone(timedelta(hours=8))).date() != \
                datetime.fromtimestamp(start, timezone(timedelta(hours=8))).date():
            continue
        lead = _clean_name(match.group(1))
        names = [_clean_name(n) for n in re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+", match.group(2), flags=re.I)]
        if not plausible_name(lead) or not names or any(not plausible_name(n) for n in names):
            continue
        if fours is not None and not _same_names(fours, names):
            return []
        fours = names
        if lead not in leads:
            leads.append(lead)
    if not leads or not fours:
        return []
    return [Extract(item=item, kind="banner", version=version.group(1) if version else None,
                    fields={"banner_five": leads, "banner_four": fours, "banner_phase": 2,
                            "banner_four_unsure": False, "nte_previous_operator": previous.group(1).strip(),
                            "nte_transition_start": start, "nte_transition_end": end})]


def extract_all(game: Game, item: Item) -> list[Extract]:
    """An NTE version patch can describe maintenance and several first-phase boards.

    Only the publisher's explicit character-board line and its associated
    after-update availability count; arcs, cosmetics, pool contents, and unphased
    boards do not. All boards must agree on their A-class lineup.
    """
    primary = extract(game, item)
    out = [primary] if primary else []
    release = releaseday.extract(game, item)
    if release:
        out.append(Extract(item=item, kind="release", version=release.pop("version"),
                           fields={"release_date_notice": release}))
    if game.key == "endfield":
        return out + _endfield_update_banners(item) + _endfield_event_operator_rewards(item) \
            + _endfield_new_operators(item)
    if game.key == "nte" and (not primary or (primary.kind == "maintenance" and not primary.version)):
        # The standalone maintenance event remains separate from the version's
        # launch window. An unnumbered board may be joined only to a uniquely
        # anchored, officially locked existing phase-one card below.
        return out + _nte_midversion_board(item)
    if (game.key != "nte" or not item.official or not primary or primary.kind != "maintenance"
            or not primary.version or not re.search(r"\b(?:patch|update)\s+(?:notes|notice)\b", item.title or "", re.I)):
        return out
    five, four = [], None
    for match in _NTE_BOARD.finditer(item.text or ""):
        before = (item.text or "")[max(0, match.start() - 450):match.start()]
        # A prior section's availability cannot establish this board's phase.
        section = re.split(r"\b(?:New|Limited|Returning)\s+(?:Limited\s+)?S[-\s]Class\s+(?:Character|Arc)\b",
                           before, flags=re.I)[-1]
        if not re.search(r"\b(?:available|availability)\s*:\s*[^\n]{0,100}\bafter\s+(?:the\s+)?update\b",
                         section, re.I):
            continue
        lead = _clean_name(match.group(1))
        names = [_clean_name(n) for n in re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+", match.group(2), flags=re.I)]
        if not plausible_name(lead) or not names or any(not plausible_name(n) for n in names):
            continue
        if four is not None and not _same_names(four, names):
            return out
        four = names
        if lead not in five:
            five.append(lead)
    if five and four:
        out.append(Extract(item=item, kind="banner", version=primary.version,
                           fields={"banner_five": five, "banner_four": four, "banner_phase": 1,
                                   "banner_four_unsure": False}))
    return out


# --------------------------------------------------------------------------- merging
_ENDFIELD_NAME = re.compile(
    r"\[([^\]\n]{2,80})\]\s+(?:version\s+(?:pre-?download|update|preview)|"
    r"version\s+preview\s+(?:special\s+)?program)", re.I)
_ENDFIELD_QUOTED_PROGRAM = re.compile(
    r'["“]([^"”\n]{2,80})["”]\s+(?:version\s+preview\s+)?special\s+program\b', re.I)


def assign_endfield_identities(game: Game, extracts: list[Extract], records: dict,
                               overrides: dict | None = None, maintenance_versions: dict | None = None) -> None:
    """Associate exact names and times, or an explicitly reviewed program-to-name link.

    An unnamed program retains its stable `program:<air-time>` identity; a program
    announcement that carried its own version number keeps that numeric identity.
    A reviewed link requires the locked announcement URL, or that exact official
    announcement in the current batch, and an independently fetched official named notice URL;
    it cannot merge already-existing name-keyed delivery state.
    An accepted link is carried in extract fields so each feature can persist it.
    """
    known = records if isinstance(records, dict) else {}
    maint = maintenance_versions if isinstance(maintenance_versions, dict) else {}
    names: dict[str, set[str]] = {}
    times: dict[int, set[str]] = {}
    bindings: dict[str, set[str]] = {}
    for ver, record in known.items():
        if not isinstance(record, dict):
            continue
        data = record.get("data") if isinstance(record.get("data"), dict) else {}
        name = data.get("version_name") or (ver[5:] if ver.startswith("name:") else "")
        if isinstance(name, str) and name.strip():
            names.setdefault(name.strip().casefold(), set()).add(ver)
        if type(data.get("program_ts")) is int:
            times.setdefault(data["program_ts"], set()).add(ver)
        if isinstance(data.get("endfield_bound_name"), str) and data["endfield_bound_name"].strip():
            bindings.setdefault(ver, set()).add(data["endfield_bound_name"].strip())
    for ver, record in maint.items():
        if isinstance(record, dict) and isinstance(record.get("endfield_bound_name"), str) and record["endfield_bound_name"].strip():
            bindings.setdefault(ver, set()).add(record["endfield_bound_name"].strip())
    for ver, values in bindings.items():
        known_names = {n for n, ids in names.items() if ver in ids}
        conflict = len({v.casefold() for v in values} | known_names) > 1
        for name in {v.casefold() for v in values} | known_names:
            ids = names.setdefault(name, set())
            ids.add(ver)
            if conflict:
                ids.add("<conflicting-bound-name>")
    # A named maintenance record may have already sent alerts independently.
    # It is a collision, not state that can be silently merged or replayed.
    for ver in maint:
        if isinstance(ver, str) and ver.startswith("name:"):
            names.setdefault(ver[5:].casefold(), set()).add(ver)

    def read_name(e):
        if e.kind in ("banner", "event_operator_reward"):
            return str(e.fields.get("version_name") or "").strip()
        text = e.item.full[:800] if e.kind == "program" else e.item.title or ""
        match = _ENDFIELD_NAME.search(text)
        if (not match and e.kind == "program" and e.item.official and e.item.source == "x"
                and is_program_announcement(game, e.item.text, e.item.title)):
            match = _ENDFIELD_QUOTED_PROGRAM.search(text)
        return match.group(1).strip() if match else ""

    links = (overrides or {}).get("_program_links") if isinstance(overrides, dict) else None
    proposals: list[tuple[str, str, dict, int]] = []
    receipts: dict[str, dict] = {}
    if isinstance(links, dict) and len(links) <= 32:
        for ver, link in links.items():
            # The key must be the record's own identity: `program:<air-time>` for an
            # unnamed program, or the plain version number when the announcement
            # itself carried the number (find_version keyed the record "2.0").
            if not isinstance(ver, str) or not isinstance(link, dict):
                continue
            program_key = bool(re.fullmatch(r"program:[0-9]{10}", ver))
            if not program_key and version_key(ver) == (0, 0):
                continue
            name, announcement, evidence, proof = (link.get(k) for k in
                                                    ("name", "announcement_url", "notice_url", "proof_url"))
            if (not isinstance(name, str) or not 2 <= len(name.strip()) <= 80 or name != name.strip()
                    or any(ch in name for ch in "\n\r[]") or not isinstance(announcement, str)
                    or not isinstance(evidence, str) or not isinstance(proof, str)):
                continue
            try:
                parsed = urlparse(proof)
                if (parsed.scheme != "https" or parsed.hostname not in
                        {"endfield.gryphline.com", "x.com", "twitter.com", "www.youtube.com", "youtu.be"}
                        or parsed.username or parsed.password or parsed.port not in (None, 443)):
                    continue
            except ValueError:
                continue
            record = known.get(ver)
            data = record.get("data") if isinstance(record, dict) else None
            # Either a previously locked announcement or the exact official
            # announcement fetched in this same batch can establish the program.
            # Do not use a fresh extract to override an existing untrusted record.
            pts: int | None = None
            if ver not in known:
                if program_key:
                    matching_programs = [e for e in extracts if e.item.game == "endfield" and e.item.official
                                         and e.item.source == "x" and e.item.url == announcement
                                         and e.kind == "program" and e.fields.get("program_ts") == int(ver[8:])
                                         and is_program_announcement(game, e.item.text, e.item.title)]
                else:
                    # A numeric key names the version itself; the in-batch announcement
                    # whose own text produced that exact number identifies it.
                    matching_programs = [e for e in extracts if e.item.game == "endfield" and e.item.official
                                         and e.item.source == "x" and e.item.url == announcement
                                         and e.kind == "program" and e.version == ver
                                         and type(e.fields.get("program_ts")) is int
                                         and is_program_announcement(game, e.item.text, e.item.title)]
                if len(matching_programs) != 1:
                    continue
                pts = int(matching_programs[0].fields["program_ts"])
            elif not isinstance(data, dict) or not announcement_locked(data) or data.get("source_url") != announcement:
                continue
            elif program_key:
                if data.get("program_ts") != int(ver[8:]):
                    continue
                pts = int(ver[8:])
            else:
                if type(data.get("program_ts")) is not int:
                    continue
                pts = data["program_ts"]
            previous = bindings.get(ver, set())
            if previous and {v.casefold() for v in previous} != {name.casefold()}:
                continue
            if any(e.item.game == "endfield" and e.item.official and e.item.source == "endfield" and e.item.url == evidence
                   and e.kind in ("maintenance", "banner") and read_name(e).casefold() == name.casefold()
                   for e in extracts):
                proposals.append((ver, name, {"name": name, "announcement_url": announcement,
                                               "notice_url": evidence, "proof_url": proof}, pts))
    for ver, name, receipt, pts in proposals:
        # Reject ambiguous or already-owned names, as well as two reviewed
        # programs claiming the same name in this run. Never migrate IDs.
        if names.get(name.casefold(), set()) - {ver}:
            continue
        if len({v for v, n, _, _ in proposals if n.casefold() == name.casefold()}) != 1:
            continue
        if any(e.item.game == "endfield" and e.kind == "program" and e.fields.get("program_ts")
               and e.fields["program_ts"] != pts and read_name(e).casefold() == name.casefold()
               for e in extracts):
            continue
        old_names = {n for n, ids in names.items() if ver in ids}
        if old_names and old_names != {name.casefold()}:
            continue
        names.setdefault(name.casefold(), set()).add(ver)
        bindings.setdefault(ver, set()).add(name)
        receipts[ver] = receipt

    for e in extracts:
        if e.item.game != "endfield" or e.kind != "program":
            continue
        if not is_program_announcement(game, e.item.text, e.item.title):
            e.version = None
            continue
        # A number attached to a future reveal is not the identity of the
        # unnamed current update (the official 1.7 / 2.0 reveal example).
        if e.version and re.search(r"\b" + re.escape(e.version) + r"\s+reveal\b", e.item.full, re.I):
            e.version = None
        name = read_name(e)
        pts = e.fields.get("program_ts")
        candidates = times.get(pts, set()) if pts else set()
        name_candidates = names.get(name.casefold(), set()) if name else set()
        if len(candidates) == 1:
            e.version = next(iter(candidates))
        elif len(candidates) > 1 or len(name_candidates) > 1:
            e.version = None
        elif name_candidates:
            candidate = next(iter(name_candidates))
            old_data = (known.get(candidate) or {}).get("data") or {}
            old_pts = old_data.get("program_ts") if isinstance(old_data, dict) else None
            seen_times = {at for at, ids in times.items() if candidate in ids}
            e.version = candidate if (not old_pts or old_pts == pts) and (not seen_times or pts in seen_times) else None
        elif not e.version:
            e.version = "name:" + name if name else (f"program:{int(pts)}" if pts else None)
        if name and e.version and any(e.version in ids and existing != name.casefold()
                                      for existing, ids in names.items()):
            e.version = None
        if name and e.version:
            e.fields["version_name"] = name
            names.setdefault(name.casefold(), set()).add(e.version)
        if pts and e.version:
            times.setdefault(int(pts), set()).add(e.version)
    for e in extracts:
        if e.item.game != "endfield" or e.kind == "program":
            continue
        name = read_name(e)
        if not name:
            continue
        candidates = names.get(name.casefold(), set())
        if len(candidates) == 1:
            e.version = next(iter(candidates))
        elif not candidates:
            # An official publisher notice whose own text carries the version
            # number keeps the existing numeric identity instead of splitting
            # into a second name-keyed record: the number in the notice is the
            # evidence, not proximity. Only a record still waiting for any name
            # qualifies — one already named, bound or key-prefixed keeps the
            # name: fallback that refuses to migrate delivery state.
            keep = (isinstance(e.version, str) and e.version in known
                    and not e.version.startswith("name:")
                    and e.item.official and e.item.source == "endfield"
                    and not any(e.version in ids for ids in names.values()))
            if keep:
                e.fields["version_name"] = name
                e.fields["endfield_bound_name"] = name
                names.setdefault(name.casefold(), set()).add(e.version)
                bindings.setdefault(e.version, set()).add(name)
            else:
                e.version = "name:" + name
        elif len(candidates) > 1:
            e.version = None
    for e in extracts:
        # A mid-version Chartered notice carries no version name anywhere in its
        # text: its own availability window (the date-anchored extract) binds it
        # to the ONE official launch whose window contains that date — never by
        # title similarity or recency alone, and never to an estimated window.
        if (e.item.game != "endfield" or e.kind != "banner" or e.version
                or str(e.fields.get("version_name") or "").strip()):
            continue
        start = e.fields.get("banner_start_ts")
        if type(start) is not int:
            continue
        matches = set()
        for ver, record in known.items():
            data = record.get("data") if isinstance(record, dict) else None
            prov = record.get("prov") if isinstance(record, dict) else None
            launch = data.get("maint_start_ts") if isinstance(data, dict) else None
            rank = prov.get("maint_start_ts") if isinstance(prov, dict) else None
            if (type(launch) is int and isinstance(rank, (list, tuple)) and rank
                    and rank[0] >= PRIORITY["endfield"] and -40 * 86400 <= start - launch <= 45 * 86400):
                matches.add(ver)
        if len(matches) == 1:
            e.version = next(iter(matches))
    for e in extracts:
        values = bindings.get(e.version, set())
        if len({v.casefold() for v in values}) == 1:
            name = next(iter(values))
            if names.get(name.casefold()) == {e.version}:
                e.fields["endfield_bound_name"] = name
                if e.version in receipts:
                    e.fields["endfield_link_evidence"] = receipts[e.version]


SILVER_LAUNCH_ID = "launch:official-preview"
_SILVER_LAUNCH_PREVIEW = re.compile(r"\bofficial\s+launch\s+special\s+preview\b", re.I)
_SILVER_PREVIEW_CORRECTION = re.compile(
    r"\b(?:rescheduled|postponed|delayed|(?:air|broadcast|livestream|preview)\s+time\s+"
    r"(?:has\s+been\s+|is\s+)?(?:changed|updated|adjusted))\b", re.I)


def _silver_preview_correction(data: dict, prov: dict, items: list[Extract], now: int, put, notes) -> None:
    """Apply only a later, explicit and unambiguous publisher rescheduling post.

    The X clients provide no trustworthy revision ordering for a changed copy of
    the same URL. Never let that overwrite a pinned time: a stale mirror could
    then silently undo the correction. Distinct rescheduling posts have their own
    publisher timestamps; ties or multiple stated dates are held for review.
    """
    original_url, original_ts = data.get("source_url"), int(data.get("announcement_ts") or 0)
    if not original_url or not original_ts:
        return
    current = prov.get("program_ts")
    last_ts = int(current[1]) if isinstance(current, (list, tuple)) and len(current) > 1 else original_ts
    candidates: dict[int, list[Extract]] = {}
    for e in items:
        it = e.item
        headline = it.title or (it.text or "").split("\n", 1)[0]
        air = e.fields.get("program_ts")
        if it.url == original_url:
            if air and air != data.get("program_ts") and last_ts <= original_ts and notes is not None:
                notes.append(f"⚠️ {it.game} launch preview: same-post time changed without ordered revision evidence; held")
            continue
        # The correction cue must qualify this preview, not some unrelated event
        # mentioned elsewhere in the announcement.
        correction = (_SILVER_PREVIEW_CORRECTION.search(headline) or any(
            _SILVER_LAUNCH_PREVIEW.search(s) and _SILVER_PREVIEW_CORRECTION.search(s)
            for s in sentences(it.full)))
        if (it.source != "x" or not it.official or not it.url or not air
                or not (original_ts < it.published_ts <= now + 3600)
                or not _SILVER_LAUNCH_PREVIEW.search(headline) or not correction):
            continue
        dates = {d.ts for d in find_datetimes(it.full, it.published_ts)}
        if dates != {air}:
            if notes is not None:
                notes.append(f"⚠️ {it.game} launch preview: ambiguous rescheduling dates; held")
            continue
        candidates.setdefault(it.published_ts, []).append(e)
    if not candidates:
        return
    newest = max(candidates)
    values = {e.fields["program_ts"] for e in candidates[newest]}
    if len(values) != 1 or (newest == last_ts and next(iter(values)) != data.get("program_ts")):
        if notes is not None:
            notes.append("⚠️ silverpalace launch preview: conflicting rescheduling posts; held")
        return
    if newest > last_ts:
        e = candidates[newest][0]
        put("program_ts", e.fields["program_ts"], e.item.source, newest)


def assign_silver_launch_identity(game: Game, extracts: list[Extract]) -> None:
    """The publisher's explicitly named launch preview is not a numbered version.

    An unnumbered maintenance notice must itself name the official launch
    version in its headline. Never attach by proximity or a passing body mention.
    """
    if game.key != "silverpalace":
        return
    for e in extracts:
        if not e.item.official:
            continue
        headline = e.item.title or (e.item.text or "").split("\n", 1)[0]
        if e.kind == "program" and _SILVER_LAUNCH_PREVIEW.search(headline):
            e.version = SILVER_LAUNCH_ID
            e.fields["program_name"] = "Official Launch Special Preview"
        elif (e.kind == "maintenance" and not e.version
              and re.search(r"\bofficial\s+launch\s+version\b",
                            e.item.title or (e.item.text or "").split("\n", 1)[0], re.I)):
            e.version = SILVER_LAUNCH_ID


def assign_prelaunch_programs(game: Game, extracts: list[Extract], records: dict,
                              live: str | None, pre: str | None, now: int, notes: list[str]) -> list[Extract]:
    """Track strictly announced, unnumbered HNA/ANANTA programs without inventing 1.0.

    Only the exact existing announcement URL identifies the same program;
    a different post is ambiguous while that record exists, even at the same time.
    Do not join maintenance, banners, or versioned records by launch proximity.
    """
    if game.key not in ("hna", "ananta"):
        return extracts
    records = records if isinstance(records, dict) else {}
    anonymous = {k: r for k, r in records.items()
                 if isinstance(k, str) and re.fullmatch(r"program:[0-9]{10}", k) and isinstance(r, dict)}
    prelaunch = game.prelaunch_program_identity and not game.released and not live and not pre
    if not prelaunch and not anonymous:
        return extracts
    def data(record):
        return record.get("data") if isinstance(record.get("data"), dict) else {}
    numeric_records = any(version_key(k) != (0, 0) for k in records if isinstance(k, str))
    numbered = [e for e in extracts if e.kind == "program" and e.version and e.item.official]
    prospective = [e for e in extracts if e.kind == "program" and not e.version and e.item.official
                   and e.item.url and is_program_announcement(game, e.item.text, e.item.title)
                   and type(e.fields.get("program_ts")) is int]
    prospective_times = {e.fields["program_ts"] for e in prospective}
    prospective_urls = {e.item.url for e in prospective}
    accepted: list[Extract] = []
    for e in extracts:
        if e.kind != "program" or (e.version and not anonymous):
            accepted.append(e)
            continue
        if not e.item.official or not is_program_announcement(game, e.item.text, e.item.title):
            continue
        air = e.fields.get("program_ts")
        if (type(air) is not int or not TS_MIN <= air <= TS_MAX or not e.item.url
                or type(e.item.published_ts) is not int or not 0 < e.item.published_ts <= now + 3600):
            continue
        same_url = {v for v, r in anonymous.items() if data(r).get("source_url") == e.item.url}
        if len(same_url) > 1:
            notes.append(f"⚠️ {game.short}: multiple program records share an announcement; held")
            continue
        if same_url:
            identity = next(iter(same_url))
            if e.version and e.version in records and e.version != identity:
                notes.append(f"⚠️ {game.short}: numbered and unnumbered program records collide; held")
                continue
            e.version = identity
            accepted.append(e)
            continue
        if e.version:
            if anonymous:
                notes.append(f"⚠️ {game.short}: numbered program may duplicate an unnumbered card; held")
                continue
            accepted.append(e)
            continue
        if prelaunch and not numeric_records and not numbered:
            correction = _SILVER_PREVIEW_CORRECTION.search(e.item.full)
            dates = {d.ts for d in find_datetimes(e.item.full, e.item.published_ts)}
            if anonymous or correction or len(prospective_times) > 1 or len(prospective_urls) > 1 or dates != {air}:
                notes.append(f"⚠️ {game.short}: unnumbered program may be a correction or another program; held")
                continue
            e.version = f"program:{air}"
        else:
            # Do not use generic 3-hour proximity against a numbered record or
            # an unrelated anonymous card, even after its broadcast has aired.
            notes.append(f"⚠️ {game.short}: unnumbered program has no exact existing identity; held")
            continue
        accepted.append(e)
    return accepted


def valid_version_identity(game: Game, version: str) -> bool:
    if game.key == "silverpalace" and version == SILVER_LAUNCH_ID:
        return True
    if version_key(version) != (0, 0):
        return True
    if game.key != "endfield" or not isinstance(version, str):
        return False
    return bool(re.fullmatch(r"name:[^\n\r]{2,80}|program:[0-9]{10}", version))


def infer_versions(extracts: list[Extract], live: str | None, records: dict,
                   pre: str | None = None) -> None:
    """Fill missing versions (e.g. Genshin tweets/notices say 'Version "Luna II"' or 'the new version'):
    match another post, else a tracked record (`version_name` or nearby timestamp), else `pre` / `live+0.1`."""
    clean = [e for e in (extracts or []) if e is not None]
    safe_records = records if isinstance(records, dict) else {}
    known_prog = [e for e in clean if e.version and e.kind == "program"]
    known_maint = [e for e in clean if e.version and e.kind == "maintenance"]
    known_banner = [e for e in clean if e.version and e.kind == "banner"]
    for e in clean:
        if e.version or e.item.game in ("endfield", "silverpalace"):
            continue
        if e.item.game == "nte" and e.kind == "banner" and e.fields.get("nte_previous_operator"):
            # An unnumbered mid-version board is not a new launch. Require the
            # latest unique official launch window AND its official phase-one
            # roster to name the board that this same notice says is ending.
            start = e.fields.get("nte_transition_start")
            candidates = []
            if type(start) is int:
                for ver, rec in safe_records.items():
                    if not isinstance(ver, str) or version_key(ver) == (0, 0) or not isinstance(rec, dict):
                        continue
                    data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
                    prov = rec.get("prov") if isinstance(rec.get("prov"), dict) else {}
                    launch, rank = data.get("maint_start_ts"), prov.get("maint_start_ts")
                    if (type(launch) is int and 0 < start - launch <= 60 * 86400
                            and "maint_start_ts" not in (data.get("estimated") or [])
                            and isinstance(rank, (list, tuple)) and rank and rank[0] == PRIORITY["nte"]):
                        candidates.append((launch, ver, data, prov))
            if candidates:
                latest = max(row[0] for row in candidates)
                latest_rows = [row for row in candidates if row[0] == latest]
                if len(latest_rows) == 1:
                    _, ver, data, prov = latest_rows[0]
                    phase1 = (data.get("banners") or {}).get("phase1") or []
                    if (_official_owned(prov, "phase1") and any(
                            _same_person(e.fields["nte_previous_operator"], name) for name in phase1)):
                        e.version, e.version_inferred = ver, True
            continue  # never fall through to generic time or four-star matching
        if e.item.game == "nte" and e.kind == "maintenance":
            # The publisher also runs unnumbered server maintenance halfway
            # through a version (e.g. June 24, 2026). Do not turn that into a
            # new version via `pre`/`live`, or match it to a launch three days
            # away. A precise shared start/preload time can corroborate a
            # separately identified launch notice; ambiguity remains unjoined.
            matches = set()
            for key in ("maint_start_ts", "preinstall_ts"):
                value = e.fields.get(key)
                if not value:
                    continue
                for other in known_maint:
                    other_time = other.fields.get(key)
                    if other.item.official and other_time and abs(int(other_time) - int(value)) <= 3 * 3600:
                        matches.add(other.version)
                for ver, rec in safe_records.items():
                    data = rec.get("data") if isinstance(rec, dict) else None
                    prov = rec.get("prov") if isinstance(rec, dict) else None
                    other_time = data.get(key) if isinstance(data, dict) else None
                    rank = prov.get(key) if isinstance(prov, dict) else None
                    if (isinstance(other_time, (int, float)) and isinstance(rank, (list, tuple)) and rank
                            and isinstance(rank[0], (int, float)) and rank[0] >= PRIORITY["reddit"]
                            and key not in (data.get("estimated") or [])
                            and abs(int(other_time) - int(value)) <= 3 * 3600):
                        matches.add(ver)
            if len(matches) == 1:
                e.version = matches.pop()
            continue
        pts = e.fields.get("program_ts")
        if e.kind == "program" and pts:
            match = next((k for k in known_prog if abs((k.fields.get("program_ts") or 0) - pts) <= 3 * 3600), None)
            if match:
                e.version = match.version
                continue
            rec = next((v for v, r in safe_records.items()
                        if isinstance(r, dict)
                        and abs(((r.get("data") if isinstance(r.get("data"), dict) else {}).get("program_ts") or 0) - pts) <= 3 * 3600), None)
            if rec:
                e.version = rec
                continue
            if live:
                e.version, e.version_inferred = bump_minor(live), True
        elif e.kind == "maintenance":
            mts = e.fields.get("maint_start_ts") or 0
            pre_ts = e.fields.get("preinstall_ts") or 0
            title_lc = (e.item.title or "").lower()
            match = next(
                (k for k in known_maint
                 if (mts and abs((k.fields.get("maint_start_ts") or 0) - mts) <= 3 * 3600)
                 or (pre_ts and abs((k.fields.get("preinstall_ts") or 0) - pre_ts) <= 3 * 3600)),
                None,
            )
            if match:
                e.version = match.version
                continue
            rec = next(
                (v for v, r in safe_records.items()
                 if isinstance(r, dict)
                 for d in [r.get("data") if isinstance(r.get("data"), dict) else {}]
                 if (d.get("version_name") and str(d["version_name"]).strip().lower() in title_lc)
                 or (mts and d.get("maint_start_ts") and abs(int(d["maint_start_ts"]) - mts) <= 3 * 86400)
                 or (pre_ts and d.get("preinstall_ts") and abs(int(d["preinstall_ts"]) - pre_ts) <= 3 * 86400)),
                None,
            )
            if rec:
                e.version = rec
                continue
            if pre:
                e.version, e.version_inferred = str(pre), True
            elif live:
                e.version, e.version_inferred = bump_minor(live), True
        elif e.kind == "banner":
            bts = int(e.fields.get("banner_start_ts") or 0)
            four = e.fields.get("banner_four") or []
            head_lc = f"{e.item.title or ''}\n{(e.item.text or '')[:160]}".lower()
            match = next(
                (k for k in known_banner
                 if (bts and k.fields.get("banner_start_ts")
                     and abs(int(k.fields["banner_start_ts"]) - bts) <= 36 * 3600)
                 or (len(four) >= 2 and _same_names(k.fields.get("banner_four"), four)
                     and abs((k.item.published_ts or 0) - (e.item.published_ts or 0)) <= 7 * 86400)),
                None,
            )
            if match:
                e.version, e.version_inferred = match.version, True
                if e.fields.get("banner_phase") is None and match.fields.get("banner_phase") in (1, 2):
                    e.fields["banner_phase"] = match.fields["banner_phase"]
                continue
            rec_named = next(
                (v for v, r in safe_records.items()
                 if isinstance(r, dict)
                 for d in [r.get("data") if isinstance(r.get("data"), dict) else {}]
                 if d.get("version_name") and str(d["version_name"]).strip().lower() in head_lc),
                None,
            )
            if rec_named:
                e.version, e.version_inferred = rec_named, True
                continue
            if bts:
                candidates: list[tuple[int, str]] = []
                for v, r in safe_records.items():
                    d = r.get("data") if isinstance(r, dict) and isinstance(r.get("data"), dict) else {}
                    try:
                        mts = int(d.get("maint_start_ts") or 0)
                    except (TypeError, ValueError):
                        mts = 0
                    if mts and mts - 2 * 86400 <= bts <= mts + 35 * 86400:
                        candidates.append((mts, v))
                if candidates:
                    best_mts, best_v = max(candidates, key=lambda pair: pair[0])
                    e.version, e.version_inferred = best_v, True
                    if e.fields.get("banner_phase") is None:
                        e.fields["banner_phase"] = 1 if bts < best_mts + 7 * 86400 else 2


def _to_ts(value) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return parse_iso(str(value))


def _four_star_problem(game: Game, four: list[str], existing: list[str] | None,
                       sticky: str | None) -> str | None:
    """Why a 4★ list must NOT be shown (-> TBA), or None when it is trustworthy.

    An incomplete list is not by itself a reason to print TBA; extract_banner already removes
    implausible names. Wrong counts, overlap, disagreement and overrides still apply."""
    if sticky == "official sources disagree":
        return sticky
    if game.four_star_count and len(four) != game.four_star_count:
        return f"{len(four)} name(s) found, {game.four_star_count} expected"
    if existing and sorted(existing) != sorted(four):
        return "official sources disagree"
    return None


def _unmark_estimated(data: dict, key: str) -> None:
    if key in (data.get("estimated") or []):
        data["estimated"] = [k for k in data["estimated"] if k != key]
        if not data["estimated"]:
            data.pop("estimated", None)
            data.pop("estimate_sources", None)


def apply_estimates(data: dict, prov: dict, estimates: dict | None, now: int) -> list[str]:
    """Fill program / maintenance times a countdown site predicts, but ONLY fields no official
    source has given yet (PRIORITY['countdown'] is the lowest). Returns the keys it estimated."""
    if not estimates or data.get("maint_postponed"):
        return []
    added: list[str] = []
    for key in ESTIMATED_KEYS:
        ts = estimates.get(key)
        if not ts or data.get(key):
            continue
        ts = int(ts)
        if not now - 12 * 3600 <= ts <= now + 120 * 86400:      # nonsense / ancient -> ignore
            continue
        data[key] = ts
        prov[key] = [PRIORITY["countdown"], now]
        added.append(key)
    if "maint_start_ts" in added and not data.get("maint_end_ts"):
        data["maint_end_ts"] = int(data["maint_start_ts"]) + MAINT_HOURS_ESTIMATE * 3600
        prov["maint_end_ts"] = [PRIORITY["countdown"], now]
        added.append("maint_end_ts")
    if added:
        known = data.get("estimated") or []
        data["estimated"] = sorted(set(known) | set(added),
                                   key=lambda k: ESTIMATED_KEYS.index(k) if k in ESTIMATED_KEYS else 99)
        src = list(data.get("estimate_sources") or [])
        for label in estimates.get("labels") or []:
            if label not in src:
                src.append(label)
        data["estimate_sources"] = src[:3]
    return added


def observed_lead_h(records: dict) -> float | None:
    """Return the median real pre-install lead learned from this game's version records.

    State is long-lived and human-editable, so malformed values, non-finite numbers and implausible
    outliers are ignored. ``statistics.median`` deliberately averages the two middle values for an
    even-sized history. With only two observations a whole-day disagreement cannot
    distinguish the normal lead from a shifted patch: retain the corpus fallback
    rather than invent a midpoint neither notice supports.
    """
    values: list[float] = []
    for record in (records or {}).values():
        data = record.get("data") or {}
        if data.get("preinstall_observed") or (data.get("preinstall_announced_ts") == data.get("preinstall_ts")
                                                and data.get("preinstall_available")):
            continue
        value = record.get("preinstall_offset_h")
        try:
            hours = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(hours) and 0 < hours <= MAX_LEAD_H:
            values.append(hours)
    if len(values) == 2 and abs(values[0] - values[1]) >= 24:
        return None
    return float(median(values)) if len(values) >= SPECULATE_MIN_HISTORY else None


def derive_preinstall(game: Game, data: dict, prov: dict, now: int,
                      lead_h: float | None = None) -> int | None:
    """Fill a missing pre-install time from maintenance start and mark it as estimated.

    ``lead_h`` is the median learned from real notices for this game. With no history, the shipped
    per-game value is only a cold-start fallback. A real/external pre-install value always wins;
    only a value previously derived by this function may be recalculated as the learned median or
    maintenance date changes.
    """
    start = data.get("maint_start_ts")
    if not start:
        return None
    current = data.get("preinstall_ts")
    own_estimate = ("preinstall_ts" in (data.get("estimated") or [])
                    and prov.get("preinstall_ts", [0])[0] == PRIORITY["pattern"])
    if current and not own_estimate:
        return None

    try:
        hours = float(lead_h) if lead_h is not None else float(PREINSTALL_LEAD_H[game.key])
    except (KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(hours) or not 0 < hours <= MAX_LEAD_H:
        return None

    derived = int(round(int(start) - hours * 3600))
    if derived <= 0:
        return None
    if own_estimate and current == derived:
        return None         # an unchanged prediction rewrites nothing: no new clock, no state churn
    data["preinstall_ts"] = derived
    prov["preinstall_ts"] = [PRIORITY["pattern"], now]
    estimated = set(data.get("estimated") or [])
    estimated.add("preinstall_ts")
    data["estimated"] = sorted(estimated,
                               key=lambda k: ESTIMATED_KEYS.index(k) if k in ESTIMATED_KEYS else 99)
    sources = list(data.get("estimate_sources") or [])
    if "version cadence" not in sources:
        sources.append("version cadence")
    data["estimate_sources"] = sources[:3]
    return derived


# --------------------------------------------------------------- native cycle speculation
def _snap_weekday(when: datetime, weekday: int) -> datetime:
    """Move `when` to the nearest given weekday, keeping its time of day.

    Nearest, not next: a prediction that lands on Tuesday when the game always patches on
    Wednesday is one day early, and shifting forward one day is right far more often than
    shifting forward six. Ties beyond three days resolve backwards.
    """
    shift = (weekday - when.weekday()) % 7
    if shift > 3:
        shift -= 7
    return when + timedelta(days=shift)


def observed_starts(records: dict) -> list[tuple[str, int]]:
    """Real (never speculated) maintenance starts for a game as (version, ts), oldest first.

    Only timestamps an external source actually published are returned. A value this module
    derived is listed in ``data["estimated"]``, so the cadence model can never be trained on its
    own output — the same rule ``observed_lead_h`` follows for pre-install leads.
    """
    out: list[tuple[str, int]] = []
    for version, record in (records or {}).items():
        if not isinstance(record, dict):
            continue
        data = record.get("data")
        if not isinstance(data, dict):
            continue
        start = data.get("maint_start_ts")
        if not start or "maint_start_ts" in (data.get("estimated") or []):
            continue
        try:
            value = int(start)
        except (TypeError, ValueError, OverflowError):
            continue
        if TS_MIN <= value <= TS_MAX:
            out.append((str(version), value))
    return sorted(out, key=lambda pair: pair[1])


def _anchor_of(starts: list[tuple[str, int]], cadence: Cadence | None) -> tuple[str, int]:
    """(version, ts) of the cycle a prediction extends: the newest observed real start,
    else the shipped config anchor. predict_cycle and the merge-time gates share this one
    rule so a gate can never disagree with the model it mirrors.
    """
    if starts:
        return starts[-1]
    if cadence is None:
        return "", 0
    return str(cadence.anchor_version), int(cadence.anchor_ts or 0)


def observed_cadence_days(starts: list[tuple[str, int]]) -> float | None:
    """Median gap, in days, between consecutive real maintenance starts.

    The full history is used on purpose. A short trailing window tracks a holiday-shortened patch
    and then mispredicts every later version; across four games the full-history median backtested
    strictly better (ZZZ: 54% exact vs 9% for a 3-version window).
    """
    times = [ts for _v, ts in starts]
    gaps = [(b - a) / 86400 for a, b in zip(times, times[1:])
            if CADENCE_MIN_D <= (b - a) / 86400 <= CADENCE_MAX_D]
    return round(float(median(gaps)), 3) if gaps else None


def _modal_weekday(starts: list[tuple[str, int]], tz, fallback: int) -> int:
    days = [datetime.fromtimestamp(ts, tz).weekday() for _v, ts in starts]
    counts = {day: days.count(day) for day in set(days)}
    winners = [day for day, count in counts.items() if count == max(counts.values())] if counts else []
    # A one-off shifted patch is not a new weekly schedule. Ties provide no
    # evidence to replace the configured weekday (and set order is not evidence).
    return winners[0] if len(winners) == 1 else fallback


def next_version(latest: str) -> tuple[str, str]:
    """Guess the next version label: (most likely, alternative-if-the-major-rolls-over).

    These series roll to a new major after .7 *or* .8 with no announced rule — Genshin went
    4.8 -> 5.0 but also 6.7 -> 7.0, and Wuthering Waves jumped 1.4 -> 2.0. Past .6 the
    alternative is reported rather than hidden. The predicted dates do not depend on which label
    turns out to be right, because the cadence is measured in days, not in version numbers.
    """
    if not latest or version_key(latest) == (0, 0):
        return "", ""
    major, minor = version_key(latest)
    return (bump_minor(latest), f"{major + 1}.0") if minor >= 7 else (bump_minor(latest), "")


def predict_cycle(game: Game, records: dict, now: int,
                  lead_h: float | None = None) -> dict | None:
    """Speculate the next version's program / maintenance / pre-install times.

    Everything is anchored on the last *real* maintenance start plus the cadence, because the
    maintenance date is the one timestamp every publisher states precisely. Times of day are
    reapplied as local wall clocks rather than added as durations: across 74 versions the hour of
    the day never drifted, only the date did.

    Returns None when the game declares no cadence, when there is nothing to anchor on, or when
    the result falls outside the believable horizon.
    """
    cadence = getattr(game, "cadence", None)
    if cadence is None:
        return None
    tz = cadence.tz
    starts = observed_starts(records)
    learned = observed_cadence_days(starts) if len(starts) >= SPECULATE_MIN_HISTORY else None
    days = learned if learned is not None else float(cadence.days)
    if not math.isfinite(days) or not CADENCE_MIN_D <= days <= CADENCE_MAX_D:
        return None

    anchor_version, anchor_ts = _anchor_of(starts, cadence)
    if not TS_MIN <= anchor_ts <= TS_MAX:        # also covers a hand-edited games.json anchor
        return None
    weekday = _modal_weekday(starts, tz, cadence.maint_weekday) if len(starts) >= SPECULATE_MIN_HISTORY \
        else cadence.maint_weekday

    start = datetime.fromtimestamp(anchor_ts, tz) + timedelta(days=days)
    start = _snap_weekday(start, weekday).replace(hour=cadence.maint_time[0],
                                                  minute=cadence.maint_time[1], second=0, microsecond=0)
    # A stale state file can leave the anchor several cycles behind; roll forward to the first
    # cycle that has not already happened instead of advertising a date in the past.
    guard = 0
    while start.timestamp() <= now and guard < 24:
        start = _snap_weekday(start + timedelta(days=days), weekday).replace(
            hour=cadence.maint_time[0], minute=cadence.maint_time[1], second=0, microsecond=0)
        guard += 1
    maint_start = int(start.timestamp())
    if not now < maint_start <= now + SPECULATE_MAX_AHEAD_D * 86400:
        return None

    program = _snap_weekday(start - timedelta(days=cadence.program_lead_days), cadence.program_weekday)
    program = program.replace(hour=cadence.program_time[0], minute=cadence.program_time[1],
                              second=0, microsecond=0)
    try:
        hours = float(lead_h) if lead_h is not None else float(PREINSTALL_LEAD_H[game.key])
    except (KeyError, TypeError, ValueError):
        hours = None
    if hours is not None and not (math.isfinite(hours) and 0 < hours <= MAX_LEAD_H):
        hours = None

    base_version = anchor_version
    for _ in range(guard):
        base_version = bump_minor(base_version) if base_version else ""
    guess, alt = next_version(base_version)
    return {
        "version": guess,
        "version_alt": alt,
        "anchor_version": anchor_version,
        "program_ts": int(program.timestamp()),
        "preinstall_ts": int(maint_start - hours * 3600) if hours is not None else None,
        "maint_start_ts": maint_start,
        "maint_end_ts": int(maint_start + cadence.maint_hours * 3600),
        "cadence_days": round(days, 3),
        "confidence": cadence.confidence,
        "observed": len(starts),
        "anchor_ts": anchor_ts,
        "learned": learned is not None,
    }


def derive_cycle(game: Game, version: str, data: dict, prov: dict, now: int, records: dict,
                 lead_h: float | None = None) -> list[str]:
    """Write speculated timestamps into a version that no live source has dated yet.

    Only empty fields, or fields this function itself filled on an earlier run, are touched: the
    guard is identical to derive_preinstall's, so an official notice always wins and is never
    overwritten on a later run. Returns the keys written.
    """
    if not version or getattr(game, "cadence", None) is None:
        return []
    keys = ("program_ts", "maint_start_ts", "maint_end_ts")
    estimated = set(data.get("estimated") or [])
    writable = []
    for key in keys:
        own = key in estimated and prov.get(key, [0])[0] == PRIORITY["pattern"]
        if not data.get(key) or own:
            writable.append(key)
    if "maint_start_ts" not in writable:      # a real maintenance date exists: nothing to speculate
        return []

    guess = predict_cycle(game, records, now, lead_h=lead_h)
    if not guess:
        return []
    # A known official day changes the anchor, not the estimated hour authority.
    # Apply before comparing clocks so an unchanged anchored record never churns
    # provenance by first writing the unanchored weekly guess and then fixing it.
    guess.update(release_pattern(game, data, now, lead_h))
    # Only speculate FORWARD. The prediction is "one cadence after the newest real maintenance",
    # so it belongs to a version newer than that anchor. Without this check a card for the anchor
    # version itself — announced by a livestream post, with its maintenance not yet published —
    # would be stamped with its successor's dates. The anchor is read from the full history on
    # purpose: hiding this version from the model would silently promote its predecessor.
    anchor = guess.get("anchor_version") or ""
    if not anchor or version_key(version) <= version_key(anchor):
        return []

    written: list[str] = []
    for key in writable:
        value = guess.get(key)
        # Rewriting an unchanged value would re-stamp prov with the current time on every run and
        # churn the committed state file for no reason. Touch only what actually moved.
        if not value or data.get(key) == int(value):
            continue
        data[key] = int(value)
        prov[key] = [PRIORITY["pattern"], now]
        written.append(key)
    newly_estimated = {k for k in writable if data.get(k)} - estimated
    if not written and not newly_estimated:
        return []
    data["estimated"] = sorted(estimated | newly_estimated | set(written),
                               key=lambda k: ESTIMATED_KEYS.index(k) if k in ESTIMATED_KEYS else 99)
    sources = list(data.get("estimate_sources") or [])
    if "version cadence" not in sources:
        sources.append("version cadence")
    data["estimate_sources"] = sources[:3]
    return written


def apply_release_notice(game: Game, data: dict, prov: dict, notice, now: int) -> None:
    """Store day-only publisher evidence; newer posts may supersede a historical seed.

    Equal-time conflicting announcements stay held across replays, resolved only
    by a later published notice. A reviewed seed is NOT an override of later
    official notices, and never owns maintenance/pre-install timestamps.
    """
    notice = releaseday.valid_notice(game, notice, now)
    if not notice:
        return
    stamp = notice["published_ts"]
    current = prov.get("release_date") or [0, 0]
    if not isinstance(current, (list, tuple)) or len(current) < 2 or type(current[1]) is not int:
        current = [0, 0]
    if stamp < current[1]:
        return
    if stamp == current[1]:
        if data.get("release_date_conflict"):
            return
        if data.get("release_date") and data["release_date"] != notice["day"]:
            data.pop("release_date", None)
            data["release_date_conflict"] = True
        return
    data["release_date"] = notice["day"]
    data["release_date_source"] = notice["url"]
    data.pop("release_date_conflict", None)
    prov["release_date"] = [PRIORITY[releaseday.source_kind(game, notice["url"])], stamp]


def release_day(data: dict) -> str | None:
    """Official evidence outranks the wiki; conflicting official days are unknown."""
    if data.get("release_date_conflict"):
        return None
    value = data.get("release_date") or data.get("wiki_release_date")
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None


def release_pattern(game: Game, data: dict, now: int, lead_h: float | None = None) -> dict:
    """Anchor configured pattern HOURS to an official day, never mark them official.

    The publisher may shift release weekday/cycle length. Use its retained day instead
    of snapping it back to the normal weekday. Wiki/banner dates alone cannot anchor
    hours; conflicts, stale days and games without an established cadence stay unknown.
    """
    day = release_day(data)
    cadence = game.cadence
    if (not cadence or data.get("maint_postponed") or not data.get("release_date") or not day
            or not releaseday.source_kind(game, data.get("release_date_source"))):
        return {}
    start = datetime.strptime(day, "%Y-%m-%d").replace(
        hour=cadence.maint_time[0], minute=cadence.maint_time[1], tzinfo=cadence.tz)
    start_ts = int(start.timestamp())
    end_ts = int(start_ts + cadence.maint_hours * 3600)
    if not (TS_MIN <= start_ts < end_ts <= TS_MAX and now - 86400 <= end_ts
            and start_ts <= now + SPECULATE_MAX_AHEAD_D * 86400
            and datetime.fromtimestamp(end_ts, cadence.tz).date() == start.date()):
        return {}
    result = {"maint_start_ts": start_ts, "maint_end_ts": end_ts}
    try:
        hours = float(lead_h) if lead_h is not None else float(PREINSTALL_LEAD_H[game.key])
    except (KeyError, TypeError, ValueError):
        hours = 0
    if math.isfinite(hours) and 0 < hours <= MAX_LEAD_H:
        result["preinstall_ts"] = int(round(start_ts - hours * 3600))
    return result


def derive_release_pattern(game: Game, data: dict, prov: dict, now: int,
                           lead_h: float | None = None) -> None:
    """Replace only missing/low-rank guessed clocks; retain all actual clock authority."""
    guess = release_pattern(game, data, now, lead_h)
    estimated = set(data.get("estimated") or [])
    def writable(key):
        return not data.get(key) or (key in estimated and prov.get(key, [0])[0] <= PRIORITY["countdown"])
    if not guess or not all(writable(k) for k in ("maint_start_ts", "maint_end_ts")):
        return
    clock = data.get("maint_end_ts") or data.get("maint_start_ts")
    if (clock and not timing_estimate_conflicts(game, data, clock)
            and any(prov.get(k, [0])[0] == PRIORITY["countdown"] for k in ("maint_start_ts", "maint_end_ts"))):
        return  # a non-conflicting external estimate still outranks generic pattern hours
    for key, value in guess.items():
        if not writable(key):
            continue
        if data.get(key) != value or prov.get(key, [0])[0] != PRIORITY["pattern"]:
            data[key] = value
            prov[key] = [PRIORITY["pattern"], now]
        estimated.add(key)
    data["estimated"] = sorted(estimated, key=lambda k: ESTIMATED_KEYS.index(k) if k in ESTIMATED_KEYS else 99)
    sources = list(data.get("estimate_sources") or [])
    label = "official release day + version cadence"
    data["estimate_sources"] = [label] + [s for s in sources if s != label][:2]


def timing_estimate_conflicts(game: Game, data: dict, clock) -> bool:
    """Compare a guessed update clock with a published release DAY, never infer hours."""
    cadence = getattr(game, "cadence", None)
    if data.get("release_date_conflict"):
        return True
    day = release_day(data)
    if not cadence or not isinstance(day, str) or type(clock) is not int or not TS_MIN <= clock <= TS_MAX:
        return False
    try:
        release = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        return False
    return datetime.fromtimestamp(clock, cadence.tz).date() != release


def reject_conflicting_timing_estimates(game: Game, data: dict, prov: dict) -> None:
    """A published release day may disprove a guess, never establish an official clock.

    Preserve every official/override value. Drop only estimates when the estimated
    maintenance's local end day disagrees; derived pre-install guesses share that bad
    anchor. Repeated merges recheck fresh countdown/cadence guesses, so they cannot
    reintroduce the conflict. Missing/invalid evidence never clears known values.
    """
    estimated = set(data.get("estimated") or [])
    key = "maint_end_ts" if data.get("maint_end_ts") else "maint_start_ts"
    conflict = key in estimated and timing_estimate_conflicts(game, data, data.get(key))
    start, pre = data.get("maint_start_ts"), data.get("preinstall_ts")
    invalid_pre = type(start) is int and type(pre) is int and pre >= start
    day = release_day(data)
    if day and type(pre) is int and TS_MIN <= pre <= TS_MAX and game.cadence:
        invalid_pre |= datetime.fromtimestamp(pre, game.cadence.tz).date().isoformat() > day
    invalid_pre |= bool(data.get("release_date_conflict"))
    for key in ("maint_start_ts", "maint_end_ts", "preinstall_ts"):
        if not conflict and not (key == "preinstall_ts" and invalid_pre):
            continue
        if key in estimated and prov.get(key, [0])[0] <= max(PRIORITY["pattern"], PRIORITY["countdown"]):
            data.pop(key, None)
            prov.pop(key, None)
            _unmark_estimated(data, key)


def program_settled(data: dict, now: int, fresh_h: float = PROGRAM_FRESH_H) -> bool:
    """True once this version's special program has aired and stopped being news.

    The announcement already happened, so on a live run the version is historical: nothing about
    it can surprise anyone, and opening a card for it -- or re-creating one -- is noise. Test runs
    keep rendering it, because proving the fetch still resolves the real tweet is their purpose.

    In-place edits of an already-posted card are deliberately NOT covered. A settled program does
    not mean a finished version: HSR 4.6's program aired 2026-09-20 while its maintenance started
    2026-09-28, and its banners kept arriving from HoYoLAB in between. Those corrections still
    have to reach the card that is already sitting in the channel.

    The maintenance date settles a version too, and it has to: a record created from an *Update
    Details* notice never gets a program_ts at all, and only regains one if the cached
    announcement in config/program_announcements.json can be replayed — needs_program_lookup()
    switches the archived-announcement lookup off 12 h past maintenance. Reading only program_ts
    therefore left every such version permanently "unsettled" -- Genshin 7.1 (first seen
    2026-09-25, two days AFTER its 09-23 maintenance, with no program_ts in state) had a card
    published for it on 2026-10-08, fifteen days after the version shipped. The 12 h horizon is the same one
    needs_program_lookup() uses to call the card history, so the two agree by construction.
    """
    pts = data.get("program_ts")
    if pts and TS_MIN <= int(pts) <= TS_MAX and int(pts) < now - fresh_h * 3600:
        return True
    start = data.get("maint_start_ts")
    return bool(start and TS_MIN <= int(start) <= TS_MAX and now > int(start) + 12 * 3600)


def needs_estimate(state, game_key: str, now: int) -> bool:
    """True when this game still misses a program / maintenance time -> worth asking a
    countdown site (otherwise the run doesn't spend a single request on it)."""
    for rec in (state.schedule_records(game_key) or {}).values():
        data = rec.get("data") or {}
        start = data.get("maint_start_ts")
        if start and now > int(start) + 12 * 3600:
            continue                                   # version already live — nothing to predict
        if not data.get("program_ts") or not start:
            return True
    return False


def data_release_ts(data: dict) -> int | None:
    """The version's launch / maintenance-end timestamp, used to phase-split banner lineups."""
    return data.get("maint_end_ts") or data.get("maint_start_ts")


# --- banner confirmation and lock (2026-10-09) ---------------------------------------------------
# A banner name is CONFIRMED once two different groups name the same value: the official notice
# ("official"), the community hub ("feed") or the game wiki ("wiki"). An override confirms alone.
# A confirmed name is LOCKED: no later run changes it, so the card settles. The wiki-derived fields
# (reruns, the 4★ summary) lock only once the wiki names them AND the phase lists they come from are
# already locked. A banner the wiki names differently from the notice stays open, as before.
# Maintenance is not part of this: official maintenance times already replace estimates natively.
DERIVED_BANNER_INPUTS = {"reruns": ("phase1", "phase2"), "four_star": ("phase1_4", "phase2_4")}


def _names(value) -> tuple[str, ...]:
    """A comparable form of a list of names: case and surrounding spaces ignored."""
    return tuple(str(n).strip().lower() for n in (value or []))


def _same_person(a: str, b: str) -> bool:
    """True when `a` and `b` refer to the same character across short/full source conventions
    (e.g. 'Velina'/'Velina Airgid', 'Norma'/'Norma Hollowell', 'Manato'/'Komano Manato',
    'Seth'/'Seth Lowell'), while keeping SP/variant names ('The Herta', 'Dan Heng • ...',
    'Soldier 0 - Anby') distinct."""
    na, nb = a.strip().lower(), b.strip().lower()
    if na == nb:
        return True
    short, full = (na, nb) if len(na) <= len(nb) else (nb, na)
    words = full.split()
    if " " in short or full.startswith("the ") or not all(w.isalpha() for w in words):
        return False
    return short in words


def _same_names(left, right) -> bool:
    """True when two character lists name the same set of characters 1-for-1."""
    xs, ys = list(_names(left)), list(_names(right))
    if len(xs) != len(ys):
        return False
    if xs == ys:
        return True
    used = [False] * len(ys)
    for x in xs:
        idx = next((i for i, y in enumerate(ys) if not used[i] and _same_person(x, y)), None)
        if idx is None:
            return False
        used[idx] = True
    return True


def banner_settled(data: dict) -> set[str]:
    """The banner keys that are confirmed and locked on this card."""
    return set(data.get("banners_settled") or [])


def _derived_ok(key: str, value, banners: dict) -> bool:
    """A wiki-derived field must agree with the phase lists it comes from. The 4★ summary is the
    list both phases share; re-runs are names featured in a phase, so they are a subset of them."""
    if key == "four_star":
        return all(_same_names(banners.get(k), value) for k in DERIVED_BANNER_INPUTS[key])
    phase_names = list(_names(banners.get("phase1"))) + list(_names(banners.get("phase2")))
    return bool(phase_names) and all(any(_same_person(v, p) for p in phase_names) for v in _names(value))


def _official_owned(prov: dict, key: str) -> bool:
    """True when an official notice (HoYoverse, Kuro, X, news) wrote banner `key`. Such a name is
    final: the feed and the wiki can never change it, and a later official notice that names someone
    else is logged as a conflict instead of applied. Only a human override outranks it."""
    return PRIORITY["gachawiki"] < prov.get(f"b_{key}", [0])[0] < PRIORITY["override"]


def _sync_official_locks(data: dict, prov: dict) -> None:
    """An official name that is on the card is locked. Records written before the official lock existed
    hold official names that were never marked, so without this they would stay open (and be read by the
    wiki) for ever. Idempotent: it only ever adds keys."""
    banners = data.get("banners") or {}
    keys = [k for k in BANNER_KEYS if banners.get(k) and _official_owned(prov, k)]
    if keys:
        data["banners_settled"] = sorted(banner_settled(data) | set(keys))


def _official_may_write(prov: dict, key: str) -> bool:
    """An official notice may write an empty name, or one the feed or the wiki wrote (an official
    notice outranks both, so it corrects them). It never writes over an official name or an override."""
    return prov.get(f"b_{key}", [0])[0] <= PRIORITY["gachawiki"]


def _confirm(data: dict, prov: dict, key: str, group: str, current, value, banners: dict) -> None:
    """`group` names `value` for banner `key`, and the card currently holds `current` for it.

    A matching name is one more witness. An official notice locks its name on its own; feed and wiki
    names lock once they agree (two groups). The two derived 4★-summary keys keep their own rule.
    Nothing happens when the names differ: the caller decides what to write in that case."""
    if not value or not _same_names(current, value):
        return
    groups = set(prov.get(f"b_{key}_by") or []) | {group}
    prov[f"b_{key}_by"] = sorted(groups)
    settled = banner_settled(data)
    if key in settled:
        return
    inputs = DERIVED_BANNER_INPUTS.get(key)
    if inputs is not None:
        locked = (group == "wiki" and _derived_ok(key, value, banners)
                  and all(k in settled for k in inputs))
    elif group == "official":
        locked = True                   # a clean official notice is the confirmation on its own
    else:
        locked = len(groups) >= 2       # feed and wiki must agree before they lock
    if locked:
        data["banners_settled"] = sorted(settled | {key})


def _fill_phase(data: dict, prov: dict, banners: dict, key: str, group: str, value, other, now: int) -> bool:
    """One fill source (the hub `feed` or the `calendar`) for one 5★ phase. Returns True when it wrote.

    - Same names as the card: one more witness (_confirm). Two groups agreeing lock the phase.
    - Empty phase: the source fills it (PRIORITY['bannerfeed'], the lowest writer), still unlocked.
    - The source changed its mind about a phase it filled itself: it follows, still unlocked.
      When the OTHER fill source also backs the card's current names, the phase is shared and
      this source leaves it alone, so the two never overwrite each other run after run.
    - Anything else (an official or wiki name, or a disagreement) is left as it is.
    `other` is the other source's current value for the phase, or None."""
    if not value:
        return False
    have = banners.get(key)
    if have and _same_names(have, value):
        _confirm(data, prov, key, group, have, value, banners)
        return False
    owner = prov.get(f"b_{key}", [0])[0]
    if not have:
        tba_reason = prov.get(f"b_{key}_tba")
        if owner <= PRIORITY["bannerfeed"] or (
            owner < PRIORITY["override"] and tba_reason and tba_reason != "official sources disagree"
        ):
            banners[key] = value
            prov[f"b_{key}"] = [PRIORITY["bannerfeed"], now]
            prov[f"b_{key}_by"] = [group]
            return True
        return False
    if owner != PRIORITY["bannerfeed"]:
        return False
    by = prov.get(f"b_{key}_by")
    if not by:                                   # written before the per-group record: it was the hub
        by = ["feed"]
    fill = {g for g in by if g in ("feed", "calendar")}
    if group not in fill:
        return False
    other_backs_card = bool(other) and _same_names(other, have)
    if fill == {group} or not other_backs_card:
        banners[key] = value
        prov[f"b_{key}"] = [PRIORITY["bannerfeed"], now]
        prov[f"b_{key}_by"] = [group]
        return True
    return False


def apply_banner_feed(data: dict, prov: dict, feed: dict | None, now: int, calendar: dict | None = None) -> None:
    """Fill 5★ banner phases from the community hub (`feed`, hub.json) and the official calendar
    (`calendar`, api.ennead.cc). Both are fill sources at the lowest writer priority, so they only
    fill an EMPTY phase, or follow their own later change (see _fill_phase).

    Exception, and it is a cross-check: the hub is the only source that separates a banner's NAME from
    the character featured on it. If a phase holds something the hub knows as a banner title, the
    notice was mis-read -- the hub's featured list replaces it even though its priority is the lowest.
    That is what caught HSR 4.6 phase1 carrying "An Ocean in a Pearl" (a banner) instead of Pearl.

    The Endfield boards' marked RE-Factor rows arrive as feed["special"] {label: featured}:
    they fill only while no official special exists (the b_special tier is at most the
    feed's), and the official RE-Factor notice overwrites them through the normal
    banner_special path. Two fill sources that name the same phase confirm it (_confirm,
    two groups = lock). A locked phase is never changed here, except by the title
    correction above."""
    if not feed and not calendar:
        return
    feed = feed or {}
    calendar = calendar or {}
    banners = dict(data.get("banners") or {})
    titles = {str(t).lower() for t in feed.get("titles") or []}
    changed = False
    for key in ("phase1", "phase2", "phase1_4", "phase2_4"):
        have = banners.get(key)
        hub, cal = feed.get(key), calendar.get(key)
        if key in ("phase1", "phase2") and have and titles and hub and any(str(n).lower() in titles for n in have):
            # A banner title is never a character, whoever wrote it, so this is a mis-read to correct --
            # even a locked one. The hub's value is unconfirmed, so the phase is unlocked again.
            log.info("banner %s held a banner TITLE, not a character — replaced from the feed", key)
            banners[key] = hub
            prov[f"b_{key}"] = [PRIORITY["bannerfeed"], now]
            prov[f"b_{key}_by"] = ["feed"]
            if key in banner_settled(data):
                data["banners_settled"] = sorted(banner_settled(data) - {key})
            changed = True
            continue
        if key in banner_settled(data):
            continue
        changed |= _fill_phase(data, prov, banners, key, "feed", hub, cal, now)
        changed |= _fill_phase(data, prov, banners, key, "calendar", cal, hub, now)
    special_feed = feed.get("special") or {}
    if special_feed and prov.get("b_special", [0])[0] <= PRIORITY["bannerfeed"]:
        # Endfield RE-Factor pre-fill: labels the official notice has not written yet.
        # Once any official special exists (tier 50 in b_special) the feed adds none;
        # an official notice later overwrites/reuses these labels through the normal
        # banner_special path (same label, or same names under its own label).
        special = dict(banners.get("special") or {})
        order = ([k for k in banners.get("special_order") or [] if isinstance(k, str) and k in special]
                 if isinstance(banners.get("special_order"), list) else sorted(special))
        order = list(dict.fromkeys(order))
        order.extend(k for k in sorted(special) if k not in order)
        wrote = False
        for label, names_ in special_feed.items():
            if not isinstance(label, str) or not label or label in special:
                continue
            vals = [n for n in names_ if isinstance(n, str) and n]
            if not vals:
                continue
            special[label] = vals
            order.append(label)
            wrote = True
        if wrote:
            banners["special"] = special
            banners["special_order"] = order
            prov["b_special"] = [PRIORITY["bannerfeed"], now]
            prov["b_special_by"] = ["feed"]
            changed = True
    if changed:
        data["banners"] = banners


BANNER_KEYS = ("phase1", "phase1_4", "phase2", "phase2_4", "reruns")
"""Everything a complete banner block needs. `confirmed` is deliberately NOT in here: it is the
early-tier line, so a version that has real phase data is complete without it — which is also
what makes the line delete itself."""


def banner_block_complete(game: Game, data: dict) -> bool:
    """True when nothing in the banner block is TBA."""
    if not game.card.show_banners:
        return True
    banners = data.get("banners") or {}
    keys = list(BANNER_KEYS) + (["four_star"] if game.card.four_star_summary else [])
    return all(banners.get(k) for k in keys)


def wiki_recheck_due(game: Game, data: dict, now: int) -> bool:
    """Whether the wiki should be read for this version now.

    An incomplete banner block (still TBA) is read at most every WIKI_INCOMPLETE_H hours, and a
    complete block with an unconfirmed name at most every WIKI_RECHECK_H hours. The wiki only has to
    confirm a name once. Legacy settled blocks get one duration-detail upgrade, subject to the
    same throttle; fully read details restore the zero-request settled path. Before this an incomplete block
    was read on every five-minute run, which is 288 requests a day for one version."""
    if banner_block_settled(game, data) and data.get("banner_details_revision") == 1:
        return False
    interval = WIKI_RECHECK_H if banner_block_complete(game, data) else WIKI_INCOMPLETE_H
    return now - int(data.get("banners_checked_ts") or 0) >= interval * 3600


def banner_feed_recheck_due(game: Game, ver: str, rec: dict, feed_list: list[dict],
                            now: int, live: str | None = None) -> bool:
    """Whether an existing editable card should re-enter merge for a banner-feed fill.

    A posted card is merged on quiet ticks only when a wiki recheck seeds it (WIKIS
    games) or a fresh extract touches its version. Games outside WIKIS (endfield, nte)
    therefore never received feed fills that became available AFTER the card posted:
    the Endfield 2.0 card stayed TBA although both boards listed its phases (prod
    2026-12-30 — fetches and parsers proven healthy by probe v9, merge proven on the
    live record shape; the version simply never re-entered merge). Seed when the
    lineup from the record's own release anchor names a phase — or the RE-Factor
    special line — the card still lacks; self-limiting, because a filled card stops
    qualifying.
    """
    if not feed_list or not isinstance(rec, dict):
        return False
    if rec.get("status") not in ("posted", "live") or rec.get("card_retired"):
        return False
    if not valid_version_identity(game, ver):
        return False
    if live and version_key(ver) < version_key(live):
        return False
    data = rec.get("data") or {}
    start = data.get("maint_start_ts")
    if start and now > int(start) + CARD_FREEZE_D * 86400:
        return False
    have = data.get("banners") or {}
    if have.get("phase1") and have.get("phase2") and have.get("special"):
        return False
    rel_ts = data_release_ts(data)
    if not rel_ts:
        return False
    lineup = banner_feed_for(feed_list, rel_ts)
    if lineup.get("phase1") and not have.get("phase1"):
        return True
    if lineup.get("phase2") and not have.get("phase2"):
        return True
    return bool(lineup.get("special") and not have.get("special"))


def banner_block_settled(game: Game, data: dict) -> bool:
    """True when the banner block is complete AND every name in it is confirmed and locked. Only
    then is the wiki never asked. A complete block that still has an unconfirmed name keeps being
    checked, until the card freezes, so the wiki can confirm it."""
    if not banner_block_complete(game, data):
        return False
    if not game.card.show_banners:
        return True
    keys = list(BANNER_KEYS) + (["four_star"] if game.card.four_star_summary else [])
    settled = banner_settled(data)
    return all(k in settled for k in keys)


def banner_phases_done(game: Game, data: dict) -> bool:
    """Whether the card's banner PHASES are final, so the title search and the calendar stop watching it.

    A phase is final when its 5★ list and its 4★ (A-rank) list are both locked: confirmed by two reputable
    sources, or by an official notice. Phase 2 must be final too, so while it has no names it is still
    watched. Re-runs and the 4★ summary are derived from the phase lists and come only from the wiki, so
    they do not hold this up; the wiki keeps its own schedule (wiki_recheck_due). A game with no banner
    block is done at once."""
    if not game.card.show_banners:
        return True
    banners = data.get("banners") or {}
    settled = banner_settled(data)
    for phase in ("phase1", "phase2"):
        if not banners.get(phase) or not banners.get(f"{phase}_4"):
            return False
        if phase not in settled or f"{phase}_4" not in settled:
            return False
    return True


def _display_map(banners: dict, candidates: list[str]) -> dict[str, str]:
    """{short: full} for card names this wiki read states longer. ZZZ's Version page writes
    'Phoenix' in the channel list and 'Phoenix Reffaella' in the debut roster, and the official
    notice says just 'Phoenix'; the card can show the full name while every comparison keeps
    the short one. The rule is gachawiki's own debut rule (a name plus a space-separated suffix
    is the same character): each card name maps to the longest candidate it is a prefix of.
    A wiki that states only single names (GI, HSR, WuWa) yields an empty map, so the whole
    feature is gated on the data showing longer forms and is a no-op everywhere else."""
    out: dict[str, str] = {}
    listed = [n for key in BANNER_KEYS + ("four_star", "confirmed") for n in (banners.get(key) or [])]
    listed += [n for v in (banners.get("special") or {}).values() for n in (v or [])]
    for n in listed:
        if not n:
            continue
        best = n
        for c in candidates:
            if len(c) > len(best) and c.startswith(n + " "):
                best = c
        if best != n:
            out[n] = best
    return out


def apply_gacha_wiki(game: Game, data: dict, prov: dict, wiki: dict | None, now: int) -> None:
    """Fill banner lists from the game's own wiki wherever the card still says TBA, and keep
    the entries this source owns in step with what the wiki currently says.

    PRIORITY['gachawiki'] is 6: above the community banner feed, below every official source
    and below config/overrides.json. A 4★ list the reader could not verify never arrives here —
    gachawiki.build_lineup drops it rather than publish a half-right line-up.

    A name the wiki gives identically to the card is one more confirmation (see _confirm). A
    confirmed name is never changed here.

    `wiki is None` means the wikis were not read (complete block, frozen card, failed request)
    and nothing is touched. A dict means the page WAS read, so an entry this source wrote and
    the wiki no longer supports is withdrawn rather than left on the card for ever.
    """
    if wiki is None:
        return                      # the wikis were not consulted this run -> touch nothing
    # Stamp every read the wiki actually answered. The throttle (wiki_recheck_due) needs it, and a
    # read happens at most once per WIKI_INCOMPLETE_H, so this writes the state file that rarely.
    data["banners_checked_ts"] = now
    if wiki.get("details_revision") == 1:
        data["banner_details_revision"] = 1
    if wiki.get("release_date"):
        data["wiki_release_date"] = wiki["release_date"]
    if isinstance(wiki.get("availability"), dict):
        data["banners_availability"] = wiki["availability"]
        data["banners_availability_source"] = "wiki"
    banners = dict(data.get("banners") or {})
    changed = False
    for key in list(BANNER_KEYS) + ["four_star", "confirmed"]:
        if key in banner_settled(data):
            continue
        value = [n for n in (wiki.get(key) or []) if gachawiki.publishable_name(n)]
        owner = prov.get(f"b_{key}", [0])[0]
        have = banners.get(key)
        if have:
            if _same_names(have, value):
                _confirm(data, prov, key, "wiki", have, value, banners)
                continue
            # A value is only as good as the read it came from, so the wiki reader is allowed
            # to correct -- and to withdraw -- what the wiki reader itself wrote. Everything
            # official, and every human override, outranks this source and is never touched.
            # Without this a single bad read is permanent: ZZZ 3.3 sat on "Agent" because
            # "already filled" was treated as "already right".
            if owner > PRIORITY["gachawiki"]:
                continue                        # official notices and overrides outrank the wiki
            if value:
                banners[key] = value
                prov[f"b_{key}"] = [PRIORITY["gachawiki"], now]
                prov[f"b_{key}_by"] = ["wiki"]
                _confirm(data, prov, key, "wiki", value, value, banners)   # the read itself is a witness
            elif owner == PRIORITY["gachawiki"]:
                banners.pop(key, None)          # the wiki no longer says it -> back to TBA
                prov.pop(f"b_{key}", None)
                prov.pop(f"b_{key}_by", None)
            else:
                continue                        # the wiki is silent about a feed value: keep the feed's
            changed = True
            continue
        if not value or (
            owner > PRIORITY["gachawiki"]
            and not (owner < PRIORITY["override"]
                     and prov.get(f"b_{key}_tba")
                     and prov.get(f"b_{key}_tba") != "official sources disagree")
        ):
            continue
        banners[key] = value
        prov[f"b_{key}"] = [PRIORITY["gachawiki"], now]
        prov[f"b_{key}_by"] = ["wiki"]
        _confirm(data, prov, key, "wiki", value, value, banners)           # the read itself is a witness
        changed = True
    # The banners outside the phases ({label: names}, see gachawiki.SPECIAL_KIND): one card line
    # each. The wiki owns the whole dict — it is replaced by what the wiki says now and withdrawn
    # when the wiki no longer lists such a banner — unless an official notice (schedule.merge,
    # SPECIAL_NOTICE) or an override wrote it, which outrank the wiki as everywhere else.
    special = {str(k): [n for n in (v or []) if gachawiki.publishable_name(n)]
               for k, v in (wiki.get("special") or {}).items() if isinstance(v, list)}
    special = {k: v for k, v in special.items() if k and v}
    if prov.get("b_special", [0])[0] <= PRIORITY["gachawiki"] and special != (banners.get("special") or {}):
        if special:
            banners["special"] = special
            banners["special_order"] = list(special)
            prov["b_special"] = [PRIORITY["gachawiki"], now]
            prov["b_special_by"] = ["wiki"]
        else:
            banners.pop("special", None)
            banners.pop("special_order", None)
            prov.pop("b_special", None)
            prov.pop("b_special_by", None)
        changed = True
    # The early-tier line is a stand-in for phase data. Once the phases are known it is noise,
    # so it goes on the same silent edit that brings the real line-up in.
    if banners.get("confirmed") and banners.get("phase1"):
        banners.pop("confirmed")
        prov.pop("b_confirmed", None)
        prov.pop("b_confirmed_by", None)
        changed = True
    if changed:
        data["banners"] = banners
    # The wiki's display names, kept apart from the banner data itself: the stored names (and
    # every lock and comparison above) stay exactly as the source that wrote them left them,
    # and the card maps short -> full at render time (cards.banners_block). A wiki that stops
    # stating a full name withdraws it here, and the next silent edit takes the card back.
    disp = _display_map(banners, wiki.get("candidates") or [])
    if disp:
        data["banners_display"] = disp
    else:
        data.pop("banners_display", None)


def announcement_locked(data: dict | None) -> bool:
    """True once this card has its Special Program / Special Broadcast announcement.

    From that moment the card's title link, source button, key art and air time belong to THAT
    post and nothing else. Only the banners and the maintenance details keep updating (a countdown
    estimate is replaced by the official notice, as before).

    Why: the card used to rebuild its link and key art on every run from every program-looking
    post in the 72 h lookback window. ZZZ 3.3's announcement (x.com/ZZZ_EN/status/2106957553435312559,
    posted 2026-10-05) aged out of that window, and a giveaway post that repeated the air time
    (x.com/ZZZ_EN/status/2108422202974499088, "Share to Win Master Tape x10", 2026-10-09 05:00 UTC)
    became the only program post left -- so the card's link and key art silently switched to it.
    Nothing in the code remembered which post had opened the card.

    Records written before the flag existed count as locked too: they already carry program_seen
    or media_from, which only an announcement can set. Their link is kept as it is.
    """
    d = data or {}
    if "announcement_locked" in d:
        return bool(d["announcement_locked"])
    return bool(d.get("program_seen") or d.get("media_from"))


def apply_program_media(data: dict, prov: dict, media: dict | None, now: int) -> list[str]:
    """Give the card the ANNOUNCEMENT it should be showing: the program article's own link and
    its key art, instead of whatever the run happened to see.

    Why: HSR 4.6 linked to the *Update and Maintenance Notice* and showed its Pompom cover,
    because the Special Program preview (article 46691962) was 11 days older and had already
    fallen out of the lookback window. The official news pages archive every announcement, so
    the right link and the right picture are recoverable weeks later.

    program_ts is filled too when no official post has given one — the article IS official, it
    just arrived before the window. Returns the keys it changed."""
    if not media or not media.get("url"):
        return []
    changed: list[str] = []
    locked = announcement_locked(data)     # the link and key art are already someone's announcement
    ts = media.get("program_ts")
    # A recovered announcement is OFFICIAL, so an air time that has already passed is kept (the
    # card renders it as "5 days ago") — unlike a countdown estimate, only absurd values go.
    #
    # It must also DISPLACE a countdown estimate. `not data.get("program_ts")` alone made the
    # estimate sticky forever: HSR 4.6 filled program_ts from hsr-countdown on an early run, and
    # every later run that found the real announcement refused to overwrite it, so the card kept
    # showing 1790341813 instead of the tweet's own 1789903800. Anything this code estimated is
    # listed in data["estimated"] -- that is exactly the case an official source should replace.
    est = set(data.get("estimated") or [])
    if ts and now - 90 * 86400 <= int(ts) <= now + 120 * 86400 and \
            (not data.get("program_ts") or "program_ts" in est):
        data["program_ts"] = int(ts)
        prov["program_ts"] = [PRIORITY["news"], now]
        changed.append("program_ts")
        est.discard("program_ts")
        if "estimated" in data:
            data["estimated"] = [k for k in (data.get("estimated") or []) if k != "program_ts"]
        if not est:
            data.pop("estimated", None)
            data.pop("estimate_sources", None)
    if locked:
        # The announcement that opened this card is locked: a later lookup may still fill an
        # air time that was only a countdown estimate, or backfill a missing stream URL added to
        # the exact same announcement post, without ever moving the link or the key art.
        if media.get("youtube") and not data.get("youtube_video") and media.get("url") == data.get("source_url"):
            data["youtube_video"] = media["youtube"]
            changed.append("youtube_video")
        return changed
    label = media.get("source") or "Official News"
    # The title links the ANNOUNCEMENT itself. `media["youtube"] or media["url"]` made the card
    # headline link the YouTube stream instead of the post that announced it -- seen live on
    # HSR 4.6 (2026-09-27), where the title pointed at youtube.com/watch?v=drFgtruoPe8 while the
    # real source was x.com/honkaistarrail/status/2099440781115211916. The stream stays reachable
    # through data["youtube_video"] and the Youtube button.
    data["title_url"] = media["url"]
    data["source_url"] = media["url"]
    data["source_label"] = label
    if media.get("youtube"):
        data["youtube_video"] = media["youtube"]
    links = [(lbl, u) for lbl, u in (data.get("source_links") or []) if u != media["url"]]
    links.insert(0, (label, media["url"]))
    data["source_links"] = links[:3]
    images = rank(media.get("images"))
    if images:
        data["images"] = images
        data["media_from"] = label           # the card says where the key art came from
    data["announcement_locked"] = True       # from here on the link and key art belong to this post
    return changed + ["title_url", "source_url"]


def _standalone_nte_notice(item: Item, now: int) -> bool:
    """True for an official unnumbered NTE server-maintenance notice.

    These notices are owned end-to-end by the separate standalone event ledger
    (`nte_maintenance.observe`): a mid-version event is never a numbered version,
    so the version-schedule path can never resolve them and its "waiting for
    another source" log line would only ever be noise about items it will not
    handle. The mid-version board join uses the same notice separately.
    """
    if item.game != "nte" or not item.official:
        return False
    from . import nte_maintenance
    return bool(nte_maintenance._TITLE.search(item.title or "")) and nte_maintenance._official(item, now)


def version_extracts(ctx, game: Game, log_missing: bool = False) -> dict[str, list[Extract]]:
    """Group this run's official extracts by version. The monitor and program lookup share this
    grouping so they can never disagree about which versions are current."""
    vinfo = ctx.versions.get(game.key) or {}
    live = vinfo.get("live")
    records = ctx.state.schedule_records(game.key)
    extracts = [e for it in ctx.items.get(game.key, []) for e in extract_all(game, it)]
    if game.key == "endfield":
        maint = (ctx.state.data.get("maintenance") or {}).get(game.key) or {}
        maint_versions = maint.get("versions") if isinstance(maint, dict) else {}
        assign_endfield_identities(game, extracts, records, (ctx.overrides or {}).get(game.key), maint_versions)
    assign_silver_launch_identity(game, extracts)
    if game.key in ("hna", "ananta"):
        extracts = assign_prelaunch_programs(game, extracts, records, live, vinfo.get("pre"), ctx.now, ctx.report)
    infer_versions(extracts, live, records, pre=vinfo.get("pre"))
    by_version: dict[str, list[Extract]] = {}
    for e in extracts:
        if (game.key in ("hna", "ananta") and e.kind != "program" and e.version
                and e.version.startswith("program:")):
            # The generic inference path can use name/date proximity, which is
            # not enough to bind a maintenance or banner notice to this card.
            continue
        if not e.version:
            if log_missing and not _standalone_nte_notice(e.item, ctx.now):
                log.info("[%s] %s item %s has no version yet — waiting for another source",
                         game.key, e.kind, e.item.url)
            continue
        if live and not (game.key in ("endfield", "silverpalace", "hna", "ananta")
                         and version_key(e.version) == (0, 0)) and version_key(e.version) < version_key(live):
            continue
        by_version.setdefault(e.version, []).append(e)
    return by_version


def _recoverable_announcement(data: dict, game_key: str, now: int, maint_start) -> bool:
    """True when a live version's card is STILL missing its announcement and the tweet is cached.

    A record built from an *Update Details* notice never gets a program_ts, and nothing else can
    ever supply one. The card then drops its air-time line completely (cards.py prints nothing
    rather than a misleading TBA), keeps the maintenance notice's cover as key art and links the
    notice instead of the announcement — exactly the broken Genshin 7.1 card of 2026-10-08, whose
    `images` had been carried forward in `data` since 2026-09-25 with nothing able to replace it.
    The plain 12 h cutoff would leave every such version that way for ever.

    Recovery is allowed only when config/program_announcements.json already holds the tweet id.
    That makes the lookup one fxtwitter call which is going to succeed and set `media_from`, so it
    happens once and then stops — rather than an open-ended retry every ten minutes. A version
    with no cached id keeps the old behaviour and never retries, and a frozen card ends it either
    way. The cache is also what makes this work on a `mode=test` run, whose state starts empty.
    """
    has_official_ts = bool(data.get("program_ts")) and "program_ts" not in (data.get("estimated") or [])
    if has_official_ts or data.get("media_from") or data.get("program_seen") or not game_key or not data.get("version"):
        return False
    if now > int(maint_start) + CARD_FREEZE_D * 86400:
        return False                       # frozen card: nothing the lookup finds can be shown
    from .sources.twitter import program_seed  # deferred: sources.twitter imports schedule
    return bool(program_seed(game_key, str(data["version"])).get("id"))


def announcement_gap(record: dict, game_key: str, now: int) -> str:
    """Why a live card can never get its announcement again, or "" when it can.

    A record opened by an *Update Details* notice has no program_ts, and the ordinary lookup
    stands down 12 h past maintenance; the cached-tweet recovery in needs_program_lookup() is
    what repairs those cards. When the cache holds no id for the version there is nothing left
    to try — and that state used to be completely silent, so a card kept the notice's cover and
    link for ever while looking exactly like a rendering bug. This returns the one thing the
    operator can act on, so the run summary can say it (once) instead.
    """
    data = (record or {}).get("data") or {}
    has_official_ts = bool(data.get("program_ts")) and "program_ts" not in (data.get("estimated") or [])
    if has_official_ts or data.get("program_seen") or data.get("media_from"):
        return ""                                  # the card has (or had) its announcement
    start = data.get("maint_start_ts")
    if not start or not TS_MIN <= int(start) <= TS_MAX:
        return ""
    if now <= int(start) + 12 * 3600:
        return ""                                  # the ordinary lookup window is still open
    if now > int(start) + CARD_FREEZE_D * 86400:
        return ""                                  # frozen: nothing a lookup found could be shown
    if not game_key or not data.get("version"):
        return ""
    if _recoverable_announcement(data, game_key, now, start):
        return ""                                  # the cached recovery will run
    return ("has no air time and no announcement link, and there is no cached tweet id to "
            "replay — add one for this version in config/program_announcements.json and the "
            "next run repairs the card in place")


def needs_program_lookup(extracts: list[Extract], record: dict, now: int,
                         game_key: str = "") -> bool:
    """Whether this version still needs its archived announcement looked up."""
    raw_data = record.get("data") if isinstance(record, dict) else None
    data = raw_data if isinstance(raw_data, dict) else {}
    start = data.get("maint_start_ts")
    if start and now > int(start) + 12 * 3600 \
            and not _recoverable_announcement(data, game_key, now, start):
        return False
    # Having found the announcement once is normally enough -- but NOT while the air time is still
    # only an estimate. Without this, a version whose program_ts came from a countdown site keeps
    # that guess forever: media_from is set, so no lookup runs, so apply_program_media gets no
    # media and can never displace it. HSR 4.6 was stuck on 1790341813 exactly this way.
    if (data.get("program_seen") or data.get("media_from")) and \
            "program_ts" not in (data.get("estimated") or []):
        return False
    return not any(e is not None and e.kind == "program" for e in (extracts or []))


def needs_media(state, game_key: str, now: int) -> bool:
    """True when a tracked version still shows somebody else's announcement -> worth one page
    fetch to find the program article. Never for a version that is already live, and never
    twice for the same version."""
    for rec in (state.schedule_records(game_key) or {}).values():
        if not isinstance(rec, dict):
            continue
        raw_data = rec.get("data")
        data = raw_data if isinstance(raw_data, dict) else {}
        start = data.get("maint_start_ts")
        if start and now > int(start) + 12 * 3600:
            continue                                   # long live — the card is history by now
        if data.get("program_seen") or data.get("media_from"):
            continue                                   # already the right announcement
        return True
    return False


def _link_label(url: str, fallback: str) -> str:
    """The button name for a pinned announcement link: the platform the link is on."""
    host = (urlparse(url).hostname or "").lower()
    if host == "x.com" or host.endswith((".x.com", "twitter.com")):
        return "X Post"
    if host == "hoyolab.com" or host.endswith(".hoyolab.com"):
        return "HoYoLAB"
    if host == "reddit.com" or host.endswith(".reddit.com"):
        return "Reddit"
    return fallback


ANNOUNCEMENT_SKEW_S = 60   # literal same-minute scheduled clock skew across X / HoYoLAB / Kuro
SIBLING_BACKFILL_S = 900   # missing youtube_video / version_name backfill from late sibling posts


def _pin_announcement(data: dict, e: Extract, others: list[tuple[str, str]]) -> None:
    """Point the card's link, source buttons and key art at ONE program post, and remember which
    post that was (source and time) so a later, better-ranked post can upgrade it once."""
    lf, item = e.fields, e.item
    data["title_url"] = item.url                   # the announcement, never the stream it mentions
    data["source_url"] = item.url
    data["source_label"] = item.source_label
    if lf.get("youtube_video") and not data.get("youtube_video"):
        data["youtube_video"] = lf["youtube_video"]
    if lf.get("images"):
        data["images"] = rank(lf["images"])
    elif data.get("youtube_video"):
        data["images"] = [youtube_thumb(data["youtube_video"])]
    links = [(item.source_label, item.url)]
    for label, url in others:                      # the other program posts, as extra buttons
        if label not in [lbl for lbl, _ in links]:
            links.append((label, url))
    data["source_links"] = links[:3]
    data["announcement_source"] = item.source
    data["announcement_ts"] = item.published_ts


def _upgrade_announcement(data: dict, program_items: list, put=None) -> None:
    """A card locked to HoYoLAB/Kuro (because X was down or arrived seconds later in the same
    scheduled drop) moves to X ONCE, and only when X's post is the same announcement: same air
    time, non-giveaway headline, and published within ANNOUNCEMENT_SKEW_S of the locked post.
    A giveaway or reminder repeating the air time later can never take the card -- the incident
    this lock exists to stop."""
    cur_rank = LOCK_RANK.get(data.get("announcement_source"), 0)
    cur_ts = data.get("announcement_ts")
    if "announcement_source" not in data or not cur_ts or not data.get("program_ts"):
        return                                     # legacy record, or no air time to match on
    better = [
        e for e in program_items
        if LOCK_RANK.get(e.item.source, 0) > cur_rank
        and e.item.published_ts <= cur_ts + ANNOUNCEMENT_SKEW_S
        and e.fields.get("program_ts") == data.get("program_ts")
        and not NOT_PROGRAM_TITLE.search(
            e.item.title if e.item.title else (e.item.text or "")[:HEADLINE_LEN]
        )
    ]
    if better:
        best = sorted(better, key=lambda e: (-LOCK_RANK.get(e.item.source, 0), e.item.published_ts))[0]
        if put is not None:
            for k in ("version_name", "youtube_video"):
                put(k, best.fields.get(k), best.item.source, best.item.published_ts)
        _pin_announcement(data, best, [(e.item.source_label, e.item.url) for e in program_items])
        log.info("announcement upgraded to %s: %s", best.item.source, best.item.url)


def merge(game: Game, version: str, extracts: list[Extract], record: dict, override: dict,
          launcher: dict, now: int, notes: list[str] | None = None,
          estimates: dict | None = None, media: dict | None = None,
          banner_feed: list[dict] | None = None, lead_h: float | None = None,
          records: dict | None = None, wiki: dict | None = None,
          calendar: list[dict] | None = None) -> dict:
    """Return the merged card data (record['data'] is the previous state).
    4★ rule: no data or ANY doubt (wrong count, odd name, sources disagree) -> TBA;
    config/overrides.json is always trusted."""
    extracts = [e for e in (extracts or []) if e is not None and getattr(e, "item", None) is not None]
    record = record if isinstance(record, dict) else {}
    override = override if isinstance(override, dict) else {}
    launcher = launcher if isinstance(launcher, dict) else {}
    prev = dict(record.get("data")) if isinstance(record.get("data"), dict) else {}
    prov = dict(record.get("prov")) if isinstance(record.get("prov"), dict) else {}
    data = dict(prev)
    data["version"] = version
    if game.key == "endfield":
        bound = {e.fields.get("endfield_bound_name") for e in extracts if e.fields.get("endfield_bound_name")}
        if len(bound) == 1:
            name = bound.pop()
            if not data.get("endfield_bound_name") or data["endfield_bound_name"].casefold() == name.casefold():
                data["endfield_bound_name"] = name
                data.setdefault("version_name", name)
                receipt = next((e.fields.get("endfield_link_evidence") for e in extracts
                                if e.fields.get("endfield_link_evidence")), None)
                if receipt:
                    data.setdefault("endfield_link_evidence", dict(receipt))
    if isinstance(data.get("banners"), dict):
        healed_banners: dict[str, object] = {}
        for b_key, b_vals in data["banners"].items():
            if isinstance(b_vals, list):
                healed_banners[b_key] = [
                    gachawiki.clean_name(str(v))
                    for v in b_vals
                    if gachawiki.clean_name(str(v))
                ]
            else:
                healed_banners[b_key] = b_vals
        if healed_banners != data["banners"]:
            data["banners"] = healed_banners
    if isinstance(data.get("banners_display"), dict):
        healed_disp = {
            gachawiki.clean_name(str(k)): gachawiki.clean_name(str(v))
            for k, v in data["banners_display"].items()
            if gachawiki.clean_name(str(k)) and gachawiki.clean_name(str(v))
        }
        if healed_disp != data["banners_display"]:
            data["banners_display"] = healed_disp
    # A card that is already locked (by the flag, or by the legacy markers program_seen / media_from)
    # keeps its lock written down on EVERY run, including runs with no program post in the window.
    if announcement_locked(prev):
        data["announcement_locked"] = True
    _sync_official_locks(data, prov)

    def put(key, value, source, ts):
        if value in (None, "", []):
            return
        pri = PRIORITY.get(source, 10)
        cur = prov.get(key)
        if cur is None or pri > cur[0] or (pri == cur[0] and ts >= cur[1]):
            data[key] = value
            prov[key] = [pri, ts]
            if key == "preinstall_ts":
                data.pop("preinstall_observed", None)
                data.pop("preinstall_observed_source", None)
                data["preinstall_clock_explicit"] = True
            if pri > PRIORITY["countdown"]:
                _unmark_estimated(data, key)      # an official time replaces an estimate

    # Day-only NTE listings cannot order contradictory notices within a day.
    # Hold those timing changes, including a conflict with persisted provenance,
    # rather than letting listing order decide a production milestone.
    ambiguous_days: set[int] = set()
    if game.key == "nte":
        by_day: dict[int, list[dict]] = {}
        timing_keys = ("preinstall_ts", "maint_start_ts", "maint_end_ts", "maint_postponed")
        for e in extracts:
            if e.kind == "maintenance" and e.item.source == "nte" and not e.item.published_ts and e.item.reference_ts:
                by_day.setdefault(e.item.reference_ts, []).append(e.fields)
        for day, fields in by_day.items():
            for key in timing_keys:
                values = {f[key] for f in fields if f.get(key)}
                if prov.get(key) == [PRIORITY["nte"], day] and prev.get(key):
                    values.add(prev[key])
                if len(values) > 1:
                    ambiguous_days.add(day)
            has_start = any(f.get("maint_start_ts") for f in fields) or (
                prov.get("maint_start_ts") == [PRIORITY["nte"], day] and prev.get("maint_start_ts"))
            has_postponement = any(f.get("maint_postponed") for f in fields) or (
                prov.get("maint_postponed") == [PRIORITY["nte"], day] and prev.get("maint_postponed"))
            if has_start and has_postponement:
                ambiguous_days.add(day)
        hold_day = max(int(data.get("nte_timing_hold_day") or 0), max(ambiguous_days, default=0))
        latest_clear = max((day for day, fields in by_day.items() if day not in ambiguous_days
                            and any(f.get("maint_start_ts") or f.get("maint_postponed") for f in fields)), default=0)
        if hold_day and latest_clear <= hold_day:
            data["nte_timing_hold_day"] = hold_day
            if notes is not None:
                notes.append(f"⚠️ {game.short} {version}: conflicting day-only timing notices held; review required.")
        elif hold_day:
            # A later dated publisher notice supersedes the ambiguous day. An
            # outage or a single re-read from that day must not clear the hold.
            data.pop("nte_timing_hold_day", None)

    if game.key == "endfield":
        regional = [e for e in extracts if e.kind == "maintenance" and e.item.source == "endfield"
                    and e.item.official and e.item.published_ts > 0]
        bad_ts = max((e.item.published_ts for e in regional if e.fields.get("regional_windows_unresolved")), default=0)
        good_ts = max((e.item.published_ts for e in regional if e.fields.get("regional_windows_agree")), default=0)
        hold_ts = max(int(data.get("endfield_regional_hold_ts") or 0), bad_ts)
        if hold_ts and good_ts <= hold_ts:
            data["endfield_regional_hold_ts"] = hold_ts
            if notes is not None:
                notes.append(f"⚠️ {game.short} {version}: regional timing disagreement held; review required.")
        elif hold_ts:
            data.pop("endfield_regional_hold_ts", None)

    reviewed_day = override.get("release_date_notice")
    if isinstance(reviewed_day, dict) and reviewed_day.get("reviewed") is True:
        apply_release_notice(game, data, prov, reviewed_day, now)
    program_items = []
    for e in sorted(extracts, key=lambda x: x.item.published_ts):
        # NTE's validated listing supplies a calendar day, not a publication
        # instant. Use the day solely as a coarse provenance ordering key so a
        # maintenance-only installation can retain the notice; never render it
        # as a publication or milestone timestamp.
        src = e.item.source
        ts = e.item.published_ts or (e.item.reference_ts if src == "nte" else 0)
        f = e.fields
        if e.kind == "maintenance" and src == "nte" and not e.item.published_ts and ts in ambiguous_days:
            f = {k: v for k, v in f.items() if k not in (
                "preinstall_ts", "maint_start_ts", "maint_end_ts", "maint_postponed", "maint_extended")}
        if (e.kind == "release" and e.item.official and e.item.game == game.key
                and isinstance(f.get("release_date_notice"), dict)
                and f["release_date_notice"].get("url") == e.item.url
                and f["release_date_notice"].get("published_ts") == e.item.published_ts):
            apply_release_notice(game, data, prov, f["release_date_notice"], now)
        elif e.kind == "program":
            # Collected only. The announcement is decided ONCE, below, from a single post -- see
            # announcement_locked(). Merging every program post's fields here is what let a later
            # post overwrite the card's air time, link and key art.
            program_items.append(e)
        elif e.kind == "maintenance":
            if f.get("maint_postponed") and not f.get("maint_start_ts"):
                pri = PRIORITY.get(src, 10)
                cur_start_prov = prov.get("maint_start_ts")
                cur_post_prov = prov.get("maint_postponed")
                if all(pair is None or pri > pair[0] or (pri == pair[0] and ts >= pair[1])
                       for pair in (cur_start_prov, cur_post_prov)):
                    data["maint_postponed"] = True
                    prov["maint_postponed"] = [pri, ts]
                    # Clear only unconfirmed estimated timestamps; if an already-announced official
                    # start date was explicitly postponed without a replacement date, clear it too.
                    for k_clear in ("maint_start_ts", "maint_end_ts", "preinstall_ts"):
                        k_prov = prov.get(k_clear)
                        if k_prov is None or k_prov[0] < PRIORITY["override"]:
                            data.pop(k_clear, None)
                            prov.pop(k_clear, None)
                            _unmark_estimated(data, k_clear)
                put("compensation", f.get("compensation"), src, ts)
                continue
            if f.get("maint_start_ts"):
                post_prov = prov.get("maint_postponed")
                pri = PRIORITY.get(src, 10)
                if post_prov is None or pri > post_prov[0] or (pri == post_prov[0] and ts >= post_prov[1]):
                    data.pop("maint_postponed", None)
                    prov.pop("maint_postponed", None)
                else:
                    # An older or lower-priority notice cannot revive a postponed milestone.
                    put("compensation", f.get("compensation"), src, ts)
                    continue
            if f.get("maint_extended") and not f.get("maint_start_ts"):
                ext_end = f.get("maint_end_ts")
                cur_start = data.get("maint_start_ts")
                if ext_end and cur_start and int(ext_end) > int(cur_start):
                    put("maint_end_ts", ext_end, src, ts)
                put("compensation", f.get("compensation"), src, ts)
                continue
            announced = f.get("preinstall_announced_ts")
            if f.get("preinstall_available") and type(announced) is int and 0 < announced <= now:
                # Repair only a proven legacy publication fallback, not an unrelated
                # official clock or an operator override. Retain all delivery receipts.
                if (data.get("preinstall_ts") == announced
                        and prov.get("preinstall_ts") == [PRIORITY.get(src, 10), ts]
                        and not f.get("preinstall_ts") and not data.get("preinstall_clock_explicit")):
                    data.pop("preinstall_ts", None)
                    prov.pop("preinstall_ts", None)
                    record.pop("preinstall_offset_h", None)
                    data.pop("preinstall_clock_explicit", None)
                put("preinstall_available", True, src, ts)
                put("preinstall_announced_ts", announced, src, ts)
            for k in ("preinstall_ts", "maint_start_ts", "maint_end_ts", "compensation"):
                put(k, f.get(k), src, ts)
            if (game.key == "endfield" and src == "endfield" and e.item.official
                    and 0 < e.item.published_ts <= now and f.get("preinstall_available")):
                # Availability by publication is not an exact start time. The
                # announcement's own instant is exact and real, so it is kept
                # and rendered as the announcement time — never the opening.
                put("preinstall_available", True, src, ts)
                put("preinstall_announced_ts", e.item.published_ts, src, e.item.published_ts)
        elif e.kind == "event_operator_reward":
            if game.key == "endfield" and src == "endfield" and e.item.official and 0 < ts <= now:
                put("endfield_event_rewards", f.get("endfield_event_rewards"), src, ts)
                put("endfield_new_operators", f.get("endfield_new_operators"), src, ts)
        elif e.kind == "banner":
            banners = dict(data.get("banners") or {})
            previous_operator = f.get("nte_previous_operator")
            if previous_operator and (not _official_owned(prov, "phase1") or not any(
                    _same_person(previous_operator, name) for name in (banners.get("phase1") or []))):
                continue  # a mid-version notice needs the locked preceding board as its anchor
            if previous_operator and game.key == "nte" and src == "nte" and e.item.official:
                start, end = f.get("nte_transition_start"), f.get("nte_transition_end")
                launch = data.get("maint_start_ts")
                if (type(start) is int and type(end) is int and type(launch) is int
                        and 0 < start - launch <= 60 * 86400 and 0 < end - start <= 24 * 3600
                        and "maint_start_ts" not in (data.get("estimated") or [])
                        and prov.get("maint_start_ts", [0])[0] == PRIORITY["nte"]):
                    put("maint_phase2_start_ts", start, src, ts)
                    put("maint_phase2_end_ts", end, src, ts)
            label = f.get("banner_special")
            if label:
                # The Reverb Convene / Chronicled Wish notice: its own `※` line, never a phase.
                # The wiki may have written the line first (it lists the banner before the
                # notice exists); the notice outranks it and later wiki reads leave it alone.
                five = [n for n in (f.get("banner_five") or []) if gachawiki.publishable_name(n)]
                cur_pri = prov.get("b_special", [0])[0]
                if five and cur_pri <= PRIORITY.get(src, 10):
                    special = dict(banners.get("special") or {})
                    # Preserve source order separately from the dict, whose keys
                    # are sorted during state serialization.
                    old_order = banners.get("special_order")
                    order = ([k for k in old_order if isinstance(k, str) and k in special]
                             if isinstance(old_order, list) else sorted(special))
                    order = list(dict.fromkeys(order))
                    order.extend(k for k in sorted(special) if k not in order)
                    # The same banner under the wiki's label (an X post without the bracketed
                    # name) keeps that label: one line, not two.
                    label = next((k for k, v in special.items() if _same_names(v, five)), label)
                    if special.get(label) != five:
                        special[label] = five
                        banners["special"] = special
                        prov["b_special_by"] = ["official"]
                    if label not in order:
                        order.append(label)
                    banners["special_order"] = order
                    prov["b_special"] = [PRIORITY.get(src, 10), ts]
                    data["banners"] = banners
                continue
            if game.key == "endfield" and src == "endfield" and e.item.official and 0 < ts <= now:
                count = f.get("endfield_chartered_count")
                if type(count) is int and count in (1, 2):
                    put("endfield_chartered_count", count, src, ts)
            phase = f.get("banner_phase")
            if phase is None and data.get("maint_start_ts"):
                ref_ts = int(f.get("banner_start_ts") or ts)
                phase = 1 if ref_ts < int(data["maint_start_ts"]) + 7 * 86400 else 2
            if phase in (1, 2):
                key5, key4 = f"phase{phase}", f"phase{phase}_4"
                five = f.get("banner_five")
                four = list(f.get("banner_four") or [])
                # Re-reading the SAME single post after a parser fix heals its own name (see the 4★ note below).
                same5 = (
                    not prov.get(f"b_{key5}_multi")
                    and prov.get(f"b_{key5}") == [PRIORITY.get(src, 10), ts]
                    and prov.get(f"b_{key5}_id", e.item.id) == e.item.id
                )
                if five and _official_owned(prov, key5) and not same5:
                    have5 = list(banners.get(key5) or [])
                    # Publishers split co-running banners across separate notices (e.g. Kuro puts
                    # reruns in website Phase I/II articles and the debut 5★ in a standalone X Convene
                    # post; HoYoverse posts Event Wish and Event Wish-2 separately). Co-running banners
                    # in the same phase share the same boosted 4★ lineup.
                    sibling_4s = (
                        len(four) >= 2
                        and not _four_star_problem(game, four, None, None)
                        and _same_names(banners.get(key4), four)
                    )
                    if sibling_4s:
                        extra = [n for n in five if not any(_same_person(n, h) for h in have5)]
                        if extra:
                            reruns = banners.get("reruns") or []
                            if (
                                reruns
                                and all(any(_same_person(h, r) for r in reruns) for h in have5)
                                and not any(_same_person(n, r) for n in extra for r in reruns)
                            ):
                                combined = extra + have5
                            else:
                                combined = have5 + extra
                            cur_pri, cur_ts = prov.get(f"b_{key5}", [0, 0])
                            banners[key5] = combined
                            prov[f"b_{key5}"] = [max(cur_pri, PRIORITY.get(src, 10)), max(cur_ts, ts)]
                            prov[f"b_{key5}_by"] = ["official"]
                            prov[f"b_{key5}_multi"] = True
                            prov.pop(f"b_{key5}_id", None)
                            prov.pop(f"b_{key5}_conflict", None)
                            _confirm(data, prov, key5, "official", combined, combined, banners)
                        else:
                            prov.pop(f"b_{key5}_conflict", None)
                    elif prov.get(f"b_{key5}_multi") and all(
                        any(_same_person(n, h) for h in have5) for n in five
                    ):
                        prov.pop(f"b_{key5}_conflict", None)
                    elif not _same_names(have5, five):
                        conflict = ", ".join(five)
                        if prov.get(f"b_{key5}_conflict") != conflict and notes is not None:
                            notes.append(f"⚠️ {game.short} {version} phase {phase}: a later notice names "
                                         f"{conflict}, the locked official name is kept. Correct it via "
                                         "config/overrides.json if the notice is right.")
                        prov[f"b_{key5}_conflict"] = conflict
                    else:
                        prov.pop(f"b_{key5}_conflict", None)
                elif five and (same5 or _official_may_write(prov, key5)):
                    have5 = list(banners.get(key5) or [])
                    if (not same5 and have5 and not _same_names(have5, five)
                            and all(any(_same_person(n, h) for h in have5) for n in five)):
                        # Publishers also post SINGLE banners of a co-running phase (a rerun
                        # notice while the debuts run the whole version). A notice whose names
                        # are all already on the card MENTIONS the phase; it does not correct
                        # it, so the unnamed co-runners are kept — HSR 4.8 lost Ellen and Astra
                        # Yao this way on 2026-12-22 (X 2135254004980392368): a Robin-only read
                        # replaced the locked roster and the whole-version line vanished with
                        # it. A name NOT on the card is still a correction and still replaces.
                        if prov.get(f"b_{key5}_partial") != ",".join(five):
                            log.info("banner %s: notice names only %s — keeping the card's %s",
                                     key5, ", ".join(five), ", ".join(have5))
                            prov[f"b_{key5}_partial"] = ",".join(five)
                    else:
                        if _names(banners.get(key5)) != _names(five):
                            prov[f"b_{key5}_by"] = ["official"]           # a new name from the notice
                        banners[key5] = five
                        prov[f"b_{key5}"] = [PRIORITY.get(src, 10), ts]
                        prov[f"b_{key5}_id"] = e.item.id
                        prov.pop(f"b_{key5}_multi", None)
                        prov.pop(f"b_{key5}_partial", None)
                        _confirm(data, prov, key5, "official", five, five, banners)   # the notice locks it
                four = list(f.get("banner_four") or [])
                if (four or f.get("banner_four_unsure")) and prov.get(f"b_{key4}", [0])[0] < PRIORITY["override"]:
                    flag = f"b_{key4}_tba"
                    # Re-reading the SAME post (same source, same timestamp) is not two official
                    # sources disagreeing -- it is this bot parsing one notice better than it did
                    # before. Comparing against the stored list there would latch the OLD, wrong
                    # list into a permanent TBA: HSR 4.6 phase1_4 held three light cones written
                    # by post 46851682, and the corrected reader re-reads that very post.
                    # Disagreement only means something between DIFFERENT posts.
                    same_post = prov.get(f"b_{key4}") == [PRIORITY.get(src, 10), ts]
                    owned = _official_owned(prov, key4)
                    # Only a list an OFFICIAL notice wrote can disagree with a new official notice.
                    # A list the feed and the wiki locked between them is corrected by the notice.
                    problem = _four_star_problem(
                        game, four,
                        None if (same_post or not owned) else banners.get(key4),
                        None if same_post else prov.get(flag))
                    if same_post:
                        prov.pop(flag, None)
                    held = (problem and key4 in banner_settled(data) and problem != "official sources disagree") \
                        or (owned and not four)           # an empty reading never wipes an official list
                    if held:
                        pass        # a doubtful reading never blanks or replaces a locked list
                    elif problem:
                        banners[key4] = []                                    # TBA
                        prov.pop(f"b_{key4}_by", None)
                        prov[f"b_{key4}"] = [PRIORITY.get(src, 10), ts]
                        if prov.get(flag) != problem and notes is not None:
                            notes.append(f"⚠️ {game.short} {version} phase {phase}: 4★ shown as TBA — {problem} "
                                         f"(found: {', '.join(four) or 'nothing usable'}). Confirm via "
                                         "config/overrides.json if you know the names.")
                        prov[flag] = problem
                    else:
                        if _names(banners.get(key4)) != _names(four):
                            prov[f"b_{key4}_by"] = ["official"]
                        banners[key4] = four
                        cur4_pri, cur4_ts = prov.get(f"b_{key4}", [0, 0])
                        prov[f"b_{key4}"] = (
                            [PRIORITY.get(src, 10), ts]
                            if (same_post or not owned)
                            else [max(cur4_pri, PRIORITY.get(src, 10)), max(cur4_ts, ts)]
                        )
                        _confirm(data, prov, key4, "official", four, four, banners)
            data["banners"] = banners

    # presentation: the announcement's link, key art, source and air time. Decided ONCE, from ONE
    # post, and then locked (see announcement_locked). Before the lock, every run rebuilt the link
    # and key art from whatever program posts were still inside the lookback window, so when the
    # real announcement aged out of that window a same-day giveaway post took the card over
    # (ZZZ 3.3, 2026-10-09). Earliest first: the announcement precedes any reminder about it.
    if program_items:
        locked = announcement_locked(data)   # read BEFORE program_seen is set below, or it is always True
        data["program_seen"] = True          # this card already shows the real announcement
        if not locked:
            # Only a post that GIVES an air time can open the lock. A teaser without one shows
            # for now (as it always did) but stays unlocked, so the real announcement can still
            # take the card -- and its air time, which the teaser never had.
            timed = [e for e in program_items if e.fields.get("program_ts")]
            # X first (LOCK_RANK), then the earliest post: the announcement precedes any reminder
            lock = sorted(timed or program_items,
                          key=lambda e: (-LOCK_RANK.get(e.item.source, 0), e.item.published_ts))[0]
            lf, lsrc, lts = lock.fields, lock.item.source, lock.item.published_ts
            for k in ("program_ts", "program_name", "version_name", "youtube_video"):
                put(k, lf.get(k), lsrc, lts)
            # the link and the key art come from the SAME post -- never one from each
            _pin_announcement(data, lock, [(e.item.source_label, e.item.url) for e in program_items])
            data["announcement_locked"] = bool(timed)
        elif data.get("announcement_locked"):
            _upgrade_announcement(data, program_items, put)
        if announcement_locked(data):
            # Same-post CMS edit backfill: when an official post is edited shortly after going
            # live (e.g. HSR 4.7 HoYoLAB 47210911 adding the YouTube stream URL ~1-2 min after
            # publication), fill missing/updated version_name & youtube_video without unlocking
            # or moving title_url / key art.
            pinned = next(
                (e for e in program_items if data.get("source_url") and e.item.url == data.get("source_url")),
                None,
            )
            if game.key == "silverpalace" and version == SILVER_LAUNCH_ID:
                _silver_preview_correction(data, prov, program_items, now, put, notes)
            if pinned is not None:
                if (game.key in ("hna", "ananta") and version.startswith("program:")
                        and pinned.fields.get("program_ts") != data.get("program_ts") and notes is not None):
                    notes.append(f"⚠️ {game.short}: same-post program time changed without ordered revision evidence; held")
                for k in ("version_name", "youtube_video"):
                    put(k, pinned.fields.get(k), pinned.item.source, pinned.item.published_ts)
                if not data.get("images") and pinned.fields.get("images"):
                    data["images"] = rank(pinned.fields["images"])
            # Simultaneous or shortly-delayed cross-platform backfill: if X won LOCK_RANK using a
            # shortener without a direct YouTube video ID while HoYoLAB/Kuro carries it, OR if
            # HoYoLAB/Kuro won at 6:00 PM without a YouTube link and X posted minutes later (e.g.
            # 6:04 PM) carrying the stream URL, backfill ONLY missing youtube_video / version_name
            # while keeping the winning first-poster's link and media untouched.
            if data.get("program_ts") and data.get("announcement_ts") and (
                not data.get("youtube_video") or not data.get("version_name")
            ):
                ann_ts = int(data["announcement_ts"])
                for sib in program_items:
                    head = sib.item.title if sib.item.title else (sib.item.text or "")[:HEADLINE_LEN]
                    if (
                        sib.fields.get("program_ts") == data["program_ts"]
                        and abs(sib.item.published_ts - ann_ts) <= SIBLING_BACKFILL_S
                        and not NOT_PROGRAM_TITLE.search(head)
                    ):
                        for k in ("version_name", "youtube_video"):
                            if not data.get(k) and sib.fields.get(k):
                                put(k, sib.fields[k], sib.item.source, sib.item.published_ts)
    else:
        # nobody in the lookback window announced the program: look the article up on the
        # official news page / HoYoLAB news list (link + full-size key art + air time).
        apply_program_media(data, prov, media, now)
        if not data.get("title_url"):
            notice = next((e for e in extracts if e.kind == "maintenance"), None)
            if notice:
                data.setdefault("title_url", notice.item.url)
                data.setdefault("source_url", notice.item.url)
                data.setdefault("source_label", notice.item.source_label)
                data.setdefault("source_links", [(notice.item.source_label, notice.item.url)])
                # NOTE: the notice's own cover is deliberately NOT used as the card image — a
                # maintenance notice cover (Pompom on HSR 4.6) is not the program's key art.

    # launcher: pre-download became available (official client signal)
    if (launcher.get("pre") == version and
            (not data.get("preinstall_ts") or data.get("preinstall_observed")
             or prov.get("preinstall_ts", [0])[0] < PRIORITY["launcher"])):
        data["preinstall_ts"] = int(launcher.get("observed_preinstall_ts") or record.get("pre_detected_ts") or now)
        record.setdefault("pre_detected_ts", data["preinstall_ts"])
        prov["preinstall_ts"] = [PRIORITY["launcher"], now]
        data["preinstall_observed"] = True
        data["preinstall_observed_source"] = "launcher"
    if (not data.get("preinstall_ts") and game.key not in ("endfield", "nte", "silverpalace")
            and data.get("preinstall_available") and data.get("preinstall_announced_ts")):
        data["preinstall_ts"] = data["preinstall_announced_ts"]
        prov["preinstall_ts"] = [PRIORITY["launcher"], now]
        data["preinstall_observed"] = True
        data["preinstall_observed_source"] = "official notice"

    if data.get("preinstall_observed"):
        _unmark_estimated(data, "preinstall_ts")

    # countdown sites: an ESTIMATE for every field no official source has given yet
    apply_estimates(data, prov, estimates, now)

    # banner feed: fill empty banner phases from hub.json, and from the official calendar (names only)
    if banner_feed or calendar:
        rel_ts = data_release_ts(data)
        if calendar and wiki and not any(
                data.get(k) and k not in (data.get("estimated") or [])
                for k in ("maint_start_ts", "maint_end_ts")):
            # Names can agree while the cadence date is wrong. Use that agreement
            # only to associate banner phases; never promote it to maintenance.
            rel_ts = calendarfeed.phase1_anchor(calendar, version, wiki.get("phase1") or []) or rel_ts
        lineup = banner_feed_for(banner_feed, rel_ts) if (banner_feed and rel_ts) else {}
        cal = calendarfeed.lineup(calendar, rel_ts, game.four_star_count) if calendar else {}
        apply_banner_feed(data, prov, lineup, now, calendar=cal)
        duration = cal if "whole_version" in cal else lineup
        if "whole_version" in duration and data.get("banners_availability_source") != "wiki":
            data["banners_availability"] = {"whole_version": duration["whole_version"]}
            data["banners_availability_source"] = "calendar" if duration is cal else "feed"

    # the game's own wiki: fill whatever is still TBA (phases, 4★, re-runs, the early tier)
    apply_gacha_wiki(game, data, prov, wiki, now)

    # human overrides win over everything
    for key in ("program_ts", "preinstall_ts", "maint_start_ts", "maint_end_ts"):
        if key in override:
            ts = _to_ts(override[key])
            if ts:
                if data.get(key) != ts or prov.get(key, [0])[0] != PRIORITY["override"]:
                    prov[key] = [PRIORITY["override"], now]
                data[key] = ts
                if key == "preinstall_ts":
                    data.pop("preinstall_observed", None)
                    data.pop("preinstall_observed_source", None)
                    data["preinstall_clock_explicit"] = True
                _unmark_estimated(data, key)
                if key == "maint_start_ts":
                    data.pop("maint_postponed", None)
                    prov.pop("maint_postponed", None)
    for key in ("program_name", "version_name", "compensation"):
        if override.get(key):
            data[key] = override[key]
    if override.get("title_url"):
        # A human-verified link pins the announcement itself: the title AND the source button move
        # together, and any stale copy of the same source is dropped (it would otherwise survive as
        # a second, wrong button next to the corrected one). The button is named for the host the
        # override points at, not for whatever the broken record carried: a HoYoLAB pin under an
        # "X Post" label is exactly the wrong card this override exists to repair.
        link = override["title_url"]
        label = _link_label(link, data.get("source_label") or "Source")
        replaced = {data.get("title_url"), data.get("source_url")} - {None, ""}   # the post being moved off
        rest = [(lbl, u) for lbl, u in (data.get("source_links") or [])
                if lbl != label and u != link and u not in replaced]
        data["title_url"] = link
        data["source_url"] = link
        data["source_label"] = label
        data["source_links"] = ([(label, link)] + rest)[:3]
    if override.get("image"):
        data["images"] = [override["image"]]
    if isinstance(override.get("banners"), dict):
        banners = dict(data.get("banners") or {})
        for k, v in override["banners"].items():
            if k == "special" and isinstance(v, dict):
                # {label: names} — the `※` lines; an empty dict removes them.
                if banners.get(k) != v or prov.get(f"b_{k}", [0])[0] != PRIORITY["override"]:
                    prov[f"b_{k}"] = [PRIORITY["override"], now]
                    prov[f"b_{k}_by"] = ["override"]
                banners[k] = v
                banners["special_order"] = list(v)
            elif isinstance(v, list):
                if banners.get(k) != v or prov.get(f"b_{k}", [0])[0] != PRIORITY["override"]:
                    prov[f"b_{k}"] = [PRIORITY["override"], now]
                banners[k] = v
                if v:                                  # a human-set name is confirmed and locked
                    data["banners_settled"] = sorted(banner_settled(data) | {k})
        data["banners"] = banners

    # Last, derive only what every external source and human override left empty. This can use a
    # real maintenance start or an explicitly labelled countdown estimate; either way the derived
    # pre-install value remains labelled estimated until an official notice replaces it.
    #
    # Order matters: derive_cycle may supply the maintenance start that derive_preinstall needs,
    # so a version nobody has dated yet still gets a complete, visibly-estimated set of times.
    recs = records if records is not None else {}
    derive_cycle(game, version, data, prov, now, recs, lead_h)
    derive_release_pattern(game, data, prov, now, lead_h)
    # Forward-only, mirroring derive_cycle: a past version keeps the history it published
    # (NTE 1.5 shipped without a pre-download — the cadence must never invent one for it),
    # and a name-keyed identity is not a cycle the model predicts. The anchor version itself
    # still qualifies: its pre-download notice may arrive after its maintenance notice.
    # Unrecognised labels ("test") keep the old behaviour — their record already carries the
    # maintenance start the pre-install is derived from.
    #
    # The anchor is read from the *other* versions' real starts, never this version's own
    # record: a maintenance date saved on a prior run would otherwise promote the version to
    # its own anchor and flip the gate run-to-run (skip the run the notice first lands, then
    # invent a pre-download the next run), churning the card. Excluding the current version
    # makes the gate stable and matches derive_cycle's forward rule.
    prior_starts = observed_starts({v: r for v, r in (recs or {}).items() if v != version})
    anchor_version, _ = _anchor_of(prior_starts, getattr(game, "cadence", None))
    past_cycle = version_key(version) != (0, 0) and version_key(version) < version_key(anchor_version)
    if not past_cycle and not version.startswith("name:"):
        derive_preinstall(game, data, prov, now, lead_h)
    reject_conflicting_timing_estimates(game, data, prov)
    record["prov"] = prov
    return data


# --------------------------------------------------------------------------- pipeline
def repost_problem(repost: str, games: list, records_of) -> str | None:
    """Explain why a REPOST request can't be honoured (None = fine).

    Validates every target the runners actually accept, so a request the milestone
    path honours never draws a false rejection: `game:version` posts a schedule card,
    `game:version:<kind>` re-sends one milestone card (kind in
    maintenance.MILESTONE_KINDS — `:live` is documented in CONFIGURATION.md),
    `all` covers every milestone, and comma-separated targets are checked one by one
    exactly as maintenance._repost_matches splits them. A bare `game` still asks for
    `game:version`: schedule cards take exactly one target.
    """
    if not repost:
        return None
    from .maintenance import MILESTONE_KINDS  # deferred: maintenance imports this module
    keys = [g.key for g in games]
    problems: list[str] = []
    for raw in repost.split(","):
        tok = raw.strip()
        if not tok or tok == "all":                    # `all` is a milestone target, not a game
            continue
        rg, _, rv = tok.partition(":")
        if not rv:
            problems.append("use game:version, e.g. starrail:4.6")
            continue
        if rg not in keys:
            problems.append(f"unknown or inactive game '{rg}' (use one of: {', '.join(keys)})")
            continue
        rv_ver, _, kind = rv.partition(":")
        tracked = sorted(records_of(rg), key=version_key)
        if rv_ver not in tracked:
            have = ", ".join(tracked) if tracked else "none yet"
            problems.append(f"version {rv_ver} isn't tracked — only versions the bot has already seen "
                            f"in an official post can be reposted (tracked: {have})")
        elif kind and kind not in MILESTONE_KINDS:
            problems.append(f"unknown milestone kind '{kind}' (use one of: {', '.join(MILESTONE_KINDS)})")
    if not problems:
        return None
    return f"⚠️ repost '{repost}': " + "; ".join(problems)


async def _retire_fan_program_placeholders(ctx, game: Game, records: dict) -> None:
    """Retire `program:<air-time>` placeholder cards whose announcement was a fan program.

    A fan-creation special program (see FAN_PROGRAM_RE) slipped the headline screen once
    (Endfield, 2026-12-30) and opened a placeholder version card. With the classifier fixed
    such a record is never reached through extracts again, so sweep existing placeholders
    here: re-read the recorded announcement tweet and, only when it positively is a fan
    program, retire the card (ids dropped, never reposted) and say so once. Any doubt — no
    seed, unreachable tweet, test mode, an explicit REPOST — leaves the record alone. The
    Discord messages themselves are deleted by the operator; retirement guarantees the bot
    will not resurrect them."""
    s = ctx.settings
    if s.test_mode:
        return
    from .sources.twitter import program_seed  # deferred: sources.twitter imports schedule
    tweet_fn = getattr(getattr(ctx, "x", None), "tweet", None)
    if not callable(tweet_fn):
        return
    for ver, record in list(records.items()):
        if not isinstance(record, dict) or not re.fullmatch(r"program:[0-9]{10}", str(ver)):
            continue
        if record.get("status") not in ("posted", "live") or record.get("card_retired"):
            continue
        if s.repost == f"{game.key}:{ver}":
            continue                    # an explicit REPOST is the operator's deliberate override
        seed = program_seed(game.key, ver)
        tid, account = seed.get("id"), seed.get("account")
        if not tid:
            continue
        try:
            tweet = await tweet_fn(str(tid), account)
        except Exception:  # noqa: BLE001 — a failed re-read retires nothing
            continue
        text = tweet.get("text") if isinstance(tweet, dict) else None
        if not isinstance(text, str) or not FAN_PROGRAM_RE.search(text[:HEADLINE_LEN]):
            continue
        former, mirror = record.get("message_id"), record.get("mirror_message_id")
        record["card_retired"] = ctx.now
        record.pop("message_id", None)
        record.pop("mirror_message_id", None)
        record.pop("mirror_hash", None)
        ctx.report.append(
            f"🗂 {game.short} {ver}: its announcement is a fan-creation special program, "
            f"not a version program — card retired (message {former or '—'}"
            + (f", mirror {mirror}" if mirror else "")
            + "); delete the Discord message manually, it will not be reposted")


async def run(ctx) -> None:
    s = ctx.settings
    for game in ctx.games:
        try:
            live_info = ctx.versions.get(game.key, {})
            records = ctx.state.schedule_records(game.key)
            await _retire_fan_program_placeholders(ctx, game, records)
            by_version = version_extracts(ctx, game, log_missing=True)
            overrides = (ctx.overrides or {}).get(game.key) or {}
            if not isinstance(overrides, dict):
                overrides = {}
            for ver in overrides:
                if ver in records and ver not in by_version:
                    by_version[ver] = []                       # override-only edits
            if s.repost:
                rg, _, rv = s.repost.partition(":")
                if rg == game.key and rv in records and rv not in by_version:
                    by_version[rv] = []

            await gather_banner_search(ctx, game, records, by_version)
            await gather_calendar(ctx, game, records, by_version)
            # Wiki refreshes have their own clock, not the official timeline's. A
            # quiet tick (or a calendar read just before the wiki becomes due)
            # must not starve a posted card's enrichment until another post lands.
            # Enqueue existing editable cards only: never create historical/test
            # posts, revive retired cards, or broaden official intake lookback.
            if (s.gacha_wiki and s.edit_on_update and not s.test_mode and ctx.fetcher is not None
                    and game.key in gachawiki.WIKIS):
                live = live_info.get("live")
                for ver, rec in records.items():
                    data = rec.get("data") or {}
                    start = data.get("maint_start_ts")
                    if (rec.get("status") not in ("posted", "live") or rec.get("card_retired")
                            or not valid_version_identity(game, ver)
                            or (live and version_key(ver) < version_key(live))
                            or (start and ctx.now > int(start) + CARD_FREEZE_D * 86400)):
                        continue
                    if wiki_recheck_due(game, data, ctx.now):
                        by_version.setdefault(ver, [])
            bootstrapped = ctx.state.is_bootstrapped("schedule", game.key)
            est = (ctx.estimates.get(game.key) or {}) if s.countdown_estimates else {}
            media = (ctx.media.get(game.key) or {}) if s.program_media else {}
            feed_list = (ctx.banners.get(game.key) or []) if s.banner_feed else []
            # Banner-feed recheck, the wiki clock's sibling: an already-posted card
            # whose phases are still empty re-enters merge when the feed can fill them
            # now. Without this a feed landing after the post (or a later phase
            # announced after it) waits for an unrelated extract on games the wiki
            # clock does not seed.
            if feed_list and s.edit_on_update and not s.test_mode and not s.repost:
                live = live_info.get("live")
                for ver, rec in records.items():
                    if ver not in by_version and banner_feed_recheck_due(
                            game, ver, rec, feed_list, ctx.now, live):
                        by_version.setdefault(ver, [])
            for ver in sorted(by_version, key=version_key):
                version_est = est if (est.get("version") in (None, ver)) else {}
                await _handle_version(ctx, game, ver, by_version[ver], records, overrides.get(ver, {}),
                                      live_info, bootstrapped, version_est, media.get(ver), feed_list)
            # A renderer/config change is not a source discovery. Settled cards
            # may never enter by_version again, but their existing messages still
            # need presentation-only corrections. Never retry an edit attempted
            # by the normal pipeline in this same tick.
            await reconcile_rendered_cards(ctx, game, records, handled=set(by_version))
            if not bootstrapped and ctx.reachable.get(game.key, True):
                ctx.state.mark_bootstrapped("schedule", game.key)   # only after a source really answered
        except Exception as exc:  # noqa: BLE001 — isolate per-game schedule execution
            log.exception("schedule run failed for %s", game.key)
            ctx.errors.append(f"{game.short} schedule failed: {exc}")
    problem = repost_problem(s.repost, ctx.games, ctx.state.schedule_records)   # after this run's records
    if problem:
        ctx.report.append(problem)


async def reconcile_rendered_cards(ctx, game: Game, records: dict, *, handled: set[str]) -> None:
    """PATCH owned existing cards from saved data only; never enrich or create.

    Independent of wiki/source clocks and live-version hints: an older version
    remains editable until its normal freeze/retirement boundary. Failed PATCHes
    retain their IDs and hashes; no replacement POST or new mirror is permitted.
    """
    s, now = ctx.settings, ctx.now
    if s.test_mode or not s.edit_on_update or s.repost:
        return
    primary = s.webhook("schedule", game.key)
    mirror_name, mirror = s.mirror_webhook_source("schedule", game.key)
    routes = [(primary, "message_id", "webhook_fp", "payload_hash", s.ping("schedule", game.key))]
    if mirror and (not primary or webhook_fingerprint(mirror) != webhook_fingerprint(primary)):
        routes.append((mirror, "mirror_message_id", "mirror_webhook_fp", "mirror_hash", Ping()))
    for ver, record in records.items():
        data = record.get("data") or {}
        start = data.get("maint_start_ts")
        if (ver in handled or record.get("status") not in ("posted", "live")
                or record.get("card_retired") or not valid_version_identity(game, ver)
                or not data or (start and now > int(start) + CARD_FREEZE_D * 86400)):
            continue
        for hook, id_key, fp_key, hash_key, ping in routes:
            is_mirror = id_key == "mirror_message_id"
            mid = record.get(id_key)
            if (not hook or not mid or record.get(fp_key) != webhook_fingerprint(hook)
                    or (is_mirror and record.get("mirror_retired"))):
                continue
            h = stable_hash(schedule_payload(game, data, s, ping)["components"])
            if h == record.get(hash_key):
                continue
            res = await ctx.webhook.edit(hook, mid, schedule_payload(game, data, s, ping, updated_ts=now))
            label = f"{mirror_name} copy" if is_mirror else "schedule card"
            if res.ok:
                record[hash_key] = h
                if not is_mirror:
                    record["updated_at"] = now
                ctx.report.append(f"✏️ {game.short} {ver}: {label} presentation updated")
            elif is_mirror:
                ctx.report.append(f"⚠️ {game.short} {ver}: {label} presentation not updated "
                                  f"({res.status}) {res.error}")
            else:
                ctx.errors.append(f"{game.short} {ver}: presentation edit failed ({res.status}) {res.error}")


async def gather_wiki_lineup(ctx, game: Game, ver: str, record: dict) -> dict | None:
    """Ask the game's wiki for this version's line-up — only while a blank remains.

    The short-circuit is the whole traffic budget: a version whose banner block is complete AND
    confirmed costs zero requests, for ever, no matter how often the monitor runs. A complete block
    with an unconfirmed name is still checked until the card freezes, because the wiki may confirm it.
    """
    if not ctx.settings.gacha_wiki or game.key not in gachawiki.WIKIS:
        return None
    data = record.get("data")
    if data is None:
        data = record["data"] = {}          # a brand-new record: keep the read stamp (merge keeps it too)
    _sync_official_locks(data, record.get("prov") or {})
    if not wiki_recheck_due(game, data, ctx.now):
        return None
    start = data.get("maint_start_ts")
    if start and ctx.now > int(start) + CARD_FREEZE_D * 86400:
        return None            # the card is frozen (never edited again) -> asking is pure waste
    try:
        out = await gachawiki.fetch_lineup(ctx.fetcher, game.key, ver, game.four_star_count,
                                           game.card.four_star_summary)
    except Exception as e:                                   # noqa: BLE001 — one wiki, never fatal
        log.warning("%s wiki lookup failed for %s: %s", game.key, ver, e)
        out = None
    if out is None:
        data["banners_checked_ts"] = ctx.now                 # asked and failed: no retry until the interval passes
    return out


def banner_search_due(game: Game, data: dict, now: int) -> bool:
    """Whether the title search runs for this card now. Same budget as the wiki: a settled block is
    never searched, a frozen card is never searched, an incomplete block every WIKI_INCOMPLETE_H hours
    and a complete-but-unconfirmed block every WIKI_RECHECK_H hours. It has its own stamp
    (`banners_search_ts`), so the two sources do not reset each other's clock."""
    if not game.banner_titles or banner_phases_done(game, data):
        return False
    start = data.get("maint_start_ts")
    if start and now > int(start) + CARD_FREEZE_D * 86400:
        return False
    interval = WIKI_RECHECK_H if banner_block_complete(game, data) else WIKI_INCOMPLETE_H
    return now - int(data.get("banners_search_ts") or 0) >= interval * 3600


async def gather_banner_search(ctx, game: Game, records: dict, by_version: dict) -> None:
    """Find each live or upcoming card's banner notices BY TITLE, whatever their age, and feed the
    hits into the same merge as every other official post. This is what lets a Phase I notice that
    is older than the lookback window still lock its names (HSR 4.6 Phase I, 2026-09-27).

    Only cards that still hold a TBA or an unconfirmed name are asked, and only when due. A hit only
    adds a candidate: the names are still read from the body by extract_banner(), and the normal
    lock rules decide what they may overwrite."""
    if not ctx.settings.banner_search or not game.banner_titles or ctx.fetcher is None:
        return                                        # no lookup possible -> no request and no stamp
    from .sources import banner_search  # noqa: I001 — lazy: banner_search -> hoyolab -> this module
    live = (ctx.versions.get(game.key) or {}).get("live")
    due = []
    for ver, rec in records.items():
        if game.key in ("hna", "ananta") and ver.startswith("program:"):
            continue  # title search cannot prove which anonymous program owns a banner
        if live and version_key(ver) < version_key(live):
            continue                                  # older cards are frozen history
        data = rec.get("data")
        if data is None:
            data = rec["data"] = {}                   # keep the stamp on a brand-new record
        _sync_official_locks(data, rec.get("prov") or {})
        if banner_search_due(game, data, ctx.now):
            due.append((ver, data))
    if not due:
        return
    found = await asyncio.gather(*(banner_search.find(ctx.fetcher, game, ver) for ver, _ in due),
                                 return_exceptions=True)
    for (ver, data), items in zip(due, found):
        data["banners_search_ts"] = ctx.now           # asked (answered or not): no retry until due again
        if isinstance(items, BaseException):
            log.warning("%s banner search failed for %s: %s", game.key, ver, items)
            continue
        have = {e.item.id for e in by_version.get(ver, [])}
        added = 0
        for item in items:
            if item.id in have:
                continue
            fields = extract_banner(item)
            if not fields:
                continue
            by_version.setdefault(ver, []).append(Extract(item=item, kind="banner", version=ver, fields=fields))
            have.add(item.id)
            added += 1
        log.info("[%s] %s banner search: %d notice(s) by title, %d new", game.key, ver, len(items), added)


async def gather_calendar(ctx, game: Game, records: dict, by_version: dict) -> None:
    """Read the official calendar (api.ennead.cc) for each live or upcoming card whose banner block
    still holds a TBA or an unconfirmed name, on the same budget as the title search (its own stamp,
    `calendar_ts`). It keeps the version's 5★ banners on the record, and the merge fills and confirms
    phases from them. One request per game per run, and none when nothing is due.

    A calendar name only adds a witness: it fills an empty phase, and it locks a name once another
    group (the hub, the wiki, an official notice) names the same character."""
    if not ctx.settings.banner_calendar or ctx.fetcher is None:
        return
    if game.key not in calendarfeed.SLUGS:
        return
    live = (ctx.versions.get(game.key) or {}).get("live")
    due = []
    for ver, rec in records.items():
        if live and version_key(ver) < version_key(live):
            continue                                  # older cards are frozen history
        data = rec.get("data") or {}
        if calendar_due(game, data, ctx.now):
            due.append((ver, rec))
    if not due:
        return
    banners = await calendarfeed.fetch_banners(ctx.fetcher, game.key)
    for ver, rec in due:
        data = rec.setdefault("data", {})
        data["calendar_ts"] = ctx.now                  # asked (answered or not): no retry until due again
        if banners is None:
            continue                                   # the request failed: keep what the card holds
        mine = [b for b in banners if b.get("version") == ver]
        rec["calendar"] = {"ts": ctx.now, "banners": mine}
        if mine and ver not in by_version:
            by_version[ver] = []                       # the merge must run for this version
        fours = sum(1 for b in mine if b.get("featured4"))
        log.info("[%s] %s calendar: %d banner(s) with a 5★ character, %d with a 4★ list",
                 game.key, ver, len(mine), fours)


def calendar_due(game: Game, data: dict, now: int) -> bool:
    """Same budget as the title search: a card whose phases are final never (banner_phases_done), a frozen
    card never, an incomplete block every WIKI_INCOMPLETE_H hours and an unconfirmed one every WIKI_RECHECK_H hours."""
    if banner_phases_done(game, data):
        return False
    start = data.get("maint_start_ts")
    if start and now > int(start) + CARD_FREEZE_D * 86400:
        return False
    interval = WIKI_RECHECK_H if banner_block_complete(game, data) else WIKI_INCOMPLETE_H
    return now - int(data.get("calendar_ts") or 0) >= interval * 3600


async def _sync_mirror(ctx, game: Game, ver: str, record: dict, data: dict, now: int,
                       settled: bool = False, repost: bool = False) -> None:
    """Deliver the same card to the game's own channel, in the same pass — but silently.

    This is a fan-out, not a Discord "follow": the copy is rebuilt from the same data and is
    edited together with the original for the whole life of the version. That is the point —
    a schedule card is a living document (TBA banners fill in, guessed maintenance times are
    replaced by the official notice), so a copy that were only posted once would sit in
    #zzz-news showing estimates forever, which is worse than having no copy at all.

    The copy is built with an empty `Ping()` on purpose, and that is the one way it differs
    from the original. The role has already been mentioned in the schedule channel; mentioning
    it again here would notify every member TWICE for one announcement. An empty Ping also
    removes the mention *text*, so the copy does not render a dead blue @role pill that
    notifies nobody — it just reads as a clean card.

    The copy is strictly a convenience, so every failure is reported and swallowed: a broken
    game-channel webhook must never stop the real card in the schedule channel from being
    posted or kept up to date, and must never fail the run. `mirror_hash` is tracked
    separately from `payload_hash` for the same reason — a copy that failed to update retries
    on the next run without dragging the primary card back through an edit it already made.
    (The two hashes are over different bodies anyway, since only one of them carries a ping.)
    """
    s = ctx.settings
    if record.get("mirror_retired") and not repost and not s.test_mode:
        return                                    # settled, and the copy is gone for good
    name, hook = s.mirror_webhook_source("schedule", game.key)
    if not hook:
        # Switched off, or the secret was removed. Drop the ids so that re-adding it later
        # posts a fresh copy instead of PATCHing a message in a channel we no longer know.
        for key in ("mirror_message_id", "mirror_webhook_fp", "mirror_hash"):
            record.pop(key, None)
        return
    if s.test_mode:
        # Never PATCH a live copy from a test run. Dropping the ids (in memory -- a test never
        # saves state) turns the branch below into a plain POST, so the bench still proves the
        # fan-out works and still leaves you a copy to delete, instead of silently rewriting
        # the production card in the game's channel and stamping a TEST banner on it.
        for key in ("mirror_message_id", "mirror_webhook_fp", "mirror_hash"):
            record.pop(key, None)
    primary = s.webhook("schedule", game.key)
    fp = webhook_fingerprint(hook)
    if primary and webhook_fingerprint(primary) == fp:
        return                                    # same channel — one card is enough

    def build(updated_ts: int | None = None) -> dict:
        payload = schedule_payload(game, data, s, Ping(), updated_ts=updated_ts)
        return mark_test(payload) if s.test_mode else payload

    body = build()                                # no "Updated …" footer -> stable to hash
    h = stable_hash(body["components"])
    mid = record.get("mirror_message_id")
    gone = None                                   # the copy existed, and Discord no longer has it
    if mid and record.get("mirror_webhook_fp") == fp:
        if record.get("mirror_hash") == h:
            return                                # copy already shows exactly this
        res = await ctx.webhook.edit(hook, mid, build(now))
        if res.ok:
            record["mirror_hash"] = h
            ctx.report.append(f"✏️ {game.short} {ver}: {name} copy updated")
            return
        if res.status != 404:
            ctx.report.append(f"⚠️ {game.short} {ver}: {name} copy not updated "
                              f"({res.status}) {res.error}")
            return
        gone = mid
        record.pop("mirror_message_id", None)     # 10008: gone for good -> one replacement
    # The copy follows the original, so CREATING one is held to the same rule the original's
    # 404 path follows: a version that is already out never gets a brand-new message. Callers
    # pass settled=True only from the maintenance path, where the original is an old card being
    # kept up to date; the post-success call site leaves it False because the original has just
    # been published and the copy must land beside it. Editing an existing copy returned above,
    # so living cards keep receiving their silent corrections either way.
    #
    # Without this the fan-out was the louder half of the 2026-10-08 regression: the primary card
    # at least had a settled check to skip, while this send() had none and dropped a fifteen-day-
    # old Genshin 7.1 card straight into #gi-news.
    if settled and not repost:
        record["mirror_retired"] = now
        # "copy not created" reads identically whether the copy was never made or was deleted
        # since, and those are different stories: the first is a fan-out that may never have
        # been wired, the second is somebody deleting a message. When this run is the one that
        # was told the copy is gone (10008), say which message vanished -- seen live on
        # 2026-10-09, where the 21:20 Genshin 7.1 card and its #gi-news copy were both removed
        # and the run could only report that no copy was being created, not that one had been.
        ctx.report.append(
            f"🗂 {game.short} {ver}: {name} copy not created — "
            + (f"copy {gone} was deleted (Discord 10008) and a settled version is not re-posted"
               if gone else "already out")
            + f" (repost with {game.key}:{ver} if you want it anyway)")
        return
    res = await ctx.webhook.send(hook, body)
    if res.ok:
        record.pop("mirror_retired", None)        # a copy exists again -> the retirement is over
        record.update({"mirror_message_id": res.message_id, "mirror_webhook_fp": fp,
                       "mirror_hash": h})
        ctx.report.append(f"🪞 {game.short} {ver}: also posted to {name} (no ping)")
    else:
        ctx.report.append(f"⚠️ {game.short} {ver}: {name} copy failed "
                          f"({res.status}) {res.error}")


# What a silent edit is allowed to be about, in the words the card uses. "Updated" on its own
# is the one report line that never says what it did, which is awkward for the one feature that
# is deliberately silent: a banner filling in, a guessed maintenance time being replaced by the
# official one and a corrected key art all read identically. Order is the order they matter in.
CARD_FIELDS = (("program_ts", "livestream time"), ("banners", "banners"),
               ("release_date", "published release day"), ("release_date_conflict", "release-day conflict"),
               ("banners_display", "display names"), ("endfield_chartered_count", "Chartered inventory"),
               ("preinstall_ts", "pre-install"), ("preinstall_available", "pre-install availability"),
               ("maint_start_ts", "maintenance start"),
               ("maint_end_ts", "maintenance end"), ("compensation", "compensation"),
               ("images", "key art"), ("title_url", "link"), ("version_name", "version name"))


def banner_change_detail(before_banners: dict, after_banners: dict, prov: dict) -> str:
    """"banners" in an edit summary says nothing about WHAT moved. The sub-keys that differ,
    each with the writer groups that hold them (prov's b_<key>_by): run #1349's summary line
    would have read `✏️ ZZZ 3.3: schedule card updated — banners (reruns ← wiki)`. A key with
    no writer group was withdrawn (the wiki retracted it), and renders as the bare key."""
    parts = []
    for k in BANNER_KEYS + ("four_star", "confirmed", "special"):
        if (before_banners or {}).get(k) == (after_banners or {}).get(k):
            continue
        writers = " + ".join((prov or {}).get(f"b_{k}_by") or [])
        parts.append(f"{k} ← {writers}" if writers else k)
    return ", ".join(parts)


def newly_locked_lines(before: dict, after: dict, prov: dict) -> list[str]:
    """One line per banner key that settled between two states, with the witnesses that
    settled it. Locks used to happen in total silence, so "why doesn't this name change any
    more?" was answerable only from the state file; the run summary now says it outright:
    `🔒 ZZZ 3.3: phase1_4 locked (calendar + wiki)`."""
    was, now = banner_settled(before), banner_settled(after)
    lines = []
    for k in BANNER_KEYS + ("four_star", "confirmed"):
        if k not in was and k in now:
            witnesses = " + ".join((prov or {}).get(f"b_{k}_by") or []) or "?"
            lines.append(f"{k} locked ({witnesses})")
    return lines


def _persist_live_program_seed(ctx, game: Game, ver: str, data: dict, now: int) -> None:
    """Persist an official X Special Program / Broadcast tweet discovered on the live Nitter
    timeline directly into `program_announcements.json` on the first run that locks the card.

    Previously only fallback lookups in `XClient.program_tweet()` called `save_program_seed()`,
    so timely announcements caught live on the 5-minute poll (such as Genshin Impact 7.2 tweet
    2112755760107081755 on 2026-10-21) were never written to `program_announcements.json` and
    aged out of Nitter a few days later."""
    if ctx.settings.test_mode or not data.get("announcement_locked") or data.get("announcement_source") != "x":
        return
    url = str(data.get("title_url") or "")
    m = re.search(r"https?://(?:x|twitter)\.com/([A-Za-z0-9_]+)/status/(\d{15,25})", url)
    if not m:
        return
    account, tid = m.group(1), m.group(2)
    entry = {
        "id": tid,
        "account": account,
        "url": f"https://x.com/{account}/status/{tid}",
        "posted_ts": int(data.get("announcement_ts") or now),
        "image": (data.get("images") or [""])[0],
        "found_at": int(now),
    }
    state_path = getattr(ctx.state, "path", None)
    seed_path = None
    if state_path is not None:
        try:
            if state_path.resolve() != (CONFIG_DIR.parent / "state" / "state.json").resolve():
                seed_path = state_path.parent / "program_announcements.json"
        except OSError:
            seed_path = state_path.parent / "program_announcements.json"
    from .sources.twitter import save_program_seed
    save_program_seed(game.key, ver, entry, path=seed_path)


async def _handle_version(ctx, game: Game, ver: str, extracts: list[Extract], records: dict,
                          override: dict, live_info: dict, bootstrapped: bool,
                          estimates: dict | None = None, media: dict | None = None,
                          banner_feed: list[dict] | None = None) -> None:
    s, now = ctx.settings, ctx.now
    record = records.setdefault(ver, {"status": "new", "first_seen": now})
    notes: list[str] = []
    anonymous_prelaunch = game.key in ("hna", "ananta") and ver.startswith("program:")
    wiki = None if anonymous_prelaunch else await gather_wiki_lineup(ctx, game, ver, record)
    live_info = dict(live_info or {})
    observed = (((ctx.state.data.get("maintenance") or {}).get(game.key) or {}).get("versions") or {}).get(ver) or {}
    if observed.get("observed_preinstall_ts"):
        live_info["observed_preinstall_ts"] = observed["observed_preinstall_ts"]
    data = merge(game, ver, extracts, record, override, live_info, now, notes,
                 None if anonymous_prelaunch else estimates, media,
                 None if anonymous_prelaunch else banner_feed, lead_h=observed_lead_h(records),
                 records={} if anonymous_prelaunch else records, wiki=wiki,
                 calendar=None if anonymous_prelaunch else (record.get("calendar") or {}).get("banners"))
    _persist_live_program_seed(ctx, game, ver, data, now)
    ctx.report.extend(notes)
    before = record.get("data") or {}      # merge() copies; record["data"] is reassigned below
    changed_fields = [lbl for key, lbl in CARD_FIELDS if before.get(key) != data.get(key)] if before else []
    if before:
        # "banners" alone answers nothing — say WHICH banner keys moved and who wrote them.
        # And a lock (a witness settling a name) changes no field at all, so it needs its own
        # line or it stays invisible: both are receipts for the silent in-place edit that
        # follows, and together they make a run summary enough to answer "what happened to
        # this card?" without opening the state file.
        detail = banner_change_detail(before.get("banners") or {}, data.get("banners") or {},
                                      record.get("prov") or {})
        changed_fields = [f"banners ({detail})" if lbl == "banners" and detail else lbl
                          for lbl in changed_fields]
        for line in newly_locked_lines(before, data, record.get("prov") or {}):
            ctx.report.append(f"🔒 {game.short} {ver}: {line}")
    # The three fields whose absence produced the wrong Genshin 7.1 card -- no air time, the
    # maintenance article as the title link, the Update Details picture as the key art -- all
    # arrive together, from the announcement. Finding them is the repair, and it used to happen
    # in total silence, so there was no way to tell a run that fixed a card from one that did
    # nothing. A card is never posted for it (the version may be settled); this is the receipt.
    pts_now, media_now = data.get("program_ts"), data.get("media_from")
    if pts_now and not before.get("program_ts"):
        # UTC+8 by hand: every one of these games runs on it, and adding a tzinfo
        # import for one summary line is not worth it.
        when = (datetime(1970, 1, 1) + timedelta(seconds=int(pts_now) + 8 * 3600)
                ).strftime("%a %d %b %Y %H:%M")
        ctx.report.append(f"🛰️ {game.short} {ver}: announcement found — programme airs {when} UTC+8"
                          + (f", key art and link from {media_now}" if media_now else ""))
    elif media_now and media_now != before.get("media_from"):
        ctx.report.append(f"🖼️ {game.short} {ver}: key art and title link now come from {media_now}")
    estimated = data.get("estimated") or []
    if estimated and estimated != record.get("estimated_reported"):
        record["estimated_reported"] = estimated
        what = ", ".join(ESTIMATE_LABELS.get(k, k) for k in estimated)
        ctx.report.append(f"🕒 {game.short} {ver}: {what} estimated from "
                          f"{', '.join(data.get('estimate_sources') or ['countdown sites'])} — "
                          "the official notice replaces it automatically")

    # Teach later versions only from a real pair. In particular, the pre-install timestamp this
    # code just derived is in `estimated`, so it can never confirm its own guess on the next run.
    if data.get("preinstall_observed"):
        record.pop("preinstall_offset_h", None)
    if not data.get("preinstall_observed") and data.get("preinstall_ts") and data.get("maint_start_ts") \
            and not {"preinstall_ts", "maint_start_ts"}.intersection(estimated):
        offset_h = (int(data["maint_start_ts"]) - int(data["preinstall_ts"])) / 3600
        if 0 < offset_h <= MAX_LEAD_H:
            record["preinstall_offset_h"] = round(offset_h, 3)
    record["data"] = data
    kinds = {e.kind for e in extracts}
    status = record.get("status")
    webhook = s.webhook("schedule", game.key)
    ping = s.ping("schedule", game.key)
    repost = s.repost == f"{game.key}:{ver}"

    maint_start = data.get("maint_start_ts")
    frozen = bool(maint_start and now > int(maint_start) + CARD_FREEZE_D * 86400)

    settled = program_settled(data, now)
    # A test run RENDERS; it never repairs. Without `not s.test_mode` every version that has
    # already been posted -- which is every version anyone would want to check -- takes the edit
    # path below, so `mode=test` silently PATCHes the live card (unlabelled, because only the
    # repost arm marks it) and stamps "🧪 TEST" onto the production copy in the game's channel,
    # while the one thing the test bench promises -- a card you can look at and then delete --
    # is never posted. Falling through to the creation path gives exactly that: one NEW message,
    # marked TEST, built from this run's freshly fetched data, with the live card untouched.
    if status in ("posted", "live") and not repost and not s.test_mode:
        if record.get("card_retired") or not s.edit_on_update:
            return
        if frozen:
            # A frozen card (CARD_FREEZE_D past maintenance) is no longer edited — deliberate,
            # but invisible: the version simply stops appearing in the summary, so "why has my
            # card stopped updating?" has no answer anywhere. Say it once, keyed on the
            # maintenance date the freeze is measured from.
            if record.get("frozen_noted") != int(maint_start):
                record["frozen_noted"] = int(maint_start)
                ctx.report.append(f"🧊 {game.short} {ver}: card frozen — no more edits "
                                  f"{CARD_FREEZE_D} days past maintenance "
                                  f"(repost with {game.key}:{ver} to publish a new one)")
            return
        payload = schedule_payload(game, data, s, ping)
        h = stable_hash(payload["components"])
        # Before the no-change shortcut, never after it: a mirror secret added *after* this
        # version was posted has to be backfilled, and "the card itself did not change" is
        # exactly the state that version is in. Putting this below the return would mean the
        # copy never appears until the card happens to be edited for some other reason.
        await _sync_mirror(ctx, game, ver, record, data, now, settled=settled)
        if h == record.get("payload_hash"):
            return
        mid = record.get("message_id")
        if not webhook or not mid or record.get("webhook_fp") != webhook_fingerprint(webhook):
            record["payload_hash"] = h
            ctx.report.append(f"{game.short} {ver}: card data changed but the original message can't be edited here")
            return
        # The "Updated …" footer goes on the body an EDIT sends, but never into the hash above:
        # a timestamp that moves every run would look like a change and drive an edit loop.
        res = await ctx.webhook.edit(webhook, mid, schedule_payload(game, data, s, ping, updated_ts=now))
        if res.ok:
            record["payload_hash"] = h
            record["updated_at"] = now
            ctx.report.append(f"✏️ {game.short} {ver}: schedule card updated"
                              + (f" — {', '.join(changed_fields)}" if changed_fields else ""))
        elif res.status == 404 and settled:
            # The version is already out, so it is historical. Discord 10008 only says the id
            # no longer resolves -- the message may have been removed, or it may never have
            # existed on this webhook at all, which is exactly the Genshin 7.1 case: the card
            # people actually had was posted by a different bot before this one was deployed.
            # Either way, publishing is not a repair, it is a brand-new card for a programme
            # that aired a month ago, and it would happen again on every single run. Drop the
            # dead id so nothing retries. A test run never reaches this arm: it does not edit
            # live messages at all (see the test_mode check at the top of the edit path), it
            # renders a new marked card instead. REPOST=<game>:<version> is the single
            # deliberate override that re-creates a settled card. The data is still merged and
            # saved either way.
            record["card_retired"] = now
            record.pop("message_id", None)
            # Name the message: "its card is not re-created" is the whole answer, but not the
            # whole story -- an operator who did not delete it themselves needs to know WHICH
            # message failed to resolve. The record dropped the id above, so retain local `mid`.
            ctx.report.append(
                f"🗂 {game.short} {ver}: already out — its card is not re-created "
                f"(message {mid} no longer resolves — Discord 10008 — and a settled version is "
                f"never posted again; repost with {game.key}:{ver})")
        elif res.status == 404:
            # Discord 10008 means this id no longer resolves. Repeating the PATCH would fail
            # forever, so post the current card once and adopt its new id. This arm is reached
            # only when the version is NOT settled -- a programme still in the news, whose card
            # genuinely belongs in the channel. No other edit
            # failure is reposted: a malformed payload or transient outage must not create spam.
            fresh = schedule_payload(game, data, s, ping)
            if s.test_mode:
                fresh = mark_test(fresh)
            reposted = await ctx.webhook.send(webhook, fresh)
            if reposted.ok:
                record.update({"message_id": reposted.message_id, "posted_at": now,
                               "updated_at": now, "webhook_fp": webhook_fingerprint(webhook),
                               "payload_hash": stable_hash(fresh["components"])})
                ctx.report.append(f"♻️ {game.short} {ver}: schedule card re-created "
                                  f"after edit returned 404 {res.error}")
            else:
                # Keep the dead id and old payload hash: the next run retries the same recovery.
                ctx.errors.append(f"{game.short} {ver}: edit returned 404 {res.error}; repost failed "
                                  f"({reposted.status}) {reposted.error}")
        else:
            ctx.errors.append(f"{game.short} {ver}: edit failed ({res.status}) {res.error}")
        return

    # decide whether this version deserves a NEW post
    pts, fresh_program = data.get("program_ts"), False
    if "program" in kinds and pts:
        fresh_program = int(pts) > now - PROGRAM_FRESH_H * 3600
    # A schedule card announces a Special Program / Special Broadcast. A maintenance notice may
    # FILL one in — that is the whole point of the silent-edit design — but it must never be what
    # opens one, or the card is built from the wrong post and shows the wrong title link, the
    # wrong key art and no air time at all. Genshin 7.1 was created this way on 2026-09-25, two
    # days after its own maintenance, and never recovered. So the version must already be one
    # whose announcement this bot has actually seen.
    fresh_maint = bool(s.post_on_maintenance and "maintenance" in kinds and maint_start
                       and int(maint_start) > now - 6 * 3600
                       and (pts or data.get("program_seen")))
    # A schedule card ANNOUNCES. This bot was deployed after Genshin 7.1 and Wuthering Waves 3.7
    # had already aired their programmes, and a version whose programme is already in the past is
    # not an announcement — it is history, posted long ago by somebody else. Such a version is
    # still TRACKED and its record kept current, and a card this bot genuinely posted still gets
    # its corrections (the edit path returns long before here), but a NEW one must never be opened
    # for it. program_settled() was previously consulted only on the 404 arm, so the creation gate
    # below could not see it; that is how Genshin 7.1 — announced 2026-09-07, aired 09-12, shipped
    # 09-23 — got a brand-new card on 2026-10-08. It also closes the hole that the cached recovery
    # in needs_program_lookup() would otherwise open: supplying a long-past programme's program_ts
    # must never let a six-hour-wide maintenance notice promote it into a fresh post.
    if settled and not repost:
        fresh_program = fresh_maint = False
    if s.test_mode and (pts or maint_start):
        fresh_program = True                  # TEST MODE: show the latest real card, even if older
    if not (fresh_program or fresh_maint or repost):
        if status != "new" and not bootstrapped and "maintenance" in kinds and maint_start \
                and int(maint_start) > now - 6 * 3600 \
                and record.get("notice_only_at") != int(maint_start):
            # A notice arrived and deliberately did NOT open a card. Both reasons are correct
            # behaviour and both look identical from outside -- a run that posts nothing -- so
            # the one place they can be told apart is here. Keyed on the notice's own timestamp:
            # reported once, not every ten minutes for the six hours the notice stays fresh.
            record["notice_only_at"] = int(maint_start)
            if settled:
                ctx.report.append(f"🗂 {game.short} {ver}: notice merged into a version that is "
                                  f"already out — its card is kept current, no new card is opened")
            else:
                ctx.report.append(f"🗂 {game.short} {ver}: maintenance notice recorded — no Special "
                                  f"Program announcement has been seen for this version, so it opens "
                                  f"no card. The times appear on the card the moment one is found")
        if status == "new":
            record["status"] = "tracked"
            if not bootstrapped:
                ctx.report.append(f"🗂 {game.short} {ver}: already out / program long past — recorded, "
                                  f"nothing to announce (repost with {game.key}:{ver} if you want it anyway)")
        return
    if not bootstrapped and not (s.bootstrap_post or s.test_mode) and not repost:
        record["status"] = "seeded"
        ctx.report.append(f"🌱 {game.short} {ver}: seeded silently (first run — set BOOTSTRAP_POST=1 to post)")
        return
    if status == "seeded" and not repost and not s.test_mode:
        return                                    # a test run renders it; nothing is saved
    if not webhook:
        ctx.report.append(f"⚠️ {game.short} {ver}: no schedule webhook — add the secret "
                          f"{s.expected_webhook_names('schedule', game.key)}")
        return
    payload = schedule_payload(game, data, s, ping)
    if s.test_mode:
        payload = mark_test(payload)
    res = await ctx.webhook.send(webhook, payload)
    if res.ok:
        # A retirement is a statement about a message that no longer exists. This run has just
        # published a replacement, so it has to be lifted -- otherwise the guard at the top of
        # the edit path would see card_retired and return, and the brand-new card would never
        # receive another correction for the rest of its life.
        record.pop("card_retired", None)
        record.update({"status": "posted", "message_id": res.message_id, "posted_at": now,
                       "webhook_fp": webhook_fingerprint(webhook),
                       "payload_hash": stable_hash(payload["components"])})
        if s.test_mode:
            ctx.report.append(f"🧪 {game.short} {ver}: TEST card posted as a NEW message — delete it "
                              f"when you are done. The live card and its copy were not touched, and "
                              f"the state file was not written")
        else:
            ctx.report.append(f"📜 {game.short} {ver}: schedule card posted")
        # Same run, same data, so the copy lands together with the original — only the ping is
        # left off. Strictly after the real card succeeded: if the schedule channel rejected
        # the post there is nothing worth copying anywhere.
        await _sync_mirror(ctx, game, ver, record, data, now, repost=repost)
    else:
        ctx.errors.append(f"{game.short} {ver}: post failed ({res.status}) {res.error}")
