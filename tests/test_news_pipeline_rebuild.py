"""Offline regressions for the December 2026 single-pipeline news rebuild.

Covers what the deleted candidate machinery used to guarantee, in its new home:

1. every `news_reader` game exposes the standard `discover_news`/`news_article` contract
   (the capability matrix `gamexpress validate` enforces);
2. day-only official-site listings convert publication days to UTC-midnight timestamps
   with the usual `since` filter and deterministic ordering;
3. all four reader games — including `burnnorblaze` with `enabled: false` — deliver
   through `runner.run_news` into their own webhook with per-game state records;
4. the silent baseline still posts nothing historical, one fresh row posts once, and a
   third run never reposts;
5. the opt-in `backfill` input opens a never-baselined floor, posts oldest-first under
   `NEWS_BACKFILL_LIMIT`, warns when it pauses, and never advances the floor;
6. legacy `candidate_news*` keys are stripped from live state and the cleaned state is
   persisted (the stale shared-monitor hold that fail-closed production runs);
7. the workflow/gate/script surface only names surviving files.

Everything is offline: webhooks are dry-run transports, sources are mocked, and no test
touches the network or a real repository.
"""

import asyncio
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamexpress.config import Game, load_games, load_settings, news_reader_module, slug  # noqa: E402
from gamexpress.discord import WebhookClient  # noqa: E402
from gamexpress.models import Item, RetryableWarning  # noqa: E402
from gamexpress.runner import Ctx, run_news, run_once  # noqa: E402
from gamexpress.state import State, stable_hash  # noqa: E402

READER_GAMES = ("nte", "endfield", "silverpalace", "burnnorblaze")
HOOKS = {
    "nte": "https://discord.com/api/webhooks/100000000000000001/fixture",
    "endfield": "https://discord.com/api/webhooks/100000000000000002/fixture",
    "silverpalace": "https://discord.com/api/webhooks/100000000000000003/fixture",
    "burnnorblaze": "https://discord.com/api/webhooks/100000000000000004/fixture",
}
NOW = 1796000000


async def _noop_animation(fetcher, pages, **kwargs):
    return pages, {}


def _ctx(path, *, now=NOW, games=None, **env):
    settings = load_settings(env)
    settings.state_path = Path(path)
    return Ctx(
        settings=settings,
        games=[] if games is None else games,
        state=State.load(Path(path)),
        fetcher=None,
        webhook=WebhookClient(None, dry_run=True),
        x=None,
        code_sources=None,
        overrides={},
        now=now,
        animation_prepare=_noop_animation,
        games_all=load_games(),
    )


def _item(game_key, ident, ts, title):
    return Item(
        "official-site", game_key, ident,
        f"https://example.invalid/news/{ident}", title, "", ts,
        article_blocks=[{"kind": "text", "text": f"Body of {ident}."}],
        author="Official Author",
    )


def _posts(ctx):
    return [s for s in ctx.webhook.sent if s["method"] == "POST"]


def _run(coro):
    return asyncio.run(coro)


def _reader_patch(game_key, rows, article):
    """Patch the game's own reader module (whatever `news_reader` names) for run_news."""
    game = load_games()[game_key]
    module = news_reader_module(game)
    assert module is not None, game_key
    return (
        patch.object(module, "discover_news", new=AsyncMock(return_value=rows)),
        patch.object(module, "news_article", new=AsyncMock(return_value=article)),
    )


def test_reader_capability_matrix_matches_the_four_news_reader_games():
    games = load_games()
    readers = {key: games[key].news_reader for key in READER_GAMES}
    assert set(readers.values()) == {"nte_candidate", "endfield", "silverpalace", "burnnorblaze"}
    for key in READER_GAMES:
        module = news_reader_module(games[key])
        assert module is not None, key
        assert callable(getattr(module, "discover_news", None)), key
        assert callable(getattr(module, "news_article", None)), key
    # Standard games resolve through their `hoyolab_gid`/`kuro_news` config, not `news_reader`.
    for key in ("genshin", "starrail", "zzz", "hna"):
        assert not games[key].news_reader, key
        assert news_reader_module(games[key]).__name__ == "gamexpress.sources.hoyolab", key
    assert news_reader_module(games["wuwa"]).__name__ == "gamexpress.sources.kuro"
    # ANANTA has neither a HoYoLAB gid nor a reader: inert, exactly like a reader-less game.
    assert news_reader_module(games["ananta"]) is None
    # A reader name that does not resolve must not raise — validate reports it as missing.
    broken = Game(key="broken", name="Broken", short="Broken", enabled=True, color=0,
                  news_reader="does_not_exist")
    assert news_reader_module(broken) is None


def test_day_only_discovery_uses_utc_midnight_and_orders_rows():
    from gamexpress.sources import nte_candidate, silverpalace

    rows = [
        {"id": "b", "date": "2026-12-16"},
        {"id": "a", "date": "2026-12-16"},
        {"id": "c", "date": "2026-12-17"},
    ]
    midnight_1216 = int(datetime.fromisoformat("2026-12-16T00:00:00+00:00").timestamp())
    for module in (nte_candidate, silverpalace):
        with patch.object(module, "snapshot", new=AsyncMock(return_value=rows)):
            picked = _run(module.discover_news(None, None, since=midnight_1216))
        assert picked is not None, module.__name__
        assert [r["id"] for r in picked] == ["a", "b", "c"], module.__name__          # (ts, id) order
        assert all(r["ts"] % 86400 == 0 for r in picked), module.__name__             # UTC midnight
        assert picked[0]["ts"] == midnight_1216
        with patch.object(module, "snapshot", new=AsyncMock(return_value=rows)):
            filtered = _run(module.discover_news(None, None, since=picked[-1]["ts"]))
        assert [r["id"] for r in filtered] == ["c"], module.__name__                  # since filter
        # Ambiguous scans keep the baseline: discovery failure is None, never [].
        with patch.object(module, "snapshot", new=AsyncMock(return_value=None)):
            assert _run(module.discover_news(None, None, since=0)) is None, module.__name__


def test_day_only_baseline_day_articles_deliver_after_the_seed_without_reposts():
    """Monitor #2307: a day-only reader (Silver Palace, NTE) emits UTC-midnight `ts`, so an
    intra-day silent-baseline floor drops the whole baseline day — the Silver letter
    published hours after the 03:00 UTC seed was never delivered. The runner must pass
    the floor's DAY as `since` (not `floor + 1`), remember the ids visible at the seed,
    deliver a same-day row that appears later, and never repost the seed listing."""
    from gamexpress.sources import silverpalace

    game = load_games()["silverpalace"]
    floor_day = NOW - NOW % 86400
    day = datetime.fromtimestamp(floor_day).date().isoformat()
    seed_row = {"id": "370", "title": "Pre-seed notice", "date": day, "ts": floor_day,
                "url": "https://example.invalid/newsDetail?id=370"}
    late_row = {"id": "376", "title": "A Letter from Silver Studio", "date": day,
                "ts": floor_day, "url": "https://example.invalid/newsDetail?id=376"}
    article = _item("silverpalace", "376", floor_day, late_row["title"])
    env = {"NEWS_ENABLED": "1", "NEWS_GAMES": "silverpalace",
           "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOKS["silverpalace"]}
    disc = AsyncMock(side_effect=[[seed_row], [seed_row, late_row], [seed_row, late_row]])
    art = AsyncMock(return_value=article)

    def run(now, path):
        ctx = _ctx(path, now=now, games=[game], **env)
        with patch.object(silverpalace, "discover_news", new=disc), \
             patch.object(silverpalace, "news_article", new=art), \
             patch("gamexpress.media.news_media_available", new=AsyncMock(return_value=True)), \
             patch("gamexpress.sources.candidate_thumbnail.with_verified_fallback",
                   new=AsyncMock(side_effect=lambda _f, a: a)):
            _run(run_news(ctx))
        ctx.state.save()
        return ctx

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        # Run 1: silent baseline from the listing visible NOW; the seed ids are remembered.
        ctx = run(NOW, path)
        assert _posts(ctx) == []
        assert any("silent baseline" in line for line in ctx.report)
        record = ctx.state.news_record("silverpalace")
        assert record["floor"] == NOW
        assert record["seeded"] == {"370": floor_day}
        assert disc.await_args_list[0].args[2] == NOW - 48 * 3600   # no floor yet: the 48h window
        # Run 2: the SAME day now carries a new row — it posts; the seed row never does.
        ctx = run(NOW + 3600, path)
        assert len(_posts(ctx)) == 1, ctx.report
        record = ctx.state.news_record("silverpalace")
        assert record["records"]["376"]["status"] == "posted"
        assert "370" not in record["records"]
        # The source was asked from the floor's DAY: `floor + 1` would hide the row forever.
        assert disc.await_args_list[1].args[2] == floor_day
        # Run 3: dedup — nothing reposts.
        ctx = run(NOW + 7200, path)
        assert _posts(ctx) == []


def test_every_reader_game_delivers_through_the_standard_pipeline():
    games = load_games()
    for index, key in enumerate(READER_GAMES):
        game = games[key]
        # The baseline seeds `floor = now`, so the row must publish AFTER that instant and
        # the delivery run must observe a later `now` (the window is floor < ts <= now).
        row = {"id": f"10{index}", "ts": NOW + 60,
               "title": f"{key} article", "url": f"https://example.invalid/news/10{index}"}
        article = _item(key, row["id"], row["ts"], row["title"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            hook = HOOKS[key]
            env = {"NEWS_ENABLED": "1", "NEWS_GAMES": key,
                   f"DISCORD_WEBHOOK_NEWS_{key.upper()}": hook}
            # Run 1: silent baseline (never a historical post), regardless of `enabled`.
            ctx = _ctx(path, now=NOW, games=[game], **env)
            dp, ap = _reader_patch(key, [row], article)
            with dp, ap, \
                 patch("gamexpress.media.news_media_available", new=AsyncMock(return_value=True)), \
                 patch("gamexpress.sources.candidate_thumbnail.with_verified_fallback",
                       new=AsyncMock(side_effect=lambda _f, art: art)):
                _run(run_news(ctx))
            assert _posts(ctx) == [], key
            assert any("silent baseline" in line for line in ctx.report), key
            ctx.state.save()
            # Run 2: exactly one delivery to that game's own webhook.
            ctx = _ctx(path, now=NOW + 3600, games=[game], **env)
            dp, ap = _reader_patch(key, [row], article)
            with dp, ap, \
                 patch("gamexpress.media.news_media_available", new=AsyncMock(return_value=True)), \
                 patch("gamexpress.sources.candidate_thumbnail.with_verified_fallback",
                       new=AsyncMock(side_effect=lambda _f, art: art)):
                _run(run_news(ctx))
            posts = _posts(ctx)
            assert len(posts) == 1, (key, ctx.report, ctx.warnings)
            record = ctx.state.news_record(key)
            assert record["records"][row["id"]]["status"] == "posted", key
            from gamexpress.discord import webhook_fingerprint
            assert record["route"] == stable_hash([webhook_fingerprint(hook),
                                                   hook.partition("?")[2]]), key
            assert any(f"delivered {row['id']}" in line for line in ctx.report), key
            ctx.state.save()
            # Run 3: dedup — no repost.
            ctx = _ctx(path, now=NOW + 7200, games=[game], **env)
            dp, ap = _reader_patch(key, [row], article)
            with dp, ap, \
                 patch("gamexpress.media.news_media_available", new=AsyncMock(return_value=True)), \
                 patch("gamexpress.sources.candidate_thumbnail.with_verified_fallback",
                       new=AsyncMock(side_effect=lambda _f, art: art)):
                _run(run_news(ctx))
            assert _posts(ctx) == [], key


def test_burnnorblaze_news_runs_even_with_enabled_false():
    """The roster is NEWS_GAMES ∩ registry, not `active_games`: `enabled: false` must not
    hide a news_reader game from Feature 3 (it only gates features 1/2/4/5)."""
    games = load_games()
    assert games["burnnorblaze"].enabled is False
    row = {"id": "5874", "ts": NOW + 60, "title": "BNB article",
           "url": "https://example.invalid/news/5874"}
    article = _item("burnnorblaze", row["id"], row["ts"], row["title"])
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        env = {"NEWS_ENABLED": "1", "NEWS_GAMES": "burnnorblaze",
               f"DISCORD_WEBHOOK_NEWS_{slug('burnnorblaze')}": HOOKS["burnnorblaze"]}
        # ctx.games is the *active* list — empty here, exactly like run_once builds it for
        # a disabled game; the registry (games_all) is what run_news must fall back to.
        ctx = _ctx(path, now=NOW, games=[], **env)
        assert ctx.games == []
        dp, ap = _reader_patch("burnnorblaze", [row], article)
        with dp, ap, \
             patch("gamexpress.media.news_media_available", new=AsyncMock(return_value=True)), \
             patch("gamexpress.sources.candidate_thumbnail.with_verified_fallback",
                   new=AsyncMock(side_effect=lambda _f, art: art)):
            _run(run_news(ctx))          # 1) baseline seed
            ctx.state.save()
        ctx = _ctx(path, now=NOW + 3600, games=[], **env)
        dp, ap = _reader_patch("burnnorblaze", [row], article)
        with dp, ap, \
             patch("gamexpress.media.news_media_available", new=AsyncMock(return_value=True)), \
             patch("gamexpress.sources.candidate_thumbnail.with_verified_fallback",
                   new=AsyncMock(side_effect=lambda _f, art: art)):
            _run(run_news(ctx))          # 2) one delivery
        assert len(_posts(ctx)) == 1, ctx.report
        assert ctx.state.news_record("burnnorblaze")["records"]["5874"]["status"] == "posted"


def test_backfill_opens_floor_oldest_first_caps_and_never_reposts():
    rows = [
        {"id": "old-1", "ts": NOW - 10 * 86400, "title": "Oldest",
         "url": "https://example.invalid/news/old-1"},
        {"id": "old-2", "ts": NOW - 5 * 86400, "title": "Middle",
         "url": "https://example.invalid/news/old-2"},
        {"id": "old-3", "ts": NOW - 3 * 86400, "title": "Newest",
         "url": "https://example.invalid/news/old-3"},
    ]
    article_for = {row["id"]: _item("nte", row["id"], row["ts"], row["title"]) for row in rows}
    env = {"NEWS_ENABLED": "1", "NEWS_GAMES": "nte",
           "DISCORD_WEBHOOK_NEWS_NTE": HOOKS["nte"], "NEWS_BACKFILL": "1",
           "NEWS_BACKFILL_LIMIT": "2"}

    def reader_patches():
        module = news_reader_module(load_games()["nte"])
        return (
            patch.object(module, "discover_news", new=AsyncMock(return_value=rows)),
            patch.object(module, "news_article",
                         new=AsyncMock(side_effect=lambda _f, _g, row: article_for[row["id"]])),
            patch("gamexpress.media.news_media_available", new=AsyncMock(return_value=True)),
            patch("gamexpress.sources.candidate_thumbnail.with_verified_fallback",
                  new=AsyncMock(side_effect=lambda _f, art: art)),
        )

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        # Run 1: never-baselined + backfill → floor opens at 0 and the catch-up starts in
        # the same manual dispatch: oldest-first, capped at NEWS_BACKFILL_LIMIT=2.
        ctx = _ctx(path, games=[load_games()["nte"]], **env)
        patches = reader_patches()
        with patches[0], patches[1], patches[2], patches[3]:
            _run(run_news(ctx))
        assert any("backfill floor opened" in line for line in ctx.report), ctx.report
        posts = _posts(ctx)
        assert len(posts) == 2, (len(posts), ctx.report)
        delivered = [line for line in ctx.report if "delivered" in line]
        assert "old-1" in delivered[0] and "old-2" in delivered[1], delivered
        assert any(isinstance(w, RetryableWarning) and "backfill paused after 2 delivered" in str(w)
                   for w in ctx.warnings), ctx.warnings
        record = ctx.state.news_record("nte")
        assert record["floor"] == 0 and record["paused"] is False
        assert record["floor"] == 0, "backfill must never advance the floor mid-catch-up"
        assert record["records"]["old-1"]["status"] == "posted"
        assert record["records"]["old-2"]["status"] == "posted"
        assert "old-3" not in record["records"], "the cap must stop before the third article"
        ctx.state.save()

        # Run 2 with backfill off: the pause promised "continues next run" — the floor is
        # still 0, so the remaining backlog drains here; posted IDs never repost.
        env_normal = {k: v for k, v in env.items()
                      if k not in ("NEWS_BACKFILL", "NEWS_BACKFILL_LIMIT")}
        ctx = _ctx(path, games=[load_games()["nte"]], **env_normal)
        patches = reader_patches()
        with patches[0], patches[1], patches[2], patches[3]:
            _run(run_news(ctx))
        posts = _posts(ctx)
        assert len(posts) == 1, (len(posts), ctx.report)
        delivered = [line for line in ctx.report if "delivered" in line]
        assert "old-3" in delivered[0], delivered
        assert "backfill floor opened" not in "\n".join(ctx.report)
        record = ctx.state.news_record("nte")
        assert record["floor"] == 0, "the floor never advances mid-catch-up"
        assert record["records"]["old-1"]["status"] == "posted"
        assert record["records"]["old-2"]["status"] == "posted"
        assert record["records"]["old-3"]["status"] == "posted"

        # A fresh eligible row still delivers after the catch-up (normal window rule):
        # the row must sit after the baseline instant (floor = T) and within `now`.
        fresh = {"id": "fresh-1", "ts": NOW + 60, "title": "Fresh",
                 "url": "https://example.invalid/news/fresh-1"}
        article_for["fresh-1"] = _item("nte", "fresh-1", fresh["ts"], fresh["title"])
        ctx = _ctx(path, now=NOW + 3600, games=[load_games()["nte"]], **env_normal)
        module = news_reader_module(load_games()["nte"])
        with patch.object(module, "discover_news", new=AsyncMock(return_value=[fresh])), \
             patch.object(module, "news_article",
                          new=AsyncMock(return_value=article_for["fresh-1"])), \
             patch("gamexpress.media.news_media_available", new=AsyncMock(return_value=True)), \
             patch("gamexpress.sources.candidate_thumbnail.with_verified_fallback",
                   new=AsyncMock(side_effect=lambda _f, art: art)):
            _run(run_news(ctx))
        assert len(_posts(ctx)) == 1, ctx.report
        record = ctx.state.news_record("nte")
        assert record["records"]["fresh-1"]["status"] == "posted"
        assert record["records"]["old-1"]["status"] == "posted"
        assert record["records"]["old-2"]["status"] == "posted"
        assert record["records"]["old-3"]["status"] == "posted"


def test_legacy_candidate_keys_are_stripped_and_the_clean_state_is_persisted():
    """The stale `candidate_news_monitor_hold` in production state used to fail-closed the
    preflight before any feature ran. Live load must drop the legacy keys and save them gone."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        legacy = {
            "schema": 1,
            "candidate_news_storage": "shared-v1",
            "candidate_news_monitor_hold": "50373773981:1",
            "candidate_news": {"nte": {"version": 2, "source": "nte", "route": "a" * 16,
                                       "posted": {}, "pending": [], "partial": None}},
            "news": {"genshin": {"floor": 1795000000, "paused": False, "records": {}}},
        }
        path.write_text(json.dumps(legacy), encoding="utf-8")
        settings = load_settings({"ENABLED_FEATURES": "none", "STATE_PATH": str(path),
                                  "REDDIT_ENABLED": "0"})
        with contextlib.redirect_stdout(io.StringIO()):
            ctx = asyncio.run(run_once(settings))
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert "candidate_news" not in saved
        assert "candidate_news_storage" not in saved
        assert "candidate_news_monitor_hold" not in saved
        # Ordinary state survives untouched.
        assert saved["news"]["genshin"]["floor"] == 1795000000
        assert "candidate_news" not in ctx.state.data
        # A second load is a no-op, not an error.
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(run_once(settings))
        assert json.loads(path.read_text(encoding="utf-8")).get("news") == saved["news"]


def test_workflow_gate_and_script_surface_names_only_surviving_files():
    import yaml

    wf = ROOT / ".github" / "workflows"
    monitor = yaml.safe_load((wf / "game_express.yml").read_text(encoding="utf-8"))
    on = monitor.get("on") or monitor.get(True)
    inputs = on["workflow_dispatch"]["inputs"]
    assert "backfill" in inputs
    assert inputs["backfill"]["default"] in (False, "false")
    env = monitor["jobs"]["monitor"]["env"]
    assert env["NEWS_BACKFILL"] == "${{ inputs.backfill && '1' || '0' }}"
    assert "NEWS_CANDIDATES_LEDGER_TOKEN" not in env
    assert "ACTIONS_READ_TOKEN" not in json.dumps(monitor)
    steps = monitor["jobs"]["monitor"]["steps"]
    ids = {str(s.get("id", "")) for s in steps}
    names = {str(s.get("name", "")) for s in steps}
    assert "state_mode" not in ids and "shared_guard" not in ids
    assert not any("held shared-state evidence" in n for n in names)
    assert "candidate_news_checkpoint" not in json.dumps(monitor)
    assert set(inputs) >= {"mode", "only", "game", "repost", "backfill", "test", "ping", "youtube_repair"}

    ci_text = (wf / "ci.yml").read_text(encoding="utf-8")
    for dead in ("test_day_news_candidate", "test_candidate_news_delivery",
                 "test_rehearsal_claims", "python tools/", "Development-only private"):
        assert dead not in ci_text, dead
    bump_text = (wf / "python_version_bump.yml").read_text(encoding="utf-8")
    for dead in ("test_candidate_news_delivery", "test_rehearsal_claims",
                 "source_research_probe.py", "live_news_probe.py", "tools/"):
        assert dead not in bump_text, dead

    spec = importlib.util.spec_from_file_location("rebuild_sync_prod",
                                                  ROOT / ".github" / "scripts" / "sync_prod.py")
    sync_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync_mod)
    synced = {Path(p).name for p in sync_mod.SYNC_WORKFLOW_FILES}
    assert synced == {"ci.yml", "game_express.yml", "python_version_bump.yml"}
    retired = {Path(p).name for p in sync_mod.RETIRED_WORKFLOW_FILES}
    for dead in ("candidate_news_catchup.yml", "candidate_news_recovery.yml",
                 "background_wording_audit.yml", "private_delivery.yml",
                 "source_research_probe.yml"):
        assert dead in retired, dead
    for gone in ("stage_reviewed_lifecycle", "stage_candidate_lifecycle",
                 "_wait_for_shared_monitor", "prepare_candidate_enrollment", "candidate_plan"):
        assert not hasattr(sync_mod, gone), gone

    bump_spec = importlib.util.spec_from_file_location("rebuild_python_bump",
                                                       ROOT / ".github" / "scripts" / "python_version_bump.py")
    bump_mod = importlib.util.module_from_spec(bump_spec)
    bump_spec.loader.exec_module(bump_mod)
    allowed = " ".join(sorted(bump_mod.ALLOWED_WRITES))
    workflow_files = " ".join(bump_mod.WORKFLOW_FILES)
    for dead in ("candidate_news_recovery", "candidate_news_catchup",
                 "source_research_probe", "private_delivery"):
        assert dead not in allowed, dead
        assert dead not in workflow_files, dead
    assert {"ci.yml", "game_express.yml", "python_version_bump.yml", "sync_prod.yml"} <= set(bump_mod.ALLOWED_WRITES)


TESTS = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]

def _rolling_item(game_key, ident, ts, body):
    return Item(
        "official-site", game_key, ident,
        f"https://example.invalid/news/{ident}", f"Rolling {ident}", "", ts,
        article_blocks=[{"kind": "text", "text": body}],
        author="Official Author",
    )


def _day_row(ident, ts):
    day = datetime.fromtimestamp(ts).date().isoformat()
    return {"id": ident, "title": f"Rolling {ident}", "date": day, "ts": ts,
            "url": f"https://example.invalid/newsDetail?id={ident}"}


def _rolling_run(game, path, now, env, disc, art):
    from gamexpress.sources import silverpalace

    ctx = _ctx(path, now=now, games=[game], **env)
    with patch.object(silverpalace, "discover_news", new=disc), \
         patch.object(silverpalace, "news_article", new=art), \
         patch("gamexpress.media.news_media_available", new=AsyncMock(return_value=True)), \
         patch("gamexpress.sources.candidate_thumbnail.with_verified_fallback",
               new=AsyncMock(side_effect=lambda _f, a: a)):
        _run(run_news(ctx))
    ctx.state.save()
    return ctx


def test_day_only_rolling_republication_redelivers_as_new_post():
    """Silver Palace's cumulative rolling notice (id 388) is re-dated in place: same id,
    newer publish day, longer body. The delivered record's day advancing must be
    recognised as a republication — delivered as a fresh post (an in-place edit cannot
    grow the message set), previous messages untouched — then deduped. Pre-fix,
    row_mod=0 <= prev_mod buried the update forever (probe v11, 2026-12-31)."""
    game = load_games()["silverpalace"]
    floor_day = NOW - NOW % 86400
    day1, day2 = floor_day + 86400, floor_day + 2 * 86400
    env = {"NEWS_ENABLED": "1", "NEWS_GAMES": "silverpalace", "NEWS_EXPAND_FULL": "1",
           "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOKS["silverpalace"]}
    seed = _day_row("370", floor_day)
    v1 = _rolling_item("silverpalace", "388", day1, "First update body.")
    v2 = _rolling_item("silverpalace", "388", day2, "Second update body. " * 2000)
    current = {"388": v1}

    async def article(fetcher, gm, row):
        return current[row["id"]]

    disc = AsyncMock(side_effect=[
        [seed],
        [seed, _day_row("388", day1)],
        [_day_row("388", day2)],
        [_day_row("388", day2)],
        [_day_row("388", day2)],
    ])
    art = AsyncMock(side_effect=article)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        _rolling_run(game, path, NOW, env, disc, art)  # silent baseline; 370 seeded
        ctx = _rolling_run(game, path, day1 + 3600, env, disc, art)
        assert len(_posts(ctx)) == 1, ctx.report
        record = ctx.state.news_record("silverpalace")
        first = record["records"]["388"]
        assert first["status"] == "posted" and first["ts"] == day1
        first_messages = list(first["messages"])
        # Pre-fix record shape: the bounded recheck signature was pruned long ago and
        # no edit_sig was ever stored — the republication must still be caught.
        record.get("rechecks", {}).pop("388", None)
        first.pop("edit_sig", None)
        ctx.state.save()
        current["388"] = v2
        ctx = _rolling_run(game, path, day2 + 3600, env, disc, art)
        sent = ctx.webhook.sent
        assert {s["method"] for s in sent} == {"POST"} and len(sent) >= 2, (sent, ctx.report, ctx.warnings)
        record = ctx.state.news_record("silverpalace")
        second = record["records"]["388"]
        assert second["status"] == "posted" and second["ts"] == day2
        assert second["republished_from_ts"] == day1
        assert len(second["messages"]) == len(sent)
        assert len(second["messages"]) > len(first_messages)  # replaced, not appended to
        assert any("republished 388 as a new post" in line for line in ctx.report), ctx.report
        assert not any("edited page count changed" in w for w in ctx.warnings), ctx.warnings
        # Bounded recheck window: same incarnation re-renders, signature matches, no send.
        ctx = _rolling_run(game, path, day2 + 7600, env, disc, art)
        assert _posts(ctx) == [] and all(s["method"] != "PATCH" for s in ctx.webhook.sent), ctx.report
        # Steady state: no render, no send.
        calls = len(art.await_args_list)
        ctx = _rolling_run(game, path, day2 + 20000, env, disc, art)
        assert _posts(ctx) == [] and all(s["method"] != "PATCH" for s in ctx.webhook.sent), ctx.report
        assert len(art.await_args_list) == calls


def test_day_only_republication_same_count_edits_and_same_signature_bumps_ts():
    """A re-dated rolling article whose new incarnation renders to the SAME page count
    is edited in place (never reposted); a pure date bump with identical content only
    advances the record ts and stores the signature. Both then dedupe without renders."""
    game = load_games()["silverpalace"]
    floor_day = NOW - NOW % 86400
    day1, day2 = floor_day + 86400, floor_day + 2 * 86400
    env = {"NEWS_ENABLED": "1", "NEWS_GAMES": "silverpalace", "NEWS_EXPAND_FULL": "1",
           "DISCORD_WEBHOOK_NEWS_SILVERPALACE": HOOKS["silverpalace"]}
    seed = _day_row("370", floor_day)
    current = {
        "389": _rolling_item("silverpalace", "389", day1, "Alpha body."),
        "390": _rolling_item("silverpalace", "390", day1, "Gamma body."),
    }

    async def article(fetcher, gm, row):
        return current[row["id"]]

    disc = AsyncMock(side_effect=[
        [seed],
        [_day_row("389", day1), _day_row("390", day1)],
        [_day_row("389", day2), _day_row("390", day2)],
        [_day_row("389", day2), _day_row("390", day2)],
    ])
    art = AsyncMock(side_effect=article)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        _rolling_run(game, path, NOW, env, disc, art)
        ctx = _rolling_run(game, path, day1 + 3600, env, disc, art)
        assert len(_posts(ctx)) == 2, ctx.report
        record = ctx.state.news_record("silverpalace")
        msgs389 = list(record["records"]["389"]["messages"])
        msgs390 = list(record["records"]["390"]["messages"])
        current["389"] = _rolling_item("silverpalace", "389", day2, "Beta body, revised.")
        # 390 keeps its exact item: a pure re-date with identical content.
        ctx = _rolling_run(game, path, day2 + 3600, env, disc, art)
        assert _posts(ctx) == [], ctx.report
        assert [s["method"] for s in ctx.webhook.sent] == ["PATCH"], (ctx.webhook.sent, ctx.warnings)
        record = ctx.state.news_record("silverpalace")
        edited = record["records"]["389"]
        assert edited["ts"] == day2 and edited["messages"] == msgs389 and edited.get("edit_sig")
        bumped = record["records"]["390"]
        assert bumped["ts"] == day2 and bumped["messages"] == msgs390 and bumped.get("edit_sig")
        assert any("edited 389" in line for line in ctx.report), ctx.report
        assert not any("edited page count changed" in w for w in ctx.warnings), ctx.warnings
        calls = len(art.await_args_list)
        ctx = _rolling_run(game, path, day2 + 20000, env, disc, art)
        assert _posts(ctx) == [] and all(s["method"] != "PATCH" for s in ctx.webhook.sent), ctx.report
        assert len(art.await_args_list) == calls

if __name__ == "__main__":
    failed = 0
    for fn in TESTS:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except Exception as exc:                                  # noqa: BLE001
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed")
    sys.exit(1 if failed else 0)
