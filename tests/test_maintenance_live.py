"""Feature 4, third card — "Servers Live" (2026-11-04). Offline, no secrets.

Covers the two signals and every guard around them:

  * HoYoPlay games: `getGlobalApplicationMaintenance` flips `object -> null` after it was seen set
    for the version this install announced -> one Servers Live card (observed), the Maintenance
    Started card's End Time corrected to the actual reopening, nothing twice.
  * Every game: the publisher's completion notice / tweet (`maint_completed_ts`) -> Servers Live
    (official); it also upgrades an observed card silently, never reposting.
  * Never: before `maint_start_ts + 20 min`, after +24 h, without a posted Maintenance Started
    card, for a version joined midway (seeded), on an unknown gateway answer, or on a flag that
    was never seen set. Completion phrases quoted in future tense by the maintenance PREVIEW
    ("compensation ... after the update maintenance is finished") are not completions.

Run:  python tests/test_maintenance_live.py      (CI runs it next to the other offline suites)
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_smoke import GAMES, HOOK, ScriptedWebhook, fx, make_ctx  # noqa: E402

from gamexpress import maintenance, schedule  # noqa: E402
from gamexpress.cards import maintenance_payload, validate_payload  # noqa: E402
from gamexpress.discord import SendResult  # noqa: E402
from gamexpress.models import Item  # noqa: E402
from gamexpress.sources import launcher as launcher_mod  # noqa: E402
from gamexpress.sources.hoyolab import _post_text  # noqa: E402

# GI 7.2 (real): pre-load 2026-11-02 11:00 UTC+8, maintenance 2026-11-04 06:00-11:00 UTC+8.
GI_PRE, GI_START, GI_END = 1793588400, 1793743200, 1793761200
GI_VIDEO = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/launch_7_2.mp4"
GI_MAINT_URL = launcher_mod.MAINT_STATUS["gopR6Cufr3"][0]
PING = "1296268365593186426"
IN_MAINT = {"retcode": 0, "message": "OK", "data": {"application_maintenance": {
    "start_time": str(GI_START), "end_time": str(GI_END), "msg": "Version update in progress"}}}
OPEN = {"retcode": 0, "message": "OK", "data": {"application_maintenance": None}}


class _Fetcher:
    """`get_json` routed by URL; counts the maintenance-status reads so idle runs prove 0."""

    def __init__(self, *, maint=None, available=()):
        self.maint = maint
        self.available = set(available)
        self.calls: list[tuple[str, dict]] = []

    async def verify_media(self, url):
        return url in self.available

    async def get_text(self, url, *, source, headers=None, params=None, retries=2, timeout=None):
        return None

    async def get_json(self, url, *, source, headers=None, params=None, retries=2, timeout=None, allow_redirects=True):
        if url == GI_MAINT_URL:
            self.calls.append((source, dict(headers or {})))
            return self.maint() if callable(self.maint) else self.maint
        return None

    @property
    def maint_reads(self) -> int:
        return sum(1 for src, _ in self.calls if src == "hoyo-maint")


def _gi_ctx(path, now, **extra):
    ctx = make_ctx(path, now=now, MAINTENANCE_ENABLED="1", ONLY="maintenance", MAINTENANCE_GAMES="genshin",
                   DISCORD_WEBHOOK_MAINTENANCE_GENSHIN=HOOK, PING_MAINTENANCE=PING, **extra)
    ctx.state.schedule_records("genshin")["7.2"] = {
        "status": "posted",
        "data": {"version": "7.2", "preinstall_ts": GI_PRE, "maint_start_ts": GI_START, "maint_end_ts": GI_END},
        "prov": {"preinstall_ts": [50, 1], "maint_start_ts": [50, 1], "maint_end_ts": [50, 1]},
    }
    ctx.versions["genshin"] = {"live": "7.1", "pre": "7.2", "live_tag": "7.1.0"}
    ctx.items["genshin"] = []
    return ctx


def _run(ctx, binfo=None):
    with patch.object(launcher_mod, "hoyoplay_basic_info", new=AsyncMock(return_value=binfo or {})):
        asyncio.run(maintenance.run(ctx))


def _flat(payload) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _gallery_urls(payload) -> list[str]:
    return [it["media"]["url"] for c in payload["components"][0]["components"] if c["type"] == 12
            for it in c["items"]]


def _vstate(ctx, game="genshin", ver="7.2") -> dict:
    return ctx.state.maintenance_record(game)["versions"][ver]


def _post_maintenance_card(path, *, binfo):
    """Seed before pre-load, then post the Maintenance Started card at start + 60 s."""
    ctx = _gi_ctx(path, now=GI_PRE - 3600)
    ctx.fetcher = _Fetcher()
    _run(ctx)                                                    # silent baseline
    assert ctx.webhook.sent == [] and "live" not in _vstate(ctx)
    ctx.state.save()

    ctx = _gi_ctx(path, now=GI_PRE + 60)
    ctx.fetcher = _Fetcher()
    ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "pre-msg")])
    _run(ctx)
    assert ["Pre-Load Started" in _flat(p) for p in ctx.webhook.sends] == [True]
    ctx.state.save()

    ctx = _gi_ctx(path, now=GI_START + 60)
    ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
    ctx.fetcher = _Fetcher(available=[GI_VIDEO])
    ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "maint-msg")])
    _run(ctx, binfo)
    assert ["Maintenance Started" in _flat(p) for p in ctx.webhook.sends] == [True]
    assert _vstate(ctx)["maintenance"]["status"] == "posted"
    assert ctx.fetcher.maint_reads == 0                          # first 20 minutes: not asked
    ctx.state.save()


# ------------------------------------------------------------------------------------ patterns
def test_completion_phrases_match_and_future_tense_quotes_do_not():
    positives = [
        "Version 7.2 Update Maintenance Completed",
        "The Version 7.2 update maintenance has been completed. Travelers can now log in to the game.",
        "Version 4.7 Update Maintenance Complete Notice",
        "Version 3.8 Update Completion Notice",
        "Dear Trailblazers, the Version 4.7 update maintenance has concluded.",
        "The Version 3.8 update has been completed and Rovers can now log in.",
        "Servers are now online. Thank you for your patience, Proxies!",
        "Maintenance is over!",
    ]
    negatives = [
        "Version 7.2 Update and Maintenance Notice",
        "Version 7.2 Update Maintenance Preview",
        "Update maintenance begins 2026/11/04 06:00 (UTC+8) and is estimated to take 5 hours.",
        "Our developers will distribute compensation via in-game mail within 5 hours after the update "
        "maintenance is finished.",
        "Once the maintenance is complete, Travelers can log in and claim the compensation.",
        "Travelers will be able to log in after the Version 7.2 update maintenance is completed.",
        "The maintenance is expected to be completed at 11:00 (UTC+8).",
        "If the maintenance is completed early, the servers will open early.",
        "Maintenance has been extended until 2026/11/04 12:00 (UTC+8).",
        "Pre-installation is now available.",
        "Version 7.1 Update Details and Compensation",
    ]
    for text in positives:
        assert schedule._completion_match(text), text
    for text in negatives:
        assert not schedule._completion_match(text), text


def test_real_preview_and_update_details_notices_never_yield_a_completion():
    # The GI 7.1 Update Details article quotes "after the update maintenance is finished".
    for row in fx("hoyolab_genshin_list_update_details.json")["data"]["list"]:
        post = row["post"]
        text, links, imgs = _post_text(post)
        item = Item("hoyolab", "genshin", post["post_id"], f"https://www.hoyolab.com/article/{post['post_id']}",
                    post["subject"], text, int(post["created_at"]), imgs, links)
        assert not schedule.maintenance_completed(item), item.title
        ex = schedule.extract(GAMES["genshin"], item)
        assert ex is None or "maint_completed_ts" not in ex.fields
    preview = Item("hoyolab", "genshin", "p1", "https://www.hoyolab.com/article/1", "Version 7.2 Update Maintenance Preview",
                   "Update maintenance begins 2026/11/04 06:00 (UTC+8) and is estimated to take 5 hours. "
                   "Compensation will be sent within 5 hours after the update maintenance is finished.", GI_PRE)
    ex = schedule.extract(GAMES["genshin"], preview)
    assert ex is not None and ex.fields.get("maint_start_ts") == GI_START and "maint_completed_ts" not in ex.fields


def test_completion_extract_uses_the_stated_clock_else_the_post_time():
    stated = Item("hoyolab", "genshin", "c1", "https://www.hoyolab.com/article/2", "Version 7.2 Update Maintenance Completed",
                  "The Version 7.2 update maintenance was completed at 2026/11/04 10:42 (UTC+8). Travelers can now log in.",
                  GI_START + 5 * 3600)
    ex = schedule.extract(GAMES["genshin"], stated)
    assert ex is not None and ex.kind == "maintenance" and ex.version == "7.2"
    assert ex.fields == {"maint_completed_ts": GI_START + 4 * 3600 + 42 * 60}
    tweet = Item("x", "genshin", "t1", "https://x.com/GenshinImpact/status/1", "",
                 "The Version 7.2 update maintenance has been completed. Travelers can now log in. "
                 "Maintenance Time: 2026/11/04 06:00 - 11:00 (UTC+8)", GI_START + 4 * 3600 + 50 * 60)
    ex = schedule.extract(GAMES["genshin"], tweet)
    assert ex is not None and ex.fields == {"maint_completed_ts": GI_START + 4 * 3600 + 50 * 60}


def test_parse_maintenance_status_is_strict():
    parse = launcher_mod.parse_maintenance_status
    assert parse(IN_MAINT) is True
    assert parse(OPEN) is False
    assert parse(None) is None and parse({}) is None and parse([]) is None
    assert parse({"retcode": -1, "data": {"application_maintenance": None}}) is None   # error, not "open"
    assert parse({"retcode": 0, "data": {}}) is None                                   # key missing
    assert parse({"retcode": 0, "data": {"application_maintenance": []}}) is None      # wrong shape
    assert parse({"retcode": 0, "data": {"application_maintenance": "yes"}}) is None
    branches = launcher_mod.parse_branches({"data": {"game_branches": [
        {"game": {"id": "gopR6Cufr3"}, "main": {"tag": "7.2.0"}, "pre_download": None}]}})
    assert branches["gopR6Cufr3"] == {"live": "7.2", "pre": None, "live_tag": "7.2.0"}


# ------------------------------------------------------------------------------- HoYo gateway
def test_gateway_flip_posts_servers_live_once_and_corrects_the_end_time():
    binfo = {"gopR6Cufr3": [{"video": GI_VIDEO, "background": "", "theme": "", "links": [],
                            "id": "", "type": "", "video_md5": "", "background_md5": ""}]}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        _post_maintenance_card(path, binfo=binfo)

        def at(now, answer, sends=(), edits=()):
            ctx = _gi_ctx(path, now=now)
            ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
            ctx.fetcher = _Fetcher(maint=answer, available=[GI_VIDEO])
            ctx.webhook = ScriptedWebhook(list(edits), list(sends))
            _run(ctx, binfo)
            ctx.state.save()
            return ctx

        # +10 min: inside the settling period -> the gateway is not even asked.
        ctx = at(GI_START + 600, OPEN)
        assert ctx.fetcher.maint_reads == 0 and ctx.webhook.sends == []

        # +30 min: flag set -> remembered for 7.2, nothing posted. Headers follow hoyo-update-notifier.
        ctx = at(GI_START + 1800, IN_MAINT)
        assert ctx.fetcher.maint_reads == 1 and ctx.webhook.sends == []
        src, headers = ctx.fetcher.calls[0]
        assert headers == {"x-rpc-app_version": "7.2.0", "x-rpc-client_type": "1", "x-rpc-cg_game_biz": "hk4e_global"}
        api = ctx.state.maintenance_record("genshin")["maint_api"]
        assert api["version"] == "7.2" and api["seen_set_at"] == GI_START + 1800

        # +4 h: unknown answer (gateway error) -> nothing changes, no card.
        ctx = at(GI_START + 4 * 3600, {"retcode": -100, "message": "err"})
        assert ctx.webhook.sends == [] and "live" not in _vstate(ctx)

        # +4 h 42 min: null -> ONE silent Servers Live card (tier-1 video reused, observed note),
        # and the Maintenance Started card's End Time is rewritten to the actual moment.
        live_at = GI_START + 4 * 3600 + 42 * 60
        ctx = at(live_at, OPEN, sends=[SendResult(True, 200, "live-msg")], edits=[SendResult(True, 200)])
        assert len(ctx.webhook.sends) == 1 and len(ctx.webhook.edits) == 1
        card = ctx.webhook.sends[0]
        flat = _flat(card)
        assert "[GI - 7.2] Servers Live" in flat and f"<@&{PING}>" not in flat
        assert card["allowed_mentions"] == {"parse": []}
        assert f"<t:{live_at}:f>" in flat and f"<t:{live_at}:R>" in flat
        assert "Detected from the game's maintenance status" in flat
        assert _gallery_urls(card) == [GI_VIDEO]
        assert not validate_payload(card)
        msg_id, edit = ctx.webhook.edits[0]
        assert msg_id == "maint-msg"
        assert f"※ **End Time:** <t:{live_at}:t>" in _flat(edit) and "Maintenance Started" in _flat(edit)
        assert edit["allowed_mentions"] == {"parse": [], "roles": [PING]}
        live = _vstate(ctx)["live"]
        assert live["status"] == "posted" and live["provenance"] == "observed" and live["ts"] == live_at
        maint = _vstate(ctx)["maintenance"]
        assert maint["end_ts"] == live_at and maint["end_actual"] is True and maint["timing_edit_count"] == 1
        assert any("Servers Live" in r or "live: posted" in r for r in ctx.report)
        assert any("End Time corrected" in r for r in ctx.report)

        # Later runs: no second card, no gateway read, and the scheduled 11:00 end is NOT restored.
        for later in (live_at + 300, live_at + 3600, GI_START + 23 * 3600):
            ctx = at(later, OPEN)
            assert ctx.webhook.sends == [] and ctx.webhook.edits == [] and ctx.fetcher.maint_reads == 0
            assert _vstate(ctx)["maintenance"]["end_ts"] == live_at
        # Far beyond the window (next day) the gateway is still never asked.
        ctx = at(GI_START + 2 * 86400, IN_MAINT)
        assert ctx.fetcher.maint_reads == 0 and ctx.webhook.sends == []


def test_flag_never_seen_set_or_still_set_never_posts_and_window_closes_at_24h():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        _post_maintenance_card(path, binfo={})

        def at(now, answer):
            ctx = _gi_ctx(path, now=now)
            ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
            ctx.fetcher = _Fetcher(maint=answer)
            ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "never")])
            _run(ctx)
            ctx.state.save()
            return ctx

        # `null` from the first read on (flag never observed set) is not a transition.
        for offset in (1800, 3600, 5 * 3600, 12 * 3600):
            ctx = at(GI_START + offset, OPEN)
            assert ctx.fetcher.maint_reads == 1 and ctx.webhook.sends == [] and "live" not in _vstate(ctx)
        # Set at +13 h and STILL set at +23 h 50 min: no card; at +24 h 10 min the window is closed.
        ctx = at(GI_START + 13 * 3600, IN_MAINT)
        assert ctx.webhook.sends == []
        ctx = at(GI_START + 23 * 3600 + 50 * 60, IN_MAINT)
        assert ctx.fetcher.maint_reads == 1 and ctx.webhook.sends == []
        ctx = at(GI_START + 24 * 3600 + 600, OPEN)
        assert ctx.fetcher.maint_reads == 0 and ctx.webhook.sends == [] and "live" not in _vstate(ctx)


def test_no_posted_maintenance_card_means_no_gateway_read_and_no_live():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        ctx = _gi_ctx(path, now=GI_PRE - 3600)
        ctx.fetcher = _Fetcher()
        _run(ctx)
        ctx.state.save()
        ctx = _gi_ctx(path, now=GI_PRE + 60)
        ctx.fetcher = _Fetcher()
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "pre-msg")])
        _run(ctx)
        ctx.state.save()
        # Maintenance Started send FAILS (e.g. Discord 5xx) -> nothing is "posted".
        ctx = _gi_ctx(path, now=GI_START + 60)
        ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
        ctx.fetcher = _Fetcher(maint=IN_MAINT)
        ctx.webhook = ScriptedWebhook([], [SendResult(False, 502)])
        _run(ctx)
        assert _vstate(ctx).get("maintenance") is None
        ctx.state.save()
        ctx = _gi_ctx(path, now=GI_START + 5 * 3600)
        ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
        ctx.fetcher = _Fetcher(maint=OPEN)
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "maint-late"), SendResult(True, 200, "x")])
        _run(ctx)
        # The retry inside the active window posts Maintenance Started; the gateway is only read
        # for a card that is already posted, so no Servers Live in the same run.
        assert [("Maintenance Started" in _flat(p)) for p in ctx.webhook.sends] == [True]
        assert ctx.fetcher.maint_reads == 0 and "live" not in _vstate(ctx)


def test_first_enable_during_maintenance_seeds_live_and_never_backfills():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        ctx = _gi_ctx(path, now=GI_START + 3600)            # enabled one hour into the maintenance
        ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
        ctx.fetcher = _Fetcher(maint=IN_MAINT)
        _run(ctx)
        vs = _vstate(ctx)
        assert vs["maintenance"]["status"] == "seeded" and vs["live"]["status"] == "seeded"
        assert ctx.fetcher.maint_reads == 0 and ctx.webhook.sent == []
        ctx.state.save()
        ctx = _gi_ctx(path, now=GI_START + 5 * 3600)
        ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
        ctx.fetcher = _Fetcher(maint=OPEN)
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "never")])
        _run(ctx)
        assert ctx.webhook.sends == [] and ctx.fetcher.maint_reads == 0


# ------------------------------------------------------------------ official completion notices
def _kuro_notice(ts, title="Version 3.8 Update Completion Notice", text=None):
    return Item("kuro", "wuwa", "5901", "https://wutheringwaves.kurogames.com/en/main/news/detail/5901", title,
                text or "Dear Rovers, the Version 3.8 update has been completed. Rovers can now log in and "
                        "claim the maintenance compensation.", ts)


def test_kuro_completion_notice_posts_servers_live_for_wuthering_waves():
    ww_start, ww_end = 1794427200, 1794452400          # 2026-11-12 04:00-11:00 UTC+8
    notice = Item("kuro", "wuwa", "5890", "https://wutheringwaves.kurogames.com/en/main/news/detail/5890",
                  "Version 3.8 Update Maintenance Notice",
                  "Version 3.8 pre-download will begin at 2026/11/10 10:00 (UTC+8).\n"
                  "Maintenance Time: 2026/11/12 04:00 - 11:00 (UTC+8)\nCompensation: Astrite ×300", ww_start - 2 * 86400)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"

        def ctx_at(now, items):
            c = make_ctx(path, now=now, MAINTENANCE_ENABLED="1", ONLY="maintenance", MAINTENANCE_GAMES="wuwa",
                         DISCORD_WEBHOOK_MAINTENANCE_WUWA=HOOK, PING_MAINTENANCE=PING,
                         PING_SERVERS_LIVE="123456789012345678")
            # The Kuro launcher lists the pre-download from 3.8's pre-load moment and 3.8 as live
            # from maintenance start, exactly as the real index does.
            pre_open, live_now = now >= ww_start - 2 * 86400 + 6 * 3600, now >= ww_start
            c.versions["wuwa"] = {"live": "3.8" if live_now else "3.7",
                                  "pre": None if (live_now or not pre_open) else "3.8"}
            c.items["wuwa"] = list(items)
            c.fetcher = _Fetcher()
            return c

        ctx = ctx_at(ww_start - 3 * 86400, [])
        _run(ctx)
        ctx.state.save()                                                   # silent baseline
        ctx = ctx_at(ww_start - 2 * 86400 + 6 * 3600 + 120, [notice])      # pre-download 10:00 UTC+8
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "ww-pre")])
        _run(ctx)
        assert ["Pre-Load Started" in _flat(p) for p in ctx.webhook.sends] == [True]
        ctx.state.save()
        ctx = ctx_at(ww_start + 120, [notice])
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "ww-maint")])
        _run(ctx)
        assert any("Maintenance Started" in _flat(p) for p in ctx.webhook.sends)
        ctx.state.save()
        # The completion notice published 5 min before the scheduled end -> official Servers Live,
        # no "detected" note; End Time on the maintenance card corrected to the notice time.
        done = ww_end - 300
        ctx = ctx_at(done + 240, [notice, _kuro_notice(done)])
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [SendResult(True, 200, "ww-live")])
        _run(ctx)
        assert len(ctx.webhook.sends) == 1 and len(ctx.webhook.edits) == 1
        flat = _flat(ctx.webhook.sends[0])
        assert "<@&123456789012345678>" in flat and f"<@&{PING}>" not in flat
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": [], "roles": ["123456789012345678"]}
        assert "[WW - 3.8] Servers Live" in flat and f"<t:{done}:f>" in flat and "Detected from" not in flat
        assert _vstate(ctx, "wuwa", "3.8")["live"] == {
            **_vstate(ctx, "wuwa", "3.8")["live"], "status": "posted", "provenance": "official", "ts": done}
        assert ctx.webhook.edits[0][0] == "ww-maint" and f"<t:{done}:t>" in _flat(ctx.webhook.edits[0][1])
        ctx.state.save()
        ctx = ctx_at(done + 900, [notice, _kuro_notice(done)])
        ctx.webhook = ScriptedWebhook([], [])
        _run(ctx)
        assert ctx.webhook.sends == [] and ctx.webhook.edits == []


# ------------------------------------------------------------------ WuWa KV milestone gallery (the feature-4 scenario ladder)
# The real 3.8 launcher KV, captured from the live chain on the CI runners
# (historical kuro-kv-probe research run 47297115155) and matched by
# the operator against their own delivered 3.8 record: the KV slot is the video
# plus its full-resolution KV artwork (firstFrameImage), never the slogan overlay.
_WUWA_38_BG_CODE = "d5f20901184c427d97817dfa289b4cbd"
_WUWA_38_VIDEO = ("https://hw-pcdownload-qcloud.aki-game.net/launcher/game/50019/G153/steam/"
                  "assets/background/20261106/ff0934ed0155490ebee95201b758e07a.mp4")
_WUWA_38_KV = ("https://hw-pcdownload-qcloud.aki-game.net/launcher/game/50019/G153/steam/"
               "assets/background/20261106/bbaf7234687942a09b65cd69a2667ce6.webp")
_WUWA_38_SLOGAN = ("https://hw-pcdownload-qcloud.aki-game.net/launcher/game/50019/G153/steam/"
                   "assets/background/20261106/4f890473a4ac45c39b4f07a0596dc622.png")
_WUWA_38_BG_JSON = {"functionSwitch": 1, "backgroundFileType": 2, "backgroundFile": _WUWA_38_VIDEO,
                    "firstFrameImage": _WUWA_38_KV, "slogan": _WUWA_38_SLOGAN}
# The scenario's real 3.8 Special Program art and official notice article cover.
_WUWA_38_PROGRAM = "https://pbs.twimg.com/media/HVyzmyFasAEAQsu.jpg"
_WUWA_38_ARTICLE = ("https://hw-media-cdn-mingchao.kurogame.com/object/1793894400000/"
                    "1mjwfjptqlu5av4z22-1793947386371.png")


class _KuroFetcher(_Fetcher):
    """`_Fetcher` with the Kuro launcher chain routed by URL (real captured shapes)."""

    def __init__(self, *, maint=None, available=(), json_map=None):
        super().__init__(maint=maint, available=available)
        self._json_map = dict(json_map or {})

    async def get_json(self, url, *, source, headers=None, params=None, retries=2, timeout=None,
                       allow_redirects=True):
        if url in self._json_map:
            return self._json_map[url]
        return await super().get_json(url, source=source, headers=headers, params=params,
                                      retries=retries, timeout=timeout, allow_redirects=allow_redirects)


def _wuwa_ctx(path, now, items, *, json_map=None, available=()):
    """The real 3.8 cycle: pre-download opens 2026-11-10, maintenance 2026-11-12 (UTC+8)."""
    ww_pre, ww_start = 1794276000, 1794427200
    c = make_ctx(path, now=now, MAINTENANCE_ENABLED="1", ONLY="maintenance", MAINTENANCE_GAMES="wuwa",
                 DISCORD_WEBHOOK_MAINTENANCE_WUWA=HOOK, PING_MAINTENANCE=PING)
    pre_open, live_now = now >= ww_pre, now >= ww_start
    # The Kuro launcher version dict carries the background function code, exactly
    # as `kuro.launcher_versions` returns it (`{"live", "pre", "bg_code"}`).
    c.versions["wuwa"] = {"live": "3.8" if live_now else "3.7",
                          "pre": None if (live_now or not pre_open) else "3.8",
                          "bg_code": _WUWA_38_BG_CODE}
    c.items["wuwa"] = list(items)
    c.fetcher = _KuroFetcher(json_map=json_map, available=available)
    return c


def _wuwa_notice():
    ww_pre = 1794276000
    return Item("kuro", "wuwa", "5890", "https://wutheringwaves.kurogames.com/en/main/news/detail/5890",
                "Version 3.8 Update Maintenance Notice",
                "Version 3.8 pre-download will begin at 2026/11/10 10:00 (UTC+8).\n"
                "Maintenance Time: 2026/11/12 04:00 - 11:00 (UTC+8)\nCompensation: Astrite ×300",
                ww_pre - 2 * 86400)


def test_wuwa_milestone_cards_carry_the_launcher_kv_video_and_its_full_resolution_kv():
    """KV detected -> every milestone card galleries [KV video, KV artwork]; slogan never media."""
    from gamexpress.sources import kuro

    ww_start, ww_pre, ww_end = 1794427200, 1794276000, 1794452400
    notice = _wuwa_notice()
    json_map = {
        kuro.LAUNCHER_V2_BACKGROUND.format(_WUWA_38_BG_CODE): _WUWA_38_BG_JSON,
        kuro.BASE + "MainMenu.json": {"article": [{"articleId": "5890",
                                                   "articleTitle": "Wuthering Waves Version 3.8 Update Maintenance Notice",
                                                   "startTime": "2026-11-07 15:00:00"}]},
        kuro.BASE + "article/5890.json": {"articleId": "5890",
                                          "articleTitle": "Wuthering Waves Version 3.8 Update Maintenance Notice",
                                          "articleContent": f'<p><img src="{_WUWA_38_KV}"/></p>'},
    }
    available = {_WUWA_38_VIDEO, _WUWA_38_KV}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        ctx = _wuwa_ctx(path, ww_pre - 3 * 86400, [])
        _run(ctx)                                                          # silent baseline
        ctx.state.save()
        ctx = _wuwa_ctx(path, ww_pre + 120, [notice], json_map=json_map, available=available)
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "ww-pre")])
        _run(ctx)
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        # The refined scenario order: tier-one KV artwork first, then its retained video.
        assert _gallery_urls(ctx.webhook.sends[0]) == [_WUWA_38_KV, _WUWA_38_VIDEO]
        flat = _flat(ctx.webhook.sends[0])
        assert "Pre-Load Started" in flat and _WUWA_38_SLOGAN not in flat and not validate_payload(
            ctx.webhook.sends[0])
        preload = _vstate(ctx, "wuwa", "3.8")["preload"]
        assert preload["media_tier"] == 1 and preload["media_url"] == _WUWA_38_VIDEO
        # Pre-load shows the notice KV, never the next version's launcher frame.
        assert not preload["additional_media_url"] and preload["kv_media_urls"] == [_WUWA_38_KV]
        ctx.state.save()
        ctx = _wuwa_ctx(path, ww_start + 120, [notice], json_map=json_map, available=available)
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "ww-maint")])
        _run(ctx)
        assert len(ctx.webhook.sends) == 1
        assert _gallery_urls(ctx.webhook.sends[0]) == [_WUWA_38_KV, _WUWA_38_VIDEO]
        ctx.state.save()
        # Servers Live carries the same pair, and a replay reposts nothing.
        done = ww_end - 300
        ctx = _wuwa_ctx(path, done + 240, [notice, _kuro_notice(done)],
                        json_map=json_map, available=available)
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [SendResult(True, 200, "ww-live")])
        _run(ctx)
        assert len(ctx.webhook.sends) == 1
        assert _gallery_urls(ctx.webhook.sends[0]) == [_WUWA_38_KV, _WUWA_38_VIDEO]
        live = _vstate(ctx, "wuwa", "3.8")["live"]
        assert live["status"] == "posted" and not live["additional_media_url"]
        assert live["kv_media_urls"] == [_WUWA_38_KV]
        ctx.state.save()
        ctx = _wuwa_ctx(path, done + 900, [notice, _kuro_notice(done)],
                        json_map=json_map, available=available)
        ctx.webhook = ScriptedWebhook([], [])
        _run(ctx)
        assert ctx.webhook.sends == [] and ctx.webhook.edits == []


def test_wuwa_program_art_card_carries_the_notice_as_its_kv_and_never_a_slot_pair():
    """No KV video -> Special Program art (full-res twimg orig) with the notice as its KV."""
    from gamexpress.launch_kv import select as launch_kv_select

    plan = {"version": "3.8", "preinstall_ts": 1794276000, "maint_start_ts": 1794427200,
            "schedule_images": [_WUWA_38_ARTICLE], "override": {}}
    pins = {"wuwa": {"3.8": {"image": _WUWA_38_PROGRAM}}}
    ctx = type("Context", (), {"now": 1794276000, "versions": {"wuwa": {}},
                               "fetcher": _Fetcher(available={_WUWA_38_PROGRAM + "?name=orig",
                                                              _WUWA_38_ARTICLE})})()
    tier, url = asyncio.run(maintenance.resolve_launch_media(
        ctx, GAMES["wuwa"], "3.8", plan, {}, basic_info={}, program_pins=pins, kuro_media={}))
    assert tier == 3 and url == _WUWA_38_PROGRAM + "?name=orig"            # never a small variant
    # The notice article is the card's KV gallery — on a live/maintenance card the
    # launcher frame may ride behind it, but never onto an image-only primary.
    kvs = asyncio.run(launch_kv_select(
        ctx, GAMES["wuwa"], "3.8", plan, url, None, basic_info={}, versions_state={}, cache={},
        kuro_media={}, kind="maintenance", kuro_notice=_WUWA_38_ARTICLE))
    assert kvs == [_WUWA_38_ARTICLE]
    # An owned slot never self-pairs onto an image-only card either.
    tagged = {"video": _WUWA_38_VIDEO, "artwork": _WUWA_38_KV, "version": "3.8"}
    assert asyncio.run(maintenance._kuro_concurrent_video(
        ctx, GAMES["wuwa"], "3.8", plan, url, tagged, {}, verified_cache={})) is None


def test_wuwa_dual_video_sibling_requires_an_owned_version_matched_slot_video():
    """A video card may gain only a second, version-matched, verified launcher slot video."""
    second = ("https://hw-pcdownload-qcloud.aki-game.net/launcher/game/50019/G153/steam/assets/"
              "background/20261106/second-slot.mp4")
    plan = {"version": "3.8", "preinstall_ts": 1794276000, "maint_start_ts": 1794427200,
            "schedule_images": [], "override": {}}
    fetcher = _Fetcher(available={_WUWA_38_VIDEO, second})
    ctx = type("Context", (), {"now": 1794276000,
                               "versions": {"wuwa": {"live": "3.7", "pre": "3.8",
                                                     "pre_media": {"version": "3.8", "video": second}}},
                               "fetcher": fetcher})()
    kmedia = {"video": _WUWA_38_VIDEO, "artwork": _WUWA_38_KV, "version": "3.8"}
    # The owned, version-matched second slot video rides beside the primary.
    assert asyncio.run(maintenance._kuro_concurrent_video(
        ctx, GAMES["wuwa"], "3.8", plan, _WUWA_38_VIDEO, kmedia, {}, verified_cache={})) == second
    # An image-only primary never gains a video sibling.
    assert asyncio.run(maintenance._kuro_concurrent_video(
        ctx, GAMES["wuwa"], "3.8", plan, _WUWA_38_KV, kmedia, {}, verified_cache={})) is None
    # The primary never pairs with itself, whatever slot carries it.
    ctx.versions["wuwa"]["pre_media"] = {"version": "3.8", "video": _WUWA_38_VIDEO}
    assert asyncio.run(maintenance._kuro_concurrent_video(
        ctx, GAMES["wuwa"], "3.8", plan, _WUWA_38_VIDEO, kmedia, {}, verified_cache={})) is None
    # A slot owned by another version (or unowned) offers nothing.
    ctx.versions["wuwa"]["pre_media"] = {"version": "3.7", "video": second}
    assert asyncio.run(maintenance._kuro_concurrent_video(
        ctx, GAMES["wuwa"], "3.8", plan, _WUWA_38_VIDEO, kmedia, {}, verified_cache={})) is None
    ctx.versions["wuwa"]["pre_media"] = {"version": "", "video": second}
    assert asyncio.run(maintenance._kuro_concurrent_video(
        ctx, GAMES["wuwa"], "3.8", plan, _WUWA_38_VIDEO, kmedia, {}, verified_cache={})) is None
    # A URL a prior version's card actually carried stays blocked (locks always count;
    # a bare in-window date observation would not).
    prior = {"3.7": {"launch_media": {"version": "3.7", "video": second}}}
    ctx.versions["wuwa"]["pre_media"] = {"version": "3.8", "video": second}
    assert asyncio.run(maintenance._kuro_concurrent_video(
        ctx, GAMES["wuwa"], "3.8", plan, _WUWA_38_VIDEO, None, prior, verified_cache={})) is None


_NTE_FEED_VIDEO = "https://peebify.net/launcher/wallpaper/neverness-to-everness/wallpaper-custom.mp4?v=eb075979"
_NTE_FEED_KV = "https://peebify.net/launcher/wallpaper/neverness-to-everness/static-custom.webp?v=d624c57e"
_NTE_FEED_KV_SHA = "d624c57e" + "0" * 56
_NTE_ARTICLE = "https://ntevmg.perfectworld.com/webops/nte/104en.jpg"


def test_nte_feed_video_card_pairs_the_feeds_own_static_kv_image():
    """A tier-1 feed-video card pairs the feed's own sha-validated static KV
    image — the poster pair the launcher itself renders next to that clip. The
    2026-12-04 delivery review found every feed-changed card carrying the
    notice article cover instead: the news-image URL policy lacked the launcher
    host, so this KV branch silently failed at selection time and fell through."""
    plan = {"version": "1.5", "schedule_images": [_NTE_ARTICLE], "override": {},
            "nte_observed_background": {"video": _NTE_FEED_VIDEO, "sha256": "eb075979" + "0" * 56,
                                        "image": _NTE_FEED_KV, "image_sha256": _NTE_FEED_KV_SHA}}
    ctx = type("Context", (), {"now": 1794348000,
                               "fetcher": _Fetcher(available={_NTE_FEED_KV})})()
    assert asyncio.run(maintenance._milestone_additional_media(
        ctx, GAMES["nte"], plan, _NTE_FEED_VIDEO, {})) == _NTE_FEED_KV
    # The pair is re-verified at selection time: a KV the preflight cannot
    # verify (bytes, policy, or sha) falls back to the notice's article cover
    # and the card never carries an unverifiable gallery.
    ctx = type("Context", (), {"now": 1794348000,
                               "fetcher": _Fetcher(available={_NTE_ARTICLE})})()
    assert asyncio.run(maintenance._milestone_additional_media(
        ctx, GAMES["nte"], plan, _NTE_FEED_VIDEO, {})) == _NTE_ARTICLE


def test_news_image_policy_admits_the_nte_launcher_feed_host():
    """Guard the exact host the KV-pair branch depends on: without it the
    selection-time re-verification rejects the launcher's own static KV and
    the gallery silently degrades to the notice cover again."""
    source = (ROOT / "gamexpress" / "http.py").read_text(encoding="utf-8")
    idx = source.find("exact_hosts = (")
    assert idx != -1 and '"peebify.net"' in source[idx:idx + 600]


def test_wuwa_without_any_media_detection_still_posts_milestones_without_a_gallery():
    """No KV, no program art, no article cover -> the cards carry on without a gallery."""
    ww_start, ww_pre, ww_end = 1794427200, 1794276000, 1794452400
    notice = _wuwa_notice()
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        ctx = _wuwa_ctx(path, ww_pre - 3 * 86400, [])
        _run(ctx)                                                          # silent baseline
        ctx.state.save()
        ctx = _wuwa_ctx(path, ww_pre + 120, [notice])
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "ww-pre")])
        _run(ctx)
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        assert _gallery_urls(ctx.webhook.sends[0]) == []
        assert "Pre-Load Started" in _flat(ctx.webhook.sends[0])
        ctx.state.save()
        ctx = _wuwa_ctx(path, ww_start + 120, [notice])
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "ww-maint")])
        _run(ctx)
        assert len(ctx.webhook.sends) == 1 and _gallery_urls(ctx.webhook.sends[0]) == []
        ctx.state.save()
        done = ww_end - 300
        ctx = _wuwa_ctx(path, done + 240, [notice, _kuro_notice(done)])
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [SendResult(True, 200, "ww-live")])
        _run(ctx)
        assert len(ctx.webhook.sends) == 1 and _gallery_urls(ctx.webhook.sends[0]) == []
        assert "[WW - 3.8] Servers Live" in _flat(ctx.webhook.sends[0])
        assert _vstate(ctx, "wuwa", "3.8")["live"]["status"] == "posted"



def test_completion_notice_before_start_or_after_24h_is_ignored():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        _post_maintenance_card(path, binfo={})
        for ts in (GI_START - 3600, GI_START + 600, GI_START + 25 * 3600):
            ctx = _gi_ctx(path, now=max(ts, GI_START + 60) + 60)
            ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
            ctx.items["genshin"] = [Item("hoyolab", "genshin", f"c{ts}", "https://www.hoyolab.com/article/9",
                                         "Version 7.2 Update Maintenance Completed",
                                         "The Version 7.2 update maintenance has been completed.", ts)]
            ctx.fetcher = _Fetcher(maint=None)
            ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "never")])
            _run(ctx)
            assert ctx.webhook.sends == [] and "live" not in _vstate(ctx), ts


def test_official_notice_upgrades_an_observed_live_card_silently():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        _post_maintenance_card(path, binfo={})
        live_at = GI_START + 4 * 3600 + 40 * 60
        for now, answer in ((GI_START + 1800, IN_MAINT), (live_at, OPEN)):
            ctx = _gi_ctx(path, now=now)
            ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
            ctx.fetcher = _Fetcher(maint=answer)
            ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [SendResult(True, 200, "live-msg")])
            _run(ctx)
            ctx.state.save()
        assert _vstate(ctx)["live"]["provenance"] == "observed" and len(ctx.webhook.sends) == 1
        # HoYoLAB publishes the completion notice 7 minutes later, stating 10:38 -> silent PATCH only.
        official = GI_START + 4 * 3600 + 38 * 60
        ctx = _gi_ctx(path, now=live_at + 420)
        ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
        ctx.items["genshin"] = [Item("hoyolab", "genshin", "c7", "https://www.hoyolab.com/article/7",
                                     "Version 7.2 Update Maintenance Completed",
                                     "The Version 7.2 update maintenance was completed at 2026/11/04 10:38 (UTC+8).",
                                     live_at + 300)]
        ctx.fetcher = _Fetcher(maint=OPEN)
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
        _run(ctx)
        assert ctx.webhook.sends == [] and len(ctx.webhook.edits) == 1
        msg_id, edit = ctx.webhook.edits[0]
        assert msg_id == "live-msg" and f"<t:{official}:f>" in _flat(edit) and "Detected from" not in _flat(edit)
        live = _vstate(ctx)["live"]
        assert live["provenance"] == "official" and live["ts"] == official and live["timing_edit_count"] == 1
        assert ctx.fetcher.maint_reads == 0                     # an official answer needs no gateway read


# --------------------------------------------------------------------------------------- card
def test_servers_live_card_shape_and_preview_samples():
    card = maintenance_payload(GAMES["genshin"], "7.2", "live", start_ts=GI_END - 1080, media_url=GI_VIDEO)
    flat = _flat(card)
    assert "## [GI - 7.2] Servers Live" in flat and f"<t:{GI_END - 1080}:R>" in flat and "End Time" not in flat
    assert card["flags"] == 32768 and not validate_payload(card) and _gallery_urls(card) == [GI_VIDEO]
    observed = maintenance_payload(GAMES["wuwa"], "3.8", "live", start_ts=GI_END, observed=True)
    assert "Detected from the game's maintenance status" in _flat(observed)
    try:
        maintenance_payload(GAMES["genshin"], "7.2", "reopened", start_ts=GI_END)
    except ValueError:
        pass
    else:
        raise AssertionError("unknown kinds must be rejected")
    from gamexpress.__main__ import sample_payloads
    names = [name for _, name, _ in sample_payloads("maintenance", None)]
    for key in ("genshin", "starrail", "zzz", "wuwa", "hna", "ananta"):
        assert f"maintenance_{key}_live" in names, key
    live_sample = next(p for _, n, p in sample_payloads("maintenance", "genshin") if n == "maintenance_genshin_live")
    assert "Servers Live" in _flat(live_sample) and not validate_payload(live_sample)


def test_repost_target_accepts_the_live_kind():
    assert maintenance._repost_matches("genshin:7.2:live", "genshin", "7.2", "live")
    assert not maintenance._repost_matches("genshin:7.2:preload", "genshin", "7.2", "live")
    assert maintenance.MILESTONE_KINDS == ("preload", "maintenance", "live")


def test_feature4_video_preflight_rejects_images_and_nonvideo_assets():
    from gamexpress.http import Fetcher

    async def run():
        fetcher = Fetcher(session=None)
        root = "https://fastcdn.hoyoverse.com/test/"
        contents = {
            root + "good.mp4?token=keep": (b"\x00\x00\x00\x18ftypisom" + b"0" * 16, "video/mp4"),
            root + "good.webm": (b"\x1aE\xdf\xa3" + b"0" * 16, "application/octet-stream"),
            root + "image.mp4": (b"\x89PNG\r\n\x1a\n" + b"0" * 16, "image/png"),
            root + "avif.mp4": (b"\x00\x00\x00\x18ftypavif" + b"0" * 16, "application/octet-stream"),
            root + "wrong-extension.webm": (b"\x00\x00\x00\x18ftypisom" + b"0" * 16, "video/mp4"),
            root + "wrong-mime.mp4": (b"\x00\x00\x00\x18ftypisom" + b"0" * 16, "video/webm"),
            root + "missing.mp4": None,
        }
        reads = []
        async def prefix(url, **kwargs):
            reads.append(url)
            return contents.get(url)
        fetcher._news_media_prefix = prefix
        cache = {}
        assert await maintenance._verify_launch_video(fetcher, root + "good.mp4?token=keep", 1, cache=cache)
        assert await maintenance._verify_launch_video(fetcher, root + "good.mp4?token=keep", 1, cache=cache)
        assert reads.count(root + "good.mp4?token=keep") == 1
        assert await maintenance._verify_launch_video(fetcher, root + "good.webm", 1, cache=cache)
        for name in ("image.mp4", "avif.mp4", "wrong-extension.webm", "wrong-mime.mp4", "missing.mp4", "poster.jpg"):
            assert not await maintenance._verify_launch_video(fetcher, root + name, 1, cache=cache), name
        assert root + "poster.jpg" not in reads
        assert not await maintenance._verify_launch_video(fetcher, "https://youtube.com/watch?v=example", 1, cache=cache)
    asyncio.run(run())


def test_feature4_posted_video_that_becomes_an_image_falls_back_without_reposting():
    from gamexpress.http import Fetcher

    with tempfile.TemporaryDirectory() as tmp:
        ctx = _gi_ctx(Path(tmp) / "state.json", now=GI_PRE - 60)
        video = GI_VIDEO
        art = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/launch_7_2.webp"
        bodies = {video: (b"\x00\x00\x00\x18ftypisom" + b"0" * 16, "video/mp4"),
                  art: (b"RIFF" + b"0" * 4 + b"WEBP" + b"0" * 16, "image/webp")}
        ctx.fetcher = Fetcher(session=None)
        async def prefix(url, **kwargs):
            return bodies.get(url)
        ctx.fetcher._news_media_prefix = prefix
        binfo = {"gopR6Cufr3": [{"id": "launch-72", "video": video, "background": art,
                                 "links": ["https://hoyo.link/v7.2"]}]}
        _run(ctx, binfo)
        assert not ctx.webhook.sent
        ctx.now = GI_PRE + 60
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "preload-72")])
        _run(ctx, binfo)
        entry = _vstate(ctx)["preload"]
        assert entry["media_tier"] == 1 and entry["media_url"] == video
        bodies[video] = (b"\x89PNG\r\n\x1a\n" + b"0" * 16, "image/png")
        ctx.now += 60
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
        _run(ctx, binfo)
        assert not ctx.webhook.sends and len(ctx.webhook.edits) == 1
        assert ctx.webhook.edits[0][0] == "preload-72"
        assert _gallery_urls(ctx.webhook.edits[0][1]) == [art]
        assert entry["media_tier"] == 2 and entry["media_url"] == art


def test_feature4_video_version_isolation_across_synthetic_successive_releases():
    from dataclasses import replace

    from gamexpress.http import Fetcher

    async def run():
        # Simulated sequence, not a claim about any publisher's release history.
        for key in ("genshin", "starrail", "zzz", "wuwa", "hna", "ananta", "nte", "endfield"):
            game = GAMES[key]
            if key == "hna":
                game = replace(game, launcher={"type": "hoyoplay", "game_id": "synthetic"})
            versions = ("name:First", "name:Second", "name:Latest") if key == "endfield" else ("1.0", "1.1", "1.2")
            state = {}
            fetcher = Fetcher(session=None)
            base = "https://fastcdn.hoyoverse.com/test/"
            async def prefix(url, **kwargs):
                if url.endswith(".jpg"):
                    return (b"\xff\xd8\xff" + b"0" * 16, "image/jpeg")
                if url.endswith(".mp4"):
                    return (b"\x00\x00\x00\x18ftypisom" + b"0" * 16, "video/mp4")
                return None
            fetcher._news_media_prefix = prefix
            ctx = type("Context", (), {"fetcher": fetcher, "now": 1800000000, "versions": {}})()
            for n, version in enumerate(versions):
                start = 1800000000 + n * 42 * 86400
                ctx.now = start
                ctx.versions[key] = {"pre": version}
                old = base + f"clip-{n - 1}.mp4"
                video = base + f"clip-{n}.mp4"
                art = base + f"art-{n}.jpg"
                plan = {"preinstall_ts": start, "maint_start_ts": start + 86400,
                        "schedule_images": [art], "override": {}}
                vstate = state.setdefault(version, {})
                binfo = {}
                kmedia = None
                if game.launcher.get("type") == "hoyoplay":
                    gid = game.launcher["game_id"]
                    # Wrong version has an explicit link, even if listed first.
                    binfo[gid] = [{"id": "old", "video": old, "links": [f"https://hoyo.link/v{versions[max(0, n - 1)]}"]},
                                  {"id": f"current-{n}", "video": video, "links": [f"https://hoyo.link/v{version}"]}]
                    if n == 0:
                        binfo[gid] = binfo[gid][1:]
                elif game.launcher.get("type") == "kuro":
                    ctx.versions[key]["pre_media"] = {"version": version, "video": video}
                else:
                    # No verified automatic launcher source: only an explicit reviewed override.
                    plan["override"]["launch_video"] = video
                tier, selected = await maintenance.resolve_launch_media(ctx, game, version, plan, vstate,
                                    basic_info=binfo, program_pins={}, kuro_media=kmedia, versions_state=state)
                assert (tier, selected) == (1, video), (key, version, tier, selected)
                assert vstate["launch_media"]["version"] == version
                for kind in ("preload", "maintenance", "live"):
                    card = maintenance_payload(game, version, kind, start_ts=start, media_url=selected)
                    assert not validate_payload(card) and _gallery_urls(card) == [video]
                assert all((state[v].get("launch_media") or {}).get("video") == base + f"clip-{j}.mp4"
                           for j, v in enumerate(versions[:n + 1]))
    asyncio.run(run())


GRYPHLINE_BASE = "https://gl-utils-public.hg-cdn.com/hg-utils/prod/example/"


def test_archived_launcher_shapes_and_no_inferred_version():
    response = {"data_version": "", "main_bg_image": {
        "url": GRYPHLINE_BASE + "image.webp", "md5": "image-only-hash", "video_url": GRYPHLINE_BASE + "clip.mp4?key=opaque"}}
    assert launcher_mod.parse_gryphline_main_background(response) == {"image": GRYPHLINE_BASE + "image.webp", "video": GRYPHLINE_BASE + "clip.mp4?key=opaque"}
    response["main_bg_image"]["video_url"] = ""
    assert launcher_mod.parse_gryphline_main_background(response) == {"image": GRYPHLINE_BASE + "image.webp", "video": ""}


def test_rejects_malformed_and_untrusted_media_instead_of_silently_accepting_partial():
    for value in (None, {}, {"main_bg_image": []}, {"main_bg_image": {"url": "", "video_url": None}}):
        assert launcher_mod.parse_gryphline_main_background(value) is None
    for url in ("http://gl-utils-public.hg-cdn.com/clip.mp4",
                "https://gl-utils-public.hg-cdn.com.evil.invalid/clip.mp4",
                "https://user@gl-utils-public.hg-cdn.com/clip.mp4",
                "https://gl-utils-public.hg-cdn.com:444/clip.mp4",
                GRYPHLINE_BASE + "clip.mp4#fragment", GRYPHLINE_BASE + "image.webp", GRYPHLINE_BASE + "clip.mp4\n",
                "https://gl-utils-public.hg-cdn.com\\@evil.invalid/clip.mp4"):
        assert launcher_mod.parse_gryphline_main_background({"main_bg_image": {"url": GRYPHLINE_BASE + "image.webp", "video_url": url}}) is None
    assert launcher_mod.parse_gryphline_main_background({"main_bg_image": {"url": GRYPHLINE_BASE + "clip.mp4", "video_url": ""}}) is None


def test_user_identified_zzz_launch_and_later_phase_assets_are_not_interchanged():
    """Historical URLs are user-labelled observations; clocks here are synthetic test anchors."""
    from datetime import datetime, timezone

    def utc(s):
        return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp())

    prefix = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/"
    fixtures = (
        ("3.1", "2026-07-29T00:00:00",
         prefix + "07/27/ac4360ca5c3247dd5630ecb5a261d9ca_2272221460347633592.webm",
         prefix + "07/27/b6a0494d0222066c1b962eccf92d7412_8501420629551084544.webp",
         prefix + "08/17/f1ca2e4158a18b4a770bb956a07f8ea8_823680119809509683.webm",
         prefix + "08/17/467d79a09078b7e5a96a46c092f3d972_6212424333152206963.webp"),
        ("3.2", "2026-09-09T00:00:00",
         prefix + "09/07/4cce94f51e9c284d57aca5b1e8eb4402_2004184150440516738.webm",
         prefix + "09/07/282df38cbd3d35b01b273d7d153d9400_6449815538685864374.webp",
         prefix + "09/28/b0a00690fb2c2a6b8d475a281bfd676d_1399158587140561816.webm",
         prefix + "09/28/24c9eb12f1bc0e6a6a2432f7ca87645d_5625297695429328414.webp"),
        ("3.3", "2026-10-21T00:00:00",
         prefix + "10/19/d9666bfb6df441d244dc24dfdfac5a58_8954332136235293402.webm",
         prefix + "10/19/7fed3cc9957dc9d9ee124489ca986432_2474341198014569023.webp",
         prefix + "11/09/e4949966c2e5037c4faf887cb29abb15_626007086342027565.webm",
         prefix + "11/09/ec930c54619b8284230739491e6fdc0a_8103163892211065846.webp"),
    )

    async def run():
        for version, date, first_video, first_image, later_video, later_image in fixtures:
            start = utc(date)
            game = GAMES["zzz"]
            gid = game.launcher["game_id"]
            # The deliberately version-tagged links test selection, not a claim the real feed
            # included such a link, or that both videos existed in it at the same time.
            entries = [{"id": "later", "video": later_video, "background": later_image,
                        "links": [f"https://hoyo.link/v{version}"]},
                       {"id": "first", "video": first_video, "background": first_image,
                        "links": [f"https://hoyo.link/v{version}"]}]
            plan = {"preinstall_ts": start - 86400, "maint_start_ts": start, "override": {}}
            state = {}
            ctx = type("Context", (), {"fetcher": _Fetcher(available={first_video, first_image, later_video, later_image}),
                                        "now": start, "versions": {"zzz": {"pre": version}}})()
            tier, url = await maintenance.resolve_launch_media(ctx, game, version, plan, state,
                basic_info={gid: entries}, program_pins={}, versions_state={version: state})
            assert (tier, url) == (1, first_video)
            assert state["launch_media"]["artwork"] == first_image
            for kind in ("preload", "maintenance"):
                assert _gallery_urls(maintenance_payload(game, version, kind, start_ts=start, media_url=url)) == [first_video]
            # Unavailable video falls back to this version's first KV, not the later KV.
            ctx.fetcher = _Fetcher(available={first_image, later_image})
            state = {}
            tier, url = await maintenance.resolve_launch_media(ctx, game, version, plan, state,
                basic_info={gid: entries}, program_pins={}, versions_state={version: state})
            assert (tier, url) == (2, first_image)
            # A mid-patch image or video alone must not silently replace the launch asset.
            ctx.fetcher = _Fetcher(available={later_video, later_image})
            state = {}
            tier, url = await maintenance.resolve_launch_media(ctx, game, version, plan, state,
                basic_info={gid: entries[:1]}, program_pins={}, versions_state={version: state})
            assert (tier, url) == (5, None)

    asyncio.run(run())


def test_user_identified_endfield_clip_works_as_reviewed_override_not_automatic_binding():
    from gamexpress.http import Fetcher

    video = ("https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/"
             "YDUTE5gscDZ229CW/1a/ac/1aaccbf685888149b299a1a854d68546.mp4")

    async def run():
        fetcher = Fetcher(session=None)
        async def prefix(url, **kwargs):
            assert url == video
            return b"\x00\x00\x00\x18ftypisom" + bytes(20), "video/mp4"
        fetcher._news_media_prefix = prefix
        ctx = type("Context", (), {"fetcher": fetcher, "now": GI_PRE, "versions": {"endfield": {}}})()
        game = GAMES["endfield"]
        plan = {"override": {"launch_video": video}}
        state = {}
        tier, url = await maintenance.resolve_launch_media(ctx, game, "name:Example", plan, state,
            basic_info={}, program_pins={}, versions_state={"name:Example": state})
        assert (tier, url) == (1, video) and state["launch_media"]["version"] == "name:Example"
        # Identifying the clip visually does not make an unversioned parsed response selectable.
        empty_tier, empty_url = await maintenance.resolve_launch_media(ctx, game, "name:Other", {"override": {}}, {},
            basic_info={}, program_pins={}, versions_state={})
        assert (empty_tier, empty_url) == (5, None)
    asyncio.run(run())


PHASE2_VIDEO = "https://fastcdn.hoyoverse.com/static-resource-v2/fixture/phase2.webm"


def _phase2_ctx(path, now, observed_at, *, first=True):
    ctx = make_ctx(path, now=now, MAINTENANCE_ENABLED="1", ONLY="maintenance", MAINTENANCE_GAMES="zzz",
                   DISCORD_WEBHOOK_MAINTENANCE_ZZZ=HOOK, PING_MAINTENANCE=PING)
    ctx.games = [GAMES["zzz"]]
    ctx.state.schedule_records("zzz")["7.2"] = {
        "status": "posted", "data": {"version": "7.2", "preinstall_ts": GI_PRE,
                                       "maint_start_ts": GI_START, "maint_end_ts": GI_END},
        "prov": {"preinstall_ts": [50, 1], "maint_start_ts": [50, 1], "maint_end_ts": [50, 1]}}
    ctx.versions["zzz"] = {"live": "7.1", "pre": "7.2", "live_tag": "7.1.0"}
    ctx.items["zzz"] = []
    data = {"reviewed": True, "video": PHASE2_VIDEO, "observed_at": observed_at}
    override = {"phase2_media": data}
    if first:
        override["launch_video"] = GI_VIDEO
    ctx.overrides = {"zzz": {"7.2": override}}
    ctx.fetcher = _Fetcher(available={GI_VIDEO, PHASE2_VIDEO})
    return ctx


def test_reviewed_phase2_in_initial_card_survives_edits_and_replay():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        seed = _phase2_ctx(path, GI_PRE - 3600, GI_PRE - 100)
        _run(seed)
        seed.state.save()
        ctx = _phase2_ctx(path, GI_PRE + 60, GI_PRE - 100)
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "pre-msg")])
        _run(ctx)
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        assert _gallery_urls(ctx.webhook.sends[0]) == [GI_VIDEO, PHASE2_VIDEO]
        assert _vstate(ctx, "zzz", "7.2")["phase2"]["status"] == "included"
        assert _vstate(ctx, "zzz", "7.2")["preload"]["additional_media_url"] == PHASE2_VIDEO
        ctx.state.save()
        replay = _phase2_ctx(path, GI_PRE + 120, GI_PRE - 100)
        replay.webhook = ScriptedWebhook([])
        _run(replay)
        assert not replay.webhook.sends and not replay.webhook.edits
        # A future maintenance card carries both too, without a separate phase-two post.
        maint = _phase2_ctx(path, GI_START + 60, GI_PRE - 100)
        maint.versions["zzz"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
        maint.webhook = ScriptedWebhook([], [SendResult(True, 200, "maint-msg")])
        _run(maint)
        assert len(maint.webhook.sends) == 1
        assert _gallery_urls(maint.webhook.sends[0]) == [GI_VIDEO, PHASE2_VIDEO]
        maint.webhook = ScriptedWebhook([SendResult(True, 200)])
        asyncio.run(maintenance._correct_maintenance_end(maint, GAMES["zzz"], "7.2", {},
                    _vstate(maint, "zzz", "7.2"), HOOK, maint.settings.ping("maintenance", "zzz"), GI_START + 1800,
                    ephemeral=True))
        assert len(maint.webhook.edits) == 1
        assert _gallery_urls(maint.webhook.edits[0][1]) == [GI_VIDEO, PHASE2_VIDEO]


def test_reviewed_phase2_later_is_silent_idempotent_and_ambiguous_is_held():
    for result in (SendResult(True, 200, "phase-msg"), SendResult(False, 0, ambiguous=True)):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            observed = GI_PRE + 8 * 3600
            seed = _phase2_ctx(path, GI_PRE - 3600, observed)
            _run(seed)
            seed.state.save()
            first = _phase2_ctx(path, GI_PRE + 60, observed)
            first.webhook = ScriptedWebhook([], [SendResult(True, 200, "pre-msg")])
            _run(first)
            assert _gallery_urls(first.webhook.sends[0]) == [GI_VIDEO]
            first.state.save()
            later = _phase2_ctx(path, observed + 60, observed)
            later.webhook = ScriptedWebhook([], [result])
            _run(later)
            assert not later.errors and len(later.webhook.sends) == 1
            payload = later.webhook.sends[0]
            assert "Phase 2 Dynamic Background" in _flat(payload)
            assert payload["allowed_mentions"] == {"parse": []}
            assert _gallery_urls(payload) == [PHASE2_VIDEO] and not validate_payload(payload)
            assert later.webhook.stop_flags == [True]
            assert _vstate(later, "zzz", "7.2")["phase2"]["status"] == ("posted" if result.ok else "ambiguous")
            later.state.save()
            replay = _phase2_ctx(path, observed + 120, observed)
            replay.webhook = ScriptedWebhook([])
            _run(replay)
            assert not replay.webhook.sends


def test_phase2_in_ambiguous_initial_send_is_held_on_replay():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        observed = GI_PRE - 100
        seed = _phase2_ctx(path, GI_PRE - 3600, observed)
        _run(seed)
        seed.state.save()
        first = _phase2_ctx(path, GI_PRE + 60, observed)
        first.webhook = ScriptedWebhook([], [SendResult(False, 0, ambiguous=True)])
        _run(first)
        assert _gallery_urls(first.webhook.sends[0]) == [GI_VIDEO, PHASE2_VIDEO]
        assert _vstate(first, "zzz", "7.2")["preload"]["status"] == "ambiguous"
        assert _vstate(first, "zzz", "7.2")["phase2"]["status"] == "ambiguous"
        first.state.save()
        retry = _phase2_ctx(path, GI_PRE + 120, observed)
        retry.webhook = ScriptedWebhook([])
        _run(retry)
        assert not retry.webhook.sends


def test_phase2_temporarily_unavailable_during_preload_posts_separately_once_verified():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        observed = GI_PRE - 100
        seed = _phase2_ctx(path, GI_PRE - 3600, observed)
        _run(seed)
        seed.state.save()
        first = _phase2_ctx(path, GI_PRE + 60, observed)
        first.fetcher = _Fetcher(available={GI_VIDEO})
        first.webhook = ScriptedWebhook([], [SendResult(True, 200, "pre-msg")])
        _run(first)
        assert _gallery_urls(first.webhook.sends[0]) == [GI_VIDEO] and "phase2" not in _vstate(first, "zzz", "7.2")
        first.state.save()
        retry = _phase2_ctx(path, GI_PRE + 120, observed)
        retry.webhook = ScriptedWebhook([], [SendResult(True, 200, "phase-msg")])
        _run(retry)
        assert len(retry.webhook.sends) == 1 and _gallery_urls(retry.webhook.sends[0]) == [PHASE2_VIDEO]
        assert retry.webhook.sends[0]["allowed_mentions"] == {"parse": []}


def test_phase2_http_5xx_stops_and_persists_hold():
    from gamexpress.discord import WebhookClient

    class Response:
        status = 502
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
        async def text(self):
            return "gateway failure"

    class Session:
        def __init__(self):
            self.calls = 0
        def request(self, method, url, **kwargs):
            self.calls += 1
            assert method == "POST" and "wait=true" in url
            return Response()

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        observed = GI_PRE + 8 * 3600
        seed = _phase2_ctx(path, GI_PRE - 3600, observed)
        _run(seed)
        seed.state.save()
        first = _phase2_ctx(path, GI_PRE + 60, observed)
        first.webhook = ScriptedWebhook([], [SendResult(True, 200, "pre-msg")])
        _run(first)
        first.state.save()
        ctx = _phase2_ctx(path, observed + 60, observed)
        session = Session()
        ctx.webhook = WebhookClient(session, dry_run=False)
        _run(ctx)
        assert session.calls == 1 and _vstate(ctx, "zzz", "7.2")["phase2"]["status"] == "ambiguous"
        ctx.state.save()
        retry = _phase2_ctx(path, observed + 120, observed)
        retry.webhook = WebhookClient(session, dry_run=False)
        _run(retry)
        assert session.calls == 1 and _vstate(retry, "zzz", "7.2")["phase2"]["status"] == "ambiguous"


def test_later_phase2_never_duplicates_either_milestone_media():
    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            for key in ("zzz", "genshin", "starrail", "wuwa", "nte", "endfield"):
                ctx = _gi_ctx(Path(tmp) / f"{key}.json", now=GI_PRE + 60)
                ctx.fetcher = _Fetcher(available={PHASE2_VIDEO})
                ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "phase-msg")])
                plan = {"override": {"phase2_media": {"reviewed": True, "video": PHASE2_VIDEO,
                                                     "observed_at": GI_PRE}}}
                for status in ("posted", "ambiguous"):
                    for field in ("media_url", "additional_media_url"):
                        record = {"preload": {"status": "posted", "posted_at": GI_PRE - 1,
                                              "media_url": GI_VIDEO},
                                  "maintenance": {"status": status, field: PHASE2_VIDEO}}
                        await maintenance._send_reviewed_phase2(ctx, GAMES[key], "1.0", plan, record, HOOK,
                            seeded_at=GI_PRE - 100, ephemeral=True, verified_cache={})
                        assert not ctx.webhook.sends and "phase2" not in record
                # An unrelated earlier image must not prevent the distinct later clip.
                record = {"preload": {"status": "posted", "posted_at": GI_PRE - 1, "media_url": GI_VIDEO},
                          "maintenance": {"status": "posted", "media_url": GI_VIDEO}}
                await maintenance._send_reviewed_phase2(ctx, GAMES[key], "1.0", plan, record, HOOK,
                    seeded_at=GI_PRE - 100, ephemeral=True, verified_cache={})
                assert len(ctx.webhook.sends) == 1 and _gallery_urls(ctx.webhook.sends[0]) == [PHASE2_VIDEO]
                assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
                assert record["phase2"]["status"] == "posted"
    asyncio.run(run())


def test_phase2_fail_retry_and_peer_merge_are_safe_across_games():
    from gamexpress.state import State

    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for key in ("zzz", "genshin", "starrail", "wuwa", "nte", "endfield", "silverpalace", "hna", "ananta"):
                ctx = _gi_ctx(root / f"{key}.json", now=GI_PRE + 60)
                ctx.fetcher = _Fetcher(available={PHASE2_VIDEO})
                ctx.webhook = ScriptedWebhook([], [SendResult(False, 400), SendResult(True, 200, f"{key}-id")])
                plan = {"override": {"phase2_media": {"reviewed": True, "video": PHASE2_VIDEO, "observed_at": GI_PRE}}}
                record = {"preload": {"status": "posted", "posted_at": GI_PRE - 1, "media_url": GI_VIDEO}}
                await maintenance._send_reviewed_phase2(ctx, GAMES[key], "1.0", plan, record, HOOK,
                    seeded_at=GI_PRE - 100, ephemeral=True, verified_cache={})
                assert "phase2" not in record and len(ctx.webhook.sends) == 1
                await maintenance._send_reviewed_phase2(ctx, GAMES[key], "1.0", plan, record, HOOK,
                    seeded_at=GI_PRE - 100, ephemeral=True, verified_cache={})
                assert record["phase2"]["status"] == "posted" and len(ctx.webhook.sends) == 2
                assert all(p["allowed_mentions"] == {"parse": []} for p in ctx.webhook.sends)
                peer = {"maintenance": {key: {"route": "route-a", "versions": {"1.0": record}}}}
                standby = State.load(root / f"standby-{key}.json")
                standby.maintenance_record(key)["route"] = "route-a"
                assert standby.merge_peer(peer, include_maintenance=True) >= 1
                merged = standby.maintenance_record(key)["versions"]["1.0"]
                assert merged["phase2"] == record["phase2"]
                await maintenance._send_reviewed_phase2(ctx, GAMES[key], "1.0", plan, merged, HOOK,
                    seeded_at=GI_PRE - 100, ephemeral=True, verified_cache={})
                assert len(ctx.webhook.sends) == 2
                other = State.load(root / f"other-{key}.json")
                other.maintenance_record(key)["route"] = "different"
                other.merge_peer(peer, include_maintenance=True)
                assert "1.0" not in other.maintenance_record(key)["versions"]

    asyncio.run(run())


def test_reviewed_phase2_guards_prevent_unreviewed_and_stale_sends():
    for data in ({"video": PHASE2_VIDEO, "observed_at": GI_PRE},
                 {"reviewed": True, "video": "https://peebify.net/test.mp4", "observed_at": GI_PRE},
                 {"reviewed": True, "video": "https://user@fastcdn.hoyoverse.com/test.webm", "observed_at": GI_PRE},
                 {"reviewed": True, "video": PHASE2_VIDEO, "observed_at": GI_PRE + 1},
                 {"reviewed": True, "video": "http://fastcdn.hoyoverse.com/test.webm", "observed_at": GI_PRE},
                 {"reviewed": True, "video": PHASE2_VIDEO, "observed_at": True},
                 {"reviewed": True, "video": PHASE2_VIDEO, "observed_at": -1},
                 {"reviewed": True, "video": "https://fastcdn.hoyoverse.com/" + "a" * 1100 + ".webm", "observed_at": GI_PRE}):
        assert maintenance._reviewed_phase2({"override": {"phase2_media": data}}, GI_PRE) is None
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        # A new installation at a historical point must not backfill phase two.
        ctx = _phase2_ctx(path, GI_START + 86400, GI_PRE)
        ctx.webhook = ScriptedWebhook([])
        _run(ctx)
        assert not ctx.webhook.sends
        ctx.state.save()
        replay = _phase2_ctx(path, GI_START + 86460, GI_PRE)
        replay.webhook = ScriptedWebhook([])
        _run(replay)
        assert not replay.webhook.sends


def test_maintenance_card_supports_two_distinct_separate_galleries():
    phase2 = "https://fastcdn.hoyoverse.com/static-resource-v2/fixture-phase2.webm"
    for kind in ("preload", "maintenance", "live"):
        card = maintenance_payload(GAMES["genshin"], "7.2", kind, start_ts=GI_PRE,
                                   media_url=GI_VIDEO, additional_media_url=phase2)
        galleries = [c for c in card["components"][0]["components"] if c["type"] == 12]
        assert not validate_payload(card)
        assert len(galleries) == 2 and all(len(g["items"]) == 1 for g in galleries)
        assert _gallery_urls(card) == [GI_VIDEO, phase2]
    for primary, secondary, expected in (
        (GI_VIDEO, GI_VIDEO, [GI_VIDEO]),
        (GI_VIDEO, "javascript:alert(1)", [GI_VIDEO]),
        (None, phase2, []),
        ("javascript:alert(1)", phase2, []),
    ):
        card = maintenance_payload(GAMES["genshin"], "7.2", "preload", start_ts=GI_PRE,
                                   media_url=primary, additional_media_url=secondary)
        assert not validate_payload(card) and _gallery_urls(card) == expected


def test_kuro_dated_background_ambiguous_or_mixed_dates_never_bind_or_lock():
    day = 1794312000  # synthetic launch plan around 2026-11-10 12:00 UTC
    video = "https://hw-pcdownload-qcloud.aki-game.net/launcher/game/50019/G153/steam/assets/background/20261110/a.mp4"
    art = "https://hw-pcdownload-qcloud.aki-game.net/launcher/game/50019/G153/steam/assets/background/20261110/a.webp"
    bg = {"video": video, "artwork": art, "video_meta": {"asset_date": "2026-11-10"},
          "artwork_meta": {"asset_date": "2026-11-10"}}
    plan = {"preinstall_ts": day, "maint_start_ts": day + 86400, "schedule_images": [], "override": {}}
    info = {"live": "3.7", "pre": "3.8"}
    record = {"kuro_background": {"locator": "existing", "owner": "3.7"}}
    import copy
    initial = copy.deepcopy(record)
    unique, changed = maintenance._attribute_kuro_background(record, bg, info, {"3.8": plan}, day)
    assert unique["version"] == "3.8" and not changed and record == initial
    bad = [
        (bg, {"3.7": plan, "3.8": plan}),  # simultaneous eligible windows are ambiguous
        ({**bg, "artwork": "https://hw-pcdownload-qcloud.aki-game.net/launcher/undated.webp",
          "artwork_meta": {}}, {"3.8": plan}),  # one asset is not evidence for the other
        ({**bg, "artwork_meta": {"asset_date": "bad-date"}}, {"3.8": plan}),
        ({**bg, "video_meta": {"asset_date": "bad-date"},
          "artwork_meta": {"asset_date": "bad-date"}}, {"3.8": plan}),
        ({**bg, "artwork_meta": {"asset_date": "2026-11-09"}}, {"3.8": plan}),
    ]
    for source, plans in bad:
        tagged, changed = maintenance._attribute_kuro_background(record, source, info, plans, day)
        assert tagged["version"] == "" and not changed and record == initial
        ctx = type("Context", (), {"now": day, "versions": {"wuwa": info},
                                   "fetcher": _Fetcher(available=[video, art])})()
        state = {}
        result = asyncio.run(maintenance.resolve_launch_media(
            ctx, GAMES["wuwa"], "3.8", plan, state, basic_info={}, program_pins={}, kuro_media=tagged))
        assert result == (4, None) and not state["launch_media"].get("video")


def test_feature4_unreachable_program_pin_falls_through_to_official_program_lookup():
    from gamexpress import runner

    bad = "https://pbs.twimg.com/media/unreachable.jpg?name=orig"
    good = "https://pbs.twimg.com/media/working.jpg?name=orig"
    fetcher = _Fetcher(available=[good])
    ctx = type("Context", (), {"fetcher": fetcher, "now": GI_PRE, "versions": {"zzz": {}}})()
    plan = {"override": {}, "schedule_images": []}
    pins = {"zzz": {"3.4": {"image": bad}}}
    lookup = AsyncMock(return_value={"images": [bad, good]})
    with patch.object(runner, "find_program", new=lookup):
        selected = asyncio.run(maintenance.resolve_launch_media(
            ctx, GAMES["zzz"], "3.4", plan, {}, basic_info={}, program_pins=pins))
    assert selected == (4, good)
    lookup.assert_awaited_once_with(ctx, GAMES["zzz"], "3.4")

    # Preferred valid pin still wins without extra lookup; a failed lookup omits media.
    ctx.fetcher.available = {bad, good}
    lookup.reset_mock()
    with patch.object(runner, "find_program", new=lookup):
        selected = asyncio.run(maintenance.resolve_launch_media(
            ctx, GAMES["zzz"], "3.4", plan, {}, basic_info={}, program_pins=pins))
    assert selected == (4, bad)
    lookup.assert_not_awaited()
    ctx.fetcher.available = set()
    with patch.object(runner, "find_program", new=lookup):
        selected = asyncio.run(maintenance.resolve_launch_media(
            ctx, GAMES["zzz"], "3.4", plan, {}, basic_info={}, program_pins=pins))
    assert selected == (5, None)

    # Do not widen the existing guard for a versionless Endfield identity.
    lookup.reset_mock()
    ctx.versions["endfield"] = {}
    with patch.object(runner, "find_program", new=lookup):
        selected = asyncio.run(maintenance.resolve_launch_media(
            ctx, GAMES["endfield"], "name:Example", plan, {}, basic_info={},
            program_pins={"endfield": {"name:Example": {"image": bad}}}))
    assert selected == (5, None)
    lookup.assert_not_awaited()


def test_zzz_34_sample_fallback_stale_background_and_silent_art_upgrade():
    # User-observed Special Program image and production timing; background URLs
    # are synthetic and intentionally not evidence of actual launcher contents.
    program = "https://pbs.twimg.com/media/HXNyhjFWEAA7df8.jpg?name=orig"
    old = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/09/old-phase.webp"
    new = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/30/new-launch.webp"
    pre, start = 1796011200, 1796162400
    with tempfile.TemporaryDirectory() as directory:
        ctx = make_ctx(Path(directory) / "state.json", now=pre - 60,
                       MAINTENANCE_ENABLED="1", ONLY="maintenance", MAINTENANCE_GAMES="zzz",
                       DISCORD_WEBHOOK_MAINTENANCE_ZZZ=HOOK, PING_MAINTENANCE=PING)
        ctx.state.schedule_records("zzz")["3.4"] = {
            "status": "posted",
            "data": {"version": "3.4", "preinstall_ts": pre, "maint_start_ts": start, "images": [program]},
            "prov": {"preinstall_ts": [50, 1], "maint_start_ts": [50, 1], "images": [50, 1]},
        }
        ctx.versions["zzz"] = {"live": "3.3", "pre": "3.4"}
        ctx.items["zzz"] = []
        ctx.fetcher = _Fetcher(available=[program, old, new])
        old_info = {"U5hbdsT9W7": [{"id": "old", "background": old, "video": "", "links": []}]}
        _run(ctx, old_info)  # seed, no delivery
        ctx.now = pre + 39
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "preload")])
        _run(ctx, old_info)
        entry = _vstate(ctx, "zzz", "3.4")["preload"]
        assert len(ctx.webhook.sends) == 1 and _gallery_urls(ctx.webhook.sends[0]) == [program]
        assert entry["media_tier"] == 4 and entry["media_url"] == program

        # A verified, version-labelled launch image becomes available inside the
        # post-delivery window: edit the same message silently, preserving its mention.
        ctx.now += 600
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
        new_info = {"U5hbdsT9W7": [{"id": "new", "background": new, "video": "",
                                     "links": ["https://hoyo.link/v3.4"]}]}
        _run(ctx, new_info)
        assert not ctx.webhook.sends and len(ctx.webhook.edits) == 1
        assert ctx.webhook.edits[0][0] == "preload"
        assert _gallery_urls(ctx.webhook.edits[0][1]) == [new]
        assert ctx.webhook.edits[0][1]["allowed_mentions"] == {"parse": [], "roles": [PING]}
        assert entry["media_tier"] == 2 and entry["media_url"] == new


def test_media_window_24_hours_is_independent_of_timing_window_and_keeps_posted_metadata():
    program = "https://pbs.twimg.com/media/window-test.jpg?name=orig"
    video = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/window-test.mp4"
    binfo = {"gopR6Cufr3": [{"id": "launch-72", "video": video, "background": "",
                             "links": ["https://hoyo.link/v7.2"]}]}
    assert maintenance.ACTIVE_WINDOW_S == 12 * 3600
    assert maintenance.LATE_MEDIA_EDIT_WINDOW_S == 24 * 3600
    # Every case is a separately posted card with a fixed posted_at; +24h is inclusive.
    for offset in (6 * 3600 + 1, 12 * 3600 + 1, 24 * 3600, 24 * 3600 + 1):
        with tempfile.TemporaryDirectory() as directory:
            ctx = _gi_ctx(Path(directory) / "state.json", GI_PRE + offset)
            ctx.fetcher = _Fetcher(available=[program, video])
            rec = ctx.state.maintenance_record("genshin")
            rec["seeded_at"] = GI_PRE - 3600
            # The posted observed time intentionally differs from the new official time.
            entry = {"status": "posted", "ts": GI_PRE - 300, "posted_at": GI_PRE,
                     "message_id": "preload", "provenance": "observed", "media_tier": 4,
                     "media_url": program, "edit_attempts": 0, "edit_count": 0}
            rec["versions"] = {"7.2": {"preload": entry}}
            ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
            with patch.object(launcher_mod, "hoyoplay_basic_info", new=AsyncMock(return_value=binfo)) as basic:
                asyncio.run(maintenance.run(ctx))
            assert not ctx.webhook.sends
            if offset <= maintenance.LATE_MEDIA_EDIT_WINDOW_S:
                assert len(ctx.webhook.edits) == 1 and basic.await_count == 1
                payload = ctx.webhook.edits[0][1]
                assert _gallery_urls(payload) == [video]
                assert payload["allowed_mentions"] == {"parse": [], "roles": [PING]}
                if offset > maintenance.ACTIVE_WINDOW_S:
                    assert entry["ts"] == GI_PRE - 300 and entry["provenance"] == "observed"
                    assert "Observed available" not in _flat(payload)
                    assert f"<t:{GI_PRE - 300}:f>" in _flat(payload)
                    assert entry["edit_count"] == 1 and not entry.get("timing_edit_count")
            else:
                assert not ctx.webhook.edits and basic.await_count == 1
                # Past the late-media window no media edit runs, but the launcher
                # feed observation (the ZZZ contract, now shared) still reads the
                # one memoized feed per run.
                assert entry["media_tier"] == 4 and entry["media_url"] == program

    # A media-only update after 12 hours must not silently apply a newly changed
    # maintenance end time, even though the new plan has an official value.
    with tempfile.TemporaryDirectory() as directory:
        ctx = _gi_ctx(Path(directory) / "state.json", GI_START + 13 * 3600)
        ctx.fetcher = _Fetcher(available=[program, video])
        rec = ctx.state.maintenance_record("genshin")
        rec["seeded_at"] = GI_PRE - 3600
        old_end = GI_END + 3600
        entry = {"status": "posted", "ts": GI_START, "end_ts": old_end, "posted_at": GI_START,
                 "message_id": "maintenance", "provenance": "official", "media_tier": 4,
                 "media_url": program, "edit_attempts": 0, "edit_count": 0}
        rec["versions"] = {"7.2": {"preload": {"status": "seeded", "ts": GI_PRE}, "maintenance": entry}}
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
        _run(ctx, binfo)
        assert not ctx.webhook.sends and len(ctx.webhook.edits) == 1
        payload = ctx.webhook.edits[0][1]
        assert _gallery_urls(payload) == [video]
        assert f"<t:{old_end}:t>" in _flat(payload) and f"<t:{GI_END}:t>" not in _flat(payload)
        assert entry["end_ts"] == old_end and entry["edit_count"] == 1
        assert not entry.get("timing_edit_count")


def test_media_window_after_twelve_hours_still_respects_failure_and_edit_caps():
    video = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/window-test.mp4"
    binfo = {"gopR6Cufr3": [{"id": "launch-72", "video": video, "background": "",
                             "links": ["https://hoyo.link/v7.2"]}]}
    for attempts, edits in ((maintenance.MAX_LATE_MEDIA_ATTEMPTS, 0), (0, maintenance.MAX_LATE_EDITS)):
        with tempfile.TemporaryDirectory() as directory:
            ctx = _gi_ctx(Path(directory) / "state.json", GI_PRE + 13 * 3600)
            ctx.fetcher = _Fetcher(available=[video])
            rec = ctx.state.maintenance_record("genshin")
            rec["seeded_at"] = GI_PRE - 3600
            entry = {"status": "posted", "ts": GI_PRE, "posted_at": GI_PRE,
                     "message_id": "preload", "provenance": "official", "media_tier": 5,
                     "media_url": "", "edit_attempts": attempts, "edit_count": edits}
            rec["versions"] = {"7.2": {"preload": entry}}
            ctx.webhook = ScriptedWebhook([], [])
            with patch.object(launcher_mod, "hoyoplay_basic_info", new=AsyncMock(return_value=binfo)) as basic:
                asyncio.run(maintenance.run(ctx))
            assert not ctx.webhook.sends and not ctx.webhook.edits and basic.await_count == 1
            # Caps exhausted: no media check, but the launcher feed observation
            # (ZZZ contract, now shared with Genshin/Star Rail) still makes its
            # single memoized feed read per run.
            assert entry["edit_attempts"] == attempts and entry["edit_count"] == edits

    # A failed edit must not lock in the candidate or change the displayed
    # provenance; a later successful retry uses the separate media budget.
    with tempfile.TemporaryDirectory() as directory:
        ctx = _gi_ctx(Path(directory) / "state.json", GI_PRE + 13 * 3600)
        ctx.fetcher = _Fetcher(available=[video])
        rec = ctx.state.maintenance_record("genshin")
        rec["seeded_at"] = GI_PRE - 3600
        entry = {"status": "posted", "ts": GI_PRE - 600, "posted_at": GI_PRE,
                 "message_id": "preload", "provenance": "estimated", "estimate_source": "test estimate",
                 "media_tier": 5, "media_url": "", "edit_attempts": 0, "edit_count": 0}
        rec["versions"] = {"7.2": {"preload": entry}}
        ctx.webhook = ScriptedWebhook([SendResult(False, 500, error="upstream"), SendResult(True, 200)], [])
        _run(ctx, binfo)
        assert entry["edit_attempts"] == 1 and entry["edit_count"] == 0
        assert entry["media_tier"] == 5 and not rec["versions"]["7.2"].get("launch_media", {}).get("locked")
        _run(ctx, binfo)
        assert len(ctx.webhook.edits) == 2 and not ctx.webhook.sends
        assert entry["edit_attempts"] == 0 and entry["edit_count"] == 1 and entry["media_tier"] == 1
        assert entry["provenance"] == "estimated" and entry["ts"] == GI_PRE - 600
        assert "Estimated (test estimate)" in _flat(ctx.webhook.edits[1][1])
        assert not entry.get("timing_edit_count")


def test_hoyoplay_launcher_malformed_rows_do_not_break_other_games_or_select_error_data():
    # Invented malformed JSON around valid entries; this is resilience coverage,
    # not a claim that these errors occurred in the publisher's live response.
    video = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/test.mp4?signature=keep"
    valid_info = {"game": {"id": "gopR6Cufr3", "biz": "hk4e_global"}, "backgrounds": [
        {"id": "launch", "video": {"url": video}, "background": {"url": "", "link": "https://hoyo.link/v7.2"},
         "theme": ["invalid"], "icon": "invalid"},
        {"video": {"url": {"invalid": "url"}}, "background": {"url": 12}},
    ]}
    payload = {"retcode": 0, "data": {"game_info_list": [
        {"game": "malformed", "backgrounds": 42}, {"game": {"id": "other"}, "backgrounds": 42}, valid_info]}}
    parsed = launcher_mod.parse_basic_info(payload)
    assert len(parsed["gopR6Cufr3"]) == 1 and parsed["gopR6Cufr3"] == parsed["hk4e_global"]
    assert parsed["gopR6Cufr3"][0]["video"] == video
    assert parsed["gopR6Cufr3"][0]["links"] == ["https://hoyo.link/v7.2"]
    assert parsed["other"] == []
    for bad in (42, {}, "not-a-list"):
        assert launcher_mod.parse_basic_info({"data": {"game_info_list": bad}}) == {}
        assert launcher_mod.parse_branches({"data": {"game_branches": bad}}) == {}
    assert launcher_mod.parse_basic_info({**payload, "retcode": -1}) == {}
    assert launcher_mod.parse_basic_info({**payload, "retcode": True}) == {}
    branches = {"retcode": 0, "data": {"game_branches": [
        {"game": {"id": ["invalid"]}, "main": {"tag": 4}},
        {"game": {"id": "gopR6Cufr3"}, "main": {"tag": "7.1.0"}, "pre_download": {"tag": "7.2.0"}},
        {"game": {"id": "other"}, "main": {"tag": 4}, "pre_download": {"tag": {}}},
    ]}}
    versions = launcher_mod.parse_branches(branches)
    assert versions["gopR6Cufr3"] == {"live": "7.1", "pre": "7.2", "live_tag": "7.1.0"}
    assert versions["other"] == {"live": None, "pre": None, "live_tag": ""}
    assert launcher_mod.parse_branches({**branches, "retcode": -1}) == {}

    ctx = type("Context", (), {"fetcher": _Fetcher(available=[video]), "now": GI_PRE,
                                "versions": {"genshin": versions["gopR6Cufr3"]}})()
    selected = asyncio.run(maintenance.resolve_launch_media(
        ctx, GAMES["genshin"], "7.2", {"preinstall_ts": GI_PRE, "maint_start_ts": GI_START, "override": {}},
        {}, basic_info=parsed, program_pins={}))
    assert selected == (1, video)


def test_kuro_tied_pack_versions_hold_instead_of_using_order_or_stale_fallback():
    from gamexpress.sources import kuro

    live = {"resourcePacks": {"uhd": {"version": "3.7.2"}, "hd": {"version": "3.7.2"}}}
    pre = {"resourcePacks": {"uhd": {"version": "3.8.0"}, "hd": {"version": "3.8.0"}}}
    assert kuro.parse_launcher_index_v2({**live, "predownload": pre}) == {"live": "3.7", "pre": "3.8"}
    # The malformed value is ignored; a unique 2-to-1 leader remains selectable.
    mixed = {"resourcePacks": {"uhd": {"version": "3.7.2"}, "hd": {"version": "3.7.1"},
                                "sd": {"version": "3.8.0"}, "common": {"version": 42}}}
    assert kuro.parse_launcher_index_v2(mixed) == {"live": "3.7", "pre": None}
    tied = {"resourcePacks": {"uhd": {"version": "3.7.2"}, "hd": {"version": "3.8.0"}}}
    assert kuro.parse_launcher_index_v2(tied) == {}
    assert kuro.parse_launcher_index_v2({**live, "predownload": tied}) == {}
    assert kuro.parse_launcher_index({"default": {"version": 42}, "predownload": {"version": []}}) == {
        "live": None, "pre": None}

    class JsonFetcher:
        def __init__(self, result):
            self.result = result
            self.calls = []

        async def get_json(self, url, **kwargs):
            self.calls.append(url)
            return self.result if url == kuro.LAUNCHER_V2_INDEX else {"default": {"version": "3.6.0"}}

    for response in (tied, {**live, "predownload": tied}):
        fetcher = JsonFetcher(response)
        assert asyncio.run(kuro.launcher_versions(fetcher)) == {}
        assert fetcher.calls == [kuro.LAUNCHER_V2_INDEX]
    # An unavailable v2 feed still uses the existing legacy fallback.
    fetcher = JsonFetcher(None)
    assert asyncio.run(kuro.launcher_versions(fetcher)) == {"live": "3.6", "pre": None}
    assert fetcher.calls == [kuro.LAUNCHER_V2_INDEX, kuro.LAUNCHER_INDEX]


def test_zzz_34_automatic_program_cache_to_preload_fallback():
    # Identity and photo were confirmed from the user's official X post and
    # FxTwitter. The transport and clock are mocked; no production write/send.
    from gamexpress.sources import twitter as tw

    post_id = "2122177844079988868"
    image = "https://pbs.twimg.com/media/HXNyhjFWEAA7df8.jpg?name=orig"
    text = 'Zenless Zone Zero Version 3.4 "The Finality of the Day" Special Program Announcement. '
    text += "The Version 3.4 Special Program will begin on November 20 at 18:30 (UTC+8)!"
    tweet = tw._from_fx({"id": post_id, "text": text, "created_timestamp": 1794801600,
                         "author": {"screen_name": "ZZZ_EN"},
                         "url": f"https://x.com/ZZZ_EN/status/{post_id}",
                         "media": {"photos": [{"url": image, "width": 1920, "height": 1080}]}}, post_id)
    client = tw.XClient(None, None)
    client.timeline = AsyncMock(return_value=[{"id": post_id, "ts": 1794801600, "text": text,
                                                "images": [image], "links": []}])
    client.tweet = AsyncMock(return_value=tweet)
    with tempfile.TemporaryDirectory() as directory:
        seed_path = Path(directory) / "programs.json"
        real_save = tw.save_program_seed
        with patch.object(tw, "program_seed", return_value={}), \
             patch.object(tw, "save_program_seed", side_effect=lambda g, v, e: real_save(g, v, e, path=seed_path)):
            item = asyncio.run(client.program_tweet(GAMES["zzz"], "3.4"))
        assert item and item.id == post_id and item.images == [image]
        pins = json.loads(seed_path.read_text())
        assert pins["zzz"]["3.4"]["id"] == post_id and pins["zzz"]["3.4"]["image"] == image
        ctx = type("Context", (), {"fetcher": _Fetcher(available=[image]), "now": 1796011239,
                                    "versions": {"zzz": {"live": "3.3", "pre": "3.4"}}})()
        plan = {"preinstall_ts": 1796011200, "maint_start_ts": 1796162400, "override": {}}
        chosen = asyncio.run(maintenance.resolve_launch_media(
            ctx, GAMES["zzz"], "3.4", plan, {}, basic_info={}, program_pins=pins))
        assert chosen == (4, image)
        card = maintenance_payload(GAMES["zzz"], "3.4", "preload", start_ts=1796011200, media_url=chosen[1])
        assert _gallery_urls(card) == [image] and not validate_payload(card)


def test_endfield_catalogue_later_phase2_is_silent_and_never_historical_backfill():
    from gamexpress.config import load_overrides

    game = GAMES["endfield"]
    overrides = load_overrides()["endfield"]
    version = "name:Sanctuary of Ink"
    item = overrides["_reviewed_launch_media"]["Sanctuary of Ink"]
    observed = schedule._to_ts(item["phase2_media"]["observed_at"])
    records = {version: {"data": {"version": version}}}
    plan = maintenance.resolve_version_plans(game, records, [], {}, overrides, observed)[version]
    first_video = item["launch_video"]
    second_video = item["phase2_media"]["video"]
    card = maintenance_payload(game, version, "preload", start_ts=observed,
                               media_url=first_video, additional_media_url=second_video)
    assert _gallery_urls(card) == [first_video, second_video] and not validate_payload(card)
    with tempfile.TemporaryDirectory() as tmp:
        ctx = _phase2_ctx(Path(tmp) / "state.json", observed + 60, observed)
        ctx.fetcher = _Fetcher(available={second_video})
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "phase-msg")])
        record = {"preload": {"status": "posted", "posted_at": observed - 100,
                              "media_url": first_video}}
        async def run():
            await maintenance._send_reviewed_phase2(ctx, game, version, plan, record, HOOK,
                                                    seeded_at=observed - 3600, ephemeral=True, verified_cache={})
            assert len(ctx.webhook.sends) == 1
            payload = ctx.webhook.sends[0]
            assert "AKE - 1.6" in _flat(payload) and "Phase 2: Dynamic Background" in _flat(payload)
            assert payload["allowed_mentions"] == {"parse": []}
            assert _gallery_urls(payload) == [second_video] and not validate_payload(payload)
            assert record["phase2"]["status"] == "posted"
            await maintenance._send_reviewed_phase2(ctx, game, version, plan, record, HOOK,
                                                    seeded_at=observed - 3600, ephemeral=True, verified_cache={})
            assert len(ctx.webhook.sends) == 1
            seeded = {"preload": {"status": "posted", "posted_at": observed - 100}}
            await maintenance._send_reviewed_phase2(ctx, game, version, plan, seeded, HOOK,
                                                    seeded_at=observed, ephemeral=True, verified_cache={})
            assert "phase2" not in seeded and len(ctx.webhook.sends) == 1
            ctx.now = observed + maintenance.ACTIVE_WINDOW_S + 1
            await maintenance._send_reviewed_phase2(ctx, game, version, plan, seeded, HOOK,
                                                    seeded_at=observed - 3600, ephemeral=True, verified_cache={})
            assert "phase2" not in seeded and len(ctx.webhook.sends) == 1
        asyncio.run(run())


def test_wuwa_38_notice_art_stays_tier2_then_automatically_upgrades_to_recorded_video():
    # Real URLs and timestamps from production state; HTTP, clock and webhooks are mocked.
    from gamexpress.sources import kuro

    art = ("https://hw-pcdownload-qcloud.aki-game.net/launcher/game/50004/G153/official/assets/"
           "news/20261111/193a51a500414696b6b919670f9b266b.png")
    video = ("https://hw-pcdownload-qcloud.aki-game.net/launcher/game/50019/G153/steam/assets/"
             "background/20261106/ff0934ed0155490ebee95201b758e07a.mp4")
    bg_art = "https://hw-pcdownload-qcloud.aki-game.net/launcher/test/20261106/fixture.webp"
    start, pre, end = 1794427200, 1794276000, 1794452400
    bg = {"video": video, "video_meta": {"bg_hash": "d5f20901184c427d97817dfa289b4cbd", "slot": "background"}}
    # Feature 3's maintenance notice: exact title pattern, version-bearing, image = the KV.
    main_menu = {"article": [{"articleId": "5890",
                              "articleTitle": "Wuthering Waves Version 3.8 Update Maintenance Notice",
                              "startTime": "2026-11-07 15:00:00"}]}
    detail = {"articleId": "5890",
              "articleTitle": "Wuthering Waves Version 3.8 Update Maintenance Notice",
              "articleContent": f'<p><img src="{art}"/></p>'}
    json_map = {kuro.BASE + "MainMenu.json": main_menu, kuro.BASE + "article/5890.json": detail}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=start - 3600, ONLY="maintenance",
                       MAINTENANCE_GAMES="wuwa", DISCORD_WEBHOOK_MAINTENANCE_WUWA=HOOK)
        ctx.games = [GAMES["wuwa"]]
        ctx.versions["wuwa"] = {"live": "3.7", "pre": "3.8"}
        ctx.items["wuwa"] = []
        ctx.overrides = {}  # prove no per-version manual media override is required
        ctx.fetcher = _KuroFetcher(json_map=json_map, available={art, video, bg_art})
        ctx.state.schedule_records("wuwa")["3.8"] = {
            "status": "posted", "data": {"version": "3.8", "preinstall_ts": pre,
                                         "maint_start_ts": start, "maint_end_ts": end},
            "prov": {"preinstall_ts": [50, 1], "maint_start_ts": [50, 1], "maint_end_ts": [50, 1]}}
        with patch.object(kuro, "launcher_media", new=AsyncMock(return_value={})) as media:
            asyncio.run(maintenance.run(ctx))  # silent baseline
            ctx.now = start + 33
            ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "maint")])
            asyncio.run(maintenance.run(ctx))
            state = ctx.state.maintenance_record("wuwa")["versions"]["3.8"]
            assert not ctx.errors and len(ctx.webhook.sends) == 1
            # The notice art IS the card: KV gallery plus the same image as primary (deduped).
            assert _gallery_urls(ctx.webhook.sends[0]) == [art]
            assert state["maintenance"]["media_tier"] == 2
            assert state["maintenance"]["kv_media_urls"] == [art]
            ctx.now = start + 619
            ctx.webhook = ScriptedWebhook([])
            asyncio.run(maintenance.run(ctx))
            assert not ctx.webhook.edits and not ctx.webhook.sends
            assert state["maintenance"]["media_tier"] == 2
            # The notice resolves at tier 2 even when a launcher artwork also matches;
            # without a notice a stray launcher artwork is not a Kuro primary source.
            plan = {"preinstall_ts": pre, "maint_start_ts": start, "schedule_images": [], "override": {}}
            scratch = {"launch_media": dict(state["launch_media"])}
            artwork = {"version": "3.8", "artwork": bg_art}
            tier = asyncio.run(maintenance.resolve_launch_media(ctx, GAMES["wuwa"], "3.8", plan, scratch,
                               basic_info={}, program_pins={}, kuro_media=artwork,
                               get_kuro_notice=AsyncMock(return_value={"image": art})))
            assert tier == (2, art)
            tier = asyncio.run(maintenance.resolve_launch_media(ctx, GAMES["wuwa"], "3.8", plan,
                               {"launch_media": {}}, basic_info={}, program_pins={}, kuro_media=artwork))
            assert tier == (4, None)
            media.return_value = bg
            ctx.now = start + 3454
            ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
            asyncio.run(maintenance.run(ctx))
            assert not ctx.errors and not ctx.webhook.sends and len(ctx.webhook.edits) == 1
            mid, payload = ctx.webhook.edits[0]
            assert mid == "maint" and _gallery_urls(payload) == [art, video] and not validate_payload(payload)
            assert state["maintenance"]["media_tier"] == 1 and state["maintenance"]["media_url"] == video
            assert state["launch_media"]["video_meta"]["bg_hash"] == bg["video_meta"]["bg_hash"]
            ctx.webhook = ScriptedWebhook([])
            asyncio.run(maintenance.run(ctx))
            assert not ctx.webhook.sends and not ctx.webhook.edits



def _endfield_launcher_archive_fixture():
    # Selected facts from channel-6 en-us launcher archive e0dc312f. The
    # archival commit reports Nov 30; this is an offline source-shape fixture.
    art = ("https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/"
           "YDUTE5gscDZ229CW/7d/0e/7d0e2c46a354ef1ab871f5461aa942e5.jpg")
    title = "[Meeting You in the World o'Shrooms] Version Update Notes"
    article = "https://endfield.gryphline.com/news/0740"
    banner = {"url": art, "jump_url": article, "need_token": False}
    notice = {"content": title, "jump_url": article, "need_token": False, "start_ts": "1795568400000"}
    response = {"proxy_rsps": [
        {"kind": "get_banner", "get_banner_rsp": {"banners": [banner]}},
        {"kind": "get_announcement", "get_announcement_rsp": {"tabs": [{"announcements": [notice]}]}}]}
    return response, art, banner, notice


def test_gryphline_launcher_art_exact_article_join_and_rejections():
    import copy
    response, art, banner, notice = _endfield_launcher_archive_fixture()
    name = "Meeting You in the World o'Shrooms"
    now = 1795568400
    parse = launcher_mod.parse_gryphline_version_art
    assert parse(response, now) == {name: {"artwork": art, "article_id": "0740"}}
    assert parse(response, now - 1) == {}
    for url in ("https://endfield.gryphline.com.evil.invalid/news/0740",
                "https://endfield.gryphline.com/news/0740?foo=bar",
                "https://user@endfield.gryphline.com/news/0740", "https://endfield.gryphline.com/news/9999"):
        bad = copy.deepcopy(response)
        bad["proxy_rsps"][0]["get_banner_rsp"]["banners"][0]["jump_url"] = url
        assert parse(bad, now) == {}
    for url in ("http://gl-utils-public.hg-cdn.com/a.jpg", "https://evil.invalid/a.jpg",
                "https://gl-utils-public.hg-cdn.com/a.mp4", "https://gl-utils-public.hg-cdn.com/a.jpg#x"):
        bad = copy.deepcopy(response)
        bad["proxy_rsps"][0]["get_banner_rsp"]["banners"][0]["url"] = url
        assert parse(bad, now) == {}
    for content in ("A character event", "[Other] Event Update Notes", "[Other] Version Update Notes extra"):
        bad = copy.deepcopy(response)
        bad["proxy_rsps"][1]["get_announcement_rsp"]["tabs"][0]["announcements"][0]["content"] = content
        assert parse(bad, now) == {}
    for mutate in (lambda v: v["proxy_rsps"].append(v["proxy_rsps"][0]),
                   lambda v: v["proxy_rsps"][0]["get_banner_rsp"].update(banners={}),
                   lambda v: v["proxy_rsps"][1]["get_announcement_rsp"]["tabs"][0]["announcements"][0].update(need_token=True),
                   lambda v: v["proxy_rsps"][1]["get_announcement_rsp"]["tabs"][0]["announcements"][0].update(start_ts=True)):
        bad = copy.deepcopy(response)
        mutate(bad)
        assert parse(bad, now) == {}
    bad = copy.deepcopy(response)
    bad["proxy_rsps"][1]["get_announcement_rsp"]["tabs"][0]["announcements"].append(
        {**notice, "content": "[Another Update] Version Update Notes"})
    assert parse(bad, now) == {}  # one article cannot name two updates
    bad = copy.deepcopy(response)
    bad["proxy_rsps"][0]["get_banner_rsp"]["banners"].append({**banner, "url": GRYPHLINE_BASE + "other.png"})
    assert parse(bad, now) == {}  # no arbitrary winner for two images
    bad = copy.deepcopy(response)
    bad["proxy_rsps"][1]["get_announcement_rsp"]["tabs"][0]["announcements"].append(
        {"content": "[Old] Version Update Notes", "jump_url": "https://endfield.gryphline.com/news/1234",
         "need_token": False, "start_ts": "1795568400000"})
    assert parse(bad, now) == {name: {"artwork": art, "article_id": "0740"}}


def test_gryphline_launcher_art_runner_posts_and_upgrades_without_cross_version_bleed():
    response, art, _, _ = _endfield_launcher_archive_fixture()
    video = GRYPHLINE_BASE + "fixture.mp4"
    start = 1795568400
    version = "name:Meeting You in the World o'Shrooms"
    class Fetcher(_Fetcher):
        def __init__(self):
            super().__init__(available={art, video})
            self.queries = []
        async def post_json_readonly(self, url, **kwargs):
            self.queries.append((url, kwargs))
            return response
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=start - 3600, ONLY="maintenance",
                       MAINTENANCE_GAMES="endfield", DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD=HOOK)
        ctx.games = [GAMES["endfield"]]
        ctx.items["endfield"] = []
        ctx.fetcher = Fetcher()
        ctx.state.schedule_records("endfield")[version] = {
            "status": "posted", "data": {"version": version, "maint_start_ts": start,
                                          "maint_end_ts": start + 3600},
            "prov": {"maint_start_ts": [50, 1], "maint_end_ts": [50, 1]}}
        asyncio.run(maintenance.run(ctx))
        assert len(ctx.fetcher.queries) == 1  # one background baseline read, no artwork query
        ctx.now = start + 1
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "maint")])
        asyncio.run(maintenance.run(ctx))
        record = ctx.state.maintenance_record("endfield")["versions"][version]
        assert not ctx.errors and len(ctx.webhook.sends) == 1 and len(ctx.fetcher.queries) == 3
        assert _gallery_urls(ctx.webhook.sends[0]) == [art]
        assert "[AKE - 1.7]" in _flat(ctx.webhook.sends[0]) and not validate_payload(ctx.webhook.sends[0])
        assert record["maintenance"]["media_tier"] == 2
        assert record["launch_media"]["artwork_meta"]["asset_id"] == "gryphline-news:0740"
        endpoint, request = ctx.fetcher.queries[-1]
        assert endpoint == launcher_mod.GRYPHLINE_WEB_PROXY
        assert [row["kind"] for row in request["payload"]["proxy_reqs"]] == ["get_banner", "get_announcement"]
        assert all(row[row["kind"] + "_req"]["sub_channel"] == "6" for row in request["payload"]["proxy_reqs"])
        # On replay the background is checked once; the locked art causes no extra art query or edit.
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits and len(ctx.fetcher.queries) == 4
        # A separately reviewed exact video still wins over the launcher artwork.
        plan = {"maint_start_ts": start, "override": {"launch_video": video}}
        chosen = asyncio.run(maintenance.resolve_launch_media(ctx, GAMES["endfield"], version, plan, {},
                             basic_info={}, program_pins={}, get_endfield_art=AsyncMock(return_value={})))
        assert chosen == (1, video)
        # No title/URL similarity may bind a neighboring patch or unbound program.
        callback = AsyncMock(return_value=launcher_mod.parse_gryphline_version_art(response, ctx.now))
        opted_out = asyncio.run(maintenance.resolve_launch_media(ctx, GAMES["endfield"], version,
                            {"override": {"launch_image": ""}}, {}, basic_info={}, program_pins={},
                            get_endfield_art=callback))
        assert opted_out == (5, None) and callback.await_count == 0
        for other in ("name:Other Update", "program:1795568400"):
            chosen = asyncio.run(maintenance.resolve_launch_media(ctx, GAMES["endfield"], other,
                                 {"override": {}}, {}, basic_info={}, program_pins={}, get_endfield_art=callback))
            assert chosen == (5, None)


def test_gryphline_readonly_post_bounds_redirects_and_json():
    from gamexpress.http import Fetcher

    class Response:
        def __init__(self, data, status=200):
            self.content, self.data, self.status = self, data, status
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            return False
        async def iter_chunked(self, _):
            yield self.data[:3]
            yield self.data[3:]
    class Session:
        def __init__(self, response):
            self.response, self.calls = response, []
        def post(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return self.response
    session = Session(Response(b'{"success": true}'))
    fetcher = Fetcher(session)
    result = asyncio.run(fetcher.post_json_readonly(launcher_mod.GRYPHLINE_WEB_PROXY, source="test", payload={"test": 1}))
    assert result == {"success": True}
    url, options = session.calls[0]
    assert url == launcher_mod.GRYPHLINE_WEB_PROXY and options["json"] == {"test": 1}
    assert options["allow_redirects"] is False and options["timeout"].total == 15
    assert fetcher.health["test"].ok == 1
    for response, limit in ((Response(b'{}', status=302), 100), (Response(b'not-json'), 100),
                            (Response(b'{"too":"long"}'), 8), (Response(b'\xff'), 100)):
        session.response = response
        assert asyncio.run(fetcher.post_json_readonly(url, source="test", payload={}, max_bytes=limit)) is None
    assert fetcher.health["test"].fail == 4 and len(session.calls) == 5


def test_endfield_launcher_art_silently_upgrades_the_same_card_after_publication():
    response, art, _, _ = _endfield_launcher_archive_fixture()
    start, version = 1795568400, "name:Meeting You in the World o'Shrooms"
    fallback = "https://pbs.twimg.com/media/endfield-program.jpg?name=orig"
    class Fetcher(_Fetcher):
        def __init__(self):
            super().__init__(available={art, fallback})
            self.response, self.queries = {}, 0
        async def post_json_readonly(self, url, **kwargs):
            self.queries += 1
            assert url == launcher_mod.GRYPHLINE_WEB_PROXY
            return self.response
    # The run loop reads the real program pins; stub this launch's pin so the
    # tier-4 fixture art is the pin (the banner art then upgrades it in place).
    with patch.object(maintenance, "_program_pins",
                      return_value={"endfield": {"Meeting You in the World o'Shrooms":
                                                 {"image": fallback}}}), \
            tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=start - 3600, ONLY="maintenance",
                       MAINTENANCE_GAMES="endfield", DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD=HOOK)
        ctx.games = [GAMES["endfield"]]
        ctx.items["endfield"] = []
        ctx.fetcher = Fetcher()
        # No notice images on the plan: the card posts from the tier-4 program
        # pin, so the later launcher banner art can upgrade it in place (the
        # notice's own cover outranking the banner is covered by the ladder
        # tests that carry notice images).
        ctx.state.schedule_records("endfield")[version] = {
            "status": "posted", "data": {"version": version, "maint_start_ts": start,
                                          "maint_end_ts": start + 3600},
            "prov": {"maint_start_ts": [50, 1], "maint_end_ts": [50, 1]}}
        asyncio.run(maintenance.run(ctx))
        ctx.now = start + 1
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "maint")])
        asyncio.run(maintenance.run(ctx))
        rec = ctx.state.maintenance_record("endfield")["versions"][version]
        assert _gallery_urls(ctx.webhook.sends[0]) == [fallback]
        assert rec["maintenance"]["media_tier"] == 4 and ctx.fetcher.queries == 3
        ctx.fetcher.response = response
        ctx.now += 60
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends and len(ctx.webhook.edits) == 1
        mid, payload = ctx.webhook.edits[0]
        assert mid == "maint" and _gallery_urls(payload) == [art] and not validate_payload(payload)
        assert payload["allowed_mentions"] == {"parse": []}
        assert rec["maintenance"]["media_tier"] == 2 and rec["maintenance"]["edit_count"] == 1
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits and ctx.fetcher.queries == 6



def test_nte_reviewed_video_full_digest_and_transport_guards():
    import hashlib

    import gamexpress.http as http

    body = bytes((0, 0, 0, 24)) + b"ftypisom" + bytes(80)
    class Response:
        def __init__(self, content=body, status=200, mime="video/mp4", length=None, encoding="identity"):
            self.content, self.body, self.status = self, content, status
            self.headers = {"Content-Type": mime, "Content-Length": str(len(content) if length is None else length),
                            "Content-Encoding": encoding}
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            return False
        async def iter_chunked(self, _):
            yield self.body[:20]
            yield self.body[20:]
    class Session:
        def __init__(self):
            self.response, self.calls = Response(), []
        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return self.response
    async def run():
        session = Session()
        fetcher = http.Fetcher(session)
        with patch.object(http, "NTE_REVIEWED_VIDEO_SHA256", hashlib.sha256(body).hexdigest()):
            assert await fetcher.verify_reviewed_nte_video(http.NTE_REVIEWED_VIDEO)
            _, kw = session.calls[0]
            assert not kw["allow_redirects"] and kw["headers"]["Referer"] == "https://peebify.net/"
            assert kw["timeout"].total == 45
            assert not await fetcher.verify_reviewed_nte_video(http.NTE_REVIEWED_VIDEO + "x")
            assert len(session.calls) == 1
            for response in (Response(body + b"changed"), Response(status=302), Response(mime="text/html"),
                             Response(length=len(body) + 1), Response(encoding="gzip"),
                             Response(length=http.NTE_REVIEWED_VIDEO_LIMIT + 1),
                             Response(bytes((0, 0, 0, 24)) + b"ftypavif" + bytes(80))):
                session.response = response
                assert not await fetcher.verify_reviewed_nte_video(http.NTE_REVIEWED_VIDEO)
            assert fetcher.health["nte-reviewed-media"].ok == 1
            assert fetcher.health["nte-reviewed-media"].fail == 7
        assert not await maintenance._verify_launch_video(_Fetcher(available={http.NTE_REVIEWED_VIDEO}),
                                                          http.NTE_REVIEWED_VIDEO, 1)
        digest = hashlib.sha256(body).hexdigest()
        dynamic = ("https://peebify.net/launcher/wallpaper/neverness-to-everness/"
                   f"wallpaper_0.mp4?v={digest[:8]}")
        session.response = Response()
        assert await fetcher.verify_nte_feed_video(dynamic, digest)
        assert await maintenance._verify_launch_video(fetcher, dynamic, 1, expected_sha256=digest, cache={})
        assert not await maintenance._verify_launch_video(fetcher, dynamic, 1, expected_sha256="0" * 64, cache={})
        session.response = Response(body + b"changed")
        assert not await fetcher.verify_nte_feed_video(dynamic, digest)
        assert not await fetcher.verify_nte_feed_video(dynamic.replace("peebify.net", "evil.example"), digest)
    asyncio.run(run())


def test_confirmed_nte_15_video_reaches_maintenance_card_only_for_its_version():
    from gamexpress.config import load_overrides
    from gamexpress.http import NTE_REVIEWED_VIDEO

    start = 1794434400
    class Fetcher(_Fetcher):
        def __init__(self):
            super().__init__()
            self.confirmed = True
            self.calls = 0
        async def verify_reviewed_nte_video(self, url):
            assert url == NTE_REVIEWED_VIDEO
            self.calls += 1
            return self.confirmed
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=start - 3600, ONLY="maintenance",
                       MAINTENANCE_GAMES="nte", DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK)
        ctx.games = [GAMES["nte"]]
        ctx.items["nte"] = []
        ctx.fetcher = Fetcher()
        ctx.overrides = {"nte": load_overrides()["nte"]}
        ctx.state.schedule_records("nte")["1.5"] = {
            "status": "posted", "data": {"version": "1.5", "maint_start_ts": start,
                                          "maint_end_ts": start + 3600},
            "prov": {"maint_start_ts": [50, 1], "maint_end_ts": [50, 1]}}
        asyncio.run(maintenance.run(ctx))  # silent seed
        assert not ctx.webhook.sent
        ctx.now = start + 1
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "nte-maint")])
        asyncio.run(maintenance.run(ctx))
        rec = ctx.state.maintenance_record("nte")["versions"]["1.5"]
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        assert _gallery_urls(ctx.webhook.sends[0]) == [NTE_REVIEWED_VIDEO]
        assert rec["maintenance"]["media_tier"] == 1 and rec["maintenance"]["media_url"] == NTE_REVIEWED_VIDEO
        assert ctx.fetcher.calls == 1
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits
        plans = maintenance.resolve_version_plans(GAMES["nte"], {"1.6": {"data": {"version": "1.6"}}},
                                                    [], {}, ctx.overrides["nte"], ctx.now)
        # 1.6 carries its own reviewed pin; since the #299 rollout it binds the
        # OFFICIAL publisher assets hosted in the media vault (served hashes —
        # Discord sanitizes MP4 header bytes, so the video hash is the served
        # identity, not the publisher's). The card above still received only
        # the 1.5 video, never the 1.6 assets.
        ov16 = plans["1.6"]["override"]
        assert "1586431096546136134/nte-bed51c836c83.mp4" in ov16.get("launch_video", "")
        assert "1586431102871015545/nte-595de6a8f165.png" in ov16.get("launch_image", "")
        assert ov16.get("launch_video_sha256") == "394edcf842a3d89d812dc8b8cc72068577a241307e6f35cc7574673c0b3c4d33"
        assert ov16.get("launch_image_sha256") == "595de6a8f1650f9f723ba7e204c698d21baf398426b661841420321066597b4e"
        ctx.fetcher.confirmed = False
        selected = asyncio.run(maintenance.resolve_launch_media(
            ctx, GAMES["nte"], "1.5", {"override": {"launch_video": NTE_REVIEWED_VIDEO}}, {},
            basic_info={}, program_pins={}, verified_cache={}))
        assert selected == (5, None)

def test_nte_feed_parser_and_observed_launch_guards():
    import copy

    from gamexpress.sources import nte_launcher

    base = "https://peebify.net/launcher/wallpaper/neverness-to-everness/wallpaper-custom.mp4?v="
    a, b = "a" * 64, "b" * 64
    def feed(digest):
        row = {"backgroundFile": base + digest[:8], "backgroundFileType": "video", "backgroundFileHash": digest}
        return {**row, "backgrounds": [dict(row)]}
    assert nte_launcher.parse_feed(feed(a)) == {"video": base + a[:8], "sha256": a}
    for bad in ({}, {**feed(a), "backgrounds": []}, {**feed(a), "backgrounds": feed(a)["backgrounds"] * 2},
                {**feed(a), "backgroundFileHash": b}, {**feed(a), "backgroundFile": base + "cccccccc"}):
        assert nte_launcher.parse_feed(bad) is None
    start = 1800000000
    plans = {"1.6": {"maint_start_ts": start, "preinstall_ts": start - 86400, "maint_provenance": "official"}}
    record = {}
    assert maintenance._nte_background_observation(record, nte_launcher.parse_feed(feed(a)), start - 7200)
    assert not maintenance._nte_background_owner(record, plans, start - 7200)
    assert not maintenance._nte_background_observation(record, None, start - 100)
    assert maintenance._nte_background_observation(record, nte_launcher.parse_feed(feed(b)), start + 1)
    fresh = copy.deepcopy(record)
    assert not maintenance._nte_background_owner(record, {**plans, "1.7": plans["1.6"]}, start + 1)
    assert not maintenance._nte_background_owner(record, {"1.6": {**plans["1.6"], "timing_hold": 1}}, start + 1)
    assert not maintenance._nte_background_owner(record, {"1.6": {**plans["1.6"], "maint_provenance": "estimated"}}, start + 1)
    assert not maintenance._nte_background_owner(record, plans, start + 8 * 86400)
    stale = copy.deepcopy(fresh)
    stale["nte_background"]["previous_seen"] = start - 8 * 86400
    assert not maintenance._nte_background_owner(stale, plans, start + 1)
    assert maintenance._nte_background_owner(record, plans, start + 1)
    assert record["nte_background"]["owner"] == "1.6"
    assert maintenance._nte_background_observation(record, nte_launcher.parse_feed(feed(a)), start + 2)
    assert record["nte_background"]["reused"] and not maintenance._nte_background_owner(record, plans, start + 2)
    # Evidence bounds from the real 1.6 change (prod memo 2026-12-24): the feed
    # change was first detected 43h after maintenance start, with the previous
    # good poll 67h earlier — both must still associate to the unique launch.
    late = {}
    assert maintenance._nte_background_observation(late, nte_launcher.parse_feed(feed(a)), start - 24 * 3600)
    assert maintenance._nte_background_observation(late, nte_launcher.parse_feed(feed(b)), start + 43 * 3600)
    assert maintenance._nte_background_owner(late, plans, start + 44 * 3600)
    assert late["nte_background"]["owner"] == "1.6"


def test_nte_peebify_feed_fixture_1_6_parses():
    from gamexpress.sources import nte_launcher

    fix = ROOT / "tests" / "fixtures" / "nte" / "peebify_wallpapers_slogan_1_6.json"
    parsed = nte_launcher.parse_feed(json.loads(fix.read_text(encoding="utf-8")))
    assert parsed["video"].endswith("wallpaper-custom.mp4?v=9d1ac53c")
    assert parsed["sha256"] == "9d1ac53c4f9105151e2c53919f722d58c9587416a092c13b3fad109e28afeab7"
    assert parsed["image"].endswith("static-custom.webp?v=bd7dbaf2")
    assert parsed["image_sha256"] == "bd7dbaf2b1452a790ff1248202adad56b792273ac3125a9d63a5372379ae947d"


def test_nte_hashed_override_pin_selects_tier1_video_and_kv():
    """A reviewed override pin with launch_video_sha256 verifies by content
    digest (the 1.6 pin), selects tier 1, and pairs its launch_image as KV."""
    from gamexpress.launch_kv import select as launch_kv_select

    video = "https://peebify.net/launcher/wallpaper/neverness-to-everness/wallpaper-custom.mp4?v=9d1ac53c"
    vsha = "9d1ac53c" + "0" * 56
    image = "https://peebify.net/launcher/wallpaper/neverness-to-everness/static-custom.webp?v=bd7dbaf2"
    isha = "bd7dbaf2" + "0" * 56

    class Fetcher(_Fetcher):
        async def verify_nte_feed_video(self, url, digest):
            return url == video and digest == vsha

        async def verify_nte_feed_image(self, url, digest):
            return url == image and digest == isha

    ctx = type("Ctx", (), {"now": 1797976800, "fetcher": Fetcher(), "versions": {"nte": {}}})()
    plan = {"version": "1.6", "maint_start_ts": 1797976800, "preinstall_ts": 1797836400,
            "override": {"launch_video": video, "launch_video_sha256": vsha,
                         "launch_image": image, "launch_image_sha256": isha}}
    assert asyncio.run(maintenance.resolve_launch_media(
        ctx, GAMES["nte"], "1.6", plan, {}, basic_info={}, program_pins={},
        verified_cache={})) == (1, video)
    assert asyncio.run(launch_kv_select(
        ctx, GAMES["nte"], "1.6", plan, video, None,
        basic_info={}, versions_state={}, cache={})) == [image]
    # A wrong digest never verifies a mutable mirror pin.
    bad = {**plan, "override": {**plan["override"], "launch_video_sha256": "f" * 64}}
    tier, url = asyncio.run(maintenance.resolve_launch_media(
        ctx, GAMES["nte"], "1.6", bad, {}, basic_info={}, program_pins={}, verified_cache={}))
    assert url != video


def test_nte_feed_change_silently_upgrades_card_and_rechecks_digest_after_restart():
    base = "https://peebify.net/launcher/wallpaper/neverness-to-everness/wallpaper-custom.mp4?v="
    a, b = "a" * 64, "b" * 64
    fallback = "https://pbs.twimg.com/media/nte-program.jpg?name=orig"
    start = 1800000000
    class Fetcher(_Fetcher):
        def __init__(self):
            super().__init__(available={fallback})
            self.digest, self.verified = a, []
        async def get_json(self, url, **kw):
            from gamexpress.sources.nte_launcher import NTE_FEED
            assert url == NTE_FEED and kw["allow_redirects"] is False and kw["retries"] == 0
            row = {"backgroundFile": base + self.digest[:8], "backgroundFileType": "video",
                   "backgroundFileHash": self.digest}
            return {**row, "backgrounds": [dict(row)]}
        async def verify_nte_feed_video(self, url, digest):
            self.verified.append((url, digest))
            return (url, digest) == (base + b[:8], b)
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=start - 3600, ONLY="maintenance",
                       MAINTENANCE_GAMES="nte", DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK)
        ctx.games, ctx.items["nte"], ctx.fetcher = [GAMES["nte"]], [], Fetcher()
        ctx.state.schedule_records("nte")["1.6"] = {
            "status": "posted", "data": {"version": "1.6", "maint_start_ts": start,
                                          "maint_end_ts": start + 3600, "images": [fallback]},
            "prov": {"maint_start_ts": [50, 1], "maint_end_ts": [50, 1]}}
        asyncio.run(maintenance.run(ctx))
        ctx.now = start + 1
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "maint")])
        asyncio.run(maintenance.run(ctx))
        assert _gallery_urls(ctx.webhook.sends[0]) == [fallback]
        ctx.state = type(ctx.state).load(Path(tmp) / "state.json")
        ctx.fetcher.digest, ctx.now = b, start + 60
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)])
        asyncio.run(maintenance.run(ctx))
        rec = ctx.state.maintenance_record("nte")["versions"]["1.6"]
        assert not ctx.errors and not ctx.webhook.sends and len(ctx.webhook.edits) == 1
        mid, payload = ctx.webhook.edits[0]
        assert mid == "maint" and _gallery_urls(payload) == [base + b[:8], fallback]
        assert payload["allowed_mentions"] == {"parse": []}
        assert "version unconfirmed" in _flat(payload) and rec["maintenance"]["media_inferred"]
        assert rec["launch_media"]["video_meta"]["hash"] == b and ctx.fetcher.verified == [(base + b[:8], b)]
        ctx.state = type(ctx.state).load(Path(tmp) / "state.json")
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits
        assert ctx.fetcher.verified == [(base + b[:8], b), (base + b[:8], b)]
        assert "phase2" not in ctx.state.maintenance_record("nte")["versions"]["1.6"]


def test_endfield_background_proxy_and_observation_guards():
    import copy

    base = "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/"
    old = base + "96/b5/96b543cae04aaf6fe69e795c86602536.mp4"
    new = base + "1a/ac/1aaccbf685888149b299a1a854d68546.mp4"
    image = base + "b7/c2/b7c23b1626958a976a6140fe27a3621b.webp"
    async def fetch(response):
        class Fetch:
            async def post_json_readonly(self, endpoint, **kwargs):
                assert endpoint == launcher_mod.GRYPHLINE_WEB_PROXY
                rows = kwargs["payload"]["proxy_reqs"]
                assert len(rows) == 1 and rows[0]["kind"] == "get_main_bg_image"
                assert rows[0]["get_main_bg_image_req"]["channel"] == "6"
                return response
        return await launcher_mod.gryphline_main_background(Fetch())
    envelope = {"proxy_rsps": [{"kind": "get_main_bg_image", "get_main_bg_image_rsp": {
        "main_bg_image": {"url": image, "video_url": old}}}]}
    assert asyncio.run(fetch(envelope)) == {"image": image, "video": old}
    for malformed in (None, {}, {"proxy_rsps": []}, {"proxy_rsps": envelope["proxy_rsps"] * 2},
                      {"proxy_rsps": [{"kind": "get_banner"}]},
                      {"proxy_rsps": [{"kind": "get_main_bg_image", "get_main_bg_image_rsp": {
                          "main_bg_image": {"url": image, "video_url": "https://evil.example/a.mp4"}}}]}):
        assert asyncio.run(fetch(malformed)) is None
    start = 1795568400
    version = "name:Meeting You in the World o'Shrooms"
    plans = {version: {"maint_start_ts": start, "maint_provenance": "official"}}
    art = {version[5:]: {"article_id": "0740", "artwork": image}}
    record = {}
    assert maintenance._endfield_background_observation(record, {"video": old, "image": image}, start - 3600)
    assert not maintenance._endfield_background_owner(record, plans, art, start - 3600)  # first sighting
    assert not maintenance._endfield_background_observation(record, None, start - 1800)
    assert maintenance._endfield_background_observation(record, {"video": new, "image": image}, start + 1)
    fresh = copy.deepcopy(record)
    assert not maintenance._endfield_background_owner(record, plans, {}, start + 1)
    assert not maintenance._endfield_background_owner(record, {**plans, "name:Other": plans[version]},
                                                       {**art, "Other": art[version[5:]]}, start + 1)
    assert not maintenance._endfield_background_owner(record, {**plans, "name:Other": plans[version]}, art, start + 1)
    assert not maintenance._endfield_background_owner(record, {version: {**plans[version], "timing_hold": 1}},
                                                       art, start + 1)
    assert not maintenance._endfield_background_owner(record, {version: {**plans[version], "maint_provenance": "estimated"}},
                                                       art, start + 1)
    assert not maintenance._endfield_background_owner(record, plans, art, start + 49 * 3600)
    assert maintenance._endfield_background_owner(record, plans, art, start + 1)
    assert record["endfield_background"]["owner"] == version
    assert record["endfield_background"]["association"] == "observed-change-and-named-update-window"
    assert not maintenance._endfield_background_observation(record, {"video": new, "image": image}, start + 2)
    assert maintenance._endfield_background_observation(record, {"video": old, "image": image}, start + 3)
    assert record["endfield_background"]["reused"]
    assert not maintenance._endfield_background_owner(record, plans, art, start + 3)
    stale = copy.deepcopy(fresh)
    stale["endfield_background"]["previous_seen"] = start - 49 * 3600
    assert not maintenance._endfield_background_owner(stale, plans, art, start + 1)
    for bad in (new + "?x=1", new.replace("1a/ac/1a", "1b/ac/1a"), new.replace("https:", "http:")):
        other = copy.deepcopy(fresh)
        other["endfield_background"]["video"] = bad
        assert not maintenance._endfield_background_owner(other, plans, art, start + 1)


def test_endfield_observed_background_silently_upgrades_real_runner_card():
    response, art, _, _ = _endfield_launcher_archive_fixture()
    base = "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/"
    old = base + "96/b5/96b543cae04aaf6fe69e795c86602536.mp4"
    new = base + "1a/ac/1aaccbf685888149b299a1a854d68546.mp4"
    start, version = 1795568400, "name:Meeting You in the World o'Shrooms"
    class Fetcher(_Fetcher):
        def __init__(self):
            super().__init__(available={art, old, new})
            self.video, self.kinds = old, []
        async def post_json_readonly(self, endpoint, **kwargs):
            kinds = [row["kind"] for row in kwargs["payload"]["proxy_reqs"]]
            self.kinds.append(kinds)
            assert endpoint == launcher_mod.GRYPHLINE_WEB_PROXY
            if kinds == ["get_main_bg_image"]:
                return {"proxy_rsps": [{"kind": kinds[0], "get_main_bg_image_rsp": {
                    "main_bg_image": {"url": art, "video_url": self.video}}}]}
            assert kinds == ["get_banner", "get_announcement"]
            return response
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=start - 3600, ONLY="maintenance",
                       MAINTENANCE_GAMES="endfield", DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD=HOOK)
        ctx.games, ctx.items["endfield"], ctx.fetcher = [GAMES["endfield"]], [], Fetcher()
        ctx.state.schedule_records("endfield")[version] = {
            "status": "posted", "data": {"version": version, "maint_start_ts": start,
                                          "maint_end_ts": start + 3600},
            "prov": {"maint_start_ts": [50, 1], "maint_end_ts": [50, 1]}}
        asyncio.run(maintenance.run(ctx))  # initial observation is never bound
        ctx.now = start + 1
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "maint")])
        asyncio.run(maintenance.run(ctx))
        rec = ctx.state.maintenance_record("endfield")["versions"][version]
        assert _gallery_urls(ctx.webhook.sends[0]) == [art] and rec["maintenance"]["media_tier"] == 2
        ctx.state = type(ctx.state).load(Path(tmp) / "state.json")  # across monitor processes
        rec = ctx.state.maintenance_record("endfield")["versions"][version]
        ctx.fetcher.video = new
        ctx.now += 60
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends and len(ctx.webhook.edits) == 1
        mid, payload = ctx.webhook.edits[0]
        assert mid == "maint" and _gallery_urls(payload) == [art, new] and payload["allowed_mentions"] == {"parse": []}
        assert "matched by observation and timing; version unconfirmed" in _flat(payload)
        assert rec["maintenance"]["media_tier"] == 1 and rec["maintenance"]["media_inferred"]
        assert rec["launch_media"]["video_meta"]["slot"] == "observed-launch-background"
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits
        assert "phase2" not in rec  # a rotating unversioned slot is not phase evidence


def test_zzz_observed_background_guards_and_silent_delivery():
    import copy

    start, first = 1800000000, 1800000000 + 20 * 86400
    old = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/10/19/old.webm"
    video = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/09/new.webm"
    plans = {"3.3": {"maint_start_ts": start, "maint_provenance": "official"}}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=first, ONLY="maintenance")
        record = ctx.state.maintenance_record("zzz")
        record.update(seeded_at=start - 100, versions={"3.3": {"maintenance": {
            "status": "posted", "media_url": old}}})
        assert maintenance._zzz_background_observation(record, [{"video": old}], first - 60)
        assert not maintenance._observed_background_version(GAMES["zzz"], record, plans, first - 60)
        assert maintenance._zzz_background_observation(record, [{"video": video}], first)
        assert maintenance._observed_background_version(GAMES["zzz"], record, plans, first)[0] == "3.3"
        for changes in ({"previous_seen": 0}, {"previous_seen": first - 49 * 3600},
                        {"locator": "https://invalid.test/new.webm"}):
            bad = copy.deepcopy(record)
            bad["zzz_background"].update(changes)
            assert maintenance._observed_background_version(GAMES["zzz"], bad, plans, first) is None
        assert maintenance._observed_background_version(GAMES["zzz"], record, plans, first + 13 * 3600) is None
        assert maintenance._observed_background_version(GAMES["zzz"], record, {**plans, "3.4": {
            "maint_start_ts": first + 86400, "maint_provenance": "official"}}, first) is None
        assert maintenance._observed_background_version(GAMES["nte"], record, plans, first) is None
        ctx.fetcher = _Fetcher()
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "msg")])
        asyncio.run(maintenance._send_observed_background(ctx, GAMES["zzz"], record, plans, HOOK,
                                                         ephemeral=False, verified_cache={}))
        assert not ctx.webhook.sends
        ctx.fetcher.available.add(video)
        asyncio.run(maintenance._send_observed_background(ctx, GAMES["zzz"], record, plans, HOOK,
                                                         ephemeral=False, verified_cache={}))
        assert len(ctx.webhook.sends) == 1 and not ctx.webhook.edits
        payload = ctx.webhook.sends[0]
        assert _gallery_urls(payload) == [video] and payload["allowed_mentions"] == {"parse": []}
        assert "New Dynamic Background" in _flat(payload) and "Phase 2 labels" not in _flat(payload)
        asyncio.run(maintenance._send_observed_background(ctx, GAMES["zzz"], record, plans, HOOK,
                                                         ephemeral=False, verified_cache={}))
        assert len(ctx.webhook.sends) == 1
        peer = type(ctx.state).load(Path(tmp) / "state.json")
        fresh = type(ctx.state).load(Path(tmp) / "fresh.json")
        fresh.merge_peer(peer.data, include_maintenance=True)
        assert fresh.maintenance_record("zzz")["observed_background_posts"] == record["observed_background_posts"]



def test_zzz_multiple_new_assets_prioritize_one_video_and_remember_snapshot():
    first = 1800000000
    base = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/09/"
    record = {}
    assert maintenance._zzz_background_observation(record, [{"background": base + "old.webp"}], first)
    assert maintenance._zzz_background_observation(record, [
        {"background": base + "old.webp"}, {"background": base + "new.webp"},
        {"video": base + "new.webm"}], first + 60)
    assert record["zzz_background"]["video"] == base + "new.webm"
    assert len(record["zzz_background"]["seen"]) == 3
    assert not maintenance._zzz_background_observation(record, [
        {"background": base + "old.webp"}, {"background": base + "new.webp"},
        {"video": base + "new.webm"}], first + 120)


def test_zzz_tracks_changed_cover_without_new_video_and_migrates_legacy_seen():
    first = 1800000000
    base = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/09/"
    video, old, new = base + "same.webm", base + "old.webp", base + "new.webp"
    record = {"zzz_background": {"seen": [video], "last_seen": first}}
    assert maintenance._zzz_background_observation(record, [{"video": video, "background": old}], first + 60)
    assert record["zzz_background"]["image_tracking"]
    assert "first_seen" not in record["zzz_background"]  # migration silently seeds paired artwork
    assert maintenance._zzz_background_observation(record, [{"video": video, "background": new}], first + 120)
    assert record["zzz_background"]["seen"] == [video, old, new]
    assert "first_seen" not in record["zzz_background"]
    assert not maintenance._zzz_background_observation(record, [{"video": video, "background": new}], first + 180)


def test_zzz_mid_update_launcher_changes_post_new_card_without_editing_first():
    start, first = 1800000000, 1800000000 + 20 * 86400
    old = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/10/19/d9666bfb6df441d244dc24dfdfac5a58_8954332136235293402.webm"
    new = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/09/e4949966c2e5037c4faf887cb29abb15_626007086342027565.webm"
    old_image = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/10/19/7fed3cc9957dc9d9ee124489ca986432_2474341198014569023.webp"
    new_image = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/09/ec930c54619b8284230739491e6fdc0a_8103163892211065846.webp"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, now=first, ONLY="maintenance", MAINTENANCE_GAMES="zzz",
                       DISCORD_WEBHOOK_MAINTENANCE_ZZZ=HOOK)
        ctx.games, ctx.items["zzz"] = [GAMES["zzz"]], []
        ctx.versions["zzz"] = {"live": "3.3", "pre": ""}
        ctx.state.schedule_records("zzz")["3.3"] = {
            "status": "posted", "data": {"version": "3.3", "maint_start_ts": start},
            "prov": {"maint_start_ts": [50, 1]}}
        record = ctx.state.maintenance_record("zzz")
        record.update(seeded_at=start - 1000, versions={"3.3": {"maintenance": {
            "status": "posted", "posted_at": start, "ts": start, "message_id": "old", "media_url": old,
            "media_tier": 1}}})
        ctx.fetcher = _Fetcher(available={old, new})
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "phase-two")])
        gid = GAMES["zzz"].launcher["game_id"]
        # Pairing and poll timing are simulated; the archive corroborates filenames,
        # not this reconstructed API response or phase association.
        _run(ctx, {gid: [{"video": old, "background": old_image}]})
        assert not ctx.webhook.sends and not ctx.webhook.edits
        ctx.now += 60
        _run(ctx, {gid: [{"video": new, "background": new_image}]})
        assert len(ctx.webhook.sends) == 1 and not ctx.webhook.edits
        assert _gallery_urls(ctx.webhook.sends[0]) == [new]
        assert "New Dynamic Background" in _flat(ctx.webhook.sends[0])
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        assert record["versions"]["3.3"]["maintenance"]["media_url"] == old
        ctx.state = type(ctx.state).load(path)
        _run(ctx, {gid: [{"video": new, "background": new_image}]})
        assert len(ctx.webhook.sends) == 1 and not ctx.webhook.edits


def test_genshin_and_starrail_observed_background_mirror_zzz_gates():
    """GI/HSR launcher slots observe exactly like ZZZ: the 7.1/4.4 evidence shipped
    two videos + two key-art slots per patch (launcher-webstatic for GI, fastcdn for
    HSR); a newly appearing slot becomes the candidate, host-allowlisted."""
    first = 1800000000
    base = "https://launcher-webstatic.hoyoverse.com/launcher-public/2026/09/20/"
    entries = [{"video": base + "d9720c4e6c087c30e910f7122bc934a0_8476657960338814131.webm",
                "background": base + "2b1df603ee285d77752e4da3ba649214_7621714787194604729.webp"},
               {"video": base + "af043b4c660f9c590032512bf174decb_6323283114542041769.webm",
                "background": base + "adfa7be24adc3fee7e914c9555435109_1438880597295581751.webp"}]
    record = {}
    assert maintenance._hoyoplay_background_observation(record, entries, first, key="genshin")  # seed
    record.update(versions={"7.1": {"maintenance": {
        "status": "posted", "media_url": entries[0]["video"]}}})
    assert not maintenance._hoyoplay_background_observation(record, entries, first + 60, key="genshin")
    # A slot on a non-allowlisted host is invisible to the observation.
    off = "https://act.hoyoverse.com/launcher-public/2026/11/23/off.webp"
    assert not maintenance._hoyoplay_background_observation(
        record, entries + [{"background": off}], first + 120, key="genshin")
    assert record["genshin_background"]["seen"]
    assert all("act.hoyoverse.com" not in item for item in record["genshin_background"]["seen"])
    # A newly appearing static slot is tracked, but is not a dynamic candidate.
    mid = base + "midpatch.webp"
    assert maintenance._hoyoplay_background_observation(
        record, entries + [{"background": mid}], first + 180, key="genshin")
    assert mid in record["genshin_background"]["seen"]
    assert "first_seen" not in record["genshin_background"]
    # fastcdn slots are equally valid for Genshin, and ZZZ's alias is untouched.
    fast = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/23/midpatch.webm"
    assert maintenance._hoyoplay_background_observation(
        record, entries + [{"video": fast}], first + 240, key="genshin")
    assert record["genshin_background"]["video"] == fast

    plans = {"7.1": {"maint_start_ts": first, "maint_provenance": "official"}}
    game = GAMES["genshin"]
    assert maintenance._observed_background_version(game, record, plans, first + 240)[0] == "7.1"
    # The ZZZ window and baseline gates are inherited unchanged.
    assert maintenance._observed_background_version(game, record, plans, first + 240 + 13 * 3600) is None
    assert maintenance._observed_background_version(
        game, record, {**plans, "7.2": {"maint_start_ts": first + 86400, "maint_provenance": "official"}},
        first + 240) is None
    # Other games keep their isolation.
    assert maintenance._observed_background_version(GAMES["zzz"], record, plans, first + 240) is None
    assert maintenance._observed_background_version(GAMES["wuwa"], record, plans, first + 240) is None
    assert maintenance._observed_background_version(game, {}, plans, first + 240) is None

    # Star Rail's 4.4 pairs live on fastcdn; a new video is the candidate.
    hsr = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/07/09/"
    hsr_entries = [{"video": hsr + "704e2292d5d8e4b98dd9a5657c312af5_7867424687874029320.webm",
                    "background": hsr + "01f2fa1d69ff36d88b890ddc80f921c9_3858427891423058198.webp"},
                   {"video": hsr + "afba5bfdb3678ac02b6cd2705e44e8db_635706159057290737.webm",
                    "background": hsr + "be766a06353b4076220b684a6b544da4_6406923187242513741.webp"}]
    hsr_record = {}
    assert maintenance._hoyoplay_background_observation(hsr_record, hsr_entries, first, key="starrail")
    hsr_record.update(versions={"4.4": {"maintenance": {
        "status": "posted", "media_url": hsr_entries[0]["video"]}}})
    hsr_new = hsr + "phase2.webm"
    assert maintenance._hoyoplay_background_observation(
        hsr_record, hsr_entries + [{"video": hsr_new}], first + 60, key="starrail")
    assert hsr_record["starrail_background"]["video"] == hsr_new
    hsr_plans = {"4.4": {"maint_start_ts": first, "maint_provenance": "official"}}
    assert maintenance._observed_background_version(GAMES["starrail"], hsr_record, hsr_plans, first + 60)[0] == "4.4"
    # A launcher-webstatic slot is also a legal Star Rail candidate (both hosts allowed).
    hsr_web = "https://launcher-webstatic.hoyoverse.com/launcher-public/2026/07/09/phase2.webm"
    assert maintenance._hoyoplay_background_observation(
        hsr_record, hsr_entries + [{"video": hsr_new}, {"video": hsr_web}], first + 120, key="starrail")
    assert maintenance._observed_background_version(GAMES["starrail"], hsr_record, hsr_plans, first + 120)


def test_genshin_mid_update_launcher_change_posts_silent_background_card():
    """Full-runner wiring for Genshin: a mid-patch launcher slot posts the silent
    `New Dynamic Background` card without touching the delivered maintenance card."""
    start, first = GI_START, GI_START + 20 * 86400
    old = GI_VIDEO
    new = "https://launcher-webstatic.hoyoverse.com/launcher-public/2026/11/23/midpatch.webm"
    gid = GAMES["genshin"].launcher["game_id"]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = _gi_ctx(path, now=first)
        record = ctx.state.maintenance_record("genshin")
        record.update(seeded_at=start - 1000, versions={"7.2": {"maintenance": {
            "status": "posted", "posted_at": start, "ts": start, "message_id": "old", "media_url": old,
            "media_tier": 1}}})
        ctx.fetcher = _Fetcher(available={old, new})
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "phase-two")])
        _run(ctx, {gid: [{"video": old}]})     # baseline seeds; nothing posts
        assert not ctx.webhook.sends and not ctx.webhook.edits
        ctx.now += 60
        _run(ctx, {gid: [{"video": new}]})
        assert len(ctx.webhook.sends) == 1 and not ctx.webhook.edits
        assert _gallery_urls(ctx.webhook.sends[0]) == [new]
        assert "New Dynamic Background" in _flat(ctx.webhook.sends[0])
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        assert record["versions"]["7.2"]["maintenance"]["media_url"] == old
        ctx.state = type(ctx.state).load(path)
        _run(ctx, {gid: [{"video": new}]})
        assert len(ctx.webhook.sends) == 1 and not ctx.webhook.edits


def test_zzz_detected_still_image_is_tracked_without_dynamic_notification():
    start, first = 1800000000, 1800000000 + 20 * 86400
    old = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/10/19/old.webp"
    new = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/09/ec930c54619b8284230739491e6fdc0a_8103163892211065846.webp"
    plans = {"3.3": {"maint_start_ts": start, "maint_provenance": "official"}}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=first, ONLY="maintenance")
        record = ctx.state.maintenance_record("zzz")
        record.update(seeded_at=start - 1, versions={"3.3": {"maintenance": {"status": "posted", "media_url": old}}})
        assert maintenance._zzz_background_observation(record, [{"background": old}], first - 60)
        assert maintenance._zzz_background_observation(record, [{"background": new}], first)
        ctx.fetcher = _Fetcher(available={new})
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "phase-two")])
        asyncio.run(maintenance._send_observed_background(ctx, GAMES["zzz"], record, plans, HOOK,
                                                         ephemeral=False, verified_cache={}))
        assert not ctx.webhook.sends and not ctx.webhook.edits
        assert record["zzz_background"]["seen"] == [old, new]
        assert "observed_background_posts" not in record


def test_endfield_archived_snapshots_replay_hash_alias_and_identified_video_change():
    # Public archive at e0dc312f79aceac4644f822f4cfd8a3643b65e3d; timings below
    # simulate an active poll, not the sparse archive's observation intervals.
    snapshots = json.loads((ROOT / "tests/fixtures/launcher/endfield_archive_snapshots.json").read_text())
    rows = [launcher_mod.parse_gryphline_main_background(row["rsp"]) for row in snapshots]
    assert rows[0]["image"] != rows[1]["image"]
    assert rows[0]["image_md5"] == rows[1]["image_md5"] == "31e4e9b08bfd50566e02c95ec76b39f6"
    record = {}
    now = 1800000000
    assert maintenance._endfield_background_observation(record, rows[0], now)
    assert maintenance._endfield_background_observation(record, rows[1], now + 60)
    assert record["endfield_background"]["first_seen"] == now  # no new event
    assert record["endfield_background"]["snapshot_image"] == rows[1]["image"]
    assert not maintenance._endfield_background_observation(record, rows[1], now + 120)
    assert rows[2]["image"] == rows[3]["image"]
    assert rows[2]["video"].endswith("96b543cae04aaf6fe69e795c86602536.mp4")
    assert rows[3]["video"].endswith("3e785e7fd09b13750d20b4c2e2f1fda0.mp4")
    start = now - 20 * 86400
    version = "name:Sanctuary of Ink"
    plans = {version: {"maint_start_ts": start, "maint_provenance": "official"}}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=now, ONLY="maintenance")
        rec = ctx.state.maintenance_record("endfield")
        rec.update(seeded_at=start - 10, versions={version: {"maintenance": {
            "status": "posted", "media_url": rows[2]["video"], "media_tier": 1}}})
        assert maintenance._endfield_background_observation(rec, rows[2], now - 60)
        assert maintenance._endfield_background_observation(rec, rows[3], now)
        ctx.fetcher = _Fetcher(available={rows[3]["video"]})
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "phase-two")])
        asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"], rec, plans, HOOK,
                                                         ephemeral=False, verified_cache={}))
        assert len(ctx.webhook.sends) == 1 and not ctx.webhook.edits
        assert _gallery_urls(ctx.webhook.sends[0]) == [rows[3]["video"]]
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        assert rec["versions"][version]["maintenance"]["media_url"] == rows[2]["video"]
        ctx.state = type(ctx.state).load(Path(tmp) / "state.json")
        asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"],
                    ctx.state.maintenance_record("endfield"), plans, HOOK, ephemeral=False, verified_cache={}))
        assert len(ctx.webhook.sends) == 1


def test_endfield_new_image_with_unchanged_video_is_tracked_without_dynamic_post():
    start, now = 1800000000, 1800000000 + 20 * 86400
    base = "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/"
    video = base + "aa/bb/" + "aabb" + "1" * 28 + ".mp4"
    old = base + "cc/dd/" + "ccdd" + "2" * 28 + ".webp"
    new = base + "ee/ff/" + "eeff" + "3" * 28 + ".webp"
    version = "name:Sanctuary of Ink"
    plans = {version: {"maint_start_ts": start, "maint_provenance": "official"}}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=now, ONLY="maintenance")
        record = ctx.state.maintenance_record("endfield")
        record.update(seeded_at=start - 100, versions={version: {"maintenance": {
            "status": "posted", "media_url": video, "media_tier": 1}}})
        assert maintenance._endfield_background_observation(record, {"video": video, "image": old}, now - 60)
        assert maintenance._endfield_background_observation(record, {"video": video, "image": new}, now)
        assert record["endfield_background"]["video"] == video
        assert record["endfield_background"]["image"] == new
        assert record["endfield_background"]["first_seen"] == now - 60
        ctx.fetcher = _Fetcher(available={new})
        ctx.fetcher.verify_media = AsyncMock(side_effect=AssertionError("cover-only change must not preflight"))
        ctx.webhook = ScriptedWebhook([], [])
        asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"], record, plans, HOOK,
                                                         ephemeral=False, verified_cache={}))
        assert not ctx.webhook.sends and not ctx.webhook.edits
        assert not maintenance._endfield_background_observation(record, {"video": video, "image": new}, now + 1)
        assert maintenance._endfield_background_observation(record, {"video": video, "image": old}, now + 2)
        assert record["endfield_background"]["first_seen"] == now - 60
        assert new in record["endfield_background"]["history"]
        assert record["endfield_background"]["image"] == old
        ctx.fetcher.verify_media.assert_not_awaited()


def test_endfield_observed_background_inference_and_ambiguous_replay_hold():
    start = 1800000000
    first = start + 20 * 86400
    video = ("https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/"
             "YDUTE5gscDZ229CW/3e/78/3e785e7fd09b13750d20b4c2e2f1fda0.mp4")
    version = "name:Sanctuary of Ink"
    plans = {version: {"maint_start_ts": start, "maint_provenance": "official"}}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=first, ONLY="maintenance")
        ctx.fetcher = _Fetcher(available={video})
        ctx.webhook = ScriptedWebhook([], [SendResult(False, 500, ambiguous=True)])
        rec = ctx.state.maintenance_record("endfield")
        rec.update(seeded_at=start - 100, versions={version: {"maintenance": {"status": "posted"}}},
                   endfield_background={"video": video, "first_seen": first, "previous_seen": first - 3600})
        assert maintenance._observed_background_version(GAMES["endfield"], rec, plans, first)[0] == version
        asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"], rec, plans, HOOK,
                                                         ephemeral=False, verified_cache={}))
        assert len(ctx.webhook.sends) == 1 and next(iter(rec["observed_background_posts"].values()))["status"] == "ambiguous"
        assert "New Dynamic Background" in _flat(ctx.webhook.sends[0])
        assert "version associated from timing, phase not confirmed" not in _flat(ctx.webhook.sends[0])
        assert "Phase 2 Dynamic Background" not in _flat(ctx.webhook.sends[0])
        assert _gallery_urls(ctx.webhook.sends[0]) == [video]
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        ctx.state = type(ctx.state).load(Path(tmp) / "state.json")
        rec = ctx.state.maintenance_record("endfield")
        asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"], rec, plans, HOOK,
                                                         ephemeral=False, verified_cache={}))
        assert len(ctx.webhook.sends) == 1
        rec["endfield_background"]["video"] = video.replace("3e/78", "3e/79")
        assert maintenance._observed_background_version(GAMES["endfield"], rec, plans, first) is None


def test_nte_mid_update_change_runs_through_maintenance_planner_once():
    start = 1800000000
    first = start + 20 * 86400
    a, b = "a" * 64, "b" * 64
    base = "https://peebify.net/launcher/wallpaper/neverness-to-everness/wallpaper-custom.mp4?v="

    class Fetcher(_Fetcher):
        digest = a

        async def get_json(self, url, **kw):
            row = {"backgroundFile": base + self.digest[:8], "backgroundFileType": "video",
                   "backgroundFileHash": self.digest}
            return {**row, "backgrounds": [dict(row)]}

        async def verify_nte_feed_video(self, url, digest):
            return digest == b

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, now=first, ONLY="maintenance", MAINTENANCE_GAMES="nte",
                       DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK)
        ctx.games, ctx.items["nte"], ctx.fetcher = [GAMES["nte"]], [], Fetcher()
        ctx.state.schedule_records("nte")["1.6"] = {
            "status": "posted", "data": {"version": "1.6", "maint_start_ts": start},
            "prov": {"maint_start_ts": [50, 1]}}
        rec = ctx.state.maintenance_record("nte")
        rec.update(seeded_at=start - 1000, versions={"1.6": {"maintenance": {
            "status": "posted", "posted_at": start, "ts": start, "message_id": "old"}}})
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "new")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends
        ctx.fetcher.digest, ctx.now = b, first + 60
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends  # NTE does not participate in phase-two detection
        ctx.state = type(ctx.state).load(path)
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends



def test_zzz_concurrent_launcher_videos_initial_posts_and_single_feed_fallback():
    first = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/first.webm"
    second = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/second.webm"
    gid = GAMES["zzz"].launcher["game_id"]
    entries = [{"video": first, "links": []}, {"video": second, "links": []}]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        seed = _phase2_ctx(path, GI_PRE - 3600, GI_PRE)
        seed.overrides = {}
        seed.fetcher = _Fetcher(available={first, second})
        _run(seed, {gid: entries})
        seed.state.save()
        ctx = _phase2_ctx(path, GI_PRE + 60, GI_PRE)
        ctx.overrides = {}
        ctx.fetcher = _Fetcher(available={first, second})
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "pre-msg")])
        _run(ctx, {gid: entries})
        assert not ctx.errors and _gallery_urls(ctx.webhook.sends[0]) == [first, second]
        assert _vstate(ctx, "zzz", "7.2")["phase2"]["status"] == "included"
        ctx.state.save()
        replay = _phase2_ctx(path, GI_PRE + 120, GI_PRE)
        replay.overrides = {}
        replay.fetcher = _Fetcher(available={first, second})
        replay.webhook = ScriptedWebhook([])
        _run(replay, {gid: entries})
        assert not replay.webhook.sends and not replay.webhook.edits
        maint = _phase2_ctx(path, GI_START + 60, GI_PRE)
        maint.overrides = {}
        maint.fetcher = _Fetcher(available={first, second})
        maint.webhook = ScriptedWebhook([], [SendResult(True, 200, "maint-msg")])
        _run(maint, {gid: entries})
        assert _gallery_urls(maint.webhook.sends[0]) == [first, second]
    ctx = type("Ctx", (), {"versions": {"zzz": {"pre": "7.2"}}, "now": GI_PRE + 60,
                            "fetcher": _Fetcher(available={first, second})})()
    plan = {"preinstall_ts": GI_PRE, "maint_start_ts": GI_START}
    async def check():
        choose = maintenance._hoyoplay_concurrent_video
        assert await choose(ctx, GAMES["zzz"], "7.2", plan, first, {gid: entries[:1]}, {}, {}) is None
        bad = [{"video": first, "links": []}, {"video": second, "links": ["https://hoyo.link/v7.1"]}]
        assert await choose(ctx, GAMES["zzz"], "7.2", plan, first, {gid: bad}, {}, {}) is None
        assert await choose(ctx, GAMES["zzz"], "7.2", plan, "https://example.com/other.webm", {gid: entries}, {}, {}) is None
        ctx.fetcher = _Fetcher(available={first})
        assert await choose(ctx, GAMES["zzz"], "7.2", plan, first, {gid: entries}, {}, {}) is None
    asyncio.run(check())


def test_nte_midversion_display_uses_unambiguous_official_version_without_changing_event_identity():
    start = GI_START
    plans = {"1.1": {"maint_start_ts": start - 21 * 86400, "maint_provenance": "official"},
             "1.2": {"maint_start_ts": start + 14 * 86400, "maint_provenance": "official"}}
    assert maintenance._nte_event_version(plans, start) == "1.1"
    assert maintenance._nte_event_version({"1.1": {**plans["1.1"], "timing_hold": 1}}, start) == ""
    assert maintenance._nte_event_version({"1.1": plans["1.1"], "1.2": plans["1.1"]}, start) == ""
    assert maintenance._nte_event_version({"1.1": {**plans["1.1"], "maint_provenance": "estimated"}}, start) == ""
    assert maintenance._nte_event_version({"1.1": {**plans["1.1"], "maint_start_ts": start - 61 * 86400}}, start) == ""
    assert "[NTE - 1.1] Phase 1: Maintenance Started" in _flat(maintenance_payload(GAMES["nte"], "1.1", "maintenance", start_ts=start))
    assert "[NTE] Maintenance Started" in _flat(maintenance_payload(GAMES["nte"], "", "maintenance", start_ts=start,
                                                                   unversioned=True))



def test_endfield_image_only_snapshot_retires_old_video_without_inventing_a_change():
    base = "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/"
    old = base + "96/b5/96b543cae04aaf6fe69e795c86602536.mp4"
    new = base + "1a/ac/1aaccbf685888149b299a1a854d68546.mp4"
    image = base + "b7/c2/b7c23b1626958a976a6140fe27a3621b.webp"
    start = 1795568400
    version = "name:Meeting You in the World o'Shrooms"
    plans = {version: {"maint_start_ts": start, "maint_provenance": "official"}}
    art = {version[5:]: {"article_id": "0740", "artwork": image}}
    record = {}
    assert maintenance._endfield_background_observation(record, {"video": old, "image": image}, start - 60)
    # Unavailable is not evidence of a removal.
    assert not maintenance._endfield_background_observation(record, None, start - 30)
    assert record["endfield_background"]["snapshot_video"] == old
    assert maintenance._endfield_background_observation(record, {"video": "", "image": image}, start)
    memo = record["endfield_background"]
    assert memo["snapshot_video"] == "" and memo["last_seen"] == start
    assert old in memo["history"] and not memo.get("video") and not memo.get("owner")
    assert not maintenance._endfield_background_owner(record, plans, art, start)
    assert not maintenance._observed_background_version(GAMES["endfield"], record, plans, start)
    assert maintenance._endfield_background_observation(record, {"video": old, "image": image}, start + 1)
    assert record["endfield_background"]["reused"]
    assert not maintenance._endfield_background_owner(record, plans, art, start + 1)
    assert maintenance._endfield_background_observation(record, {"video": "", "image": image}, start + 2)
    assert maintenance._endfield_background_observation(record, {"video": new, "image": image}, start + 3)
    assert not record["endfield_background"]["reused"]
    assert maintenance._endfield_background_owner(record, plans, art, start + 3)



def test_endfield_bound_program_uses_linked_launcher_art_and_observed_video():
    import copy

    base = "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/"
    old = base + "96/b5/96b543cae04aaf6fe69e795c86602536.mp4"
    video = base + "1a/ac/1aaccbf685888149b299a1a854d68546.mp4"
    art = base + "b7/c2/b7c23b1626958a976a6140fe27a3621b.webp"
    name, ver, start = "Meeting You in the World o'Shrooms", "program:1795260600", 1795568400
    receipt = {"name": name, "announcement_url": "https://x.com/AKEndfield/status/2122162758519025850",
               "notice_url": "https://endfield.gryphline.com/en-us/news/3835",
               "proof_url": "https://www.youtube.com/live/7YZ4VIUwn5c"}
    plan = {"maint_start_ts": start, "maint_provenance": "official", "endfield_bound_name": name,
            "endfield_link_evidence": receipt, "override": {}}
    linked = {name: {"article_id": "0740", "artwork": art}}
    assert maintenance._endfield_launch_name(ver, plan) == name
    for bad in ({**plan, "endfield_link_evidence": None},
                {**plan, "endfield_bound_name": "Other"},
                {**plan, "endfield_link_evidence": {**receipt, "notice_url": "https://evil.example/news/3835"}}):
        assert not maintenance._endfield_launch_name(ver, bad)
    # A numeric record identity unlocks the same receipt-checked association.
    numeric = "2.0"
    assert maintenance._endfield_launch_name(numeric, plan) == name
    assert not maintenance._endfield_launch_name(numeric, {**plan, "endfield_link_evidence": None})
    assert not maintenance._endfield_launch_name(numeric, {**plan, "endfield_bound_name": "Other"})
    assert not maintenance._endfield_launch_name("nonsense", plan)
    record = {}
    assert maintenance._endfield_background_observation(record, {"video": old, "image": art}, start - 60)
    assert maintenance._endfield_background_observation(record, {"video": video, "image": art}, start + 1)
    assert not maintenance._endfield_background_owner(copy.deepcopy(record), {ver: {**plan, "endfield_link_evidence": None}}, linked, start + 1)
    assert not maintenance._endfield_background_owner(copy.deepcopy(record), {ver: plan, "name:" + name: plan}, linked, start + 1)
    assert maintenance._endfield_background_owner(record, {ver: plan}, linked, start + 1)
    assert record["endfield_background"]["owner"] == ver

    async def exercise():
        ctx = type("Context", (), {"fetcher": _Fetcher(available={art, video}), "now": start + 1,
                                   "versions": {"endfield": {}}})()
        async def get_art():
            return linked
        tier, url = await maintenance.resolve_launch_media(ctx, GAMES["endfield"], ver, plan, {},
            basic_info={}, program_pins={}, versions_state={}, get_endfield_art=get_art)
        assert (tier, url) == (2, art)
        no_receipt = {**plan, "endfield_link_evidence": None}
        tier, url = await maintenance.resolve_launch_media(ctx, GAMES["endfield"], ver, no_receipt, {},
            basic_info={}, program_pins={}, versions_state={}, get_endfield_art=get_art)
        assert (tier, url) == (5, None)
        with_video = {**plan, "endfield_observed_background": record["endfield_background"]}
        tier, url = await maintenance.resolve_launch_media(ctx, GAMES["endfield"], ver, with_video, {},
            basic_info={}, program_pins={}, versions_state={}, get_endfield_art=get_art)
        assert (tier, url) == (1, video)
    asyncio.run(exercise())



def test_endfield_bound_program_runtime_upgrades_existing_card_without_reposting():
    response, art, _, _ = _endfield_launcher_archive_fixture()
    base = "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/"
    old = base + "96/b5/96b543cae04aaf6fe69e795c86602536.mp4"
    new = base + "1a/ac/1aaccbf685888149b299a1a854d68546.mp4"
    start, ver, name = 1795568400, "program:1795260600", "Meeting You in the World o'Shrooms"
    receipt = {"name": name, "announcement_url": "https://x.com/AKEndfield/status/2122162758519025850",
               "notice_url": "https://endfield.gryphline.com/en-us/news/3835",
               "proof_url": "https://www.youtube.com/live/7YZ4VIUwn5c"}
    class Fetcher(_Fetcher):
        def __init__(self):
            super().__init__(available={art, old, new})
            self.video = old
        async def post_json_readonly(self, endpoint, **kwargs):
            kinds = [row["kind"] for row in kwargs["payload"]["proxy_reqs"]]
            assert endpoint == launcher_mod.GRYPHLINE_WEB_PROXY
            if kinds == ["get_main_bg_image"]:
                return {"proxy_rsps": [{"kind": kinds[0], "get_main_bg_image_rsp": {
                    "main_bg_image": {"url": art, "video_url": self.video}}}]}
            assert kinds == ["get_banner", "get_announcement"]
            return response
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=start - 3600, ONLY="maintenance",
                       MAINTENANCE_GAMES="endfield", DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD=HOOK)
        ctx.games, ctx.items["endfield"], ctx.fetcher = [GAMES["endfield"]], [], Fetcher()
        ctx.state.schedule_records("endfield")[ver] = {
            "status": "posted", "data": {"version": ver, "maint_start_ts": start,
                "maint_end_ts": start + 3600, "endfield_bound_name": name, "endfield_link_evidence": receipt},
            "prov": {"maint_start_ts": [50, 1], "maint_end_ts": [50, 1]}}
        asyncio.run(maintenance.run(ctx))
        records = ctx.state.schedule_records("endfield")
        conflict = {ver: {"endfield_bound_name": "Other", "endfield_link_evidence": receipt}}
        plans = maintenance.resolve_version_plans(GAMES["endfield"], records, [], {}, {}, ctx.now,
                                                   maintenance_versions=conflict)
        assert not plans[ver]["endfield_bound_name"] and not plans[ver]["endfield_link_evidence"]
        ctx.now = start + 1
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "maint")])
        asyncio.run(maintenance.run(ctx))
        rec = ctx.state.maintenance_record("endfield")["versions"][ver]
        assert not ctx.errors and _gallery_urls(ctx.webhook.sends[0]) == [art]
        assert rec["maintenance"]["media_tier"] == 2
        ctx.state = type(ctx.state).load(Path(tmp) / "state.json")
        ctx.fetcher.video = new
        ctx.now += 60
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)])
        asyncio.run(maintenance.run(ctx))
        rec = ctx.state.maintenance_record("endfield")["versions"][ver]
        assert not ctx.errors and not ctx.webhook.sends and len(ctx.webhook.edits) == 1
        mid, payload = ctx.webhook.edits[0]
        assert mid == "maint" and _gallery_urls(payload) == [art, new]
        assert "version unconfirmed" in _flat(payload) and rec["maintenance"]["media_inferred"]
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits


def test_nte_still_feed_hash_and_inferred_owner_safety():
    import hashlib

    from gamexpress.sources import nte_launcher

    video_base = "https://peebify.net/launcher/wallpaper/neverness-to-everness/wallpaper-custom.mp4?v="
    image_base = "https://peebify.net/launcher/wallpaper/neverness-to-everness/static-custom.webp?v="
    def feed(video_hash, image_hash):
        row = {"backgroundFile": video_base + video_hash[:8], "backgroundFileType": "video",
               "backgroundFileHash": video_hash, "staticFile": image_base + image_hash[:8],
               "staticFileType": "image", "staticFileHash": image_hash}
        return {**row, "backgrounds": [dict(row)]}
    va, vb, vc, ia, ib = [hashlib.sha256(x.encode()).hexdigest() for x in ("va", "vb", "vc", "ia", "ib")]
    one, two = nte_launcher.parse_feed(feed(va, ia)), nte_launcher.parse_feed(feed(vb, ib))
    assert one["image_sha256"] == ia and two["image_sha256"] == ib
    malformed = feed(vb, ib)
    malformed["staticFileHash"] = ia
    assert "image" not in nte_launcher.parse_feed(malformed)
    start = 1800000000
    record = {}
    assert maintenance._nte_background_observation(record, one, start - 100)
    assert not record["nte_background"]["image_changed"]
    assert maintenance._nte_background_observation(record, two, start + 1)
    assert record["nte_background"]["image_changed"]
    plans = {"1.6": {"maint_start_ts": start, "maint_provenance": "official"}}
    assert maintenance._nte_background_owner(record, plans, start + 1)

    class F:
        async def verify_nte_feed_video(self, *_):
            return False
        async def verify_nte_feed_image(self, url, digest):
            return url == two["image"] and digest == ib
    async def check():
        ctx = type("Ctx", (), {"now": start + 1, "versions": {}, "fetcher": F()})()
        lock = {}
        tier, url = await maintenance.resolve_launch_media(ctx, GAMES["nte"], "1.6",
            {"nte_observed_background": record["nte_background"]}, lock, basic_info={}, program_pins={}, kuro_media={})
        assert (tier, url) == (2, two["image"])
        assert maintenance._media_inferred(lock, url)
        assert not await maintenance._verify_launch_artwork(ctx.fetcher, url, ctx.now, expected_sha256="0" * 64)
        assert not nte_launcher.valid_image(url.replace("peebify.net", "evil.test"), ib)
    asyncio.run(check())
    assert maintenance._nte_background_observation(record, nte_launcher.parse_feed(feed(vc, ia)), start + 2)
    assert not record["nte_background"]["image_changed"]  # previously seen artwork must not be reassigned


def test_nte_still_full_hash_and_transport_rejection():
    import hashlib

    import gamexpress.http as http

    body = b"RIFF" + bytes(4) + b"WEBP" + bytes(40)
    digest = hashlib.sha256(body).hexdigest()
    url = "https://peebify.net/launcher/wallpaper/neverness-to-everness/static-custom.webp?v=" + digest[:8]
    class Response:
        def __init__(self, data=body, status=200, mime="image/webp", encoding="identity", length=None):
            self.body, self.status, self.content = data, status, self
            self.headers = {"Content-Type": mime, "Content-Encoding": encoding,
                            "Content-Length": str(len(data) if length is None else length)}
        async def __aenter__(self): return self
        async def __aexit__(self, *_): return False
        async def iter_chunked(self, _):
            yield self.body[:3]
            yield self.body[3:]
    class Session:
        def __init__(self): self.response = Response()
        def get(self, _url, **kw):
            assert not kw["allow_redirects"] and kw["headers"]["Accept-Encoding"] == "identity"
            return self.response
    async def check():
        session = Session()
        fetcher = http.Fetcher(session)
        assert await fetcher.verify_nte_feed_image(url, digest)
        for response in (Response(body + b"changed"), Response(status=302), Response(mime="text/html"),
                         Response(encoding="gzip"), Response(length=http.MAX_BYTES + 1),
                         Response(b"not an image"), Response(length=len(body) + 1)):
            session.response = response
            assert not await fetcher.verify_nte_feed_image(url, digest)
        assert not await fetcher.verify_nte_feed_image(url.replace("peebify.net", "evil.test"), digest)
    asyncio.run(check())


def test_endfield_mirror_parsing_hash_and_launch_association():
    import copy
    import hashlib

    import gamexpress.http as http
    from gamexpress.sources import endfield_launcher_mirror as mirror

    raw = b"\x00\x00\x00\x18ftypisom" + b"z" * 80
    digest = hashlib.sha256(raw).hexdigest()
    base = "https://peebify.net/launcher/wallpaper/arknights-endfield/wallpaper_0.mp4?v="
    url = base + digest[:8]
    row = {"backgroundFile": url, "backgroundFileType": "video", "backgroundFileHash": digest}
    feed = {**row, "backgrounds": [dict(row)]}
    assert mirror.parse_feed(feed) == {"video": url, "sha256": digest}
    for bad in ({}, {**feed, "backgrounds": []}, {**feed, "backgrounds": [row, row]},
                {**feed, "backgroundFileHash": "0" * 64},
                {**feed, "backgrounds": [{**row, "backgroundFile": url.replace("peebify.net", "evil.test")}]}):
        assert mirror.parse_feed(bad) is None
    class Response:
        status = 200
        headers = {"Content-Type": "video/mp4", "Content-Length": str(len(raw)), "Content-Encoding": "identity"}
        content = None
        def __init__(self):
            self.content = self
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            return False
        async def iter_chunked(self, _):
            yield raw
    class Session:
        def get(self, target, **kwargs):
            assert target == url and not kwargs["allow_redirects"]
            return Response()
    async def verify():
        fetcher = http.Fetcher(Session())
        assert await fetcher.verify_endfield_feed_video(url, digest)
        assert not await fetcher.verify_endfield_feed_video(url, "0" * 64)
        assert await maintenance._verify_launch_video(fetcher, url, 1, expected_sha256=digest)
        assert not await maintenance._verify_launch_video(fetcher, url, 1, expected_sha256="0" * 64)
    asyncio.run(verify())
    start, ver = 1800000000, "name:Test Update"
    plan = {"maint_start_ts": start, "maint_provenance": "official", "override": {}}
    art = {"Test Update": {"article_id": "1234", "artwork": "https://example.com/art.webp"}}
    old = {"video": base + "a" * 8, "sha256": "a" * 64}
    record = {}
    assert maintenance._endfield_mirror_observation(record, old, start - 60)
    assert not maintenance._endfield_mirror_owner(record, {ver: plan}, art, start - 60)
    assert maintenance._endfield_mirror_observation(record, {"video": url, "sha256": digest}, start + 1)
    for bad_plans, bad_art in (({ver: plan, "name:Other": plan}, art),
                               ({ver: {**plan, "maint_provenance": "estimated"}}, art), ({ver: plan}, {})):
        assert not maintenance._endfield_mirror_owner(copy.deepcopy(record), bad_plans, bad_art, start + 1)
    assert maintenance._endfield_mirror_owner(record, {ver: plan}, art, start + 1)
    assert record["endfield_mirror_background"]["owner"] == ver
    async def selection():
        class Fetcher:
            async def verify_media(self, target):
                return False
            async def verify_endfield_feed_video(self, target, expected):
                return target == url and expected == digest
        ctx = type("Context", (), {"fetcher": Fetcher(), "now": start + 1, "versions": {"endfield": {}}})()
        state = {}
        tier, selected = await maintenance.resolve_launch_media(ctx, GAMES["endfield"], ver,
            {**plan, "endfield_observed_background": record["endfield_mirror_background"]}, state,
            basic_info={}, program_pins={}, versions_state={})
        assert (tier, selected) == (1, url)
        assert state["launch_media"]["video_meta"]["hash"] == digest
        # A publisher candidate is ranked first, but a failed probe must allow
        # a separately associated and hash-verified mirror candidate.
        publisher = "https://gl-utils-public.hg-cdn.com/unavailable.mp4"
        both = {**plan, "endfield_observed_background": {"owner": ver, "video": publisher},
                "endfield_mirror_background": record["endfield_mirror_background"]}
        state = {}
        tier, selected = await maintenance.resolve_launch_media(ctx, GAMES["endfield"], ver, both, state,
            basic_info={}, program_pins={}, versions_state={})
        assert (tier, selected) == (1, url) and state["launch_media"]["video_meta"]["hash"] == digest
    asyncio.run(selection())
    assert maintenance._endfield_mirror_observation(record, old, start + 2)
    assert record["endfield_mirror_background"]["reused"]
    assert not maintenance._endfield_mirror_owner(record, {ver: plan}, art, start + 2)


def test_endfield_mirror_midversion_change_uses_verified_baseline_and_no_replay():
    start, now = 1800000000, 1800000000 + 20 * 86400
    base = "https://peebify.net/launcher/wallpaper/arknights-endfield/wallpaper_0.mp4?v="
    old, new = "a" * 64, "b" * 64
    version = "name:Test Update"
    plan = {"maint_start_ts": start, "maint_provenance": "official"}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=now, ONLY="maintenance")
        class Fetcher:
            async def verify_endfield_feed_video(self, url, digest):
                return url == base + new[:8] and digest == new
        ctx.fetcher = Fetcher()
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="new-media")])
        record = ctx.state.maintenance_record("endfield")
        record.update(seeded_at=start - 60, versions={version: {
            "maintenance": {"status": "posted", "media_url": base + old[:8], "media_tier": 1},
            "launch_media": {"video": base + old[:8], "video_meta": {"hash": old}}}})
        assert maintenance._endfield_mirror_observation(record, {"video": base + old[:8], "sha256": old}, now - 60)
        assert maintenance._endfield_mirror_observation(record, {"video": base + new[:8], "sha256": new}, now)
        plans = {version: plan}
        assert maintenance._observed_background_version(GAMES["endfield"], record, plans, now, mirror=True)
        asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"], record, plans, HOOK,
            ephemeral=False, verified_cache={}, mirror=True))
        assert len(ctx.webhook.sends) == 1 and not ctx.webhook.edits
        # The mid-version change inside the owning window with a locked phase-1
        # video is the version's second phase: the numbered Phase 2 card.
        assert "New Dynamic Background" in _flat(ctx.webhook.sends[0])
        assert _gallery_urls(ctx.webhook.sends[0]) == [base + new[:8]]
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        assert record["versions"][version]["phase2"]["status"] == "posted"
        asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"], record, plans, HOOK,
            ephemeral=False, verified_cache={}, mirror=True))
        assert len(ctx.webhook.sends) == 1
        record["versions"][version]["launch_media"]["video"] = "https://example.com/official.mp4"
        assert not maintenance._observed_background_version(GAMES["endfield"], record, plans, now, mirror=True)


def test_endfield_mirror_real_runner_outage_hash_failure_and_peer_replay():
    start, now = 1800000000, 1800000000 + 20 * 86400
    version, a, b = "name:Test Update", "a" * 64, "b" * 64
    base = "https://peebify.net/launcher/wallpaper/arknights-endfield/wallpaper_0.mp4?v="
    class Fetcher(_Fetcher):
        digest, good = a, False
        async def get_json(self, url, **kwargs):
            if self.digest is None:
                return None
            row = {"backgroundFile": base + self.digest[:8], "backgroundFileType": "video",
                   "backgroundFileHash": self.digest}
            return {**row, "backgrounds": [dict(row)]}
        async def verify_endfield_feed_video(self, url, digest):
            return self.good and url == base + b[:8] and digest == b
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, now=now, ONLY="maintenance", MAINTENANCE_GAMES="endfield",
                       DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD=HOOK)
        ctx.games, ctx.items["endfield"], ctx.fetcher = [GAMES["endfield"]], [], Fetcher()
        ctx.state.schedule_records("endfield")[version] = {
            "status": "posted", "data": {"version": version, "maint_start_ts": start},
            "prov": {"maint_start_ts": [50, 1]}}
        rec = ctx.state.maintenance_record("endfield")
        rec.update(seeded_at=start - 1000, versions={version: {
            "maintenance": {"status": "posted", "posted_at": start, "ts": start,
                            "message_id": "old", "media_url": base + a[:8], "media_tier": 1},
            "launch_media": {"video": base + a[:8], "video_meta": {"hash": a}}}})
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "new")])
        with patch.object(launcher_mod, "gryphline_main_background", new=AsyncMock(return_value=None)):
            asyncio.run(maintenance.run(ctx))  # first sighting only
            assert not ctx.webhook.sends
            ctx.fetcher.digest, ctx.now = b, now + 60
            asyncio.run(maintenance.run(ctx))  # bad digest verification
            assert not ctx.webhook.sends
            ctx.fetcher.digest, ctx.fetcher.good = None, True
            asyncio.run(maintenance.run(ctx))  # no stale candidate on failed feed
            assert not ctx.webhook.sends
            ctx.fetcher.digest = b
            asyncio.run(maintenance.run(ctx))
            assert len(ctx.webhook.sends) == 1 and _gallery_urls(ctx.webhook.sends[0]) == [base + b[:8]]
            assert "New Dynamic Background" in _flat(ctx.webhook.sends[0])
            assert "Phase 2" not in _flat(ctx.webhook.sends[0])
            ctx.state = type(ctx.state).load(path)
            asyncio.run(maintenance.run(ctx))
            assert len(ctx.webhook.sends) == 1
            peer = type(ctx.state).load(Path(tmp) / "peer.json")
            peer.merge_peer(ctx.state.data, include_maintenance=True)
            assert peer.maintenance_record("endfield")["observed_background_posts"] == \
                   ctx.state.maintenance_record("endfield")["observed_background_posts"]

def test_four_game_future_version_quiet_runner_waits_for_evidence_then_posts_live_once():
    """No banner refresh, elapsed estimate, or empty gateway answer is a reopening.

    Constructed version 10.0 cases exercise the actual Feature 4 runner; external
    media/status/transport boundaries are mocked, not real Discord or live APIs.
    """
    start, now = 1800000000, 1800000000 + 6 * 3600
    for key in ("genshin", "starrail", "wuwa", "zzz"):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            ctx = make_ctx(path, now=now, ONLY="maintenance", MAINTENANCE_GAMES=key,
                           **{f"DISCORD_WEBHOOK_MAINTENANCE_{key.upper()}": HOOK})
            ctx.games = [GAMES[key]]
            ctx.versions = {key: {"live": "10.0", "live_tag": "10.0.0"}}
            ctx.items = {key: []}
            ctx.fetcher = _Fetcher()
            ctx.state.schedule_records(key)["10.0"] = {
                "status": "posted", "data": {"version": "10.0", "maint_start_ts": start,
                    "maint_end_ts": start + 5 * 3600, "banners": {"phase1": ["Alpha"]}},
                "prov": {"maint_start_ts": [50, start - 86400], "maint_end_ts": [50, start - 86400]}}
            rec = ctx.state.maintenance_record(key)
            rec.update(seeded_at=start - 86400, versions={"10.0": {
                "preload": {"status": "seeded", "ts": start - 86400},
                "maintenance": {"status": "posted", "ts": start, "posted_at": start,
                    "end_ts": start + 5 * 3600, "provenance": "official", "message_id": "maint-original",
                    "media_tier": 5, "media_url": ""}}})
            ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [SendResult(True, 200, "live-new")])
            with (patch.object(launcher_mod, "hoyoplay_basic_info", AsyncMock(return_value={})),
                  patch.object(launcher_mod, "hoyoplay_maintenance_status", AsyncMock(return_value=False)),
                  patch.object(maintenance.kuro, "live_notice_ts", AsyncMock(return_value=None)),
                  patch.object(maintenance.kuro, "launcher_media", AsyncMock(return_value={})),
                  patch.object(maintenance, "resolve_launch_media", AsyncMock(return_value=(5, None)))):
                asyncio.run(maintenance.run(ctx))
                assert not ctx.webhook.sends and not ctx.webhook.edits, key
                ctx.state.save()
                ctx.state = type(ctx.state).load(path)
                ctx.now += 300
                asyncio.run(maintenance.run(ctx))
                assert not ctx.webhook.sends and not ctx.webhook.edits, key
                assert "live" not in ctx.state.maintenance_record(key)["versions"]["10.0"], key
                ctx.items[key] = [Item("kuro" if key == "wuwa" else "hoyolab", key, "completion",
                    "https://example.com/official-completion", "Version 10.0 Update Maintenance Completed",
                    "The Version 10.0 update maintenance has been completed.", ctx.now)]
                asyncio.run(maintenance.run(ctx))
                assert len(ctx.webhook.sends) == 1 and "Servers Live" in _flat(ctx.webhook.sends[0]), key
                assert validate_payload(ctx.webhook.sends[0]) == [], key
                state = ctx.state.maintenance_record(key)["versions"]["10.0"]
                assert state["live"]["message_id"] == "live-new" and state["live"]["provenance"] == "official", key
                assert len(ctx.webhook.edits) == 1 and ctx.webhook.edits[0][0] == "maint-original", key
                assert state["maintenance"]["end_actual"] is True, key
                ctx.state.save()
                ctx.state = type(ctx.state).load(path)
                asyncio.run(maintenance.run(ctx))
                assert len(ctx.webhook.sends) == 1 and len(ctx.webhook.edits) == 1, key
                assert not ctx.errors and not ctx.warnings, key



def _availability_notice(game="genshin", published=1797217806):
    # Reconstruction of the relevant wording/metadata, not a raw API capture.
    return Item("kuro" if game == "wuwa" else "hoyolab", game, "47787792",
                "https://www.hoyolab.com/article/47787792", "Version 7.3 Update Maintenance Preview",
                "Pre-installation is now available.\nUpdate maintenance begins on 2026/12/16 06:00 (UTC+8) "
                "and is estimated to take 5 hours.", published)


def test_publication_availability_never_becomes_an_exact_clock():
    from copy import deepcopy

    from gamexpress.cards import maintenance_block

    pub, observed = 1797217806, 1797217245
    for key in ("genshin", "starrail", "zzz", "wuwa"):
        game = GAMES[key]
        for shifted in (pub, pub + 60):
            notice = _availability_notice(key, shifted)
            extract = schedule.extract(game, notice)
            assert extract and "preinstall_ts" not in extract.fields, key
            assert extract.fields["preinstall_announced_ts"] == shifted
            record = {"data": {"version": "7.3", "preinstall_ts": shifted},
                      "prov": {"preinstall_ts": [50, shifted]}, "preinstall_offset_h": 42.832}
            data = schedule.merge(game, "7.3", [extract], record, {},
                                  {"pre": "7.3", "observed_preinstall_ts": observed}, pub + 120)
            assert data["preinstall_ts"] == observed and data["preinstall_observed"] is True
            assert "preinstall_offset_h" not in record
            assert "observed available; exact start unconfirmed" not in maintenance_block(game, data)
            assert f"<t:{observed}:F>" in maintenance_block(game, data)
            record["data"] = data
            retained = deepcopy(record)
            again = schedule.merge(game, "7.3", [], record, {}, {"pre": "7.3"}, pub + 600)
            assert again["preinstall_ts"] == observed
            assert schedule.observed_lead_h({"a": retained, "b": retained, "c": retained}) is None
            plans = maintenance.resolve_version_plans(game, {"7.3": retained}, [], {"pre": "7.3"}, {}, pub + 600,
                        maintenance_versions={"7.3": {"observed_preinstall_ts": observed}})
            assert plans["7.3"]["preinstall_ts"] == observed
            assert plans["7.3"]["preinstall_provenance"] == "observed"


def test_publication_repair_is_one_bounded_patch_and_preserves_receipts():
    from copy import deepcopy

    pub, observed = 1797217806, 1797217245
    for age, status, attempts in ((1800, "posted", 0), (12 * 3600 + 1, "posted", 0),
                                   (1800, "seeded", 0), (1800, "ambiguous", 0), (1800, "posted", 3)):
        with tempfile.TemporaryDirectory() as d:
            ctx = _gi_ctx(Path(d) / "state.json", observed + age)
            art = "https://pbs.twimg.com/media/launch73.jpg?name=orig"
            ctx.fetcher = _Fetcher(available=[art])
            ctx.versions["genshin"] = {"live": "7.2", "pre": "7.3"}
            ctx.state.schedule_records("genshin")["7.3"] = {
                "status": "posted", "data": {"version": "7.3", "preinstall_ts": pub},
                "prov": {"preinstall_ts": [50, pub]}}
            ctx.items["genshin"] = [_availability_notice()]
            rec = ctx.state.maintenance_record("genshin")
            entry = {"status": status, "ts": pub, "posted_at": observed, "message_id": "original",
                     "provenance": "official", "media_tier": 4, "media_url": art, "timing_edit_count": 1,
                     "timing_edit_attempts": attempts, "edit_count": 0}
            rec.update(seeded_at=observed - 3600, versions={"7.3": {
                "observed_preinstall_ts": observed, "preload": deepcopy(entry)}})
            ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
            _run(ctx)
            state = _vstate(ctx, ver="7.3")
            assert not ctx.webhook.sends
            if age <= 12 * 3600 and status == "posted" and attempts < 3:
                assert len(ctx.webhook.edits) == 1
                message_id, payload = ctx.webhook.edits[0]
                assert message_id == "original"
                blob = _flat(payload)
                assert f"<t:{observed}:f>" in blob and f"<t:{pub}:f>" not in blob
                assert "Observed available in launcher — official start time not published" not in blob
                # PATCH preserves the mention rendering; it cannot notify or POST.
                assert state["preload"]["provenance"] == "observed"
                assert state["preload"]["timing_edit_count"] == 2
                assert state["preload"]["posted_at"] == observed
                assert state["preload"]["message_id"] == "original"
                assert state["preload"]["edit_count"] == 0
                assert _gallery_urls(payload) == [art]
                assert state["preload"]["media_tier"] == 4 and state["preload"]["media_url"] == art
                ctx.state.save()
                ctx.state = type(ctx.state).load(Path(d) / "state.json")
                ctx.items["genshin"] = []
                _run(ctx)
                assert len(ctx.webhook.edits) == 1 and not ctx.webhook.sends
                assert _vstate(ctx, ver="7.3")["preload"]["ts"] == observed
            else:
                assert not ctx.webhook.edits
                assert state["preload"] == entry


def test_notice_only_availability_and_explicit_clock_authority():
    from copy import deepcopy

    pub = 1797217806
    game = GAMES["genshin"]
    notice = _availability_notice()
    plans = maintenance.resolve_version_plans(game, {}, [notice], {}, {}, pub + 60)
    assert plans["7.3"]["preinstall_ts"] == pub
    assert plans["7.3"]["preinstall_observed"] is True
    assert plans["7.3"]["preinstall_source"] == "official notice observation"
    for ts, rank in ((pub - 600, 50), (pub, 100)):
        rec = {"data": {"preinstall_ts": ts}, "prov": {"preinstall_ts": [rank, pub]}}
        data = schedule.merge(game, "7.3", [schedule.extract(game, notice)], rec, {}, {}, pub + 60)
        assert data["preinstall_ts"] == ts and not data.get("preinstall_observed")
    explicit = deepcopy(notice)
    explicit.text += "\nPre-installation opens on 2026/12/14 11:00 (UTC+8)."
    exact = schedule.extract(game, explicit)
    assert exact.fields["preinstall_ts"] == pub - 606
    rec = {"data": {"preinstall_ts": pub, "preinstall_observed": True}, "prov": {"preinstall_ts": [15, pub]}}
    data = schedule.merge(game, "7.3", [exact], rec, {}, {"pre": "7.3"}, pub + 60)
    assert data["preinstall_ts"] == pub - 606 and not data.get("preinstall_observed")
    assert data["preinstall_clock_explicit"] is True
    rec["data"] = data
    overridden = schedule.merge(game, "7.3", [], rec, {"preinstall_ts": pub - 1200}, {}, pub + 120)
    assert overridden["preinstall_ts"] == pub - 1200 and not overridden.get("preinstall_observed")
    # Even an exact clock equal to publication survives after the fresh notice leaves intake.
    same_clock = {"data": {"preinstall_ts": pub, "preinstall_clock_explicit": True},
                  "prov": {"preinstall_ts": [50, pub]}}
    plans = maintenance.resolve_version_plans(game, {"7.3": same_clock}, [], {}, {}, pub + 600,
                maintenance_versions={"7.3": {"observed_preinstall_ts": pub - 600,
                                               "preinstall_publication_ts": pub}})
    assert plans["7.3"]["preinstall_ts"] == pub and plans["7.3"]["preinstall_provenance"] == "official"



def test_launcher_observation_replaces_only_the_preload_estimate_flag():
    for key in ("genshin", "starrail", "zzz", "wuwa"):
        now = 1797217245
        rec = {"data": {"preinstall_ts": now - 45, "program_ts": now - 86400,
                        "estimated": ["program_ts", "preinstall_ts"], "estimate_sources": ["countdown"]},
               "prov": {"preinstall_ts": [1, now - 86400], "program_ts": [8, now - 86400]}}
        data = schedule.merge(GAMES[key], "7.3", [], rec, {}, {"pre": "7.3"}, now)
        assert data["preinstall_ts"] == now and data["preinstall_observed"] is True, key
        assert "preinstall_ts" not in data.get("estimated", []), key
        assert "program_ts" in data["estimated"] and "countdown" in data["estimate_sources"], key
        rec["data"] = data
        again = schedule.merge(GAMES[key], "7.3", [], rec, {}, {"pre": "7.3"}, now + 600)
        assert again["preinstall_ts"] == now and "preinstall_ts" not in again.get("estimated", []), key


def test_observation_explanations_are_presentation_only_for_all_games():
    from copy import deepcopy

    from gamexpress.cards import maintenance_block

    now = 1797217245
    for game in GAMES.values():
        data = {"version": "1.0", "preinstall_ts": now, "preinstall_observed": True,
                "preinstall_observed_source": "launcher", "maint_start_ts": now + 86400}
        before = deepcopy(data)
        block = maintenance_block(game, data)
        assert "observed available; exact start unconfirmed" not in block, game.key
        assert data == before
        if game.key != "nte":
            assert f"<t:{now}:F>" in block, game.key
        for source in ("launcher observation", "official notice observation"):
            payload = maintenance_payload(game, "1.0", "preload", start_ts=now,
                                          observed=True, observed_source=source)
            plain = maintenance_payload(game, "1.0", "preload", start_ts=now)
            assert payload == plain, game.key  # dates, headings, buttons and media unchanged
            style = "D" if game.key == "silverpalace" else "f"
            assert f"<t:{now}:{style}>" in _flat(payload)
            assert "Observed available in" not in _flat(payload)
        live = maintenance_payload(game, "1.0", "live", start_ts=now, observed=True,
                                   observed_source="official completion post")
        assert "Observed from the official completion post" in _flat(live), game.key
        estimated = maintenance_payload(game, "1.0", "preload", start_ts=now, estimated=True)
        assert "Estimated (version cadence)" in _flat(estimated), game.key


def test_existing_preload_note_cleanup_is_bounded_idempotent_and_state_preserving():
    from copy import deepcopy

    observed = 1797217245
    cases = ((1800, "posted", 0, 0), (86400, "posted", 0, 0), (86401, "posted", 0, 0),
             (1800, "seeded", 0, 0), (1800, "ambiguous", 0, 0),
             (1800, "posted", 3, 0), (1800, "posted", 0, 6))
    for age, status, attempts, edits in cases:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            ctx = _gi_ctx(path, observed + age)
            art = "https://pbs.twimg.com/media/launch73.jpg?name=orig"
            ctx.fetcher = _Fetcher(available=[art])
            ctx.versions["genshin"] = {"live": "7.2", "pre": "7.3"}
            ctx.state.schedule_records("genshin")["7.3"] = {
                "data": {"version": "7.3", "preinstall_ts": observed, "preinstall_observed": True},
                "prov": {"preinstall_ts": [20, observed]}}
            entry = {"status": status, "ts": observed, "posted_at": observed, "message_id": "original",
                     "provenance": "observed", "observed_source": "launcher observation",
                     "media_tier": 4, "media_url": art, "edit_attempts": attempts, "edit_count": edits,
                     "timing_edit_count": 2, "timing_edit_attempts": 0}
            rec = ctx.state.maintenance_record("genshin")
            rec.update(seeded_at=observed - 3600, versions={"7.3": {
                "observed_preinstall_ts": observed, "preload": deepcopy(entry)}})
            ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
            _run(ctx)
            result = _vstate(ctx, ver="7.3")["preload"]
            assert not ctx.webhook.sends
            if status == "posted" and age <= 86400 and attempts < 3 and edits < 6:
                assert len(ctx.webhook.edits) == 1
                mid, payload = ctx.webhook.edits[0]
                assert mid == "original" and _gallery_urls(payload) == [art]
                assert f"<t:{observed}:f>" in _flat(payload) and "Observed available in" not in _flat(payload)
                for key in ("ts", "posted_at", "message_id", "provenance", "observed_source",
                            "media_tier", "media_url", "timing_edit_count", "timing_edit_attempts"):
                    assert result[key] == entry[key], key
                assert result["preload_note_hidden"] is True and result["edit_count"] == edits + 1
                ctx.state.save()
                ctx.state = type(ctx.state).load(path)
                _run(ctx)
                assert len(ctx.webhook.edits) == 1 and not ctx.webhook.sends
            else:
                assert not ctx.webhook.edits and result == entry


def test_preload_note_cleanup_failure_retries_patch_only_without_losing_provenance():
    observed = 1797217245
    with tempfile.TemporaryDirectory() as directory:
        ctx = _gi_ctx(Path(directory) / "state.json", observed + 1800)
        ctx.fetcher = _Fetcher()
        ctx.versions["genshin"] = {"live": "7.2", "pre": "7.3"}
        ctx.state.maintenance_record("genshin").update(seeded_at=observed - 3600, versions={"7.3": {
            "observed_preinstall_ts": observed,
            "preload": {"status": "posted", "ts": observed, "posted_at": observed,
                        "message_id": "original", "provenance": "observed", "media_tier": 5,
                        "edit_count": 0, "timing_edit_count": 2}}})
        ctx.webhook = ScriptedWebhook([SendResult(False, 500), SendResult(True, 200)], [])
        _run(ctx)
        entry = _vstate(ctx, ver="7.3")["preload"]
        assert entry["edit_attempts"] == 1 and not entry.get("preload_note_hidden")
        assert entry["ts"] == observed and entry["provenance"] == "observed"
        _run(ctx)
        assert entry["preload_note_hidden"] and entry["edit_attempts"] == 0
        assert entry["timing_edit_count"] == 2 and entry["edit_count"] == 1
        _run(ctx)
        assert [mid for mid, _ in ctx.webhook.edits] == ["original", "original"]
        assert not ctx.webhook.sends

def _hoyo_concurrent_ctx(path, key, kind, *, tier=1, age=60):
    """Synthetic cross-game 7.2 cycle, deliberately sharing GI fixture clocks."""
    ctx = make_ctx(path, now=(GI_PRE if kind == "preload" else GI_START) + age,
                   MAINTENANCE_ENABLED="1", ONLY="maintenance", MAINTENANCE_GAMES=key,
                   **{f"DISCORD_WEBHOOK_MAINTENANCE_{key.upper()}": HOOK,
                      "PING_MAINTENANCE": PING})
    ctx.games = [GAMES[key]]
    ctx.versions[key] = {"live": "7.2", "pre": "7.2", "live_tag": "7.2.0"}
    ctx.items[key] = []
    ctx.overrides = {}
    ctx.state.schedule_records(key)["7.2"] = {
        "status": "seeded", "data": {"version": "7.2", "preinstall_ts": GI_PRE,
                                       "maint_start_ts": GI_START, "maint_end_ts": GI_END},
        "prov": {"preinstall_ts": [50, 1], "maint_start_ts": [50, 1], "maint_end_ts": [50, 1]}}
    first = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/first.webm"
    second = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/second.webm"
    art = "https://pbs.twimg.com/media/fallback.jpg"
    ctx.fetcher = _Fetcher(available={first, second, art})
    record = ctx.state.maintenance_record(key)
    record["seeded_at"] = GI_PRE - 3600
    vs = {k: {"status": "seeded", "ts": t} for k, t in (
        ("preload", GI_PRE), ("maintenance", GI_START), ("live", GI_END))}
    record["versions"] = {"7.2": vs}
    if tier == 1:
        vs["launch_media"] = {"version": "7.2", "video": first, "locked": True}
    event = GI_PRE if kind == "preload" else GI_START
    vs[kind] = {"status": "posted", "message_id": "original-message", "posted_at": event,
                "ts": event, "provenance": "official", "media_tier": tier,
                "media_url": first if tier == 1 else art, "additional_media_url": "",
                "edit_count": 0, "edit_attempts": 0}
    if kind == "maintenance":
        vs[kind]["end_ts"] = GI_END
    entries = [{"video": first, "links": []}, {"video": second, "links": []}]
    return ctx, vs, {GAMES[key].launcher["game_id"]: entries}, first, second


def test_hoyoplay_two_videos_initial_preload_maintenance_and_live_all_three_games():
    for key in ("genshin", "starrail", "zzz"):
        for kind in ("preload", "maintenance", "live"):
            with tempfile.TemporaryDirectory() as tmp:
                ctx, vs, binfo, first, second = _hoyo_concurrent_ctx(Path(tmp) / "s.json", key, kind)
                vs.pop(kind)
                ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "new-message")])
                if kind == "live":
                    ctx.now = GI_END + 60
                    vs["maintenance"] = {"status": "posted", "message_id": "maintenance", "ts": GI_START,
                                         "posted_at": GI_START, "provenance": "official", "media_tier": 1,
                                         "media_url": first, "additional_media_url": second,
                                         "end_actual": True, "end_ts": ctx.now}
                    ctx.state.maintenance_record(key)["maint_api"] = {"version": "7.2", "seen_set_at": GI_START + 1200}
                    ctx.fetcher.get_json = AsyncMock(return_value=OPEN)
                with patch.object(launcher_mod, "hoyoplay_basic_info", new=AsyncMock(return_value=binfo)) as feed:
                    asyncio.run(maintenance.run(ctx))
                assert feed.await_count == 1, (key, kind)
                assert len(ctx.webhook.sends) == 1, (key, kind, ctx.errors)
                payload = ctx.webhook.sends[0]
                assert _gallery_urls(payload) == [first, second], (key, kind)
                assert not validate_payload(payload) and not ctx.errors
                if key != "zzz":
                    assert "phase2" not in vs  # two simultaneous videos do not prove a phase
                if kind == "live":
                    assert payload["allowed_mentions"] == {"parse": []}


def test_hoyoplay_late_upgrade_and_tier_one_missing_pair_repair_all_milestones():
    from copy import deepcopy

    for key in ("genshin", "starrail", "zzz"):
        for kind in ("preload", "maintenance", "live"):
            for tier in (1, 4):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "s.json"
                    ctx, vs, binfo, first, second = _hoyo_concurrent_ctx(path, key, kind, tier=tier)
                    original = deepcopy(vs[kind])
                    ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
                    with patch.object(launcher_mod, "hoyoplay_basic_info", new=AsyncMock(return_value=binfo)) as feed:
                        asyncio.run(maintenance.run(ctx))
                    assert feed.await_count == 1
                    assert len(ctx.webhook.edits) == 1 and not ctx.webhook.sends, (key, kind, tier)
                    mid, payload = ctx.webhook.edits[0]
                    assert mid == original["message_id"] and _gallery_urls(payload) == [first, second]
                    assert not validate_payload(payload)
                    for field in ("ts", "posted_at", "message_id", "provenance", "end_ts"):
                        assert vs[kind].get(field) == original.get(field), (key, kind, field)
                    assert vs[kind]["media_tier"] == 1 and vs[kind]["additional_media_url"] == second
                    assert vs[kind]["edit_count"] == 1 and not vs[kind].get("timing_edit_count")
                    ctx.state.save()
                    ctx.state = type(ctx.state).load(path)
                    _run(ctx, binfo)
                    assert len(ctx.webhook.edits) == 1 and not ctx.webhook.sends
                    assert not ctx.errors


def test_hoyoplay_pair_failure_budgets_outages_and_no_rotation():
    for key in ("genshin", "starrail", "zzz"):
        for case in ("failure-retry", "deleted", "too-old", "attempt-cap", "edit-cap", "outage", "single",
                     "missing-primary", "secondary-unavailable", "retained-pair", "already-separate", "ambiguous-phase"):
            with tempfile.TemporaryDirectory() as tmp:
                ctx, vs, binfo, first, second = _hoyo_concurrent_ctx(Path(tmp) / "s.json", key, "maintenance")
                entry = vs["maintenance"]
                entries = binfo[GAMES[key].launcher["game_id"]]
                if case == "too-old":
                    ctx.now = GI_START + maintenance.LATE_MEDIA_EDIT_WINDOW_S + 1
                elif case == "attempt-cap":
                    entry["edit_attempts"] = maintenance.MAX_LATE_MEDIA_ATTEMPTS
                elif case == "edit-cap":
                    entry["edit_count"] = maintenance.MAX_LATE_EDITS
                elif case == "outage":
                    binfo = {}
                elif case == "single":
                    entries.pop()
                elif case == "missing-primary":
                    entries.pop(0)
                elif case == "secondary-unavailable":
                    ctx.fetcher.available.remove(second)
                elif case == "retained-pair":
                    entry["additional_media_url"] = second
                    entries.reverse()
                    third = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/third.webm"
                    entries.append({"video": third, "links": []})
                    ctx.fetcher.available.add(third)
                elif case == "already-separate":
                    ctx.state.maintenance_record(key)["observed_background_posts"] = {
                        "old": {"status": "posted", "media_url": second}}
                elif case == "ambiguous-phase":
                    vs["phase2"] = {"status": "ambiguous", "media_url": second}
                ctx.webhook = ScriptedWebhook([SendResult(False, 404 if case == "deleted" else 503),
                                                SendResult(True, 200)], [])
                _run(ctx, binfo)
                assert not ctx.webhook.sends, (key, case)
                if case in ("failure-retry", "deleted"):
                    assert len(ctx.webhook.edits) == 1
                    assert entry["additional_media_url"] == "" and entry["edit_count"] == 0
                    assert entry["edit_attempts"] == 1
                    assert not vs.get("phase2")
                    _run(ctx, binfo)
                    assert len(ctx.webhook.edits) == 2 and entry["additional_media_url"] == second
                    assert entry["edit_attempts"] == 0 and entry["edit_count"] == 1
                else:
                    assert not ctx.webhook.edits, (key, case)


def test_hoyoplay_pair_selector_rejects_wrong_versions_stale_future_duplicate_and_static():
    for key in ("genshin", "starrail", "zzz"):
        with tempfile.TemporaryDirectory() as tmp:
            ctx, vs, binfo, first, second = _hoyo_concurrent_ctx(Path(tmp) / "s.json", key, "maintenance")
            gid = GAMES[key].launcher["game_id"]
            plan = {"preinstall_ts": GI_PRE, "maint_start_ts": GI_START}
            async def check(ctx=ctx, key=key, vs=vs, binfo=binfo, first=first, second=second, gid=gid, plan=plan):
                choose = maintenance._hoyoplay_concurrent_video
                for bad in (
                    {"video": second, "links": ["https://example.com/v7.1"]},
                    {"video": second.replace("2026/11/03", "2026/09/01"), "links": []},
                    {"video": second.replace("2026/11/03", "2026/12/20"), "links": []},
                    {"video": first + "?different-signature=1", "links": []},
                    {"video": "https://untrusted.example/second.webm", "links": []},
                    {"background": second.replace(".webm", ".webp"), "links": []},
                ):
                    ctx.fetcher.available.add(bad.get("video"))
                    result = await choose(ctx, GAMES[key], "7.2", plan, first,
                                          {gid: [binfo[gid][0], bad]}, {"7.2": vs}, {})
                    assert result is None, (key, bad)
                prior = {"7.1": {"launch_media": {"video": second}}}
                assert await choose(ctx, GAMES[key], "7.2", plan, first, binfo, prior, {}) is None
                ctx.versions[key] = {"live": "7.1"}
                assert await choose(ctx, GAMES[key], "7.2", plan, first, binfo, {}, {}) is None
            asyncio.run(check())


def test_genshin_73_owner_log_retained_receipt_pair_reproduction():
    from copy import deepcopy

    fixture = fx("launcher/genshin_73_concurrent_projection.json")
    binfo = launcher_mod.parse_basic_info(fixture["response"])
    entries = binfo[GAMES["genshin"].launcher["game_id"]]
    first, second = [e["video"] for e in entries if e["video"]]
    assert len(entries) == 4 and sum(bool(e["video"]) for e in entries) == 2
    with tempfile.TemporaryDirectory() as tmp:
        ctx, _, _, _, _ = _hoyo_concurrent_ctx(Path(tmp) / "s.json", "genshin", "maintenance")
        start = fixture["maint_start_ts"]
        ctx.now = start + 5400
        ctx.versions["genshin"] = {"live": "7.3", "pre": None}
        ctx.state.data["schedule"]["genshin"] = {"7.3": {
            "status": "seeded", "data": {"version": "7.3", "preinstall_ts": fixture["preinstall_ts"],
                                          "maint_start_ts": start, "maint_end_ts": fixture["maint_end_ts"]},
            "prov": {"preinstall_ts": [50, 1], "maint_start_ts": [50, 1], "maint_end_ts": [50, 1]}}}
        original = deepcopy(fixture["retained_maintenance"])
        assert original["media_url"] == first and not original["additional_media_url"]
        vs = {"launch_media": deepcopy(fixture["retained_launch_media"]), "maintenance": deepcopy(original),
              "preload": {"status": "seeded", "ts": fixture["preinstall_ts"]}}
        ctx.state.maintenance_record("genshin")["versions"] = {"7.3": vs}
        ctx.overrides = {"genshin": json.loads((ROOT / "config/overrides.json").read_text())["genshin"]}
        kv = ctx.overrides["genshin"]["7.3"]["launch_kv"]["urls"][0]
        ctx.fetcher = _Fetcher(available={first, second, kv})
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
        _run(ctx, binfo)
        assert [mid for mid, _ in ctx.webhook.edits] == [original["message_id"]]
        assert _gallery_urls(ctx.webhook.edits[0][1]) == [kv, first, second]
        assert vs["maintenance"]["kv_media_tier"] == 1
        assert not validate_payload(ctx.webhook.edits[0][1]) and not ctx.webhook.sends
        for field in ("message_id", "posted_at", "ts", "end_ts", "provenance"):
            assert vs["maintenance"][field] == original[field]
        _run(ctx, binfo)
        assert len(ctx.webhook.edits) == 1 and not ctx.errors


def test_every_launch_kv_pin_in_overrides_is_reviewed_verified_and_selected():
    """Each config/overrides.json launch_kv pin (4.8 today; 5.0, 5.1+ later) meets the contract.

    Version-keyed by construction: a pin under ``starrail.4.8`` reaches only 4.8 plans
    (``resolve_version_plans`` attaches ``game_overrides[version]``), so past versions
    (4.7) never match it and future pins are picked up here without test edits.
    """
    from gamexpress.launch_kv import image_url, reviewed_urls
    from gamexpress.launch_kv import select as launch_kv_select

    raw = json.loads((ROOT / "config/overrides.json").read_text(encoding="utf-8"))
    pins = [(g, str(v), e["launch_kv"]) for g, entry in raw.items()
            if not g.startswith("_") and isinstance(entry, dict)
            for v, e in entry.items() if isinstance(e, dict) and "launch_kv" in e]
    assert ("starrail", "4.8") in [(g, v) for g, v, _ in pins], pins
    # The owner-confirmed HSR 4.8 key visual, exactly as pinned.
    hsr = next(lkv for g, v, lkv in pins if (g, v) == ("starrail", "4.8"))
    assert hsr["urls"] == [
        "https://launcher-webstatic.mihoyo.com/launcher-public/2026/12/09/"
        "33a65cb3092c31c8d39913a4875b9ea0_7770696884248889702.webp"]
    video = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/12/09/first.webm"
    slot = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/12/09/slot.webp"
    for game_key, version, launch_kv in pins:
        ov = {"launch_kv": launch_kv}
        reviewed = reviewed_urls({"override": ov})
        assert reviewed and all(image_url(u) for u in reviewed), (game_key, version)
        # The reviewed gate: the same pin without reviewed=True is inert.
        assert reviewed_urls({"override": {"launch_kv": {"urls": reviewed}}}) == [], (game_key, version)
        gid = str(GAMES[game_key].launcher.get("game_id") or "")
        binfo = {gid: [{"video": video, "background": slot, "links": []}]}
        ctx = type("Context", (), {"now": 1797832200,
                                   "versions": {game_key: {"pre": version, "live": version}},
                                   "fetcher": _Fetcher(available={*reviewed, video, slot})})()
        plan = {"override": ov, "preinstall_ts": None, "maint_start_ts": None}
        # The override pin wins over the same-slot launcher background (first select() branch).
        assert asyncio.run(launch_kv_select(ctx, GAMES[game_key], version, plan, video, None,
                                            basic_info=binfo, versions_state={}, cache={})) == reviewed, (game_key, version)
        # An unprefetchable pin ships nothing rather than falling back to the slot.
        ctx.fetcher = _Fetcher(available={video, slot})
        assert asyncio.run(launch_kv_select(ctx, GAMES[game_key], version, plan, video, None,
                                            basic_info=binfo, versions_state={}, cache={})) == [], (game_key, version)


def test_hoyoplay_missing_pair_exact_window_boundary_and_secondary_format_preflight():
    for key in ("genshin", "starrail", "zzz"):
        with tempfile.TemporaryDirectory() as tmp:
            ctx, vs, binfo, first, second = _hoyo_concurrent_ctx(
                Path(tmp) / "s.json", key, "maintenance", age=maintenance.LATE_MEDIA_EDIT_WINDOW_S)
            ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
            _run(ctx, binfo)
            assert len(ctx.webhook.edits) == 1 and vs["maintenance"]["additional_media_url"] == second
            assert not ctx.webhook.sends
        with tempfile.TemporaryDirectory() as tmp:
            ctx, vs, binfo, first, second = _hoyo_concurrent_ctx(Path(tmp) / "s.json", key, "maintenance")
            ctx.fetcher.media_prefixes = {first: (b"\x1aE\xdf\xa3video", "video/webm"),
                                          second: (b"\x89PNG\r\n\x1a\nimage", "image/png")}
            ctx.webhook = ScriptedWebhook([], [])
            _run(ctx, binfo)
            assert not ctx.webhook.edits and not ctx.webhook.sends
            assert not vs["maintenance"]["additional_media_url"]


def test_tier_one_kv_precedes_both_videos_and_retains_video_identity():
    for key in ("genshin", "starrail", "zzz"):
        for kind in ("preload", "maintenance", "live"):
            with tempfile.TemporaryDirectory() as tmp:
                ctx, vs, info, first, second = _hoyo_concurrent_ctx(Path(tmp) / "s.json", key, kind)
                kv = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/patch.webp"
                ctx.fetcher.available.add(kv)
                ctx.overrides = {key: {"7.2": {"launch_kv": {"reviewed": True, "urls": [kv]}}}}
                vs[kind]["additional_media_url"] = second
                ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
                _run(ctx, info)
                assert not ctx.webhook.sends and len(ctx.webhook.edits) == 1, (key, kind, ctx.errors)
                assert _gallery_urls(ctx.webhook.edits[0][1]) == [kv, first, second]
                assert vs[kind]["media_url"] == first and vs[kind]["additional_media_url"] == second
                assert vs[kind]["kv_media_urls"] == [kv] and vs[kind]["kv_media_tier"] == 1
                _run(ctx, info)
                assert len(ctx.webhook.edits) == 1


def test_kv_source_pair_identity_and_format_guards():
    from copy import deepcopy

    from gamexpress.launch_kv import select

    for key in ("genshin", "starrail", "zzz"):
        with tempfile.TemporaryDirectory() as tmp:
            ctx, vs, info, first, second = _hoyo_concurrent_ctx(Path(tmp) / "s.json", key, "maintenance")
            gid = GAMES[key].launcher["game_id"]
            kv = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/pair.webp"
            unrelated = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/banner.webp"
            info[gid][0]["background"] = kv
            info[gid].append({"background": unrelated, "links": []})
            ctx.fetcher.available.update([kv, unrelated])
            plan = {"maint_start_ts": GI_START, "preinstall_ts": GI_PRE}
            async def choose(data, ctx=ctx, key=key, plan=plan, first=first, second=second, vs=vs, **kwargs):
                return await select(ctx, GAMES[key], "7.2", plan, first, second,
                                    basic_info=data, versions_state={"7.2": vs}, cache={}, **kwargs)
            assert asyncio.run(choose(info)) == [kv]
            for mutation in ("wrong-version", "wrong-host", "stale", "not-same-video", "mime", "unavailable"):
                changed = deepcopy(info)
                row = changed[gid][0]
                ctx.fetcher.media_prefixes = {kv: (b"RIFFxxxxWEBPimage", "image/webp")}
                if mutation == "wrong-version":
                    row["links"] = ["https://example.com/Version7.1"]
                if mutation == "wrong-host":
                    row["background"] = kv.replace("fastcdn.hoyoverse.com", "evil.test")
                if mutation == "stale":
                    row["background"] = kv.replace("2026/11/03", "2026/08/01")
                if mutation == "not-same-video":
                    row["video"] = first.replace("first", "other")
                if mutation == "mime":
                    ctx.fetcher.media_prefixes[kv] = (b"\x1aE\xdf\xa3video", "video/webm")
                if mutation == "unavailable":
                    ctx.fetcher.available.remove(kv)
                assert asyncio.run(choose(changed)) == [], (key, mutation)
            ctx.fetcher.available.add(kv)
            ctx.fetcher.media_prefixes = {kv: (b"RIFFxxxxWEBPimage", "image/webp")}
            assert asyncio.run(choose(info)) == [kv]
            assert asyncio.run(choose({}, retained=[kv])) == [kv]


def test_kv_gallery_deduplication_and_omission_all_games():
    kv = "https://example.com/kv.webp"
    video = "https://example.com/video.webm"
    for game in GAMES.values():
        payload = maintenance_payload(game, "1.0", "maintenance", start_ts=GI_START,
                                      media_url=video, additional_media_url=kv, kv_media_urls=[kv, kv])
        assert _gallery_urls(payload) == [kv, video], game.key
        assert not validate_payload(payload), game.key
        image_only = maintenance_payload(game, "1.0", "preload", start_ts=GI_PRE,
                                         media_url=kv, kv_media_urls=[kv])
        assert _gallery_urls(image_only) == [kv]
        absent = maintenance_payload(game, "1.0", "preload", start_ts=GI_PRE, media_url=video)
        assert _gallery_urls(absent) == [video]
        bad = maintenance_payload(game, "1.0", "preload", start_ts=GI_PRE,
                                   media_url=video, kv_media_urls=["https://evil.test/fake.webm"])
        assert _gallery_urls(bad) == [video]


def test_kv_additive_repair_failure_window_caps_and_late_second_companion():
    for mode in ("initial", "failure", "old", "capped", "second-late"):
        with tempfile.TemporaryDirectory() as tmp:
            ctx, vs, info, first, second = _hoyo_concurrent_ctx(Path(tmp) / "s.json", "genshin", "maintenance")
            gid = GAMES["genshin"].launcher["game_id"]
            kv1 = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/one.webp"
            kv2 = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/two.webp"
            info[gid][0]["background"] = kv1
            info[gid][1]["background"] = kv2
            ctx.fetcher.available.update([kv1, kv2])
            entry = vs["maintenance"]
            entry["additional_media_url"] = second
            if mode == "initial":
                vs.pop("maintenance")
                ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "fresh")])
            elif mode == "failure":
                ctx.webhook = ScriptedWebhook([SendResult(False, 500)], [])
            else:
                ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
            if mode == "old":
                ctx.now = GI_START + 86401
            if mode == "capped":
                entry["edit_count"] = 6
            if mode == "second-late":
                entry["kv_media_urls"] = [kv1]
            _run(ctx, info)
            if mode in ("old", "capped"):
                assert not ctx.webhook.edits and not ctx.webhook.sends
                assert not entry.get("kv_media_urls")
            elif mode == "failure":
                assert len(ctx.webhook.edits) == 1 and not entry.get("kv_media_urls")
                assert entry["media_url"] == first and entry["additional_media_url"] == second
                ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
                _run(ctx, info)
                assert entry["kv_media_urls"] == [kv1, kv2]
            else:
                payload = ctx.webhook.sends[0] if mode == "initial" else ctx.webhook.edits[0][1]
                assert _gallery_urls(payload) == [kv1, kv2, first, second]
                assert vs["maintenance"]["kv_media_urls"] == [kv1, kv2]
                assert not validate_payload(payload)
                before = len(ctx.webhook.sends), len(ctx.webhook.edits)
                _run(ctx, info)
                assert (len(ctx.webhook.sends), len(ctx.webhook.edits)) == before


def test_captured_hoyoplay_kv_slots_keep_exact_video_and_static_associations():
    raw = fx("launcher/hoyoplay_kv_slots_review.json")
    parsed = launcher_mod.parse_basic_info(raw)
    assert [r["id"] for r in parsed["U5hbdsT9W7"] if r["video"]] == ["AkZWH8L57m", "kz5LF7kfeR"]
    hsr = parsed["4ziysqXOQ8"]
    assert [r["id"] for r in hsr if r["video"]] == ["L3IC2dStg2"]
    assert "710a2f8876cd135cb631c8ea52b1341a" in hsr[0]["background"]
    assert "9a062ecd9e08884c85e56b578b53a658" in hsr[0]["video"]
    gi = parsed["gopR6Cufr3"]
    assert [r["id"] for r in gi if r["video"]] == ["PPfo95fN4y", "i59M9QBPvK"]
    assert next(r for r in gi if r["id"] == "aaCdHnQQ3s")["video"] == ""
    hna = parsed["yneO4yGc4x"]
    assert len(hna) == 1 and hna[0]["video"] == "" and hna[0]["links"] == []
    assert not GAMES["hna"].released and GAMES["hna"].launcher == {}


def test_servers_live_ping_settings_are_independent_opt_in_and_generic_vars_work():
    from gamexpress.config import load_settings

    role, override = PING, "123456789012345678"
    for key in GAMES:
        inherited = {"PING_ROLE_ID": role, "PING_SCHEDULE": role,
                     "PING_MAINTENANCE": role, f"PING_MAINTENANCE_{key.upper()}": role}
        assert not load_settings(inherited).ping("servers_live", key)
        assert load_settings({**inherited, "PING_SERVERS_LIVE": role}).ping("servers_live", key).roles == [role]
        # Game-specific role and mute values are ignored, not another fallback.
        assert not load_settings({**inherited, f"PING_SERVERS_LIVE_{key.upper()}": override}).ping("servers_live", key)
        for old_value in (override, "none", "off", "0", "invalid", "1"):
            s = load_settings({**inherited, "PING_SERVERS_LIVE": role, f"PING_SERVERS_LIVE_{key.upper()}": old_value})
            assert s.ping("servers_live", key).roles == [role]
        for value in (role, f"<@&{role}>"):
            s = load_settings({"GE_VARS_JSON": json.dumps({"PING_SERVERS_LIVE": value})})
            assert s.ping("servers_live", key).allowed_mentions == {"parse": [], "roles": [role]}
            assert not load_settings({"NO_PING": "1", "PING_SERVERS_LIVE": value}).ping("servers_live", key)
        # Obsolete per-game off cannot mute the shared setting; deleting it is silent.
        s = load_settings({"PING_SERVERS_LIVE": role, f"PING_SERVERS_LIVE_{key.upper()}": "none"})
        assert s.ping("servers_live", key).roles == [role]
        assert not load_settings({}).ping("servers_live", key)


def test_servers_live_payload_opt_in_never_changes_other_milestone_pings():
    from gamexpress.config import Ping

    live = Ping(roles=["123456789012345678"])
    maint = Ping(roles=[PING])
    for game in GAMES.values():
        for kind in ("preload", "maintenance", "live", "phase2", "background"):
            card = maintenance_payload(game, "7.2", kind, start_ts=GI_START, ping=maint, live_ping=live)
            expected = live if kind == "live" else maint if kind in ("preload", "maintenance") else Ping()
            assert card["allowed_mentions"] == expected.allowed_mentions
            header = card["components"][0]["components"][0]["content"]
            assert (live.text in header) == (kind == "live")
            assert (maint.text in header) == (kind in ("preload", "maintenance"))
            assert not validate_payload(card)
        silent = maintenance_payload(game, "7.2", "live", start_ts=GI_START, ping=maint)
        assert silent["allowed_mentions"] == {"parse": []}


def test_servers_live_opt_in_gateway_post_reload_and_variable_toggle_do_not_repost():
    modes = ({}, {"PING_SERVERS_LIVE": f"<@&{PING}>"},
             {"PING_SERVERS_LIVE_GENSHIN": PING},
             {"PING_SERVERS_LIVE": PING, "PING_SERVERS_LIVE_GENSHIN": "none"},
             {"PING_SERVERS_LIVE": PING, "NO_PING": "1"})
    for env in modes:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            _post_maintenance_card(path, binfo={})
            def step(now, answer, variables, sends=(), edits=(), path=path):
                ctx = _gi_ctx(path, now=now, **variables)
                ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
                ctx.fetcher = _Fetcher(maint=answer)
                ctx.webhook = ScriptedWebhook(list(edits), list(sends))
                _run(ctx)
                ctx.state.save()
                return ctx
            step(GI_START + 1800, IN_MAINT, env)
            live_at = GI_START + 4 * 3600
            ctx = step(live_at, OPEN, env, sends=[SendResult(True, 200, "live-opt-in")],
                       edits=[SendResult(True, 200)])
            assert len(ctx.webhook.sends) == 1
            payload = ctx.webhook.sends[0]
            expected = ctx.settings.ping("servers_live", "genshin")
            assert payload["allowed_mentions"] == expected.allowed_mentions
            assert (f"<@&{PING}>" in _flat(payload)) == bool(expected)
            assert not validate_payload(payload)
            # Adding/changing/removing the variable after delivery is not a new
            # milestone and must not POST or force-edit a historical message.
            for i, later_env in enumerate(({"PING_SERVERS_LIVE": "123456789012345678"}, {}), 1):
                later = step(live_at + 300 * i, OPEN, later_env)
                assert not later.webhook.sends and not later.webhook.edits
                assert _vstate(later)["live"]["message_id"] == "live-opt-in"


def test_servers_live_opt_in_official_upgrade_uses_same_message_not_another_ping_post():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.json"
        _post_maintenance_card(path, binfo={})
        live_at = GI_START + 4 * 3600
        for now, answer in ((GI_START + 1800, IN_MAINT), (live_at, OPEN)):
            ctx = _gi_ctx(path, now=now, PING_SERVERS_LIVE=PING)
            ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
            ctx.fetcher = _Fetcher(maint=answer)
            ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [SendResult(True, 200, "live-opt-in")])
            _run(ctx)
            ctx.state.save()
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": [], "roles": [PING]}
        ctx = _gi_ctx(path, now=live_at + 420, PING_SERVERS_LIVE=PING)
        ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
        ctx.items["genshin"] = [Item("hoyolab", "genshin", "complete", "https://www.hoyolab.com/article/7",
                                     "Version 7.2 Update Maintenance Completed",
                                     "The Version 7.2 update maintenance has been completed. Travelers can now log in.",
                                     live_at + 300)]
        ctx.fetcher = _Fetcher(maint=OPEN)
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
        _run(ctx)
        assert not ctx.webhook.sends and len(ctx.webhook.edits) == 1
        mid, card = ctx.webhook.edits[0]
        assert mid == "live-opt-in" and f"<@&{PING}>" in _flat(card)
        assert card["allowed_mentions"] == {"parse": [], "roles": [PING]}
        assert _vstate(ctx)["live"]["provenance"] == "official"


def test_servers_live_preview_uses_the_same_opt_in_and_test_suppression():
    from gamexpress.__main__ import sample_payloads
    from gamexpress.config import load_settings

    s = load_settings({"PING_SERVERS_LIVE": PING})
    with patch("gamexpress.__main__.load_settings", return_value=s):
        for allow in (False, True):
            card = next(p for _, n, p in sample_payloads("maintenance", "genshin", ping=allow)
                        if n == "maintenance_genshin_live")
            assert (f"<@&{PING}>" in _flat(card)) == allow
            assert card["allowed_mentions"] == ({"parse": [], "roles": [PING]} if allow else {"parse": []})
            assert not validate_payload(card)



def test_servers_live_opt_in_ambiguous_or_idless_send_stays_held_after_reload():
    for result in (SendResult(False, 0, ambiguous=True), SendResult(True, 200)):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            _post_maintenance_card(path, binfo={})
            for now, answer in ((GI_START + 1800, IN_MAINT), (GI_START + 4 * 3600, OPEN)):
                ctx = _gi_ctx(path, now=now, PING_SERVERS_LIVE=PING)
                ctx.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
                ctx.fetcher = _Fetcher(maint=answer)
                ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [result])
                _run(ctx)
                ctx.state.save()
            assert len(ctx.webhook.sends) == 1 and ctx.webhook.stop_flags == [True]
            assert _vstate(ctx)["live"]["status"] == "ambiguous"
            again = _gi_ctx(path, now=GI_START + 4 * 3600 + 300, PING_SERVERS_LIVE=PING)
            again.versions["genshin"] = {"live": "7.2", "pre": None, "live_tag": "7.2.0"}
            again.fetcher = _Fetcher(maint=OPEN)
            again.webhook = ScriptedWebhook([], [])
            _run(again)
            assert not again.webhook.sends
            assert _vstate(again)["live"]["status"] == "ambiguous"


def test_background_wording_is_phase_neutral_for_every_game_and_preserves_reviewed_phase():
    from gamexpress.config import Ping

    for game in GAMES.values():
        card = maintenance_payload(game, "7.3", "background", start_ts=GI_START,
                                   ping=Ping(roles=[PING]), live_ping=Ping(roles=[PING]), media_url=GI_VIDEO)
        assert "New Dynamic Background" in _flat(card)
        assert "Phase 1" not in _flat(card) and "Phase 2" not in _flat(card)
        assert "version associated" not in _flat(card) and "not confirmed" not in _flat(card)
        assert card["components"][0]["components"][2]["content"].startswith("※ **Observed:** <t:")
        assert _gallery_urls(card) == [GI_VIDEO] and card["allowed_mentions"] == {"parse": []}
        assert not validate_payload(card)
    reviewed = maintenance_payload(GAMES["endfield"], "name:Sanctuary of Ink", "phase2", start_ts=GI_START)
    assert "Phase 2: Dynamic Background" in _flat(reviewed)
    nte = maintenance_payload(GAMES["nte"], "1.5", "maintenance", start_ts=GI_START, event_phase=2)
    assert "Phase 2: Maintenance Started" in _flat(nte)


def test_multiple_backgrounds_on_launch_day_or_later_do_not_manufacture_phase_numbers():
    # Transport-mocked policy regression, not a reconstruction of publisher history.
    for game_key in ("genshin", "starrail", "zzz"):
        for delay in (6 * 3600, 20 * 86400):
            with tempfile.TemporaryDirectory() as tmp:
                ctx = make_ctx(Path(tmp) / "state.json", now=GI_START + delay, ONLY="maintenance")
                base = ("https://launcher-webstatic.hoyoverse.com/launcher-public/2026/12/16/"
                        if game_key == "genshin" else "https://fastcdn.hoyoverse.com/static-resource-v2/2026/12/16/")
                urls = [base + f"background-{i}.webm" for i in range(4)]
                ctx.fetcher = _Fetcher(available=set(urls))
                ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, f"bg-{i}") for i in range(3)])
                record = ctx.state.maintenance_record(game_key)
                record.update(seeded_at=GI_START - 100, versions={"7.3": {"maintenance": {
                    "status": "posted", "media_url": urls[0], "media_tier": 1, "posted_at": GI_START}}})
                plans = {"7.3": {"maint_start_ts": GI_START, "maint_provenance": "official"}}
                maintenance._hoyoplay_background_observation(record, [{"video": urls[0]}], ctx.now - 60, key=game_key)
                for url in urls[1:]:
                    maintenance._hoyoplay_background_observation(record, [{"video": url}], ctx.now, key=game_key)
                    for _ in range(2):
                        asyncio.run(maintenance._send_observed_background(ctx, GAMES[game_key], record, plans, HOOK,
                                                                         ephemeral=False, verified_cache={}))
                    ctx.now += 60
                assert len(ctx.webhook.sends) == 3 and not ctx.webhook.edits
                assert len(record["observed_background_posts"]) == 3
                assert "phase2" not in record["versions"]["7.3"]
                for card, url in zip(ctx.webhook.sends, urls[1:]):
                    assert "New Dynamic Background" in _flat(card) and "Phase 2" not in _flat(card)
                    assert _gallery_urls(card) == [url] and card["allowed_mentions"] == {"parse": []}
                ctx.state = type(ctx.state).load(ctx.state.path)
                persisted = ctx.state.maintenance_record(game_key)
                asyncio.run(maintenance._send_observed_background(ctx, GAMES[game_key], persisted, plans, HOOK,
                                                                 ephemeral=False, verified_cache={}))
                assert len(ctx.webhook.sends) == 3


def _wording_context(path, result=None):
    import copy

    from gamexpress import background_wording as wording
    from gamexpress.discord import webhook_fingerprint
    from gamexpress.state import stable_hash

    ctx = _gi_ctx(path, now=GI_START + 30 * 86400)
    message = json.loads((ROOT / "tests/fixtures/launcher/genshin_73_background_message.json").read_text())["message"]
    record = ctx.state.maintenance_record("genshin")
    record.update(route=stable_hash([webhook_fingerprint(HOOK), HOOK.partition("?")[2]]),
                  observed_background_posts={"unchanged-key": {"status": "posted", "version": "7.3",
                  "message_id": wording.MESSAGE_ID, "observed_at": wording.OBSERVED_AT, "media_url": wording.MEDIA_URL}})
    ctx.webhook = ScriptedWebhook([result or SendResult(True, 200)])
    ctx.webhook.fetch = AsyncMock(return_value=copy.deepcopy(message))
    return ctx, record, message


def test_owner_background_wording_repair_is_exact_and_preserves_every_nonwording_field():
    import copy

    from gamexpress import background_wording as wording

    with tempfile.TemporaryDirectory() as tmp:
        ctx, record, message = _wording_context(Path(tmp) / "state.json")
        before = copy.deepcopy(record["observed_background_posts"])
        payload = wording.repair_payload(GAMES["genshin"], message)
        assert payload and not validate_payload(payload)
        old = wording._normalized(message["components"])
        new = wording._normalized(payload["components"])
        old[0]["components"][0]["content"] = old[0]["components"][0]["content"].replace(
            "Phase 2 Dynamic Background", "New Dynamic Background")
        old[0]["components"][2]["content"] = old[0]["components"][2]["content"].removesuffix(wording.OLD_NOTE)
        assert old == new  # exact timestamp, gallery URL/order, footer, links, emojis, layout
        _run(ctx, {})  # actual runner integration, well outside normal late-media edit window
        assert ctx.webhook.fetch.await_count == 1 and len(ctx.webhook.edits) == 1
        assert ctx.webhook.edits[0] == (wording.MESSAGE_ID, payload) and not ctx.webhook.sends
        assert record["observed_background_posts"] == before and record["background_wording_repair"]["status"] == "edited"
        ctx.state = type(ctx.state).load(ctx.state.path)
        _run(ctx, {})
        assert ctx.webhook.fetch.await_count == 1 and len(ctx.webhook.edits) == 1


def test_owner_background_wording_repair_refuses_wrong_receipts_routes_and_nonlive_contexts():
    from gamexpress import background_wording as wording

    for case in ("route", "message", "status", "version", "time", "media", "duplicate", "game", "ephemeral", "dry", "force", "test"):
        with tempfile.TemporaryDirectory() as tmp:
            ctx, record, _ = _wording_context(Path(tmp) / "state.json")
            row = record["observed_background_posts"]["unchanged-key"]
            changes = {"message": ("message_id", "other"), "status": ("status", "ambiguous"),
                       "version": ("version", "7.2"), "time": ("observed_at", wording.OBSERVED_AT + 1),
                       "media": ("media_url", GI_VIDEO)}
            if case in changes:
                key, value = changes[case]
                row[key] = value
            if case == "route":
                record["route"] = "different"
            if case == "duplicate":
                record["observed_background_posts"]["second"] = dict(row)
            if case in ("dry", "force", "test"):
                ctx.settings = type(ctx.settings)(**{**ctx.settings.__dict__,
                    {"dry": "dry_run", "force": "force_webhook", "test": "test_mode"}[case]: HOOK if case == "force" else True})
            asyncio.run(wording.repair(ctx, GAMES["zzz" if case == "game" else "genshin"], HOOK, record,
                                      ephemeral=case == "ephemeral"))
            assert not ctx.webhook.fetch.await_count and not ctx.webhook.edits and not ctx.webhook.sends, case


def test_owner_background_wording_repair_rejects_manual_edits_and_bounds_unavailable_gets():
    import copy

    from gamexpress import background_wording as wording

    with tempfile.TemporaryDirectory() as tmp:
        ctx, record, original = _wording_context(Path(tmp) / "state.json")
        for case in ("id", "webhook", "timestamp", "media", "footer", "emoji", "attachment", "content", "flags"):
            msg = copy.deepcopy(original)
            children = msg["components"][0]["components"]
            if case == "id":
                msg["id"] = "other"
            if case == "webhook":
                msg["webhook_id"] = "other"
            if case == "timestamp":
                children[2]["content"] = children[2]["content"].replace(str(wording.OBSERVED_AT), "1")
            if case == "media":
                children[3]["items"][0]["media"]["url"] = GI_VIDEO
            if case == "footer":
                children[-1]["accessory"]["url"] = "https://example.com/changed"
            if case == "emoji":
                children[-1]["accessory"]["emoji"]["id"] = "other"
            if case == "attachment":
                msg["attachments"] = [{"id": "1"}]
            if case == "content":
                msg["content"] = "manual addition"
            if case == "flags":
                msg["flags"] = 0
            assert wording.repair_payload(GAMES["genshin"], msg) is None, case
        ctx.webhook.fetch.return_value = None
        for _ in range(5):
            asyncio.run(wording.repair(ctx, GAMES["genshin"], HOOK, record, ephemeral=False))
            ctx.state = type(ctx.state).load(ctx.state.path)
            record = ctx.state.maintenance_record("genshin")
        assert ctx.webhook.fetch.await_count == wording.CHECK_LIMIT and not ctx.webhook.edits and not ctx.webhook.sends


def test_owner_background_wording_repair_holds_failed_unknown_or_interrupted_patch_and_accepts_current():
    from gamexpress import background_wording as wording

    for outcome in (SendResult(False, 500), SendResult(False, 0, ambiguous=True), "interrupted", "current", "save-fails", "claim-save-fails"):
        with tempfile.TemporaryDirectory() as tmp:
            ctx, record, message = _wording_context(Path(tmp) / "state.json", outcome if isinstance(outcome, SendResult) else None)
            if outcome == "interrupted":
                ctx.webhook.edit = AsyncMock(side_effect=RuntimeError("lost response"))
            if outcome == "current":
                ctx.webhook.fetch.return_value = {**message, **wording.repair_payload(GAMES["genshin"], message)}
            raised = False
            try:
                if outcome in ("save-fails", "claim-save-fails"):
                    save = ctx.state.save
                    calls = []
                    def persist(calls=calls, outcome=outcome, save=save):
                        calls.append(1)
                        if outcome == "save-fails" or len(calls) == 2:
                            raise OSError("no disk")
                        save()
                    with patch.object(ctx.state, "save", side_effect=persist):
                        asyncio.run(wording.repair(ctx, GAMES["genshin"], HOOK, record, ephemeral=False))
                else:
                    asyncio.run(wording.repair(ctx, GAMES["genshin"], HOOK, record, ephemeral=False))
            except (RuntimeError, OSError):
                raised = True
                assert outcome in ("interrupted", "save-fails", "claim-save-fails")
            assert raised == (outcome in ("interrupted", "save-fails", "claim-save-fails"))
            if outcome in ("save-fails", "claim-save-fails"):
                assert ctx.webhook.fetch.await_count == (0 if outcome == "save-fails" else 1)
                assert not ctx.webhook.edits and not ctx.webhook.sends
                continue
            ctx.state = type(ctx.state).load(ctx.state.path)
            record = ctx.state.maintenance_record("genshin")
            asyncio.run(wording.repair(ctx, GAMES["genshin"], HOOK, record, ephemeral=False))
            assert ctx.webhook.fetch.await_count == 1 and not ctx.webhook.sends
            assert record["background_wording_repair"]["status"] == (
                "claimed" if outcome == "interrupted" else "already-current" if outcome == "current" else "unconfirmed")
            if outcome != "interrupted":
                assert len(ctx.webhook.edits) == (0 if outcome == "current" else 1)


def test_owner_wording_accepts_audited_crosspost_and_media_processing_metadata_only():
    import copy

    from gamexpress import background_wording as wording

    # Response shape independently observed by GET-only audit49803098214.
    # Placeholder/id values below are synthetic; this is not a raw API capture.
    with tempfile.TemporaryDirectory() as tmp:
        ctx, rec, original = _wording_context(Path(tmp) / "state.json")
        published = copy.deepcopy(original)
        published["flags"] = 32769  # IS_COMPONENTS_V2 | CROSSPOSTED (server-managed)
        media = published["components"][0]["components"][3]["items"][0]["media"]
        media.update(id="synthetic-unfurled-media-id", flags=1, loading_state=2,
                     placeholder="synthetic-thumbnail", placeholder_version=1,
                     content_scan_metadata={"flags": 0, "version": 1})
        expected = wording.repair_payload(GAMES["genshin"], original)
        assert wording.repair_payload(GAMES["genshin"], published) == expected
        assert expected["flags"] == 32768  # never author the immutable publication bit
        for flag in (0, 1, 32770, 32773, 32768 | 4096, "32769", True):
            assert wording.repair_payload(GAMES["genshin"], {**published, "flags": flag}) is None
        for case in ("source-url", "unknown-media-field", "emoji-id", "layout", "gallery-spoiler"):
            changed = copy.deepcopy(published)
            children = changed["components"][0]["components"]
            if case == "source-url":
                children[3]["items"][0]["media"]["url"] += "?changed=1"
            if case == "unknown-media-field":
                children[3]["items"][0]["media"]["unknown"] = "refuse"
            if case == "emoji-id":
                children[-1]["accessory"]["emoji"]["id"] = "different"
            if case == "layout":
                children[1]["spacing"] = 2
            if case == "gallery-spoiler":
                children[3]["items"][0]["spoiler"] = True
            assert wording.repair_payload(GAMES["genshin"], changed) is None, case
        ctx.webhook.fetch.return_value = published
        _run(ctx, {})
        assert len(ctx.webhook.edits) == 1 and ctx.webhook.edits[0] == (wording.MESSAGE_ID, expected)
        assert not ctx.webhook.sends and not ctx.warnings and not ctx.errors
        ctx.state = type(ctx.state).load(ctx.state.path)
        _run(ctx, {})
        assert len(ctx.webhook.edits) == 1 and ctx.webhook.fetch.await_count == 1


def test_captured_genshin_cover_refresh_keeps_known_video_and_never_posts_static_background():
    import copy

    fixture = json.loads((ROOT / "tests/fixtures/launcher/genshin_73_cover_refresh_projection.json").read_text())
    info = launcher_mod.parse_basic_info(fixture["response"])
    gid = GAMES["genshin"].launcher["game_id"]
    entry = info[gid][0]
    video, image = entry["video"], entry["background"]
    assert info["hk4e_global"] == info[gid]
    assert entry["type"] == "BACKGROUND_TYPE_VIDEO" and image.endswith(".webp")
    # Reconstructed earlier poll: the retained video is known, but this cover is new.
    now = 1797483031
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = _gi_ctx(path, now=now)
        record = ctx.state.maintenance_record("genshin")
        receipt = {"status": "posted", "version": "7.3", "observed_at": now - 86400,
                   "media_url": video, "message_id": "prior-video"}
        record.update(seeded_at=now - 30 * 86400, observed_background_posts={"prior": copy.deepcopy(receipt)})
        maintenance._hoyoplay_background_observation(record, [{"video": video}], now - 60, key="genshin")
        ctx.fetcher = _Fetcher(available={image, video})
        ctx.fetcher.verify_media = AsyncMock(side_effect=AssertionError("static-only change must not preflight media"))
        ctx.webhook = ScriptedWebhook([], [])
        for _ in range(2):
            _run(ctx, info)
            assert not ctx.webhook.sends and not ctx.webhook.edits
            ctx.state = type(ctx.state).load(path)
        memo = ctx.state.maintenance_record("genshin")["genshin_background"]
        assert image in memo["seen"] and video in memo["seen"] and "first_seen" not in memo
        assert ctx.state.maintenance_record("genshin")["observed_background_posts"] == {"prior": receipt}
        ctx.fetcher.verify_media.assert_not_awaited()
        # Detection did not remove the still from the parser or the launch KV input.
        assert info[gid][0]["background"] == image and info[gid][0]["video"] == video


def test_hoyoplay_static_changes_and_legacy_image_candidates_never_send_or_erase_receipts():
    import copy

    first = GI_START + 20 * 86400
    base = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/12/17/"
    video, old_image, image = base + "known.webm", base + "old.webp", base + "changed.webp"
    for game_key in ("genshin", "starrail", "zzz"):
        for legacy in (False, True):
            for entries in ([{"background": image}], [{"video": video, "background": image}]):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "state.json"
                    ctx = make_ctx(path, now=first, ONLY="maintenance")
                    record = ctx.state.maintenance_record(game_key)
                    record.update(seeded_at=GI_START - 100, versions={"7.3": {"maintenance": {
                        "status": "posted", "media_tier": 1, "posted_at": GI_START, "media_url": video}}},
                        observed_background_posts={"retained": {"status": "ambiguous", "media_url": image}})
                    maintenance._hoyoplay_background_observation(
                        record, [{"video": video, "background": old_image}], first - 60, key=game_key)
                    if legacy:
                        record[game_key + "_background"].pop("image_tracking")
                    baseline = copy.deepcopy(record["versions"])
                    plans = {"7.3": {"maint_start_ts": GI_START, "maint_provenance": "official"}}
                    assert maintenance._hoyoplay_background_observation(record, entries, first, key=game_key)
                    assert image in record[game_key + "_background"]["seen"]
                    ctx.fetcher = _Fetcher()
                    ctx.fetcher.verify_media = AsyncMock(side_effect=AssertionError("no static preflight"))
                    ctx.webhook = ScriptedWebhook([], [])
                    asyncio.run(maintenance._send_observed_background(
                        ctx, GAMES[game_key], record, plans, HOOK, ephemeral=False, verified_cache={}))
                    # A still-only pending memo from the old deployment is also refused.
                    record[game_key + "_background"].update(
                        video="", image=image, locator=image, first_seen=first, previous_seen=first - 60)
                    assert maintenance._observed_background_version(GAMES[game_key], record, plans, first) is None
                    ctx.state.save()
                    ctx.state = type(ctx.state).load(path)
                    persisted = ctx.state.maintenance_record(game_key)
                    asyncio.run(maintenance._send_observed_background(
                        ctx, GAMES[game_key], persisted, plans, HOOK, ephemeral=False, verified_cache={}))
                    assert not ctx.webhook.sends and not ctx.webhook.edits
                    assert persisted["versions"] == baseline
                    assert persisted["observed_background_posts"] == {
                        "retained": {"status": "ambiguous", "media_url": image}}
                    ctx.fetcher.verify_media.assert_not_awaited()


def test_hoyoplay_new_video_requires_video_verification_never_falls_back_to_cover_and_retries_once():
    first = GI_START + 20 * 86400
    base = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/12/17/"
    old, video, image = base + "old.webm", base + "new.webm", base + "new-cover.webp"
    for game_key in ("genshin", "starrail", "zzz"):
        for failure in ("offline", "image-bytes"):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "state.json"
                ctx = make_ctx(path, now=first, ONLY="maintenance")
                record = ctx.state.maintenance_record(game_key)
                record.update(seeded_at=GI_START - 100, versions={"7.3": {"maintenance": {
                    "status": "posted", "media_tier": 1, "posted_at": GI_START, "media_url": old}}})
                maintenance._hoyoplay_background_observation(record, [{"video": old}], first - 60, key=game_key)
                maintenance._hoyoplay_background_observation(
                    record, [{"video": video, "background": image}], first, key=game_key)
                ctx.fetcher = _Fetcher(available={image} if failure == "offline" else {image, video})
                ctx.fetcher.verify_media = AsyncMock(side_effect=ctx.fetcher.verify_media)
                if failure == "image-bytes":
                    ctx.fetcher.media_prefixes = {video: (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp")}
                ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, "new-video")])
                plans = {"7.3": {"maint_start_ts": GI_START, "maint_provenance": "official"}}
                asyncio.run(maintenance._send_observed_background(
                    ctx, GAMES[game_key], record, plans, HOOK, ephemeral=False, verified_cache={}))
                assert not ctx.webhook.sends and not ctx.webhook.edits
                assert record["observed_background_posts"] == {}
                # A failed preflight retries once before the URL is condemned; the
                # verdict still only ever concerns the video (never the cover).
                expected = [video, video] if failure == "offline" else [video]
                assert [call.args[0] for call in ctx.fetcher.verify_media.await_args_list] == expected
                # Subsequent cover changes must not erase the pending genuine video.
                ctx.now += 60
                maintenance._hoyoplay_background_observation(
                    record, [{"video": video, "background": base + "refreshed.webp"}], ctx.now, key=game_key)
                assert record[game_key + "_background"]["video"] == video
                assert record[game_key + "_background"]["first_seen"] == first
                ctx.fetcher.available.add(video)
                ctx.fetcher.media_prefixes = {video: (b"\x1aE\xdf\xa3video", "video/webm")}
                asyncio.run(maintenance._send_observed_background(
                    ctx, GAMES[game_key], record, plans, HOOK, ephemeral=False, verified_cache={}))
                assert len(ctx.webhook.sends) == 1 and not ctx.webhook.edits
                card = ctx.webhook.sends[0]
                assert _gallery_urls(card) == [video] and image not in _flat(card)
                assert "New Dynamic Background" in _flat(card) and "Phase 2" not in _flat(card)
                assert card["allowed_mentions"] == {"parse": []}
                assert f"<t:{first}:f>" in _flat(card) and not validate_payload(card)
                ctx.state = type(ctx.state).load(path)
                persisted = ctx.state.maintenance_record(game_key)
                asyncio.run(maintenance._send_observed_background(
                    ctx, GAMES[game_key], persisted, plans, HOOK, ephemeral=False, verified_cache={}))
                assert len(ctx.webhook.sends) == 1 and len(persisted["observed_background_posts"]) == 1
                assert persisted["versions"]["7.3"]["maintenance"]["media_url"] == old


def test_endfield_static_and_legacy_image_candidates_are_silent_in_both_background_paths():
    import copy

    start, now = 1800000000, 1800000000 + 20 * 86400
    base = "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/"
    old = base + "aa/bb/" + "aabb" + "1" * 28 + ".mp4"
    image = base + "cc/dd/" + "ccdd" + "2" * 28 + ".webp"
    version = "name:Test Update"
    plans = {version: {"maint_start_ts": start, "maint_provenance": "official"}}
    for locked in (False, True):
        for video in ("", image):  # legacy image candidate; malformed image in video field
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "state.json"
                ctx = make_ctx(path, now=now, ONLY="maintenance")
                record = ctx.state.maintenance_record("endfield")
                state = {"maintenance": {"status": "posted", "media_url": old, "media_tier": 1}}
                if locked:
                    state["launch_media"] = {"video": old}
                record.update(seeded_at=start - 60, versions={version: state},
                              observed_background_posts={"retained": {"status": "ambiguous", "media_url": image}},
                              endfield_background={"video": video, "image": image, "locator": image,
                                                   "first_seen": now, "previous_seen": now - 60})
                before = copy.deepcopy(record)
                ctx.fetcher = _Fetcher(available={image})
                ctx.fetcher.verify_media = AsyncMock(side_effect=AssertionError("no static preflight"))
                ctx.webhook = ScriptedWebhook([], [])
                assert maintenance._observed_background_version(GAMES["endfield"], record, plans, now) is None
                asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"], record, plans, HOOK,
                                                                 ephemeral=False, verified_cache={}))
                ctx.state.save()
                ctx.state = type(ctx.state).load(path)
                persisted = ctx.state.maintenance_record("endfield")
                asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"], persisted, plans, HOOK,
                                                                 ephemeral=False, verified_cache={}))
                assert not ctx.webhook.sends and not ctx.webhook.edits
                assert persisted == before
                ctx.fetcher.verify_media.assert_not_awaited()


def test_endfield_pending_video_survives_cover_refresh_and_requires_verified_video_without_still_fallback():
    start, now = 1800000000, 1800000000 + 20 * 86400
    base = "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/"
    old = base + "aa/bb/" + "aabb" + "1" * 28 + ".mp4"
    image = base + "cc/dd/" + "ccdd" + "2" * 28 + ".webp"
    cover = base + "ee/ff/" + "eeff" + "3" * 28 + ".webp"
    version = "name:Test Update"
    plans = {version: {"maint_start_ts": start, "maint_provenance": "official"}}
    for locked in (False, True):
        for mode in ("offline", "image-bytes", "ambiguous"):
            for ext in ("mp4", "webm"):
                video = base + "11/22/" + "1122" + "4" * 28 + "." + ext
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "state.json"
                    ctx = make_ctx(path, now=now, ONLY="maintenance")
                    record = ctx.state.maintenance_record("endfield")
                    state = {"maintenance": {"status": "posted", "media_url": old, "media_tier": 1}}
                    if locked:
                        state["launch_media"] = {"video": old}
                    record.update(seeded_at=start - 60, versions={version: state})
                    maintenance._endfield_background_observation(record, {"video": old, "image": image}, now - 60)
                    maintenance._endfield_background_observation(record, {"video": video, "image": image}, now)
                    ctx.fetcher = _Fetcher(available={image, cover} if mode == "offline" else {image, cover, video})
                    ctx.fetcher.media_prefixes = {video: (b"RIFFxxxxWEBPimage", "image/webp")}
                    ctx.fetcher.verify_media = AsyncMock(side_effect=ctx.fetcher.verify_media)
                    ctx.webhook = ScriptedWebhook([], [SendResult(False, 500, ambiguous=True)
                        if mode == "ambiguous" else SendResult(True, 200, "new-video")])
                    asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"], record, plans, HOOK,
                                                                     ephemeral=False, verified_cache={}))
                    assert not ctx.webhook.sends and not ctx.webhook.edits
                    assert record["observed_background_posts"] == {} and "phase2" not in state
                    # A failed preflight retries once before the URL is condemned; the
                    # verdict still only ever concerns the video (never the cover).
                    expected = [video, video] if mode == "offline" else [video]
                    assert [call.args[0] for call in ctx.fetcher.verify_media.await_args_list] == expected
                    ctx.now += 60
                    maintenance._endfield_background_observation(record, {"video": video, "image": cover}, ctx.now)
                    memo = record["endfield_background"]
                    assert memo["video"] == video and memo["first_seen"] == now and memo["previous_seen"] == now - 60
                    assert memo["image"] == memo["snapshot_image"] == cover and not memo["reused"]
                    ctx.fetcher.available.add(video)
                    raw = b"\x00\x00\x00\x18ftypisomvideo" if ext == "mp4" else b"\x1aE\xdf\xa3video"
                    ctx.fetcher.media_prefixes[video] = (raw, "video/" + ext)
                    asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"], record, plans, HOOK,
                                                                     ephemeral=False, verified_cache={}))
                    assert len(ctx.webhook.sends) == 1 and not ctx.webhook.edits
                    card = ctx.webhook.sends[0]
                    assert _gallery_urls(card) == [video] and cover not in _flat(card)
                    assert "New Dynamic Background" in _flat(card) and "Phase 2" not in _flat(card)
                    assert card["allowed_mentions"] == {"parse": []} and f"<t:{now}:f>" in _flat(card)
                    assert not validate_payload(card)
                    ctx.state = type(ctx.state).load(path)
                    persisted = ctx.state.maintenance_record("endfield")
                    asyncio.run(maintenance._send_observed_background(ctx, GAMES["endfield"], persisted, plans, HOOK,
                                                                     ephemeral=False, verified_cache={}))
                    assert len(ctx.webhook.sends) == 1
                    assert persisted["versions"][version]["maintenance"]["media_url"] == old
                    receipts = list(persisted["observed_background_posts"].values())
                    assert len(receipts) == 1 and receipts[0]["status"] == ("ambiguous" if mode == "ambiguous" else "posted")


def test_endfield_cover_refresh_real_runner_keeps_artwork_without_background_send():
    import copy

    base = "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/"
    video = base + "aa/bb/" + "aabb" + "1" * 28 + ".mp4"
    old = base + "cc/dd/" + "ccdd" + "2" * 28 + ".webp"
    new = base + "ee/ff/" + "eeff" + "3" * 28 + ".webp"
    start, version = 1800000000, "name:Test Update"

    class Fetcher(_Fetcher):
        image = old

        async def post_json_readonly(self, endpoint, **kwargs):
            assert endpoint == launcher_mod.GRYPHLINE_WEB_PROXY
            assert [row["kind"] for row in kwargs["payload"]["proxy_reqs"]] == ["get_main_bg_image"]
            return {"proxy_rsps": [{"kind": "get_main_bg_image", "get_main_bg_image_rsp": {
                "main_bg_image": {"url": self.image, "video_url": video}}}]}

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, now=start + 20 * 86400, ONLY="maintenance", MAINTENANCE_GAMES="endfield",
                       DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD=HOOK)
        ctx.games, ctx.items["endfield"], ctx.fetcher = [GAMES["endfield"]], [], Fetcher()
        ctx.fetcher.verify_media = AsyncMock(side_effect=AssertionError("no cover-only media preflight"))
        ctx.webhook = ScriptedWebhook([], [])
        ctx.state.schedule_records("endfield")[version] = {
            "status": "posted", "data": {"version": version, "maint_start_ts": start},
            "prov": {"maint_start_ts": [50, 1]}}
        record = ctx.state.maintenance_record("endfield")
        record.update(seeded_at=start - 60, versions={version: {
            "maintenance": {"status": "posted", "media_url": video, "media_tier": 1, "posted_at": start},
            "launch_media": {"video": video}}},
            observed_background_posts={"prior": {"status": "posted", "media_url": video, "message_id": "retained"}})
        receipts = copy.deepcopy(record["observed_background_posts"])
        with patch.object(maintenance.endfield_launcher_mirror, "background", new=AsyncMock(return_value=None)):
            asyncio.run(maintenance.run(ctx))
            ctx.fetcher.image, ctx.now = new, ctx.now + 60
            asyncio.run(maintenance.run(ctx))
            ctx.state = type(ctx.state).load(path)
            asyncio.run(maintenance.run(ctx))
        persisted = ctx.state.maintenance_record("endfield")
        assert not ctx.webhook.sends and not ctx.webhook.edits and not ctx.errors and not ctx.warnings
        assert persisted["endfield_background"]["snapshot_image"] == new
        assert persisted["endfield_background"]["image"] == new
        assert persisted["observed_background_posts"] == receipts
        assert persisted["versions"][version]["launch_media"]["video"] == video
        ctx.fetcher.verify_media.assert_not_awaited()


def test_maintenance_kv_inherits_the_versions_delivered_pair_and_never_rotates_it():
    key = "genshin"
    art = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/delivered-art.webp"
    pin = "https://fastcdn.hoyoverse.com/static-resource-v2/2026/11/03/reviewed-pin.webp"
    with tempfile.TemporaryDirectory() as tmp:
        ctx, vs, info, first, second = _hoyo_concurrent_ctx(Path(tmp) / "s.json", key, "maintenance")
        ctx.fetcher.available.update([art, pin])
        # The preload shipped the pair; the maintenance card posted only the pin.
        vs["preload"]["kv_media_urls"] = [art, pin]
        vs["maintenance"]["kv_media_urls"] = [pin]
        ctx.overrides = {key: {"7.2": {"launch_kv": {"reviewed": True, "urls": [pin]}}}}
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
        _run(ctx, info)
        assert not ctx.webhook.sends and len(ctx.webhook.edits) == 1, ctx.errors
        assert vs["maintenance"]["kv_media_urls"] == [art, pin]
        # The inherited pair leads the gallery, ahead of both delivered videos.
        assert _gallery_urls(ctx.webhook.edits[0][1]) == [art, pin, first, second]
        # Idempotent: the inherited pair is now this card's own receipt.
        _run(ctx, info)
        assert len(ctx.webhook.edits) == 1


def test_stored_primary_is_condemned_only_after_two_consecutive_failed_verifications():
    program = "https://pbs.twimg.com/media/two-strike-a.jpg?name=orig"
    sibling = "https://pbs.twimg.com/media/two-strike-b.jpg?name=orig"
    binfo = {"gopR6Cufr3": [{"id": "launch-72", "video": GI_VIDEO, "background": "",
                             "links": ["https://hoyo.link/v7.2"]}]}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = _gi_ctx(Path(tmp) / "state.json", GI_PRE + 60)
        ctx.fetcher = _Fetcher(available={sibling})
        rec = ctx.state.maintenance_record("genshin")
        rec["seeded_at"] = GI_PRE - 3600
        entry = {"status": "posted", "ts": GI_PRE, "posted_at": GI_PRE, "message_id": "preload",
                 "provenance": "official", "media_tier": 4, "media_url": program,
                 "edit_attempts": 0, "edit_count": 0}
        rec["versions"] = {"7.2": {"preload": entry}}
        ctx.state.schedule_records("genshin")["7.2"]["data"]["images"] = [program, sibling]
        # Strike one: the primary fails its preflight, but a lone failure may be a
        # CDN/runner blip — stamp the entry and leave the card untouched.
        ctx.webhook = ScriptedWebhook([], [])
        _run(ctx, binfo)
        assert not ctx.webhook.sends and not ctx.webhook.edits
        assert entry.get("media_check_failed_at") == ctx.now
        # A passing re-check clears the stamp: the blip healed, nothing to edit.
        ctx.now += 60
        ctx.fetcher.available.add(program)
        _run(ctx, binfo)
        assert not ctx.webhook.sends and not ctx.webhook.edits
        assert "media_check_failed_at" not in entry
        # The healed URL failing again re-arms the strike...
        ctx.now += 60
        ctx.fetcher.available.discard(program)
        _run(ctx, binfo)
        assert not ctx.webhook.sends and not ctx.webhook.edits
        assert entry.get("media_check_failed_at") == ctx.now
        # ...and the next consecutive failure condemns the primary: the healthy
        # sibling replaces it in a single silent edit.
        ctx.now += 60
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
        _run(ctx, binfo)
        assert not ctx.webhook.sends and len(ctx.webhook.edits) == 1
        assert entry["media_url"] == sibling and entry["media_tier"] == 4
        assert _gallery_urls(ctx.webhook.edits[0][1]) == [sibling]


def test_same_tier_swap_that_collapses_the_gallery_repairs_the_second_slot():
    primary = "https://pbs.twimg.com/media/collapse-primary.jpg?name=orig"
    other = "https://pbs.twimg.com/media/collapse-other.jpg?name=orig"
    binfo = {"gopR6Cufr3": [{"id": "launch-72", "video": GI_VIDEO, "background": "",
                             "links": ["https://hoyo.link/v7.2"]}]}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = _gi_ctx(Path(tmp) / "state.json", GI_PRE + 60)
        ctx.fetcher = _Fetcher(available={primary, other})
        rec = ctx.state.maintenance_record("genshin")
        rec["seeded_at"] = GI_PRE - 3600
        # The incident shape: a same-tier swap left both gallery slots on one URL,
        # so the card renders a single image where it shipped two.
        entry = {"status": "posted", "ts": GI_PRE, "posted_at": GI_PRE, "message_id": "preload",
                 "provenance": "official", "media_tier": 4, "media_url": primary,
                 "additional_media_url": primary, "edit_attempts": 0, "edit_count": 0}
        rec["versions"] = {"7.2": {"preload": entry}}
        ctx.state.schedule_records("genshin")["7.2"]["data"]["images"] = [primary, other]
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)], [])
        _run(ctx, binfo)
        assert not ctx.webhook.sends and len(ctx.webhook.edits) == 1, ctx.errors
        payload = ctx.webhook.edits[0][1]
        assert _gallery_urls(payload) == [primary, other]
        assert entry["media_url"] == primary and entry["additional_media_url"] == other
        # Idempotent: the repaired slot no longer matches the primary.
        _run(ctx, binfo)
        assert len(ctx.webhook.edits) == 1


# ------------------------------------------------------------------------------------ PR #299: NTE official media vault
def _synth_official_chain(*, corrupt_zip_md5=False):
    """Synthetic publisher chain: Version.ini -> AllFiles.xml -> config/media ZIPs."""
    import hashlib
    import io
    import zipfile

    from gamexpress.sources import nte_official

    def zip_of(name, payload):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(name, payload)
        return buf.getvalue()

    video_bytes = b"\x00\x00\x00\x18ftypmp42" + b"V" * 2048
    image_bytes = b"\x89PNG\r\n\x1a\n" + b"I" * 1024
    config_bytes = json.dumps({"video": "bg_1.mp4", "imgs": ["bg_0.png"]}).encode()
    cfg_zip, vid_zip, img_zip = (zip_of("config.json", config_bytes), zip_of("bg_1.mp4", video_bytes),
                                 zip_of("bg_0.png", image_bytes))

    def entry(path, payload, zdata, *, bad=False):
        return (f'<File Path="{path}" Size="{len(payload)}" Checksum="{nte_official.md5_hex(payload)}" '
                f'ZipSize="{len(zdata)}" ZipChecksum="{"0" * 32 if bad else nte_official.md5_hex(zdata)}"/>')

    base = "https://ntecdn2.perfectworld.com/hd/publish_PC/launcher"
    manifest_url = f"{base}/1.0.8.1223/AllFiles.xml"
    xml = ('<AllFiles><ProductVersion Version="1.0.8.1223"/>'
           f'<Url BaseUrl="{base}"/>'
           + entry("ResFilesM/3000001/bgimgs/config.json", config_bytes, cfg_zip)
           + entry("ResFilesM/3000001/bgimgs/bg_1.mp4", video_bytes, vid_zip, bad=corrupt_zip_md5)
           + entry("ResFilesM/3000001/bgimgs/bg_0.png", image_bytes, img_zip)
           + "</AllFiles>").encode()
    ini = f"Version=1.0.8.1223\nFileListURL={manifest_url}\n".encode()
    served_video = video_bytes[:44] + b"\x00" * 53 + video_bytes[97:]  # Discord sanitizes MP4 headers
    media = {"video_bytes": video_bytes, "image_bytes": image_bytes,
             "video_sha256": hashlib.sha256(video_bytes).hexdigest(),
             "image_sha256": hashlib.sha256(image_bytes).hexdigest(),
             "video_served_sha256": hashlib.sha256(served_video).hexdigest(),
             "served_video": served_video}
    urls = {nte_official.VERSION_URLS[0]: ini, manifest_url: xml,
            f"{base}/1.0.8.1223/ResFilesM/3000001/bgimgs/config.json.zip": cfg_zip,
            f"{base}/1.0.8.1223/ResFilesM/3000001/bgimgs/bg_1.mp4.zip": vid_zip,
            f"{base}/1.0.8.1223/ResFilesM/3000001/bgimgs/bg_0.png.zip": img_zip}
    return urls, media


class _OfficialFetcher:
    def __init__(self, urls, media):
        self.urls, self.media = urls, media
        self.calls: list[str] = []
        self.bot_calls: list[tuple[str, dict]] = []
        self.serve: dict[str, bytes] = {}
        # message_id -> {"id": id, "attachments": [{"filename":..., "url": <attachment-id CDN URL>}]}
        self.messages: dict[str, dict] = {}

    async def get_bytes(self, url, **kwargs):
        self.calls.append(url)
        return self.serve.get(url, self.urls.get(url))

    async def verify_vault_video(self, url, digest):
        return digest == self.media["video_served_sha256"]

    async def verify_vault_image(self, url, digest):
        return digest == self.media["image_sha256"]

    async def get_json(self, url, **kwargs):
        """Bot-token vault calls: channel list (legacy id discovery) + message fetch (re-sign).

        Keyed by the REAL message id, like Discord: fetching by the CDN
        attachment-id segment returns None here, mirroring live 404/10008.
        """
        self.bot_calls.append((url, dict(kwargs.get("headers") or {})))
        clean = url.split("?", 1)[0].rstrip("/")
        if clean.endswith("/messages"):  # channel list for legacy message-id discovery
            return [dict(m) for m in self.messages.values()]
        message = self.messages.get(url.rsplit("/", 1)[-1])
        if message is None:
            return None
        att = message["attachments"][0]
        return {"id": message["id"], "attachments": [{
            "filename": att["filename"],
            "url": att["url"].split("?")[0] + "?ex=6be00000&hm=deadbeef"}]}


class _VaultWebhook:
    def __init__(self, fetcher=None):
        self.uploads: list[dict] = []
        self.fetcher = fetcher

    async def upload_file(self, webhook_url, *, filename, data, content_type):
        self.uploads.append({"filename": filename, "size": len(data), "content_type": content_type})
        url = f"https://cdn.discordapp.com/attachments/111/{222 + len(self.uploads)}/{filename}"
        # Distinct real message id per upload; the CDN path segment above is
        # the attachment id — deliberately different, exactly like live Discord.
        message_id = str(9100 + len(self.uploads))
        if self.fetcher is not None:  # CDN serves the sanitized copy, like Discord does
            self.fetcher.serve[url] = data[:44] + b"\x00" * 53 + data[97:] if filename.endswith(".mp4") else data
            messages = getattr(self.fetcher, "messages", None)
            if isinstance(messages, dict):
                messages[message_id] = {"id": message_id,
                                        "attachments": [{"filename": filename, "url": url}]}
        return SendResult(True, 200, message_id=message_id,
                          message={"id": message_id, "attachments": [{"url": url}]})


def _vault_ctx(fetcher, webhook, now, *, secret=True, token=False):
    env = {"DISCORD_WEBHOOK_MEDIA_VAULT": "https://discord.com/api/webhooks/111/token"} if secret else {}
    if token:
        env["DISCORD_BOT_TOKEN"] = "fake-bot-token"
    settings_obj = type("S", (), {"env": env})()
    return type("Ctx", (), {"now": now, "fetcher": fetcher, "webhook": webhook, "settings": settings_obj})()


def test_nte_official_chain_extracts_vaults_once_and_reuses_ledger():
    """Publisher chain -> MD5-verified bytes -> one vault upload per hash; the 6 h
    throttle + ledger serve later polls without re-downloading or re-uploading."""
    urls, media = _synth_official_chain()
    fetcher = _OfficialFetcher(urls, media)
    webhook = _VaultWebhook(fetcher)
    record: dict = {}
    now = 1800000000
    bg = asyncio.run(maintenance._nte_official_background(_vault_ctx(fetcher, webhook, now), record,
                                                          allow_upload=True))
    assert bg is not None and bg["source"] == "official-vault"
    # Identity is the SERVED hash: Discord sanitized 53 header bytes, so the
    # publisher hash must NOT be what cards verify against (live-probe finding).
    assert bg["sha256"] == media["video_served_sha256"] != media["video_sha256"]
    assert bg["image_sha256"] == media["image_sha256"]
    assert bg["video"].startswith("https://cdn.discordapp.com/attachments/")
    assert len(webhook.uploads) == 2 and len(record["media_vault"]) == 2
    manifest_reads = sum(1 for u in fetcher.calls if u.endswith("AllFiles.xml"))
    assert manifest_reads == 1
    # Second poll inside the throttle window: ledger answers, nothing re-uploaded.
    bg2 = asyncio.run(maintenance._nte_official_background(_vault_ctx(fetcher, webhook, now + 3600), record,
                                                           allow_upload=True))
    assert bg2 == bg and len(webhook.uploads) == 2


def test_nte_official_wrong_zip_md5_and_unset_secret_fail_open():
    """A manifest whose zip checksum lies must yield nothing (peebify stays the
    fallback), and no vault secret means no publisher reads at all."""
    urls, media = _synth_official_chain(corrupt_zip_md5=True)
    fetcher, webhook = _OfficialFetcher(urls, media), _VaultWebhook()
    record: dict = {}
    assert asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, 1800000000), record, allow_upload=True)) is None
    assert webhook.uploads == []
    quiet = _OfficialFetcher(urls, media)
    assert asyncio.run(maintenance._nte_official_background(
        _vault_ctx(quiet, webhook, 1800000000, secret=False), {}, allow_upload=True)) is None
    assert quiet.calls == []  # off means off: not one publisher request


def test_nte_vault_background_observation_owner_and_resolution():
    """Vault backgrounds ride the same observation/owner/resolution guards as the
    peebify feed: hash-churn tracking, unique official-launch association, and
    full-digest verification before a card may carry them."""
    import hashlib

    def vault_bg(tag):
        vsha = hashlib.sha256(f"v-{tag}".encode()).hexdigest()
        isha = hashlib.sha256(f"i-{tag}".encode()).hexdigest()
        return {"video": f"https://cdn.discordapp.com/attachments/111/222/nte-{vsha[:12]}.mp4",
                "sha256": vsha, "image": f"https://cdn.discordapp.com/attachments/111/222/nte-{isha[:12]}.webp",
                "image_sha256": isha, "source": "official-vault"}
    start = 1800000000
    record: dict = {}
    assert maintenance._nte_background_observation(record, vault_bg("a"), start - 100)
    assert not record["nte_background"]["image_changed"]
    assert maintenance._nte_background_observation(record, vault_bg("b"), start + 1)
    assert record["nte_background"]["image_changed"]
    assert record["nte_background"]["video"].startswith("https://cdn.discordapp.com/")
    plans = {"1.7": {"maint_start_ts": start, "maint_provenance": "official"}}
    assert maintenance._nte_background_owner(record, plans, start + 1)

    class F:
        async def verify_vault_video(self, url, digest):
            return digest == record["nte_background"]["sha256"]
        async def verify_vault_image(self, url, digest):
            return digest == record["nte_background"]["image_sha256"]
    async def check():
        ctx = type("Ctx", (), {"now": start + 1, "versions": {}, "fetcher": F()})()
        lock = {}
        memo = record["nte_background"]
        tier, url = await maintenance.resolve_launch_media(ctx, GAMES["nte"], "1.7",
            {"nte_observed_background": memo}, lock, basic_info={}, program_pins={}, kuro_media={})
        assert (tier, url) == (1, memo["video"])
        assert await maintenance._verify_launch_artwork(ctx.fetcher, memo["image"], ctx.now,
                                                        expected_sha256=memo["image_sha256"])
        assert not await maintenance._verify_launch_video(ctx.fetcher, memo["video"], ctx.now,
                                                          expected_sha256="0" * 64)
    asyncio.run(check())


def test_nte_vault_url_expiry_parsers_and_bot_resign():
    """Signed vault URLs expire in ~24 h and bare URLs 404 (live probes), so the
    ledger re-signs via a read-only bot message fetch when the bot token is
    present — and provably never calls the API when it is not."""
    from gamexpress.sources import nte_official as off

    signed = ("https://cdn.discordapp.com/attachments/1586403993020534834/1586406991280996392/"
              "nte-bed51c836c83.mp4?ex=6b313024&is=6b2fdea4&hm=6c10c652a92bcd0a4ac3db524fb6022692688a94f37ab305343e280fd046974c&")
    # The URL's second segment is the attachment id, not the message id (live
    # probe 2026-12-29) — vault_ids returns it as-is; refresh must not fetch by it.
    assert off.vault_ids(signed) == ("1586403993020534834", "1586406991280996392")
    assert off.vault_expiry(signed) == 0x6B313024
    assert off.vault_expiry(signed.split("?")[0]) == 0
    assert off.vault_ids("https://example.com/x") is None

    urls, media = _synth_official_chain()
    fetcher = _OfficialFetcher(urls, media)
    webhook = _VaultWebhook(fetcher)
    record: dict = {}
    now = 1800000000
    bg = asyncio.run(maintenance._nte_official_background(_vault_ctx(fetcher, webhook, now), record,
                                                          allow_upload=True))
    assert bg is not None and fetcher.bot_calls == []  # no token yet: no API call attempted
    # Expired/unsigned ledger URL + token present: re-signed in place, no re-upload.
    bg2 = asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, now + 3600, token=True), record, allow_upload=False))
    assert bg2 is not None and len(webhook.uploads) == 2
    assert bg2["video"].endswith("?ex=6be00000&hm=deadbeef") and bg2["sha256"] == bg["sha256"]
    assert len(fetcher.bot_calls) == 2  # video + image re-signed
    assert all(h.get("Authorization") == "Bot fake-bot-token" for _, h in fetcher.bot_calls)
    entry = record["media_vault"][media["video_sha256"]]
    assert entry["url"] == bg2["video"] and entry["served_sha256"] == bg["sha256"]
    # Fresh again: a further poll inside the signature window does not re-fetch.
    bg3 = asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, now + 7200, token=True), record, allow_upload=False))
    assert bg3 is not None and len(fetcher.bot_calls) == 2


def test_nte_vault_refresh_failure_backs_off_without_reupload():
    """A bot fetch that fails (live shape: HTTP 403 on every vault message when
    the bot cannot read #media-vault) stamps the ledger entry and backs off
    instead of re-calling the API — and re-logging — on every monitor run.
    `_vault_upload` on a ledger hit never re-uploads the same media: it
    returns the stale tuple and downstream verification falls back.
    Failures stay fail-open (stale URL / peebify)."""
    urls, media = _synth_official_chain()
    fetcher = _OfficialFetcher(urls, media)
    webhook = _VaultWebhook(fetcher)
    record: dict = {}
    now = 1800000000
    bg = asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, now), record, allow_upload=True))
    assert bg is not None and len(webhook.uploads) == 2
    fetcher.serve.clear()
    fetcher.messages.clear()  # the bot message fetch now fails for every entry (403 shape: None)

    async def _failing_fetch(webhook_url, message_id):
        return None  # webhook re-read fails too (live 404 shape)

    webhook.fetch = _failing_fetch
    expired_now = now + 48 * 3600  # stub URLs are unsigned (expiry 0 => expired)
    bg2 = asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, expired_now, token=True), record, allow_upload=False))
    assert bg2 is not None and bg2["video"] == bg["video"]  # stale URL kept, fail-open
    assert len(webhook.uploads) == 2  # no re-upload
    assert len(fetcher.bot_calls) == 2  # one attempt per entry (video + image)
    for entry in record["media_vault"].values():
        assert entry.get("refresh_failed_at") == expired_now
    # Backoff: immediate re-polls (the every-ten-minutes shape) make no API call.
    bg3 = asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, expired_now + 600, token=True), record, allow_upload=False))
    assert bg3 is not None and len(fetcher.bot_calls) == 2
    # After the backoff window the refresh is attempted again.
    asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, expired_now + 6 * 3600 + 600, token=True), record, allow_upload=False))
    assert len(fetcher.bot_calls) == 4
    # `_vault_upload` on a ledger hit while backing off: same media for the
    # same version is NOT uploaded a second time — the stale tuple comes back
    # (verification then fails closed to peebify/direct, exactly as before).
    uploads_before = len(webhook.uploads)
    stale_entry = record["media_vault"][media["video_sha256"]]
    result = asyncio.run(maintenance._vault_upload(
        _vault_ctx(fetcher, webhook, expired_now + 6 * 3600 + 900, token=True), record,
        media["video_bytes"], filename=f"nte-{media['video_sha256'][:12]}.mp4",
        content_type="video/mp4", sha256=media["video_sha256"], kind="video"))
    assert result == (stale_entry["url"], stale_entry["served_sha256"]) == (bg["video"], bg["sha256"])
    assert len(webhook.uploads) == uploads_before  # no duplicate vault message
    assert len(fetcher.bot_calls) == 4  # still backing off: no new fetch either


def test_nte_vault_refresh_recovers_via_webhook_reread_without_bot():
    """The vault webhook re-reads its own uploaded message
    (`DiscordClient.fetch`): refresh succeeds with no bot token configured at
    all, the ledger URL is re-signed in place, and nothing is re-uploaded —
    the live 403 shape (bot fetch failing on every entry) never arises."""
    urls, media = _synth_official_chain()
    fetcher = _OfficialFetcher(urls, media)
    webhook = _VaultWebhook(fetcher)
    record: dict = {}
    now = 1800000000
    bg = asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, now), record, allow_upload=True))
    assert bg is not None and len(webhook.uploads) == 2
    uploaded_urls = {mid: m["attachments"][0]["url"] for mid, m in fetcher.messages.items()}

    async def _fetch(webhook_url, message_id):
        base = uploaded_urls.get(str(message_id))
        if base is None:
            return None
        return {"id": str(message_id),
                "attachments": [{"filename": base.rsplit("/", 1)[-1],
                                 "url": base + "?ex=6be00000&hm=deadbeef"}]}

    webhook.fetch = _fetch  # instance fake: the shared _VaultWebhook stays fetch-less
    fetcher.serve.clear()  # the bot-token fetch would now fail (403 shape: None) everywhere
    expired_now = now + 48 * 3600  # stub URLs are unsigned (expiry 0 => expired)
    bg2 = asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, expired_now, token=False), record, allow_upload=False))
    assert bg2 is not None and bg2["video"] != bg["video"] and "?ex=6be00000" in bg2["video"]
    assert fetcher.bot_calls == []  # webhook re-read only; no bot token was configured
    assert len(webhook.uploads) == 2  # re-signed in place: no duplicate vault message
    for entry in record["media_vault"].values():
        assert entry["refreshed_at"] == expired_now and "refresh_failed_at" not in entry


def test_nte_vault_refresh_webhook_reject_falls_back_to_bot():
    """A webhook reply that cannot be used — wrong message id, or a filename
    mismatch — is rejected (each shape diagnosed by its own log label) and
    the bot-token fetch answers instead; nothing is re-uploaded either way."""
    for mode in ("id-mismatch", "filename-mismatch"):
        urls, media = _synth_official_chain()
        fetcher = _OfficialFetcher(urls, media)
        webhook = _VaultWebhook(fetcher)
        record: dict = {}
        now = 1800000000
        bg = asyncio.run(maintenance._nte_official_background(
            _vault_ctx(fetcher, webhook, now), record, allow_upload=True))
        assert bg is not None and len(webhook.uploads) == 2
        uploaded_urls = {mid: m["attachments"][0]["url"] for mid, m in fetcher.messages.items()}

        async def _fetch(webhook_url, message_id, _mode=mode, _urls=uploaded_urls):
            base = _urls.get(str(message_id))
            if base is None:
                return None
            filename = base.rsplit("/", 1)[-1]
            if _mode == "filename-mismatch":
                filename = "wrong-name.bin"
            return {"id": "999999999999999999" if _mode == "id-mismatch" else str(message_id),
                    "attachments": [{"filename": filename,
                                     "url": base + "?ex=6be00000&hm=deadbeef"}]}

        webhook.fetch = _fetch  # fetcher.serve kept: the bot-token fetch can answer
        expired_now = now + 48 * 3600  # stub URLs are unsigned (expiry 0 => expired)
        bg2 = asyncio.run(maintenance._nte_official_background(
            _vault_ctx(fetcher, webhook, expired_now, token=True), record, allow_upload=False))
        assert bg2 is not None and bg2["video"] != bg["video"] and "?ex=6be00000" in bg2["video"]
        assert len(fetcher.bot_calls) == 2  # bot fallback served both entries (video + image)
        assert len(webhook.uploads) == 2  # still no duplicate vault message
        for entry in record["media_vault"].values():
            assert entry["refreshed_at"] == expired_now and "refresh_failed_at" not in entry


def test_nte_vault_refresh_detects_webhook_drift_and_stamps_fingerprint():
    """Vault uploads fingerprint the uploading webhook id into the ledger
    entry. If the configured DISCORD_WEBHOOK_MEDIA_VAULT later points at a
    different webhook, refresh skips the doomed webhook re-read (the messages
    belong to another webhook) and goes straight to the bot fallback — the
    rotation-recovery path — instead of failing every attempt with an
    unexplained HTTP 404. Entries without a stored fingerprint (uploaded
    before fingerprinting) refresh exactly as before."""
    urls, media = _synth_official_chain()
    fetcher = _OfficialFetcher(urls, media)
    webhook = _VaultWebhook(fetcher)
    record: dict = {}
    now = 1800000000
    bg = asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, now), record, allow_upload=True))
    assert bg is not None and len(webhook.uploads) == 2
    from gamexpress.discord import webhook_fingerprint
    expected_fp = webhook_fingerprint("https://discord.com/api/webhooks/111/token")
    for entry in record["media_vault"].values():
        assert entry["webhook_fp"] == expected_fp
    # Real message ids stamped at upload (fake ids 9101/9102 — NOT the CDN
    # attachment-id segments 223/224 in the URLs).
    assert {entry.get("message_id") for entry in record["media_vault"].values()} == {"9101", "9102"}
    # Drift: the secret now points at a different webhook id (222). The
    # webhook re-read would 404 (wrong owner) and must be skipped — but the
    # bot fallback is the rotation-recovery path, so it still runs and
    # re-signs. No re-upload either way.
    drift_ctx = _vault_ctx(fetcher, webhook, now + 48 * 3600, token=True)
    drift_ctx.settings.env["DISCORD_WEBHOOK_MEDIA_VAULT"] = \
        "https://discord.com/api/webhooks/222/token"
    fetcher.bot_calls.clear()

    async def _fetch_must_not_run(webhook_url, message_id):
        raise AssertionError("webhook re-read must be skipped on fingerprint drift")

    webhook.fetch = _fetch_must_not_run
    bg2 = asyncio.run(maintenance._nte_official_background(drift_ctx, record, allow_upload=False))
    assert bg2 is not None and bg2["video"] != bg["video"] and "?ex=6be00000" in bg2["video"]  # bot re-signed
    assert len(fetcher.bot_calls) == 2  # one bot fetch per entry (video + image)
    assert len(webhook.uploads) == 2  # and certainly no re-upload
    for entry in record["media_vault"].values():
        assert "refresh_failed_at" not in entry and entry["refreshed_at"] == now + 48 * 3600
    # Legacy entries (no fingerprint): refresh proceeds as before — the bot
    # fetch answers and re-signs, because the bot path does not depend on the
    # webhook credential at all. Strip the fresh signature so the entries are
    # expired again, then drop the fingerprint.
    for entry in record["media_vault"].values():
        entry.pop("webhook_fp", None)
        entry.pop("refresh_failed_at", None)
        entry["url"] = entry["url"].split("?", 1)[0]
    del webhook.fetch
    bg3 = asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, now + 48 * 3600 + 600, token=True), record, allow_upload=False))
    assert bg3 is not None and len(fetcher.bot_calls) == 4  # bot re-sign attempted again


def test_nte_vault_refresh_discovers_legacy_message_id_via_bot_list():
    """Pre-message_id ledger entries carry only the CDN attachment id in the
    URL path (live probes 2026-12-29: that segment 404s 10008 under both the
    webhook and bot credentials; the channel-listed message id fetches 200).
    Refresh discovers the real id with one bot channel list matched on
    filename + attachment path, persists it on the entry, and re-signs via
    the webhook re-read by the REAL id — still no re-upload."""
    urls, media = _synth_official_chain()
    fetcher = _OfficialFetcher(urls, media)
    webhook = _VaultWebhook(fetcher)
    record: dict = {}
    now = 1800000000
    bg = asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, now), record, allow_upload=True))
    assert bg is not None and len(webhook.uploads) == 2
    real_ids = {e["message_id"] for e in record["media_vault"].values()}
    assert len(real_ids) == 2
    for entry in record["media_vault"].values():
        del entry["message_id"]  # legacy shape: only the CDN URL (attachment-id segment)
    by_mid = {mid: m["attachments"][0]["url"] for mid, m in fetcher.messages.items()}
    seen: list[str] = []

    async def _fetch(webhook_url, message_id):
        seen.append(str(message_id))
        base = by_mid.get(str(message_id))
        if base is None:
            return None
        return {"id": str(message_id),
                "attachments": [{"filename": base.rsplit("/", 1)[-1],
                                 "url": base + "?ex=6be00000&hm=deadbeef"}]}

    webhook.fetch = _fetch
    fetcher.bot_calls.clear()
    expired_now = now + 48 * 3600
    bg2 = asyncio.run(maintenance._nte_official_background(
        _vault_ctx(fetcher, webhook, expired_now, token=True), record, allow_upload=False))
    assert bg2 is not None and bg2["video"] != bg["video"] and "?ex=6be00000" in bg2["video"]
    assert seen and set(seen) == real_ids  # webhook re-read used REAL ids, never attachment ids
    for entry in record["media_vault"].values():
        assert entry["message_id"] in real_ids and entry["refreshed_at"] == expired_now
    assert len(webhook.uploads) == 2  # discovered + re-signed in place; no re-upload


def test_discord_error_detail_redacts_and_bounds():
    """The webhook re-read failure log carries Discord's redacted error code
    so a wrong/rotated webhook credential (10015 Unknown Webhook) is
    distinguishable from a deleted message (10008 Unknown Message) — without
    ever logging a webhook URL or token."""
    from gamexpress.discord import _discord_error_detail
    assert _discord_error_detail('{"code": 10015, "message": "Unknown Webhook"}') == \
        " (code 10015: Unknown Webhook)"
    assert _discord_error_detail('{"code": 10008, "message": "Unknown Message"}') == \
        " (code 10008: Unknown Message)"
    assert _discord_error_detail("<html>502 Bad Gateway</html>") == ""
    assert _discord_error_detail("") == ""
    assert _discord_error_detail('{"message": "Unknown Webhook"}') == ""
    assert _discord_error_detail('{"code": true, "message": "Unknown Webhook"}') == ""
    assert _discord_error_detail('{"code": "10015", "message": "Unknown Webhook"}') == ""
    leaked = _discord_error_detail(
        '{"code": 10015, "message": "see https://discord.com/api/webhooks/111/SECRETTOKEN"}')
    assert "SECRETTOKEN" not in leaked and "/webhooks/…" in leaked
    detail = _discord_error_detail('{"code": 50001, "message": "' + "x" * 300 + '"}')
    assert detail.startswith(" (code 50001: ") and detail.endswith(")") and len(detail) <= 100


def _endfield_slot(video_bytes, image_bytes, *, bad_md5=False):
    import hashlib

    from gamexpress.sources import nte_official
    slot = {"video": "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/1a/ac/1aaccbf685888149b299a1a854d68546.mp4",
            "image": "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/YDUTE5gscDZ229CW/b7/c2/b7c23b1626958a976a6140fe27a3621b.webp",
            "image_md5": "0" * 32 if bad_md5 else nte_official.md5_hex(image_bytes)}
    media = {"video_bytes": video_bytes, "image_bytes": image_bytes,
             "video_sha256": hashlib.sha256(video_bytes).hexdigest(),
             "image_sha256": hashlib.sha256(image_bytes).hexdigest(),
             "video_served_sha256": hashlib.sha256(video_bytes[:44] + b"\x00" * 53 + video_bytes[97:]).hexdigest()}
    return slot, {slot["video"]: video_bytes, slot["image"]: image_bytes}, media


def test_endfield_official_vault_uploads_once_and_injects_served_identity():
    """Official slot -> download once -> vault upload -> served-hash identity;
    unchanged slot reuses the ledger (no re-download), plan injection swaps
    delivery URLs while the hg-cdn owner-proof memo stays intact."""
    video = b"\x00\x00\x00\x18ftypmp42" + b"E" * 4096
    image = b"RIFF" + bytes(4) + b"WEBP" + b"I" * 2048
    slot, urls, media = _endfield_slot(video, image)
    fetcher = _OfficialFetcher(urls, media)
    webhook = _VaultWebhook(fetcher)
    record: dict = {}
    now = 1800000000
    bg = asyncio.run(maintenance._endfield_official_background(
        _vault_ctx(fetcher, webhook, now), record, slot, allow_upload=True))
    assert bg is not None and bg["source"] == "official-vault"
    assert bg["sha256"] == media["video_served_sha256"] != media["video_sha256"]
    assert bg["image_sha256"] == media["image_sha256"]
    assert len(webhook.uploads) == 2 and len(record["media_vault"]) == 2
    hg_downloads = [u for u in fetcher.calls if "hg-cdn.hoyoverse" in u or "hg-cdn.com" in u]
    assert len(hg_downloads) == 2
    bg2 = asyncio.run(maintenance._endfield_official_background(
        _vault_ctx(fetcher, webhook, now + 600), record, slot, allow_upload=False))
    assert bg2 == bg and len(webhook.uploads) == 2
    assert len([u for u in fetcher.calls if "hg-cdn.com" in u]) == 2  # ledger answered
    # Injection: delivery URLs swap, owner identity untouched, memo not mutated.
    memo = {"video": slot["video"], "image": slot["image"], "owner": "1.7", "first_seen": now}
    injected = maintenance._endfield_plan_background(memo, bg, slot["video"])
    assert injected["video"] == bg["video"] and injected["sha256"] == bg["sha256"]
    assert injected["image"] == bg["image"] and injected["owner"] == "1.7"
    assert memo["video"] == slot["video"]
    stale = maintenance._endfield_plan_background(memo, bg, "https://gl-utils-public.hg-cdn.com/other.mp4")
    assert stale["video"] == slot["video"]  # vault built for a different slot never injects
    # Association identity still tracks the official slot, not the vault copy.
    record2: dict = {}
    assert maintenance._endfield_background_observation(record2, slot, now)
    assert record2["endfield_background"]["video"] == slot["video"]


def test_endfield_vault_oversize_bad_md5_and_unset_secret():
    """Fail-open edges: >24 MiB video skips the vault (and is not re-downloaded),
    a publisher-MD5 mismatch skips only the image, no secret means zero reads."""
    image = b"RIFF" + bytes(4) + b"WEBP" + b"I" * 512
    big_video = b"\x00\x00\x00\x18ftypmp42" + b"B" * (24 * 1024 * 1024)
    slot, urls, media = _endfield_slot(big_video, image)
    fetcher = _OfficialFetcher(urls, media)
    webhook = _VaultWebhook(fetcher)
    record: dict = {}
    bg = asyncio.run(maintenance._endfield_official_background(
        _vault_ctx(fetcher, webhook, 1800000000), record, slot, allow_upload=True))
    assert bg is not None and bg["video"] == "" and bg["image_sha256"] == media["image_sha256"]
    assert record["endfield_official_vault"]["video_oversize"] is True
    video_reads = [u for u in fetcher.calls if u == slot["video"]]
    bg2 = asyncio.run(maintenance._endfield_official_background(
        _vault_ctx(fetcher, webhook, 1800000600), record, slot, allow_upload=True))
    assert bg2 == bg and [u for u in fetcher.calls if u == slot["video"]] == video_reads

    slot2, urls2, media2 = _endfield_slot(b"\x00\x00\x00\x18ftypmp42" + b"E" * 1024, image, bad_md5=True)
    fetcher2 = _OfficialFetcher(urls2, media2)
    record2: dict = {}
    bg3 = asyncio.run(maintenance._endfield_official_background(
        _vault_ctx(fetcher2, _VaultWebhook(fetcher2), 1800000000), record2, slot2, allow_upload=True))
    assert bg3 is not None and bg3["video"] and bg3["image"] == ""  # bad-MD5 image skipped only

    quiet = _OfficialFetcher(urls, media)
    assert asyncio.run(maintenance._endfield_official_background(
        _vault_ctx(quiet, _VaultWebhook(quiet), 1800000000, secret=False), {}, slot, allow_upload=True)) is None
    assert quiet.calls == []


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"FAIL {name}: {exc!r}")
                import traceback
                traceback.print_exc()
    print("ALL PASS" if not failures else f"{failures} FAILED")
    sys.exit(1 if failures else 0)
