"""One monitor run: fail-over check → gather official items once → schedule → codes → save."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import aiohttp

from . import build_id, codeposter, maintenance, schedule, youtube
from .config import Game, Ping, Settings, active_games, load_games, load_overrides, news_reader_module
from .discord import WebhookClient, payload_media_urls, unresolved_media_urls, webhook_fingerprint
from .http import BOT_UA, Fetcher, Probe
from .lifecycle import retired_games
from .models import Item, RetryableWarning, SourceUnavailable
from .sources import bannerfeed, countdown, hoyolab, kuro, launcher, new_schedule, newspage, steam
from .sources.codes import CodeSources
from .sources.reddit import RedditClient
from .sources.twitter import XClient
from .state import State
from .textutil import version_key

log = logging.getLogger("gamexpress")


@dataclass
class Ctx:
    settings: Settings
    games: list[Game]
    state: State
    fetcher: Fetcher
    webhook: WebhookClient
    x: XClient
    code_sources: CodeSources
    overrides: dict
    now: int
    code_games: list[Game] | None = None  # code-only games do not join other feature pipelines
    durable_code_games: set[str] = field(default_factory=set)  # includes disabled configured games
    versions: dict = field(default_factory=dict)
    items: dict[str, list[Item]] = field(default_factory=dict)
    code_social_items: dict[str, list[Item]] = field(default_factory=dict)  # validated X details for guarded full games
    nte_completion_items: list[Item] = field(default_factory=list)  # separately verified official X details
    reachable: dict[str, bool] = field(default_factory=dict)   # did ANY source answer for this game?
    report: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    active: bool = True
    youtube_channels: list[dict] = field(default_factory=list)  # ephemeral per-run observations, not ledger state
    youtube_deliveries: list[dict] = field(default_factory=list)  # confirmed in this application run only
    youtube_authorized: bool = False  # live primary runs only; standby and ephemeral runs stay passive
    elapsed: float = 0.0
    # Best-effort wall-clock guard for long feature loops (YouTube sends, news backfill);
    # leaves room inside the 15-minute workflow for state persistence.
    run_deadline: float | None = None
    # Full game registry including disabled games — Feature 3's NEWS_GAMES roster is
    # independent of `enabled`, so run_news must see games ctx.games excludes.
    games_all: dict = field(default_factory=dict)
    estimates: dict = field(default_factory=dict)   # game key -> countdown-site estimate
    media: dict = field(default_factory=dict)       # game key -> version -> program announcement
    banners: dict = field(default_factory=dict)     # game key -> list of 5★ rate-up banners
    reddit: RedditClient | None = None
    # Optional async collaborator for deterministic feature-delivery tests.  Production leaves
    # it unset so feature code uses asyncio.sleep; dry-run harnesses can record the intended
    # wait without idling a test suite.
    sleep: Callable[[float], Awaitable[object]] | None = None
    # Optional deterministic collaborator; production uses the real animation planner.
    animation_prepare: Callable | None = None


async def gather_versions(ctx: Ctx) -> None:
    need_hyp = any(g.launcher.get("type") == "hoyoplay" for g in ctx.games)
    need_kuro = any(g.launcher.get("type") == "kuro" for g in ctx.games)

    async def none() -> dict:
        return {}
    hyp, kr = await asyncio.gather(launcher.hoyoplay_versions(ctx.fetcher) if need_hyp else none(),
                                   kuro.launcher_versions(ctx.fetcher) if need_kuro else none())
    for g in ctx.games:
        t = g.launcher.get("type")
        if t == "hoyoplay" and g.launcher.get("game_id") in hyp:
            ctx.versions[g.key] = hyp[g.launcher["game_id"]]
        elif t == "kuro" and kr:
            ctx.versions[g.key] = kr


async def _gather_game(ctx: Ctx, g: Game, since: int) -> None:
    want = schedule.wants(g)
    probe = Probe(ctx.fetcher)              # counts THIS game's answers while games run in parallel
    parts = await asyncio.gather(hoyolab.fetch_items(probe, g, want, since),
                                 kuro.fetch_items(probe, g, want, since),
                                 ctx.x.items(g, want, since),
                                 steam.fetch_items(ctx.fetcher, g, want, since),
                                 new_schedule.fetch_items(ctx.fetcher, g, want, since, ctx.now))
    articles = parts[-1]
    items: list[Item] = [it for part in parts if part is not None for it in part]
    x_reachable = getattr(ctx.x, "reachable", ())
    x_ok = any(a.lower() in x_reachable for a in g.x_accounts)
    new_source = g.key in ("nte", "endfield")
    has_primary_api = bool(g.hoyolab_gid or g.kuro_news or new_source)
    primary_ok = (articles is not None if new_source else (not has_primary_api or probe.ok > 0))
    if new_source and articles is None:
        ctx.warnings.append(RetryableWarning(f"{g.short}: official article scan incomplete or unavailable"))
    # True failover backup: when primary APIs + X both answered, skip `/user/<official>` requests
    # (`0` extra schedule HTTP requests on healthy runs); fail over automatically in the same run
    # whenever X or a primary official feed could not be reached.
    if getattr(ctx, "reddit", None) is not None and ctx.settings.reddit_enabled and (not x_ok or not primary_ok):
        items.extend(await ctx.reddit.items(g, want, since))
    ctx.items[g.key] = items
    reddit_ok = getattr(ctx, "reddit", None) is not None and (
        any(f"u/{a.lower()}" in ctx.reddit.reachable for a in g.reddit_official)
        or any(f"r/{s.lower()}" in ctx.reddit.reachable for s in g.subreddits)
    )
    ctx.reachable[g.key] = (primary_ok if new_source else probe.ok > 0) or x_ok or reddit_ok
    icons = ctx.state.data.setdefault("icons", {})
    fresh = next((ctx.x.avatars[a.lower()] for a in g.x_accounts if a.lower() in ctx.x.avatars), None)
    if fresh and icons.get(g.key) != fresh:
        icons[g.key] = fresh
    g.icon = icons.get(g.key) or g.icon
    log.info("[%s] %d official item(s) matched in the last %dh (live %s, pre-install %s)", g.key,
             len(items), ctx.settings.lookback_hours, ctx.versions.get(g.key, {}).get("live") or "?",
             ctx.versions.get(g.key, {}).get("pre") or "—")


async def gather_estimates(ctx: Ctx) -> None:
    """Ask the countdown sites — only for games that still miss a program / maintenance time,
    and only when the schedule feature is on (COUNTDOWN_ESTIMATES=0 switches it off)."""
    if "schedule" not in ctx.settings.features or not ctx.settings.countdown_estimates:
        return
    keys = [g.key for g in ctx.games if schedule.needs_estimate(ctx.state, g.key, ctx.now)]
    if not keys:
        return
    got = await asyncio.gather(*(countdown.fetch_game(ctx.fetcher, k, ctx.now) for k in keys))
    for key, est in zip(keys, got):
        if est:
            ctx.estimates[key] = est
            log.info("[%s] countdown estimate: %s", key, est)


async def gather_banners(ctx: Ctx) -> None:
    """Fetch the banner fill sources — ertezy.github.io/Kitsudock-data/hub.json for the
    released games and ntebuild.com/banners for NTE — two requests per run at most.
    Each source is refused when older than 14 days, and BANNER_FEED=0 switches it off."""
    if "schedule" not in ctx.settings.features or not ctx.settings.banner_feed:
        return
    try:
        ctx.banners = await bannerfeed.fetch_banners(ctx.fetcher, ctx.now)
    except Exception as e:
        log.warning("gather_banners failed: %s", e)


async def find_program(ctx, g: Game, ver: str) -> dict | None:
    """THE program lookup, in one place, X first.

    X is the primary source because it is the only one that reliably carries BOTH halves of what
    the card needs — the announcement's own URL and its key art at `?name=orig`. Every source
    below it is a backup, in the order it proved itself:

      1. X           config/program_announcements.json -> fxtwitter by id (a seeded id resolves
                     weeks later), else the nitter timeline (nitter.cf first). This is what fixed
                     the 2026-09-27 run, where all three HoYoverse games got "no program
                     announcement found" and WW linked a lore article instead.
      2. HoYoLAB     the official news list, paged back past the lookback window. Good text and
                     timestamps; its image list is often a small article cover.
      3. news page   the official site's news index, which archives every announcement.
      4. feed mirror its RSS/Atom mirror (Kuro's site is a JS build the scraper cannot read).

    -> {'url','title','images','youtube','text','ts','program_ts','source'} or None."""
    if ((g.key == "endfield" and ver.startswith(("name:", "program:")))
            or (g.key in ("hna", "ananta") and ver.startswith("program:"))
            or (g.key == "silverpalace" and ver == schedule.SILVER_LAUNCH_ID)):
        # Generic lookup matches version-less tweets by wording and could attach
        # an unrelated announcement to this nonnumeric identity.
        return None
    now = ctx.now
    source_url = ""
    item: Item | None = None
    if getattr(ctx, "x", None) is not None and ctx.settings.x_enabled:
        item = await ctx.x.program_tweet(g, ver)
    hit: dict | None = None
    if item:
        source_url = item.url
        hit = {"url": item.url, "title": "", "images": list(item.images or []),
               "youtube": "", "text": item.text, "ts": item.published_ts or now, "source": "x"}
    if not hit:
        hit = await hoyolab.find_program(ctx.fetcher, g, ver)
    if not hit:
        hit = await newspage.fetch_program(ctx.fetcher, g, ver, now)
    if not hit and getattr(g, "program_feeds", None):
        hit = await newspage.fetch_program_feed(ctx.fetcher, g, ver, now)
    if not hit and getattr(ctx, "reddit", None) is not None and ctx.settings.reddit_enabled:
        r_item = await ctx.reddit.program_post(g, ver)
        if r_item:
            source_url = r_item.url
            hit = {
                "url": r_item.url,
                "title": r_item.title,
                "images": list(r_item.images or []),
                "youtube": "",
                "text": r_item.text,
                "ts": r_item.published_ts or now,
                "source": "reddit",
            }
    if not hit:
        return None
    # the air time comes from the article's own text, through the same extractor that
    # every other official post goes through — no separate date parsing here
    found = Item(source=hit.get("source") or "hoyolab", game=g.key, id=ver,
                 url=source_url or hit["url"], title=hit.get("title") or "",
                 text=hit.get("text") or "", published_ts=hit.get("ts") or now,
                 images=list(hit.get("images") or []))
    fields = schedule.extract_program(g, found)
    hit["program_ts"] = fields.get("program_ts")
    hit["youtube"] = hit.get("youtube") or fields.get("youtube_video")
    hit["images"] = hit.get("images") or fields.get("images") or []
    return hit


async def gather_program_media(ctx: Ctx) -> None:
    """Find the program announcement for every current version whose card would otherwise show
    somebody else's post. Versions come from this run as well as from state, so a first run and
    every test run (whose state starts empty) still performs the lookup."""
    if "schedule" not in ctx.settings.features or not ctx.settings.program_media:
        return
    jobs: list[tuple[Game, str]] = []
    for g in ctx.games:
        records = ctx.state.schedule_records(g.key) or {}
        by_version = schedule.version_extracts(ctx, g)
        todo = [v for v in by_version
                if schedule.needs_program_lookup(by_version[v], records.get(v, {}), ctx.now, g.key)]
        for ver, rec in records.items():
            if ver not in by_version and schedule.needs_program_lookup([], rec, ctx.now, g.key):
                todo.append(ver)
        jobs += [(g, v) for v in sorted(set(todo), key=version_key)]
        # Cards the lookup cannot help, said once. A version whose announcement never arrived
        # and whose tweet id is not cached is otherwise unreachable: it keeps the notice's
        # cover and link for ever, the lookup no longer runs, and the summary shows a card
        # that looks merely stale. That is the Genshin 7.1 state minus the cache — the one
        # thing the operator can fix, and only if somebody tells them.
        for ver, rec in records.items():
            reason = schedule.announcement_gap(rec, g.key, ctx.now)
            if not reason:
                rec.pop("announce_gap", None)      # repaired, or never needed one
            elif rec.get("announce_gap") != reason:
                rec["announce_gap"] = reason
                ctx.report.append(f"🩹 {g.short} {ver}: {reason}")
    if not jobs:
        return
    hits = await asyncio.gather(*(find_program(ctx, g, ver) for g, ver in jobs))
    for (g, ver), hit in zip(jobs, hits):
        if hit:
            ctx.media.setdefault(g.key, {})[ver] = hit
    wanted: dict[str, list[str]] = {}
    shorts = {}
    for g, ver in jobs:
        wanted.setdefault(g.key, []).append(ver)
        shorts[g.key] = g.short
    for key, vers in wanted.items():
        found = ctx.media.get(key) or {}
        if found:
            log.info("[%s] program announcement found for %s (source: %s)", key,
                     ", ".join(sorted(found)),
                     ", ".join(sorted({(found[v].get("source") or "?") for v in found})))
        else:
            log.info("[%s] no program announcement found on X, HoYoLAB, the official news page "
                     "or its feed mirror — the card keeps its current link", key)
        missed = [v for v in vers if v not in found]
        if missed:
            # A lookup only runs for a version that needs one, so this is never chatter: it is
            # the other half of the "announcement found" line. Without it, a card with no air
            # time and no link looks like a rendering bug, when what happened is that every
            # source was asked and none answered. It stops by itself -- the moment one answers,
            # media_from is set and needs_program_lookup() returns False for good.
            ctx.report.append(f"🔍 {shorts[key]} {', '.join(sorted(missed))}: no Special Program "
                              f"announcement found (X, HoYoLAB, official news page) — the card "
                              f"keeps its current link; the lookup runs again next run")


async def gather_items(ctx: Ctx) -> None:
    """Every game is gathered concurrently (HoYoLAB lists + full posts, Kuro, X timelines),
    capped by the Fetcher's global request limit."""
    since = ctx.now - ctx.settings.lookback_hours * 3600
    await asyncio.gather(*(_gather_game(ctx, g, since) for g in ctx.games))


async def gather_code_only_social(ctx: Ctx) -> None:
    """Validate official code tweets for guarded games, without replacing schedule items."""
    from .sources.codes import extract_exact_social_codes

    async def gather(game):
        if (not codeposter.guarded_codes(game)
                or (not game.codes.get("codes_only") and not game.codes.get("ready", True))
                or "x" not in game.codes.get("sources", [])):
            return
        since = ctx.now - ctx.settings.lookback_hours * 3600
        items = await ctx.x.official_code_items(game, lambda text: bool(extract_exact_social_codes(text)), since)
        # Unknown timestamps or retweets must not be promoted to official evidence.
        checked = [it for it in items if it.source == "x" and it.official
                   and since <= it.published_ts <= ctx.now + 3600]
        if game.codes.get("codes_only"):
            ctx.items[game.key] = checked
        else:
            ctx.code_social_items[game.key] = checked

    await asyncio.gather(*(gather(game) for game in ctx.code_games or []))


async def gather_nte_completion(ctx: Ctx) -> None:
    """Use verified detail identity, never the ordinary timeline's inferred author."""
    game = next((g for g in ctx.games if g.key == "nte"), None)
    if not game or "nte" not in ctx.settings.maintenance_games:
        return
    record = ctx.state.data.get("maintenance", {}).get("nte", {})
    events = record.get("nte_events", {}) if isinstance(record, dict) else {}
    versions = record.get("versions", {}) if isinstance(record, dict) else {}
    event_active = isinstance(events, dict) and any(
        isinstance(e, dict) and e.get("status") == "posted" and type(e.get("start_ts")) is int
        and e["start_ts"] <= ctx.now <= e["start_ts"] + maintenance.LIVE_WINDOW_S
        for e in events.values())
    launch_active = isinstance(versions, dict) and any(
        isinstance(v, dict) and isinstance(v.get("maintenance"), dict)
        and v["maintenance"].get("status") == "posted" and type(v["maintenance"].get("ts")) is int
        and v["maintenance"]["ts"] <= ctx.now <= v["maintenance"]["ts"] + maintenance.LIVE_WINDOW_S
        for v in versions.values())
    if not (event_active or launch_active):
        return
    # Broader than the completion parser so dated denials/corrections can hold
    # a completion in the same batch. No such items join the schedule pipeline.
    ctx.nte_completion_items = await ctx.x.official_code_items(
        game, lambda text: bool(re.search(r"\bmaintenance\b", text, re.I)),
        ctx.now - ctx.settings.lookback_hours * 3600)


async def failover_check(ctx: Ctx) -> None:
    s = ctx.settings
    if not s.peer_state_url:
        if s.instance_role == "standby":
            ctx.active = False
            ctx.report.append("💤 standby without PEER_STATE_URL — passive (set ENABLED_FEATURES / role to activate)")
        return
    peer = await ctx.fetcher.get_json(s.peer_state_url, source="peer-state",
                                      headers={"Cache-Control": "no-cache"}, retries=1)
    if isinstance(peer, dict):
        n = ctx.state.merge_peer(
            peer,
            include_news="news" in s.features,
            include_maintenance="maintenance" in s.features,
            durable_code_games=ctx.durable_code_games | {g.key for g in (ctx.code_games or ctx.games)
                                                        if codeposter.guarded_codes(g)},
        )
        if n:
            ctx.report.append(f"🔄 imported or reconciled {n} state key(s) from the peer instance")
    if s.instance_role != "standby":
        return
    if not isinstance(peer, dict):
        ctx.active = False
        ctx.report.append("💤 standby: peer state unreachable — staying passive (never risks a double post)")
        return
    hb = peer.get("heartbeat") or {}
    last = int(hb.get("last_success") or 0)
    age_min = (ctx.now - last) / 60 if last else 10 ** 9
    # never fail over faster than 2.5x the primary's own heartbeat interval
    threshold = max(s.failover_after_min, int(2.5 * int(hb.get("every_min") or 0)))
    if age_min < threshold:
        ctx.active = False
        ctx.report.append(f"💤 standby: primary healthy (heartbeat {age_min:.0f} min ago) — passive")
    else:
        ctx.report.append(f"🚨 FAIL-OVER: primary heartbeat is {age_min:.0f} min old (> {threshold}) "
                          f"— this standby is now posting")


async def _safe_step(ctx: Ctx, label: str, coro) -> None:
    """Run one top-level feature pass so an unhandled exception logs its traceback and
    records a summary error without skipping sibling features, state persistence, or summary."""
    try:
        await coro
    except Exception as exc:  # noqa: BLE001 — isolate top-level feature stage
        log.exception("feature step '%s' raised an unexpected exception", label)
        ctx.errors.append(f"{label} failed: {_summary_text(exc)}")


def reddit_targets(games: list[Game]) -> dict[str, set[str]]:
    """Every Reddit target this run will ask for, by kind — the `INTAKE_QUIET_TARGETS` scope.

    Subreddits come from `Game.subreddits` and from any `reddit:<sub>` code source (both reach the
    same client and the same relay listing), accounts from `Game.reddit_official`. The scope is
    Game-Express's own — the six official subreddits plus its publisher accounts — and NEVER a
    `*_Leaks` subreddit: the shared relay also carries those for News-Express (its PRs #100/#107),
    and a record from another engine's scope must not make one of these targets look quiet.
    """
    subs = {sub.strip() for g in games for sub in g.subreddits if sub and sub.strip()}
    users = {acct.strip() for g in games for acct in g.reddit_official if acct and acct.strip()}
    for g in games:
        for spec in (g.codes or {}).get("sources") or []:
            kind, _, arg = str(spec).partition(":")
            if kind.strip().lower() in {"reddit", "reddit-case"} and arg.strip():
                subs.add(arg.strip())
    return {"sub": subs, "user": users}


async def reddit_silverpalace_scope_probe(settings: Settings, games_all: dict[str, Game], code_games: list[Game],
                                       features: set[str], reddit) -> str:
    """Ask the relay about Silver Palace's official-subreddit coverage; never a prose note.

    The shared Devvit relay demonstrably lists Silver Palace subreddits for News-Express
    (including `r/SilverPalaceLeak`, whose records are News-Express's scope by design and
    never Game-Express targets). When Silver Palace news is active but the game sits
    outside the schedule/code scope, actually ask the relay for the configured official
    subreddit through the normal intake listing — a served listing then simply appears
    in the intake summary's served list, so the summary can never claim relay coverage
    that was not observed. Returns no prose of its own: this must never read as relay
    health, as an enablement claim, or as a separate summary line.
    """
    if (not ("news" in features and settings.news_enabled and settings.reddit_enabled
             and "silverpalace" in settings.news_games and "silverpalace" in games_all
             and "silverpalace" not in retired_games()
             and (not settings.games_filter or "silverpalace" in settings.games_filter)
             and not any(game.key == "silverpalace" for game in code_games))):
        return ""
    intake = getattr(reddit, "intake", None)
    if intake is None:
        return ""
    res = await intake.fetch()
    if res.get("status") != "ok":
        return ""
    # Asking through the normal intake listing is the whole point: a served
    # r/SilverPalaceOfficial appears in the intake summary's served list. The
    # probe itself returns no prose — it must never read as relay health, as an
    # enablement claim, or as a separate summary line.
    await intake.listing("sub", "SilverPalaceOfficial", allow_quiet=False)
    return ""


def active_code_games(games: list[Game], games_all: dict[str, Game], settings: Settings) -> list[Game]:
    """Add codes-only games without enabling schedule, maintenance or ordinary news.

    A missing dedicated destination parks the game before fetching or seeding; the
    normal codes feature is on by default, but route creation is an explicit opt-in.
    """
    from .lifecycle import retired_games

    retired = retired_games()
    out = [g for g in games if g.key not in retired]
    for game in games_all.values():
        if game.key in retired:
            continue
        if not game.codes.get("codes_only") or not game.codes.get("enabled") or not game.codes.get("ready", True):
            continue
        if settings.games_filter and game.key not in settings.games_filter:
            continue
        if settings.webhook("codes", game.key):
            out.append(game)
    return out


async def run_once(settings: Settings, games_all: dict[str, Game] | None = None,
                   overrides: dict | None = None, session: aiohttp.ClientSession | None = None) -> Ctx:
    games_all = games_all if games_all is not None else load_games()
    overrides = overrides if overrides is not None else load_overrides()
    state = State.load(settings.state_path)
    # Legacy candidate/shared-monitor state is dead data after the per-game rebuild.
    # Drop it once so the next save commits a clean ledger — a stale shared hold in
    # production state used to fail-closed every monitor run before this rebuild.
    legacy_keys = [key for key in ("candidate_news", "candidate_news_storage",
                                   "candidate_news_monitor_hold") if key in state.data]
    for key in legacy_keys:
        del state.data[key]
    own_session = session is None
    session = session or aiohttp.ClientSession(headers={"User-Agent": BOT_UA})
    try:
        started = time.monotonic()
        fetcher = Fetcher(session, timeout=settings.http_timeout)
        games = [g for g in active_games(games_all, settings) if not g.codes.get("codes_only")]
        code_games = active_code_games(games, games_all, settings)
        # The relay's quiet mode may only trust a target it has demonstrably listed inside this
        # engine's own scope (`INTAKE_QUIET_TARGETS`; unused when off).
        reddit = RedditClient(fetcher, settings, targets=reddit_targets(code_games))
        durable_code_games = {g.key for g in games_all.values() if codeposter.guarded_codes(g)}
        ctx = Ctx(settings=settings, games=games, state=state, fetcher=fetcher,
                  webhook=WebhookClient(session, dry_run=settings.dry_run), x=XClient(fetcher, settings),
                  code_sources=CodeSources(fetcher, reddit=reddit, lookback_hours=settings.lookback_hours), overrides=overrides,
                  now=int(time.time()), reddit=reddit, run_deadline=started + 600, code_games=code_games,
                  durable_code_games=durable_code_games, games_all=games_all)
        ephemeral = settings.dry_run or settings.test_mode
        # One writer per run: the workflow's concurrency group serializes live runs, so a
        # live primary run owns the ledger. Fail closed inside the run after any ambiguous
        # outcome; never post from a standby or an ephemeral run.
        ctx.youtube_authorized = settings.instance_role == "primary" and not ephemeral
        ctx.webhook.strict_posts = not ephemeral
        if legacy_keys:
            ctx.report.append(f"🧹 legacy candidate-news state removed: {', '.join(legacy_keys)}")
        features: set[str] = set()
        try:
            await failover_check(ctx)
            features = settings.features if ctx.active else set()
            if features & {"schedule", "codes"} and ctx.games:
                await _safe_step(ctx, "gather_versions", gather_versions(ctx))
                await _safe_step(ctx, "gather_items", gather_items(ctx))
                await asyncio.gather(
                    _safe_step(ctx, "gather_program_media", gather_program_media(ctx)),
                    _safe_step(ctx, "gather_estimates", gather_estimates(ctx)),
                    _safe_step(ctx, "gather_banners", gather_banners(ctx)),
                )
                for g in ctx.games:
                    if not ctx.reachable.get(g.key, True):
                        ctx.warnings.append(RetryableWarning(
                            f"{g.short}: no announcement source answered this run — the next run "
                            f"re-reads the last {settings.lookback_hours}h, so nothing is missed"))
                if "schedule" in features:
                    await _safe_step(ctx, "schedule", schedule.run(ctx))
            if "codes" in features and ctx.code_games:
                await _safe_step(ctx, "codes social", gather_code_only_social(ctx))
                await _safe_step(ctx, "codes", codeposter.run(ctx))
            if "maintenance" in features:
                await _safe_step(ctx, "NTE completion intake", gather_nte_completion(ctx))
                await _safe_step(ctx, "maintenance", maintenance.run(ctx))
            elif ctx.active and not settings.maintenance_enabled:
                maint_map = state.data.get("maintenance")
                for record in (maint_map.values() if isinstance(maint_map, dict) else ()):
                    if isinstance(record, dict):
                        record["paused"] = True
            if "news" in features:
                await _safe_step(ctx, "news", run_news(ctx))
            elif ctx.active and not settings.news_enabled:
                # One control-marker write on disabling, no discovery or per-tick news churn.
                news_map = state.data.get("news")
                for record in (news_map.values() if isinstance(news_map, dict) else ()):
                    if isinstance(record, dict):
                        record["paused"] = True
            if "youtube" in features:
                await _safe_step(ctx, "youtube", youtube.run(ctx))
            if not features:
                ctx.report.append("⏸️ no active features this run (ENABLED_FEATURES=none or passive standby)")
            # The probe's relay listing must run BEFORE the summary renders so a
            # served r/SilverPalaceOfficial simply appears in the intake's served
            # list; the probe deliberately adds no prose line of its own.
            await reddit_silverpalace_scope_probe(settings, games_all, code_games, features, reddit)
            intake_line = reddit.intake.summary_line()
            if intake_line:
                ctx.report.append(intake_line)
        except Exception as exc:  # noqa: BLE001 — guarantee persistence & step summary on unexpected abort
            log.exception("unexpected failure during run_once orchestration")
            ctx.errors.append(f"orchestration failed: {_summary_text(exc)}")
        finally:
            # Read-only discovery outages leave the affected baseline untouched
            # and retry on the next tick. Unknown warnings and delivery failures
            # remain fail-closed, even if a retryable warning occurred as well.
            if not ephemeral and (any(not isinstance(w, RetryableWarning) for w in ctx.warnings)
                                  or ctx.webhook.unconfirmed_post):
                ctx.errors.append("Live run held after an ambiguous outcome: inspect warnings and delivery "
                                  "evidence before the next run (state was still persisted)")
            if ctx.active and features and not ctx.errors and not ephemeral:
                state.heartbeat(settings.instance_name, settings.heartbeat_min, ctx.now)
            # Preserve guarded code identities even while a game or its code feature is disabled.
            state.prune(ctx.now, durable_code_games=durable_code_games)
            if not ephemeral:
                if state.save():
                    log.info("state saved -> %s", settings.state_path)
            elif settings.test_mode:
                ctx.report.insert(0, "🧪 TEST MODE — every card below is a NEW message marked TEST, built "
                                     "from this run's live data. No live card was edited, no copy was "
                                     "touched and the state file was NOT saved. Delete the test cards "
                                     "when you are done")
            ctx.elapsed = time.monotonic() - started
            write_summary(ctx)
        return ctx
    finally:
        if own_session:
            await session.close()


def _summary_text(value):
    text = str(value)
    for name, secret in os.environ.items():
        if len(secret) >= 8 and re.search(r"TOKEN|SECRET|PASSWORD|WEBHOOK|API_KEY", name, re.I):
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"https?://[^\s/]*(?:discord(?:app)?\.com)/api(?:/v\d+)?/webhooks/[^\s<>]+",
                  "[REDACTED_WEBHOOK]", text, flags=re.I)
    text = re.sub(r"([?&](?:token|feed|user|key|api_key|access_token|auth_key)=)[^&\s<>]+",
                  r"\1[REDACTED]", text, flags=re.I)
    text = re.sub(r"(Bearer\s+)[^\s<>]+", r"\1[REDACTED]", text, flags=re.I)
    return html.escape(text.replace("\r", " ").replace("\n", " "), quote=False).replace("`", "'")[:1200]


def _annotation_text(value):
    return _summary_text(value).replace("%", "%25")


def write_summary(ctx: Ctx) -> None:
    """Render the same run evidence as a dashboard and a plain-text log, without I/O to sources."""
    clean = _summary_text
    mode = "DRY RUN" if ctx.settings.dry_run else "TEST MODE" if ctx.settings.test_mode else "LIVE"
    warnings = list(ctx.warnings)
    status = "Errors recorded" if ctx.errors else "Attention needed" if warnings else "No application issues recorded"
    duration = f"{ctx.elapsed:.1f}s" if ctx.elapsed is not None else "not recorded"
    instance = clean(f"{ctx.settings.instance_name} ({ctx.settings.instance_role})")
    revision = clean(build_id())
    source_summary = clean(ctx.fetcher.summary())
    # Format recorded request counters, never make another request to populate diagnostics.
    # An HTTP success is not parser freshness, code validity or delivery confirmation.
    health = getattr(ctx.fetcher, "health", None)
    source_md = [f"- sources: {source_summary}"]
    source_log = [f"sources: {source_summary}"]
    if isinstance(health, dict) and health and all(
            hasattr(value, "ok") and hasattr(value, "fail") and hasattr(value, "last_error")
            for value in health.values()):
        source_md = ["| Source | Requests | Last failure detail |", "| --- | --- | --- |"]
        source_log = []
        for name, value in sorted(health.items()):
            label = clean(name)
            counts = f"{value.ok} ok / {value.fail} fail"
            detail = clean(value.last_error) if value.fail and value.last_error else "—"
            source_md.append("| " + " | ".join(v.replace("|", "&#124;") for v in (label, counts, detail)) + " |")
            source_log.append(f"{label}: {counts}" + (f"; last failure: {detail}" if detail != "—" else ""))
        source_md += ["", "Request counters only; successful transport does not prove current content or delivery."]
    # Dynamic values are cleaned individually, never the complete Markdown document.
    # Pipes in the overview must not create extra table columns.
    lines = ["## Game-Express · Run overview", "", "| Run | Observation |", "| --- | --- |"]
    for label, value in (("Mode", mode), ("Application", status), ("Instance", instance),
                         ("Build", revision), ("Duration", duration),
                         ("Warnings / errors", f"{len(warnings)} / {len(ctx.errors)}")):
        lines.append(f"| {label} | {value.replace('|', '&#124;')} |")
    notes = []
    if ctx.settings.dry_run:
        notes.append('DRY RUN — nothing was posted or saved; "posted" in activity means would post. '
                     'Full card JSON is in the job log for inspection in discohook.app.')
    elif ctx.settings.test_mode:
        notes.append("TEST MODE — real data, throwaway cards. Every card is a NEW message labelled TEST; "
                     "live cards and their copies are not edited and the state file is not saved. "
                     "Delete the test cards afterwards.")
    notes.append("Application observations only: this is not a source-health or delivery guarantee.")
    lines += ["", *[f"> {clean(note)}" for note in notes], "", "### Attention needed", ""]
    for level, values in (("ERROR", ctx.errors), ("WARNING", warnings)):
        lines += [f"- **{level}** · {clean(value)}" for value in values]
    if not warnings and not ctx.errors:
        lines.append("No warnings or errors recorded by the application.")
    activity = [clean(report) for report in ctx.report] or [
        "See YouTube activity below; no other report messages recorded." if getattr(ctx, "youtube_channels", []) else
        "No report messages recorded; this alone does not establish source health or absence of eligible items."]
    youtube_rows = getattr(ctx, "youtube_channels", [])
    youtube_deliveries = getattr(ctx, "youtube_deliveries", [])
    youtube_md, youtube_log = [], []
    if youtube_rows:
        def cell(value):
            return clean(value).replace("|", "&#124;")

        def stamp(value):
            if type(value) is not int or value <= 0:
                return "not recorded"
            try:
                return datetime.fromtimestamp(value, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
            except (ValueError, OverflowError, OSError):
                return "not recorded"

        def age(start, end):
            if type(start) is not int or type(end) is not int:
                return "unknown"
            seconds = max(0, end - start)
            parts = []
            for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
                amount, seconds = divmod(seconds, size)
                if amount or (size == 1 and not parts):
                    parts.append(f"{amount}{unit}")
            return " ".join(parts)

        confirmed = sum(row.get("posted", 0) for row in youtube_rows)
        planned = sum(row.get("would_post", 0) for row in youtube_rows)
        pending = sum(row.get("pending") or 0 for row in youtube_rows)
        unknown = sum(row.get("pending") is None for row in youtube_rows)
        ev_created = sum(row.get("events_created", 0) for row in youtube_rows)
        ev_updated = sum(row.get("events_updated", 0) for row in youtube_rows)
        ev_completed = sum(row.get("events_completed", 0) for row in youtube_rows)
        ev_canceled = sum(row.get("events_canceled", 0) for row in youtube_rows)
        totals = f"{len(youtube_rows)} selected channels · {confirmed} confirmed · {pending} known pending"
        if unknown:
            totals += f" · {unknown} pending counts unavailable"
        if ctx.settings.dry_run:
            totals += f" · {planned} would post (no sends or saves)"
        ev_parts = [f"{n} {label}" for n, label in (
            (ev_created, "created"), (ev_updated, "updated"),
            (ev_completed, "completed"), (ev_canceled, "canceled"),
        ) if n]
        if ev_parts:
            totals += " · Discord events: " + ", ".join(ev_parts)
        clock_note = "All YouTube times: PHT (UTC+08:00). No fixed post-count cap; safety deadlines and delivery guards still apply."
        column = "Would post" if ctx.settings.dry_run else "Confirmed"
        youtube_md = ["", "### YouTube uploads", "", clean(totals), "", clean(clock_note), "",
                      f"| Channel | Check (PHT) | API IDs | New queued | {column} | Pending | Outcome |",
                      "| --- | --- | --- | --- | --- | --- | --- |"]
        youtube_log = ["", "YOUTUBE UPLOADS", clean(totals), clock_note]
        details = []
        for row in youtube_rows:
            name = row["channel"]
            outcome = row["status"]
            count = row.get("would_post", 0) if ctx.settings.dry_run else row.get("posted", 0)
            observed = row.get("observed") if row.get("observed") is not None else "not available"
            remaining = row.get("pending") if row.get("pending") is not None else "not available"
            values = (name, stamp(row.get("checked_ts")), observed, row.get("new", 0), count, remaining, outcome)
            youtube_md.append("| " + " | ".join(cell(v) for v in values) + " |")
            youtube_log.append(clean(f"{name} | {outcome} | checked {stamp(row.get('checked_ts'))} PHT | "
                                     f"API IDs {observed} | new queued {row.get('new', 0)} | "
                                     f"{column.lower()} {count} | pending {remaining}"))
            note = (f"{name}: pages {row.get('pages', 0)}; archive seeded {row.get('archived', 0)}; "
                    f"awaiting metadata {row.get('waiting', 0)}; ready pending {row.get('ready_pending', 0)}")
            row_ev = [f"{row.get(k, 0)} {label}" for k, label in (
                ("events_created", "created"), ("events_updated", "updated"),
                ("events_completed", "completed"), ("events_canceled", "canceled"),
            ) if row.get(k, 0)]
            if row_ev:
                note += "; events " + ", ".join(row_ev)
            if row.get("latest_id"):
                note += f"; latest {row['latest_id']} published {stamp(row.get('latest_published_ts'))} PHT"
            if row.get("detail"):
                note += "; " + row["detail"]
            details.append(f"- {clean(note)}")
            # Quiet successful channels need only one console line; actionable deferrals stay explicit.
            if row.get("detail"):
                youtube_log.append("  " + clean(row["detail"]))
        timing_note = ("Published = YouTube publication time; first observed = this monitor's first recorded observation; "
                       "confirmed = Discord response with a message ID. Observed wait includes any intervening runs. "
                       "Publication age is not proof of API discovery delay or native playback.")
        youtube_md += ["", clean(timing_note)]
        if youtube_deliveries:
            youtube_md += ["", "#### Confirmed this run", "",
                           "| Channel / video | Published (PHT) | First observed (PHT) | Confirmed (PHT) | Observed wait | Publication age |",
                           "| --- | --- | --- | --- | --- | --- |"]
            youtube_log += ["", "CONFIRMED YOUTUBE DELIVERIES (PHT)", timing_note]
            for delivery in youtube_deliveries:
                values = (f"{delivery['channel']} / {delivery['video_id']}", stamp(delivery.get("published_ts")),
                          stamp(delivery.get("first_seen_ts")), stamp(delivery.get("confirmed_ts")),
                          age(delivery.get("first_seen_ts"), delivery.get("confirmed_ts")),
                          age(delivery.get("published_ts"), delivery.get("confirmed_ts")))
                youtube_md.append("| " + " | ".join(cell(v) for v in values) + " |")
                youtube_log.append(clean(f"{values[0]} | published {values[1]} | first observed {values[2]} | "
                                         f"confirmed {values[3]} | observed wait {values[4]} | publication age {values[5]}"))
        youtube_md += ["", "<details>", "<summary>YouTube discovery and queue details</summary>", "", *details, "", "</details>"]
    lines += ["", "### Activity", "", *[f"- {report}" for report in activity], *youtube_md, "",
              "### Source diagnostics", "", "<details>", "<summary>Request counts and timing</summary>", "",
              *source_md, f"- run took {duration}", "", "</details>", "",
              "### Persistence boundary", "",
              "- repository commit/push: not observed here; see the subsequent workflow persistence step."]
    text = "\n".join(lines)
    # No Markdown dashboard duplicated into the console; retain every report in source order.
    console = ["GAME-EXPRESS | RUN OVERVIEW", f"Mode: {mode} | Application: {status}",
               f"Instance: {instance} | Build: {revision} | Duration: {duration}",
               f"Warnings: {len(warnings)} | Errors: {len(ctx.errors)}", *[clean(note) for note in notes],
               "", "ATTENTION"]
    console += [f"ERROR | {clean(value)}" for value in ctx.errors]
    console += [f"WARNING | {clean(value)}" for value in warnings]
    if not warnings and not ctx.errors:
        console.append("No warnings or errors recorded by the application.")
    console += ["", "ACTIVITY", *[f"- {report}" for report in activity], *youtube_log, "", "SOURCE DIAGNOSTICS",
                *source_log, f"run took {duration}", "", "PERSISTENCE",
                "repository commit/push: not observed here; see the subsequent workflow persistence step."]
    log.info("\n%s", "\n".join(console))
    for level, values in (("warning", warnings), ("error", ctx.errors)):
        for value in values:
            print(f"::{level}::{_annotation_text(value)}")
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except OSError as exc:
            log.warning("Could not append workflow summary (%s)", type(exc).__name__)


async def run_news(ctx: Ctx) -> None:
    """Independent opt-in official news. No schedule/code mirror or catch-all routing.

    Persist progress per part using the existing atomic state writer. Cross-process failures
    after Discord accepts but before state is saved remain an inherently ambiguous outcome.
    """
    from .cards import news_payloads
    from .state import stable_hash

    if "news" not in ctx.settings.features or not ctx.active:
        return
    if ctx.settings.test_mode:
        ctx.warnings.append("News test-mode posting is disabled; use preview --kind news or run --only news --dry-run")
        return
    ctx.state.prune_news(ctx.now)
    for key, record in (ctx.state.data.get("news") or {}).items():
        if key not in ctx.settings.news_games:
            record["paused"] = True
    ephemeral = ctx.settings.dry_run or ctx.settings.test_mode

    async def _render_article(src, gm: Game, cand: dict) -> tuple[Item, list[dict], str, int, dict]:
        art = await src.news_article(ctx.fetcher, gm, cand)
        if art is None:
            raise SourceUnavailable("full article unavailable/mismatched; deferred before delivery")
        from .sources.candidate_thumbnail import with_verified_fallback

        art = await with_verified_fallback(ctx.fetcher, art)
        pls = news_payloads(
            gm,
            art,
            timestamps=ctx.settings.news_timestamps,
            expand_full=ctx.settings.news_expand_full,
            max_pages=ctx.settings.news_expand_max_pages,
            max_chars=ctx.settings.news_expand_max_chars,
            max_media=ctx.settings.news_expand_max_media,
        )
        from .media import group_news_media, news_media_available

        # The 40-URL legacy ceiling made an otherwise valid media-heavy article
        # fail before any GET whenever expanded TEXT paging was off. Use the same
        # absolute media safety bound for both layouts; expansion still controls
        # text/page layout only.
        media_cap = ctx.settings.news_expand_max_media
        if not await news_media_available(ctx.fetcher, pls, max_urls=media_cap):
            # One fresh official full response can supply a corrected/renewed URL.
            fresh = await src.news_article(ctx.fetcher, gm, cand)
            if fresh is None or fresh.title != art.title:
                raise SourceUnavailable("media unavailable; fresh official article mismatched")
            art = await with_verified_fallback(ctx.fetcher, fresh)
            pls = news_payloads(
                gm,
                art,
                timestamps=ctx.settings.news_timestamps,
                expand_full=ctx.settings.news_expand_full,
                max_pages=ctx.settings.news_expand_max_pages,
                max_chars=ctx.settings.news_expand_max_chars,
                max_media=ctx.settings.news_expand_max_media,
            )
            if not await news_media_available(ctx.fetcher, pls, max_urls=media_cap):
                raise SourceUnavailable("media unavailable after official refresh; held for retry, not posted")
        pls = await group_news_media(
            ctx.fetcher,
            pls,
            enabled=ctx.settings.news_group_long_strips,
            max_urls=media_cap,
        )
        from .news_animation import prepare as prepare_animation

        planner = ctx.animation_prepare or prepare_animation
        pls, animation_assets = await planner(ctx.fetcher, pls, max_pages=ctx.settings.news_expand_max_pages)
        mod = max(
            int(cand.get("modified_ts") or 0),
            int(getattr(art, "modified_ts", 0) or 0),
        )
        return art, pls, stable_hash(pls), mod, animation_assets

    async def _attach_news_ping(gm: Game, art: Item, base_pls: list[dict], ping: Ping) -> list[dict]:
        """Attach `ping` to container 0 / page 1 of `base_pls` while preserving Components V2 validity."""
        if not ping or not base_pls:
            return base_pls
        import copy as _copy

        from .cards import NEWS_SUPPORT_NOTE, validate_payload

        patched = _copy.deepcopy(base_pls)
        comps0 = patched[0].get("components") or []
        kids0 = comps0[0].get("components") if comps0 and isinstance(comps0[0], dict) else None
        if kids0 and isinstance(kids0[0], dict) and kids0[0].get("type") == 10:
            hdr_text = str(kids0[0].get("content") or "")
            if ping.text not in hdr_text:
                kids0[0]["content"] = f"{hdr_text} · {ping.text}"
            patched[0]["allowed_mentions"] = ping.allowed_mentions
            for extra_page in patched[1:]:
                extra_page["allowed_mentions"] = {"parse": []}
            if not validate_payload(patched[0]):
                return patched
            # The article was valid before the mention. Move the smallest suffix of
            # its first message to a continuation, preserving every component and its
            # order. This only runs at the boundary; ordinary cards are unchanged.
            # In particular, do not re-render an already grouped media strip or
            # truncate an article merely to make room for the byline mention.
            first = patched[0]
            moved = []
            while validate_payload(first):
                containers = first.get("components") or []
                if not containers:
                    break
                last = containers[-1]
                if last.get("type") != 17:
                    break
                children = last.get("components") or []
                if len(containers) > 1:
                    moved.insert(0, containers.pop())
                    continue
                if len(children) <= 1:
                    break  # the header itself cannot fit
                child = children.pop()
                if moved and moved[0].get("_same_container"):
                    moved[0]["components"].insert(0, child)
                else:
                    continuation_container = _copy.deepcopy(last)
                    continuation_container["components"] = [child]
                    continuation_container["_same_container"] = True
                    moved.insert(0, continuation_container)
                # Never strand the supporter note: when the boundary leaves the note alone on the
                # continuation, its divider and link buttons travel with it, and the note itself
                # is never split (its trailing emoji would land on a message of its own).
                if (len(moved) == 1 and moved[0].get("_same_container")
                        and len(moved[0].get("components") or []) == 1
                        and moved[0]["components"][0].get("content") == NEWS_SUPPORT_NOTE):
                    page_children = containers[-1].get("components") or []
                    while len(page_children) > 1 and page_children[-1].get("type") in (1, 14):
                        moved[0]["components"].insert(0, page_children.pop())
            # When the boundary lands in a text block, retain as much of it as
            # possible on page one using the news renderer's markdown-safe splitter.
            # Unsplittable text stays intact on the continuation instead.
            if moved and moved[0].get("_same_container") and moved[0].get("components"):
                child = moved[0]["components"][0]
                if child.get("type") == 10 and child.get("content") != NEWS_SUPPORT_NOTE:
                    from .cards import MAX_TEXT_TOTAL, _split_expanded_text, text_length

                    room = MAX_TEXT_TOTAL - text_length(first.get("components") or [])
                    body = str(child.get("content") or "")
                    pieces = _split_expanded_text(body, room) if room > 0 else None
                    if pieces and len(pieces) > 1:
                        cut = 0
                        size = 0
                        while cut < len(pieces) - 1 and size + len(pieces[cut]) <= room:
                            size += len(pieces[cut])
                            cut += 1
                        first_piece = _copy.deepcopy(child)
                        first_piece["content"] = "".join(pieces[:cut])
                        remainder = _copy.deepcopy(child)
                        remainder["content"] = "".join(pieces[cut:])
                        containers[-1]["components"].append(first_piece)
                        moved[0]["components"][0] = remainder
            for component in moved:
                component.pop("_same_container", None)
            if moved:
                continuation = {"flags": first["flags"], "allowed_mentions": {"parse": []},
                                "components": moved}
                if not validate_payload(first) and not validate_payload(continuation):
                    from .cards import renumber_page_labels

                    return renumber_page_labels([first, continuation, *patched[1:]])
        # Never let optional mention formatting prevent the original article from posting.
        ctx.warnings.append(f"{gm.short} news {art.id}: reveal mention did not fit; attempting article without ping")
        return base_pls

    # Feature 3's roster is NEWS_GAMES itself: a game delivers news whenever it is listed
    # here and not retired — independent of `enabled`, which gates features 1/2/4/5
    # (Burn Nor Blaze is news-only and stays enabled=false for those).
    backfill = ctx.settings.env.get("NEWS_BACKFILL", "").strip() == "1"
    try:
        backfill_limit = int(str(ctx.settings.env.get("NEWS_BACKFILL_LIMIT", "") or "20").strip() or "20")
    except ValueError:
        backfill_limit = 20
    backfill_limit = max(1, backfill_limit)
    registry = ctx.games_all or load_games()
    # The active-run view (and the test harness) may replace Game objects in ctx.games —
    # e.g. flipping `reveal_ping` back on for a mechanics test — so those objects win
    # over the registry copies of the same key; the registry only fills the rest.
    by_key = {g.key: g for g in ctx.games}
    for g in registry.values():
        by_key.setdefault(g.key, g)
    retired = retired_games()
    games_filter = ctx.settings.games_filter
    news_roster = [g for g in by_key.values()
                   if g.key in ctx.settings.news_games and g.key not in retired
                   and (not games_filter or g.key in games_filter)]
    for game in news_roster:
        source = news_reader_module(game)
        if source is None:
            ctx.report.append(f"ℹ️ {game.short} standard news: inactive (no news reader configured)")
            continue
        hook = ctx.settings.webhook("news", game.key)
        if not hook:
            ctx.warnings.append(f"{game.short} news: missing dedicated webhook; no request or bootstrap")
            continue
        record = ctx.state.data.get("news", {}).get(game.key, {})
        fp = webhook_fingerprint(hook)
        # Include thread routing in the non-secret fingerprint (same webhook can target threads).
        fp = stable_hash([fp, hook.partition("?")[2]])
        if record.get("route") and record["route"] != fp:
            ctx.warnings.append(f"{game.short} news: destination changed; review news state before resuming")
            continue
        day_only = bool(getattr(source, "DAY_ONLY", False))
        floor_hint = record.get("floor")
        if backfill and (floor_hint is None or floor_hint == 0):
            # Backfill scans the full listing; normal runs keep the 48h discovery window.
            since = 1
        elif day_only and floor_hint:
            # Day-granularity rows (UTC midnight) can never exceed an intra-day floor
            # instant: filtering at `floor + 1` would drop the whole baseline day and
            # lose every article published after the seed on it (Silver's letter,
            # Monitor #2307). The seed-time id set below keeps the pre-seed listing out.
            since = max(ctx.now - 48 * 3600, int(floor_hint) - int(floor_hint) % 86400)
        else:
            since = max(ctx.now - 48 * 3600, int(floor_hint or 0) + 1)
        try:
            rows = await source.discover_news(ctx.fetcher, game, since)
        except (aiohttp.ClientError, OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
            ctx.warnings.append(RetryableWarning(
                f"{game.short} news: invalid discovery ({type(exc).__name__}); retry"))
            continue
        if rows is None:
            ctx.warnings.append(RetryableWarning(f"{game.short} news: discovery unavailable; no baseline advanced"))
            continue
        record = ctx.state.news_record(game.key)
        # The opt-in reveal ping is one global switch for every game that takes it; a game can
        # opt out in games.json (`Game.reveal_ping`). Wuthering Waves does: its official site
        # repeats the reveal the twitter/X pipeline already delivers as a card (that pipeline has
        # no reveal ping yet), so Feature 3 posts the news silently while every hoyoverse game
        # keeps its ping.
        rev_ping_cfg = ctx.settings.reveal_ping(game.key, allowed=game.reveal_ping)
        if "floor" not in record or record.get("paused"):
            # Normal runs seed a silent baseline (historical articles are never posted).
            # NEWS_BACKFILL=1 deliberately opens an empty floor for a never-baselined
            # game so its oldest unposted articles post first, oldest-first and capped.
            seed_floor = 0 if (backfill and "floor" not in record and not record.get("paused")) else ctx.now
            record.update(floor=seed_floor, route=fp, paused=False)
            record.setdefault("records", {})
            if seed_floor and day_only:
                # Day-only sources cannot tell a same-day pre-seed article from a
                # same-day post-seed one by timestamp alone (both are UTC midnight),
                # so the ids visible at the baseline moment are remembered here and
                # excluded from later eligibility while later discoveries still post.
                record["seeded"] = {str(row.get("id")): int(row.get("ts") or 0)
                                    for row in rows
                                    if isinstance(row, dict) and row.get("id") is not None}
            if rev_ping_cfg:
                from .reveal_ping import ensure_reveal_baseline

                ensure_reveal_baseline(record, ctx.now)
            if not ephemeral:
                ctx.state.save()
            if seed_floor:
                ctx.report.append(f"🌱 {game.short} news: silent baseline; historical articles not posted")
                continue
            ctx.report.append(f"⏬ {game.short} news: backfill floor opened; oldest articles post first")
        backfill_open = backfill and record.get("floor") == 0
        if backfill_open:
            # Historical catch-up must never attach a fresh reveal ping to an old article.
            rev_ping_cfg = None
        record.setdefault("route", fp)
        records = record.setdefault("records", {})
        sched_game = (ctx.state.data.get("schedule") or {}).get(game.key)
        if rev_ping_cfg:
            from .reveal_ping import ensure_reveal_baseline

            known_reruns: list[str] = []
            if isinstance(sched_game, dict):
                for srec in sched_game.values():
                    bdict = ((srec.get("data") or {}).get("banners") or {}) if isinstance(srec, dict) else {}
                    for rname in bdict.get("reruns") or []:
                        if isinstance(rname, str) and rname:
                            known_reruns.append(rname)
            ensure_reveal_baseline(record, ctx.now, known_rerun_names=known_reruns)
        min_ts = 1 if record["floor"] == 0 else ctx.now - 48 * 3600
        if day_only and record["floor"]:
            # Floor at day granularity: rows dated the baseline day are admitted only
            # when they were NOT part of the seed listing (see `seeded` above); rows
            # from later days clear the plain `> floor` test as usual.
            floor = int(record["floor"])
            floor_day = floor - floor % 86400
            seeded = record.get("seeded") if isinstance(record.get("seeded"), dict) else {}
            eligible = [
                row for row in rows
                if min_ts <= row["ts"] <= ctx.now
                and (row["ts"] > floor
                     or (floor_day <= row["ts"] and str(row["id"]) not in seeded))
            ]
        else:
            eligible = [row for row in rows if record["floor"] < row["ts"] <= ctx.now
                        and row["ts"] >= min_ts]
        failures = attempted = delivered = edited = 0
        # Media heal (Monitor #4909): pages whose create/edit response carried a cold tile.
        heal_queue: list[tuple[str, str, dict, list[str]]] = []
        # Rolling republications spotted in the posted branch below: article id -> previous record ts.
        republish_notes: dict[str, int] = {}

        def _queue_media_heal(article_id: str, message_id: str | None, payload: dict, message: object,
                              *, _queue=heal_queue, _short=game.short) -> None:
            if ephemeral or not ctx.settings.news_media_heal or not message_id or payload.get("attachments"):
                return
            if not isinstance(message, dict):
                return          # dry-run / no create response: nothing was delivered to re-read
            own = payload_media_urls(payload)
            if not own:
                return          # a text-only card has no tiles to heal
            # Whole-set pass (not only create-time cold tiles): Discord's metadata can
            # claim a tile loaded while the client still shows it broken (Rebecca card,
            # Monitor #2307), so every media card is queued and heal_media re-reads +
            # actively probes the complete set after the grace period.
            cold = [u for u in unresolved_media_urls(message) if u in own]
            _queue.append((article_id, message_id, payload, sorted(own)))
            log.info("[%s news %s] media heal queued: whole set %d media, %d cold at create, message %s",
                     _short, article_id, len(own), len(cold), message_id)
        # Finish known partial deliveries even if the discovery page/window has moved on.
        for key, rec in records.items():
            if not isinstance(rec, dict) or rec.get("status") != "partial":
                continue
            saved_row = rec.get("row")
            if not isinstance(saved_row, dict) or "id" not in saved_row or "ts" not in saved_row:
                failures += 1
                ctx.warnings.append(
                    f"{game.short} news {key}: incomplete partial delivery state; manual review required"
                )
                continue
            if not any(row["id"] == key for row in eligible):
                eligible.append(saved_row)
        eligible.sort(key=lambda value: (value["ts"], value["id"]))
        sched_url_updated: dict[str, int] = {}
        if isinstance(sched_game, dict):
            for srec in sched_game.values():
                if not isinstance(srec, dict):
                    continue
                sdata = srec.get("data")
                surl = str(sdata.get("source_url") or "") if isinstance(sdata, dict) else ""
                supd = int(srec.get("updated_at") or 0)
                if surl and supd > 0:
                    sched_url_updated[surl] = max(sched_url_updated.get(surl, 0), supd)

        # Process every discovered eligible row in publication order. The stored
        # cursor remains diagnostic only, never a floor or delivery checkpoint.
        for row in eligible:
            if backfill_open and (delivered >= backfill_limit
                                  or (ctx.run_deadline and time.monotonic() >= ctx.run_deadline - 90)):
                # Backfill is a manual catch-up: bound each run so a large historical
                # listing cannot exhaust the workflow timeout; records persist and the
                # next dispatch continues from the same floor.
                ctx.warnings.append(RetryableWarning(
                    f"{game.short} news: backfill paused after {delivered} delivered this run; continues next run"))
                break
            rec = records.get(row["id"])
            if rec and rec.get("status") == "posted":
                msgs = rec.get("messages")
                rec_ts = int(rec.get("ts") or row["ts"])
                prev_mod = max(rec_ts, int(rec.get("modified_ts") or 0))
                # Day-only listings carry no modification instant, and some publishers
                # re-date a rolling article in place (same id, newer publish day —
                # Silver Palace's cumulative "Fixes and Optimizations" notice): the
                # publish day advancing past the delivered record's day is then the
                # republication signal. Same-day edits stay covered by the bounded
                # recheck signatures below.
                republished = day_only and int(row.get("ts") or 0) > rec_ts
                redeliver = False
                if source is hoyolab:
                    art_url = hoyolab.ARTICLE_URL.format(row["id"])
                elif source is kuro:
                    art_url = kuro.LINK.format(row["id"])
                else:
                    # Site readers carry their canonical URL on the row itself.
                    art_url = str(row.get("url") or "")
                # Official HoYoLAB / Kuro backstage CMS edits can update getPostFull / detail.json
                # shortly after publication without bumping getNewsList.last_modify_time or
                # MainMenu.updateTime (verified live on HSR 4.7 / 47210911). Every newly delivered
                # article records [delivered_at, stage, sig] in record["rechecks"] for two bounded
                # post-delivery checks (t+5m and t+25m within 3h), while row_mod > prev_mod covers
                # explicit edits and schedule-detected post updates across the 48h window.
                rechecks = record.get("rechecks") if isinstance(record.get("rechecks"), dict) else {}
                rc_entry = rechecks.get(row["id"])
                row_mod = int(row.get("modified_ts") or 0)
                if not row_mod and not isinstance(rc_entry, list):
                    row_mod = sched_url_updated.get(art_url, 0)
                if isinstance(rc_entry, list) and len(rc_entry) == 3:
                    deliv_at = int(rc_entry[0] or 0)
                    cur_stage = int(rc_entry[1] or 0)
                    rc_sig = str(rc_entry[2] or "")
                    elapsed = ctx.now - deliv_at if deliv_at > 0 else 0
                    target_stage = 2 if 1500 <= elapsed <= 10800 else (1 if 300 <= elapsed < 1500 else 0)
                    need_recheck = target_stage > cur_stage
                else:
                    deliv_at, cur_stage, rc_sig, target_stage, need_recheck = 0, 0, "", 0, False
                # One bounded migration for the shared heading/body fitting refinement.
                # Discovery/route/48h/receipt guards above still apply. Only the
                # explicitly reviewed delivery receipts can request this migration;
                # the ordinary CMS edit path remains independent.
                from .news_format_repair import eligible as layout_repair_eligible

                format_checks = record.get("heading_fit_checks")
                if not isinstance(format_checks, dict):
                    format_checks = {}
                format_status = format_checks.get(row["id"], 0)
                format_recheck = (type(format_status) is int and -3 < format_status < 1
                                  and layout_repair_eligible(game.key, row, rec))
                if (
                    rec.get("excluded")
                    or (row_mod <= prev_mod and not need_recheck and not format_recheck and not republished)
                    or not isinstance(msgs, list)
                    or not msgs
                    or any(not isinstance(m, str) or not m for m in msgs)
                ):
                    continue
                if format_recheck:
                    record["heading_fit_checks"] = format_checks
                    format_checks[row["id"]] = format_status - 1
                    if not ephemeral:
                        ctx.state.save()
                try:
                    item, payloads, signature, eff_mod, animation_assets = await _render_article(source, game, row)
                    if format_recheck:
                        from .textutil import has_mixed_article_list

                        if not has_mixed_article_list(item.article_blocks):
                            format_checks[row["id"]] = 1
                            if not ephemeral:
                                ctx.state.save()
                            if row_mod <= prev_mod and not need_recheck:
                                continue
                    eff_mod = max(eff_mod, row_mod)
                    known_sig = rc_sig or rec.get("edit_sig")
                    next_stage = max(cur_stage, target_stage)
                    if known_sig == signature:
                        if format_recheck:
                            format_checks[row["id"]] = 1
                        if eff_mod > prev_mod:
                            rec["modified_ts"] = eff_mod
                        if republished:
                            rec["ts"] = int(row["ts"])
                            rec["edit_sig"] = signature
                        if deliv_at > 0:
                            record.setdefault("rechecks", {})[row["id"]] = [deliv_at, next_stage, signature]
                        if not ephemeral:
                            ctx.state.save()
                        continue
                    if rec.get("has_gif_uploads") or animation_assets:
                        ctx.warnings.append(
                            f"{game.short} news {row['id']}: animated attachment edit needs manual review; unchanged"
                        )
                        if republished:
                            rec["ts"] = int(row["ts"])
                            if not ephemeral:
                                ctx.state.save()
                        continue
                    if len(payloads) != len(msgs):
                        if republished:
                            # The new incarnation outgrew the delivered card set; an in-place
                            # edit cannot add messages, so it is delivered as a fresh post
                            # below (previous messages stay in-channel, untouched).
                            redeliver = True
                        else:
                            if format_recheck:
                                format_checks[row["id"]] = 1
                            if eff_mod > prev_mod:
                                rec["modified_ts"] = eff_mod
                            if deliv_at > 0:
                                record.setdefault("rechecks", {})[row["id"]] = [deliv_at, next_stage, signature]
                            if not ephemeral:
                                ctx.state.save()
                            ctx.warnings.append(
                                f"{game.short} news {row['id']}: edited page count changed "
                                f"({len(msgs)} -> {len(payloads)}); skipped in-place edit"
                            )
                            continue
                    if not redeliver:
                        saved_ping_raw = str(rec.get("reveal_ping") or "").strip()
                        if saved_ping_raw:
                            from .config import parse_ping

                            saved_ping = parse_ping(saved_ping_raw)
                            if saved_ping:
                                payloads = await _attach_news_ping(game, item, payloads, saved_ping)
                                if payloads[0].get("allowed_mentions") != saved_ping.allowed_mentions:
                                    # The byline mention could not be restored: an edit would silently
                                    # drop it from a card that was published with it.
                                    if eff_mod > prev_mod:
                                        rec["modified_ts"] = eff_mod
                                    if not ephemeral:
                                        ctx.state.save()
                                    ctx.warnings.append(
                                        f"{game.short} news {row['id']}: reveal mention no longer fits; "
                                        "skipped in-place edit"
                                    )
                                    if republished:
                                        rec["ts"] = int(row["ts"])
                                        if not ephemeral:
                                            ctx.state.save()
                                    continue
                        if len(payloads) != len(msgs):
                            # Reflowing the byline mention added or moved a page; `zip` would silently
                            # drop the tail and publish a shorter card than the source article.
                            if eff_mod > prev_mod:
                                rec["modified_ts"] = eff_mod
                            if not ephemeral:
                                ctx.state.save()
                            ctx.warnings.append(
                                f"{game.short} news {row['id']}: edited page count changed "
                                f"({len(msgs)} -> {len(payloads)}); skipped in-place edit"
                            )
                            if republished:
                                rec["ts"] = int(row["ts"])
                                if not ephemeral:
                                    ctx.state.save()
                            continue
                        deleted_404 = False
                        for mid, payload in zip(msgs, payloads):
                            res = await ctx.webhook.edit(hook, mid, payload)
                            if res.status == 404:
                                deleted_404 = True
                                ctx.warnings.append(
                                    f"{game.short} news {row['id']}: message {mid} deleted on Discord (404); skipped edit"
                                )
                                break
                            if not res.ok:
                                raise ValueError(f"Discord edit failed ({res.status}); retry required")
                            rec.setdefault("delivered_at", ctx.now)
                            _queue_media_heal(row["id"], mid, payload, res.message)
                        if eff_mod > rec_ts:
                            rec["modified_ts"] = eff_mod
                        if republished:
                            rec["ts"] = int(row["ts"])
                        if format_recheck:
                            format_checks[row["id"]] = 1
                        if not deleted_404:
                            record.setdefault("rechecks", {})[row["id"]] = [deliv_at or ctx.now, next_stage or 2, signature]
                            if eff_mod > rec_ts or republished:
                                rec["edit_sig"] = signature
                            edited += 1
                            ctx.report.append(
                                f"✏️ {game.short} news: edited {item.id} ({len(payloads)} message(s), "
                                f"{sum(len(p['components']) for p in payloads)} container(s))"
                            )
                        elif deliv_at > 0:
                            record.setdefault("rechecks", {})[row["id"]] = [deliv_at, next_stage or 2, rc_sig]
                        if not ephemeral:
                            ctx.state.save()
                except SourceUnavailable as exc:
                    failures += 1
                    ctx.warnings.append(RetryableWarning(f"{game.short} news {row['id']} edit: {exc}"))
                except Exception as exc:  # noqa: BLE001 — hold single edit retry without aborting remaining news
                    failures += 1
                    ctx.warnings.append(f"{game.short} news {row['id']} edit: {type(exc).__name__}: {exc}")
                if redeliver:
                    republish_notes[row["id"]] = rec_ts
                    records.pop(row["id"], None)
                    rec = None
                else:
                    continue
            attempted += 1
            if rec is None and len(records) >= 500:
                ctx.warnings.append(f"{game.short} news: state capacity reached; safe cleanup deferred admission")
                break
            record["cursor"] = [row["ts"], row["id"]]
            try:
                # Official news delivery is strictly independent of schedule, schedule mirrors,
                # codes, and preload/maintenance started alerts (Monitor #456 / GI 47151000).
                # Schedule classification or mirror routing never suppresses an eligible official
                # article. Previously persisted legacy entries carrying {"status": "posted",
                # "excluded": "schedule"} stay marked "posted" above so historical articles are
                # never mass-reposted on rollout without separate operator authorization.
                if rec is not None:
                    if rec.get("ambiguous"):
                        raise ValueError(
                            "partially delivered article had an ambiguous webhook outcome; manual review required"
                        )
                    msgs = rec.get("messages")
                    if (
                        not isinstance(msgs, list)
                        or not msgs
                        or any(not isinstance(m, str) or not m for m in msgs)
                        or not rec.get("signature")
                    ):
                        raise ValueError("incomplete partial delivery state; manual review required")
                item, payloads, signature, eff_mod, animation_assets = await _render_article(source, game, row)
                if rec is not None and rec.get("signature") != signature:
                    raise ValueError("partially delivered article changed; manual review required")
                if rec is None:
                    rec = {"status": "partial", "ts": row["ts"], "row": row,
                           "signature": signature, "messages": []}
                    if animation_assets:
                        rec["has_gif_uploads"] = True
                reveal_match = None
                should_reveal_ping = False
                if rev_ping_cfg and len(rec["messages"]) == 0 and row["id"] not in republish_notes:
                    from .reveal_ping import classify_character_reveal, evaluate_reveal_ping_decision

                    reveal_match = classify_character_reveal(game.key, item)
                    if reveal_match is not None:
                        should_reveal_ping, _ = evaluate_reveal_ping_decision(
                            record,
                            reveal_match,
                            published_ts=int(item.published_ts or row["ts"] or 0),
                        )
                        if should_reveal_ping and animation_assets:
                            should_reveal_ping = False
                            ctx.warnings.append(f"{game.short} news {row['id']}: reveal ping omitted for animated attachment safety")
                        if should_reveal_ping:
                            payloads = await _attach_news_ping(game, item, payloads, rev_ping_cfg)
                            should_reveal_ping = payloads[0].get("allowed_mentions") == rev_ping_cfg.allowed_mentions
                elif rec.get("reveal_ping"):
                    from .config import parse_ping

                    resumed_ping = parse_ping(str(rec["reveal_ping"]))
                    if resumed_ping:
                        payloads = await _attach_news_ping(game, item, payloads, resumed_ping)
                if len(rec["messages"]) > len(payloads):
                    raise ValueError("incomplete partial delivery state; manual review required")
                start_page_idx = len(rec["messages"])
                for rel_idx, payload in enumerate(payloads[start_page_idx:]):
                    attachments = payload.get("attachments") or []
                    if attachments:
                        files = {entry["filename"]: animation_assets[entry["filename"]] for entry in attachments}
                        result = await ctx.webhook.send(hook, payload, stop_on_ambiguous=True, files=files)
                    else:
                        result = await ctx.webhook.send(hook, payload, stop_on_ambiguous=True)
                    if result.ambiguous or (result.ok and not result.message_id):
                        # Discord may have accepted page 1 and its mention. Treat that reveal
                        # as delivered for dedup until an operator reconciles the held article.
                        if start_page_idx == 0 and rel_idx == 0 and reveal_match is not None:
                            from .reveal_ping import commit_reveal_delivery

                            commit_reveal_delivery(record, reveal_match,
                                                   published_ts=int(item.published_ts or row["ts"] or 0),
                                                   now=ctx.now, pinged=should_reveal_ping)
                        rec["ambiguous"] = True
                        records[row["id"]] = rec
                        if not ephemeral:
                            ctx.state.save()
                        raise ValueError("ambiguous Discord webhook outcome; held to prevent duplicate repost")
                    if not result.ok:
                        raise ValueError(f"Discord delivery failed ({result.status}); retry required")
                    rec["messages"].append(result.message_id)
                    rec["delivered_at"] = ctx.now
                    _queue_media_heal(row["id"], result.message_id, payload, result.message)
                    if start_page_idx == 0 and rel_idx == 0 and reveal_match is not None:
                        from .reveal_ping import commit_reveal_delivery

                        commit_reveal_delivery(
                            record,
                            reveal_match,
                            published_ts=int(item.published_ts or row["ts"] or 0),
                            now=ctx.now,
                            pinged=should_reveal_ping,
                        )
                        if should_reveal_ping:
                            rec["reveal_ping"] = rev_ping_cfg.text
                    records[row["id"]] = rec
                    if not ephemeral:
                        ctx.state.save()
                rec["status"] = "posted"
                record.setdefault("rechecks", {})[row["id"]] = [ctx.now, 0, signature]
                if eff_mod > int(rec.get("ts") or 0):
                    rec["modified_ts"] = eff_mod
                    rec["edit_sig"] = signature
                rec.pop("row", None)
                rec.pop("signature", None)
                if not ephemeral:
                    ctx.state.save()
                delivered += 1
                reveal_note = (
                    f" [reveal ping: {reveal_match.character}]"
                    if (reveal_match is not None and should_reveal_ping)
                    else ""
                )
                ctx.report.append(f"📰 {game.short} news: delivered {item.id} ({len(payloads)} message(s), "
                                  f"{sum(len(p['components']) for p in payloads)} container(s)){reveal_note}")
            except SourceUnavailable as exc:
                failures += 1
                ctx.warnings.append(RetryableWarning(f"{game.short} news {row['id']}: {exc}"))
            except Exception as exc:  # noqa: BLE001 — hold single article without aborting remaining news
                failures += 1
                ctx.warnings.append(f"{game.short} news {row['id']}: {type(exc).__name__}: {exc}")
            _repub_from = republish_notes.pop(row["id"], None)
            if _repub_from is not None:
                _new_rec = records.get(row["id"])
                if isinstance(_new_rec, dict) and _new_rec.get("status") == "posted":
                    _new_rec["republished_from_ts"] = _repub_from
                    if not ephemeral:
                        ctx.state.save()
                    ctx.report.append(f"♻️ {game.short} news: republished {row['id']} as a new post "
                                      f"(previous delivery at ts {_repub_from} left unchanged)")
        # The scan below is cheap and must also reach pre-fix records that carry
        # neither `delivered_at` nor a schedule yet, so it is gated only by the
        # operator switch; the webhook's own capability gates everything inside.
        if ctx.settings.news_media_heal:
            heal = getattr(ctx.webhook, "heal_media", None)
            if heal is not None:

                def _heal_note(outcome: str) -> str:
                    return {
                        "edited": "re-sent identically (Discord had not loaded it)",
                        "resolved": "loaded on its own; no edit",
                        "unverified": "could not re-read the message; no blind edit",
                    }.get(outcome, outcome)

                armed = False
                if heal_queue:
                    # One grace period for the whole batch, then revalidate each page; the webhook
                    # pacer already spaces the re-read/edit requests.
                    await asyncio.sleep(ctx.settings.news_media_heal_delay)
                    for article_id, mid, payload, owned in heal_queue:
                        try:
                            outcome = await heal(hook, mid, payload, owned)
                        except Exception as exc:  # noqa: BLE001 — a heal never fails a delivered card
                            outcome = f"failed ({type(exc).__name__})"
                        ctx.report.append(f"🩹 {game.short} news: media heal {article_id} — "
                                          f"whole set ({len(owned)} media), {_heal_note(outcome)}")
                        healed_rec = records.get(article_id)
                        if isinstance(healed_rec, dict) and healed_rec.get("status") == "posted":
                            healed_rec["media_recheck"] = {"next": ctx.now + 600,
                                                           "until": ctx.now + 6 * 3600,
                                                           "passes": 0}
                            armed = True
                # Second-chance pass over cards delivered by EARLIER runs: a tile can fail
                # after the create-time grace period (the client shows a broken tile while
                # Discord's metadata looked fine), so recently delivered cards are re-read
                # and actively probed again. Every card carries a small persisted schedule
                # (`media_recheck`: next attempt, six-hour expiry, attempt count): the first
                # probe lands ten minutes after delivery, a healthy card parks itself until
                # its window closes, and a card whose cure does not stick gets at most three
                # attempts before it stops for good — a busy day can never become a probe
                # storm. Cards delivered before this schedule existed are armed once here
                # (six hours back), which is how pre-fix deliveries still get their heal.
                if not ephemeral:
                    mutated = armed
                    for _aid, rec in records.items():
                        if not (isinstance(rec, dict) and rec.get("status") == "posted"
                                and "media_recheck" not in rec):
                            continue
                        # Cards delivered before `delivered_at` existed anchor on their
                        # publish instant instead — that is how pre-fix deliveries
                        # (WuWa detail/6015) still enter the window.
                        anchor = int(rec.get("delivered_at") or rec.get("ts") or 0)
                        if not (anchor and anchor <= ctx.now - 600
                                and anchor >= ctx.now - 6 * 3600):
                            continue
                        if not any(isinstance(mid, str) and mid.isdigit()
                                   for mid in rec.get("messages") or []):
                            continue
                        rec["media_recheck"] = {"next": anchor + 600,
                                                "until": anchor + 6 * 3600,
                                                "passes": 0}
                        mutated = True
                    due: list[tuple[int, str]] = []
                    for aid, rec in records.items():
                        if not isinstance(rec, dict):
                            continue
                        marker = rec.get("media_recheck")
                        if not isinstance(marker, dict):
                            continue
                        if not (int(marker.get("next") or 0) <= ctx.now < int(marker.get("until") or 0)
                                and int(marker.get("passes") or 0) < 3):
                            continue
                        due.append((int(marker.get("next") or 0), aid))
                    budget = 6
                    for _next, aid in sorted(due):
                        if budget <= 0:
                            break
                        rec = records[aid]
                        outcomes: list[str] = []
                        for mid in rec.get("messages") or []:
                            if not (isinstance(mid, str) and mid.isdigit()) or budget <= 0:
                                continue
                            budget -= 1
                            try:
                                outcome = await heal(hook, mid, None, None)
                            except Exception as exc:  # noqa: BLE001
                                outcome = f"failed ({type(exc).__name__})"
                            outcomes.append(outcome)
                            ctx.report.append(f"🩹 {game.short} news: media recheck {aid} — "
                                              f"{_heal_note(outcome)}")
                        if not outcomes:
                            continue                        # budget spent: scheduled for the next run
                        marker = rec["media_recheck"]
                        if all(value == "resolved" for value in outcomes):
                            marker["next"] = int(marker.get("until") or 0)   # healthy: parked for good
                        else:
                            marker["passes"] = int(marker.get("passes") or 0) + 1
                            marker["next"] = (int(marker.get("until") or 0) if marker["passes"] >= 3
                                              else ctx.now + 900)
                        mutated = True
                    if mutated:
                        ctx.state.save()
        extra_edit = f", edited={edited}" if edited else ""
        ctx.report.append(f"📰 {game.short} news: discovered={len(rows)}, eligible={len(eligible)}, "
                          f"attempted={attempted}, delivered={delivered}, deferred/error={failures}{extra_edit}")
