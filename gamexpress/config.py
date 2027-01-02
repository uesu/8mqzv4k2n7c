"""Settings (environment) + per-game config (config/games.json).

Secrets (GitHub → Settings → Secrets):   webhook URLs, NITTER_RSS_TOKEN
Variables (GitHub → Settings → Variables): everything else — ping roles, emojis,
feature switches, instance role. Nothing in a variable is sensitive, so they are
visible/editable in one click (the "easy, intuitive" switches).
"""

from __future__ import annotations

import html
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
DEFAULT_STATE_PATH = ROOT / "state" / "state.json"

FEATURES = ("schedule", "codes", "news", "maintenance", "youtube")
DEDICATED_FEATURES = ("news", "maintenance", "youtube")
DEFAULT_OPTIONAL_GAMES = ("genshin", "starrail", "zzz", "wuwa", "hna")
ALL_MAINTENANCE_GAMES = ("genshin", "starrail", "zzz", "wuwa", "hna", "ananta")
DEFAULT_COLOR = 14922399  # the gold accent used by every reference card
MAINTENANCE_NOTE = ("※ In the event that the maintenance is extended, the dev team will issue a "
                    "follow-up notice and adjust the compensation accordingly.")

# Emojis from the reference cards (animated, from the user's server). "title" is the scroll on
# the card headline, every game; EMOJI_TITLE="none" leaves the headline bare.
DEFAULT_EMOJI = {
    "title": "ananta1:1558340472525693018",
    "youtube": "a:kurobbseventcalendar:1508619925940473966",
    "twitch": "a:hsrbbsevanescia:1508647148902813776",
    "source": "a:starwardcat:1564242587987087420",
    # 2026-11-22 codes-card layout: the animated donut opens the headline, the thinking star sits
    # on each per-code `Redeem` button (they were the 🎁 and the bare code label before).
    "redeem": "a:starwarddonut:1483083005361913959",
    "redeem_button": "a:starwardthink:1573969377038958644",
}

# Shown on every CODES card, in its own row under the codes (separated from the per-code
# Redeem links): a link to the user's own community server. Override with the variable
# COMMUNITY_BUTTONS (JSON list, max 3) — set it to "none" to switch the row off.
DEFAULT_COMMUNITY_BUTTONS = [
    {"label": "Citlali News", "url": "https://discord.gg/HyrVP9wRXu",
     "emoji": "a:starward11:1439878792653832253"},
]

DEFAULT_REDDIT = [
    # 2026-12-26 — fleet rebuilt from runner evidence (News-Express PR #204 hand-off, its
    # round 126): a GitHub-Actions runner probe of all 90 clearnet hosts in
    # redlib-org/redlib-instances/instances.txt plus the open candidates found ZERO hosts
    # answering both halves the legacy engine needs (85 of 87 failed outright — 403 / 429 /
    # 5xx / Cloudflare walls; two answer one half each). Only those two survive, seated by
    # the half they proved:
    #   * redlib.zanity.net      — POST PAGES: 200, real post title, post + comment blocks
    #                              (its `.rss` listing answers 404)
    #   * redlib.dunkelheit.org  — RSS LISTING: 200 with entries (its post pages sit behind
    #                              a Cloudflare "verify you are not a bot" wall)
    # The 27-host tiered fleet is gone, with `REDDIT_FEED_TOKEN` (Reddit switched RSS off
    # 2026-11-13, so the token authenticated nothing), the token-gated Redlib branch, the
    # listing-only tiers and the eddrit branch. The legacy engine stays opt-in only
    # (`REDDIT_LEGACY_ENABLED`); the Devvit relay is the primary listing and needs none of
    # this. Revival rule (do not weaken it): a host joins only with a runner probe showing
    # the half it is meant to serve, cited in this comment — a plausible hostname is not
    # evidence. The rich-embed proxy chain and the Arctic Shift archive stay below.
    "https://redlib.zanity.net",          # post pages — gallery/comment enrichment (`REDLIB_POST_FAST_HOSTS`)
    "https://redlib.dunkelheit.org",      # RSS listing — discovery fallback
]

DEFAULT_REDDIT_PROXIES = [
    "https://www.vxreddit.com",           # primary: oEmbed JSON + muxed video+audio `redditvideo.mp4`
    "https://embedez.com",                # secondary: `providers/search` + `proxy.embedez.com` 1080p muxed fallback
    "https://embeddit.deltandy.me",       # tertiary: v1 Mastodon JSON + v2 `discord:component-embed` (`Discordbot/2.0`)
]

DEFAULT_REDDIT_ARCHIVE = "https://arctic-shift.photon-reddit.com"

# X (Twitter) timeline fleet — a SERIAL fallback chain: the first host that answers with a
# usable own-account feed wins, so every dead member above it costs a full request and
# nothing below the winner is ever probed. Success/exhaustion is cached per account/run
# and each host is capped at two in-flight requests across accounts (XClient.timeline).
# `NITTER_INSTANCES` overrides this list wholesale.
#
# Operator-set fleet (Round 139, 2027-01-01, News-Express PR #210): exactly eleven hosts,
# in this order — the same list both monitors run. Seats 1-2 are the operator pair
# (nitter.cf, xitter.cf — never move or remove without operator sign-off); seats 3-7 are
# the rest of the 4cuck/teapawt family (one backend across .cf/.org/.net/.gq domains —
# DNS/edge spares, not independent origins); seat 8 nitter.mizuki.st and seat 9 ruf.st
# front one backend (ruf.st is its alias, not a second spare); seat 10
# nitter.miningtcup.me is armed by NITTER_RSS_TOKEN (skipped pre-request without it);
# seat 11 xcopy.uk (Round 137 runner probe: 5/5 feeds, 4/5 current, 2026-12-31 —
# superseding its 2026-10-14 rotation-5 refusal verdict).
#
# Every other host was REMOVED from the fleet, not demoted (names in the Round 139
# changelog entry). A removed host is re-added only with the operator's word and runner
# evidence. The dated rotation audit trail that led here (hot-path trials, runner
# verdicts, demotions) is preserved in docs/SOURCES.md and the test-suite ledgers
# (NITTER_SERVES_REAL_RSS / NITTER_CANNOT_ANSWER / NITTER_WALLED in tests/test_smoke.py);
# it describes original observations, not current membership.
DEFAULT_NITTER = [
    # ── leading priorities: serial, stop on first usable own-account feed ──
    "https://nitter.cf",                # proven from the runners: 6/6 handles, every run
    "https://xitter.cf",                # rotation #6 (2026-10-15): back to slot 2 -- it
                                        # ANSWERED from the runners across its whole
                                        # hot-path tenure (run #2323) and was only ever
                                        # demoted for being nitter.cf's second domain,
                                        # never for failing a probe. The rotation-5 trial
                                        # it replaces got its verdict (see the refused
                                        # tier below); the slot goes back to a measured
                                        # answerer.
    "https://nitter.gq",                # rotation #8 (2026-11-06): OPERATOR-DIRECTED
                                        # slot 3, up from batch 3. Official 4cuck/teapawt
                                        # .gq sibling (README master 2026-11-05 lists the
                                        # seven public instances; status.d420.net; 455 ms
                                        # avg, 100%, explicit scraping permission, 8/8
                                        # union + /status/<id>/rss in rotation #7). Same
                                        # seat it holds in News-Express (round 78) so both
                                        # monitors share one teapawt order.
    "https://xitter.gq",                # seat 4 (2026-12-26, News-Express PR #204):
                                        # back up from first-fallback as the outage
                                        # promotion of miningtcup ends and the gq pair
                                        # completes the 4-seat hot path. Official
                                        # 4cuck/teapawt .gq sibling (rotation #7: 450 ms
                                        # avg, 100%, 8/8 union + /status/<id>/rss).
    # ── remaining fallbacks: zero requests whenever an earlier host succeeds ──
    "https://teapaw.org",               # rotation #7 (2026-10-22): NEW. Official
                                        # 4cuck/teapawt .org sibling (548 ms avg on d420,
                                        # 100% uptime, 8/8 union + /status/<id>/rss).
                                        # Seats 5-7 order per PR #204: teapaw.org ->
                                        # teapawt.net -> teapawt.org.
    "https://teapawt.net",              # rotation #7 (2026-10-22): NEW. Official
                                        # 4cuck/teapawt .net sibling (578 ms avg on d420,
                                        # 100% uptime, 8/8 union + /status/<id>/rss).
    "https://teapawt.org",              # rotation #7 (2026-10-22): NEW, formerly head
                                        # of batch 2. Official 4cuck/teapawt .org sibling
                                        # domain of nitter.cf/xitter.cf (493 ms avg on
                                        # d420, #1 fastest, 100% uptime, explicit scraping
                                        # permission, 8/8 union + /status/<id>/rss).
                                        # Same runner-proven teapawt origin on an
                                        # independent .org TLD: zero load while .cf
                                        # answers, instant failover if .cf DNS degrades.
    "https://nitter.mizuki.st",         # rotation #8 (2026-11-06): NEW, TRIAL, tail of
                                        # batch 2 — the first non-teapawt seat. Operator
                                        # screenshots 2026-11-06 06:10 UTC+8: serves
                                        # /honkaistarrail/rss, /HonkaiNA/rss and
                                        # /Ananta_EN/rss with current entries. (Dated note:
                                        # the feeds then pointed at a sibling backend domain
                                        # that Round 139 later removed; mizuki itself is on
                                        # the operator list at seat 8.)
    "https://ruf.st",                   # owner-requested direct alias fallback after mizuki:
                                        # can survive loss of the mizuki hostname/redirect.
                                        # Same-service/edge evidence, not independent backend
                                        # proof. No token; reached only if prior feeds fail.
    "https://nitter.miningtcup.me",     # seat 10 (2026-12-26, News-Express PR #204):
                                        # independent armed answerer (6/6 in run
                                        # #2323), back down from the outage-recheck seat 4
                                        # promotion, ahead of xcopy.uk at seat 11.
                                        # Token mapping unchanged (`NITTER_RSS_TOKEN`);
                                        # missing token skips without a request. It no
                                        # longer unlocks any Redlib host — the token-gated
                                        # Redlib branch is deleted with `REDDIT_FEED_TOKEN`.
    "https://xcopy.uk",                 # seat 11 (2027-01-01, News-Express Round 138
                                        # hand-off): PROMOTED from the runner-refused
                                        # tier on the Round 137 runner probe (2026-12-31,
                                        # the engine's own fetch_working_feed: 5/5 feeds,
                                        # 4/5 current — the only host of 12 that served
                                        # that runner). This supersedes, not deletes, the
                                        # rotation-5 verdict recorded at its old seat:
                                        # HTTP 403 on all 6 handles in four post-merge
                                        # runs (#2662-#2665, 2026-10-14, four Azure
                                        # regions, 24/24) with a clean body off-runner.
                                        # Independent host (neither teapawt nor the
                                        # mizuki/ruf backend).
]

# Single-tweet by-id mirrors (one fleet file, beside DEFAULT_NITTER). Single-tweet lookups ask
# nitter.cf first. xitter.cf, teapawt.org, teapaw.org, teapawt.net, xitter.gq and nitter.gq are
# the same 4cuck/teapawt backend across .cf/.org/.net/.gq domains on status.d420.net, so they
# follow in order for zero-API DNS/edge failover. All seven serve a per-status RSS feed
# (…/<account>/status/<id>/rss) reaching back weeks: nitter.cf resolved ZZZ 3.2's post from
# 2026-08-24 on 2026-10-09, and all seven resolved Genshin 7.2's announcement
# (2112755760107081755) live on 2026-10-22. Explicit tuple, not derived by filtering
# DEFAULT_NITTER, so the by-id order does not change when the timeline fleet is re-ranked;
# guarded by tests to stay inside DEFAULT_NITTER.
STATUS_MIRRORS = (
    "https://nitter.cf",
    "https://xitter.cf",
    "https://teapawt.org",
    "https://teapaw.org",
    "https://teapawt.net",
    "https://xitter.gq",
    "https://nitter.gq",
)
# (One fallback left with the Round 139 fleet removal — fallbacks stay inside DEFAULT_NITTER.)
# Independent-origin by-id fallbacks, tried only after the teapawt seven under the same
# per-run STATUS_FAIL_LIMIT budget (sources/twitter.py), so one teapawt outage cannot empty
# the by-id path. miningtcup is token-armed there (skipped without NITTER_RSS_TOKEN); the
# rest need no token. By-id only — this tier never enters the timeline hot path.
STATUS_MIRROR_FALLBACKS = (
    "https://nitter.miningtcup.me",
    "https://nitter.mizuki.st",
    "https://xcopy.uk",
)


# --------------------------------------------------------------------------- env helpers
def _env(env: Mapping[str, str], name: str, default: str = "") -> str:
    v = env.get(name)
    return default if v is None else str(v).strip()


def _bool(env, name, default=False) -> bool:
    v = _env(env, name, "")
    if v == "":
        return default
    return v.lower() in ("1", "true", "yes", "on", "y")


def _int(env, name, default: int) -> int:
    try:
        return int(_env(env, name, str(default)) or default)
    except ValueError:
        return default


def slug(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", key).upper()


def parse_emoji(value: str | None) -> dict | None:
    """'a:name:123' | 'name:123' | '<a:name:123>' | '<:name:123>' | unicode | '' / 'none'."""
    if value is None:
        return None
    v = html.unescape(value).strip()
    if not v or v.lower() in ("none", "off", "0", "false"):
        return None
    # The animated marker needs its own colon ('a:name:id'). A plain 'name:id' whose name
    # happens to start with 'a' is a STATIC emoji: 'ananta1:1558…' is <:ananta1:…>, never an
    # animated <:nanta1:…>.
    m = re.fullmatch(r"<?(a):([A-Za-z0-9_~]{1,32}):(\d{15,25})>?", v)
    if m:
        return {"id": m.group(3), "name": m.group(2), "animated": True}
    m = re.fullmatch(r"<?:?([A-Za-z0-9_~]{1,32}):(\d{15,25})>?", v)
    if m:
        return {"id": m.group(2), "name": m.group(1)}
    return {"name": v[:8]}  # unicode emoji


@dataclass
class Ping:
    """Resolved mention for one card. Empty = no ping (the 'optional ping' toggle)."""
    roles: list[str] = field(default_factory=list)
    everyone: bool = False
    here: bool = False

    @property
    def text(self) -> str:
        parts = [f"<@&{r}>" for r in self.roles]
        if self.everyone:
            parts.insert(0, "@everyone")
        if self.here:
            parts.insert(0, "@here")
        return " ".join(parts)

    @property
    def allowed_mentions(self) -> dict:
        # Never lets anything ping except exactly what was configured.
        am: dict[str, Any] = {"parse": []}
        if self.everyone or self.here:
            am["parse"] = ["everyone"]
        if self.roles:
            am["roles"] = self.roles[:100]
        return am

    def __bool__(self) -> bool:
        return bool(self.roles or self.everyone or self.here)


def parse_ping(value: str) -> Ping | None:
    """None = inherit (unset); Ping() = explicit no-ping ('none'/'off')."""
    v = html.unescape(value or "").strip()
    if v == "":
        return None
    if v.lower() in ("none", "off", "no", "false", "0", "-"):
        return Ping()
    p = Ping()
    for tok in re.split(r"[,\s]+", v):
        t = tok.strip().lstrip("<@&").rstrip(">")
        if not t:
            continue
        if t.lower() in ("everyone", "@everyone"):
            p.everyone = True
        elif t.lower() in ("here", "@here"):
            p.here = True
        elif t.isdigit() and 15 <= len(t) <= 25:
            p.roles.append(t)
    return p


# --------------------------------------------------------------------------- settings
@dataclass
class Settings:
    env: Mapping[str, str]
    features: set[str]
    games_filter: set[str]
    dry_run: bool
    bootstrap_post: bool
    edit_on_update: bool
    post_on_maintenance: bool
    lookback_hours: int
    x_enabled: bool
    nitter_instances: list[str]
    nitter_token: str
    instance_name: str
    instance_role: str          # primary | standby
    peer_state_url: str
    failover_after_min: int
    heartbeat_min: int
    state_path: Path
    extra_buttons: list[dict]
    community_buttons: list[dict]
    codes_thumbnail: str        # CODES_THUMBNAIL — artwork beside the codes headline ("" = game icon)
    codes_media: str            # CODES_MEDIA — full-width picture under the codes ("" = none)
    emoji: dict[str, dict | None]
    show_legend: bool
    repost: str
    http_timeout: int
    no_ping: bool = False              # NO_PING=1 -> never ping (test runs)
    force_webhook: str = ""            # FORCE_WEBHOOK -> every card goes to ONE channel (test channel)
    test_mode: bool = False            # TEST_MODE=1 -> post current items, mark cards as TEST (never commit)
    enable_games: set[str] = field(default_factory=set)   # ENABLE_GAMES=hna,ananta -> switch on prepared games
    aliases: dict[str, list[str]] = field(default_factory=dict)   # game key -> extra env-name slugs (GI, HSR…)
    countdown_estimates: bool = True   # COUNTDOWN_ESTIMATES=0 -> never fill times from countdown sites
    program_media: bool = True         # PROGRAM_MEDIA=0 -> never look an announcement up on the news page
    banner_feed: bool = True           # BANNER_FEED=0 -> never fill banner lineups from hub.json
    banner_search: bool = True         # BANNER_SEARCH=0 -> never look up banner notices by title
    banner_calendar: bool = True       # BANNER_CALENDAR=0 -> never read the official calendar (api.ennead.cc) for banner names
    gacha_wiki: bool = True            # GACHA_WIKI=0 -> never fill banner lineups from the game wikis
    reddit_enabled: bool = True
    reddit_legacy_enabled: bool = False  # explicit opt-in only; Devvit stays independent
    reddit_instances: list[str] = field(default_factory=lambda: list(DEFAULT_REDDIT))
    reddit_proxies: list[str] = field(default_factory=lambda: list(DEFAULT_REDDIT_PROXIES))
    # Devvit relay intake reader (2026-11-02): the primary Reddit listing; the redlib /
    # reddit.com chain is disabled unless REDDIT_LEGACY_ENABLED=on.
    intake_reader: str = "primary"      # primary | shadow | off
    discord_bot_token: str = ""          # secret DISCORD_BOT_TOKEN (relay reader + optional guild events)
    discord_guild_id: str = ""           # secret DISCORD_GUILD_ID (optional YouTube scheduled events)
    youtube_events_enabled: bool = True  # YOUTUBE_EVENTS_ENABLED=0 -> disable YouTube Discord scheduled events
    intake_channel_id: str = ""          # Variable INTAKE_CHANNEL_ID (the intake channel)
    intake_stale_seconds: int = 1800
    intake_lookback_seconds: int = 21600
    # A healthy relay that already lists another target of the same kind is the listing even for a
    # target with no record in the window: absence in a 5-minute relay is "quiet", not "missing",
    # so the fleet is not contacted for it (News-Express round 105 semantics). Off by default: a
    # relay that does not poll one of this engine's targets would turn a real miss into silence.
    intake_quiet_targets: bool = False

    news_enabled: bool = False
    news_games: set[str] = field(default_factory=set)
    news_group_long_strips: bool = False
    news_timestamps: bool = False
    news_expand_full: bool = False
    news_expand_max_pages: int = 12
    news_expand_max_chars: int = 120000
    news_expand_max_media: int = 120
    news_reveal_ping: bool = False
    news_media_heal: bool = True
    news_media_heal_delay: int = 6
    maintenance_enabled: bool = False
    maintenance_games: set[str] = field(default_factory=set)

    # -- routing ---------------------------------------------------------------
    def _game_slugs(self, game_key: str) -> list[str]:
        out = [slug(game_key)]
        for a in self.aliases.get(game_key, []):
            if slug(a) not in out:
                out.append(slug(a))
        return out

    def webhook_source(self, feature: str, game_key: str) -> tuple[str, str | None]:
        """(secret name, url). Order: FORCE_WEBHOOK (test channel) > DISCORD_WEBHOOK_<FEATURE>_<GAME>
        (the game key, or its short name: CODES_GENSHIN / CODES_GI, CODES_STARRAIL / CODES_HSR …)
        > DISCORD_WEBHOOK_<FEATURE> > DISCORD_WEBHOOK_URL."""
        if feature not in FEATURES:
            return "", None
        if feature == "youtube":
            name = f"DISCORD_WEBHOOK_YOUTUBE_{slug(game_key)}"
            value = _env(self.env, name)
            return (name, value) if value else ("", None)
        if self.force_webhook and feature not in DEDICATED_FEATURES:
            return "FORCE_WEBHOOK", self.force_webhook
        # These games share their own news channels for codes, not a generic catch-all.
        # A dedicated code route remains an explicit per-game override.
        if feature == "codes" and game_key in {"nte", "endfield", "silverpalace"}:
            for name in (f"DISCORD_WEBHOOK_CODES_{slug(game_key)}", f"DISCORD_WEBHOOK_NEWS_{slug(game_key)}"):
                if value := _env(self.env, name):
                    return name, value
            return "", None
        f = slug(feature)
        names = [f"DISCORD_WEBHOOK_{f}_{g}" for g in self._game_slugs(game_key)]
        # Dedicated features never inherit a generic catch-all channel.
        if feature not in DEDICATED_FEATURES:
            names += [f"DISCORD_WEBHOOK_{f}", "DISCORD_WEBHOOK_URL"]
        for name in names:
            v = _env(self.env, name)
            if v:
                return name, v
        return "", None

    def webhook(self, feature: str, game_key: str) -> str | None:
        return self.webhook_source(feature, game_key)[1]

    def mirror_webhook_source(self, feature: str, game_key: str) -> tuple[str, str | None]:
        """(secret name, url) for the OPTIONAL second copy of a card — the game's own channel.

        Order: DISCORD_WEBHOOK_<FEATURE>_MIRROR_<GAME> > DISCORD_WEBHOOK_<FEATURE>_MIRROR.
        NTE, Endfield and Silver Palace schedule mirrors require their own game-specific secret instead.

        Deliberately NOT routed through webhook_source(). That chain ends at
        DISCORD_WEBHOOK_URL, and an unset mirror has to mean "do not fan out" — never "fall
        back to the catch-all". Otherwise the day DISCORD_WEBHOOK_URL is filled in, every
        card would silently start arriving twice in that one channel.

        FORCE_WEBHOOK (the test channel) switches the fan-out off entirely: it already
        redirects the primary card, so a second copy must not leak into a real game channel.
        """
        if feature not in FEATURES or self.force_webhook or feature in DEDICATED_FEATURES:
            return "", None
        f = slug(feature)
        names = [f"DISCORD_WEBHOOK_{f}_MIRROR_{g}" for g in self._game_slugs(game_key)]
        # New games must never inherit a shared mirror intended for another channel.
        if feature != "schedule" or game_key not in {"nte", "endfield", "silverpalace"}:
            names.append(f"DISCORD_WEBHOOK_{f}_MIRROR")
        for name in names:
            v = _env(self.env, name)
            if v:
                return name, v
        return "", None

    def expected_webhook_names(self, feature: str, game_key: str) -> str:
        f = slug(feature)
        if feature == "codes" and game_key in {"nte", "endfield", "silverpalace"}:
            return f"DISCORD_WEBHOOK_CODES_{slug(game_key)} (or DISCORD_WEBHOOK_NEWS_{slug(game_key)})"
        if feature in DEDICATED_FEATURES:
            return f"DISCORD_WEBHOOK_{f}_{slug(game_key)}"
        return f"DISCORD_WEBHOOK_{f}_{slug(game_key)} (or DISCORD_WEBHOOK_{f})"

    def ping(self, feature: str, game_key: str) -> Ping:
        """One shared ping per schedule/codes/maintenance/live feature, not per game.

        Schedule/codes retain PING_ROLE_ID fallback; maintenance/live are opt-in.
        Legacy game-suffixed variables for these features are ignored (including
        aliases and per-game mute values). Other features retain their resolution.
        'none' = explicit off. NO_PING=1 (test runs) silences everything.
        """
        if self.no_ping or feature not in (*FEATURES, "servers_live"):
            return Ping()
        f = slug(feature)
        shared = feature in ("schedule", "codes", "maintenance", "servers_live")
        names = [] if shared else [f"PING_{f}_{g}" for g in self._game_slugs(game_key)]
        names.append(f"PING_{f}")
        if feature not in ("maintenance", "servers_live"):
            names.append("PING_ROLE_ID")
        for name in names:
            p = parse_ping(_env(self.env, name))
            if p is not None:
                return p
        return Ping()

    def reveal_ping(self, game_key: str, *, allowed: bool = True) -> Ping:
        """Opt-in new-character reveal ping: one switch and one role list for the games that take it.

        Exactly two settings exist - `NEWS_REVEAL_PING=1` turns it on and `PING_NEWS_REVEAL`
        carries the role(s). It never inherits `PING_ROLE_ID` or `PING_NEWS`, so enabling it cannot
        mute, move or widen an existing ping.

        `allowed` is the per-game switch (`Game.reveal_ping` from games.json). Wuthering Waves is
        off: its official site repeats the reveal the twitter/X pipeline already delivers as a card,
        and that pipeline has no reveal ping of its own yet, so Feature 3 was the only thing pinging
        a WW reveal for a game whose announcement arrives somewhere else. The caller passes the
        game's own flag; keep it that way rather than hardcoding a game key here.
        """
        del game_key  # one configuration covers every game that takes it; uniform call site
        if self.no_ping or not self.news_reveal_ping or not allowed:
            return Ping()
        return parse_ping(_env(self.env, "PING_NEWS_REVEAL")) or Ping()


def _off_to_empty(value: str) -> str:
    """'none' / 'off' / '-' switch a URL setting off explicitly (an empty value would be
    re-filled from the GE_VARS_JSON catch-all)."""
    return "" if value.strip().lower() in ("none", "off", "-", "no", "false", "0") else value


def _merge_json_blobs(env: dict) -> None:
    """Merge non-secret variable JSON and legacy tool/local secret JSON.

    Monitor workflows now bind runtime credentials explicitly, not via all-secrets
    serialization. Keep legacy callers compatible; non-empty direct env wins.
    """
    for blob in ("GE_SECRETS_JSON", "GE_VARS_JSON"):
        raw = env.pop(blob, "")
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for k, v in (data or {}).items():
            if isinstance(k, str) and k.isupper() and not str(env.get(k, "")).strip():
                env[k] = str(v)


def _buttons_env(env: Mapping[str, str], name: str, limit: int = 3) -> list[dict]:
    """EXTRA_BUTTONS / COMMUNITY_BUTTONS = JSON list of {label,url[,emoji]}; bad JSON -> []."""
    raw = _env(env, name)
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return [b for b in parsed if isinstance(b, dict) and b.get("url") and b.get("label")][:limit]


def _game_set_env(
    env: Mapping[str, str],
    name: str,
    aliases: Mapping[str, list[str]],
    default: tuple[str, ...] = DEFAULT_OPTIONAL_GAMES,
    all_games: tuple[str, ...] = DEFAULT_OPTIONAL_GAMES,
) -> set[str]:
    raw = _env(env, name)
    if not raw:
        return set(default)
    reverse = {a.lower(): key for key, vals in aliases.items() for a in vals}
    tokens = [g.strip().lower() for g in raw.split(",") if g.strip()]
    if not tokens:
        return set(default)
    if len(tokens) == 1 and tokens[0] in ("none", "off", "0", "-"):
        return set()
    out: set[str] = set()
    for tok in tokens:
        if tok == "all":
            out.update(all_games)
        else:
            out.add(reverse.get(tok, tok))
    return out


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    _merge_json_blobs(env)
    feats_raw = _env(env, "ENABLED_FEATURES", "schedule,codes").lower()
    only = _env(env, "ONLY", "").lower()
    standby = feats_raw in ("none", "off", "standby", "0")
    if standby:
        features: set[str] = set()
    else:
        features = {f.strip() for f in feats_raw.split(",") if f.strip() in FEATURES}
    # Mature features are ON unless switched off: NEWS_ENABLED=0 / MAINTENANCE_ENABLED=0 are
    # the opt-OUTs, and ENABLED_FEATURES=none still pauses everything (standby above).
    features.discard("news")
    features.discard("maintenance")
    if not standby and _bool(env, "NEWS_ENABLED", True):
        features.add("news")
    if not standby and _bool(env, "MAINTENANCE_ENABLED", True):
        features.add("maintenance")
    # Independent opt-out wins even over an explicit ENABLED_FEATURES/ONLY selector.
    features.discard("youtube")
    if not standby and _bool(env, "YOUTUBE_ENABLED", True):
        features.add("youtube")
    if only:
        only_set = {f.strip() for f in only.split(",") if f.strip() in FEATURES}
        features &= only_set
    news_enabled = "news" in features
    maintenance_enabled = "maintenance" in features
    aliases = _game_aliases()
    games_filter = {g.strip().lower() for g in (_env(env, "GAMES") + "," + _env(env, "GAME")).split(",")
                    if g.strip()}
    nitter = [u.strip().rstrip("/") for u in _env(env, "NITTER_INSTANCES").split(",") if u.strip()]
    reddit = [u.strip().rstrip("/") for u in _env(env, "REDDIT_INSTANCES").split(",") if u.strip()]
    reddit_proxies = [u.strip().rstrip("/") for u in _env(env, "REDDIT_PROXIES").split(",") if u.strip()]
    extra = _buttons_env(env, "EXTRA_BUTTONS", 3)
    community = _buttons_env(env, "COMMUNITY_BUTTONS") or list(DEFAULT_COMMUNITY_BUTTONS)
    if _env(env, "COMMUNITY_BUTTONS", "").strip().lower() in ("none", "off", "-", "0", "false"):
        community = []
    emoji = {k: parse_emoji(_env(env, f"EMOJI_{k.upper()}", v) or v) for k, v in DEFAULT_EMOJI.items()}
    # CODES_THUMBNAIL / CODES_MEDIA: the two pictures on every codes card — the small one beside the
    # headline and the full-width one under the codes (the design's own GIFs). Only an absolute
    # http(s) URL is accepted; anything else is dropped, so a typo can never reach Discord and get
    # the whole card rejected. A per-game `codes.thumbnail` / `codes.media` wins over them.
    def _picture(name: str) -> str:
        url = _env(env, name).strip()
        return url if url.lower().startswith(("http://", "https://")) else ""

    codes_art, codes_pic = _picture("CODES_THUMBNAIL"), _picture("CODES_MEDIA")
    state_path = Path(_env(env, "STATE_PATH")) if _env(env, "STATE_PATH") else DEFAULT_STATE_PATH
    return Settings(
        env=env,
        features=features,
        games_filter=games_filter,
        dry_run=_bool(env, "DRY_RUN"),
        bootstrap_post=_bool(env, "BOOTSTRAP_POST"),
        edit_on_update=_bool(env, "EDIT_ON_UPDATE", True),
        post_on_maintenance=_bool(env, "POST_ON_MAINTENANCE_NOTICE", True),
        lookback_hours=_int(env, "LOOKBACK_HOURS", 72),
        x_enabled=_bool(env, "X_ENABLED", True),
        nitter_instances=nitter or list(DEFAULT_NITTER),
        nitter_token=_env(env, "NITTER_RSS_TOKEN"),
        instance_name=_env(env, "INSTANCE_NAME", "alpha") or "alpha",
        instance_role=(_env(env, "INSTANCE_ROLE", "primary") or "primary").lower(),
        peer_state_url=_off_to_empty(_env(env, "PEER_STATE_URL")),
        failover_after_min=_int(env, "FAILOVER_AFTER_MINUTES", 90),
        heartbeat_min=max(5, _int(env, "HEARTBEAT_MINUTES", 1440)),
        state_path=state_path,
        extra_buttons=extra,
        community_buttons=community,
        codes_thumbnail=codes_art,
        codes_media=codes_pic,
        emoji=emoji,
        countdown_estimates=_bool(env, "COUNTDOWN_ESTIMATES", True),
        program_media=_bool(env, "PROGRAM_MEDIA", True),
        banner_feed=_bool(env, "BANNER_FEED", True),
        banner_search=_bool(env, "BANNER_SEARCH", True),
        banner_calendar=_bool(env, "BANNER_CALENDAR", True),
        gacha_wiki=_bool(env, "GACHA_WIKI", True),
        reddit_enabled=_bool(env, "REDDIT_ENABLED", True),
        reddit_legacy_enabled=_bool(env, "REDDIT_LEGACY_ENABLED"),
        reddit_instances=reddit or list(DEFAULT_REDDIT),
        reddit_proxies=reddit_proxies or list(DEFAULT_REDDIT_PROXIES),
        intake_reader=(_env(env, "INTAKE_READER").lower() if _env(env, "INTAKE_READER").lower()
                       in ("primary", "shadow", "off") else "primary"),
        discord_bot_token=_env(env, "DISCORD_BOT_TOKEN"),
        discord_guild_id=_off_to_empty(_env(env, "DISCORD_GUILD_ID")),
        youtube_events_enabled=_bool(env, "YOUTUBE_EVENTS_ENABLED", True),
        intake_channel_id=re.sub(r"\D", "", _env(env, "INTAKE_CHANNEL_ID")),
        intake_stale_seconds=max(60, _int(env, "INTAKE_STALE_SECONDS", 1800)),
        intake_lookback_seconds=max(600, _int(env, "INTAKE_LOOKBACK_SECONDS", 21600)),
        intake_quiet_targets=_bool(env, "INTAKE_QUIET_TARGETS"),
        show_legend=_bool(env, "SHOW_LEGEND", True),
        repost=_env(env, "REPOST").replace(" ", "").lower(),
        http_timeout=_int(env, "HTTP_TIMEOUT", 20),
        no_ping=_bool(env, "NO_PING"),
        force_webhook=_env(env, "FORCE_WEBHOOK"),
        test_mode=_bool(env, "TEST_MODE"),
        enable_games={g.strip().lower() for g in _env(env, "ENABLE_GAMES").split(",") if g.strip()},
        aliases=aliases,
        news_enabled=news_enabled,
        news_games=_game_set_env(env, "NEWS_GAMES", aliases),
        news_group_long_strips=_bool(env, "NEWS_GROUP_LONG_STRIPS", False),
        news_timestamps=_bool(env, "NEWS_TIMESTAMPS", False),
        news_expand_full=_bool(env, "NEWS_EXPAND_FULL", False),
        news_expand_max_pages=max(1, _int(env, "NEWS_EXPAND_MAX_PAGES", 12)),
        news_expand_max_chars=max(1, _int(env, "NEWS_EXPAND_MAX_CHARS", 120000)),
        news_expand_max_media=max(1, _int(env, "NEWS_EXPAND_MAX_MEDIA", 120)),
        news_reveal_ping=_bool(env, "NEWS_REVEAL_PING", False),
        news_media_heal=_bool(env, "NEWS_MEDIA_HEAL", True),
        news_media_heal_delay=min(60, max(0, _int(env, "NEWS_MEDIA_HEAL_DELAY", 6))),
        maintenance_enabled=maintenance_enabled,
        maintenance_games=_game_set_env(
            env, "MAINTENANCE_GAMES", aliases, default=(), all_games=ALL_MAINTENANCE_GAMES
        ),
    )


def _game_aliases() -> dict[str, list[str]]:
    """key -> [SHORT] from config/games.json, so DISCORD_WEBHOOK_CODES_HSR works like
    DISCORD_WEBHOOK_CODES_STARRAIL. Ping settings for Features 1/2/4 are shared,
    not game-aliased."""
    try:
        raw = json.loads((CONFIG_DIR / "games.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, list[str]] = {}
    for key, g in (raw.get("games") or {}).items():
        if key.startswith("_") or not isinstance(g, dict):
            continue
        names = [g.get("short", "")] + list(g.get("aliases") or [])
        out[key] = [n for n in names if n and slug(n) != slug(key)]
    return out


# --------------------------------------------------------------------------- games
@dataclass
class CardStyle:
    title: str = "{game} Version {version} {program}"
    maintenance_heading: str = "Maintenance Details"
    maintenance_style: str = "start_end"      # start_end | range (WW)
    maintenance_first: bool = False           # WW: maintenance block before banners
    four_star_summary: bool = False           # WW: '※ 4 Star Characters:' summary line
    four_star_label: str = "4 Star Characters"
    """Heading of the per-phase 4★ line.

    ZZZ overrides it with '4 Star Characters (Default)': its A-Rank rate-ups are
    player-customisable ("Custom Search", HoYoLAB post 46015688), so the list the wiki
    documents is the DEFAULT line-up, not a guarantee."""
    banners_url: str = ""                     # GI: banner heading links to lunaris.moe/banners
    show_banners: bool = True                 # ANANTA is not a character gacha -> False
    note: str = MAINTENANCE_NOTE


WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


@lru_cache(maxsize=16)
def _fixed_tz(offset_h: float) -> timezone:
    """One shared tzinfo per offset — these are rebuilt on every card render otherwise."""
    return timezone(timedelta(hours=offset_h))


def _weekday(value, default: int | None = None) -> int | None:
    """Accept 'Wed' / 'wednesday' / 2. Anything else -> default (never raises)."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if 0 <= value <= 6 else default
    if isinstance(value, str):
        return WEEKDAYS.get(value.strip()[:3].lower(), default)
    return default


def _hhmm(value, default: tuple[int, int] | None = None) -> tuple[int, int] | None:
    """Accept 'HH:MM' -> (hour, minute). Anything malformed -> default (never raises)."""
    if not isinstance(value, str) or ":" not in value:
        return default
    hh, _, mm = value.strip().partition(":")
    try:
        h, m = int(hh), int(mm)
    except ValueError:
        return default
    return (h, m) if 0 <= h <= 23 and 0 <= m <= 59 else default


@dataclass(frozen=True)
class Cadence:
    """Per-game release rhythm, used ONLY to speculate when no live source has spoken yet.

    Every field is a cold-start fallback measured from that game's published history. Once this
    installation has seen two or more real maintenance notices, the observed median gap and the
    observed modal weekday replace `days` and `maint_weekday` (see schedule.predict_cycle). A
    speculated timestamp is always written at PRIORITY["pattern"], the lowest tier, so any real
    source replaces it on the next run.
    """
    days: float = 42.0                      # median gap between maintenance starts
    maint_weekday: int = 2                  # 0=Mon .. 6=Sun; the day maintenance usually starts
    maint_time: tuple[int, int] = (6, 0)    # local wall clock of the maintenance start
    maint_hours: float = 5.0                # typical downtime
    program_weekday: int = 4                # special program / livestream day
    program_time: tuple[int, int] = (20, 0)
    program_lead_days: int = 12             # days before maintenance, before snapping to the weekday
    tz_offset_h: float = 8.0                # publisher clock; UTC+8 for HoYoverse and Kuro
    confidence: str = "low"                 # high | medium | low — how often the backtest was exact
    anchor_version: str = ""                # last known real cycle, used when state has no history
    anchor_ts: int = 0

    @property
    def tz(self) -> timezone:
        return _fixed_tz(self.tz_offset_h)


def _cadence(raw) -> Cadence | None:
    """Build a Cadence from games.json. Returns None when the game declares no rhythm."""
    if not isinstance(raw, dict) or not raw:
        return None
    base = Cadence()
    try:
        days = float(raw.get("days", base.days))
        hours = float(raw.get("maint_hours", base.maint_hours))
        lead = int(raw.get("program_lead_days", base.program_lead_days))
        tz_h = float(raw.get("tz_offset_h", base.tz_offset_h))
    except (TypeError, ValueError):
        return None
    if not 1 <= days <= 365 or not 0 < hours <= 72 or not 0 <= lead <= 90 or not -14 <= tz_h <= 14:
        return None
    anchor = raw.get("anchor_ts") or 0
    try:
        anchor = int(anchor)
    except (TypeError, ValueError):
        anchor = 0
    return Cadence(
        days=days,
        maint_weekday=_weekday(raw.get("maint_weekday"), base.maint_weekday),
        maint_time=_hhmm(raw.get("maint_time"), base.maint_time),
        maint_hours=hours,
        program_weekday=_weekday(raw.get("program_weekday"), base.program_weekday),
        program_time=_hhmm(raw.get("program_time"), base.program_time),
        program_lead_days=lead,
        tz_offset_h=tz_h,
        confidence=str(raw.get("confidence") or base.confidence).lower(),
        anchor_version=str(raw.get("anchor_version") or ""),
        anchor_ts=anchor if anchor > 0 else 0,
    )


@dataclass
class Game:
    key: str
    name: str
    short: str
    enabled: bool
    color: int
    # False = announced but not out yet. Separate from `enabled`: a pre-release game is still
    # monitored for announcements, it just has no real codes to fetch, so the test bench checks
    # its card with sample data (`test-card --unlaunched`, see __main__.sample_payloads).
    released: bool = True
    prelaunch_program_identity: bool = False  # experimental unnumbered HNA/ANANTA program tracking
    icon: str = ""
    hoyolab_gid: int | None = None
    c3kay_feed: str = ""
    launcher: dict = field(default_factory=dict)
    x_accounts: list[str] = field(default_factory=list)
    subreddits: list[str] = field(default_factory=list)
    reddit_official: list[str] = field(default_factory=list)
    kuro_news: bool = False
    # Steam appid for the publisher's own Steam channel (ISteamNews, key-less). Optional
    # bounded schedule source; None = the game has no Steam app configured.
    steam_appid: int | None = None
    # Feature-3 site reader module under gamexpress.sources/ for games with neither a
    # HoYoLAB gid nor a Kuro feed (e.g. "nte_candidate"); resolved by news_reader_module().
    news_reader: str = ""
    program_label: str = "Special Program"
    program_patterns: list[str] = field(default_factory=lambda: ["special program"])
    banner_patterns: list[str] = field(default_factory=list)
    banner_titles: list[str] = field(default_factory=list)   # title templates, {v} = version, {p} = phase I/II
    official_uid: int | None = None      # the game's official HoYoLAB account (reposts are not announcements)
    youtube: str = ""
    twitch: str = ""
    news_url: str = ""                 # official news page: archives every announcement + its key art
    program_feeds: list[str] = field(default_factory=list)   # RSS/Atom mirrors of that news list
    card: CardStyle = field(default_factory=CardStyle)
    codes: dict = field(default_factory=dict)
    note: str = ""
    four_star_count: int | None = None   # rate-up 4★ per banner phase (GI/HSR/WW 3, ZZZ 2); other counts -> TBA
    auto_enable_on: str = ""             # YYYY-MM-DD: a prepared game switches itself on at launch
    cadence: Cadence | None = None       # release rhythm; None = never speculate for this game
    # Feature 3 opt-in character-reveal ping: one switch (`NEWS_REVEAL_PING`) and one role list
    # (`PING_NEWS_REVEAL`) cover every game, but a game can be excluded from it in games.json.
    # Wuthering Waves is off (2026-11-18): its official site repeats the `Stars Intertwined` /
    # `Profile Reveal` posts the twitter/X pipeline already delivers as a card, and that pipeline
    # has no reveal ping yet, so the mention does not belong on Feature 3.
    reveal_ping: bool = True
    reviewed_display_versions: dict[str, str] = field(default_factory=dict)  # display only, never identity

    @property
    def redeem_url(self) -> str:
        return self.codes.get("redeem_url", "")


def load_games(path: Path | None = None) -> dict[str, Game]:
    path = path or (CONFIG_DIR / "games.json")
    raw = json.loads(path.read_text(encoding="utf-8"))
    defaults = raw.get("defaults", {})
    games: dict[str, Game] = {}
    for key, g in (raw.get("games") or {}).items():
        if key.startswith("_"):
            continue
        card_raw = {**defaults.get("card", {}), **g.get("card", {})}
        card = CardStyle(**{k: v for k, v in card_raw.items() if k in CardStyle.__dataclass_fields__})
        hl = g.get("hoyolab") or {}
        rd = g.get("reddit") or {}
        st = g.get("steam") or {}
        raw_display = g.get("reviewed_display_versions")
        # Explicit reviewed exact name→number labels only; never infer a future number.
        # Malformed or excessive config fails closed to the publisher's name. Endfield
        # keys its launch identities by patch name; NTE's registry is the same memory
        # for its titled versions (the name is the patch's identity, 1.0→current).
        display = {}
        if key in ("endfield", "nte", "silverpalace") and isinstance(raw_display, dict) and len(raw_display) <= 32:
            display = {name: number for name, number in raw_display.items()
                       if isinstance(name, str) and 2 <= len(name) <= 80 and name == name.strip()
                       and not any(ch in name for ch in "\r\n[]") and isinstance(number, str)
                       and re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}(?:\.[0-9]{1,3})?", number)}
        games[key] = Game(
            key=key,
            name=g["name"],
            short=g.get("short", key.upper()),
            enabled=bool(g.get("enabled", True)),
            released=bool(g.get("released", True)),
            prelaunch_program_identity=g.get("prelaunch_program_identity") is True,
            reviewed_display_versions=display,
            color=int(g.get("color", defaults.get("color", DEFAULT_COLOR))),
            icon=g.get("icon", ""),
            hoyolab_gid=hl.get("gid"),
            c3kay_feed=hl.get("c3kay", ""),
            launcher=g.get("launcher") or {},
            x_accounts=list(g.get("x_accounts") or []),
            subreddits=list(rd.get("subreddits") or []),
            reddit_official=list(rd.get("official") or []),
            kuro_news=bool(g.get("kuro_news", False)),
            steam_appid=(int(st["appid"]) if st.get("appid") else None),
            news_reader=str(g.get("news_reader", "") or ""),
            program_label=g.get("program_label", "Special Program"),
            program_patterns=list(g.get("program_patterns") or ["special program"]),
            banner_patterns=list(g.get("banner_patterns") or []),
            banner_titles=list(g.get("banner_titles") or []),
            official_uid=(int(hl["official_uid"]) if hl.get("official_uid") else None),
            youtube=g.get("youtube", ""),
            twitch=g.get("twitch", ""),
            news_url=g.get("news_url", ""),
            program_feeds=list(g.get("program_feeds") or []),
            card=card,
            codes=dict(g.get("codes") or {}),
            note=g.get("note", ""),
            four_star_count=(int(g["four_star_count"]) if g.get("four_star_count") else None),
            auto_enable_on=str(g.get("auto_enable_on") or ""),
            cadence=_cadence(g.get("cadence")),
            reveal_ping=bool(g.get("reveal_ping", True)),
        )
    return games


def news_reader_module(game: Game):
    """Feature-3 reader module for a game: HoYoLAB, Kuro, or its configured site reader.

    Returns None when the game has no reader at all, or when `news_reader` names a
    module that cannot be loaded — `validate` reports both as configuration problems.
    """
    if game.hoyolab_gid:
        from .sources import hoyolab
        return hoyolab
    if game.kuro_news:
        from .sources import kuro
        return kuro
    if game.news_reader:
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", game.news_reader):
            return None
        import importlib
        try:
            return importlib.import_module(f".sources.{game.news_reader}", __package__)
        except ImportError:
            return None
    return None


def game_is_on(g: Game, settings: Settings, now: float | None = None) -> bool:
    """enabled in games.json, or listed in ENABLE_GAMES, or its auto_enable_on date has arrived."""
    from .lifecycle import retired_games

    if g.key in retired_games():
        return False
    if g.enabled or g.key in settings.enable_games:
        return True
    if g.auto_enable_on:
        import time as _t
        today = _t.strftime("%Y-%m-%d", _t.gmtime(now if now is not None else _t.time()))
        return today >= g.auto_enable_on
    return False


def active_games(games: dict[str, Game], settings: Settings, now: float | None = None) -> list[Game]:
    from .lifecycle import retired_games

    retired = retired_games()
    out = []
    for g in games.values():
        if g.key in retired:
            continue  # Explicit game filters/auto-enable must not bypass retirement.
        if settings.games_filter and g.key not in settings.games_filter:
            continue
        if not game_is_on(g, settings, now) and g.key not in settings.games_filter:
            continue
        out.append(g)
    return out


def load_overrides(path: Path | None = None) -> dict:
    path = path or (CONFIG_DIR / "overrides.json")
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"config/overrides.json is not valid JSON: {e}") from e
    return {k: v for k, v in data.items() if not k.startswith("_")}
