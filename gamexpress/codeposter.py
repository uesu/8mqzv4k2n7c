"""Redemption-code poster.

Admission: a current active non-Reddit report is required. Reddit-only codes wait
for another configured source; official Reddit and citations cannot self-confirm.
Non-Reddit source type, family and validator status do not rank admission.
Parser/freshness/expiry checks, quiet baselines and delivery receipts still apply.
First run for a game = silent seed (existing codes are recorded, not posted).

Expiry dates: when a source gives an explicit valid-until date (the fandom wikis do) and it
has passed, the code counts as EXPIRED for established games (wikis often leave 24-hour
livestream codes under "Active" for days; aggregators never delete anything). NTE/Endfield
conflicting active and expired claims retain the normal active-evidence gate and display TBA.
PromoGacha is an aggregator: its entries count as the upstream they were copied from.

Posted cards are not marked expired automatically. Guarded cards may still receive
a silent correction when a known deadline changes or becomes disputed.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time

from .cards import codes_card, codes_chunk_size, codes_payloads, mark_test
from .config import Game
from .discord import webhook_fingerprint
from .models import CodeHit, RetryableWarning
from .sources.codes import (
    extract_codes_from_text,
    extract_exact_social_codes,
    family,
    social_expiry,
    unsupported_social_restriction,
)

log = logging.getLogger("gamexpress.codes")

MAX_CARDS_PER_RUN = 5     # per game: 50 codes in one run is a broken source, not a real drop
MAX_GUARDED_CODE_RECORDS = 10_000  # fail closed rather than evicting dedup/ambiguous evidence

REWARD_PREFERENCE = ("seria", "ennead", "gachafeed", "ntebuild", "prydwen", "ogc", "hoyolab", "codehub", "wuthering.gg", "fandom", "wiki.gg", "humbao",
                     "x", "kuro", "reddit_official", "reddit")
OFFICIAL = {"hoyolab", "x", "kuro", "reddit_official", "nte_official", "endfield_official", "silverpalace_official"}
REDDIT_SOURCES = frozenset({"reddit", "reddit_official"})
PENDING_DAYS = 14
LAST_SEEN_GRANULARITY = 12 * 3600


def guarded_codes(game: Game) -> bool:
    """Keep strict candidate-code rules independent of schedule feature selection."""
    return bool(game.codes.get("codes_only") or game.codes.get("guarded"))


def reviewed_seed_post(game: Game, code: str, record: dict) -> bool:
    """Opt one exact retained seed into normal admission, never override delivery evidence."""
    selected = game.codes.get("post_seeded_codes", [])
    receipts = ("posted_at", "message_id", "webhook_fp", "msg_codes", "msg_part",
                "card_sources", "card_valid_until", "expired_at")
    return (guarded_codes(game) and isinstance(selected, list) and 0 < len(selected) <= 10
            and all(isinstance(value, str) and 0 < len(value) <= 100 for value in selected)
            and code in selected and record.get("status") == "seeded" and record.get("durable") is True
            and not any(key in record for key in receipts))


def official_hits_from_items(items, *, preserve_case: bool = False, now: float | None = None) -> list[CodeHit]:
    hits: list[CodeHit] = []
    current = time.time() if now is None else now
    for it in items:
        if not it.official:
            continue
        if preserve_case and (type(it.published_ts) not in (int, float) or not 0 < it.published_ts <= current):
            continue
        if it.source == "reddit":
            src = "reddit_official"
        elif it.source in ("nte", "endfield", "silverpalace"):
            if it.game != it.source:
                continue
            src = f"{it.source}_official"
        elif it.source in OFFICIAL:
            src = it.source
        elif preserve_case:
            # Guarded code evidence must come from a known official adapter,
            # never relabel an unknown source as HoYoLAB.
            continue
        else:
            src = "hoyolab"
        extractor = extract_exact_social_codes if preserve_case else extract_codes_from_text
        expired, until = (social_expiry(it.full, now if now is not None else time.time(), it.published_ts)
                          if preserve_case else (False, None))
        if preserve_case and expired and until is None:
            continue  # unresolved deadline is unavailable, not an expired vote
        for code in extractor(it.full):
            if preserve_case and unsupported_social_restriction(it.full, it.game, code):
                continue
            hits.append(CodeHit(code, src, None, verified=True, url=it.url, expired=expired, expires_at=until))
    return hits


def group_hits(hits: list[CodeHit], now: float | None = None, *, codes_only: bool = False) -> dict[str, dict]:
    """Group active and expired evidence; known copies count as their upstream family.

    Family metadata is diagnostic only, never an admission count. For guarded
    games, tracker ancestry is unknown, so all trackers share a family. An uncited Reddit post is a separate publisher, not proof of independent
    provenance; a post citing a tracked source joins the tracker family instead.
    """
    now = time.time() if now is None else now
    grouped: dict[str, dict] = {}
    for h in hits:
        g = grouped.setdefault(h.code, {"sources": set(), "families": set(), "expired_by": set(),
                                        "confirmed_expired_by": set(), "hard_expired_by": set(),
                                        "expired_until": None, "valid_until": None,
                                        "verified": False, "rewards": {}, "urls": [], "expiry_days": set(), "expiry_clock_days": set()})
        if h.expired or (codes_only and type(h.expires_at) is int and h.expires_at > 0 and h.expires_at <= now):
            g["expired_by"].add(h.source)
            if not codes_only or not h.expiry_unconfirmed:
                g["confirmed_expired_by"].add(h.source)
            if h.expires_at and h.expires_at <= now and (not codes_only or not h.expiry_unconfirmed):
                # An explicit valid-until date has passed.
                g["hard_expired_by"].add(h.source)
                g["expired_until"] = min(filter(None, (g["expired_until"], h.expires_at)))
            continue
        g["sources"].add(h.source)
        if codes_only and h.source in {"ogc", "gachafeed", "ntebuild", "prydwen", "fandom", "wiki.gg"}:
            g["families"].add("unverified-trackers")
        else:
            g["families"].add(h.origin or family(h.source))
        if h.expires_on:
            g["expiry_days"].add(h.expires_on)
        if h.expires_at:
            g["expiry_clock_days"].add(time.strftime("%Y-%m-%d", time.gmtime(h.expires_at)))
            g["valid_until"] = min(filter(None, (g["valid_until"], h.expires_at)))
        g["verified"] = g["verified"] or h.verified
        if h.rewards:
            g["rewards"].setdefault(h.source, h.rewards)
        if h.url:
            g["urls"].append(h.url)
    for g in grouped.values():
        if g["expiry_days"] and len(g["expiry_days"] | g["expiry_clock_days"]) > 1:
            # A day-only tracker and an exact-clock source disagree. Retain TBA
            # rather than presenting either end as an agreed precise deadline.
            g["expiry_disputed"] = True
        if (codes_only and "reddit" in g["families"] and "unverified-trackers" in g["families"]
                and not g["sources"] & {"ogc", "gachafeed", "ntebuild", "prydwen", "fandom", "wiki.gg"}):
            # Cited and uncited posts from Reddit alone cannot become two witnesses.
            g["families"].discard("unverified-trackers")
        g["best_rewards"] = next((g["rewards"][s] for s in REWARD_PREFERENCE if s in g["rewards"]), None)
    return grouped


def gate(info: dict, *, guarded: bool = False) -> tuple[bool, str]:
    """A current non-Reddit active report suffices; Reddit-only evidence waits.

    Check current hits, never the retained source-history union. A Reddit citation,
    verified publisher account or multiple Reddit reports is not another source.
    Explicit expiry guards remain separate from admission. Some guarded games
    normalize disputed expiry to TBA in run(); that existing policy is unchanged.
    CodeHub retains historical copies without lifecycle fields: attribution alone
    cannot establish current activity or confirm Reddit. This is not a quorum.
    This checks parsed reports, not actual in-game redemption validity.
    """
    if info.get("hard_expired_by"):
        when = time.strftime("%Y-%m-%d", time.gmtime(info["expired_until"])) if info.get("expired_until") else "?"
        return False, f"expired {when} (valid-until date in {', '.join(sorted(info['hard_expired_by']))})"
    if info["expired_by"]:
        return False, f"listed as expired by {', '.join(sorted(info['expired_by']))}"
    if info["sources"]:
        current = info["sources"] - {"codehub"}
        if not current:
            return False, "historical CodeHub copy; awaiting a current active source"
        if not current - REDDIT_SOURCES:
            return False, "Reddit-only report; awaiting an active non-Reddit source"
        return True, "active source report (redemption unverified)"
    return False, "no current active source report"


async def prefetch(ctx) -> dict[str, list[CodeHit] | None]:
    """Every code source of every game, fetched concurrently (each spec once)."""
    games = ctx.code_games if getattr(ctx, "code_games", None) is not None else ctx.games
    specs = sorted({x for g in games if g.codes.get("ready", True)
                    for x in g.codes.get("sources", []) if x and x != "x"})
    results = await asyncio.gather(*(ctx.code_sources.fetch(sp) for sp in specs))
    return dict(zip(specs, results))


def remember_guarded_deadline(record: dict, info: dict) -> None:
    """Keep dated evidence, but show TBA after conflicting expiry claims."""
    if info.get("expiry_disputed"):
        record["expiry_disputed"] = True
    if record.get("expiry_disputed"):
        return
    deadlines = [v for v in (record.get("valid_until"), info.get("valid_until"), info.get("expired_until"))
                 if type(v) is int and v > 0]
    if deadlines:
        record["valid_until"] = min(deadlines)


def guarded_tracker_spec(spec: str) -> bool:
    """Snapshot-style trackers, not rolling Reddit, X, or official news feeds."""
    return (spec.split(":", 1)[0] in {"ogc-case", "gachafeed", "ntebuild", "prydwen"}
            or spec == "fandom:genshin-impact/Promotional_Code")


def guarded_tracker_marker(game_key: str, spec: str) -> str:
    """Bound marker length and avoid storing arbitrary configured source text in state."""
    return f"codes-source:{game_key}:{hashlib.sha256(spec.encode()).hexdigest()}"


def seed_corroborated(code: str, record: dict, results: dict) -> bool:
    """True when a guarded tracker that did not seed this code now reports it active.

    A late-enrolling snapshot tracker quarantines its first snapshot as silent
    history; the seeding specs are recorded as ``seed_specs`` on the record. If a
    tracker that was already enrolled independently reports the same code active
    in a later run, the code carries fresh corroborated evidence rather than one
    tracker's possibly stale history — the caller still applies gate() and every
    expiry rule before posting. Records seeded before ``seed_specs`` existed (or
    carrying a malformed value) never corroborate this way.
    """
    seed_specs = record.get("seed_specs")
    if not isinstance(seed_specs, list) or not seed_specs or len(seed_specs) > 64:
        return False
    if not all(isinstance(spec, str) and 0 < len(spec) <= 200 for spec in seed_specs):
        return False
    seeded = set(seed_specs)
    return any(
        spec not in seeded and guarded_tracker_spec(spec)
        and any(hit.code == code and not hit.expired for hit in results.get(spec) or [])
        for spec in results)


def usable_guarded_seed(hit: CodeHit, grouped: dict, records: dict, now: int) -> bool:
    rec = records.get(hit.code) or {}
    until = rec.get("valid_until")
    info = grouped.get(hit.code)
    retained_expired = (not rec.get("expiry_disputed") and not (info or {}).get("expiry_disputed")
                        and type(until) is int and 0 < until <= now)
    return (bool(info) and not hit.expired and not info["hard_expired_by"]
            and not retained_expired and rec.get("status") not in ("rejected", "ambiguous"))


def redeem_hint_revision(game: Game) -> str:
    """Only explicitly selected retained messages opt into a footer-only repair."""
    selected = game.codes.get("redeem_hint_edit_messages")
    if (not isinstance(selected, list) or not 0 < len(selected) <= 10
            or any(not isinstance(mid, str) or not mid.isascii() or not mid.isdecimal()
                   or not 1 <= len(mid) <= 32 for mid in selected)):
        return ""
    hint = game.codes.get("redeem_hint")
    return hashlib.sha256(hint.encode()).hexdigest() if isinstance(hint, str) and hint else ""


async def run(ctx) -> None:
    s, now = ctx.settings, ctx.now
    table = await prefetch(ctx)
    games = ctx.code_games if getattr(ctx, "code_games", None) is not None else ctx.games
    for game in games:
        if not game.codes.get("ready", True):
            continue
        specs = [x for x in game.codes.get("sources", []) if x]
        if not specs:
            continue
        hits: list[CodeHit] = []
        results = {spec: table.get(spec) for spec in specs if spec != "x"}
        reachable = 0
        for res in results.values():
            if res is None:
                continue
            reachable += 1
            hits.extend(res)
        official_items = ctx.items.get(game.key, [])
        if guarded_codes(game) and not game.codes.get("codes_only"):
            # Schedule timeline matches are not the detail-validated X code source.
            # Keep them for schedules, but only use separately checked code tweets here.
            official_items = ([it for it in official_items if it.source != "x"]
                              + (getattr(ctx, "code_social_items", {}) or {}).get(game.key, []))
        if guarded_codes(game):
            official_items = [it for it in official_items if it.game == game.key]
        official = official_hits_from_items(official_items, preserve_case=guarded_codes(game), now=now)
        hits.extend(official)
        if not reachable and not official:
            # Source availability is not a code count. A healthy official timeline can
            # contain no code reports (especially before a game's first code release).
            # Neither that condition nor a read-only outage implies an uncertain send.
            x_reachable = getattr(getattr(ctx, "x", None), "reachable", ())
            official_available = (any(it.official and it.game == game.key for it in official_items)
                                  or ("x" in specs and any(a.lower() in x_reachable for a in game.x_accounts)))
            # A reachable timeline with no codes is normal, not activity to log.
            if not official_available:
                ctx.warnings.append(RetryableWarning(
                    f"{game.short}: configured code discovery unavailable this run; retry next run"))
            if not guarded_codes(game) or not ctx.state.is_bootstrapped("codes", game.key):
                continue
        grouped = group_hits(hits, now, codes_only=bool(guarded_codes(game)))
        bootstrapped = ctx.state.is_bootstrapped("codes", game.key)
        records = ctx.state.code_records(game.key)
        strict = guarded_codes(game)
        relaxed_expiry = game.key in ("nte", "endfield", "silverpalace") and strict
        if relaxed_expiry:
            for info in grouped.values():
                if info["sources"] and info["expired_by"]:
                    # A current active report still has to pass the normal checks;
                    # expiry-only evidence cannot qualify a code.
                    info["expiry_disputed"] = True
                    info["expired_by"] = set()
                    info["confirmed_expired_by"] = set()
                    info["hard_expired_by"] = set()
                    info["expired_until"] = None
                    info["valid_until"] = None
            for rec in records.values():
                if rec.get("seed_expiry_conflict"):
                    rec["expiry_disputed"] = True
                    rec.pop("seed_expiry_conflict", None)
                    rec.pop("expiry_conflict_specs", None)
                    if not bootstrapped and rec.get("status") == "pending":
                        rec["status"] = "seeded"  # pre-baseline observation; never backfill
                elif rec.get("expiry_conflict_specs"):
                    rec["expiry_disputed"] = True
                    rec.pop("expiry_conflict_specs", None)
        new_count = sum(1 for code in grouped if code not in records)
        if strict and not bootstrapped and len(records) + new_count > MAX_GUARDED_CODE_RECORDS:
            ctx.warnings.append(f"{game.short}: code seed deferred — durable code ledger capacity exceeded; review required")
            continue
        if strict and not bootstrapped:
            # A deferred seed must not discard explicit expiry evidence that may disappear
            # before a healthy baseline becomes available. This does not mark the seed complete.
            for code, info in grouped.items():
                if not info["hard_expired_by"]:
                    continue
                rec = records.get(code)
                _, why = gate(info)
                if not rec:
                    records[code] = {"status": "rejected", "first_seen": now, "last_seen": now,
                                     "sources": sorted(info["sources"]), "rewards": info["best_rewards"],
                                     "gate": why, "durable": True}
                    rec = records[code]
                elif rec.get("status") in ("pending", "seeded") and not bootstrapped:
                    # A passed explicit deadline settles even a previously held
                    # undated disagreement; retain the deadline, not a dead hold.
                    rec.update(status="rejected", gate=why, durable=True)
                    rec.pop("seed_expiry_conflict", None)
                    rec.pop("expiry_conflict_specs", None)
                remember_guarded_deadline(rec, info)
        if strict and not relaxed_expiry and not bootstrapped:
            # Preserve undated disagreements across a deferred seed as well. A
            # source going offline is not evidence that its expired claim cleared.
            for code, info in grouped.items():
                if not (info["sources"] and info["expired_by"] and not info["hard_expired_by"]):
                    continue
                witnesses = {spec for spec, result in results.items() if result is not None
                             and any(h.code == code and h.expired for h in result)}
                rec = records.get(code)
                if not witnesses or (rec and rec.get("status") not in ("pending", "seeded")):
                    continue
                if not rec:
                    rec = records[code] = {"status": "pending", "first_seen": now, "last_seen": now,
                                           "sources": sorted(info["sources"]), "rewards": info["best_rewards"],
                                           "durable": True}
                previous = rec.get("expiry_conflict_specs") or []
                if (not isinstance(previous, list) or len(previous) > 64 or any(
                        not isinstance(spec, str) or not 0 < len(spec) <= 200 for spec in previous)):
                    ctx.warnings.append(f"{game.short}: invalid retained seed disagreement; review required")
                    rec["seed_expiry_conflict"] = True
                    continue
                rec["durable"] = True
                rec["seed_expiry_conflict"] = True
                rec["expiry_conflict_specs"] = sorted(set(previous) | witnesses)
            seed_holds = []
            for code, rec in records.items():
                if rec.get("status") not in ("pending", "seeded") or not rec.get("seed_expiry_conflict"):
                    continue
                previous = rec.get("expiry_conflict_specs")
                if (not isinstance(previous, list) or not previous or len(previous) > 64 or any(
                        not isinstance(spec, str) or not 0 < len(spec) <= 200 for spec in previous)):
                    ctx.warnings.append(f"{game.short}: invalid retained seed disagreement; review required")
                    seed_holds.append(code)
                    continue
                held = [spec for spec in previous if results.get(spec) is None or any(
                    h.code == code and h.expired for h in results[spec])]
                if held:
                    rec["expiry_conflict_specs"] = held
                    seed_holds.append(code)
                    continue
                rec.pop("expiry_conflict_specs", None)
                rec.pop("seed_expiry_conflict", None)
                rec["status"] = "seeded"  # observed before the first completed baseline, never backfill
            if seed_holds:
                seed_holds.sort()
                more = f" … +{len(seed_holds) - 8} more" if len(seed_holds) > 8 else ""
                ctx.report.append(f"{game.short}: initial code seed deferred — active/expired source disagreement: "
                                  f"{', '.join(seed_holds[:8])}{more}; awaiting source recheck")
                continue
        seed_source = game.codes.get("seed_source")
        empty_seed = False
        if not bootstrapped and seed_source:
            if not s.webhook("codes", game.key):
                ctx.report.append(f"{game.short}: initial code seed deferred — add "
                                    f"{s.expected_webhook_names('codes', game.key)}")
                continue
            if guarded_codes(game):
                # Prefer the configured baseline, but a different configured snapshot
                # tracker can establish a silent baseline if the preferred one is down.
                candidates = [seed_source] + [spec for spec in specs if spec != seed_source and guarded_tracker_spec(spec)]
                usable = next((spec for spec in candidates if any(
                    usable_guarded_seed(h, grouped, records, now) for h in results.get(spec) or [])), None)
                # A genuinely empty parsed snapshot is different from an outage. If a
                # configured tracker reader answered and none has a usable
                # active token, seed their empty view silently instead of waiting forever
                # for an active code. This is still not proof of a complete baseline.
                answered = [spec for spec in candidates if results.get(spec) is not None]
                empty_seed = (not usable and len(answered) >= 1
                              and not any(not h.expired for spec in answered for h in results[spec]))
                if not usable and not empty_seed:
                    ctx.report.append(f"{game.short}: initial code seed deferred — {seed_source} and fallback trackers "
                                      "are empty or unreachable, or have no active code without a passed deadline")
                    continue
                if empty_seed:
                    ctx.report.append(f"{game.short}: silently seeded an empty code snapshot from "
                                      f"{len(answered)} reachable trackers; completeness is not guaranteed")
                elif usable != seed_source:
                    ctx.report.append(f"{game.short}: using {usable} for the silent initial code seed; "
                                      f"{seed_source} was unavailable or had no usable active code")
                conflicts = sorted(code for code, info in grouped.items()
                                   if info["sources"] and info["expired_by"] and not info["hard_expired_by"])
                if conflicts and not relaxed_expiry:
                    more = f" … +{len(conflicts) - 8} more" if len(conflicts) > 8 else ""
                    ctx.report.append(f"{game.short}: initial code seed deferred — active/expired source disagreement: "
                                      f"{', '.join(conflicts[:8])}{more}")
                    continue
            elif not any(not h.expired for h in results.get(seed_source) or []):
                ctx.report.append(f"{game.short}: initial code seed deferred — {seed_source} is empty or unreachable")
                continue
        # Snapshot trackers that were unavailable at bootstrap get their own quiet first
        # nonempty snapshot. Established-game Gachafeed/Prydwen additions and the
        # restored GI Fandom parser use the same enrollment, without changing other
        # legacy intake. Without this, old codes from a returning tracker can be
        # mistaken for new posts. Rolling social/news streams are not snapshot sources.
        boot_slot = ctx.state.data["bootstrapped"]
        boot_ts = int(boot_slot.get(f"codes:{game.key}") or 0)
        tracker_results = {spec: res for spec, res in results.items()
                           if guarded_tracker_spec(spec)
                           and (bool(res) or ((not bootstrapped or empty_seed) and res is not None))}
        new_tracker_specs = {spec for spec in tracker_results
                             if not boot_slot.get(guarded_tracker_marker(game.key, spec))
                             and (strict or spec.split(":", 1)[0] in {"gachafeed", "prydwen"}
                                  or spec == "fandom:genshin-impact/Promotional_Code")}
        old_tracker_codes = {h.code for spec, result in (tracker_results if strict else results).items()
                             if spec not in new_tracker_specs for h in result or []
                             if strict or (h.source not in REDDIT_SOURCES | {"codehub"} and not h.expired)}
        first_tracker_codes = {h.code for spec in new_tracker_specs for h in tracker_results[spec]} - old_tracker_codes
        # Preserve the existing official-code intake contract. A concurrently observed
        # official hit is evaluated normally; snapshot quarantine is not source proof.
        quiet_history = first_tracker_codes - {h.code for h in hits
                                               if h.source in OFFICIAL - REDDIT_SOURCES and not h.expired}
        silent_seed = not s.bootstrap_post or bool(game.codes.get("always_seed_silently"))
        to_post: list[dict] = []
        waiting: list[str] = []
        expired_skipped = 0
        capacity_skipped = 0
        for code, info in sorted(grouped.items()):
            rec = records.get(code)
            if rec and rec.get("status") == "pending" and now - int(rec.get("first_seen") or now) > PENDING_DAYS * 86400:
                rec.update(status="rejected", gate="pending candidate aged out")
            if strict and rec is None and len(records) >= MAX_GUARDED_CODE_RECORDS:
                capacity_skipped += 1
                continue
            if strict and rec:
                rec["durable"] = True
                remember_guarded_deadline(rec, info)
                until = rec.get("valid_until")
                if not rec.get("expiry_disputed") and type(until) is int and 0 < until <= now:
                    if rec.get("status") in ("pending", "posting"):
                        rec.update(status="rejected", gate="previously observed explicit deadline passed")
                    continue
            if strict and not rec and info["hard_expired_by"]:
                # Preserve dated expiry evidence both during the seed and on later runs, even
                # when no source currently calls the code active. A stale source cannot
                # resurrect it merely because the dated witness becomes unavailable.
                _, why = gate(info)
                records[code] = {"status": "rejected", "first_seen": now, "last_seen": now,
                                 "sources": sorted(info["sources"]), "rewards": info["best_rewards"],
                                 "gate": why, "valid_until": info["expired_until"], "durable": True}
                expired_skipped += 1
                continue
            if (bootstrapped and code in quiet_history
                    and (not rec or (not strict and rec.get("status") == "pending"))):
                # Remember which newly-enrolled tracker(s) seeded this code so a
                # later independent report from an already-enrolled tracker can
                # corroborate it (see seed_corroborated); the seeding tracker's
                # own first snapshot alone never promotes it.
                seed_specs = sorted(
                    spec for spec in new_tracker_specs
                    if any(hit.code == code for hit in results.get(spec) or []))
                seeded_record = {**(rec or {}), "status": "seeded",
                                 "first_seen": (rec or {}).get("first_seen", now), "last_seen": now,
                                 "sources": sorted(info["sources"]), "rewards": info["best_rewards"],
                                 "durable": True}
                if seed_specs:
                    seeded_record["seed_specs"] = seed_specs
                else:
                    seeded_record.pop("seed_specs", None)
                records[code] = seeded_record
                remember_guarded_deadline(records[code], info)
                continue
            if not info["sources"]:
                continue
            if rec:
                if rec.get("status") == "posted":
                    rec.setdefault("card_sources", sorted(rec.get("sources", [])))
                if now - int(rec.get("last_seen") or 0) > LAST_SEEN_GRANULARITY:
                    rec["last_seen"] = now          # coarse on purpose: no commit-per-run churn
                rec["sources"] = sorted(set(rec.get("sources", [])) | info["sources"])
                if info["best_rewards"] and not rec.get("rewards"):
                    rec["rewards"] = info["best_rewards"]
                if rec.get("status") not in ("pending", "posting"):   # posted / seeded / rejected
                    # A post-bootstrap code tentatively seeded by a delayed-tracker snapshot
                    # (first_seen > boot_ts) can still be promoted if an official source verifies
                    # it, if a tracker that was already enrolled independently corroborates it
                    # active (seed_corroborated), or if it carries a fresh, non-disputed future
                    # deadline — and then only when it passes gate().
                    eff_until = rec.get("valid_until") or info.get("valid_until")
                    # Explicit reviewed seeds may enter the same current-report/expiry/send
                    # path, but cannot resurrect a receipt or uncertain/terminal delivery.
                    if not ((bootstrapped and reviewed_seed_post(game, code, rec))
                            or (strict and rec.get("status") == "seeded"
                                and int(rec.get("first_seen") or 0) > boot_ts > 0
                                and (info["verified"]
                                     or seed_corroborated(code, rec, results)
                                     or (not rec.get("expiry_disputed") and not info.get("expiry_disputed")
                                         and type(eff_until) is int and eff_until > now)))):
                        continue
            elif not bootstrapped and silent_seed:
                records[code] = {"status": "seeded", "first_seen": now, "last_seen": now,
                                 "sources": sorted(info["sources"]), "rewards": info["best_rewards"]}
                if strict:
                    records[code]["durable"] = True
                    remember_guarded_deadline(records[code], info)
                continue
            ok, why = gate(info, guarded=strict)
            if strict and not relaxed_expiry and rec and rec.get("status") == "pending":
                # A transient tracker outage must not erase a previously observed
                # disagreement. A successful fresh answer clears its own vote only
                # when it no longer marks this exact case-sensitive code expired.
                previous = rec.get("expiry_conflict_specs") or []
                if (not isinstance(previous, list) or len(previous) > 64 or any(
                        not isinstance(spec, str) or not 0 < len(spec) <= 200 for spec in previous)):
                    ctx.warnings.append(f"{game.short}: invalid retained expiry disagreement; review required")
                    continue
                held = [spec for spec in previous if results.get(spec) is None or any(
                    h.code == code and h.expired for h in results[spec])]
                if held:
                    rec["expiry_conflict_specs"] = held
                    ok, why = False, "prior active/expired disagreement awaits source recheck"
                else:
                    rec.pop("expiry_conflict_specs", None)
            if ok:
                post_rewards = info["best_rewards"] or (rec or {}).get("rewards")
                candidate = {"code": code, "rewards": post_rewards, "sources": sorted(set((rec or {}).get("sources", [])) | info["sources"])}
                if strict:
                    known_deadlines = [v for v in (info.get("valid_until"), (rec or {}).get("valid_until"))
                                       if type(v) is int and v > 0]
                    candidate["valid_until"] = (None if info.get("expiry_disputed") or (rec or {}).get("expiry_disputed")
                                                else min(known_deadlines) if known_deadlines else None)
                to_post.append(candidate)
                records[code] = {**(rec or {}), "status": "posting", "first_seen": (rec or {}).get("first_seen", now),
                                 "last_seen": now, "sources": sorted(set((rec or {}).get("sources", [])) | info["sources"]),
                                 "rewards": post_rewards, "gate": why}
                if strict:
                    records[code]["durable"] = True
                    remember_guarded_deadline(records[code], info)
            elif not rec:
                dead = bool(info["hard_expired_by"])
                records[code] = {"status": "rejected" if dead else "pending", "first_seen": now, "last_seen": now,
                                 "sources": sorted(info["sources"]), "rewards": info["best_rewards"], "gate": why}
                if strict:
                    records[code]["durable"] = True
                    remember_guarded_deadline(records[code], info)
                if dead or info["expired_by"]:
                    expired_skipped += 1              # summarised in one line, not one line per code
                else:
                    waiting.append(f"{code} ({why})")
            elif info["hard_expired_by"] and rec.get("status") == "pending":
                rec.update({"status": "rejected", "gate": why})
            elif rec.get("status") == "pending" and rec.get("gate") != why:
                rec["gate"] = why
            pending = records.get(code)
            if (strict and not relaxed_expiry and pending and pending.get("status") == "pending"
                    and info["sources"] and info["expired_by"] and not info["hard_expired_by"]):
                witnesses = {spec for spec, result in results.items() if result is not None
                             and any(h.code == code and h.expired for h in result)}
                if witnesses:
                    pending["expiry_conflict_specs"] = sorted(
                        set(pending.get("expiry_conflict_specs") or []) | witnesses)
        if strict:
            # A retained deadline remains binding even if every source is offline.
            for rec in records.values():
                until = rec.get("valid_until")
                deadline_passed = not rec.get("expiry_disputed") and type(until) is int and 0 < until <= now
                if deadline_passed and rec.get("status") in ("pending", "posting"):
                    rec.update(status="rejected", gate="previously observed explicit deadline passed")
            if capacity_skipped:
                ctx.warnings.append(f"{game.short}: durable code ledger full; {capacity_skipped} new code(s) "
                                    "held for operator review")
        # expire stale pending codes
        for rec in list(records.values()):
            if rec.get("status") == "pending" and now - int(rec.get("first_seen") or now) > PENDING_DAYS * 86400:
                rec["status"] = "rejected"
        if waiting:
            more = f" … +{len(waiting) - 8} more" if len(waiting) > 8 else ""
            ctx.report.append(f"⏳ {game.short}: {len(waiting)} new code(s) held by data/expiry checks: "
                              f"{', '.join(waiting[:8])}{more}")
        if expired_skipped:
            ctx.report.append(f"🧊 {game.short}: {expired_skipped} code(s) ignored — already expired "
                              "(a source lists them as expired or their valid-until date has passed)")
        if not bootstrapped:
            ctx.state.mark_bootstrapped("codes", game.key)
            if silent_seed:
                seeded = sum(1 for r in records.values() if r.get("status") == "seeded")
                ctx.report.append(f"🌱 {game.short}: seeded {seeded} existing codes silently (first run)")
        if not capacity_skipped:
            for spec in new_tracker_specs:
                boot_slot[guarded_tracker_marker(game.key, spec)] = now
        deadline_updates = set()
        if strict:
            # A newly learned future deadline should replace TBA on an existing card.
            # The confirmed-render marker survives outages and permits a failed PATCH to retry.
            deadline_updates = {code for code, rec in records.items()
                                if rec.get("status") == "posted" and not rec.get("expired_at")
                                and ((rec.get("expiry_disputed") and rec.get("card_valid_until") is not None)
                                     or (not rec.get("expiry_disputed") and type(rec.get("valid_until")) is int
                                         and rec["valid_until"] > now
                                         and rec.get("card_valid_until") != rec["valid_until"]))}
        # Retain all observed reporters, but only PATCH when a *new* report arrives.
        # A failed edit keeps its old render marker and retries, never POSTs again.
        source_updates = {code for code, rec in records.items()
                          if rec.get("status") == "posted" and "card_sources" in rec
                          and set(rec.get("sources", [])) != set(rec["card_sources"])}
        revision = redeem_hint_revision(game)
        hint_updates = {code for code, rec in records.items()
                        if revision and rec.get("status") == "posted"
                        and str(rec.get("message_id")) in game.codes["redeem_hint_edit_messages"]
                        and rec.get("card_redeem_hint") != revision}
        if deadline_updates or source_updates or hint_updates:
            await _update_posted_cards(ctx, game, records, deadline_updates | source_updates | hint_updates)
        if to_post:
            await _post(ctx, game, to_post, records)


async def _post(ctx, game: Game, codes: list[dict], records: dict) -> None:
    s = ctx.settings
    webhook = s.webhook("codes", game.key)
    if not webhook:
        for c in codes:
            records[c["code"]]["status"] = "pending"
        ctx.report.append(f"⚠️ {game.short}: {len(codes)} new code(s) waiting — add the secret "
                          f"{s.expected_webhook_names('codes', game.key)}")
        return
    ping = s.ping("codes", game.key)
    # The same chunk size the payloads were cut with: records remember which codes are on which
    # message, and a later "mark expired" edit rebuilds that message from exactly those codes.
    size = codes_chunk_size(game, s)
    payloads = codes_payloads(game, codes, s, ping, ctx.now)
    if len(payloads) > MAX_CARDS_PER_RUN:
        # Safety valve. A real drop is 1-6 codes; dozens at once means a source is broken or
        # has been tampered with, and a run that posts 20 cards into one channel is a far worse
        # outcome than a slow one. Codes left over keep status "new", so the next run (minutes
        # later) posts them - nothing is lost, the flood is just spread out and visible.
        ctx.errors.append(f"{game.short}: {len(codes)} codes at once - posting the first "
                          f"{MAX_CARDS_PER_RUN * size}, the rest follow next run")
        payloads = payloads[:MAX_CARDS_PER_RUN]
    for i, payload in enumerate(payloads):
        chunk = codes[i * size:(i + 1) * size]
        if s.test_mode:
            payload = mark_test(payload)
        if guarded_codes(game):
            res = await ctx.webhook.send(webhook, payload, stop_on_ambiguous=True)
        else:
            res = await ctx.webhook.send(webhook, payload)
        uncertain = guarded_codes(game) and (res.ambiguous or (res.ok and not res.message_id))
        confirmed = res.ok and not uncertain
        for c in chunk:
            rec = records[c["code"]]
            if confirmed:
                rec.update({"status": "posted", "posted_at": ctx.now, "message_id": res.message_id,
                            "webhook_fp": webhook_fingerprint(webhook),
                            "msg_codes": [x["code"] for x in chunk], "msg_part": [i + 1, len(payloads)],
                            "card_sources": list(rec.get("sources", []))})
                if redeem_hint_revision(game):
                    rec["card_redeem_hint"] = redeem_hint_revision(game)
                if guarded_codes(game) and c.get("valid_until"):
                    rec["card_valid_until"] = c["valid_until"]
            elif uncertain:
                rec["status"] = "ambiguous"  # manual reconciliation, never blind replay
            else:
                rec["status"] = "pending"     # retried next run
        if confirmed:
            ctx.report.append(f"🎁 {game.short}: posted {len(chunk)} code(s): {', '.join(c['code'] for c in chunk)}")
        else:
            ctx.errors.append(f"{game.short}: code post failed ({res.status}) {res.error}")
            if uncertain:
                break


async def _update_posted_cards(ctx, game: Game, records: dict, updates: set[str]) -> None:
    """Silently PATCH owned messages for sources, deadlines or selected footer repairs."""
    s = ctx.settings
    webhook = s.webhook("codes", game.key)
    by_msg: dict[str, list[str]] = {}
    for code in sorted(updates):
        rec = records[code]
        mid = rec.get("message_id")
        if mid:
            by_msg.setdefault(str(mid), []).append(code)
        elif guarded_codes(game):
            ctx.warnings.append(f"{game.short}: cannot update {code} — posted message ID is missing; review required")
    for mid, affected in by_msg.items():
        first = records[affected[0]]
        if not webhook or webhook_fingerprint(webhook) != first.get("webhook_fp"):
            ctx.report.append(f"ℹ️ {game.short}: {', '.join(affected)} — the card was posted through another "
                              "webhook, so it can't be edited from here")
            continue
        order = first.get("msg_codes") or sorted(c for c, r in records.items() if str(r.get("message_id")) == mid)
        if (not isinstance(order, list) or not 0 < len(order) <= 10
                or any(not isinstance(code, str) for code in order) or len(set(order)) != len(order)
                or any(code not in records or records[code].get("status") != "posted"
                       or str(records[code].get("message_id")) != mid
                       or records[code].get("webhook_fp") != first.get("webhook_fp") for code in order)
                or not set(affected) <= set(order)):
            ctx.warnings.append(f"{game.short}: cannot update code card {mid} — inconsistent message receipts; review required")
            continue
        chunk = []
        for code in order:
            r = records.get(code) or {}
            row = {"code": code, "rewards": r.get("rewards"), "sources": r.get("sources", []),
                   "expired": bool(r.get("expired_at"))}
            if guarded_codes(game):
                row["valid_until"] = None if r.get("expiry_disputed") else r.get("valid_until")
            chunk.append(row)
        part = first.get("msg_part") or [1, 1]
        if (not isinstance(part, (list, tuple)) or len(part) != 2
                or any(type(v) is not int or v < 1 for v in part) or part[0] > part[1]):
            ctx.warnings.append(f"{game.short}: cannot update code card {mid} — invalid part receipt; review required")
            continue
        payload = codes_card(game, chunk, s, s.ping("codes", game.key), int(first.get("posted_at") or ctx.now), part)
        res = await ctx.webhook.edit(webhook, mid, payload)
        if res.ok:
            for code in order:
                if code in records:
                    records[code]["card_sources"] = list(records[code].get("sources", []))
                    if redeem_hint_revision(game):
                        records[code]["card_redeem_hint"] = redeem_hint_revision(game)
            if guarded_codes(game):
                # This PATCH renders every row, including peers not individually changed this run.
                for code in order:
                    r = records.get(code) or {}
                    until = None if r.get("expiry_disputed") else r.get("valid_until")
                    if type(until) is int and until > 0:
                        r["card_valid_until"] = until
                    else:
                        r.pop("card_valid_until", None)
            ctx.report.append(f"ℹ️ {game.short}: updated the posted code card: {', '.join(affected)}")
        else:
            ctx.warnings.append(f"{game.short}: could not edit the code card {mid} ({res.status}) {res.error}")
