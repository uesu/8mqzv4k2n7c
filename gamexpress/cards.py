"""Discord Components V2 card builders — buttons are NESTED INSIDE the card container.

Layout (schedule card), converted 1:1 from the reference embed cards:

  [Container accent=14922399]        <- the whole post; NOTHING sits above it
     ## [Honkai: Star Rail Version 4.6 Special Program](url) <:ananta1:…>  <- title + url + scroll
     <t:…:F> or <t:…:R>  +  ※ maintenance-extended note
     ───────────
     **Version 4.6 Banners (STC)**  re-runs / phases / 4★ (TBA when unknown)
     ───────────
     **Maintenance Details (STC)**  ✦ Pre-Install / Start / End (+ compensation)
     [Media Gallery]  announcement image                                   <- embed image
     ───────────
     [Action Row]  Youtube · Twitch · Source (+ EXTRA_BUTTONS)             <- buttons INSIDE
     -# STC — Subject to Change • TBA — To be Announced <@&ROLE>          <- mention lives HERE

Hard limits enforced by validate_payload(): 40 components total (nested
included), 4000 characters across all Text Displays, 5 buttons per row,
10 media items per gallery, no `content`/`embeds` with IS_COMPONENTS_V2.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from .config import Game, Ping, Settings
from .textutil import strip_invisible, truncate
from .timeparse import discord_ts

log = logging.getLogger("gamexpress.cards")

IS_COMPONENTS_V2 = 1 << 15
MAX_COMPONENTS = 40
MAX_TEXT_TOTAL = 4000
TBA = "TBA"
LEGEND = "STC — Subject to Change • TBA — To be Announced"


# --------------------------------------------------------------------------- primitives
def text(content: str) -> dict:
    # Last chokepoint before Discord. Scraped text is already cleaned at the source, but a
    # field can also arrive through an override or a sample, and an invisible character (bidi
    # override, zero-width space) on a card is never intentional - it only ever makes a card
    # display something other than what it says.
    return {"type": 10, "content": strip_invisible(content)}


def sep(divider: bool = True, spacing: int = 1) -> dict:
    return {"type": 14, "divider": divider, "spacing": spacing}


def gallery(urls: list[str]) -> dict:
    safe = [u for u in (safe_url(x) for x in urls) if u]
    return {"type": 12, "items": [{"media": {"url": u}} for u in safe[:10]]}


def thumbnail(url: str) -> dict:
    return {"type": 11, "media": {"url": safe_url(url) or ""}}


def section(texts: list[str], accessory: dict) -> dict:
    return {"type": 9, "components": [text(t) for t in texts[:3]], "accessory": accessory}


def link_button(label: str, url: str, emoji: dict | None = None) -> dict | None:
    """None when the URL cannot be trusted: the caller drops that one button and the rest of the
    card still posts. Keeping a broken button would fail validate_payload() and lose the whole
    announcement over a single bad field."""
    safe = safe_url(url)
    if not safe or len(safe) > BUTTON_URL_MAX:
        log.warning("dropping button %r - unusable url %r", label, (url or "")[:120])
        return None
    b: dict[str, Any] = {"type": 2, "style": 5, "label": truncate(label, 80), "url": safe}
    if emoji:
        b["emoji"] = emoji
    return b


def buttons_of(*candidates: dict | None) -> list[dict]:
    """Keep the buttons that survived link_button()."""
    return [b for b in candidates if b]


def emoji_str(e: dict | None) -> str:
    """An emoji as Discord TEXT syntax — buttons take the dict, text components take this:
    '<:name:id>' (or '<a:name:id>' animated), the unicode character itself, or '' when off."""
    if not e:
        return ""
    if e.get("id"):
        return f"<a:{e['name']}:{e['id']}>" if e.get("animated") else f"<:{e['name']}:{e['id']}>"
    return e.get("name") or ""


def action_row(buttons: list[dict]) -> dict:
    return {"type": 1, "components": [b for b in buttons if b][:5]}


def container(children: list[dict], color: int | None = None) -> dict:
    return {
        "type": 17,
        "accent_color": None if color is None else (int(color) & 0xFFFFFF),
        "components": children,
    }


def _md_link_text(s: str) -> str:
    """Text that is safe as a markdown link label: brackets neutralised and all
    whitespace runs (newlines included) collapsed to one space — a label that
    spans lines does not render as a link (HoYoLAB 47327567 carried a `\n`
    inside its subject and the news header showed the raw `[…](…)`)."""
    return re.sub(r"\s+", " ", s.replace("[", "(").replace("]", ")")).strip()


SAFE_URL_MAX = 1024
BUTTON_URL_MAX = 512


def safe_url(url: str | None) -> str | None:
    """A URL that is safe to put on a card, or None if it cannot be trusted.

    Most URLs on a card are scraped from somebody else's server - community nitter and Redlib
    mirrors, rich-embed proxies, wikis, code APIs - so any of them can turn hostile the day a
    mirror changes hands. Two things go wrong if the string is used as-is:

      * a non-http scheme ("javascript:", "data:") in a link button makes Discord reject the
        whole message, so one poisoned field silently kills a real announcement;
      * a ")" inside a markdown link closes it early: [title](https://ok/x) [FREE CODES](evil)
        renders as an extra clickable link nobody here wrote - a phishing line inside a card
        readers trust because it came from this bot.

    So: http(s) only, no whitespace or control characters, bounded length, and parentheses are
    percent-encoded (servers decode them back; markdown stops seeing them).
    """
    u = (url or "").strip()
    if not u.lower().startswith(("http://", "https://")) or len(u) > SAFE_URL_MAX:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in u):
        return None
    return u.replace("(", "%28").replace(")", "%29")


def _youtube_watch_url(url: str) -> str | None:
    """Canonicalize a verified YouTube video URL without guessing from another host or article."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https") or parsed.username or parsed.password:
            return None
        host = (parsed.hostname or "").lower()
        path = parsed.path.rstrip("/") or "/"
        parts = path.strip("/").split("/")
        query = parse_qs(parsed.query)
        candidate = None
        if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
                    "youtube-nocookie.com", "www.youtube-nocookie.com"):
            if path == "/watch":
                values = query.get("v", [])
                candidate = values[0] if len(values) == 1 else None
            elif len(parts) == 2 and parts[0] in ("embed", "shorts", "live", "v"):
                candidate = parts[1]
        elif host in ("youtu.be", "www.youtu.be") and len(parts) == 1:
            candidate = parts[0]
        if candidate and re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate):
            result = f"https://www.youtube.com/watch?v={candidate}"
            # Preserve an unambiguous, numeric start offset from a watch or embedded player.
            starts = query.get("t") or query.get("start") or []
            if len(starts) == 1 and re.fullmatch(r"\d{1,9}s?", starts[0]):
                result += f"&t={starts[0]}"
            return result
    except ValueError:
        pass
    return None


def _is_x_url(url: str) -> bool:
    """An x.com / twitter.com link — the announcement tweet itself, which the card already links
    to in its title, so it never needs its own button."""
    return bool(re.match(r"https?://(?:www\.|mobile\.)?(?:x|twitter|fxtwitter|vxtwitter|fixupx)\.com/",
                         url or "", re.I))


_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")


def _clean_banner_name(s: str) -> str:
    s = _WIKILINK_RE.sub(lambda m: (m.group(2) or m.group(1)).strip(), str(s or ""))
    s = s.replace("[[", "").replace("]]", "").replace("&amp;", "&")
    return re.sub(r"\s{2,}", " ", s).strip()


def names(values: list[str] | None, disp: dict[str, str] | None = None) -> str:
    vals = [_clean_banner_name(v) for v in (values or []) if v and _clean_banner_name(v)]
    if disp and vals:
        clean_disp = {_clean_banner_name(k): _clean_banner_name(v) for k, v in disp.items()}
        vals = [clean_disp.get(v, disp.get(v, v)) for v in vals]     # the wiki's full display name, when it has one
        vals = [_clean_banner_name(v) for v in vals if _clean_banner_name(v)]
    return ", ".join(vals) if vals else TBA


# --------------------------------------------------------------------------- validation
def count_components(components: list[dict]) -> int:
    total = 0
    for c in components or []:
        total += 1
        total += count_components(c.get("components", []))
        if isinstance(c.get("accessory"), dict):
            total += 1
    return total


def text_length(components: list[dict]) -> int:
    total = 0
    for c in components or []:
        if c.get("type") == 10:
            total += len(c.get("content", ""))
        total += text_length(c.get("components", []))
    return total


def validate_payload(payload: dict) -> list[str]:
    """Return a list of problems (empty = safe to send)."""
    problems: list[str] = []
    comps = payload.get("components") or []
    if not payload.get("flags", 0) & IS_COMPONENTS_V2:
        problems.append("missing IS_COMPONENTS_V2 flag")
    if payload.get("content") or payload.get("embeds"):
        problems.append("content/embeds are not allowed with Components V2")
    n = count_components(comps)
    if n > MAX_COMPONENTS:
        problems.append(f"{n} components > {MAX_COMPONENTS}")
    t = text_length(comps)
    if t > MAX_TEXT_TOTAL:
        problems.append(f"{t} text chars > {MAX_TEXT_TOTAL}")

    def walk(cs: list[dict], parent: int | None) -> None:
        for c in cs:
            ty = c.get("type")
            if ty == 2 and parent not in (1, 9):
                problems.append("button outside an action row")
            if ty == 1 and not 1 <= len(c.get("components", [])) <= 5:
                problems.append("action row needs 1-5 buttons")
            if ty == 2 and c.get("style") == 5 and (
                not str(c.get("url", "")).startswith(("http://", "https://"))
                or len(str(c.get("url", ""))) > BUTTON_URL_MAX
            ):
                problems.append(f"link button without a valid url: {c.get('label')}")
            if ty == 10 and not c.get("content"):
                problems.append("empty text display")
            if ty == 12 and not 1 <= len(c.get("items", [])) <= 10:
                problems.append("media gallery needs 1-10 items")
            if isinstance(c.get("accessory"), dict):
                walk([c["accessory"]], ty)
            walk(c.get("components", []), ty)
    walk(comps, None)
    return problems


def _payload(card: dict, ping: Ping) -> dict:
    """One card, nothing above it. The mention lives INSIDE the container (on the legend line
    of a schedule card, on the '… new code(s) • detected …' line of a codes card) so the post
    reads as a single block instead of a bare @role floating above a card."""
    return {"flags": IS_COMPONENTS_V2, "components": [card], "allowed_mentions": ping.allowed_mentions}


def _with_ping(line: str, ping: Ping) -> str:
    """Append the mention to a small-text line. Empty Ping -> line is returned untouched, so a
    no-ping card never renders a stray space or a dead blue pill."""
    return f"{line} {ping.text}" if ping else line


def _std_buttons(game: Game, settings: Settings, extra: list[dict] | None = None) -> list[dict]:
    buttons: list[dict] = []
    if game.youtube:
        buttons += buttons_of(link_button("Youtube", game.youtube, settings.emoji.get("youtube")))
    if game.twitch:
        buttons += buttons_of(link_button("Twitch", game.twitch, settings.emoji.get("twitch")))
    buttons.extend(b for b in (extra or []) if b)
    for b in settings.extra_buttons:
        buttons += buttons_of(link_button(b["label"], b["url"], _emoji_of(b.get("emoji"))))
    return buttons[:5]


ESTIMATE_LABELS = {
    "program_ts": "program time",
    "preinstall_ts": "pre-install",
    "maint_start_ts": "maintenance start",
    "maint_end_ts": "maintenance end",
}


def _emoji_of(value) -> dict | None:
    from .config import parse_emoji
    if isinstance(value, dict):
        return value
    return parse_emoji(value) if value else None


# --------------------------------------------------------------------------- schedule card
def _display_version(game: Game, version: str) -> str:
    if game.key == "silverpalace" and version == "launch:official-preview":
        return game.reviewed_display_versions.get(version, "Official Launch")
    if game.key == "endfield" and version.startswith("name:"):
        name = version[5:]
        return game.reviewed_display_versions.get(name, name)
    if game.key in ("endfield", "hna", "ananta") and version.startswith("program:"):
        return "Upcoming"
    return version


def _schedule_display_version(game: Game, data: dict) -> str:
    version = str(data.get("version") or TBA)
    if game.key == "endfield" and version.startswith("program:") and data.get("endfield_bound_name"):
        return _display_version(game, "name:" + str(data["endfield_bound_name"]))
    return _display_version(game, version)


def program_title(game: Game, d: dict) -> str:
    if game.key == "silverpalace" and d.get("version") == "launch:official-preview":
        if d["version"] in game.reviewed_display_versions:
            name = f" — {d['version_name']}" if d.get("version_name") else ""
            return f"{game.name} Version {_display_version(game, d['version'])}{name} | Official Launch Special Preview"
        return f"{game.name} Official Launch Special Preview"
    # A new-game maintenance/update notice is not itself a livestream. In a
    # backfill or a record missing an announcement, do not label its link as a
    # Special Program just because it carries an update window.
    if (game.key in ("nte", "endfield") and not d.get("program_ts")
            and any(d.get(k) for k in ("maint_start_ts", "preinstall_ts", "preinstall_available"))):
        return f"{game.name} Version {_schedule_display_version(game, d)} Update"
    program = d.get("program_name") or game.program_label
    if game.key in ("hna", "ananta") and str(d.get("version") or "").startswith("program:"):
        return f"{game.name} {program}"
    return game.card.title.format(game=game.name, version=_schedule_display_version(game, d), program=program,
                                  version_name=d.get("version_name") or "").strip()


def banners_block(game: Game, d: dict) -> str:
    b = d.get("banners") or {}
    # The wiki's display names: the official notice writes 'Phoenix', the wiki 'Phoenix
    # Reffaella', and the card shows the full form. Render-time only — the stored names,
    # their provenance and their locks are exactly as each source wrote them (schedule's
    # _display_map built this dict), so a wiki correction simply re-renders the card.
    disp = d.get("banners_display") or {}
    v = _schedule_display_version(game, d)
    heading = f"Version {v} Banners (STC)"
    heading = f"**[{heading}]({game.card.banners_url})**" if game.card.banners_url else f"**{heading}**"
    lines = [heading]
    notes: list[str] = []
    availability = d.get("banners_availability") or {}
    # Validate against current roster at render time: stale metadata cannot introduce
    # characters after an official correction or human override. Stored phase locks stay intact.
    whole = availability.get("whole_version") or []
    shown_phase1 = {names([n], disp).casefold() for n in (b.get("phase1") or [])}
    if any(names([n], disp).casefold() not in shown_phase1 for n in whole):
        whole = []  # a stale partial match cannot carry an old four-star pool forward
    whole_four = availability.get("whole_version_4") or []
    shown_four = {names([n], disp).casefold() for n in (b.get("phase1_4") or [])}
    if any(names([n], disp).casefold() not in shown_four for n in whole_four):
        whole_four = []  # phase-I official/override four-stars outrank wiki duration metadata
    if whole:
        notes.append(f"※ Throughout Version {v}: {names(whole, disp)}")
        if whole_four:
            notes.append(f"- {game.card.four_star_label} (whole-version banners): "
                         f"{names(whole_four, disp)}")
    # The early tier: the wiki knows WHO debuts in this version but no phase split exists yet
    # (the livestream has not aired). The line disappears by itself the moment real phase data
    # lands, because `confirmed` is not part of the banner key set.
    if b.get("confirmed") and not b.get("phase1"):
        notes.append(f"※ Confirmed: {names(b.get('confirmed'), disp)}")
    # The 4★ summary is the pre-notice signal (the wiki knows the full roster before any phase
    # notice exists, and often names phase 2's 4★s early); once BOTH per-phase lists are in,
    # the summary is just their union — noise — and hides on the same silent edit that filled
    # the second phase. Symmetric with the `※ Confirmed:` rule above. It also stays hidden
    # while it has nothing to say: an empty roster would render `※ 4 Star Characters: TBA`
    # one line above two per-phase `TBA`s (WW 3.8, 2026-11-06), and a roster the per-phase
    # lines already spell out in full repeats them — the summary only appears while it names
    # at least one 4★ no phase line shows yet.
    if game.card.four_star_summary and not (b.get("phase1_4") and b.get("phase2_4")):
        shown = {names([n], disp) for k in ("phase1_4", "phase2_4") for n in (b.get(k) or [])}
        roster = [names([n], disp) for n in (b.get("four_star") or [])]
        if any(n != TBA and n not in shown for n in roster):
            notes.append(f"※ 4 Star Characters: {names(b.get('four_star'), disp)}")
    # The banners outside the phases — WuWa's Reverb Convene ('Starpath Reverbs II': Camellya,
    # Roccia, Phoebe, Brant), Genshin's Chronicled Wish, HSR's Collaboration warps — one line
    # each under the label the sources agreed on (gachawiki.SPECIAL_KIND / schedule.SPECIAL_NOTICE).
    # Read as a phase, 3.8's Reverb Convene was the card's whole "Second Half" (2026-11-07).
    special = b.get("special") or {}
    # State serializes object keys alphabetically. Preserve the order supplied by
    # sources in a list so a restart cannot reorder lines and trigger a spurious
    # edit; old records without that list use a deterministic fallback.
    order = b.get("special_order") if isinstance(b.get("special_order"), list) else []
    labels = list(dict.fromkeys(label for label in order if isinstance(label, str) and label in special))
    labels.extend(sorted(label for label in special if label not in labels))
    for label in labels:
        who = special[label]
        if who:
            notes.append(f"※ {label}: {names(who, disp)}")
    if notes:
        lines += ["", *notes]
    if game.key == "endfield":
        # Event rewards are not banner rate-ups or a Chartered phase roster.
        rewards = d.get("endfield_event_rewards")
        if isinstance(rewards, dict):
            for rarity in ("5", "4"):
                roster = rewards.get(rarity)
                debuts = (d.get("endfield_new_operators") or {}).get(rarity) or []
                if isinstance(roster, list):
                    roster = [n for n in roster if n not in debuts]
                    if roster:
                        lines += ["", f"※ {rarity}★ event reward operators: {names(roster, disp)}"]
        # The version's debut operators, straight from the publisher's
        # `■ New Operators` section (1.7: "6★ operator [Kay], 5★ operator
        # [Mimino]"). The 6★ rate-up already renders in the Chartered phase
        # line; a debut 5★ is Endfield's four-equivalent and has no phase line,
        # so it renders here — only from the publisher's explicit list.
        debuts = d.get("endfield_new_operators")
        if isinstance(debuts, dict):
            parts = []
            for rarity in ("6", "5"):
                roster = debuts.get(rarity)
                if isinstance(roster, list) and roster:
                    rewarded = rewards.get(rarity, []) if isinstance(rewards, dict) else []
                    shown = [names([n], disp) + (" (Event Reward)" if n in rewarded else "") for n in roster]
                    parts.append(f"{rarity}★ {', '.join(shown)}")
            if parts:
                lines += ["", f"※ New Operators: {' · '.join(parts)}"]
        # Chartered and RE-Factor have distinct schedules; the numbered lines
        # describe only the Chartered notices, while RE-Factor is listed above.
        if d.get("endfield_chartered_count") == 1 and b.get("phase1") and not b.get("phase2"):
            lines += ["", f"✦ Chartered Headhunting: {names(b.get('phase1'), disp)}"]
        else:
            lines += ["", f"✦ First Chartered Headhunting: {names(b.get('phase1'), disp)}",
                      f"✦ Second Chartered Headhunting: {names(b.get('phase2'), disp)}"]
    else:
        four = game.card.four_star_label
        # Presentation only: phases need not be equal halves. Keep these labels
        # stable whether or not a whole-version availability overlay is known.
        first, second = "Phase I", "Phase II"
        p2, p2_four = b.get("phase2"), b.get("phase2_4")
        if whole:
            p2 = list(dict.fromkeys(whole + (p2 or [])))
            # Never turn an unknown phase-II pool into a complete roster using
            # only the whole-version banner's four-stars.
            if p2_four:
                p2_four = list(dict.fromkeys(whole_four + p2_four))
        second_names = names(p2, disp)
        if whole and not b.get("phase2"):
            second_names += f"; additional banners: {TBA}"
        lines += ["", f"✦ {first}: {names(b.get('phase1'), disp)}",
                  f"- {four}: {names(b.get('phase1_4'), disp)}", "",
                  f"✦ {second}: {second_names}",
                  f"- {four}: {names(p2_four, disp)}"]
    return "\n".join(lines)


def maintenance_block(game: Game, d: dict) -> str:
    lines = [f"**{game.card.maintenance_heading}**", ""]
    pre, start, end = d.get("preinstall_ts"), d.get("maint_start_ts"), d.get("maint_end_ts")
    held = ((game.key == "nte" and bool(d.get("nte_timing_hold_day"))) or
            (game.key == "endfield" and bool(d.get("endfield_regional_hold_ts"))))
    if held:
        pre = start = end = None
    # NTE has no per-version pre-install stage: the complete official listing scan
    # (first version to latest) found pre-download notices only for the closed tests and
    # the launch, never for a version patch. Operator-directed maintenance-only: render
    # the line only from real data for other games, and never for NTE.
    if pre and game.key != "nte":
        pre_display = discord_ts(pre, 'F')
    elif not held and game.key == "endfield" and d.get("preinstall_available"):
        # The availability announcement's own instant is exact and real; it is
        # rendered as the announcement time. It is never the opening time: the
        # publisher publishes no exact pre-install start clock.
        announced = d.get("preinstall_announced_ts")
        pre_display = (f"{discord_ts(announced, 'F')} (announced)" if type(announced) is int and announced > 0
                       else "Availability announced; start time unconfirmed")
    else:
        pre_display = None
    if game.card.maintenance_style == "range":
        if pre_display:
            lines.append(f"✦ Pre-Install: {pre_display}")
        if start and end:
            lines.append(f"✦ Maintenance: {discord_ts(start, 'f')} to {discord_ts(end, 't')}")
        elif start:
            lines.append(f"✦ Maintenance: {discord_ts(start, 'f')} to {TBA}")
        else:
            lines.append(f"✦ Maintenance: {TBA}")
    else:
        if pre_display:
            lines.append(f"✦ Pre-Install: {pre_display}")
        if game.key == "nte":
            # The two-window cycle, each line speaking only from real data: a
            # window renders when the publisher's notice supplied it, TBA while
            # it has not. The launch window keeps its own line so a later
            # mid-patch notice never rewrites the version's launch history.
            p2s, p2e = d.get("maint_phase2_start_ts"), d.get("maint_phase2_end_ts")
            first = (f"{discord_ts(start, 'f')} to {discord_ts(end, 't')}" if end
                     else f"{discord_ts(start, 'f')} to {TBA}") if start else TBA
            second = (f"{discord_ts(p2s, 'f')} to {discord_ts(p2e, 't')}" if p2e
                      else f"{discord_ts(p2s, 'f')} to {TBA}") if p2s else TBA
            lines += [f"✦ Maintenance Phase 1: {first}", f"✦ Maintenance Phase 2: {second}"]
        elif start:
            # End may legitimately still be unknown; keep the honest single TBA.
            lines += [f"✦ Start: {discord_ts(start, 'F')}", f"✦ End: {discord_ts(end, 'F')}"]
        else:
            # Nothing is known yet: one honest placeholder, never two dead rows
            # (`Start: TBA` + `End: TBA`) on a card waiting for its notice.
            lines.append(f"✦ Maintenance: {TBA}")
    if held:
        reason = "conflicting same-day official notices" if game.key == "nte" else "regional windows disagree or are incomplete"
        lines.append(f"-# Timing held: {reason}")
    if d.get("wiki_release_date") and not d.get("release_date") and not d.get("release_date_conflict") and not start and not end:
        lines.append(f"-# Release date (wiki): {d['wiki_release_date']}; exact update times TBA")
    if d.get("compensation"):
        lines.append(f"✦ Compensation: {d['compensation']}")
    return "\n".join(lines)


def schedule_payload(game: Game, d: dict, settings: Settings, ping: Ping,
                     updated_ts: int | None = None) -> dict:
    title = _md_link_text(program_title(game, d))
    url = safe_url(d.get("title_url") or d.get("source_url"))
    # The scroll on the headline, every game: the title emoji (EMOJI_TITLE), bare when "none".
    tail = f" {emoji_str(settings.emoji.get('title'))}".rstrip()
    head = f"## [{title}]({url}){tail}" if url else f"## {title}{tail}"
    pts = d.get("program_ts")
    if pts:
        ts_line = f"{discord_ts(pts, 'F')} or {discord_ts(pts, 'R')}"
    elif d.get("maint_start_ts") or d.get("preinstall_ts"):
        ts_line = ""      # the program aired before the update notice — never show a misleading "TBA"
    else:
        ts_line = f"{d.get('program_name') or game.program_label}: {TBA}"
    top = f"{head}\n{ts_line}" if ts_line else head
    maint = maintenance_block(game, d)
    banners = banners_block(game, d)

    children: list[dict] = []
    if game.card.maintenance_first:          # WW order: timestamps → maintenance + note → banners
        children.append(text(top))
        children += [sep(), text(f"{maint}\n\n{game.card.note}" if game.card.note else maint)]
        if game.card.show_banners:
            children += [sep(), text(banners)]
    else:                                     # GI / HSR / ZZZ order
        first = top + (f"\n\n{game.card.note}" if game.card.note else "")
        children.append(text(first))
        if game.card.show_banners:
            children += [sep(), text(banners)]
        children += [sep(), text(maint)]
    images = [u for u in (d.get("images") or ([d["image"]] if d.get("image") else [])) if u][:4]
    if images:
        children.append(gallery(images))
    children.append(sep())

    extra: list[dict] = []
    src = d.get("source_url")
    # No "x" button. The announcement tweet is already the card's title link whenever the version
    # has no single YouTube video (GI/ZZZ), and when it does (HSR/WW) the title points there — so
    # a third button labelled "x" only ever duplicated something already on the card.
    third_emoji = settings.emoji.get("source")
    if src and src != url and not _is_x_url(src):
        extra += buttons_of(link_button(d.get("source_label") or "Source", src, third_emoji))
    elif d.get("youtube_video") and d.get("youtube_video") != url:
        extra += buttons_of(link_button("Watch", d["youtube_video"], third_emoji))
    buttons = _std_buttons(game, settings, extra)
    if buttons:
        children.append(action_row(buttons))

    foot: list[str] = []
    if settings.show_legend:
        foot.append(LEGEND)
    if updated_ts:
        foot.append(f"Updated {discord_ts(updated_ts, 'R')}")
    # The mention rides on the FIRST footer line (normally the legend). If every footer is
    # switched off it gets a line of its own — the ping must never be silently dropped.
    if ping:
        if foot:
            foot[0] = _with_ping(foot[0], ping)
        else:
            foot.append(ping.text)
    for part in foot:                      # one small-text line each, not one run-on line
        children.append(text("-# " + part))
    return _payload(container(children, game.color), ping)


# --------------------------------------------------------------------------- codes card
CODES_PER_CARD = 10
# The quiet line under the community headline in the card's footer Section.
CODES_FOOTER_NOTE = "-# Delivering news and official updates"


def codes_thumbnail(game: Game, settings: Settings) -> str:
    """Artwork beside the codes headline: a per-game `codes.thumbnail` wins, then CODES_THUMBNAIL,
    then the game's own icon (which is what every card used before the 2026-11-22 design)."""
    for url in (str(game.codes.get("thumbnail") or "").strip(), settings.codes_thumbnail,
                game.icon or ""):
        if safe_url(url):
            return url
    return ""


def codes_media(game: Game, settings: Settings) -> str:
    """The full-width picture under the codes: a per-game `codes.media` wins over CODES_MEDIA.
    Unlike the headline artwork there is no fallback — a card without one simply has no gallery."""
    for url in (str(game.codes.get("media") or "").strip(), settings.codes_media):
        if safe_url(url):
            return url
    return ""


def pretty_rewards(raw: str | list | None) -> str:
    """'Primogem*60;Mora*20,000' -> 'Primogem ×60 • Mora ×20,000'"""
    if not raw:
        return ""
    if isinstance(raw, list):
        return " • ".join(str(x).strip() for x in raw if str(x).strip())
    parts = [p.strip() for p in str(raw).replace("\n", ";").split(";") if p.strip()]
    out = []
    for p in parts:
        if "*" in p:
            name, _, qty = p.rpartition("*")
            out.append(f"{name.strip()} ×{qty.strip()}")
        else:
            out.append(p)
    return " • ".join(out)


def codes_card(game: Game, chunk: list[dict], settings: Settings, ping: Ping, detected_ts: int,
               part: tuple[int, int] = (1, 1)) -> dict:
    """ONE code message. A code dict may carry "expired": True — it is then shown struck
    through, without a Redeem button (used when a posted card is edited after the code dies)."""
    n = len(chunk)
    dead = sum(1 for c in chunk if c.get("expired"))
    plural = "s" if n != 1 else ""
    gift = emoji_str(settings.emoji.get("redeem"))
    head = f"## {gift} {game.name} Redemption Code{plural}" if gift else f"## {game.name} Redemption Code{plural}"
    if dead and dead == n:
        sub = f"-# {'all ' if n > 1 else ''}{n} code{plural} in this post expired • posted {discord_ts(detected_ts, 'R')}"
    elif dead:
        sub = f"-# {n} codes • {dead} expired • detected {discord_ts(detected_ts, 'R')}"
    else:
        sub = f"-# {n} new code{plural} • detected {discord_ts(detected_ts, 'R')}"
    if part[1] > 1:
        sub += f" • part {part[0]}/{part[1]}"
    # Only the first part of a split drop mentions anyone: one notification per batch of codes.
    if part[0] == 1:
        sub = _with_ping(sub, ping)
    children: list[dict] = []
    art = codes_thumbnail(game, settings)
    if art:
        children.append(section([f"{head}\n{sub}"], thumbnail(art)))
    else:
        children.append(text(f"{head}\n{sub}"))
    children.append(sep())
    # One Section per code: the code on its own line, its rewards as a quiet sub-line, and — when
    # the game has web redemption — that code's Redeem link as the Section accessory, so the
    # button sits on the code's row instead of in a row of buttons underneath (2026-11-22 design).
    if chunk:
        for c in chunk:
            rw = pretty_rewards(c.get("rewards"))
            body = f"✦ ~~{c['code']}~~ · expired" if c.get("expired") else f"✦ {c['code']}"
            if game.key == "endfield" and c["code"] == "ENDFIELD4PC":
                body += " · PC only"
            if rw:
                body += f"\n-# {truncate(rw, 180)}"
            if "valid_until" in c and not c.get("expired"):
                until = c["valid_until"]
                expiry = discord_ts(until, "f") if type(until) is int and until > 0 else "TBA"
                body += f"\n-# Expiry: {expiry}"
            btn = None
            if not c.get("expired") and game.redeem_url:
                btn = link_button("Redeem", game.redeem_url.format(code=quote(c["code"])),
                                  settings.emoji.get("redeem_button"))
            children.append(section([body], btn) if btn else text(body))
    else:                                   # never posted in practice, but a card must stay valid
        children.append(text("No codes."))
    # The design's full-width picture sits between the codes and the hint, where the cards that
    # have no picture keep their divider. A gallery needs 1-10 items, so it is only ever added
    # with a URL that survived safe_url().
    picture = codes_media(game, settings)
    children.append(gallery([picture]) if picture else sep())
    live = [c for c in chunk if not c.get("expired")]
    # Hint and source share one quiet block under the codes (they were two separate blocks).
    hint = game.codes.get("redeem_hint")
    srcs = sorted({s for c in chunk for s in c.get("sources", [])})
    foot = "-# Source: " + (", ".join(SOURCE_LABELS.get(s, s) for s in srcs) if srcs else "—")
    foot += " • Codes expire — redeem soon" if live else " • Expired codes are kept for reference"
    children.append(text(f"※ {hint}\n{foot}" if (hint and live) else foot))
    # Footer: the community invite (+ EXTRA_BUTTONS) as one Section with its link button as the
    # accessory, instead of a row of buttons. No Redeem Page / Youtube / Twitch here — those
    # belong to the livestream (special program / special broadcast) card, not to a codes card.
    community = buttons_of(*(link_button(b["label"], b["url"], _emoji_of(b.get("emoji")))
                             for b in (settings.community_buttons + settings.extra_buttons)))[:5]
    if community:
        children.append(sep())
        first, rest = community[0], community[1:]
        children.append(section([f"**{truncate(first['label'], 60)}**\n{CODES_FOOTER_NOTE}"], first))
        if rest:
            children.append(action_row(rest))
    # Discord allows 40 components per message (accessories and nestlings included). A full
    # 10-code card with a footer is right at that line, so the purely decorative dividers go
    # first — losing a hairline is better than Discord rejecting the whole post.
    while count_components([container(children, game.color)]) > MAX_COMPONENTS:
        dividers = [i for i, c in enumerate(children) if c.get("type") == 14]
        if not dividers:
            break
        children.pop(dividers[-1])
    return _payload(container(children, game.color), ping if part[0] == 1 else Ping())


def codes_chunk_size(game: Game, settings: Settings) -> int:
    """How many codes one card can hold: CODES_PER_CARD, or fewer when a very wide footer (the
    community buttons plus EXTRA_BUTTONS) would push the card over Discord's 40-component cap.
    A card is built as a probe, so the answer always matches what codes_card really renders."""
    for n in range(CODES_PER_CARD, 0, -1):
        probe = [{"code": "PROBECODE000", "sources": ["ennead"]} for _ in range(n)]
        card = codes_card(game, probe, settings, Ping(), 0)
        if count_components(card["components"]) <= MAX_COMPONENTS:
            return n
    return 1


def codes_payloads(game: Game, codes: list[dict], settings: Settings, ping: Ping,
                   now_ts: int) -> list[dict]:
    """One card per ≤10 codes, with a configured Redeem link per active code.

    Only URL templates containing {code} prefill it; literal landing URLs do not.
    Only the first card of a batch pings.
    """
    size = codes_chunk_size(game, settings)
    chunks = [codes[i:i + size] for i in range(0, len(codes), size)] or [[]]
    return [codes_card(game, chunk, settings, ping, now_ts, (idx + 1, len(chunks)))
            for idx, chunk in enumerate(chunks)]


SOURCE_LABELS = {
    "hoyolab": "HoYoLAB (official)",
    "x": "Official X",
    "kuro": "Kuro official news",
    "nte_official": "NTE official news",
    "endfield_official": "Endfield official news",
    "silverpalace_official": "Silver Palace official news",
    "reddit_official": "Official Reddit",
    "reddit": "Reddit",
    "seria": "hoyo-codes.seria.moe (verified)",
    "humbao": "hoyoverse-codes (verified)",
    "ogc": "Open Gacha Codes",
    "gachafeed": "Gachafeed",
    "ntebuild": "NTE Build",
    "prydwen": "Prydwen",
    "ennead": "api.ennead.cc",
    "fandom": "Fandom wiki",
    "wiki.gg": "Wuthering Waves Wiki (wiki.gg)",
    "codehub": "PromoGacha",
    "wuthering.gg": "wuthering.gg",
    "manual": "manual",
}

TEST_NOTE = "🧪 TEST CARD — sample / test data, not a real announcement"


def mark_test(payload: dict, note: str = TEST_NOTE) -> dict:
    """Label a card as a test: a '🧪 TEST CARD …' line inserted at the very top of the card.
    Used by the monitor's test bench so nobody mistakes a test post for real news or real codes.
    Idempotent — marking an already-marked card does not stack a second banner."""
    import copy
    p = copy.deepcopy(payload)
    for c in p.get("components") or []:
        if c.get("type") == 17:
            kids = c.setdefault("components", [])
            if not (kids and str(kids[0].get("content", "")).startswith("-# 🧪")):
                kids.insert(0, text(f"-# {note}"))
            break
    return p


# Full-content news: each part independently satisfies existing Components V2 limits.
NEWS_DONATE = "https://ko-fi.com/jieunlatte"
NEWS_COMMUNITY = "https://discord.gg/HyrVP9wRXu"
# One-line supporter note under the news buttons. Discord's `-#` renders it as small text, so
# it reads as a footnote to the card instead of competing with the article.
NEWS_SUPPORT_NOTE = ("-# It takes time, tools, hosting and ongoing maintenance to keep the news "
                     "working. If it helps you stay updated, consider supporting so it can keep "
                     "improving <a:starwardlove:1570666942233055312>")
NEWS_EXPAND_MAX_PAGES = 12
# Default policy: whole-article smart fitting across at most this many messages
# (~4,000 text chars each) instead of truncating a long article to one excerpt.
NEWS_DEFAULT_MAX_PAGES = 4
NEWS_EXPAND_MAX_CHARS = 120000
NEWS_EXPAND_MAX_MEDIA = 120


def news_controls(buttons: dict) -> list[dict]:
    """Divider + link buttons + the supporter note, or [] when no button survived.

    Every news payload ends with exactly these three components, so the note is part of the same
    container as the buttons (never a separate message) and is budgeted with them.
    """
    if not buttons.get("components"):
        return []
    return [sep(), buttons, text(NEWS_SUPPORT_NOTE)]

MAINT_HEADING_EMOJIS = "<a:starwardlove:1483082509439733893><a:starwardspark3:1483083423290490891>"
MAINT_GEAR_EMOJI = "<a:gearfinal:1483076702551805983>"
CITLALI_FOOTER_TEXT = "<a:starwardsleepywink:1483078175436050432> **Citlali News**\n-# Delivering news and official updates"
CITLALI_FOOTER_EMOJI = {"id": "1483074533073223843", "name": "starwardyayy", "animated": True}


def maintenance_payload(
    game: Game,
    version: str,
    kind: str,
    *,
    start_ts: int,
    end_ts: int | None = None,
    ping: Ping | None = None,
    live_ping: Ping | None = None,
    media_url: str | None = None,
    additional_media_url: str | None = None,
    kv_media_urls: list[str] | None = None,
    estimated: bool = False,
    estimate_source: str = "",
    observed: bool = False,
    media_inferred: bool = False,
    scheduled_end: bool = False,
    observed_source: str = "",
    unversioned: bool = False,
    version_inferred: bool = False,
    media_version_level: bool = False,
    event_phase: int | None = None,
    date_only: bool | None = None,
) -> dict:
    """Build a Pre-Load Started, Maintenance Started or Servers Live Components V2 payload.

    Preload/maintenance use ping; Servers Live is silent unless live_ping is supplied.
    Phase/background-only announcements remain silent regardless of either setting.
    Follows the approved Components V2 template without any third-party social button:
      * Flags 32768 (`IS_COMPONENTS_V2`), type 17 container (`accent_color: None`)
      * Type 10 header with `[SHORT - VERSION]` + approved emojis + configured ping
      * Type 14 divider (`spacing: 1`)
      * Type 10 timestamp line (`:f` + `:R` for preload and live; `:f` + known `:t` for maintenance)
      * Up to two verified KV galleries first, then the distinct primary and secondary
        media. KV and video identity are independent; absent KV slots are omitted.
        This builder does not establish version/phase association or verify media bytes.
      * Type 9 Citlali News section footer with `starwardyayy` link button accessory
    """
    if kind not in ("preload", "maintenance", "live", "phase2", "background"):
        raise ValueError(f"unsupported maintenance announcement kind: {kind!r}")
    ver = strip_invisible(_display_version(game, version)).strip()
    if not ver and not (unversioned and game.key == "nte"):
        raise ValueError("maintenance announcement requires a non-empty version")
    # Separate opt-in prevents existing maintenance/global pings from activating
    # Servers Live on upgrade. Background-only cards never inherit either ping.
    ping_obj = ((live_ping or Ping()) if kind == "live" else
                Ping() if kind in ("phase2", "background") else (ping or Ping()))
    label = {"preload": "Pre-Load Started", "maintenance": "Maintenance Started",
             "live": "Servers Live",
             "phase2": ("Phase 2: Dynamic Background" if game.key != "zzz"
                        else "Phase 2 Dynamic Background"),
             "background": "Dynamic Background Updated" if game.key == "endfield" else "Phase 2 Dynamic Background"}[kind]
    # The preferred card abbreviation must not change routing aliases derived from game.short.
    short = "AKE" if game.key == "endfield" else game.short
    identity = f"{short} - {ver}" if ver else short
    if game.key == "nte" and ver and event_phase == 2 and kind in ("maintenance", "live"):
        label = f"Phase 2: {label}"
    elif game.key == "nte" and ver and kind in ("maintenance", "live"):
        # NTE runs a documented two-window cycle per version: the launch
        # maintenance and the mid-patch maintenance three weeks later. The
        # launch cards name their phase — both the Maintenance Started card
        # and its Servers Live promotion (operator-directed: the Servers Live
        # title must carry the phase label matching its Maintenance Started
        # card); the mid-patch event keeps "Phase 2:".
        label = f"Phase 1: {label}"
    headline = f"## [{identity}] {label} {MAINT_HEADING_EMOJIS}"
    if ping_obj:
        headline += f"\n{ping_obj.text}"
    if kind in ("phase2", "background"):
        timing = f"※ **Observed:** <t:{int(start_ts)}:f> {MAINT_GEAR_EMOJI}"
        if kind == "background":
            timing += ("\n-# Launcher change observed; version associated from timing, phase not confirmed"
                       if game.key == "endfield" else
                       "\n-# Phase 2 labels a newly observed launcher background; version associated from timing, not officially confirmed")
    elif date_only is True or (date_only is None and game.key == "silverpalace"
                               and version in ("launch:official-preview", "1.0")):
        # Launch observations/publication clocks are not exact event clocks.
        # This is display-only: it never authorizes a milestone or a route.
        # A caller with authoritative exact event evidence may opt out explicitly.
        timing = f"※ **Date:** <t:{int(start_ts)}:D> {MAINT_GEAR_EMOJI}"
    elif kind in ("preload", "live"):
        timing = (
            f"※ **Date Time:** <t:{int(start_ts)}:f> "
            f"※ **Hour Time:** <t:{int(start_ts)}:R> {MAINT_GEAR_EMOJI}"
        )
    elif end_ts is not None and int(end_ts) > int(start_ts):
        timing = (
            f"※ **Date Time:** <t:{int(start_ts)}:f> "
            f"※ **End Time:** <t:{int(end_ts)}:t> {MAINT_GEAR_EMOJI}"
        )
    else:
        timing = f"※ **Date Time:** <t:{int(start_ts)}:f> {MAINT_GEAR_EMOJI}"
    if scheduled_end and game.key != "nte" and kind == "maintenance" and end_ts is not None:
        timing += "\n-# Scheduled end; actual reopening may be earlier or later"
    if observed and kind == "live":
        if observed_source == "official completion post":
            timing += "\n-# Observed from the official completion post; exact reopening time is not established"
        elif observed_source == "reviewed operator authorization":
            timing += ("\n-# Reviewed reopening confirmed by the operator; the publisher published no completion notice")
        else:
            timing += "\n-# Detected from the game's maintenance status — official completion notice not yet published"
    # Preload observations remain structured provenance, not card explanations.
    elif estimated and not observed:
        source_note = estimate_source.strip() or "version cadence"
        timing += f"\n-# Estimated ({source_note}) — subject to official notice"
    if media_inferred and safe_url(media_url or ""):
        timing += "\n-# Launcher feed media matched by observation and timing; version unconfirmed"
    children: list[dict] = [
        text(headline),
        sep(),
        text(timing),
    ]
    # KV artwork is independent tier-one media, displayed before retained
    # videos. Deduplicate across all slots; no placeholder for an absent KV.
    shown = set()
    from .launch_kv import image_url

    for url in (kv_media_urls or [])[:2]:
        if image_url(url) and safe_url(url) and url not in shown:
            children.append(gallery([url]))
            shown.add(url)
    safe_media = safe_url(media_url) if media_url else None
    if safe_media:
        for url in (safe_media, safe_url(additional_media_url) if additional_media_url else None):
            if url and url not in shown:
                children.append(gallery([url]))
                shown.add(url)
    footer_btn = link_button("Citlali News", NEWS_COMMUNITY, CITLALI_FOOTER_EMOJI)
    if footer_btn:
        children.append(section([CITLALI_FOOTER_TEXT], footer_btn))
    return {
        "flags": IS_COMPONENTS_V2,
        "components": [container(children, None)],
        # The card's own permissions, on the edit that upgrades its media just as on the post.
        # Discord never notifies on an edit, so this is not a ping switch: it is what keeps the
        # mention RENDERED (and with it the role-colour highlight) after the card is updated.
        "allowed_mentions": ping_obj.allowed_mentions,
    }


_UNESCAPED_OPEN_BRACKET_RE = re.compile(r"(?<!\\)\[")
_UNESCAPED_CLOSE_BRACKET_RE = re.compile(r"(?<!\\)\]")


def _brackets_balanced(piece: str) -> bool:
    if "\\" not in piece:
        return piece.count("[") == piece.count("]")
    return len(_UNESCAPED_OPEN_BRACKET_RE.findall(piece)) == len(
        _UNESCAPED_CLOSE_BRACKET_RE.findall(piece)
    )


def _balanced_markdown_piece(piece: str) -> bool:
    return (
        piece.count("**") % 2 == 0
        and piece.count("`") % 2 == 0
        and _brackets_balanced(piece)
    )


def _split_expanded_text(content: str, max_chars: int) -> list[str] | None:
    """Split a long normalized text block at safe paragraph/line/word boundaries.

    Guarantees `"".join(result) == content` whenever splitting succeeds. Returns `None`
    if an indivisible token exceeds `max_chars` or leaves unbalanced inline formatting.
    """
    if len(content) <= max_chars:
        return [content] if _balanced_markdown_piece(content) else None
    out: list[str] = []
    paragraphs = [p for p in re.findall(r".+?(?:\n\n|$)", content, re.S) if p]
    for para in paragraphs:
        if len(para) <= max_chars and _balanced_markdown_piece(para):
            out.append(para)
            continue
        lines = [ln for ln in re.findall(r".+?(?:\n|$)", para, re.S) if ln]
        for line in lines:
            if len(line) <= max_chars and _balanced_markdown_piece(line):
                out.append(line)
                continue
            tokens = [tok for tok in re.findall(r"\S+\s*", line) if tok]
            safe_tokens = []
            for tok in tokens:
                if len(tok) <= max_chars:
                    safe_tokens.append(tok)
                    continue
                # Publisher lists can be one huge token of masked identifiers
                # separated by ideographic commas. Split only at those separators,
                # without inserting or dropping characters, and never split links
                # or Markdown formatting. Unknown long tokens still fail closed.
                if ("、" not in tok or any(mark in tok for mark in
                        ("[", "]", "`", "**", "~~", "http://", "https://"))):
                    return None
                segments = tok.split("、")
                pieces = [part + "、" for part in segments[:-1]]
                if segments[-1]:
                    pieces.append(segments[-1])
                if not pieces or any(len(part) > max_chars for part in pieces):
                    return None
                safe_tokens.extend(pieces)
            buf = ""
            for tok in safe_tokens:
                cand = buf + tok
                if len(cand) <= max_chars:
                    buf = cand
                    continue
                if not buf or not _balanced_markdown_piece(buf):
                    return None
                out.append(buf)
                buf = tok
            if buf:
                if not _balanced_markdown_piece(buf) or len(buf) > max_chars:
                    return None
                out.append(buf)
    return out if out and "".join(out) == content else None



# A layout hint, not source/article-specific content classification. Literal bullet
# headings followed by ordered lists must not become Markdown unordered lists.
_ARTICLE_HEADING_TAIL = re.compile(
    r"(?:^|\n\n)(\*\*[^\n*]{1,120}\*\*|[●•][ \t]+[^\n]{1,120}|\#{1,6}[ \t]+[^\n]{1,120})(?:\n\n)?$"
)


def _keep_headings_with_following_text(units: list[dict]) -> list[dict]:
    """Keep short section labels with the start of their body, across all sources.

    Work backwards so consecutive headings stay together too. Do not cross media,
    add/remove characters, or insist on keeping an oversized section on one page.
    A very long body keeps only a bounded Markdown-safe opening with its heading.
    The normal payload validator, controls reserve and page ceilings still apply.
    """
    result: list[dict] = []
    for unit in reversed(units):
        if unit.get("type") == 10 and result and result[-1].get("type") == 10:
            value = unit["content"]
            match = _ARTICLE_HEADING_TAIL.search(value)
            if match:
                split = match.start(1)
                heading, following = value[split:], result[-1]["content"]
                pieces = [following]
                if len(heading + following) > MAX_TEXT_TOTAL - 512:
                    pieces = _split_expanded_text(following, 512)
                if pieces and len(heading + pieces[0]) <= MAX_TEXT_TOTAL - 512:
                    result.pop()
                    if len(pieces) > 1:
                        result.append(text("".join(pieces[1:])))
                    result.append(text(heading + pieces[0]))
                    if value[:split]:
                        result.append(text(value[:split]))
                    continue
        result.append(unit)
    return list(reversed(result))


def _smart_fit_news(
    units: list[dict],
    *,
    page_prefix,
    page_payload,
    max_pages: int,
    reserve: int = 0,
) -> tuple[list[dict] | None, str]:
    """Fit the WHOLE article into at most `max_pages` messages, or explain why it cannot be.

    "Dynamic smart container fitting": paragraphs are kept whole, and only a paragraph that does
    not fit the room left on the open page is continued in the next message - always at a
    markdown-safe boundary, never inside a link, bold run, or bracket. Nothing is dropped, and
    the page shape is the one the card already uses (title/byline + cover on page one,
    `-# Page n` + divider on continuations, buttons on the last page), so the JSON structure is
    identical under every policy and only the ceilings differ. `reserve` is the character cost of
    those closing controls, so the room left on a page is measured against what really fits.
    """
    limit_notice = ("**Excerpt — this article exceeds the delivery safety limit.** "
                    "Read Post opens the complete article and remaining media.")
    content_notice = ("**Excerpt — this article contains content that exceeds single-message limits.** "
                      "Read Post opens the complete article and remaining media.")

    page_units: list[dict] = []
    for unit in units:
        if unit["type"] != 10:
            page_units.append(unit)
            continue
        pieces = _split_expanded_text(unit["content"], max(1, MAX_TEXT_TOTAL - 32))
        if pieces is None:
            return None, content_notice
        page_units.extend(text(piece) for piece in pieces)

    page_units = _keep_headings_with_following_text(page_units)
    if not any(unit["type"] == 10 for unit in page_units):
        return None, limit_notice

    pages, current = [], page_prefix(1)
    have_body = False
    index = 0
    while index < len(page_units):
        unit = page_units[index]
        trial = list(current)
        if unit["type"] == 10 and have_body and trial[-1]["type"] == 10:
            trial[-1] = text(trial[-1]["content"] + unit["content"])
        else:
            trial.append(unit)
        if not validate_payload(page_payload(trial, final=True)):
            current, have_body = trial, True
            index += 1
            continue
        # The next unit does not fit: continue it in the exact room still open on this page.
        if unit["type"] == 10:
            room = MAX_TEXT_TOTAL - text_length(current) - 40 - reserve
            pieces = _split_expanded_text(unit["content"], room) if room > 160 else None
            if pieces and len(pieces) > 1:
                # Filling the remaining room must not undo the keep-with-next
                # hint by leaving a section label at the bottom of this page.
                heading = _ARTICLE_HEADING_TAIL.search(pieces[0])
                if heading:
                    at = heading.start(1)
                    pieces = [pieces[0][:at], pieces[0][at:] + "".join(pieces[1:])]
                    if not pieces[0].strip():
                        pieces = None
            if pieces and len(pieces) > 1:
                trial = list(current)
                if have_body and trial[-1]["type"] == 10:
                    trial[-1] = text(trial[-1]["content"] + pieces[0])
                else:
                    trial.append(text(pieces[0]))
                if not validate_payload(page_payload(trial, final=True)):
                    current, have_body = trial, True
                    page_units[index] = text("".join(pieces[1:]))
                    continue
        if not have_body or len(pages) >= max_pages:
            return None, limit_notice
        pages.append(page_payload(current))
        current, have_body = page_prefix(len(pages) + 1) + [unit], True
        if validate_payload(page_payload(current, final=True)):
            return None, content_notice
        index += 1
    if not have_body:
        return None, limit_notice
    pages.append(page_payload(current, final=True))
    if 1 <= len(pages) <= max_pages and all(not validate_payload(page) for page in pages):
        return pages, ""
    return None, content_notice




_PAGE_LABEL_RE = re.compile(r"^-# Page \d+$")


def renumber_page_labels(payloads: list[dict]) -> list[dict]:
    """Keep `-# Page n` labels truthful after the reveal mention reflowed page one.

    The mention can push a trailing block of page one into a new message placed before the pages
    that already existed. Only a card that was ALREADY numbered is touched: single-message cards
    keep the untouched shape, and a card that never had labels never gains one. A label is
    rewritten in place, and a missing one is inserted only when that keeps the page valid.
    """
    numbered = any(
        child.get("type") == 10 and _PAGE_LABEL_RE.match(str(child.get("content", "")).strip())
        for payload in payloads for container in payload.get("components") or []
        for child in container.get("components") or []
    )
    if not numbered:
        return payloads
    for index, payload in enumerate(payloads, start=1):
        containers = payload.get("components") or []
        if not containers:
            continue
        kids = containers[0].get("components") or []
        existing = next(
            (child for child in kids
             if child.get("type") == 10 and _PAGE_LABEL_RE.match(str(child.get("content", "")).strip())),
            None,
        )
        if existing is not None:
            existing["content"] = f"-# Page {index}"
            continue
        at = 1 if kids and kids[0].get("type") == 10 and str(kids[0].get("content", "")).startswith("## ") else 0
        trial = kids[:at] + [text(f"-# Page {index}"), sep()] + kids[at:]
        probe = {"flags": payload.get("flags"), "allowed_mentions": payload.get("allowed_mentions"),
                 "components": [{**containers[0], "components": trial}]}
        if not validate_payload(probe):
            containers[0]["components"] = trial
    return payloads



def news_payloads(
    game: Game,
    item,
    *,
    timestamps: bool = False,
    expand_full: bool = False,
    max_pages: int | None = None,
    max_chars: int | None = None,
    max_media: int | None = None,
) -> list[dict]:
    """Full article in one message, or paged according to the active policy switch.

    Default mode tries one message, then the legacy two-page layout, then smart-fits up to
    `NEWS_DEFAULT_MAX_PAGES` messages. Expanded mode uses the explicit page, character and
    media safety bounds. Both preserve inline order when the article fits and otherwise return
    a labelled excerpt with a lead image and a link to the full article.
    """
    title = _md_link_text(strip_invisible(item.title))
    if len(title) > 500 or not safe_url(item.url):
        raise ValueError("article title/URL cannot be rendered safely")
    author = strip_invisible(item.author)
    if item.source == "hoyolab" and author in ("", "HoYoLAB official news"):
        author = game.name
    if len(author) > 200:
        raise ValueError("article attribution exceeds safe header size")
    byline = f"-# {item.source_label}" + (f" · {author}" if author else "")
    if item.published_ts and item.published_ts > 0:
        byline += f" · <t:{item.published_ts}:f>"
    header = text(f"## [{title}]({item.url})\n{byline}")
    buttons = action_row(buttons_of(
        link_button("Read Post", item.url, {"id": "1472388018689282261", "name": "starwardhmm", "animated": True}),
        link_button("Citlali News", NEWS_COMMUNITY, {"id": "1439878792653832253", "name": "starward11", "animated": True}),
        link_button("Donate", NEWS_DONATE, {"id": "1509026327548657914", "name": "starwardfans", "animated": True})))

    def polish(value):
        value = strip_invisible(value).strip()
        # A publisher's literal bullet is not a Markdown list delimiter. In
        # Discord, rewriting "● Audio\n1. ..." as "- Audio\n1. ..." merges
        # the mixed list and displays the numbered entries as bullets.
        # Retain that heading glyph; ordinary bullet-only lists keep their
        # established normalized style (no unrelated card redesign).
        value = re.sub(r"(?m)^([ \t]*)(\*\*)?[•●][ \t]*",
                       lambda m: m[0] if re.match(r"[^\n]*\n(?:[ \t]*\n)*[ \t]*\d+[.)][ \t]+", value[m.end():])
                       else m[1] + "- " + (m[2] or ""), value)
        value = re.sub(r"(?m)^([^\n]*[•●][^\n]*)\n(?=[ \t]*\d+[.)][ \t]+)",
                       r"\1\n\n", value)
        # Marker padding, not blanket paragraph insertion before every footnote.
        value = re.sub(r"([※✦])(?=[\w[(])", r"\1 ", value)
        value = re.sub(r"(?<=[\w)\]])✦", " ✦", value)
        value = re.sub(r"(?m)^(※[^\n]+)\n(?=※)", r"\1\n\n", value)
        value = re.sub(r"(?m)^([ \t]*- [^\n]+)\n(?:[ \t]*\n)+(?=[ \t]*- )", r"\1\n", value)
        # Adjacent enumerated entries stay compact; do not rewrite their wording.
        for marker in (r"\d+[.)]", r"[①-⑳㉑-㉟㊱-㊿]", r"[a-z][.)]", r"■"):
            value = re.sub(rf"(?m)^([ \t]*(?:{marker})[ \t]+[^\n]+)\n(?:[ \t]*\n)+"
                           rf"(?=[ \t]*(?:{marker})[ \t]+)", r"\1\n", value)
        value = re.sub(r"(?<!\n)\n(?=\*\*▌)", "\n\n", value)
        value = re.sub(r'(?m)^("[^\n]+" Signal Search Details|The Final Callback - Audition Stage Details)$',
                       r"**\1**", value)
        return value

    units, article_text = [], []
    pending = ""

    def flush():
        nonlocal pending
        value = polish(pending)
        pending = ""
        if value:
            if timestamps:
                from .news_timestamps import convert_news_timestamps

                value = convert_news_timestamps(
                    value, published_ts=int(item.published_ts or 0), enabled=True
                )
            article_text.append(value)
            units.append(text(value))

    for block in item.article_blocks:
        if block["kind"] == "text":
            pending += block.get("text", "")
            continue
        flush()
        url = safe_url(block.get("url"))
        if not url:
            raise ValueError("unsupported article media URL")
        if block["kind"] == "link" or (block["kind"] == "video" and not re.search(r"\.(?:mp4|webm)(?:[?#]|$)", url, re.I)):
            # Embedded YouTube URLs are player endpoints; show a usable watch link instead.
            # Other hosts retain the existing fallback rather than guessing a video match.
            units.append(text(_youtube_watch_url(url) or f"[Open original media]({url})"))
        else:
            # A separate inline gallery preserves each text/image relationship.
            units.append(gallery([url]))
    flush()
    if not units:
        raise ValueError("empty full article")
    cover = safe_url(item.images[0]) if item.images else None
    if item.images and not cover:
        raise ValueError("unsupported article cover URL")
    # Covers are listing artwork, not body content. Do not prepend a separate
    # poster when the full article already renders a playable native video.
    # Also avoid repeating a cover already present verbatim in body media.
    # Keep explicit body images/order, link-only video covers and excerpt leads.
    body_media = {entry["media"]["url"] for unit in units if unit["type"] == 12
                  for entry in unit["items"]}
    native_video = any(block["kind"] == "video" and re.search(
        r"\.(?:mp4|webm)(?:[?#]|$)", block.get("url", ""), re.I)
                       for block in item.article_blocks)
    full_cover = None if native_video or cover in body_media else cover
    # ONE container whenever the whole card fits. Discord's 4,000-character / 40-component
    # budget is per MESSAGE and shared by every container inside it, so an extra container never
    # buys room: the card below is the complete article in a single container and only costs
    # ~1,095 characters / 17 components.
    #
    # That is why the old fixed "split after eight units" shape was removed rather than tuned. It
    # cut exactly this kind of card into `-# Part 1/2` (516 chars) + `-# Part 2/2` (601 chars) and
    # still had to validate as ONE payload, so it could only ever fire on cards that already fit;
    # because the split itself adds a label + divider per container, a chunked payload always
    # carried MORE components and MORE text than the single container it replaced, so it could
    # never rescue a card the single container rejected. Every over-budget card therefore has to
    # go to the paging / smart-fit path below, which is the only path that adds real capacity.
    payload = {"flags": IS_COMPONENTS_V2, "allowed_mentions": {"parse": []},
               "components": [container(([header] + ([gallery([full_cover])] if full_cover else [])
                                         + units + news_controls(buttons)), game.color)]}
    if not validate_payload(payload):
        return [payload]

    def page_prefix(number):
        return (([header] + ([gallery([full_cover])] if full_cover else [])) if number == 1 else []) + [
            text(f"-# Page {number}"), sep()]

    def page_payload(kids, final=False):
        return {"flags": IS_COMPONENTS_V2, "allowed_mentions": {"parse": []},
                "components": [container(kids + (news_controls(buttons) if final else []), game.color)]}

    excerpt_notice = ("**Excerpt — this article exceeds Discord's single-message limits.** "
                      "Read Post opens the complete article and remaining media.")

    if expand_full:
        eff_max_pages = max(1, int(NEWS_EXPAND_MAX_PAGES if max_pages is None else max_pages))
        eff_max_chars = max(1, int(NEWS_EXPAND_MAX_CHARS if max_chars is None else max_chars))
        eff_max_media = max(1, int(NEWS_EXPAND_MAX_MEDIA if max_media is None else max_media))
        distinct_media = set(body_media) | ({full_cover} if full_cover else set())
        if text_length([header] + units) > eff_max_chars or len(distinct_media) > eff_max_media:
            excerpt_notice = (
                "**Excerpt — this article exceeds the expanded delivery safety limit.** "
                "Read Post opens the complete article and remaining media."
            )
        else:
            note_len = len(NEWS_SUPPORT_NOTE) if buttons["components"] else 0
            first_page_budget = MAX_TEXT_TOTAL - text_length(page_prefix(1)) - 16 - note_len
            cont_page_budget = MAX_TEXT_TOTAL - 32 - note_len
            page_units = []
            splittable = True
            for unit in units:
                if unit["type"] != 10:
                    page_units.append(unit)
                    continue
                budget = first_page_budget if not page_units else cont_page_budget
                pieces = _split_expanded_text(unit["content"], max(1, budget))
                if pieces is None:
                    splittable = False
                    break
                page_units.extend(text(piece) for piece in pieces)
            page_units = _keep_headings_with_following_text(page_units)
            if not splittable:
                excerpt_notice = (
                    "**Excerpt — this article contains content that exceeds single-message limits.** "
                    "Read Post opens the complete article and remaining media."
                )
            else:
                pages, current = [], page_prefix(1)
                have_body = False
                for unit in page_units:
                    trial = list(current)
                    if unit["type"] == 10 and have_body and trial[-1]["type"] == 10:
                        trial[-1] = text(trial[-1]["content"] + unit["content"])
                    else:
                        trial.append(unit)
                    if not validate_payload(page_payload(trial, final=True)):
                        current, have_body = trial, True
                        continue
                    if not have_body or len(pages) + 1 >= eff_max_pages:
                        excerpt_notice = (
                            "**Excerpt — this article exceeds the expanded delivery safety limit.** "
                            "Read Post opens the complete article and remaining media."
                        )
                        break
                    pages.append(page_payload(current))
                    next_num = len(pages) + 1
                    current, have_body = page_prefix(next_num) + [unit], True
                    if validate_payload(page_payload(current, final=True)):
                        excerpt_notice = (
                            "**Excerpt — this article contains content that exceeds single-message limits.** "
                            "Read Post opens the complete article and remaining media."
                        )
                        break
                else:
                    if have_body:
                        pages.append(page_payload(current, final=True))
                        if (
                            1 <= len(pages) <= eff_max_pages
                            and all(not validate_payload(page) for page in pages)
                        ):
                            return pages
    # Moderate overflow may retain the full source in at most two messages when default mode is active.
    # The 7,000 ceiling measures normalized text + title/byline ONCE; page labels
    # are additional overhead checked independently against each 4,000 cap.
    elif text_length([header] + units) <= 7000:
        page_units = []
        for unit in units:
            if unit["type"] != 10 or len(unit.get("content", "")) <= MAX_TEXT_TOTAL - text_length([header]) - 64:
                page_units.append(unit)
                continue
            # Split only between existing paragraphs, never inside links/bold.
            # Preserve the exact separators in content when flattened again.
            pieces = re.findall(r".+?(?:\n\n|$)", unit["content"], re.S)
            if any(piece.count("**") % 2 or not _brackets_balanced(piece) for piece in pieces):
                page_units.append(unit)
            else:
                page_units.extend(text(piece) for piece in pieces)

        page_units = _keep_headings_with_following_text(page_units)
        pages, current = [], page_prefix(1)
        have_body = False
        for unit in page_units:
            # Coalesce text fragments to avoid artificial paragraph components.
            trial = list(current)
            if unit["type"] == 10 and have_body and trial[-1]["type"] == 10:
                trial[-1] = text(trial[-1]["content"] + unit["content"])
            else:
                trial.append(unit)
            # Reserve the final controls even while packing the first page.
            if not validate_payload(page_payload(trial, final=True)):
                current, have_body = trial, True
                continue
            if pages or not have_body:
                break
            pages.append(page_payload(current))
            current, have_body = page_prefix(2) + [unit], True
            if validate_payload(page_payload(current, final=True)):
                break
        else:
            if pages and have_body:
                pages.append(page_payload(current, final=True))
                if len(pages) == 2 and all(not validate_payload(page) for page in pages):
                    return pages
        # The legacy two-page packer keeps the exact bytes it always produced, but it can fail on
        # an article that is inside its character ceiling and still unbreakable for it: one long
        # paragraph with no blank line, or a paragraph whose markdown cannot be cut safely. The
        # smart fitter continues such a paragraph at a word boundary instead of truncating the
        # article, so the card is complete under the default policy as well.
        pages, notice = _smart_fit_news(
            units, page_prefix=page_prefix, page_payload=page_payload,
            max_pages=max(1, NEWS_DEFAULT_MAX_PAGES),
            reserve=text_length(news_controls(buttons)),
        )
        if pages:
            return pages
        excerpt_notice = notice

    # Beyond the old two-page / 7,000-character envelope the card used to be truncated to one
    # excerpt. The whole article is now smart fitted across pages, and only an article that
    # cannot fit inside the default page ceiling still falls back to that labelled excerpt.
    else:
        pages, notice = _smart_fit_news(
            units, page_prefix=page_prefix, page_payload=page_payload,
            max_pages=max(1, NEWS_DEFAULT_MAX_PAGES),
            reserve=text_length(news_controls(buttons)),
        )
        if pages:
            return pages
        excerpt_notice = notice

    # Oversized article: retain the opening text, ONE lead image, and source access.
    # This deliberately replaces the previous multi-message full-body policy.
    lead = cover or next((safe_url(b.get("url")) for b in item.article_blocks if b["kind"] == "image"), None)
    notice = text(excerpt_notice)
    kids = [header] + ([gallery([lead])] if lead else []) + [notice, sep()]
    footer = news_controls(buttons)
    body = "\n\n".join(article_text) or "Open the original article for its remaining media."
    remaining = MAX_TEXT_TOTAL - text_length(kids) - text_length(footer) - 4
    if remaining <= 0:
        raise ValueError("article metadata leaves no excerpt budget")
    if len(body) > remaining:
        cut = max(body.rfind("\n", 0, remaining), body.rfind(" ", 0, remaining))
        body = body[:cut if cut > remaining // 2 else remaining].rstrip()
    # Compact overflow only: halve the WORDS of the already budget-fitting excerpt,
    # not the full source (half a long article could still exceed Discord's limit).
    words = list(re.finditer(r"\S+", body))
    if len(words) > 1:
        body = body[:words[max(1, len(words) // 2) - 1].end()].rstrip()
    else:
        body = body[:max(1, len(body) // 2)]
    if body.count("**") % 2:
        body += "**"
    body += "…"
    kids += [text(body)] + footer
    payload["components"] = [container(kids, game.color)]
    if validate_payload(payload):
        raise ValueError("article excerpt exceeds Discord limits")
    return [payload]


BETA_FOOTER_EMOJI = {"id": "1439878792653832253", "name": "starward11", "animated": True}
BETA_RESOURCE_LINKS = {
    "genshin": (
        "Resource: [gachabase](https://gi.gachabase.net/changelog/beta?lang=en)"
        " / [nanoka](https://gi.nanoka.cc/)"
    ),
    "starrail": (
        "Resource: [gachabase](https://hsr.gachabase.net/changelog/beta?lang=en)"
        " / [nanoka](https://hsr.nanoka.cc/)"
    ),
    "zzz": (
        "Resource: [gachabase](https://zzz.gachabase.net/changelog/beta?lang=en)"
        " / [nanoka](https://zzz.nanoka.cc/)"
    ),
    # WuWa has no gachabase beta changelog, so its revision work lives on nanoka (data) and
    # Encore (browse + the version-comparison tool the per-item diff links point at).
    "wuwa": (
        "Resource: [nanoka](https://ww.nanoka.cc/)"
        " / [encore](https://encore.moe/new?v=Beta)"
        " / [diff](https://encore.moe/diff?lang=en)"
    ),
}

_HSR_STANDARD_PATHS = {
    "Destruction", "Hunt", "Erudition", "Harmony",
    "Nihility", "Preservation", "Abundance", "Remembrance", "Elation",
}
_BOLD_COMBAT_NUM_RE = re.compile(
    # ASCII-only lookbehind: a CJK character before a value (`提升50%`) is a word boundary here.
    r"(?<![A-Za-z0-9_\-\*~\[(#@/\.])("
    r"[+-]?\d+(?:\.\d+)?%(?:/[+-]?\d+(?:\.\d+)?%)+"
    r"|[+-]?\d+(?:\.\d+)?s?(?:/[+-]?\d+(?:\.\d+)?s?){2,}"
    r"|[+-]?\d+(?:\.\d+)?(?:%|s\b)"
    r")(?![\w\*~\])])"
)
_EQUIP_MULTI_TIER_RE = re.compile(
    r"(?<![A-Za-z0-9_./])\d+(?:\.\d+)?(?:%|s)?(?:/[+-]?\d+(?:\.\d+)?(?:%|s)?){4}(?![A-Za-z0-9_/])"
)
_SKILL_ATTR_HEADER_RE = re.compile(r"^\*\*Skill Attributes\b", re.I)


def _bold_beta_numbers(line: str) -> str:
    """Bold standalone combat percentages/durations without touching links, strikethroughs, or IDs."""
    if not line or "Equipment-line-" in line:
        return line
    protected: list[str] = []

    def _stash(match: re.Match) -> str:
        protected.append(match.group(0))
        return f"\x01{len(protected) - 1}\x01"

    work = re.sub(
        r"\*\*[^*\n]+\*\*|~~[^~\n]+~~|`[^`\n]+`|\[[^\]\n]+\]\([^)\n]+\)|<[^>\n]+>|https?://\S+",
        _stash,
        line,
    )
    work = _BOLD_COMBAT_NUM_RE.sub(r"**\1**", work)
    return re.sub(r"\x01(\d+)\x01", lambda m: protected[int(m.group(1))], work)


def _short_rev_label(rev_label: str, beta_ver: str) -> str:
    label = str(rev_label or "").strip()
    if not label:
        return "Update"
    m = re.match(r"^v?\d+(?:\.\d+){1,3}\s+(Rev\.\s*.+)$", label, re.I)
    if m:
        return m.group(1).strip()
    if label.lower() == f"v{beta_ver}".lower():
        return f"v{beta_ver}"
    return label


def _format_beta_rarity(game_key: str, rarity: int | None, *, is_equipment: bool = False) -> str:
    if not rarity:
        return ""
    r = max(1, min(5, int(rarity)))
    if game_key == "zzz":
        return "S-Rank" if r >= 5 else ("A-Rank" if r == 4 else "B-Rank")
    if is_equipment:
        return f"{r}★"
    return "★" * r


def _format_beta_stats_block(game_key: str, stats_lines: list[str]) -> list[str]:
    """Render character stats in Prime Formatting pipe-separated bold labels without blockquotes."""
    if not stats_lines:
        return []
    base_parts: list[str] = []
    bonus_lines: list[str] = []
    other_lines: list[str] = []

    for raw in stats_lines:
        sln = strip_invisible(str(raw or "")).lstrip("> ").strip()
        if not sln:
            continue
        m_lv = re.match(r"^Lv\.\s*\d+\s*[—-]\s*(.+)$", sln)
        if m_lv:
            for seg in [x.strip() for x in m_lv.group(1).split("·") if x.strip()]:
                sm = re.match(
                    r"^(HP|ATK|DEF|SPD|Max Energy|Crit\.?\s*Rate|Crit\.?\s*DMG|"
                    r"Energy Regen|Energy Recharge|Healing Bonus|Tune Break Boost)\s+(.+)$",
                    seg,
                    re.I,
                )
                if sm:
                    raw_k = sm.group(1).strip()
                    val_s = sm.group(2).strip()
                    if raw_k.lower() == "tune break boost" and re.fullmatch(r"0(?:\.0+)?%?", val_s):
                        continue
                    up = raw_k.upper()
                    if up in ("HP", "ATK", "DEF", "SPD"):
                        base_parts.append(f"**Base {up}:** {val_s}")
                    elif re.match(r"^crit\.?\s*rate$", raw_k, re.I):
                        base_parts.append(f"**CRIT Rate:** {val_s}")
                    elif re.match(r"^crit\.?\s*dmg$", raw_k, re.I):
                        base_parts.append(f"**CRIT DMG:** {val_s}")
                    else:
                        base_parts.append(f"**{raw_k}:** {val_s}")
                else:
                    base_parts.append(seg)
            continue
        if sln.lower().startswith(("trace stat bonuses:", "stat bonuses:")):
            head, _, rest = sln.partition(":")
            bonus_lines.append(f"**{head.strip()}:** {rest.strip()}")
            continue
        m_kv = re.match(
            r"^(SPD|Max Energy|CRIT Rate|CRIT DMG|Impact|Sheer Force|Anomaly Mastery|"
            r"Anomaly Proficiency|PEN Ratio|Laceration DMG|Elemental Mastery|"
            r"Energy Regen|Energy Recharge|Healing Bonus|HP%|ATK%|DEF%)\s+(.+)$",
            sln,
        )
        if m_kv:
            key_lbl = "Base SPD" if (game_key == "starrail" and m_kv.group(1) == "SPD") else m_kv.group(1)
            base_parts.append(f"**{key_lbl}:** {m_kv.group(2).strip()}")
            continue
        other_lines.append(sln)

    out: list[str] = []
    if base_parts:
        out.append(" | ".join(base_parts))
    out.extend(bonus_lines)
    out.extend(other_lines)
    return out


def _category_heading(game_key: str, cat: str, *, is_new: bool) -> str:
    clean_cat = strip_invisible(cat).strip()
    if not clean_cat:
        return ""
    if clean_cat == "Eidolons":
        return "## Eidolons" if is_new else "## Eidolon Changes"
    mapped = {
        ("starrail", "Skills"): "Base Kit",
        ("starrail", "Traces"): "Bonus Abilities",
    }.get((game_key, clean_cat), clean_cat)
    if not is_new and not mapped.lower().endswith("changes") and mapped not in ("Profile Changes",):
        mapped = f"{mapped} Changes"
    return f"### {mapped}"


_SKILL_SLOT_PREFIX_RE = re.compile(
    r"^(Normal Attack|Charged Attack|Plunging Attack|Heavy Attack|Mid-air Attack|"
    r"Elemental Skill|Elemental Burst|Alternate Sprint|Basic ATK|Basic Attack|"
    r"Enhanced Basic ATK|Enhanced Skill|Skill|Ultimate|Talent|Technique|"
    r"Memosprite Skill|Memosprite Talent|Elation Skill|Special Attack|EX Special Attack|"
    r"Dodge|Dash Attack|Dodge Counter|Quick Assist|Defensive Assist|Evasive Assist|"
    r"Counter Assist|Assist Follow-Up|Chain Attack|Entry Skill|Core Passive|"
    r"Additional Ability|Resonance Skill|Resonance Liberation|Forte Circuit|"
    r"Intro Skill|Outro Skill|Tune Break|Inherent Skill|Joint Attack|Summon|"
    r"Passive Skill|Bonus Ability(?:\s+\d+)?|Passive(?:\s+\d+)?):\s*(.+)$",
    re.I,
)
_IMPERATIVE_SUBHEAD_STOP_RE = re.compile(
    r"^(?:Press|Hold|Tap|Cast|Casting|Consume|Consumes|Attack|Attacks|Deals|Deal|"
    r"Switch|Gain|Gains|Increases|Increase|Restores|Restore|Summons|Summon|"
    r"Unleashes|Triggers|Trigger|Enters|Enter|While|When|After|During|Every|"
    r"Each|Character|All|For|Upon)\b",
    re.I,
)
_STAT_ROW_KEYWORD_RE = re.compile(
    r"\b(?:DMG|Cost|CD|Cooldown|Duration|Healing|Shield|Interval|Hits?|Multiplier|"
    r"Regen|Energy|Perfume|Chime|Limit|Stacks?|Consume|Consumption|STA|Daze|Anomaly)\b",
    re.I,
)


def _beta_masked_title(name: str, url: str | None) -> str:
    clean_name = strip_invisible(str(name or "Unknown")).strip() or "Unknown"
    safe = safe_url(url)
    if not safe:
        return clean_name
    return f"[{_md_link_text(clean_name)}]({safe})"


def _is_skill_subheading(ln: str, next_ln: str | None, tag: str) -> bool:
    """True when `ln` is an internal mode/sub-skill header (e.g. WuWa 'Slumber', GI 'Charged Attack')."""
    if tag not in ("[NEW]", "[CHANGED]") or not next_ln:
        return False
    if not (2 <= len(ln) <= 48) or len(ln.split()) > 6:
        return False
    if not ln[0].isupper() or not (ln[-1].isalnum() or ln[-1] in ("'", ")")):
        return False
    if re.search(r"[\d%\.\!\?:;,\[\]\*~→]", ln):
        return False
    if _IMPERATIVE_SUBHEAD_STOP_RE.match(ln):
        return False
    if next_ln.startswith(("**(", "-#", "⚠️", "**[")):
        return False
    return len(next_ln) > len(ln) or next_ln.endswith((".", "!", ")"))


def _format_skill_bullet_head(title: str, meta: str) -> str:
    clean_title = strip_invisible(title).strip()
    clean_meta = strip_invisible(meta).strip()
    meta_part = f" *({clean_meta})*" if clean_meta else ""

    m_dash = re.match(
        r"^(E\d+|C\d+|Sequence Node \d+|Mindscape Cinema \d+|Stat Bonus \d+)\s*[—-]\s*(.+)$",
        clean_title,
    )
    if m_dash:
        slot, rest = m_dash.group(1).strip(), m_dash.group(2).strip()
        return f"* **{slot}** **[{rest}]:**{meta_part}"

    m_colon = _SKILL_SLOT_PREFIX_RE.match(clean_title)
    if m_colon:
        role_lbl, skill_name = m_colon.group(1).strip(), m_colon.group(2).strip()
        if skill_name.lower().startswith(f"{role_lbl.lower()}:"):
            skill_name = skill_name[len(role_lbl) + 1:].strip()
        return f"* **{role_lbl}** **[{skill_name}]:**{meta_part}"

    clean_no_colon = clean_title.rstrip(":").strip()
    if clean_no_colon in ("Core Passive", "Additional Ability", "Profile & Base Stats"):
        return f"* **{clean_no_colon}:**{meta_part}"
    if clean_no_colon.startswith("Mindscape Cinema "):
        return f"* **{clean_no_colon}:**{meta_part}"
    return f"* **[{clean_no_colon}]:**{meta_part}"


def _format_beta_skill_entry(
    game_key: str,
    entry: Any,
    include_cat_header: bool,
    *,
    is_new: bool = True,
) -> str:
    parts: list[str] = []
    cat = strip_invisible(str(getattr(entry, "category", "") or "")).strip()
    if include_cat_header and cat:
        heading = _category_heading(game_key, cat, is_new=is_new)
        if heading:
            parts.append(heading)

    title = strip_invisible(str(getattr(entry, "title", "") or "")).strip()
    tag = strip_invisible(str(getattr(entry, "tag", "") or "[NEW]")).strip()
    meta = strip_invisible(str(getattr(entry, "meta", "") or "")).strip()
    entry_vlabel = strip_invisible(str(getattr(entry, "values_label", "") or "")).strip()

    params = [p for p in (getattr(entry, "params", ()) or ()) if isinstance(p, dict)]
    param_names_lower = {
        strip_invisible(str(p.get("name") or "")).strip().lower()
        for p in params if strip_invisible(str(p.get("name") or "")).strip()
    }

    cleaned_lines = [
        ln
        for raw_ln in (getattr(entry, "lines", ()) or ())
        if (ln := strip_invisible(str(raw_ln or "")).lstrip("> ").strip())
        and not _SKILL_ATTR_HEADER_RE.match(ln)
    ]

    body_parts: list[str] = []
    rendered_lines: list[str] = []
    inline_stat_pairs: list[str] = []
    in_subhead = False
    vlabel_emitted = False

    def _flush_inline_stats() -> None:
        nonlocal vlabel_emitted
        if not inline_stat_pairs:
            return
        for idx in range(0, len(inline_stat_pairs), 3):
            chunk = " | ".join(inline_stat_pairs[idx:idx + 3])
            if idx == 0 and entry_vlabel and not vlabel_emitted:
                body_parts.append(f"    * *({entry_vlabel})* {chunk}")
                vlabel_emitted = True
            else:
                body_parts.append(f"    * {chunk}")
        inline_stat_pairs.clear()

    for line_idx, ln in enumerate(cleaned_lines):
        rendered_lines.append(ln)
        if ln.startswith("**("):
            _flush_inline_stats()
            body_parts.append(f"        * {_bold_beta_numbers(ln)}")
            continue
        if ln.startswith("-#"):
            _flush_inline_stats()
            body_parts.append(f"        * {ln[2:].strip()}")
            continue
        if ln.startswith("⚠️"):
            _flush_inline_stats()
            body_parts.append(f"        * {ln}")
            continue
        if ln.startswith("**["):
            _flush_inline_stats()
            in_subhead = False
            body_parts.append(f"    * {_bold_beta_numbers(ln)}")
            continue

        m_stat = re.match(r"^([^:]{2,96}):\s*([+-]?\d[^;\n]{0,64})$", ln)
        if m_stat and (
            m_stat.group(1).strip().lower() in param_names_lower
            or _STAT_ROW_KEYWORD_RE.search(m_stat.group(1))
        ):
            in_subhead = False
            lbl, val = m_stat.group(1).strip(), m_stat.group(2).strip()
            val_fmt = val if "**" in val else f"**{val}**"
            inline_stat_pairs.append(f"{lbl}: {val_fmt}")
            continue

        _flush_inline_stats()
        next_ln = cleaned_lines[line_idx + 1] if line_idx + 1 < len(cleaned_lines) else None
        if _is_skill_subheading(ln, next_ln, tag):
            in_subhead = True
            body_parts.append(f"    * **{ln}:**")
            continue

        pfx = f"**{tag}** " if tag else ""
        indent = "        * " if in_subhead else "    * "
        body_parts.append(f"{indent}{pfx}{_bold_beta_numbers(ln)}")

    _flush_inline_stats()

    missing: list[str] = []
    lower_lines = "\n".join(rendered_lines).lower()
    for param in params:
        name = strip_invisible(str(param.get("name") or "")).strip()
        value = strip_invisible(str(param.get("text") or "")).strip()
        if not name or not value:
            continue
        if name.lower() not in lower_lines or value.lower() not in lower_lines:
            missing.append(f"{name}: **{value}**")
    if missing:
        for idx in range(0, len(missing), 3):
            chunk = " | ".join(missing[idx:idx + 3])
            if idx == 0 and entry_vlabel and not vlabel_emitted:
                body_parts.append(f"    * *({entry_vlabel})* {chunk}")
                vlabel_emitted = True
            else:
                body_parts.append(f"    * {chunk}")

    effective_meta = (
        (f"{entry_vlabel} · {meta}" if meta else entry_vlabel)
        if (entry_vlabel and not vlabel_emitted and tag == "[NEW]")
        else meta
    )
    parts.append(_format_skill_bullet_head(title, effective_meta))
    parts.extend(body_parts)
    return "\n".join(parts)


def _beta_entry_sources(item: Any) -> str:
    """Revision-diff link when present; full-kit URLs are mask-linked on the item's own title."""
    diff = safe_url(getattr(item, "diff_url", ""))
    return f"[Revision diff]({diff})" if diff else ""


def _normalize_continuation_indent(block: str) -> str:
    """Promote leading 4-space sub-bullets to top-level `* ` so Discord never renders code blocks."""
    lines = block.split("\n")
    out: list[str] = []
    promoting = True
    for ln in lines:
        if promoting:
            if ln.startswith("    * ") or ln.startswith("        * "):
                out.append(ln[4:])
                continue
            if ln.strip():
                promoting = False
        out.append(ln)
    return "\n".join(out)


def _is_header_only_line(ln: str) -> bool:
    s = ln.strip()
    if s.startswith("#"):
        return True
    return bool(s.startswith("* **") and s.endswith(":**"))


def _split_one_oversized_line(line: str, room: int) -> tuple[str, str]:
    """Split a single line longer than `room` cleanly at a word boundary after any bullet prefix."""
    m_bul = re.match(r"^(\s*\*\s+)", line)
    prefix_len = len(m_bul.group(1)) if m_bul and len(m_bul.group(1)) < room // 3 else (
        len(line) - len(line.lstrip(" "))
    )
    cont_prefix = m_bul.group(1) if m_bul and len(m_bul.group(1)) < room // 3 else ""
    min_cut = max(prefix_len + 1, room // 3)
    cut = line.rfind(" ", min_cut, room + 1)
    if cut < min_cut:
        cut = room
    head_part = line[:cut].rstrip(" ")
    tail_raw = line[cut:].lstrip(" ")
    if not tail_raw:
        return head_part, ""
    return head_part, cont_prefix + tail_raw


def _split_beta_once(block: str, max_chars: int) -> tuple[str, str]:
    """Split off one clean container-fitting prefix and return `(head, tail_remainder)`.

    Never strands an orphan heading at the end of `head`, avoids leaving 1-2 lonely
    stat/bullet lines in `tail_remainder` when balanced lines can move together, and
    never slices inside leading bullet indentation spaces.
    """
    if max_chars < 1:
        raise ValueError("beta text capacity must be positive")
    if len(block) <= max_chars:
        return block, ""

    lines = block.split("\n")
    if len(lines) == 1 or len(lines[0]) > max_chars:
        head_line, rest_first = _split_one_oversized_line(lines[0], max_chars)
        rest_lines = ([rest_first] if rest_first else []) + lines[1:]
        return head_line, _normalize_continuation_indent("\n".join(rest_lines))

    acc_len = 0
    k = 0
    for idx, ln in enumerate(lines):
        cand_len = acc_len + (1 if idx > 0 else 0) + len(ln)
        if cand_len > max_chars:
            break
        acc_len = cand_len
        k = idx + 1

    if k == 0:
        head_line, rest_first = _split_one_oversized_line(lines[0], max_chars)
        rest_lines = ([rest_first] if rest_first else []) + lines[1:]
        return head_line, _normalize_continuation_indent("\n".join(rest_lines))

    rem_room = max_chars - acc_len - 1
    if k < len(lines) and len(lines[k]) > max_chars and rem_room >= 200:
        h_part, r_part = _split_one_oversized_line(lines[k], rem_room)
        head_lines = lines[:k] + [h_part]
        tail_lines = ([r_part] if r_part else []) + lines[k + 1:]
        return "\n".join(head_lines), _normalize_continuation_indent("\n".join(tail_lines))

    head_lines = lines[:k]
    tail_lines = lines[k:]

    while len(head_lines) > 1 and (
        not head_lines[-1].strip() or _is_header_only_line(head_lines[-1])
    ):
        moved = head_lines.pop()
        if moved.strip():
            tail_lines.insert(0, moved)

    while (
        tail_lines
        and (len(tail_lines) <= 2 or sum(len(x) for x in tail_lines) < 220)
        and len(head_lines) >= 5
    ):
        candidate_move = head_lines[-1]
        if not candidate_move.strip() or _is_header_only_line(candidate_move):
            break
        if len(head_lines) >= 2 and _is_header_only_line(head_lines[-2]):
            break
        tail_lines.insert(0, head_lines.pop())

    while len(head_lines) > 1 and (
        not head_lines[-1].strip() or _is_header_only_line(head_lines[-1])
    ):
        moved = head_lines.pop()
        if moved.strip():
            tail_lines.insert(0, moved)

    return "\n".join(head_lines), _normalize_continuation_indent("\n".join(tail_lines))


def _split_beta_block(block: str, max_chars: int) -> list[str]:
    """Split an oversized block into clean sequential container chunks."""
    if max_chars < 1:
        raise ValueError("beta text capacity must be positive")
    chunks: list[str] = []
    rem = block
    while rem:
        if len(rem) <= max_chars:
            chunks.append(rem)
            break
        head, rem = _split_beta_once(rem, max_chars)
        chunks.append(head)
    return chunks


_ZZZ_SUBSTAT_DISPLAY = {
    "percent hp": "HP%",
    "percent atk": "ATK%",
    "percent def": "DEF%",
}


def _format_equipment_stats_line(
    game_key: str,
    stats_line: str,
    sub_type: str,
    weapon_class: str,
) -> list[str]:
    out: list[str] = []
    if game_key == "starrail" and weapon_class:
        p_lbl = f"The {weapon_class}" if weapon_class in _HSR_STANDARD_PATHS else weapon_class
        out.append(f"**Path:** {p_lbl}")
    clean = strip_invisible(stats_line).lstrip("> ").strip()
    sub_disp = _ZZZ_SUBSTAT_DISPLAY.get(sub_type.strip().lower(), sub_type.strip())
    is_redundant_wclass = bool(
        sub_disp and weapon_class and sub_disp.lower() == weapon_class.strip().lower()
    )
    if clean:
        m_lv = re.match(r"^Lv\.\s*\d+\s*[—-]\s*(.+)$", clean)
        raw_body = m_lv.group(1) if m_lv else clean
        segs = [s.strip() for s in raw_body.split("·") if s.strip()]
        fmt_segs: list[str] = []
        for seg in segs:
            sm = re.match(
                r"^(Base ATK|Lv\.\s*1 Base ATK|HP|ATK|DEF|CRIT Rate|CRIT DMG|"
                r"Energy Regen|Energy Recharge|Elemental Mastery|"
                r"Impact|PEN Ratio|Anomaly Mastery)\s+(.+)$",
                seg,
                re.I,
            )
            if sm:
                lbl = sm.group(1)
                if game_key == "starrail" and lbl.upper() in ("HP", "ATK", "DEF"):
                    lbl = f"Base {lbl.upper()}"
                fmt_segs.append(f"**{lbl}:** {sm.group(2).strip()}")
            else:
                fmt_segs.append(seg)
        if sub_disp and not is_redundant_wclass and sub_disp.lower().rstrip("%") not in clean.lower():
            fmt_segs.append(f"**Substat:** {sub_disp}")
        out.append(" | ".join(fmt_segs))
    elif sub_disp and not is_redundant_wclass:
        out.append(f"**Substat:** {sub_disp}")
    return out


def _equipment_type_badge(
    game_key: str,
    eq_cat: str,
    eq_rarity: int | None,
    weapon_class: str,
    sub_type: str,
) -> str:
    rar = _format_beta_rarity(game_key, eq_rarity, is_equipment=True)
    cat_low = eq_cat.lower()
    if "light cone" in cat_low:
        return f"{rar} Light Cone".strip()
    if "w-engine" in cat_low:
        base = f"{rar} W-Engine".strip()
        return f"{base} — {weapon_class}" if weapon_class else base
    if "weapon" in cat_low:
        cls = weapon_class or sub_type or "Weapon"
        return f"{rar} {cls}".strip()
    return rar


def beta_payloads_with_map(
    game: Game,
    patch: Any,
    settings: Settings | None = None,
    ping: Ping | None = None,
    *,
    silent: bool = False,
) -> tuple[list[dict], dict[str, int]]:
    """Build Discord Components V2 payloads for a beta patch or revision diff.

    Automatically splits long character kits and equipment lists across sequential
    containers/pages so every payload strictly satisfies Discord's 4,000-character and
    40-component limits. Returns `(payloads, char_msg_map)` where `char_msg_map` maps
    each character ID to the 0-based index of its primary container payload.
    """
    ping_obj = ping or Ping()
    beta_ver = strip_invisible(str(getattr(patch, "beta_version", "") or "")).strip() or "?"
    rev_label = strip_invisible(str(getattr(patch, "rev_label", "") or "")).strip() or "Update"
    res_line = BETA_RESOURCE_LINKS.get(game.key, BETA_RESOURCE_LINKS["genshin"])

    # A revision diff says what it is measured against (`Rev. 3.8.1 → 3.8.3`); a whole-kit card
    # has nothing to compare, so it keeps the changelog's own label.
    rev_short = (strip_invisible(str(getattr(patch, "diff_range", "") or "")).strip()
                 or _short_rev_label(rev_label, beta_ver))
    header_lines = [
        f"## [{game.short} - {beta_ver} Beta] Patch Notes: {rev_short}",
        res_line,
    ]
    if ping_obj and not silent and ping_obj.text:
        header_lines.append(f"- {ping_obj.text}")
    build_note = strip_invisible(str(getattr(patch, "build_note", "") or "")).strip()
    if build_note:
        # Once, under the Resource line: the caveat belongs to the whole revision, not to one card.
        header_lines.append(build_note)
    patch_header_str = "\n".join(header_lines)

    characters = list(getattr(patch, "characters", ()) or ())
    equipment = list(getattr(patch, "equipment", ()) or ())

    footer_reserve = 140
    raw_containers: list[list[dict]] = []
    char_msg_map: dict[str, int] = {}
    placed_patch_header = False

    for char in characters:
        char_id = str(getattr(char, "id", "") or getattr(char, "name", ""))
        char_name = strip_invisible(str(getattr(char, "name", "") or "Unknown")).strip()
        rarity = int(getattr(char, "rarity", 5) or 5)
        element = strip_invisible(str(getattr(char, "element", "") or "")).strip()
        role = strip_invisible(str(getattr(char, "role", "") or "")).strip()
        faction = strip_invisible(str(getattr(char, "faction", "") or "")).strip()
        attack_type = strip_invisible(str(getattr(char, "attack_type", "") or "")).strip()
        overview = strip_invisible(str(getattr(char, "overview", "") or "")).strip()
        subtext = strip_invisible(str(getattr(char, "subtext", "") or "")).strip()
        is_new_char = bool(getattr(char, "is_new", True))
        stats_lines = [
            strip_invisible(str(s)).strip()
            for s in (getattr(char, "stats_lines", ()) or ())
            if str(s).strip()
        ]

        char_title = _beta_masked_title(char_name, getattr(char, "page_url", None))
        intro_parts = [f"## {char_title}"]
        rarity_str = _format_beta_rarity(game.key, rarity)
        meta_bits: list[str] = []
        if game.key == "zzz":
            if element:
                meta_bits.append(f"**Attribute:** {element}")
            if role:
                meta_bits.append(f"**Specialty:** {role}")
            if rarity_str:
                meta_bits.append(f"**Rarity:** {rarity_str}")
            if attack_type:
                meta_bits.append(f"**Attack Type:** {attack_type}")
        elif game.key == "starrail":
            if element:
                meta_bits.append(f"**Element:** {element}")
            if role:
                path_lbl = f"The {role}" if role in _HSR_STANDARD_PATHS else role
                meta_bits.append(f"**Path:** {path_lbl}")
            if rarity_str:
                meta_bits.append(f"**Rarity:** {rarity_str}")
        elif game.key == "wuwa":
            if element:
                meta_bits.append(f"**Attribute:** {element}")
            if role:
                meta_bits.append(f"**Weapon:** {role}")
            if rarity_str:
                meta_bits.append(f"**Rarity:** {rarity_str}")
        else:
            if element:
                meta_bits.append(f"**Element:** {element}")
            if role:
                meta_bits.append(f"**Weapon:** {role}")
            if rarity_str:
                meta_bits.append(f"**Rarity:** {rarity_str}")
        if meta_bits:
            intro_parts.append(" | ".join(meta_bits))
        if faction:
            lbl = "Faction" if game.key == "zzz" else "Affiliation"
            intro_parts.append(f"**{lbl}:** {faction}")

        intro_parts.extend(_format_beta_stats_block(game.key, stats_lines))
        char_diff = safe_url(getattr(char, "diff_url", ""))
        clean_sub = subtext[2:].strip() if subtext.startswith("-#") else subtext
        if clean_sub:
            if char_diff and "Revision diff" in clean_sub:
                clean_sub = clean_sub.replace(
                    "Revision diff", f"[Revision diff]({char_diff})", 1
                )
                char_diff = None
            intro_parts.append(f"-# {clean_sub}")
        if char_diff:
            intro_parts.append(f"-# [Revision diff]({char_diff})")
        if overview:
            intro_parts.append("")
            intro_parts.append(overview)
        intro_str = "\n".join(intro_parts)

        eidolon_imgs = [
            u for u in (safe_url(x) for x in (getattr(char, "eidolon_images", None) or ())) if u
        ][:10]

        stream: list[tuple[str, Any]] = [("text", intro_str)]
        last_cat = None
        placed_eidolon_gallery = False
        for entry in getattr(char, "sections", ()) or ():
            cat = strip_invisible(str(getattr(entry, "category", "") or "")).strip()
            include_cat = bool(cat and cat != last_cat)
            if cat:
                last_cat = cat
            if include_cat and cat == "Eidolons" and eidolon_imgs and not placed_eidolon_gallery:
                placed_eidolon_gallery = True
                stream.append((
                    "section_gallery",
                    (_category_heading(game.key, cat, is_new=is_new_char), eidolon_imgs),
                ))
                stream.append((
                    "text",
                    _format_beta_skill_entry(game.key, entry, False, is_new=is_new_char),
                ))
            else:
                stream.append((
                    "text",
                    _format_beta_skill_entry(game.key, entry, include_cat, is_new=is_new_char),
                ))

        total_bonuses = strip_invisible(str(getattr(char, "total_stat_bonuses", "") or "")).strip()
        if total_bonuses:
            stream.append(("text", f"**Total Stat Bonuses:** {total_bonuses}"))

        mech_defs = list(getattr(char, "mechanic_defs", ()) or ())
        if mech_defs:
            m_lines = ["### Mechanic Definitions"]
            for m_name, m_desc in mech_defs:
                c_name = strip_invisible(str(m_name)).strip()
                c_desc = strip_invisible(str(m_desc)).strip()
                m_lines.append(f"* **({c_name})** {c_desc}")
            stream.append(("text", "\n".join(m_lines)))

        fresh_max_body = MAX_TEXT_TOTAL - footer_reserve - 24
        first_container_for_char = True
        idx_stream = 0
        carry_text: list[str] = []

        while first_container_for_char or idx_stream < len(stream) or carry_text:
            kids: list[dict] = []
            used_chars = footer_reserve
            if not placed_patch_header:
                kids.append(text(patch_header_str))
                used_chars += len(patch_header_str)
                placed_patch_header = True

            if first_container_for_char:
                char_msg_map[char_id] = len(raw_containers)
                img_url = safe_url(getattr(char, "image_url", None))
                if img_url:
                    kids.append(gallery([img_url]))
                first_container_for_char = False

            cur_body = ""
            while carry_text or idx_stream < len(stream):
                max_body = MAX_TEXT_TOTAL - used_chars - 24
                if carry_text:
                    nxt = carry_text[0]
                    cand = f"{cur_body}\n\n{nxt}" if cur_body else nxt
                    if len(cand) <= max_body:
                        cur_body = cand
                        carry_text.pop(0)
                        continue
                    if not cur_body:
                        head, rem = _split_beta_once(nxt, max_body)
                        cur_body = head
                        carry_text = ([rem] if rem else []) + carry_text[1:]
                    break

                kind, payload_val = stream[idx_stream]
                if kind == "section_gallery":
                    heading_str, g_urls = payload_val
                    next_txt = stream[idx_stream + 1][1] if (
                        idx_stream + 1 < len(stream) and stream[idx_stream + 1][0] == "text"
                    ) else ""
                    body_len = len(cur_body) + 2 if cur_body else 0
                    first_entry_need = (
                        len(next_txt)
                        if len(heading_str) + len(next_txt) <= fresh_max_body
                        else min(len(next_txt), 600)
                    )
                    needed_chars = len(heading_str) + first_entry_need + body_len
                    add_comps = (1 if cur_body else 0) + 2
                    if (cur_body or len(kids) > 1) and (
                        needed_chars > max_body
                        or count_components(kids) + add_comps > MAX_COMPONENTS - 4
                    ):
                        break
                    if cur_body:
                        kids.append(text(cur_body))
                        used_chars += len(cur_body)
                        cur_body = ""
                    kids.append(text(heading_str))
                    used_chars += len(heading_str)
                    kids.append(gallery(g_urls))
                    idx_stream += 1
                    continue

                nxt = str(payload_val)
                cand = f"{cur_body}\n\n{nxt}" if cur_body else nxt
                if len(cand) <= max_body:
                    cur_body = cand
                    idx_stream += 1
                elif not cur_body:
                    # Single block exceeds this container even when empty: split cleanly once.
                    head, rem = _split_beta_once(nxt, max_body)
                    cur_body = head
                    carry_text = [rem] if rem else []
                    idx_stream += 1
                    break
                elif len(nxt) <= fresh_max_body:
                    # Smart container fit: keep the entire skill/section block intact on the
                    # next container instead of stranding trailing stat or prose lines.
                    break
                elif max_body - len(cur_body) - 2 >= 900:
                    room = max_body - len(cur_body) - 2
                    head, rem = _split_beta_once(nxt, room)
                    cur_body = f"{cur_body}\n\n{head}"
                    carry_text = [rem] if rem else []
                    idx_stream += 1
                    break
                else:
                    break

            if cur_body:
                kids.append(text(cur_body))
            if kids:
                raw_containers.append(kids)

    if equipment:
        kids = []
        used_chars = footer_reserve
        if not placed_patch_header:
            kids.append(text(patch_header_str))
            used_chars += len(patch_header_str)
            placed_patch_header = True

        def _eq_display_cat(item: Any) -> str:
            c_lbl = strip_invisible(str(getattr(item, "category_label", "") or "Equipment")).strip()
            s_kind = strip_invisible(str(getattr(item, "set_kind", "") or "")).strip()
            if c_lbl == "Relics & Ornaments" and "planar ornament" in s_kind.lower():
                return "Planar Ornaments"
            return c_lbl

        cat_tags: dict[str, list[str]] = {}
        for eq in equipment:
            d_lbl = _eq_display_cat(eq)
            t_lbl = strip_invisible(str(getattr(eq, "tag", "") or "[NEW]")).strip()
            cat_tags.setdefault(d_lbl, []).append(t_lbl)

        last_eq_cat = None
        for eq in equipment:
            eq_set_kind = strip_invisible(str(getattr(eq, "set_kind", "") or "")).strip()
            display_cat = _eq_display_cat(eq)
            eq_name = strip_invisible(str(getattr(eq, "name", "") or "Unknown")).strip()
            eq_rarity = getattr(eq, "rarity", None)
            eq_sub = strip_invisible(str(getattr(eq, "sub_type", "") or "")).strip()
            eq_wclass = strip_invisible(str(getattr(eq, "weapon_class", "") or "")).strip()
            eq_parts_line = strip_invisible(str(getattr(eq, "set_parts", "") or "")).strip()
            eq_tag = strip_invisible(str(getattr(eq, "tag", "") or "[NEW]")).strip()
            eq_stats = strip_invisible(str(getattr(eq, "stats_line", "") or "")).strip()
            eq_eff_title = strip_invisible(str(getattr(eq, "effect_title", "") or "")).strip()
            eq_lines = [
                strip_invisible(str(x)).lstrip("> ").strip()
                for x in (getattr(eq, "lines", ()) or ())
                if str(x).strip()
            ]
            eq_glossary = list(getattr(eq, "glossary", ()) or ())
            raw_urls = list(getattr(eq, "image_urls", None) or ())
            eq_imgs = [u for u in (safe_url(x) for x in raw_urls) if u]
            if not eq_imgs:
                single_eq_img = safe_url(getattr(eq, "image_url", None))
                if single_eq_img:
                    eq_imgs = [single_eq_img]
            eq_imgs = eq_imgs[:10]

            include_cat = display_cat != last_eq_cat
            last_eq_cat = display_cat

            cat_header_str = ""
            if include_cat and display_cat:
                all_tags = cat_tags.get(display_cat, [])
                is_diff_cat = (
                    bool(all_tags)
                    and all(t != "[NEW]" for t in all_tags)
                    and not display_cat.lower().endswith("changes")
                )
                cat_header_str = f"## {display_cat} Changes" if is_diff_cat else f"## {display_cat}"

            badge = _equipment_type_badge(game.key, display_cat, eq_rarity, eq_wclass, eq_sub)
            eq_title = _beta_masked_title(eq_name, getattr(eq, "page_url", None))
            title_line = f"### {eq_title} ({badge})" if badge else f"### {eq_title}"

            eq_parts: list[str] = [title_line]
            if eq_set_kind:
                eq_parts.append(f"*{eq_set_kind}*")
            if eq_parts_line:
                eq_parts.append(f"*Parts: {eq_parts_line}*")
            eq_parts.extend(_format_equipment_stats_line(game.key, eq_stats, eq_sub, eq_wclass))
            eq_overview = strip_invisible(str(getattr(eq, "overview", "") or "")).strip()
            if eq_overview:
                # A revised weapon reads like a person describing it, not only like a diff.
                eq_parts.append("")
                eq_parts.append(eq_overview)
            is_weapon_eq = (
                any(k in display_cat.lower() for k in ("weapon", "w-engine", "light cone"))
                and not eq_set_kind
            )
            has_encore_ref_note = any(
                "refinements 1–5" in x.lower() for x in eq_lines if x.startswith("-#")
            )
            has_multi_tier = any(
                _EQUIP_MULTI_TIER_RE.search(x) for x in eq_lines if not x.startswith("-#")
            )
            weapon_ref_badge = ""
            if is_weapon_eq and eq_tag == "[NEW]" and not has_encore_ref_note:
                if game.key == "starrail":
                    weapon_ref_badge = "S1–S5" if has_multi_tier else "S1"
                else:
                    weapon_ref_badge = "R1–R5" if has_multi_tier else "R1"

            pending_ref_badge = ""
            if eq_eff_title:
                eq_parts.append("")
                ref_note = f" *({weapon_ref_badge})*" if weapon_ref_badge else ""
                eq_parts.append(f"**[{eq_eff_title}]{ref_note}:**")
            elif eq_lines:
                eq_parts.append("")
                pending_ref_badge = weapon_ref_badge

            has_eq_bullet = False
            for eln in eq_lines:
                if eln.startswith("-#"):
                    note_txt = eln[2:].strip()
                    if has_eq_bullet:
                        eq_parts.append(f"    * {note_txt}")
                    else:
                        eq_parts.append(f"-# {note_txt}")
                elif eln.startswith("**["):
                    has_eq_bullet = True
                    eq_parts.append(f"* {_bold_beta_numbers(eln)}")
                else:
                    has_eq_bullet = True
                    m_pc = re.match(r"^(\d+-Piece(?:\s+Set)?):\s*(.+)$", eln, re.I)
                    if m_pc and eq_tag == "[NEW]":
                        eq_parts.append(f"*{m_pc.group(1)}:*")
                        eq_parts.append(f"* **{eq_tag}** {_bold_beta_numbers(m_pc.group(2).strip())}")
                    else:
                        pfx = f"**{eq_tag}** " if eq_tag else ""
                        if pending_ref_badge:
                            pfx = f"{pfx}*({pending_ref_badge})* "
                            pending_ref_badge = ""
                        eq_parts.append(f"* {pfx}{_bold_beta_numbers(eln)}")
            for g_name, g_desc in eq_glossary:
                c_gn = strip_invisible(str(g_name)).strip()
                c_gd = _bold_beta_numbers(strip_invisible(str(g_desc)).strip())
                eq_parts.append(f"    * **({c_gn})** {c_gd}")

            eq_sources = _beta_entry_sources(eq)
            if eq_sources:
                eq_parts.append(f"-# {eq_sources}")
            eq_text_str = "\n".join(eq_parts)

            hdr_reserve = len(cat_header_str) + 4 if cat_header_str else 0
            max_eq_chars = MAX_TEXT_TOTAL - footer_reserve - 24 - hdr_reserve
            first_room = MAX_TEXT_TOTAL - used_chars - 24 - hdr_reserve
            if (
                len(kids) == 1
                and kids[0].get("content") == patch_header_str
                and len(eq_text_str) > max_eq_chars
                and first_room >= 600
            ):
                head_eq, rem_eq = _split_beta_once(eq_text_str, first_room)
                pieces = [head_eq] + (_split_beta_block(rem_eq, max_eq_chars) if rem_eq else [])
            else:
                pieces = _split_beta_block(eq_text_str, max_eq_chars)
            for piece_idx, piece in enumerate(pieces):
                piece_images = eq_imgs if piece_idx == 0 else []
                hdr = cat_header_str if piece_idx == 0 and cat_header_str else ""
                extra_len = len(piece) + (len(hdr) + 2 if hdr else 0)
                add_comps = (1 if hdr else 0) + (1 if piece_images else 0) + 1
                if kids and (
                    used_chars + extra_len + 4 > MAX_TEXT_TOTAL - 16
                    or count_components(kids) + add_comps > MAX_COMPONENTS - 4
                ):
                    raw_containers.append(kids)
                    kids = []
                    used_chars = footer_reserve
                if hdr:
                    if (
                        kids
                        and kids[-1].get("type") == 10
                        and kids[-1].get("content") != patch_header_str
                    ):
                        kids[-1] = text(kids[-1]["content"] + "\n\n" + hdr)
                        used_chars += 2 + len(hdr)
                    else:
                        kids.append(text(hdr))
                        used_chars += len(hdr)
                if piece_images:
                    kids.append(gallery(piece_images))
                if (
                    not piece_images
                    and kids
                    and kids[-1].get("type") == 10
                    and kids[-1].get("content") != patch_header_str
                ):
                    kids[-1] = text(kids[-1]["content"] + "\n\n" + piece)
                    used_chars += 2 + len(piece)
                else:
                    kids.append(text(piece))
                    used_chars += len(piece)

        if kids:
            raw_containers.append(kids)

    if not raw_containers:
        empty_note = "\n\nNo new character or equipment kit changes in this revision."
        raw_containers.append([text(patch_header_str + empty_note)])

    btn_label = "Citlali News"
    btn_url = NEWS_COMMUNITY
    btn_emoji: dict | None = BETA_FOOTER_EMOJI
    if settings and settings.community_buttons:
        b0 = settings.community_buttons[0]
        btn_label = b0.get("label") or btn_label
        btn_url = b0.get("url") or btn_url
        btn_emoji = _emoji_of(b0.get("emoji")) or btn_emoji
    footer_btn = link_button(btn_label, btn_url, btn_emoji)

    total_pages = len(raw_containers)
    payloads: list[dict] = []
    for idx, kids in enumerate(raw_containers, start=1):
        foot_str = f"-# {game.name} {beta_ver} Beta • Page {idx}/{total_pages}"
        container_kids = list(kids)
        if footer_btn:
            container_kids.append(section([foot_str], footer_btn))
        else:
            container_kids.append(text(foot_str))
        p = {
            "flags": IS_COMPONENTS_V2,
            "components": [container(container_kids, None)],
            "allowed_mentions": (
                ping_obj.allowed_mentions if (idx == 1 and not silent) else {"parse": []}
            ),
        }
        problems = validate_payload(p)
        if problems:
            raise ValueError(
                f"beta payload page {idx}/{total_pages} failed validation: {'; '.join(problems)}"
            )
        payloads.append(p)

    return payloads, char_msg_map


def beta_payloads(
    game: Game,
    patch: Any,
    settings: Settings | None = None,
    ping: Ping | None = None,
    *,
    silent: bool = False,
) -> list[dict]:
    return beta_payloads_with_map(game, patch, settings, ping, silent=silent)[0]
