"""Redemption-code poster.

Accuracy gate (a code is posted only when ONE of these is true):
  * it comes from an OFFICIAL source — HoYoLAB livestream module, an official tweet /
    HoYoLAB / Kuro post that explicitly lists redemption codes;
  * a redeem-VALIDATOR reports it working (hoyo-codes.seria.moe status OK, or the daily
    Hum-Bao list) and no validator reports it expired;
  * at least CODES_MIN_SOURCES (default 2) community sources from DIFFERENT families
    agree (Open Gacha Codes + api.ennead.cc count as ONE family — same author/pipeline)
    and none of them lists the code as expired.
Single-source / disputed codes wait as 'pending' (up to 14 days) until confirmed.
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
from .models import CodeHit
from .sources.codes import (
    VALIDATORS,
    extract_codes_from_text,
    extract_exact_social_codes,
    family,
    social_expiry,
    unsupported_social_restriction,
)

log = logging.getLogger("gamexpress.codes")

MAX_CARDS_PER_RUN = 5     # per game: 50 codes in one run is a broken source, not a real drop
MAX_GUARDED_CODE_RECORDS = 10_000  # fail closed rather than evicting dedup/ambiguous evidence

REWARD_PREFERENCE = ("seria", "ennead", "gachafeed", "ntebuild", "prydwen", "ogc", "hoyolab", "codehub", "wuthering.gg", "fandom", "humbao",
                     "x", "kuro", "reddit_official", "reddit")
OFFICIAL = {"hoyolab", "x", "kuro", "reddit_official", "nte_official", "endfield_official", "silverpalace_official"}
PENDING_DAYS = 14
LAST_SEEN_GRANULARITY = 12 * 3600


def guarded_codes(game: Game) -> bool:
    """Keep strict candidate-code rules independent of schedule feature selection."""
    return bool(game.codes.get("codes_only") or game.codes.get("guarded"))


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

    For the new code-only games, tracker ancestry is unknown, so all trackers share a
    family. An uncited Reddit post is a separate publisher, not proof of independent
    provenance; a post citing a tracked source joins the tracker family instead.
    """
    now = time.time() if now is None else now
    grouped: dict[str, dict] = {}
    for h in hits:
        g = grouped.setdefault(h.code, {"sources": set(), "families": set(), "uncopied_sources": set(), "expired_by": set(),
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
        if not h.origin:
            g["uncopied_sources"].add(h.source)
        if codes_only and h.source in {"ogc", "gachafeed", "ntebuild", "prydwen", "fandom"}:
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
                and not g["sources"] & {"ogc", "gachafeed", "ntebuild", "prydwen", "fandom"}):
            # Cited and uncited posts from Reddit alone cannot become two witnesses.
            g["families"].discard("unverified-trackers")
        g["best_rewards"] = next((g["rewards"][s] for s in REWARD_PREFERENCE if s in g["rewards"]), None)
    return grouped


def gate(info: dict, min_sources: int, *, guarded: bool = False,
         reviewed_trackers: frozenset[str] = frozenset()) -> tuple[bool, str]:
    """(post?, reason). Guarded games hold current active/expired disagreements."""
    if info.get("hard_expired_by"):
        when = time.strftime("%Y-%m-%d", time.gmtime(info["expired_until"])) if info.get("expired_until") else "?"
        return False, f"expired {when} (valid-until date in {', '.join(sorted(info['hard_expired_by']))})"
    if guarded and info["sources"] and info["expired_by"]:
        return False, f"active/expired source disagreement: {', '.join(sorted(info['expired_by']))}"
    if info["sources"] & OFFICIAL:
        return True, "official"
    if info["verified"] and not (info["expired_by"] & VALIDATORS):
        return True, "redeem-validated"
    if info["expired_by"]:
        return False, f"listed as expired by {', '.join(sorted(info['expired_by']))}"
    # A separately reviewed publisher-agreement policy is NOT proof of independent
    # provenance, official authority or in-game validation. Only current, active,
    # uncopied reports qualify; never use retained witnesses from a prior tick.
    votes = reviewed_trackers & info["sources"] & info.get("uncopied_sources", set())
    if guarded and len(votes) >= max(2, min_sources):
        return True, f"reviewed tracker agreement ({', '.join(sorted(votes))}; independence unverified)"
    if len(info["families"]) >= min_sources:
        return True, f"{len(info['families'])} independent sources"
    return False, f"only {', '.join(sorted(info['sources']))}"


def drop_stale_copies(hits: list[CodeHit], results: dict[str, list[CodeHit] | None]) -> list[CodeHit]:
    """PromoGacha never deletes entries. A copy of a seria / fandom entry is ignored when that
    upstream answered this run and no longer lists the code as active."""
    upstream_active: dict[str, set[str]] = {}
    for spec, res in results.items():
        if res is not None:
            upstream_active.setdefault(spec.split(":")[0], set()).update(h.code for h in res if not h.expired)
    return [h for h in hits
            if not (h.origin and h.origin in upstream_active and h.code not in upstream_active[h.origin])]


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
    return spec.split(":", 1)[0] in {"ogc-case", "gachafeed", "ntebuild", "prydwen", "fandom-nte"}


def guarded_tracker_marker(game_key: str, spec: str) -> str:
    """Bound marker length and avoid storing arbitrary configured source text in state."""
    return f"codes-source:{game_key}:{hashlib.sha256(spec.encode()).hexdigest()}"


def usable_guarded_seed(hit: CodeHit, grouped: dict, records: dict, now: int) -> bool:
    rec = records.get(hit.code) or {}
    until = rec.get("valid_until")
    info = grouped.get(hit.code)
    retained_expired = (not rec.get("expiry_disputed") and not (info or {}).get("expiry_disputed")
                        and type(until) is int and 0 < until <= now)
    return (bool(info) and not hit.expired and not info["hard_expired_by"]
            and not retained_expired and rec.get("status") not in ("rejected", "ambiguous"))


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
        answered_upstreams = {("ogc" if spec.split(":")[0] == "ogc-case" else spec.split(":")[0])
                              for spec, res in results.items() if res is not None}
        hits = drop_stale_copies(hits, results)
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
            if any(x != "x" for x in specs):
                message = f"{game.short}: every code source was unreachable this run"
                (ctx.report if guarded_codes(game) else ctx.warnings).append(message)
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
                    # The active evidence must still independently satisfy the normal
                    # gate; an expired vote cannot itself count as a witness.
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
                _, why = gate(info, int(game.codes.get("min_sources") or s.codes_min_sources))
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
                # A genuinely empty parsed snapshot is different from an outage. If at
                # least two configured tracker readers answered and none has a usable
                # active token, seed their empty view silently instead of waiting forever
                # for an active code. This is still not proof of a complete baseline.
                answered = [spec for spec in candidates if results.get(spec) is not None]
                empty_seed = (not usable and len(answered) >= 2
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
        # nonempty snapshot. Without this, old codes from a returning tracker can be
        # mistaken for new posts. Rolling social/news streams are not snapshot sources.
        boot_slot = ctx.state.data["bootstrapped"]
        boot_ts = int(boot_slot.get(f"codes:{game.key}") or 0)
        tracker_results = {spec: res for spec, res in results.items()
                           if guarded_tracker_spec(spec)
                           and (bool(res) or ((not bootstrapped or empty_seed) and res is not None))}
        new_tracker_specs = {spec for spec in tracker_results
                             if not boot_slot.get(guarded_tracker_marker(game.key, spec))} if strict else set()
        old_tracker_codes = {h.code for spec, result in tracker_results.items()
                             if spec not in new_tracker_specs for h in result}
        first_tracker_codes = {h.code for spec in new_tracker_specs for h in tracker_results[spec]} - old_tracker_codes
        # Preserve the existing official-code intake contract. A concurrently observed
        # official hit is evaluated normally; snapshot quarantine is not source proof.
        quiet_history = first_tracker_codes - {h.code for h in hits if h.source in OFFICIAL and not h.expired}
        silent_seed = not s.bootstrap_post or bool(game.codes.get("always_seed_silently"))
        min_sources = int(game.codes.get("min_sources") or s.codes_min_sources)
        to_post: list[dict] = []
        waiting: list[str] = []
        expired_skipped = 0
        capacity_skipped = 0
        for code, info in sorted(grouped.items()):
            rec = records.get(code)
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
                _, why = gate(info, min_sources)
                records[code] = {"status": "rejected", "first_seen": now, "last_seen": now,
                                 "sources": sorted(info["sources"]), "rewards": info["best_rewards"],
                                 "gate": why, "valid_until": info["expired_until"], "durable": True}
                expired_skipped += 1
                continue
            if strict and bootstrapped and not rec and code in quiet_history:
                records[code] = {"status": "seeded", "first_seen": now, "last_seen": now,
                                 "sources": sorted(info["sources"]), "rewards": info["best_rewards"],
                                 "durable": True}
                remember_guarded_deadline(records[code], info)
                continue
            if not info["sources"]:
                continue
            if rec:
                if now - int(rec.get("last_seen") or 0) > LAST_SEEN_GRANULARITY:
                    rec["last_seen"] = now          # coarse on purpose: no commit-per-run churn
                rec["sources"] = sorted(set(rec.get("sources", [])) | info["sources"])
                if info["best_rewards"] and not rec.get("rewards"):
                    rec["rewards"] = info["best_rewards"]
                if rec.get("status") not in ("pending", "posting"):   # posted / seeded / rejected
                    # A post-bootstrap code tentatively seeded by a delayed-tracker snapshot
                    # (first_seen > boot_ts) can still be promoted if an official source verifies
                    # it or if it carries a fresh, non-disputed future deadline and passes gate().
                    eff_until = rec.get("valid_until") or info.get("valid_until")
                    if not (strict and rec.get("status") == "seeded"
                            and int(rec.get("first_seen") or 0) > boot_ts > 0
                            and (info["verified"]
                                 or (not rec.get("expiry_disputed") and not info.get("expiry_disputed")
                                     and type(eff_until) is int and eff_until > now))):
                        continue
                # Carry forward prior pending witnesses ONLY when their upstream was unreachable
                # (`None`) this run — never when that upstream answered without listing the code.
                eff_sources = set(info["sources"])
                eff_families = set(info["families"])
                for prev_src in rec.get("sources", []):
                    if (not guarded_codes(game) and prev_src not in eff_sources
                            and prev_src.split(":")[0] not in answered_upstreams):
                        eff_sources.add(prev_src)
                        eff_families.add(family(prev_src))
                eval_info = {**info, "sources": eff_sources, "families": eff_families}
            elif not bootstrapped and silent_seed:
                records[code] = {"status": "seeded", "first_seen": now, "last_seen": now,
                                 "sources": sorted(info["sources"]), "rewards": info["best_rewards"]}
                if strict:
                    records[code]["durable"] = True
                    remember_guarded_deadline(records[code], info)
                continue
            else:
                eval_info = info
            ok, why = gate(eval_info, min_sources, guarded=strict,
                           reviewed_trackers=frozenset(game.codes.get("reviewed_trackers", ())))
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
            if ok and guarded_codes(game) and why.endswith(" independent sources"):
                why = f"{len(eval_info['families'])} source families (provenance unverified)"
            if ok:
                post_rewards = info["best_rewards"] or (rec or {}).get("rewards")
                candidate = {"code": code, "rewards": post_rewards, "sources": sorted(eval_info["sources"])}
                if strict:
                    known_deadlines = [v for v in (info.get("valid_until"), (rec or {}).get("valid_until"))
                                       if type(v) is int and v > 0]
                    candidate["valid_until"] = (None if info.get("expiry_disputed") or (rec or {}).get("expiry_disputed")
                                                else min(known_deadlines) if known_deadlines else None)
                to_post.append(candidate)
                records[code] = {**(rec or {}), "status": "posting", "first_seen": (rec or {}).get("first_seen", now),
                                 "last_seen": now, "sources": sorted(eval_info["sources"]),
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
            ctx.report.append(f"⏳ {game.short}: {len(waiting)} new code(s) waiting for a second source: "
                              f"{', '.join(waiting[:8])}{more}")
        if expired_skipped:
            ctx.report.append(f"🧊 {game.short}: {expired_skipped} code(s) ignored — already expired "
                              "(a source lists them as expired or their valid-until date has passed)")
        if not bootstrapped:
            ctx.state.mark_bootstrapped("codes", game.key)
            if silent_seed:
                seeded = sum(1 for r in records.values() if r.get("status") == "seeded")
                ctx.report.append(f"🌱 {game.short}: seeded {seeded} existing codes silently (first run)")
        if strict and not capacity_skipped:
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
        if deadline_updates:
            await _update_deadlines(ctx, game, records, deadline_updates)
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
                            "msg_codes": [x["code"] for x in chunk], "msg_part": [i + 1, len(payloads)]})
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


async def _update_deadlines(ctx, game: Game, records: dict, deadline_updates: set[str]) -> None:
    """Silently rebuild affected messages for known or disputed deadlines."""
    s = ctx.settings
    webhook = s.webhook("codes", game.key)
    by_msg: dict[str, list[str]] = {}
    for code in sorted(deadline_updates):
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
        chunk = []
        for code in order:
            r = records.get(code) or {}
            row = {"code": code, "rewards": r.get("rewards"), "sources": r.get("sources", []),
                   "expired": bool(r.get("expired_at"))}
            if guarded_codes(game):
                row["valid_until"] = None if r.get("expiry_disputed") else r.get("valid_until")
            chunk.append(row)
        part = tuple(first.get("msg_part") or (1, 1))
        payload = codes_card(game, chunk, s, s.ping("codes", game.key), int(first.get("posted_at") or ctx.now), part)
        res = await ctx.webhook.edit(webhook, mid, payload)
        if res.ok:
            if guarded_codes(game):
                # This PATCH renders every row, including peers not individually changed this run.
                for code in order:
                    r = records.get(code) or {}
                    until = None if r.get("expiry_disputed") else r.get("valid_until")
                    if type(until) is int and until > 0:
                        r["card_valid_until"] = until
                    else:
                        r.pop("card_valid_until", None)
            ctx.report.append(f"ℹ️ {game.short}: updated expiry on the posted card: {', '.join(affected)}")
        else:
            ctx.warnings.append(f"{game.short}: could not edit the code card {mid} ({res.status}) {res.error}")
