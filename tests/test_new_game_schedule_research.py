"""Read-only source examples for the still-disabled NTE/Endfield schedule work.

These are excerpts, not a claim that source intake or version association is complete.
"""
import asyncio
import contextlib
import copy
import io
import json
import sys
import tempfile
import types
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gamexpress import cards, maintenance, schedule  # noqa: E402
from gamexpress.config import Ping, load_games  # noqa: E402
from gamexpress.models import Item  # noqa: E402
from gamexpress.sources import (  # noqa: E402
    endfield,
    new_schedule,
    nte_candidate,
    nte_launcher,  # noqa: E402
)

GAMES = load_games()


def ts(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp())


def item(game, title, text, *, source="x", published="2026-10-22T09:00:00", official=True):
    return Item(source=source, game=game, id="example", url="https://example.com/notice",
                title=title, text=text, published_ts=ts(published), official=official)


def test_nte_real_announcement_and_false_positives():
    g = GAMES["nte"]
    text = ('NTE Version 1.5 Preview Special Program | Airing Soon\n'
            'The NTE Version 1.5 "Once Upon a Glitched Call" Preview Special Program '
            'airs October 28, 2026, at 19:30 (UTC+8). Be sure to tune in, Appraiser!')
    post = item("nte", "", text)
    assert schedule.wants(g)(text)
    assert schedule.is_program_announcement(g, text)
    e = schedule.extract(g, post)
    assert e.version == "1.5"
    assert e.fields["program_ts"] == ts("2026-10-28T11:30:00")
    assert e.fields["version_name"] == "Once Upon a Glitched Call"
    assert not schedule.is_program_announcement(g, text.replace("airs October", "aired October"))
    assert not schedule.is_program_announcement(g, text + " Thanks for watching!")
    assert not schedule.is_program_announcement(g, text, title="Special Program Giveaway Event")


def test_nte_real_patch_notes_maintenance_no_invented_preload():
    g = GAMES["nte"]
    title = "Version 1.5 [Once Upon a Glitched Call] Patch Notes"
    body = ("Hey Appraiser,\nNTE will undergo maintenance on Nov 11, 06:00 – 11:00 (UTC+8). "
            "Once it's done, the all-new Version 1.5 goes live. "
            '"Pink Paws Heist" will be temporarily unavailable starting Nov 11, 05:30 (UTC+8).\n'
            "[Maintenance & Compensation]\n"
            "● Maintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8)\n"
            "● Maintenance Compensation: Annulith x300")
    post = item("nte", title, body, source="nte", published="2026-11-09T00:00:00")
    assert schedule.wants(g)(title)
    e = schedule.extract(g, post)
    assert e and e.version == "1.5" and e.kind == "maintenance"
    assert e.fields["maint_start_ts"] == ts("2026-11-10T22:00:00")
    assert e.fields["maint_end_ts"] == ts("2026-11-11T03:00:00")
    assert "preinstall_ts" not in e.fields
    assert schedule.classify(g, item("nte", title, body, source="reddit", official=False)) is None
    assert schedule.classify(g, item("nte", title, "New items and story quests.", source="nte")) is None


def test_endfield_real_notice_preload_end_is_not_a_start():
    g = GAMES["endfield"]
    title = "[Meeting You in the World o'Shrooms] Version Pre-Download & Update Notice"
    body = ("Pre-download for the [Meeting You in the World o'Shrooms] version of Arknights: Endfield "
            "is now available.\nAdditionally, we plan to begin maintenance for the game client "
            "version update on Nov. 25, 2026 at 06:00 (UTC+8).\n"
            "Mobile pre-download will end on Nov. 25, 2026 at 05:30 (UTC+8).\n"
            "Version Maintenance Time\nAsia Server: Nov. 25, 2026 at 06:00 – "
            "Nov. 25, 2026 at 12:00 (UTC+8)\nAmericas / Europe Server: "
            "Nov. 24, 2026 at 17:00 – Nov. 24, 2026 at 23:00 (UTC-5)")
    post = item("endfield", title, body, source="endfield", published="2026-11-22T23:00:00")
    e = schedule.extract(g, post)
    assert e and e.kind == "maintenance" and e.version is None
    assert e.fields["maint_start_ts"] == ts("2026-11-24T22:00:00")
    assert e.fields["maint_end_ts"] == ts("2026-11-25T04:00:00")
    assert "preinstall_ts" not in e.fields
    # A stable publisher-name identity, never a guessed number; availability is
    # first-observed, not the article publication or the mobile ending time.
    now = ts("2026-11-23T00:00:00")
    plans = maintenance.resolve_version_plans(g, {}, [post], {}, {}, now)
    key = "name:Meeting You in the World o'Shrooms"
    assert set(plans) == {key}
    plan = plans[key]
    assert plan["preinstall_ts"] == now and plan["preinstall_observed"]
    assert plan["preinstall_provenance"] == "observed"
    assert plan["maint_start_ts"] == ts("2026-11-24T22:00:00")
    assert plan["maint_end_ts"] == ts("2026-11-25T04:00:00")
    assert plan["live_ts"] is None
    saved = {key: {"observed_preinstall_ts": now}}
    later = maintenance.resolve_version_plans(g, {}, [post], {}, {}, now + 300, maintenance_versions=saved)
    assert later[key]["preinstall_ts"] == now
    payload = cards.maintenance_payload(g, key, "preload", start_ts=now, observed=True)
    assert "Observed available in" not in json.dumps(payload) and "name:" not in json.dumps(payload)
    assert f"<t:{now}:f>" in json.dumps(payload)


def test_endfield_future_reveal_announcement_is_not_a_numeric_version():
    g = GAMES["endfield"]
    text = ("🎁Arknights: Endfield New Version & 2.0 Reveal Special Program "
            "will air on Nov. 21 at 19:30 (UTC+8).")
    post = item("endfield", "", text, published="2026-11-16T03:00:04")
    assert schedule.wants(g)(text)
    assert schedule.is_program_announcement(g, text)
    e = schedule.extract(g, post)
    assert e and e.version is None
    assert e.fields["program_ts"] == ts("2026-11-21T11:30:00")


def test_endfield_greeting_opened_preview_program_announcement():
    # The real 1.5 announcement (posted Aug 18, aired Aug 21 19:30 UTC+8) opens
    # with the publisher's greeting. A bare "thank you" veto must not hide a
    # real announcement — only recap phrasing (thanks for watching/tuning) may.
    g = GAMES["endfield"]
    text = ("Dear Endministrator, \n\nThank you for your continued interest and support of "
            "Arknights: Endfield. Here is the latest intel about the upcoming content.\n\n"
            "We will release the Arknights: Endfield [Dreamscape of Wind and Snow] version "
            "preview program on August 21 at 19:30 (UTC+8). The program will showcase the new "
            "content coming in the upcoming version, along with the latest development updates."
            "\n\nThank you for your continued support.")
    post = item("endfield", "", text, published="2026-08-18T03:00:01")
    assert schedule.wants(g)(text)
    assert schedule.is_program_announcement(g, text)
    e = schedule.extract(g, post)
    assert e and e.fields["program_ts"] == ts("2026-08-21T11:30:00")
    # The publisher named the stream "version preview program"; the verb
    # "showcase" in the body must not hijack the card's noun.
    assert e.fields["program_name"] == "Preview Program"
    schedule.assign_endfield_identities(g, [e], {})
    assert e.version == "name:Dreamscape of Wind and Snow"
    assert e.fields["version_name"] == "Dreamscape of Wind and Snow"
    # A recap phrasing still vetoes, both at the headline and in the body.
    assert not schedule.is_program_announcement(g, text + " Thanks for watching!")
    assert not schedule.is_program_announcement(g, text, title="Version Preview Program — Thanks for watching!")


def test_nte_patch_board_extraction_and_merge():
    g = GAMES["nte"]
    text = ("NTE will undergo maintenance on Nov 11, 06:00 – 11:00 (UTC+8).\n"
            "● Maintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8)\n"
            "● New Limited S-Class Character: Elyms\n"
            "Availability: Nov 11 (after update) – Dec 2, 05:59 (UTC+8)\n"
            'Board Details: The "Android Dreams" Limited Board features the S-class character Elyms, '
            "along with A-class characters Mint, Edgar, and Adler.\n"
            "● New Limited S-Class Arc: Echoes on Hold\n"
            "● Limited S-Class Character Rerun: Shinku\n"
            "Availability: Nov 11 (after update) – Dec 2, 05:59 (UTC+8)\n"
            'Board Details: The "Before the Dawn" Limited Board features the exclusive S-class '
            "character Shinku, along with A-class characters Mint, Edgar, and Adler.")
    post = item("nte", "Version 1.5 [Once Upon a Glitched Call] Patch Notes", text, source="nte")
    extracts = schedule.extract_all(g, post)
    assert [e.kind for e in extracts] == ["maintenance", "banner"]
    assert extracts[1].fields["banner_five"] == ["Elyms", "Shinku"]
    assert extracts[1].fields["banner_four"] == ["Mint", "Edgar", "Adler"]
    data = schedule.merge(g, "1.5", extracts, {}, {}, {}, ts("2026-11-09T00:00:00"), [])
    assert data["banners"]["phase1"] == ["Elyms", "Shinku"]
    assert data["banners"]["phase1_4"] == ["Mint", "Edgar", "Adler"]
    assert "preinstall_ts" not in data
    program = item("nte", "", 'NTE Version 1.5 Preview Special Program | Airing Soon\n'
                   'The NTE Version 1.5 "Once Upon a Glitched Call" Preview Special Program '
                   'airs October 28, 2026, at 19:30 (UTC+8).', published="2026-10-26T00:00:00")
    program_extract = schedule.extract(g, program)
    assert program_extract and program_extract.kind == "program" and program_extract.version == "1.5"
    combined = schedule.merge(g, "1.5", [program_extract, *extracts], {}, {}, {},
                              ts("2026-11-09T00:00:00"), [])
    assert combined["program_ts"] == ts("2026-10-28T11:30:00")
    assert combined["maint_start_ts"] == ts("2026-11-10T22:00:00")
    assert combined["banners"]["phase1"] == ["Elyms", "Shinku"]
    assert "Version 1.5 Special Program" in cards.program_title(g, combined)
    disagreement = text.rsplit("Mint, Edgar, and Adler", 1)[0] + "Mint, Edgar, and Skia."
    assert [e.kind for e in schedule.extract_all(g, replace(post, text=disagreement))] == ["maintenance"]
    no_phase = text.replace("after update", "during event")
    assert [e.kind for e in schedule.extract_all(g, replace(post, text=no_phase))] == ["maintenance"]


def test_endfield_named_and_unnamed_programs_never_guess():
    g = GAMES["endfield"]
    text = ("Arknights: Endfield Core Chapter [Sanctuary of Ink] Version Preview Special Program "
            "goes live on October 6 at 19:30 (UTC+8).")
    p = item("endfield", "", text, published="2026-10-04T10:00:00")
    m = item("endfield", "[Sanctuary of Ink] Version Pre-Download & Update Notice",
             "Pre-download for the [Sanctuary of Ink] version is now available. "
             "We plan to begin maintenance on Oct. 15, 2026 at 06:00 (UTC+8).",
             source="endfield", published="2026-10-12T00:00:00")
    es = [schedule.extract(g, p), schedule.extract(g, m)]
    schedule.assign_endfield_identities(g, es, {})
    assert [e.version for e in es] == ["name:Sanctuary of Ink"] * 2
    assert es[0].fields["version_name"] == "Sanctuary of Ink"
    unnamed = item("endfield", "", "New Version & 2.0 Reveal Special Program will air on "
                   "Nov. 21 at 19:30 (UTC+8).", published="2026-11-16T03:00:04")
    ue = schedule.extract(g, unnamed)
    schedule.assign_endfield_identities(g, [ue], {})
    assert ue.version == f"program:{ts('2026-11-21T11:30:00')}"
    assert "2.0" not in ue.version
    record = {ue.version: {"data": {"program_ts": ue.fields["program_ts"]}}}
    unrelated = schedule.extract(g, m)
    schedule.assign_endfield_identities(g, [unrelated], record)
    assert unrelated.version == "name:Sanctuary of Ink"
    payload_title = cards.program_title(g, {"version": ue.version})
    assert "Upcoming" in payload_title and "program:" not in payload_title


def test_endfield_reviewed_program_link_requires_exact_evidence_and_no_state_collision():
    g = GAMES["endfield"]
    pts = ts("2026-11-21T11:30:00")
    ver = f"program:{pts}"
    name = "Meeting You in the World o'Shrooms"
    program_url = "https://x.com/AKEndfield/status/2122162758519025850"
    notice_url = "https://endfield.gryphline.com/en-us/news/3835"
    notice = item("endfield", f"[{name}] Version Pre-Download & Update Notice",
                  f"Pre-download for the [{name}] version is now available.\n"
                  "Asia Server: Nov. 25, 2026 at 06:00 – Nov. 25, 2026 at 12:00 (UTC+8)\n"
                  "Americas / Europe Server: Nov. 24, 2026 at 17:00 – Nov. 24, 2026 at 23:00 (UTC-5)",
                  source="endfield", published="2026-11-23T00:00:00")
    notice.url = notice_url
    records = {ver: {"data": {"program_ts": pts, "source_url": program_url, "announcement_locked": True}}}
    link = {"_program_links": {ver: {"name": name, "announcement_url": program_url, "notice_url": notice_url, "proof_url": program_url}}}

    def group(post=notice, rec=records, opts=link, maint=None):
        e = schedule.extract(g, post)
        assert e
        schedule.assign_endfield_identities(g, [e], rec, opts, maint)
        return e

    e = group()
    assert e.version == ver and e.fields["endfield_bound_name"] == name
    for bad in (
        {"_program_links": {ver: {"name": name, "announcement_url": program_url + "0", "notice_url": notice_url, "proof_url": program_url}}},
        {"_program_links": {ver: {"name": name, "announcement_url": program_url, "notice_url": notice_url + "0", "proof_url": program_url}}},
        {"_program_links": {ver: {"name": "Another Update", "announcement_url": program_url, "notice_url": notice_url, "proof_url": program_url}}},
        {"_program_links": {ver: {"name": name, "announcement_url": program_url, "notice_url": notice_url, "proof_url": "https://fake.example/claim"}}},
    ):
        e = group(opts=bad)
        assert e.version == "name:" + name and "endfield_bound_name" not in e.fields
    e = group(post=replace(notice, official=False))
    assert e.version == "name:" + name and "endfield_bound_name" not in e.fields
    unlocked = {ver: {"data": {"program_ts": pts, "source_url": program_url}}}
    assert group(rec=unlocked).version == "name:" + name
    assert group(rec={**records, "name:" + name: {}}).version == "name:" + name
    assert group(maint={"name:" + name: {"maintenance": {"status": "posted"}}}).version == "name:" + name

    rec = {}
    data = schedule.merge(g, ver, [group()], rec, {}, {}, pts, [])
    assert data["endfield_bound_name"] == name and data["version_name"] == name
    saved = {ver: {"data": {**records[ver]["data"], **data}}}
    assert group(rec=saved, opts={}).version == ver  # removing the mapping cannot create a second identity
    assert group(opts={}, maint={ver: {"endfield_bound_name": name}}).version == ver
    assert group(rec=saved, opts={}, maint={ver: {"endfield_bound_name": "Different"}}).version is None
    other_program = item("endfield", "", f"Arknights: Endfield Core Chapter [{name}] "
                         "Version Preview Special Program goes live on Nov. 22 at 19:30 (UTC+8).",
                         published="2026-11-16T03:00:04")
    es = [schedule.extract(g, other_program), schedule.extract(g, notice)]
    schedule.assign_endfield_identities(g, es, records, link)
    assert es[1].version != ver and "endfield_bound_name" not in es[1].fields


def test_endfield_reviewed_link_persists_across_schedule_and_maintenance_runs():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    g = GAMES["endfield"]
    name = "Test Update"
    program = item("endfield", "", "New Version & 2.0 Reveal Special Program will air on "
                   "Nov. 21 at 19:30 (UTC+8).", published="2026-11-16T03:00:04")
    program.url = "https://x.com/AKEndfield/status/1234567890123456789"
    notice = item("endfield", f"[{name}] Version Pre-Download & Update Notice",
                  f"Pre-download for the [{name}] version is now available.\n"
                  "Maintenance Time: Nov. 25, 2026 at 06:00 – Nov. 25, 2026 at 12:00 (UTC+8).",
                  source="endfield", published="2026-11-22T23:00:00")
    notice.url = "https://endfield.gryphline.com/en-us/news/1234"
    ver = f"program:{ts('2026-11-21T11:30:00')}"
    receipt = {"name": name, "announcement_url": program.url, "notice_url": notice.url,
               "proof_url": program.url}
    overrides = {"endfield": {"_program_links": {ver: receipt}}}
    env = {"MAINTENANCE_ENABLED": "1", "MAINTENANCE_GAMES": "endfield",
           "DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD": HOOK,
           "DISCORD_WEBHOOK_SCHEDULE_MIRROR_ENDFIELD": "https://discord.com/api/webhooks/9876543210/abc"}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def ctx_at(now, posts, *, opts=None, sends=(), edits=()):
            ctx = make_ctx(path, items={"endfield": posts}, now=now, overrides=opts, **env)
            ctx.games = [g]
            ctx.reachable["endfield"] = True
            ctx.webhook = ScriptedWebhook(list(edits), list(sends))
            return ctx
        ctx = ctx_at(ts("2026-11-16T02:00:00"), [])
        asyncio.run(schedule.run(ctx))
        asyncio.run(maintenance.run(ctx))
        ctx.state.save()
        ctx = ctx_at(ts("2026-11-16T04:00:00"), [program], sends=[
            SendResult(True, 200, message_id="primary"), SendResult(True, 200, message_id="mirror")])
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 2
        record = ctx.state.schedule_records("endfield")[ver]
        assert record["message_id"] == "primary" and record["mirror_message_id"] == "mirror"
        assert record["data"]["announcement_locked"] and record["data"]["source_url"] == program.url
        ctx.state.save()
        ctx = ctx_at(ts("2026-11-23T00:00:00"), [notice], opts=overrides,
                     sends=[SendResult(True, 200, message_id="preload")],
                     edits=[SendResult(True, 200), SendResult(True, 200)])
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends
        assert {mid for mid, _ in ctx.webhook.edits} == {"primary", "mirror"}
        record = ctx.state.schedule_records("endfield")[ver]
        assert record["data"]["endfield_link_evidence"] == receipt
        assert name in json.dumps(ctx.webhook.edits[0][1])
        assert record["data"]["source_url"] == program.url
        assert set(ctx.state.schedule_records("endfield")) == {ver}
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        assert name in json.dumps(ctx.webhook.sends[0])
        assert set(ctx.state.maintenance_record("endfield")["versions"]) == {ver}
        ctx.state.save()
        ctx = ctx_at(ts("2026-11-23T00:10:00"), [notice])
        asyncio.run(schedule.run(ctx))
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends and not ctx.webhook.edits
        assert set(ctx.state.schedule_records("endfield")) == {ver}
        assert set(ctx.state.maintenance_record("endfield")["versions"]) == {ver}

    # Maintenance-only execution can accept and persist the link without schedule
    # running. A later schedule run must reuse it even if the override was removed.
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, items={"endfield": []}, now=ts("2026-11-16T02:00:00"), **env)
        ctx.games = [g]
        asyncio.run(maintenance.run(ctx))
        ctx.state.schedule_records("endfield")[ver] = {
            "status": "posted", "data": {"program_ts": int(ver[8:]), "source_url": program.url,
                                        "announcement_locked": True}}
        ctx.state.save()
        ctx = make_ctx(path, items={"endfield": [notice]}, now=ts("2026-11-23T00:00:00"),
                       overrides=overrides, **env)
        ctx.games = [g]
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="preload")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        state = ctx.state.maintenance_record("endfield")["versions"]
        assert set(state) == {ver} and state[ver]["endfield_link_evidence"] == receipt
        ctx.state.save()
        ctx = make_ctx(path, items={"endfield": [notice]}, now=ts("2026-11-23T00:10:00"), **env)
        ctx.games = [g]
        groups = schedule.version_extracts(ctx, g)
        assert set(groups) == {ver}
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends
        assert set(ctx.state.maintenance_record("endfield")["versions"]) == {ver}


def test_runner_maintenance_only_gathers_publisher_notices():
    from test_smoke import HOOK

    from gamexpress import runner
    from gamexpress.config import load_settings
    from gamexpress.discord import SendResult

    game = replace(GAMES["endfield"], enabled=True, codes={**GAMES["endfield"].codes, "codes_only": False})
    start = ts("2026-11-24T22:00:00")
    notice = item("endfield", "[Example Update] Version Pre-Download & Update Notice",
                  "Version Maintenance Time: Nov. 25, 2026 at 06:00 – Nov. 25, 2026 at 12:00 (UTC+8).",
                  source="endfield", published="2026-11-23T00:00:00")
    class Fetcher:
        def __init__(self, *args, **kwargs):
            pass
        def summary(self):
            return "offline"
    class X:
        def __init__(self, *args):
            self.reachable, self.avatars = {"akendfield"}, {}
        async def items(self, *args):
            return []
    class Hook:
        def __init__(self, *args, **kwargs):
            self.sends, self.unconfirmed_post = [], False
        async def send(self, url, payload, **kwargs):
            self.sends.append((url, payload))
            return SendResult(True, 200, message_id="maint")
    with tempfile.TemporaryDirectory() as tmp:
        settings = load_settings({"STATE_PATH": str(Path(tmp) / "state.json"), "ONLY": "maintenance",
                                  "MAINTENANCE_GAMES": "endfield", "DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD": HOOK,
                                  "REDDIT_ENABLED": "0", "PROGRAM_MEDIA": "0"})
        async def step(now, items):
            read = AsyncMock(return_value=items)
            with patch.object(runner, "Fetcher", Fetcher), patch.object(runner, "XClient", X), \
                 patch.object(runner, "WebhookClient", Hook), patch.object(new_schedule, "fetch_items", read), \
                 patch.object(runner.time, "time", return_value=now):
                ctx = await runner.run_once(settings, games_all={"endfield": game}, overrides={}, session=object())
            assert not ctx.errors, ctx.errors
            assert read.await_count == 1 and ctx.items["endfield"] == items
            return ctx
        seed = asyncio.run(step(start - 3600, []))
        assert not seed.webhook.sends
        started = asyncio.run(step(start + 60, [notice]))
        assert len(started.webhook.sends) == 1
        assert "Maintenance Started" in json.dumps(started.webhook.sends[0][1])
        assert "name:Example Update" in started.state.maintenance_record("endfield")["versions"]
        repeated = asyncio.run(step(start + 120, [notice]))
        assert not repeated.webhook.sends


def test_full_feature_games_keep_guarded_code_discovery_and_dedup():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter, runner
    from gamexpress.models import CodeHit

    async def run():
        for key, seed, tracker in (("nte", "gachafeed:nte", "gachafeed"),
                                   ("endfield", "ogc-case:endfield", "ogc")):
            other = "ogc-case:nte" if key == "nte" else "gachafeed:endfield"
            # Source-neutral discovery must preserve the separate official X path.
            game = replace(GAMES[key], enabled=True, codes={**GAMES[key].codes, "codes_only": False,
                                                          "ready": True, "sources": [seed, other, "x"]})
            now = ts("2026-11-23T00:00:00")
            program = item(key, "", "Version Preview Special Program announcement", published="2026-11-22T23:00:00")
            raw = item(key, "", "New code: Unverified123", published="2026-11-22T23:00:00")
            valid = item(key, "", "New code: MixedCase123\nExpires November 24, 2026 23:59 UTC",
                         published="2026-11-22T23:00:00")
            valid.id = "verified"
            invalid = replace(valid, id="future", published_ts=now + 3601,
                              text="New code: Future123")
            class X:
                calls = 0
                async def official_code_items(self, target, want, since, *, expected_key=key,
                                              accepted=valid, rejected=invalid):
                    self.calls += 1
                    assert target.key == expected_key and want(accepted.text)
                    return [accepted, rejected, replace(accepted, id="not-official", official=False)]
            with tempfile.TemporaryDirectory() as tmp:
                ctx = make_ctx(Path(tmp) / "state.json", now=now, items={key: [program, raw]},
                               codes_table={seed: [CodeHit("Baseline1", tracker)]},
                               **{f"DISCORD_WEBHOOK_NEWS_{key.upper()}": HOOK}, CODES_MARK_EXPIRED="1")
                ctx.games = ctx.code_games = [game]
                ctx.x = X()
                await codeposter.run(ctx)  # nonempty baseline seeds silently
                assert ctx.state.is_bootstrapped("codes", key) and not ctx.webhook.sent
                await runner.gather_code_only_social(ctx)
                assert ctx.items[key] == [program, raw] and ctx.code_social_items[key] == [valid]
                await codeposter.run(ctx)
                assert len(ctx.webhook.sent) == 1
                assert "MixedCase123" in json.dumps(ctx.webhook.sent[0]["payload"])
                assert "Unverified123" not in ctx.state.code_records(key)
                assert "Future123" not in ctx.state.code_records(key)
                rec = ctx.state.code_records(key)["MixedCase123"]
                assert rec["status"] == "posted" and rec["valid_until"] == ts("2026-11-24T23:59:59")
                await codeposter.run(ctx)
                assert len(ctx.webhook.sent) == 1
                other_tracker = "ogc" if key == "nte" else "gachafeed"
                ctx.code_sources.table[seed].append(CodeHit("Shared123", tracker))
                ctx.code_sources.table[other] = [CodeHit("Shared123", other_tracker)]
                await codeposter.run(ctx)
                assert ctx.state.code_records(key)["Shared123"]["status"] == "posted"
                assert len(ctx.webhook.sent) == 2  # one report qualifies
                ctx.now = rec["valid_until"] + 1
                ctx.code_social_items.clear()
                ctx.code_sources.table = {seed: None}
                await codeposter.run(ctx)
                assert "expired_at" not in rec and len(ctx.webhook.sent) == 2
                not_ready = replace(game, codes={**game.codes, "ready": False})
                ctx.code_games = [not_ready]
                await runner.gather_code_only_social(ctx)
                assert ctx.x.calls == 1
    asyncio.run(run())


def test_guarded_official_news_code_provenance_and_publication_time():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit

    for key, seed, tracker, label in (("nte", "gachafeed:nte", "gachafeed", "NTE official news"),
                                      ("endfield", "ogc-case:endfield", "ogc", "Endfield official news")):
        game = replace(GAMES[key], enabled=True, codes={**GAMES[key].codes, "codes_only": False,
                                                        "ready": True, "sources": [seed]})
        now = ts("2026-11-23T00:00:00")
        news = item(key, "", "Redeem Code: NewsCode123\nExpires November 24, 2026 23:59 UTC",
                    source=key, published="2026-11-22T23:00:00")
        future = replace(news, text="Redeem Code: FutureCode123", published_ts=now + 1)
        unknown = replace(news, source="unknown", text="Redeem Code: Unknown123")
        wrong_game = replace(news, game="other", text="Redeem Code: WrongGame123")
        wrong_social = replace(news, source="x", game="other", text="Redeem Code: WrongSocial123")
        undated = replace(news, published_ts=0, text="Redeem Code: Undated123")
        nonofficial = replace(news, official=False, text="Redeem Code: Unofficial123")
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(Path(tmp) / "state.json", now=now, codes_table={seed: [CodeHit("Baseline1", tracker)]},
                           **{f"DISCORD_WEBHOOK_NEWS_{key.upper()}": HOOK})
            ctx.games = ctx.code_games = [game]
            asyncio.run(codeposter.run(ctx))
            assert ctx.state.is_bootstrapped("codes", key) and not ctx.webhook.sent
            ctx.items[key] = [news, future, unknown, wrong_game, undated, nonofficial]
            ctx.code_social_items = {key: [wrong_social]}
            asyncio.run(codeposter.run(ctx))
            assert len(ctx.webhook.sent) == 1
            rendered = json.dumps(ctx.webhook.sent[0]["payload"])
            assert "NewsCode123" in rendered and label in rendered and "HoYoLAB" not in rendered
            records = ctx.state.code_records(key)
            assert records["NewsCode123"]["status"] == "posted"
            assert records["NewsCode123"]["sources"] == [f"{key}_official"]
            assert not any(code in records for code in
                           ("FutureCode123", "Unknown123", "WrongGame123", "WrongSocial123", "Undated123", "Unofficial123"))
            asyncio.run(codeposter.run(ctx))
            assert len(ctx.webhook.sent) == 1


def test_guarded_code_deadlines_survive_outage_and_cannot_be_extended():
    from unittest.mock import AsyncMock

    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.discord import SendResult
    from gamexpress.models import CodeHit
    from gamexpress.state import State

    for key, seed, tracker in (("nte", "gachafeed:nte", "gachafeed"),
                               ("endfield", "ogc-case:endfield", "ogc")):
        for only in (True, False):
            game = replace(GAMES[key], codes={**GAMES[key].codes, "codes_only": only, "guarded": True,
                                            "ready": True, "sources": [seed, "independent:test"]})
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "state.json"
                ctx = make_ctx(path, now=1_800_000_000, codes_table={seed: [CodeHit("Baseline1", tracker,
                               expires_at=1_800_000_020)]}, **{f"DISCORD_WEBHOOK_NEWS_{key.upper()}": HOOK})
                ctx.games, ctx.code_games = ([] if only else [game]), [game]
                asyncio.run(codeposter.run(ctx))
                records = ctx.state.code_records(key)
                assert records["Baseline1"]["valid_until"] == ctx.now + 20 and records["Baseline1"]["durable"]
                ctx.code_sources.table[seed].extend([CodeHit("Pending12", tracker, expires_at=ctx.now + 10),
                                                    CodeHit("Outage123", tracker, expires_at=ctx.now + 10)])
                ctx.webhook.send = AsyncMock(return_value=SendResult(False, 429))  # known failure, not a quorum hold
                asyncio.run(codeposter.run(ctx))
                assert records["Pending12"]["status"] == "pending" and records["Pending12"]["valid_until"] == ctx.now + 10
                assert records["Outage123"]["status"] == "pending" and records["Outage123"]["valid_until"] == ctx.now + 10
                assert ctx.state.save()
                ctx.state = State.load(path)
                ctx.now += 11
                ctx.code_sources.table = {seed: [CodeHit("Pending12", tracker, expires_at=ctx.now + 1000)],
                                          "independent:test": [CodeHit("Pending12", "independent")]}
                asyncio.run(codeposter.run(ctx))
                rec = ctx.state.code_records(key)["Pending12"]
                assert rec["status"] == "rejected" and rec["valid_until"] == 1_800_000_010
                assert ctx.state.code_records(key)["Outage123"]["status"] == "rejected"
                assert not ctx.webhook.sent
                assert ctx.state.save()
                ctx.state = State.load(path)
                ctx.code_sources.table = {seed: None, "independent:test": None}
                asyncio.run(codeposter.run(ctx))
                assert ctx.state.code_records(key)["Pending12"]["status"] == "rejected" and not ctx.webhook.sent

    past = CodeHit("PastCode1", "ogc", expires_at=100)
    assert codeposter.group_hits([past], now=101, codes_only=True)["PastCode1"]["hard_expired_by"] == {"ogc"}
    assert codeposter.group_hits([past], now=101)["PastCode1"]["sources"] == {"ogc"}  # old-game behavior unchanged


def test_guarded_posted_expiry_and_bounded_durable_code_ledger():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter, runner
    from gamexpress.config import load_settings
    from gamexpress.models import CodeHit
    from gamexpress.state import State

    key, seed = "endfield", "ogc-case:endfield"
    game = replace(GAMES[key], codes={**GAMES[key].codes, "ready": True, "sources": [seed, "official:test"]})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, now=1_800_000_000, codes_table={seed: [CodeHit("Baseline1", "ogc")]},
                       DISCORD_WEBHOOK_NEWS_ENDFIELD=HOOK, CODES_MARK_EXPIRED="1")
        ctx.games, ctx.code_games = [], [game]
        asyncio.run(codeposter.run(ctx))
        ctx.code_sources.table["official:test"] = [CodeHit("NewCode12", "endfield_official", verified=True,
                                                         expires_at=ctx.now + 10)]
        asyncio.run(codeposter.run(ctx))
        assert len(ctx.webhook.sent) == 1
        rec = ctx.state.code_records(key)["NewCode12"]
        assert rec["status"] == "posted" and rec["valid_until"] == ctx.now + 10
        ctx.now += 11
        ctx.code_sources.table["official:test"] = [CodeHit("NewCode12", "endfield_official", verified=True,
                                                         expires_at=ctx.now + 1000)]
        asyncio.run(codeposter.run(ctx))
        assert rec["valid_until"] == 1_800_000_010 and "expired_at" not in rec
        assert len(ctx.webhook.sent) == 1
        asyncio.run(codeposter.run(ctx))
        assert len(ctx.webhook.sent) == 1

    with tempfile.TemporaryDirectory() as tmp, patch.object(codeposter, "MAX_GUARDED_CODE_RECORDS", 2):
        ctx = make_ctx(Path(tmp) / "state.json", codes_table={seed: [CodeHit("Baseline1", "ogc"),
                       CodeHit("Baseline2", "ogc"), CodeHit("Baseline3", "ogc")]}, DISCORD_WEBHOOK_NEWS_ENDFIELD=HOOK, CODES_MARK_EXPIRED="1")
        ctx.games, ctx.code_games = [], [game]
        asyncio.run(codeposter.run(ctx))
        assert not ctx.state.is_bootstrapped("codes", key) and not ctx.state.code_records(key)
        assert any("capacity" in w for w in ctx.warnings)
        ctx.code_sources.table[seed] = [CodeHit("Baseline1", "ogc")]
        asyncio.run(codeposter.run(ctx))
        assert ctx.state.is_bootstrapped("codes", key) and not ctx.webhook.sent
        ctx.code_sources.table[seed] += [CodeHit("NewCode12", "ogc"), CodeHit("NewCode34", "ogc")]
        asyncio.run(codeposter.run(ctx))
        assert len(ctx.state.code_records(key)) == 2
        assert [x["method"] for x in ctx.webhook.sent] == ["POST"]
        assert "NewCode34" not in ctx.state.code_records(key)
        assert any("ledger full" in w for w in ctx.warnings)

    # The runner protects configured guarded games even while disabled and retains marked
    # records if their game is absent from a later configuration. Established games still prune.
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        state = State.load(path)
        state.code_records("endfield")["Ambiguous1"] = {"status": "ambiguous", "last_seen": 1}
        state.code_records("nte")["Rejected1"] = {"status": "rejected", "last_seen": 1}
        state.code_records("other")["Durable1"] = {"status": "posted", "last_seen": 1, "durable": True}
        state.code_records("genshin")["OldCode1"] = {"status": "posted", "last_seen": 1}
        assert state.save()
        settings = load_settings({"STATE_PATH": str(path), "ENABLED_FEATURES": "none"})
        with patch.object(runner.time, "time", return_value=1_800_000_000):
            ctx = asyncio.run(runner.run_once(settings, games_all={"nte": GAMES["nte"], "endfield": GAMES["endfield"]},
                                              overrides={}, session=object()))
        assert not ctx.errors
        state = State.load(path)
        assert "Ambiguous1" in state.code_records("endfield") and "Rejected1" in state.code_records("nte")
        assert "Durable1" in state.code_records("other") and "OldCode1" not in state.code_records("genshin")


def test_guarded_deferred_seed_retains_expiry_and_cannot_use_rejected_baseline():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit
    from gamexpress.state import State
    game = replace(GAMES["endfield"], codes={**GAMES["endfield"].codes, "ready": True,
                    "sources": ["ogc-case:endfield", "gachafeed:endfield"]})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, now=1_800_000_000, DISCORD_WEBHOOK_NEWS_ENDFIELD=HOOK,
                       codes_table={"ogc-case:endfield": [CodeHit("OldCode12", "ogc")],
                                    "gachafeed:endfield": [CodeHit("OldCode12", "gachafeed", expired=True,
                                                                  expires_at=1_799_999_900)]})
        ctx.games, ctx.code_games = [], [game]
        asyncio.run(codeposter.run(ctx))
        rec = ctx.state.code_records("endfield")["OldCode12"]
        assert ctx.state.is_bootstrapped("codes", "endfield") and not ctx.webhook.sent
        assert rec["status"] == "seeded" and rec["expiry_disputed"] is True
        assert ctx.state.save()
        ctx.state = State.load(path)
        ctx.code_sources.table["gachafeed:endfield"] = None
        asyncio.run(codeposter.run(ctx))
        assert ctx.state.code_records("endfield")["OldCode12"]["status"] == "seeded"
        assert not ctx.webhook.sent


def test_guarded_post_bootstrap_expired_only_evidence_prevents_resurrection():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit
    from gamexpress.state import State

    for key, seed, tracker, official in (("nte", "gachafeed:nte", "gachafeed", "nte_official"),
                                         ("endfield", "ogc-case:endfield", "ogc", "endfield_official")):
        game = replace(GAMES[key], codes={**GAMES[key].codes, "ready": True, "sources": [seed, "official:test"]})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            ctx = make_ctx(path, now=1_800_000_000, codes_table={seed: [CodeHit("Baseline1", tracker)]},
                           **{f"DISCORD_WEBHOOK_NEWS_{key.upper()}": HOOK})
            ctx.games, ctx.code_games = [], [game]
            asyncio.run(codeposter.run(ctx))
            assert ctx.state.is_bootstrapped("codes", key)
            # A code first appears only as expired on an otherwise healthy, post-seed run.
            ctx.code_sources.table["official:test"] = [CodeHit("OldCode12", official, expired=True,
                                                              expires_at=ctx.now - 100)]
            asyncio.run(codeposter.run(ctx))
            rec = ctx.state.code_records(key)["OldCode12"]
            assert rec["status"] == "rejected" and rec["durable"] is True
            assert rec["valid_until"] == ctx.now - 100 and not ctx.webhook.sent
            assert ctx.state.save()
            ctx.state = State.load(path)
            ctx.now += 60
            # The dated source disappears and an unexpired official claim arrives; no re-post.
            ctx.code_sources.table["official:test"] = [CodeHit("OldCode12", official, verified=True,
                                                              expires_at=ctx.now + 1000)]
            asyncio.run(codeposter.run(ctx))
            rec = ctx.state.code_records(key)["OldCode12"]
            assert rec["status"] == "rejected" and rec["valid_until"] == 1_799_999_900
            assert not ctx.webhook.sent


def test_guarded_undated_expiry_does_not_edit_or_repost():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit
    from gamexpress.state import State

    for key, seed, tracker, official in (("nte", "gachafeed:nte", "gachafeed", "nte_official"),
                                         ("endfield", "ogc-case:endfield", "ogc", "endfield_official")):
        game = replace(GAMES[key], codes={**GAMES[key].codes, "ready": True, "sources": [seed, "official:test"]})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            ctx = make_ctx(path, now=1_800_000_000, codes_table={seed: [CodeHit("Baseline1", tracker)]},
                           **{f"DISCORD_WEBHOOK_NEWS_{key.upper()}": HOOK}, CODES_MARK_EXPIRED="1")
            ctx.games, ctx.code_games = [], [game]
            asyncio.run(codeposter.run(ctx))
            ctx.code_sources.table["official:test"] = [CodeHit("NewCode12", official, verified=True)]
            asyncio.run(codeposter.run(ctx))
            rec = ctx.state.code_records(key)["NewCode12"]
            ctx.code_sources.table["official:test"] = [CodeHit("NewCode12", official, expired=True)]
            ctx.now += 1
            asyncio.run(codeposter.run(ctx))
            assert "expired_at" not in rec and len(ctx.webhook.sent) == 1
            assert ctx.state.save()
            ctx.state = State.load(path)
            ctx.now += 1
            ctx.code_sources.table = {seed: None, "official:test": None}
            asyncio.run(codeposter.run(ctx))
            assert len(ctx.webhook.sent) == 1 and "expired_at" not in ctx.state.code_records(key)["NewCode12"]


def test_guarded_peer_import_preserves_holds_and_earliest_deadlines():
    from gamexpress.state import State

    with tempfile.TemporaryDirectory() as tmp:
        state = State.load(Path(tmp) / "state.json")
        mine = state.code_records("nte")
        mine["Conflict1"] = {"status": "pending", "valid_until": 100, "sources": ["ogc"]}
        mine["LocalDone1"] = {"status": "posted", "message_id": "1", "valid_until": 500}
        mine["BothPending1"] = {"status": "pending", "valid_until": 300, "sources": ["local"]}
        peer = {"codes": {"nte": {
            "Conflict1": {"status": "posted", "message_id": "2", "valid_until": 200},
            "LocalDone1": {"status": "rejected", "valid_until": 150, "expiry_observed_at": 125},
            "BothPending1": {"status": "pending", "valid_until": 250, "sources": ["peer"]},
            "PeerReject1": {"status": "rejected", "valid_until": 120},
            "PeerAmbig1": {"status": "ambiguous"},
            "PeerPosting1": {"status": "posting"},
            "PeerPending1": {"status": "pending", "valid_until": 130},
        }, "genshin": {"NormalPending1": {"status": "pending"}}}}
        assert state.merge_peer(peer, durable_code_games={"nte"}) == 7
        assert mine["Conflict1"]["status"] == "posted" and mine["Conflict1"]["message_id"] == "2"
        assert mine["Conflict1"]["valid_until"] == 100
        assert mine["LocalDone1"]["status"] == "posted" and mine["LocalDone1"]["valid_until"] == 150
        assert mine["LocalDone1"]["expiry_observed_at"] == 125
        assert mine["BothPending1"]["valid_until"] == 250 and mine["BothPending1"]["sources"] == ["local"]
        assert mine["PeerReject1"]["status"] == "rejected" and mine["PeerAmbig1"]["status"] == "ambiguous"
        assert mine["PeerPosting1"]["status"] == "ambiguous" and mine["PeerPending1"]["status"] == "pending"
        assert not state.code_records("genshin")
        assert state.merge_peer(peer, durable_code_games={"nte"}) == 0
        state.prune(now=20_000_000, code_days=1)
        assert all(code in mine for code in ("PeerReject1", "PeerAmbig1", "PeerPosting1", "PeerPending1"))


def test_guarded_failover_imports_remote_holds_before_code_evaluation():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter, runner
    from gamexpress.models import CodeHit

    game = replace(GAMES["endfield"], codes={**GAMES["endfield"].codes, "ready": True,
                                            "sources": ["ogc-case:endfield", "independent:test"]})
    peer = {"codes": {"endfield": {"Already12": {"status": "rejected", "valid_until": 100},
                                     "Unknown12": {"status": "posting"}}},
            "bootstrapped": {"codes:endfield": 1}, "heartbeat": {"last_success": 1, "every_min": 1}}
    class Fetcher:
        async def get_json(self, *args, **kwargs):
            return peer
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=100_000, INSTANCE_ROLE="standby", PEER_STATE_URL="https://example.invalid/state",
                       DISCORD_WEBHOOK_NEWS_ENDFIELD=HOOK,
                       codes_table={"ogc-case:endfield": [CodeHit("Already12", "ogc"), CodeHit("Unknown12", "ogc")],
                                    "independent:test": [CodeHit("Already12", "independent"), CodeHit("Unknown12", "independent")]})
        # Even while the game is disabled, import older peer holds that have no durable flag.
        ctx.games, ctx.code_games, ctx.fetcher = [], [], Fetcher()
        ctx.durable_code_games = {"endfield"}
        asyncio.run(runner.failover_check(ctx))
        assert ctx.active and ctx.state.is_bootstrapped("codes", "endfield")
        ctx.code_games = [game]
        asyncio.run(codeposter.run(ctx))
        records = ctx.state.code_records("endfield")
        assert records["Already12"]["status"] == "rejected" and records["Unknown12"]["status"] == "ambiguous"
        assert not ctx.webhook.sent


def test_guarded_missing_message_id_holds_chunk_and_stops_further_sends():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.discord import SendResult

    class MissingId:
        def __init__(self):
            self.calls = 0

        async def send(self, *args, **kwargs):
            self.calls += 1
            return SendResult(True, 200, message_id=None)

    game = GAMES["nte"]
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", DISCORD_WEBHOOK_NEWS_NTE=HOOK)
        ctx.webhook = MissingId()
        size = codeposter.codes_chunk_size(game, ctx.settings)
        codes = [{"code": f"Code{n:04d}"} for n in range(size + 1)]
        records = {c["code"]: {"status": "pending"} for c in codes}
        asyncio.run(codeposter._post(ctx, game, codes, records))
        assert ctx.webhook.calls == 1
        assert all(records[c["code"]]["status"] == "ambiguous" for c in codes[:size])
        assert records[codes[-1]["code"]]["status"] == "pending"
        assert ctx.errors


def test_flat_endfield_api_notice_and_regional_disagreement():
    from gamexpress.textutil import news_blocks

    # The actual API provides flat text with NBSP separators, not HTML paragraphs.
    raw = ("Dear Endministrator,\u00a0Pre-download for the [Meeting You in the World o'Shrooms] version "
           "of Arknights: Endfield is now available. You can pre-download the resources.\u00a0"
           "Additionally, we plan to begin maintenance for the game client version update on "
           "Nov. 25, 2026 at 06:00 (UTC+8).\u00a0"
           "※ Mobile pre-download will end on Nov. 25, 2026 at 05:30 (UTC+8).\u00a0"
           "▼// Version Maintenance Time\u00a0Asia Server: Nov. 25, 2026 at 06:00 – "
           "Nov. 25, 2026 at 12:00 (UTC+8)\u00a0Americas / Europe Server: "
           "Nov. 24, 2026 at 17:00 – Nov. 24, 2026 at 23:00 (UTC-5)▼// New Version Guide "
           "▼// Update & Maintenance Compensation · Compensation Details: [Oroberyl]×900 "
           "· Distribution Period: After maintenance")
    post = item("endfield", "[Meeting You in the World o'Shrooms] Version Pre-Download & Update Notice", "",
                source="endfield", published="2026-11-23T04:00:00")
    post.article_blocks = news_blocks(raw)
    post = new_schedule._normalize(post)
    fields = schedule.extract_maintenance(post)
    assert fields["maint_start_ts"] == ts("2026-11-24T22:00:00")
    assert fields["maint_end_ts"] == ts("2026-11-25T04:00:00")
    assert fields["preinstall_available"] and "preinstall_ts" not in fields
    assert fields["compensation"] == "Oroberyl ×900"
    extracted = schedule.extract(GAMES["endfield"], post)
    merged = schedule.merge(GAMES["endfield"], "name:Meeting You in the World o'Shrooms",
                            [extracted], {}, {}, {}, ts("2026-11-23T05:00:00"), [])
    assert merged["preinstall_available"] is True and "preinstall_ts" not in merged
    assert merged["preinstall_announced_ts"] == post.published_ts
    block = cards.maintenance_block(GAMES["endfield"], merged)
    assert "✦ Pre-Install: <t:" in block and "(announced)" in block and "unconfirmed" not in block
    future = schedule.merge(GAMES["endfield"], "name:Meeting You in the World o'Shrooms",
                            [extracted], {}, {}, {}, ts("2026-11-23T03:00:00"), [])
    assert "preinstall_available" not in future
    disagreement = replace(post, text=post.text.replace("23:00 (UTC-5)", "22:00 (UTC-5)"))
    fields = schedule.extract_maintenance(disagreement)
    assert fields["regional_windows_unresolved"]
    assert "maint_start_ts" not in fields and "maint_end_ts" not in fields
    assert not maintenance.resolve_version_plans(GAMES["endfield"], {}, [disagreement], {}, {},
                                                 ts("2026-11-23T05:00:00"))["name:Meeting You in the World o'Shrooms"]["maint_start_ts"]


def test_endfield_banner_only_explicit_rate_up_with_update_identity():
    g = GAMES["endfield"]
    p = item("endfield", "[Rejuvenation] Chartered Headhunting",
             "During [Rejuvenation] Chartered Headhunting, the 6★ operator [Si] is Rate-UP!\n"
             "· Availability: After [Sanctuary of Ink] version update – Nov. 5, 2026 at 11:59 (server time)\n"
             "· [Rejuvenation] Chartered Headhunting features the Rate-UP 6★ operator [Si].\n"
             "6★ operators that may appear include: Si / Typhoeus / Ember.", source="endfield")
    e = schedule.extract(g, p)
    assert e and e.kind == "banner" and e.fields["banner_five"] == ["Si"]
    schedule.assign_endfield_identities(g, [e], {})
    assert e.version == "name:Sanctuary of Ink" and e.fields["banner_phase"] == 1
    assert schedule.extract(g, replace(p, text=p.text.replace("After [Sanctuary of Ink] version update", "Nov. 5"))) is None
    assert schedule.extract(g, replace(p, title="[Seal of Jade] Arsenal Issue", text=p.text)) is None
    assert schedule.extract(g, replace(p, text=p.text + "\nRate-UP 6★ operator [Ember]")) is None


def test_official_intake_validated_blocks_budget_and_day_hint():
    g = GAMES["nte"]
    row = {"id": "264948", "date": "2026-11-09", "title": "Version 1.5 [Once Upon a Glitched Call] Patch Notes",
           "url": "https://nte.perfectworld.com/en/article/news/gamenews/20261109/264948.html"}
    candidate = Item("nte", "nte", row["id"], row["url"], row["title"], "", 0,
                     article_blocks=[{"kind": "text", "text": "NTE will undergo maintenance on Nov 11, "
                         "06:00 – 11:00 (UTC+8)."}, {"kind": "image", "url": "https://example.com/art.jpg"}])
    async def run():
        with patch.object(nte_candidate, "snapshot", new=AsyncMock(return_value=[row])) as scan, \
             patch.object(nte_candidate, "news_article", new=AsyncMock(return_value=candidate)) as detail:
            result = await new_schedule.fetch_items(None, g, schedule.wants(g), ts("2026-11-08T00:00:00"),
                                                    ts("2026-11-10T00:00:00"))
            assert scan.await_count == 1 and detail.await_count == 1
            assert result[0].published_ts == 0 and result[0].reference_ts == ts("2026-11-09T00:00:00")
            assert result[0].images == ["https://example.com/art.jpg"]
            assert schedule.extract(g, result[0]).fields["maint_start_ts"] == ts("2026-11-10T22:00:00")
            assert candidate.text == ""  # feature 3's item remains untouched
        with patch.object(nte_candidate, "snapshot", new=AsyncMock(return_value=[row])), \
             patch.object(nte_candidate, "news_article", new=AsyncMock(return_value=None)):
            assert await new_schedule.fetch_items(None, g, schedule.wants(g), 0, ts("2026-11-10T00:00:00")) is None
        eg = GAMES["endfield"]
        rows = [{"id": str(i), "title": "Version Pre-Download Notice", "ts": ts("2026-11-22T00:00:00")}
                for i in range(25)]
        with patch.object(endfield, "snapshot", new=AsyncMock(return_value=rows)), \
             patch.object(endfield, "news_article", new=AsyncMock()) as detail:
            assert await new_schedule.fetch_items(None, eg, schedule.wants(eg), 0, ts("2026-11-23T00:00:00")) is None
            assert detail.await_count == 0
    asyncio.run(run())


def test_feature4_uses_notice_and_guards_completion():
    g = GAMES["nte"]
    start, end = ts("2026-11-10T22:00:00"), ts("2026-11-11T03:00:00")
    p = item("nte", "Version 1.5 [Once Upon a Glitched Call] Patch Notes",
             "NTE will undergo maintenance.\nMaintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8).",
             source="nte", published="2026-11-09T00:00:00")
    plans = maintenance.resolve_version_plans(g, {}, [p], {}, {}, start - 60)
    assert plans["1.5"]["maint_start_ts"] == start and plans["1.5"]["maint_end_ts"] == end
    assert plans["1.5"]["preinstall_ts"] is None and plans["1.5"]["live_ts"] is None
    preview = replace(p, text=p.text + " Compensation is sent after maintenance is complete.")
    assert not schedule.extract_maintenance(preview).get("maint_completed_ts")
    completed = item("nte", "Version 1.5 Maintenance Completion Notice",
                     "Version 1.5 update maintenance has been completed. The servers are back online.", source="nte",
                     published="2026-11-11T02:00:00")
    completed = replace(completed, url="https://nte.perfectworld.com/en/article/news/gamenews/20261111/999.html")
    plans = maintenance.resolve_version_plans(g, {}, [p, completed], {}, {}, end)
    assert plans["1.5"]["live_ts"] == ts("2026-11-11T02:00:00")
    assert plans["1.5"]["live_provenance"] == "observed"
    assert not maintenance.resolve_version_plans(g, {}, [p, replace(completed, published_ts=0,
        reference_ts=ts("2026-11-11T00:00:00"))], {}, {}, end)["1.5"]["live_ts"]
    assert not maintenance.resolve_version_plans(g, {}, [p, replace(completed,
        url="https://example.com/notice")], {}, {}, end)["1.5"]["live_ts"]
    for text in ("Version 1.5 maintenance will be completed at the scheduled time.",
                 "Version 1.5 maintenance is completed but the servers are not online.",
                 "Version 1.5 maintenance is complete and Asia servers are back online.",
                 "Version 1.5 maintenance is complete if the servers are back online."):
        assert not maintenance.resolve_version_plans(g, {}, [p, replace(completed, text=text)], {}, {}, end)["1.5"]["live_ts"]
    live_card = cards.maintenance_payload(g, "1.5", "live", start_ts=end, ping=Ping(everyone=True))
    assert live_card["allowed_mentions"] == {"parse": []}


def test_nte_day_only_notice_persists_for_maintenance_only_runs():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    notice = item("nte", "Version 1.5 [Once Upon a Glitched Call] Patch Notes",
                  "NTE will undergo maintenance.\nMaintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8).",
                  source="nte")
    notice = replace(notice, published_ts=0, reference_ts=ts("2026-11-09T00:00:00"))
    start = ts("2026-11-10T22:00:00")
    opts = {"ONLY": "maintenance", "MAINTENANCE_GAMES": "nte", "DISCORD_WEBHOOK_MAINTENANCE_NTE": HOOK}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, items={"nte": [notice]}, now=ts("2026-11-09T01:00:00"), **opts)
        ctx.games = [GAMES["nte"]]
        asyncio.run(maintenance.run(ctx))
        stored = ctx.state.maintenance_record("nte")["versions"]["1.5"]["timing_notice"]
        assert stored["ts"] == notice.reference_ts and stored["start_ts"] == start
        ctx.state.save()
        ctx = make_ctx(path, items={"nte": []}, now=start + 60, **opts)
        ctx.games = [GAMES["nte"]]
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="m")])
        asyncio.run(maintenance.run(ctx))
        assert len(ctx.webhook.sends) == 1 and "Maintenance Started" in json.dumps(ctx.webhook.sends[0])
        assert ctx.state.maintenance_record("nte")["versions"]["1.5"]["maintenance"]["status"] == "posted"


def test_gather_new_official_source_and_reddit_failover():
    from test_smoke import make_ctx

    from gamexpress.runner import _gather_game

    class FakeX:
        reachable = {"nte_gl"}
        avatars = {}

        async def items(self, *args):
            return []

    class FakeReddit:
        reachable = {"r/nevernesstoeverness"}

        def __init__(self):
            self.calls = 0

        async def items(self, *args):
            self.calls += 1
            return [item("nte", "Version 1.5 Preview Special Program",
                         "The Version 1.5 Preview Special Program airs October 28, 2026, at 19:30 (UTC+8).",
                         source="reddit")]

    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(Path(tmp) / "state.json", REDDIT_ENABLED="1")
            ctx.x, ctx.reddit = FakeX(), FakeReddit()
            official = item("nte", "Version 1.5 Patch Notes", "NTE will undergo maintenance.", source="nte")
            with patch.object(new_schedule, "fetch_items", new=AsyncMock(return_value=[official])):
                await _gather_game(ctx, GAMES["nte"], ctx.now - 86400)
            assert ctx.items["nte"] == [official] and ctx.reachable["nte"]
            assert ctx.reddit.calls == 0
            with patch.object(new_schedule, "fetch_items", new=AsyncMock(return_value=None)):
                await _gather_game(ctx, GAMES["nte"], ctx.now - 86400)
            assert ctx.reddit.calls == 1 and ctx.items["nte"][0].source == "reddit"
            assert ctx.reachable["nte"] and any("scan incomplete" in w for w in ctx.warnings)
    asyncio.run(run())


def test_gather_uses_real_relay_records_and_legacy_fallback_for_both_games():
    from test_reddit_intake import NOW, _Fetcher, _msgs, _rec, _settings
    from test_smoke import make_ctx

    from gamexpress.runner import _gather_game
    from gamexpress.sources.reddit import RedditClient, parse_reddit_json

    records = [
        _rec(id="1nte001", sub="NevernessToEverness", author="nte_mod", distinguished="moderator",
             flair="Official News", permalink="/r/NevernessToEverness/comments/1nte001/program/",
             created=int(NOW) - 120, title="Version 1.5 Preview Special Program",
             body="The Version 1.5 Preview Special Program airs November 5, 2026 at 19:30 (UTC+8).",
             url="https://i.redd.it/ntesample.jpg", media=["https://i.redd.it/ntesample.jpg"]),
        _rec(id="1end001", sub="Endfield", author="endfield_mod", distinguished="moderator",
             flair="Official News", permalink="/r/Endfield/comments/1end001/program/",
             created=int(NOW) - 90, title="[Sanctuary of Ink] Version Preview Special Program",
             body="Arknights: Endfield [Sanctuary of Ink] Version Preview Special Program goes live on "
                  "November 5, 2026 at 19:30 (UTC+8).", url="https://i.redd.it/endsample.jpg",
             media=["https://i.redd.it/endsample.jpg"]),
    ]

    class OfflineX:
        reachable = set()
        avatars = {}

        async def items(self, *args):
            return []

    async def run():
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(Path(tmp) / "state.json", now=int(NOW), REDDIT_ENABLED="1")
            fetcher = _Fetcher(_msgs(records, [120, 90]))
            reddit = RedditClient(fetcher, _settings())
            reddit.intake.now = NOW
            ctx.x, ctx.reddit = OfflineX(), reddit
            with patch.object(new_schedule, "fetch_items", new=AsyncMock(return_value=None)):
                await _gather_game(ctx, GAMES["nte"], int(NOW) - 3600)
                await _gather_game(ctx, GAMES["endfield"], int(NOW) - 3600)
            assert ctx.reachable["nte"] and ctx.reachable["endfield"]
            assert [it.id for it in ctx.items["nte"]] == ["1nte001"]
            assert [it.id for it in ctx.items["endfield"]] == ["1end001"]
            assert all(it.official for items in ctx.items.values() for it in items)
            assert schedule.extract(GAMES["nte"], ctx.items["nte"][0]).version == "1.5"
            e = schedule.extract(GAMES["endfield"], ctx.items["endfield"][0])
            schedule.assign_endfield_identities(GAMES["endfield"], [e], {})
            assert e.version == "name:Sanctuary of Ink" and e.fields["images"] == ["https://i.redd.it/endsample.jpg"]
            assert len(fetcher.calls) == 1 and "discord.com" in fetcher.calls[0][0]

            # The relay failure invokes the existing legacy chain; feed it actual
            # Reddit JSON through the same parser rather than manufacturing Items.
            rec = records[0]
            data = {"data": {"children": [{"kind": "t3", "data": {
                "id": rec["id"], "subreddit": rec["sub"], "author": rec["author"],
                "title": rec["title"], "selftext": rec["body"], "permalink": rec["permalink"],
                "created_utc": rec["created"], "distinguished": "moderator"}}]}}
            entries = parse_reddit_json(data)
            down = _Fetcher(fail="HTTP 503")
            rc = RedditClient(down, _settings(REDDIT_INSTANCES="https://www.reddit.com",
                                              REDDIT_FEED_TOKEN="0123456789abcdef0123456789abcdef01234567&user=example_user"))
            rc.intake.now = NOW
            with patch.object(rc, "_fetch_listing_on", new=AsyncMock(return_value=entries)) as legacy:
                found = await rc.items(GAMES["nte"], schedule.wants(GAMES["nte"]), int(NOW) - 3600)
            assert legacy.await_count == 1 and len(found) == 1 and found[0].official
            assert schedule.extract(GAMES["nte"], found[0]).fields["program_ts"] == ts("2026-11-05T11:30:00")
    asyncio.run(run())


def test_new_games_upcoming_program_is_silent_on_default_first_schedule_seed():
    from test_smoke import HOOK, make_ctx

    cases = (
        ("nte", "1.5", "NTE Version 1.5 Preview Special Program airs November 5, 2026 at 19:30 (UTC+8)."),
        ("endfield", "name:Sanctuary of Ink", "Arknights: Endfield [Sanctuary of Ink] Version Preview "
         "Special Program goes live on November 5, 2026 at 19:30 (UTC+8)."),
    )
    for key, version, text in cases:
        announcement = item(key, "", text, published="2026-11-02T00:00:00")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            ctx = make_ctx(path, items={key: [announcement]}, now=ts("2026-11-02T01:00:00"),
                           DISCORD_WEBHOOK_SCHEDULE=HOOK)
            ctx.games = [GAMES[key]]
            ctx.reachable[key] = True
            asyncio.run(schedule.run(ctx))
            assert ctx.state.is_bootstrapped("schedule", key) and not ctx.webhook.sent
            assert ctx.state.schedule_records(key)[version]["status"] == "seeded"
            assert ctx.state.save()
            ctx = make_ctx(path, items={key: [announcement]}, now=ts("2026-11-02T01:10:00"),
                           DISCORD_WEBHOOK_SCHEDULE=HOOK)
            ctx.games = [GAMES[key]]
            asyncio.run(schedule.run(ctx))
            assert ctx.state.schedule_records(key)[version]["status"] == "seeded" and not ctx.webhook.sent


def test_schedule_nte_seed_post_edit_and_deduplicate():
    from test_smoke import ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    announcement = item("nte", "", 'NTE Version 1.5 Preview Special Program airs '
                        'October 28, 2026, at 19:30 (UTC+8).', published="2026-10-22T09:00:00")
    notice = item("nte", "Version 1.5 [Once Upon a Glitched Call] Patch Notes",
                  "NTE will undergo maintenance on Nov 11, 06:00 – 11:00 (UTC+8).\n"
                  "Maintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8).", source="nte",
                  published="2026-11-09T00:00:00")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, items={"nte": []}, now=ts("2026-10-22T08:00:00"))
        ctx.games = [GAMES["nte"]]
        ctx.reachable["nte"] = True
        asyncio.run(schedule.run(ctx))
        assert ctx.state.is_bootstrapped("schedule", "nte") and not ctx.webhook.sent
        ctx.state.save()
        ctx = make_ctx(path, items={"nte": [announcement]}, now=ts("2026-10-22T09:10:00"))
        ctx.games = [GAMES["nte"]]
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="program-card")])
        asyncio.run(schedule.run(ctx))
        assert len(ctx.webhook.sends) == 1 and not ctx.errors
        assert "2026" not in ctx.webhook.sends[0]["components"][0]["components"][0]["content"]
        assert announcement.url in json.dumps(ctx.webhook.sends[0])
        ctx.state.save()
        ctx = make_ctx(path, items={"nte": [notice]}, now=ts("2026-11-09T01:00:00"))
        ctx.games = [GAMES["nte"]]
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)])
        asyncio.run(schedule.run(ctx))
        assert len(ctx.webhook.edits) == 1 and not ctx.webhook.sends and not ctx.errors
        body = json.dumps(ctx.webhook.edits[0][1])
        assert str(ts("2026-11-10T22:00:00")) in body
        assert announcement.url in body  # maintenance may not steal the announcement link
        assert ctx.state.schedule_records("nte")["1.5"]["webhook_fp"]
        ctx.state.save()
        ctx = make_ctx(path, items={"nte": [notice]}, now=ts("2026-11-09T01:10:00"))
        ctx.games = [GAMES["nte"]]
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(schedule.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits and not ctx.errors


def test_endfield_maintenance_seed_observe_start_live_once():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    key = "name:Meeting You in the World o'Shrooms"
    start = ts("2026-11-24T22:00:00")
    notice = item("endfield", "[Meeting You in the World o'Shrooms] Version Pre-Download & Update Notice",
                  "Pre-download for the [Meeting You in the World o'Shrooms] version is now available.\n"
                  "Maintenance Time: Nov. 25, 2026 at 06:00 – Nov. 25, 2026 at 12:00 (UTC+8).",
                  source="endfield", published="2026-11-22T23:00:00")
    completed = item("endfield", "[Meeting You in the World o'Shrooms] Version Update Completion Notice",
                     "Update maintenance has been completed.", source="endfield",
                     published="2026-11-25T02:00:00")
    opts = {"ONLY": "maintenance", "MAINTENANCE_ENABLED": "1", "MAINTENANCE_GAMES": "endfield",
            "DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD": HOOK}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def ctx_at(now, items, sends=(), edits=()):
            ctx = make_ctx(path, items={"endfield": items}, now=now, **opts)
            ctx.games = [GAMES["endfield"]]
            ctx.webhook = ScriptedWebhook(list(edits), list(sends))
            return ctx
        ctx = ctx_at(ts("2026-11-22T22:00:00"), [])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and ctx.state.maintenance_record("endfield")["seeded_at"] == ctx.now
        ctx.state.save()
        observed = ts("2026-11-23T00:00:00")
        ctx = ctx_at(observed, [notice], [SendResult(True, 200, message_id="pre")])
        asyncio.run(maintenance.run(ctx))
        assert len(ctx.webhook.sends) == 1 and not ctx.errors
        assert "Observed available in official notice" not in json.dumps(ctx.webhook.sends[0])
        assert ctx.state.maintenance_record("endfield")["versions"][key]["observed_preinstall_ts"] == observed
        ctx.state.save()
        ctx = ctx_at(start + 60, [notice], [SendResult(True, 200, message_id="maint")])
        asyncio.run(maintenance.run(ctx))
        assert len(ctx.webhook.sends) == 1 and "Maintenance Started" in json.dumps(ctx.webhook.sends[0])
        ctx.state.save()
        ctx = ctx_at(ts("2026-11-25T02:00:00") + 60, [notice, completed],
                     [SendResult(True, 200, message_id="live")], [SendResult(True, 200)])
        asyncio.run(maintenance.run(ctx))
        assert len(ctx.webhook.sends) == 1 and "Servers Live" in json.dumps(ctx.webhook.sends[0])
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        assert len(ctx.webhook.edits) == 1  # actual reopening corrects the maintenance end
        ctx.state.save()
        ctx = ctx_at(ctx.now + 60, [notice, completed])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits and not ctx.errors


def test_real_reader_contract_through_schedule_adapter_with_bounded_requests():
    from test_nte_candidate import article, listing

    nte_path = "/en/article/news/gamenews/20260929/264409.html"
    nte_title = "Ver. 1.4 Patch Notes"
    listing_html = listing(article(nte_path, nte_title, "2026-09-29")) + \
        '<ul class="pagination"><li><a href="#">1</a></li></ul>'
    detail_html = ('<div class="articleContent"><p>NTE will undergo maintenance on '
                   'September 30, 06:00 – 11:00 (UTC+8).</p>'
                   '<p>● Maintenance Window: September 30, 2026, 06:00 – 11:00 (UTC+8)</p></div>')
    etitle = "[Sanctuary of Ink] Version Update Notes"
    timestamp = ts("2026-10-14T01:00:00")
    erow = {"cid": "9560", "title": etitle, "displayTime": timestamp}
    epage = {"code": 0, "data": {"current": 1, "pageSize": 20, "total": 1, "list": [erow]}}
    edetail = {"code": 0, "data": {**erow, "data":
        "■ Update & Maintenance TimeAsia Server: Oct. 15, 2026 at 06:00 – Oct. 15, 2026 at 12:00 (UTC+8)"
        "Americas / Europe Server: Oct. 14, 2026 at 17:00 – Oct. 14, 2026 at 23:00 (UTC-5)"}}

    class Fetcher:
        def __init__(self):
            self.calls = []
            self.corrupt = False

        async def get_text(self, url, **kw):
            self.calls.append((url, kw))
            if url.endswith("index.html"):
                return listing_html
            if url.endswith(nte_path):
                return detail_html
            raise AssertionError(url)

        async def get_json(self, url, **kw):
            self.calls.append((url, kw))
            if url == endfield.BASE:
                return epage
            if url.endswith("/9560"):
                return {"code": 0, "data": {**edetail["data"], "cid": "999"}} if self.corrupt else edetail
            raise AssertionError(url)

    async def run():
        f = Fetcher()
        n = await new_schedule.fetch_items(f, GAMES["nte"], schedule.wants(GAMES["nte"]),
                                           ts("2026-09-28T00:00:00"), ts("2026-09-30T00:00:00"))
        assert len(f.calls) == 5 and all(call[1]["allow_redirects"] is False for call in f.calls)
        assert len(n) == 1 and n[0].published_ts == 0 and n[0].reference_ts == ts("2026-09-29T00:00:00")
        assert schedule.extract(GAMES["nte"], n[0]).fields["maint_start_ts"] == ts("2026-09-29T22:00:00")
        f = Fetcher()
        e = await new_schedule.fetch_items(f, GAMES["endfield"], schedule.wants(GAMES["endfield"]),
                                           timestamp - 3600, timestamp + 3600)
        assert len(f.calls) == 3 and all(call[1]["allow_redirects"] is False for call in f.calls)
        assert len(e) == 1 and schedule.extract(GAMES["endfield"], e[0]).fields["maint_start_ts"] == ts("2026-10-14T22:00:00")
        f = Fetcher()
        f.corrupt = True
        assert await new_schedule.fetch_items(f, GAMES["endfield"], schedule.wants(GAMES["endfield"]),
                                               timestamp - 3600, timestamp + 3600) is None
        assert len(f.calls) == 3
    asyncio.run(run())


def test_new_games_routes_require_explicit_mirror_and_maintenance_secrets():
    from test_smoke import HOOK

    from gamexpress.config import load_settings

    for key in ("nte", "endfield"):
        name = key.upper()
        news = HOOK.replace("123456789012345678", "223456789012345678")
        opts = {"DISCORD_WEBHOOK_SCHEDULE": HOOK, f"DISCORD_WEBHOOK_NEWS_{name}": news,
                "DISCORD_WEBHOOK_SCHEDULE_MIRROR": news,
                "MAINTENANCE_GAMES": "nte,endfield"}
        settings = load_settings(opts)
        assert settings.webhook_source("schedule", key) == ("DISCORD_WEBHOOK_SCHEDULE", HOOK)
        assert settings.mirror_webhook_source("schedule", key) == ("", None)
        assert settings.mirror_webhook_source("schedule", "genshin") == ("DISCORD_WEBHOOK_SCHEDULE_MIRROR", news)
        assert settings.webhook_source("maintenance", key) == ("", None)
        assert key in settings.maintenance_games
        # Like the existing games, each purpose needs its own route name. The
        # secrets may point to the same news channel, but this isn't inferred.
        opts[f"DISCORD_WEBHOOK_SCHEDULE_MIRROR_{name}"] = news
        opts[f"DISCORD_WEBHOOK_MAINTENANCE_{name}"] = news
        settings = load_settings(opts)
        assert settings.mirror_webhook_source("schedule", key) == (f"DISCORD_WEBHOOK_SCHEDULE_MIRROR_{name}", news)
        assert settings.webhook_source("maintenance", key) == (f"DISCORD_WEBHOOK_MAINTENANCE_{name}", news)
        opts["FORCE_WEBHOOK"] = HOOK
        settings = load_settings(opts)
        assert settings.mirror_webhook_source("schedule", key) == ("", None)
        assert settings.webhook_source("maintenance", key) == (f"DISCORD_WEBHOOK_MAINTENANCE_{name}", news)


def test_new_game_mirror_never_sends_to_generic_or_other_game_route():
    from test_smoke import HOOK, FanOutWebhook, make_ctx

    wrong = HOOK.replace("123456789012345678", "223456789012345678")
    nte_hook = HOOK.replace("123456789012345678", "323456789012345678")
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", DISCORD_WEBHOOK_SCHEDULE=HOOK,
                       DISCORD_WEBHOOK_SCHEDULE_MIRROR=wrong,
                       DISCORD_WEBHOOK_SCHEDULE_MIRROR_NTE=nte_hook)
        ctx.webhook = FanOutWebhook()
        records = {"nte": {}, "endfield": {}}
        for key in ("nte", "endfield"):
            asyncio.run(schedule._sync_mirror(ctx, GAMES[key], "1.5", records[key], {"version": "1.5"}, ctx.now))
        assert not ctx.webhook.to(wrong)
        assert [method for method, _ in ctx.webhook.to(nte_hook)] == ["POST"]
        assert not records["endfield"] and records["nte"]["mirror_message_id"] == "msg-1"
        payload = ctx.webhook.to(nte_hook)[0][1]
        assert payload["allowed_mentions"] == {"parse": []} and "<@&" not in json.dumps(payload)
        asyncio.run(schedule._sync_mirror(ctx, GAMES["nte"], "1.5", records["nte"],
                                          {"version": "1.5", "program_ts": ctx.now + 3600}, ctx.now + 60))
        assert [method for method, _ in ctx.webhook.to(nte_hook)] == ["POST", "PATCH"]
        assert not ctx.webhook.to(wrong)


def test_full_runner_two_games_offline_from_sources_to_durable_alerts():
    from test_nte_candidate import article, listing
    from test_smoke import HOOK

    from gamexpress import runner
    from gamexpress.config import load_settings
    from gamexpress.discord import SendResult

    nte_hook = HOOK.replace("123456789012345678", "223456789012345678")
    end_hook = HOOK.replace("123456789012345678", "323456789012345678")
    npath = "/en/article/news/gamenews/20261109/264948.html"
    ntitle = "Version 1.5 [Once Upon a Glitched Call] Patch Notes"
    etitle = "[Sanctuary of Ink] Version Pre-Download & Update Notice"
    pub = ts("2026-11-09T00:00:00")
    start = ts("2026-11-10T22:00:00")
    done = ts("2026-11-11T02:00:00")
    state = {"stage": 0}
    class Fetcher:
        def __init__(self, *args, **kwargs):
            self.calls = []
        def summary(self):
            return "offline"
        async def verify_media(self, url):
            self.calls.append(url)
            return True
        async def get_text(self, url, **kw):
            self.calls.append(url)
            if url.endswith("index.html"):
                path, title, day = ((npath, ntitle, "2026-11-09") if state["stage"] >= 2 else
                                    ("/en/article/news/gamenews/20261001/12345.html", "General News", "2026-10-01"))
                return listing(article(path, title, day)) + '<ul class="pagination"><li><a href="#">1</a></li></ul>'
            if url.endswith(npath):
                return ('<div class="articleContent"><p>NTE will undergo maintenance on Nov 11, '
                        '06:00 – 11:00 (UTC+8).</p><p>● Maintenance Period: Nov 11, 2026, '
                        '06:00 – 11:00 (UTC+8)</p></div>')
            raise AssertionError(url)
        async def get_json(self, url, **kw):
            self.calls.append(url)
            if url == "https://peebify.net/launcher/wallpaper/neverness-to-everness/wallpapers-slogan.json":
                return None  # independent optional launcher feed unavailable in this fixture
            row = {"cid": "1234", "title": etitle, "displayTime": pub}
            if url == endfield.BASE:
                rows = [row] if state["stage"] >= 2 else []
                return {"code": 0, "data": {"current": 1, "pageSize": 20, "total": len(rows), "list": rows}}
            if url.endswith("/1234"):
                text = ("Pre-download for the [Sanctuary of Ink] version is now available."
                        "▼// Version Maintenance TimeAsia Server: Nov. 11, 2026 at 06:00 – Nov. 11, 2026 at 11:00 (UTC+8)"
                        "Americas / Europe Server: Nov. 10, 2026 at 17:00 – Nov. 10, 2026 at 22:00 (UTC-5)▼// How to Update")
                return {"code": 0, "data": {**row, "data": text}}
            raise AssertionError(url)
    class X:
        def __init__(self, *args):
            self.reachable = {"nte_gl", "akendfield"}
            self.avatars = {}
        async def program_tweet(self, game, version):
            return None
        async def items(self, game, want, since):
            if state["stage"] == 1:
                text = ("Version 1.5 Preview Special Program airs November 5, 2026 at 19:30 (UTC+8)."
                        if game.key == "nte" else
                        "Arknights: Endfield [Sanctuary of Ink] Version Preview Special Program goes live on "
                        "November 5, 2026 at 19:30 (UTC+8).")
                post = item(game.key, "", text, published="2026-11-02T00:00:00")
                post.url = f"https://x.com/{game.x_accounts[0]}/status/123456789"
                post.images = [f"https://pbs.twimg.com/media/{game.key}.jpg"]
                return [post]
            if state["stage"] == 4:
                title = ("Version 1.5 Maintenance Completion Notice" if game.key == "nte" else
                         "[Sanctuary of Ink] Version Update Completion Notice")
                return [item(game.key, title, "Update maintenance has been completed.",
                             published="2026-11-11T02:00:00")]
            return []
        async def official_code_items(self, game, want, since):
            if game.key == "nte" and state["stage"] == 4:
                post = _nte_completion(url_id="2120313364949995882", published=done, text=(
                    "Server Maintenance Complete: Nov 11, 2026\n"
                    "Maintenance is complete and the servers are back online. "
                    "If you have issues logging in, please contact support."))
                return [post] if post.published_ts >= since and want(post.text) else []
            return []
    class Hook:
        def __init__(self, *args, **kwargs):
            self.sends, self.edits = [], []
            self.unconfirmed_post = False
        async def send(self, url, payload, **kwargs):
            self.sends.append((url, payload))
            return SendResult(True, 200, message_id=f"msg-{state['stage']}-{len(self.sends)}")
        async def edit(self, url, mid, payload):
            self.edits.append((url, mid, payload))
            return SendResult(True, 200)
    games = {k: replace(GAMES[k], enabled=True, codes={**GAMES[k].codes, "codes_only": False})
             for k in ("nte", "endfield")}
    with tempfile.TemporaryDirectory() as tmp:
        opts = {"STATE_PATH": str(Path(tmp) / "state.json"), "ONLY": "schedule,maintenance", "NEWS_ENABLED": "0",
                "MAINTENANCE_GAMES": "nte,endfield", "DISCORD_WEBHOOK_SCHEDULE": HOOK,
                "DISCORD_WEBHOOK_SCHEDULE_MIRROR_NTE": nte_hook,
                "DISCORD_WEBHOOK_SCHEDULE_MIRROR_ENDFIELD": end_hook,
                "DISCORD_WEBHOOK_MAINTENANCE_NTE": nte_hook, "DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD": end_hook,
                "PING_SCHEDULE": "123456789012345678", "PING_MAINTENANCE": "123456789012345678",
                "REDDIT_ENABLED": "0", "COUNTDOWN_ESTIMATES": "0", "PROGRAM_MEDIA": "0", "BANNER_FEED": "0",
                "BANNER_SEARCH": "0", "BANNER_CALENDAR": "0", "GACHA_WIKI": "0"}
        settings = load_settings(opts)
        async def step(stage, now):
            state["stage"] = stage
            with patch.object(runner, "Fetcher", Fetcher), patch.object(runner, "XClient", X), \
                 patch.object(runner, "WebhookClient", Hook), patch.object(runner.time, "time", return_value=now):
                ctx = await runner.run_once(settings, games_all=games, overrides={}, session=object())
            assert not ctx.errors, ctx.errors
            assert not ctx.warnings, ctx.warnings
            return ctx
        seed = asyncio.run(step(0, ts("2026-11-01T00:00:00")))
        assert not seed.webhook.sends and all(seed.state.is_bootstrapped("schedule", k) for k in games)
        programs = asyncio.run(step(1, ts("2026-11-02T01:00:00")))
        assert len(programs.webhook.sends) == 4
        primary = [p for u, p in programs.webhook.sends if u == HOOK]
        mirrors = [(u, p) for u, p in programs.webhook.sends if u != HOOK]
        assert len(primary) == len(mirrors) == 2
        assert {u for u, _ in mirrors} == {nte_hook, end_hook}
        assert all(p["allowed_mentions"] == {"parse": [], "roles": ["123456789012345678"]} for p in primary)
        assert all(p["allowed_mentions"] == {"parse": []} for _, p in mirrors)
        for game_name, destination in (("Neverness", nte_hook), ("Endfield", end_hook)):
            assert game_name in json.dumps(next(p for u, p in mirrors if u == destination))
        nte_mirror = json.dumps(next(p for u, p in mirrors if u == nte_hook))
        end_mirror = json.dumps(next(p for u, p in mirrors if u == end_hook))
        assert "https://www.youtube.com/@NTE_Official" in nte_mirror
        assert "https://www.twitch.tv/nte_global" in nte_mirror
        assert "https://www.youtube.com/@arknightsendfieldEN" in end_mirror
        assert "Version 1.6" in end_mirror and "Version Sanctuary of Ink" not in end_mirror
        assert "twitch.tv" not in end_mirror  # no publisher-verified Endfield Twitch link
        articles = asyncio.run(step(2, pub + 3600))
        assert len(articles.webhook.edits) == 4 and len(articles.webhook.sends) == 1
        assert articles.fetcher.calls.count(nte_candidate.BASE + "index.html") == 4
        assert articles.fetcher.calls.count(endfield.BASE) == 2
        assert sum(url.endswith(npath) for url in articles.fetcher.calls) == 1
        assert articles.fetcher.calls.count(endfield.BASE + "/1234") == 1
        # Feature 4 reused Feature 1 inputs; it did not walk the publishers a second time.
        assert {u for u, _, _ in articles.webhook.edits} == {HOOK, nte_hook, end_hook}
        assert articles.webhook.sends[0][0] == end_hook and "Pre-Load Started" in json.dumps(articles.webhook.sends[0][1])
        assert "[AKE - 1.6]" in json.dumps(articles.webhook.sends[0][1])
        for _, _, ncard in (x for x in articles.webhook.edits if "Neverness" in json.dumps(x[2])):
            assert "Pre-Install" not in json.dumps(ncard)  # NTE has no per-version pre-install stage
            assert "Maintenance Phase 1:" in json.dumps(ncard) and "Maintenance Phase 2: TBA" in json.dumps(ncard)
        began = asyncio.run(step(3, start + 60))
        assert len(began.webhook.sends) == 2 and all("Maintenance Started" in json.dumps(p) for _, p in began.webhook.sends)
        for key, ver in (("nte", "1.5"), ("endfield", "name:Sanctuary of Ink")):
            sent = next(p for url, p in began.webhook.sends if url == (nte_hook if key == "nte" else end_hook))
            assert f"https://pbs.twimg.com/media/{key}.jpg?name=orig" in json.dumps(sent)
            if key == "endfield":
                assert "[AKE - 1.6] Maintenance Started" in json.dumps(sent)
                # Endfield's notice article cover outranks the program pin.
                assert began.state.maintenance_record(key)["versions"][ver]["maintenance"]["media_tier"] == 2
            else:
                assert began.state.maintenance_record(key)["versions"][ver]["maintenance"]["media_tier"] == 4
        reopened = asyncio.run(step(4, done + 60))
        assert len(reopened.webhook.sends) == 2 and all("Servers Live" in json.dumps(p) for _, p in reopened.webhook.sends)
        assert all(p["allowed_mentions"] == {"parse": []} for _, p in reopened.webhook.sends)
        # NTE's publisher post establishes availability by its timestamp, not
        # the exact reopening, so it must not overwrite the scheduled end.
        assert len(reopened.webhook.edits) == 1
        assert {u for u, _, _ in reopened.webhook.edits} == {end_hook}
        again = asyncio.run(step(4, done + 120))
        assert not again.webhook.sends and not again.webhook.edits


def test_nte_unnumbered_midversion_maintenance_is_not_a_launch():
    g = GAMES["nte"]
    title = "Server Maintenance Notice: June 24, 2026 (UTC+8)"
    body = ("To improve your gameplay experience, NTE will undergo server maintenance on June 24, "
            "06:00 – 11:00 (UTC+8).\n[Maintenance & Compensation]\n"
            "● Duration: June 24, 2026, 06:00 – 11:00 (UTC+8)\n"
            "● Compensation: Annulith x300")
    post = item("nte", title, body, source="nte", published="2026-06-23T00:00:00")
    start = ts("2026-06-23T22:00:00")
    e = schedule.extract(g, post)
    assert e and e.version is None and e.fields["maint_start_ts"] == start
    old = {"1.1": {"data": {"maint_start_ts": ts("2026-06-02T22:00:00")},
                   "prov": {"maint_start_ts": [schedule.PRIORITY["nte"], ts("2026-06-02T00:00:00")]}}}
    schedule.infer_versions([e], live="1.1", records=old, pre="1.2")
    assert e.version is None
    plans = maintenance.resolve_version_plans(g, old, [post], {"live": "1.1", "pre": "1.2"}, {}, start)
    assert plans["1.1"]["maint_start_ts"] == ts("2026-06-02T22:00:00")
    assert not plans.get("1.2", {}).get("maint_start_ts")

    # A separately identified launch notice at the same instant may anchor it.
    launch = item("nte", "Version 1.2 Patch Notes", body, source="nte", published="2026-06-23T00:00:00")
    launch_e = schedule.extract(g, launch)
    assert launch_e and launch_e.version == "1.2"
    e = schedule.extract(g, post)
    schedule.infer_versions([e, launch_e], live="1.1", records=old)
    assert e.version == "1.2"
    # Two competing identities are ambiguous, even if a generic heuristic would pick one.
    other = replace(launch_e, version="1.3")
    e = schedule.extract(g, post)
    schedule.infer_versions([e, launch_e, other], live="1.1", records=old)
    assert e.version is None
    unofficial = replace(launch_e, item=replace(launch_e.item, official=False))
    e = schedule.extract(g, post)
    schedule.infer_versions([e, unofficial], live="1.1", records=old)
    assert e.version is None
    estimated = {"1.2": {"data": {"maint_start_ts": start, "estimated": ["maint_start_ts"]},
                         "prov": {"maint_start_ts": [schedule.PRIORITY["countdown"], start]}}}
    e = schedule.extract(g, post)
    schedule.infer_versions([e], live="1.1", records=estimated)
    assert e.version is None


def test_nte_real_ver_patch_and_mid_version_maintenance_guard():
    g = GAMES["nte"]
    body = ('NTE will undergo maintenance on September 30, 06:00 – 11:00 (UTC+8).\n'
            '● Maintenance Window: September 30, 2026, 06:00 – 11:00 (UTC+8)\n'
            '● New Limited S-Class Character: Blackbird\n'
            'Available: September 30 (after update) – October 21, 05:59 (UTC+8)\n'
            'Board Details: The "Foretold Finale" Limited Board features S-class character Blackbird, '
            'alongside A-class characters Mint, Edgar, and Adler.\n'
            '● Limited S-Class Character Lacrimosa Returns\n'
            'Available: September 30 (after update) – October 21, 05:59 (UTC+8)\n'
            'Board Details: The "Fading Reverie" Limited Board features S-class character Lacrimosa, '
            'alongside A-class characters Mint, Edgar, and Adler.')
    title = "Ver. 1.4 「For Whom the Verses Mourn」 Patch Notes"
    post = item("nte", title, body, source="nte", published="2026-09-29T00:00:00")
    assert schedule.wants(g)(title)
    extracts = schedule.extract_all(g, post)
    assert [(e.kind, e.version) for e in extracts] == [("maintenance", "1.4"), ("banner", "1.4")]
    assert extracts[1].fields["banner_five"] == ["Blackbird", "Lacrimosa"]
    first = item("nte", 'Version 1.1 "Dreamwalk Corridor" Update Notes',
                 "NTE will undergo version maintenance on June 3, 2026 from 06:00 to 11:00 (UTC+8).\n"
                 "[Maintenance & Compensation]\n● Duration: June 3, 2026, 06:00–11:00 (UTC+8)",
                 source="nte", published="2026-06-02T00:00:00")
    assert schedule.wants(g)(first.title) and schedule.extract(g, first).version == "1.1"
    mid = item("nte", "Server Maintenance Notice: October 21",
               "NTE will undergo maintenance on October 21, from 06:00 to 11:00 (UTC+8). "
               "Eligibility: Appraisers who have created a character and unlocked the Mail feature before Version 1.4 ends.",
               source="nte", published="2026-10-19T00:00:00")
    assert schedule.extract(g, mid) is None
    assert schedule.extract_all(g, mid) == []


def test_nte_midversion_board_requires_explicit_previous_locked_phase():
    g = GAMES["nte"]
    start_notes = item("nte", "Ver. 1.4 Patch Notes",
                       "NTE will undergo maintenance on September 30, 06:00 – 11:00 (UTC+8).\n"
                       "● New Limited S-Class Character: Blackbird\n"
                       "Available: September 30 (after update) – October 21, 05:59 (UTC+8)\n"
                       'Board Details: The "Foretold Finale" Limited Board features S-class character Blackbird, '
                       "alongside A-class characters Mint, Edgar, and Adler.",
                       source="nte", published="2026-09-29T00:00:00")
    mid = item("nte", "Server Maintenance Notice: October 21",
               "NTE will undergo maintenance on October 21, from 06:00 to 11:00 (UTC+8).\n"
               '※ Blackbird\'s "Foretold Finale" Limited Board is available until October 21, 2026, 05:59 (UTC+8).\n'
               "[Maintenance & Compensation]\n● Duration: October 21, 2026, 06:00 – 11:00 (UTC+8)\n"
               "Eligibility: Appraisers who have created a character and unlocked the Mail feature before Version 1.4 ends.\n"
               "● New Limited S-Class Character: Akane Rin\n"
               "Available: October 21 (after update) – November 11, 05:59 (UTC+8)\n"
               'Board Details: The "Dazzling Star" Limited Board features S-class character Akane Rin, '
               "alongside A-class characters Haniel, Aurelia, and Skia.",
               source="nte", published="2026-10-19T00:00:00")
    assert schedule.extract(g, mid) is None  # do not overwrite launch maintenance
    es = schedule.extract_all(g, mid)
    assert len(es) == 1 and es[0].kind == "banner" and es[0].version == "1.4"
    record = {}
    initial = schedule.merge(g, "1.4", schedule.extract_all(g, start_notes), record, {}, {}, mid.published_ts, [])
    record["data"] = initial
    merged = schedule.merge(g, "1.4", es, record, {}, {}, mid.published_ts, [])
    assert merged["maint_start_ts"] == initial["maint_start_ts"]
    assert merged["banners"]["phase2"] == ["Akane Rin"]
    assert merged["banners"]["phase2_4"] == ["Haniel", "Aurelia", "Skia"]
    unanchored = schedule.merge(g, "1.4", es, {}, {}, {}, mid.published_ts, [])
    assert not (unanchored.get("banners") or {}).get("phase2")
    mismatch = replace(mid, text=mid.text.replace("Blackbird's", "Linko's"))
    assert not schedule.merge(g, "1.4", schedule.extract_all(g, mismatch), record, {}, {},
                              mid.published_ts, []).get("banners", {}).get("phase2")
    assert not schedule.extract_all(g, replace(mid, text=mid.text.replace("October 21 (after update)", "October 22 (after update)")))


def test_endfield_update_notes_separate_chartered_and_refactor_banners():
    from gamexpress.textutil import news_blocks

    raw = ("Welcome to the new version, [Sanctuary of Ink]!▼// Maintenance Update & Compensation Details"
           "■ Update & Maintenance TimeAsia Server: Oct. 15, 2026 at 06:00 – Oct. 15, 2026 at 12:00 (UTC+8)"
           "Americas / Europe Server: Oct. 14, 2026 at 17:00 – Oct. 14, 2026 at 23:00 (UTC-5)"
           "■ Maintenance Update & Bug Fix Compensation Details· Update & Maintenance Compensation: [Oroberyl]×900"
           "· Bug Fix Compensation: [Oroberyl]×900▼// New Version Content■ New Headhunting Events and Issues"
           "1. [Rejuvenation] Chartered Headhunting· Availability: After [Sanctuary of Ink] version update – Nov. 5, 2026 at 11:59 (server time)"
           "· Headhunting Details: [Rejuvenation] Chartered Headhunting features the Rate-UP 6★ operator [Si]. "
           "6★ operators that may appear include: Si / Typhoeus / Liino."
           "2. [Seal of Jade] Arsenal Issue Open· Issue Details: Rate-UP 6★ weapon [Jade Vessel]."
           "3. [Ancestral Spring] RE-Factor Headhunting #1· Availability: Oct. 29, 2026 at 12:00 – Nov. 19, 2026 at 11:59 (server time)"
           "· Headhunting Details: [Ancestral Spring] RE-Factor #1 Headhunting features the Rate-UP 6★ operator [Tangtang]."
           "4. [Other Issue] RE-Factor Issue #1 Open· Issue Details: Rate-UP 6★ weapon [Brigand]."
           "5. [The Hearth Fire] Chartered Headhunting· Availability: Nov. 5, 2026 at 12:00 (server time) – Before version update and maintenance"
           "· Headhunting Details: [The Hearth Fire] Chartered Headhunting features the Rate-UP 6★ operator [Argent Flow]."
           "■ New Events1. [Other] Narrative Event· Rate-UP 6★ operator [Ember].")
    post = item("endfield", "[Sanctuary of Ink] Version Update Notes", "", source="endfield",
                published="2026-10-14T01:00:00")
    post.article_blocks = news_blocks(raw)
    post = new_schedule._normalize(post)
    g = GAMES["endfield"]
    assert schedule.wants(g)(post.title)
    extracts = schedule.extract_all(g, post)
    schedule.assign_endfield_identities(g, extracts, {})
    assert [e.kind for e in extracts] == ["maintenance", "banner", "banner", "banner"]
    assert all(e.version == "name:Sanctuary of Ink" for e in extracts)
    assert extracts[0].fields["compensation"] == "Oroberyl ×900"
    assert [e.fields.get("banner_five") for e in extracts[1:]] == [["Si"], ["Argent Flow"], ["Tangtang"]]
    data = schedule.merge(g, "name:Sanctuary of Ink", extracts, {}, {}, {}, ts("2026-10-14T02:00:00"), [])
    assert data["banners"]["phase1"] == ["Si"] and data["banners"]["phase2"] == ["Argent Flow"]
    assert data["banners"]["special"] == {"RE-Factor — Ancestral Spring": ["Tangtang"]}
    rendered = cards.banners_block(g, data)
    assert "Chartered Headhunting: Si" in rendered and "RE-Factor — Ancestral Spring: Tangtang" in rendered
    assert "5-Star Operators" not in rendered and "Typhoeus" not in rendered and "Jade Vessel" not in rendered
    unrelated = replace(post, text=post.text.replace("[Rejuvenation] Chartered Headhunting features", "[Other] Chartered Headhunting features"))
    assert not [e for e in schedule.extract_all(g, unrelated) if e.fields.get("banner_phase") == 1]


def test_special_banner_order_survives_sorted_state_save():
    from gamexpress.state import State

    g = GAMES["endfield"]
    first, second = "RE-Factor — To Every Wish Adrift", "RE-Factor — Precious Scarlet"
    data = {"version": "name:Meeting You in the World o'Shrooms",
            "banners": {"special": {first: ["Gilberta"], second: ["Rossi"]},
                        "special_order": [first, second]}}
    original = cards.banners_block(g, data)
    assert original.index("Gilberta") < original.index("Rossi")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        state = State.load(path)
        state.schedule_records("endfield")["example"] = {"data": data}
        assert state.save()
        loaded = State.load(path).schedule_records("endfield")["example"]["data"]
        assert cards.banners_block(g, loaded) == original
        # Legacy state is also deterministic regardless of dictionary insertion order.
        legacy = {"special": {first: ["Gilberta"], second: ["Rossi"]}}
        reversed_legacy = {"special": dict(reversed(list(legacy["special"].items())))}
        assert cards.banners_block(g, {"banners": legacy}) == cards.banners_block(g, {"banners": reversed_legacy})


def test_new_games_show_preload_unknown_and_official_availability_without_inventing_a_time():
    # NTE has no per-version pre-install stage (verified across the complete official
    # listing scan) and is operator-directed maintenance-only: the line never renders,
    # even when legacy data exists.
    assert "Pre-Install" not in cards.maintenance_block(GAMES["nte"], {})
    assert "Pre-Install" not in cards.maintenance_block(
        GAMES["nte"], {"preinstall_ts": ts("2026-11-23T00:00:00")})
    # Nothing is known beyond pre-install: one honest placeholder line, never
    # the dead `Start: TBA` + `End: TBA` pair.
    unknown = cards.maintenance_block(GAMES["endfield"], {"preinstall_ts": ts("2026-11-23T00:00:00")})
    assert "Start:" not in unknown and "Maintenance: TBA" in unknown
    assert "End: TBA" not in cards.maintenance_block(GAMES["endfield"], {})
    assert "Start:" in cards.maintenance_block(
        GAMES["endfield"], {"preinstall_ts": ts("2026-11-23T00:00:00"), "maint_start_ts": ts("2026-11-25T06:00:00")})
    assert f"<t:{ts('2026-11-23T00:00:00')}:F>" in cards.maintenance_block(
        GAMES["endfield"], {"preinstall_ts": ts("2026-11-23T00:00:00")})
    block = cards.maintenance_block(GAMES["endfield"], {"preinstall_available": True})
    assert "Availability announced; start time unconfirmed" in block and "<t:" not in block
    held = cards.maintenance_block(
        GAMES["endfield"], {"preinstall_available": True, "endfield_regional_hold_ts": 1})
    assert "Pre-Install" not in held and "Timing held" in held


def test_nte_is_fully_maintenance_only_no_preload_extraction_or_card():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    g = GAMES["nte"]
    # Even an official NTE pre-download announcement extracts no pre-install timing.
    post = item("nte", "Version 1.6 Patch Notes",
                "NTE will undergo version maintenance on December 23, 2026 from 06:00 to 11:00 (UTC+8). "
                "Once it's done, the all-new Version 1.6 goes live.\n"
                "[Maintenance & Compensation]\n● Duration: December 23, 2026, 06:00 – 11:00 (UTC+8)\n"
                "NTE pre-download is now available! You can download and install the game in advance.",
                source="nte", published="2026-12-21T02:00:00")
    e = schedule.extract(g, post)
    assert e and e.kind == "maintenance" and "preinstall_ts" not in e.fields
    plans = maintenance.resolve_version_plans(g, {}, [post], {}, {}, ts("2026-12-21T03:00:00"))
    plan = plans.get("1.6") or {}
    assert plan.get("preinstall_ts") is None and not plan.get("preinstall_observed")
    # Legacy observed state cannot resurrect a pre-install time either.
    legacy = {"1.6": {"observed_preinstall_ts": ts("2026-12-21T02:00:00")}}
    later = maintenance.resolve_version_plans(g, {}, [post], {}, {}, ts("2026-12-21T03:00:00"),
                                              maintenance_versions=legacy)
    assert later.get("1.6", {}).get("preinstall_ts") is None
    # And even a plan that carries pre-install timing (legacy/peer state) can never
    # produce a Pre-Load Started card — with or without an explicit REPOST target.
    start = ts("2026-12-22T22:00:00")
    for repost in ({}, {"nte:1.6:preload"}):
        opts = {"ONLY": "maintenance", "MAINTENANCE_ENABLED": "1", "MAINTENANCE_GAMES": "nte",
                "DISCORD_WEBHOOK_MAINTENANCE_NTE": HOOK, **({"REPOST": " ".join(repost)} if repost else {})}
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(Path(tmp) / "state.json", items={"nte": [post]}, now=start + 60, **opts)
            ctx.games = [g]
            ctx.state.maintenance_record("nte").update(seeded_at=start - 3600, versions={
                "1.6": {"preload": {"status": "seeded", "ts": ts("2026-12-21T02:00:00")}}})
            ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="should-not-post")])
            asyncio.run(maintenance.run(ctx))
            assert not ctx.errors
            kinds = [k for k in ("Pre-Load Started", "Scheduled Maintenance End", "Maintenance Started")
                     if k in json.dumps(ctx.webhook.sends)]
            assert "Pre-Load Started" not in kinds
            assert "Maintenance Started" in kinds  # maintenance itself still posts normally


def test_nte_same_day_conflicting_timing_never_depends_on_listing_order():
    g = GAMES["nte"]
    day = ts("2026-11-09T00:00:00")
    def notice(start):
        post = item("nte", "Version 1.5 Patch Notes",
                    f"NTE will undergo maintenance on Nov 11, {start} – 11:00 (UTC+8).",
                    source="nte")
        post.published_ts, post.reference_ts = 0, day
        return schedule.extract(g, post)
    a, b = notice("06:00"), notice("07:00")
    assert a and b
    for group in ([a, b], [b, a]):
        notes = []
        result = schedule.merge(g, "1.5", group, {}, {}, {}, day, notes)
        assert "maint_start_ts" not in result and "maint_end_ts" not in result
        assert any("conflicting day-only" in note for note in notes)
    rec = {}
    original = schedule.merge(g, "1.5", [a], rec, {}, {}, day, [])
    rec["data"] = original
    retained = schedule.merge(g, "1.5", [b], rec, {}, {}, day, [])
    assert retained["maint_start_ts"] == original["maint_start_ts"]
    assert retained["nte_timing_hold_day"] == day
    assert "Timing held" in cards.maintenance_block(g, retained)
    assert str(original["maint_start_ts"]) not in cards.maintenance_block(g, retained)


def test_endfield_disagreeing_regions_hold_across_outage_until_newer_notice():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    key = "name:Sanctuary of Ink"
    start = ts("2026-10-14T22:00:00")
    good = item("endfield", "[Sanctuary of Ink] Version Update Notes",
                "Asia Server: Oct. 15, 2026 at 06:00 – Oct. 15, 2026 at 12:00 (UTC+8)\n"
                "Americas / Europe Server: Oct. 14, 2026 at 17:00 – Oct. 14, 2026 at 23:00 (UTC-5)",
                source="endfield", published="2026-10-12T00:00:00")
    bad = replace(good, id="bad", published_ts=good.published_ts + 3600,
                  text=good.text.replace("23:00 (UTC-5)", "22:00 (UTC-5)"))
    opts = {"ONLY": "maintenance", "MAINTENANCE_GAMES": "endfield", "DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD": HOOK}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def ctx_at(now, items, sends=()):
            ctx = make_ctx(path, items={"endfield": items}, now=now, **opts)
            ctx.games = [GAMES["endfield"]]
            ctx.webhook = ScriptedWebhook([], list(sends))
            return ctx
        ctx = ctx_at(good.published_ts + 60, [good])
        asyncio.run(maintenance.run(ctx))
        assert ctx.state.maintenance_record("endfield")["versions"][key]["timing_notice"]["start_ts"] == start
        ctx.state.save()
        ctx = ctx_at(bad.published_ts + 60, [bad])
        asyncio.run(maintenance.run(ctx))
        state = ctx.state.maintenance_record("endfield")["versions"][key]
        assert state["endfield_regional_hold_ts"] == bad.published_ts and not ctx.webhook.sends
        assert any("unresolved regional" in warning for warning in ctx.warnings)
        ctx.state.save()
        ctx = ctx_at(start + 60, [])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and ctx.state.maintenance_record("endfield")["versions"][key]["endfield_regional_hold_ts"]
        ctx.state.save()
        corrected = replace(good, id="corrected", published_ts=bad.published_ts + 3600)
        ctx = ctx_at(start + 120, [bad, corrected], [SendResult(True, 200, message_id="m")])
        asyncio.run(maintenance.run(ctx))
        state = ctx.state.maintenance_record("endfield")["versions"][key]
        assert "endfield_regional_hold_ts" not in state and state["timing_notice"]["ts"] == corrected.published_ts
        assert len(ctx.webhook.sends) == 1 and "Maintenance Started" in json.dumps(ctx.webhook.sends[0])


def test_nte_conflicting_day_holds_maintenance_across_outage_until_newer_notice():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    first_day = ts("2026-11-09T00:00:00")
    start = ts("2026-11-10T22:00:00")
    def notice(clock, day=first_day):
        post = item("nte", "Version 1.5 Patch Notes",
                    f"NTE will undergo maintenance on Nov 11, {clock} – 11:00 (UTC+8).", source="nte")
        return replace(post, published_ts=0, reference_ts=day)
    opts = {"ONLY": "maintenance", "MAINTENANCE_GAMES": "nte", "DISCORD_WEBHOOK_MAINTENANCE_NTE": HOOK}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def ctx_at(now, items, sends=()):
            ctx = make_ctx(path, items={"nte": items}, now=now, **opts)
            ctx.games = [GAMES["nte"]]
            ctx.webhook = ScriptedWebhook([], list(sends))
            return ctx
        ctx = ctx_at(first_day + 3600, [notice("06:00")])
        asyncio.run(maintenance.run(ctx))
        assert ctx.state.maintenance_record("nte")["versions"]["1.5"]["timing_notice"]["start_ts"] == start
        ctx.state.save()
        ctx = ctx_at(first_day + 7200, [notice("07:00")])
        asyncio.run(maintenance.run(ctx))
        state = ctx.state.maintenance_record("nte")["versions"]["1.5"]
        assert state["nte_timing_hold_day"] == first_day and not ctx.webhook.sends
        assert any("timing held" in warning for warning in ctx.warnings)
        ctx.state.save()
        ctx = ctx_at(start + 60, [])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and ctx.state.maintenance_record("nte")["versions"]["1.5"]["nte_timing_hold_day"] == first_day
        ctx.state.save()
        next_day = first_day + 86400
        ctx = ctx_at(start + 120, [notice("06:00", next_day)], [SendResult(True, 200, message_id="m")])
        asyncio.run(maintenance.run(ctx))
        state = ctx.state.maintenance_record("nte")["versions"]["1.5"]
        assert "nte_timing_hold_day" not in state and state["timing_notice"]["ts"] == next_day
        assert len(ctx.webhook.sends) == 1 and "Maintenance Started" in json.dumps(ctx.webhook.sends[0])


def test_nte_day_only_completion_requires_an_explicit_dated_clock():
    post = item("nte", "Version 1.5 Maintenance Completion Notice",
                "Version 1.5 maintenance has been completed.", source="nte")
    post = replace(post, published_ts=0, reference_ts=ts("2026-11-11T00:00:00"))
    assert not schedule.extract_maintenance(post).get("maint_completed_ts")
    bare = replace(post, text="Version 1.5 maintenance has been completed at 10:00 (UTC+8).")
    assert not schedule.extract_maintenance(bare).get("maint_completed_ts")
    dated = replace(post, text="Version 1.5 maintenance has been completed on Nov 11 at 10:00 (UTC+8).")
    assert schedule.extract_maintenance(dated)["maint_completed_ts"] == ts("2026-11-11T02:00:00")


def test_endfield_time_collision_does_not_join_conflicting_names():
    g = GAMES["endfield"]
    text = ("Arknights: Endfield Core Chapter [Other Patch] Version Preview Special Program "
            "goes live on October 6 at 19:30 (UTC+8).")
    post = item("endfield", "", text, published="2026-10-04T10:00:00")
    e = schedule.extract(g, post)
    pts = e.fields["program_ts"]
    records = {"name:Sanctuary of Ink": {"data": {"version_name": "Sanctuary of Ink", "program_ts": pts}}}
    schedule.assign_endfield_identities(g, [e], records)
    assert e.version is None


def test_endfield_reviewed_numeric_labels_are_display_only_and_exact():
    game = GAMES["endfield"]
    assert game.short == "ENDFIELD" and game.enabled and game.codes["ready"]
    for name, number in (("Global Launch", "1.0"),
                         ("Old Deep Water Dies, by Rising Tide It is Denied", "1.1"),
                         ("At the Wake of Spring", "1.2"), ("Sketches of Lost Heirlooms", "1.3"),
                         ("Homecoming", "1.4"), ("Dreamscape of Wind and Snow", "1.5"),
                         ("Sanctuary of Ink", "1.6"), ("Meeting You in the World o'Shrooms", "1.7")):
        identity = "name:" + name
        for kind in ("preload", "maintenance", "live", "phase2"):
            card = cards.maintenance_payload(game, identity, kind, start_ts=1800000000)
            assert f"[AKE - {number}]" in json.dumps(card) and not cards.validate_payload(card)
        assert f"Version {number}" in cards.program_title(game, {"version": identity})
        assert cards._schedule_display_version(game, {"version": "program:1800000000",
                                                       "endfield_bound_name": name}) == number
        assert maintenance._display_identity(game, "program:1800000000", {"endfield_bound_name": name}, {}) == identity
    assert cards._display_version(game, "name:Unknown Update") == "Unknown Update"
    assert cards._display_version(game, "name:sanctuary of ink") == "sanctuary of ink"
    assert cards._display_version(game, "program:1800000000") == "Upcoming"
    assert cards._display_version(game, "2.0") == "2.0"
    assert cards._display_version(GAMES["nte"], "1.6") == "1.6"
    assert GAMES["nte"].reviewed_display_versions.get("Crimson Vows and Final Bows") == "1.6"


def test_endfield_display_mapping_rejects_invalid_and_non_endfield_config():
    original = json.loads((ROOT / "config/games.json").read_text())
    original["games"]["endfield"]["reviewed_display_versions"] = {
        "Good": "1.6", "\nunsafe": "1.7", "Bad version": "1.7 @everyone",
        "Not a number": 1.7, "Brackets [x]": "1.9"}
    original["games"]["nte"]["reviewed_display_versions"] = {"Good": "9.9"}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "games.json"
        path.write_text(json.dumps(original))
        games = load_games(path)
        assert games["endfield"].reviewed_display_versions == {"Good": "1.6"}
        assert games["nte"].reviewed_display_versions == {"Good": "9.9"}
        original["games"]["endfield"]["reviewed_display_versions"] = {f"Name {i}": "1.6" for i in range(33)}
        path.write_text(json.dumps(original))
        assert load_games(path)["endfield"].reviewed_display_versions == {}


def test_silver_palace_launch_preview_post_mirror_edit_and_reviewed_display():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    # Exact wording and air time from the publisher's X / YouTube announcement.
    text = ("Silver Palace Official Launch Special Preview | Livestream Announcement\n\n"
            "Dear Detective,\nThe Silver Palace Official Launch Special Preview will air on "
            "2026/12/05 19:00 (UTC+8). Tune in as we reveal the latest intel on the official launch version!\n"
            "Head to the official livestream channels to set a reminder!\n"
            "Global launch on DEC 14. Pre-register now.")
    post = replace(item("silverpalace", "", text, published="2026-11-28T03:00:04"),
                   id="2126511416332943639", url="https://x.com/SilverPalace_EN/status/2126511416332943639")
    game = GAMES["silverpalace"]
    extracted = schedule.extract(game, post)
    assert extracted and extracted.fields["program_ts"] == ts("2026-12-05T11:00:00")
    assert extracted.version is None
    mirror = "https://discord.com/api/webhooks/222222222222222222/token"
    opts = {"DISCORD_WEBHOOK_SCHEDULE": HOOK, "DISCORD_WEBHOOK_SCHEDULE_MIRROR_SILVERPALACE": mirror}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, items={"silverpalace": []}, now=ts("2026-11-28T02:50:00"), **opts)
        ctx.games = [game]
        ctx.reachable[game.key] = True
        asyncio.run(schedule.run(ctx))
        assert not ctx.webhook.sent and ctx.state.save()
        ctx = make_ctx(path, items={game.key: [post]}, now=ts("2026-11-28T03:10:00"), **opts)
        ctx.games = [game]
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="primary"),
                                           SendResult(True, 200, message_id="mirror")])
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 2
        rec = ctx.state.schedule_records(game.key)[schedule.SILVER_LAUNCH_ID]
        assert rec["data"]["program_ts"] == ts("2026-12-05T11:00:00")
        assert "maint_start_ts" not in rec["data"] and "Version 1.0" in json.dumps(ctx.webhook.sends)
        assert set(ctx.state.schedule_records(game.key)) == {schedule.SILVER_LAUNCH_ID}
        assert "Official Launch Special Preview" in json.dumps(ctx.webhook.sends)
        assert ctx.state.save()
        # The same URL has no trustworthy edit sequence: a changed mirror read is held.
        revised = replace(post, text=text.replace("19:00", "20:00"))
        ctx = make_ctx(path, items={game.key: [revised]}, now=ts("2026-11-28T03:20:00"), **opts)
        ctx.games = [game]
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(schedule.run(ctx))
        assert not ctx.webhook.edits and not ctx.webhook.sends
        assert any("ordered revision evidence" in msg for msg in ctx.report)
        assert ctx.state.schedule_records(game.key)[schedule.SILVER_LAUNCH_ID]["data"]["program_ts"] == ts("2026-12-05T11:00:00")
        # A separately dated, explicit rescheduling post is synthetic and can update both copies.
        correction = replace(post, id="2222222222222222222", url="https://x.com/SilverPalace_EN/status/2222222222222222222",
                             published_ts=ts("2026-11-28T03:25:00"),
                             text="Silver Palace Official Launch Special Preview | Rescheduled\n"
                                  "The Official Launch Special Preview will air on 2026/12/05 20:00 (UTC+8).")
        ctx = make_ctx(path, items={game.key: [post, correction]}, now=ts("2026-11-28T03:30:00"), **opts)
        ctx.games = [game]
        ctx.webhook = ScriptedWebhook([SendResult(True, 200), SendResult(True, 200)])
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and len(ctx.webhook.edits) == 2 and not ctx.webhook.sends
        assert ctx.state.schedule_records(game.key)[schedule.SILVER_LAUNCH_ID]["data"]["program_ts"] == ts("2026-12-05T12:00:00")
        assert ctx.state.save()
        # Stale old copies and a different reminder cannot revert the corrected time.
        other = replace(revised, id="other", url="https://x.com/SilverPalace_EN/status/3333333333333333333",
                        text=text.replace("19:00", "21:00"))
        ctx = make_ctx(path, items={game.key: [post, correction, other]}, now=ts("2026-11-28T03:40:00"), **opts)
        ctx.games = [game]
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(schedule.run(ctx))
        assert not ctx.webhook.edits and not ctx.webhook.sends
        assert ctx.state.schedule_records(game.key)[schedule.SILVER_LAUNCH_ID]["data"]["program_ts"] == ts("2026-12-05T12:00:00")
        # This prospective notice is synthetic, not an observed publisher announcement.
        notice = item(game.key, "Official Launch Version Maintenance Notice",
                      "Maintenance begins December 14, 2026 at 06:00 (UTC+8) and ends "
                      "December 14, 2026 at 11:00 (UTC+8).", published="2026-12-10T03:00:00")
        ctx = make_ctx(path, items={game.key: [notice]}, now=ts("2026-12-10T04:00:00"), **opts)
        ctx.games = [game]
        ctx.webhook = ScriptedWebhook([SendResult(True, 200), SendResult(True, 200)])
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and len(ctx.webhook.edits) == 2 and not ctx.webhook.sends
        assert str(ts("2026-12-13T22:00:00")) in json.dumps(ctx.webhook.edits)
        assert post.url in json.dumps(ctx.webhook.edits)


def test_silver_enabled_schedule_baseline_future_numbered_program_and_replay():
    """Observed launch wording + synthetic future program; all Discord boundaries mocked."""
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.config import active_games, load_overrides, load_settings
    from gamexpress.discord import SendResult

    game = GAMES["silverpalace"]
    assert game.enabled and not game.released
    assert game in active_games(GAMES, load_settings({}))
    assert game.codes["enabled"] is True and game.codes["ready"] is True and game.codes["guarded"] is True
    assert game.codes["always_seed_silently"] is True and game.codes["seed_source"] == "gachafeed:silverpalace"
    assert game.codes["sources"] == [
        "gachafeed:silverpalace",
        "prydwen:silverpalace",
        "reddit-case:SilverPalaceOfficial",
        "x",
    ]
    assert not game.launcher and game.card.show_banners and game.cadence is None
    assert game.reviewed_display_versions == {schedule.SILVER_LAUNCH_ID: "1.0"}
    overrides = load_overrides()
    launch = overrides[game.key][schedule.SILVER_LAUNCH_ID]
    assert set(launch) == {"version_name", "_why", "launch_image", "launch_image_sha256", "banners"}
    assert launch["version_name"] == "Burned to Cinders"
    original = replace(item(game.key, "", "Silver Palace Official Launch Special Preview | Livestream Announcement\n"
                    "The Silver Palace Official Launch Special Preview will air on 2026/12/05 19:00 (UTC+8).",
                    published="2026-11-28T03:00:04"), id="2126511416332943639",
                    url="https://x.com/SilverPalace_EN/status/2126511416332943639")
    recap = item(game.key, "", "Silver Palace Official Launch Special Preview | Information Overview\n"
                 "The Silver Palace Official Launch Special Preview has now concluded. Thank you all for watching!\n"
                 "Silver Palace is officially set to launch worldwide on 2026/12/14, with pre-downloads available on 12/11!",
                 published="2026-12-05T12:15:00")
    trailer = item(game.key, "", "Silver Palace | Version 1.0 Trailer - Burned to Cinders\n"
                   "Global launch on DEC 14.", published="2026-12-05T11:30:00")
    assert schedule.extract(game, trailer) is None and schedule.extract(game, recap) is None
    assert maintenance.resolve_version_plans(game, {}, [recap, trailer], {}, {}, ts("2026-12-06T00:00:00")) == {}
    data = {"version": schedule.SILVER_LAUNCH_ID, "version_name": launch["version_name"]}
    title = cards.program_title(game, data)
    assert title == "Silver Palace Version 1.0 — Burned to Cinders | Official Launch Special Preview"
    # Without reviewed config, the unnumbered original still cannot invent 1.0.
    unreviewed = replace(game, reviewed_display_versions={})
    assert cards.program_title(unreviewed, data) == "Silver Palace Official Launch Special Preview"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def context(now, posts, sends=()):
            ctx = make_ctx(path, items={game.key: posts}, now=now, overrides=overrides,
                           DISCORD_WEBHOOK_SCHEDULE_SILVERPALACE=HOOK)
            ctx.games = [game]
            ctx.reachable[game.key] = True
            ctx.webhook = ScriptedWebhook([], list(sends))
            return ctx
        ctx = context(ts("2026-12-06T00:00:00"), [original, recap, trailer])
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends and not ctx.webhook.edits
        assert ctx.state.is_bootstrapped("schedule", game.key)
        record = ctx.state.schedule_records(game.key)[schedule.SILVER_LAUNCH_ID]
        assert record["data"]["version_name"] == "Burned to Cinders"
        assert not any(record["data"].get(k) for k in ("maint_start_ts", "maint_end_ts", "preinstall_ts"))
        assert ctx.state.save()
        # Synthetic prospective wording, not evidence that 1.1's program is announced.
        future = replace(original, id="synthetic-future", url="https://example.com/synthetic-silver-11",
                         published_ts=ts("2027-01-10T03:00:00"),
                         text='Silver Palace Version 1.1 "Synthetic Case" Special Program | Livestream Announcement\n'
                              'The Version 1.1 "Synthetic Case" Special Program will air on 2027/01/20 19:00 (UTC+8).')
        ctx = context(ts("2027-01-10T04:00:00"), [future], [SendResult(True, 200, message_id="future-message")])
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 1 and not ctx.webhook.edits
        payload = ctx.webhook.sends[0]
        assert "Version 1.1" in json.dumps(payload) and future.url in json.dumps(payload)
        record = ctx.state.schedule_records(game.key)["1.1"]
        assert record["data"]["program_ts"] == ts("2027-01-20T11:00:00")
        assert record["data"]["version_name"] == "Synthetic Case"
        assert "Burned to Cinders" not in json.dumps(payload)
        assert not cards.validate_payload(payload)
        assert ctx.state.save()
        ctx = context(ts("2027-01-10T04:10:00"), [future])
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends and not ctx.webhook.edits
        assert set(ctx.state.schedule_records(game.key)) == {schedule.SILVER_LAUNCH_ID, "1.1"}


def test_silver_palace_does_not_guess_identity_or_generic_mirror():
    from test_smoke import HOOK, make_ctx
    game = GAMES["silverpalace"]
    unrelated = item(game.key, "", "A Special Program airs December 6, 2026 at 19:00 (UTC+8).",
                     published="2026-11-28T03:00:04")
    unofficial = replace(unrelated, text="Official Launch Special Preview airs December 6, 2026 at 19:00 (UTC+8).",
                         official=False)
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", items={game.key: [unrelated, unofficial]},
                       now=ts("2026-11-28T04:00:00"), DISCORD_WEBHOOK_SCHEDULE_MIRROR=HOOK)
        ctx.games = [game]
        ctx.versions[game.key] = {"live": "1.0", "pre": "1.1"}
        assert schedule.version_extracts(ctx, game) == {}
        assert ctx.settings.mirror_webhook_source("schedule", game.key) == ("", None)


def test_silver_launch_notice_requires_explicit_official_headline():
    from test_smoke import HOOK, make_ctx

    game = GAMES["silverpalace"]
    post = item(game.key, "Official Launch Version Maintenance Notice",
                "Maintenance begins December 14, 2026 at 06:00 (UTC+8) and ends December 14, 2026 at 11:00 (UTC+8).",
                published="2026-12-10T03:00:00")
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", items={game.key: [post]}, now=ts("2026-12-10T04:00:00"),
                       DISCORD_WEBHOOK_SCHEDULE=HOOK)
        ctx.games = [game]
        extracted = schedule.version_extracts(ctx, game)
        assert set(extracted) == {schedule.SILVER_LAUNCH_ID}
        e = extracted[schedule.SILVER_LAUNCH_ID][0]
        assert e.kind == "maintenance" and e.fields["maint_start_ts"] == ts("2026-12-13T22:00:00")
        # X Items have no title; their first line is the headline.
        ctx.items[game.key] = [replace(post, title="", text=post.title + "\n" + post.text)]
        assert set(schedule.version_extracts(ctx, game)) == {schedule.SILVER_LAUNCH_ID}
        ctx.items[game.key] = [replace(post, title="Maintenance Notice", text=post.text + " Official launch version."),
                               replace(post, official=False)]
        assert schedule.version_extracts(ctx, game) == {}


def test_silver_first_run_seeds_even_an_upcoming_launch_preview():
    from test_smoke import HOOK, make_ctx

    game = GAMES["silverpalace"]
    post = item(game.key, "", "Silver Palace Official Launch Special Preview | Livestream Announcement\n"
                "The Silver Palace Official Launch Special Preview will air on 2026/12/05 19:00 (UTC+8).",
                published="2026-11-28T03:00:04")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, items={game.key: [post]}, now=ts("2026-11-28T04:00:00"),
                       DISCORD_WEBHOOK_SCHEDULE=HOOK)
        ctx.games = [game]
        ctx.reachable[game.key] = True
        asyncio.run(schedule.run(ctx))
        assert not ctx.webhook.sent and ctx.state.schedule_records(game.key)[schedule.SILVER_LAUNCH_ID]["status"] == "seeded"
        assert ctx.state.save()
        ctx = make_ctx(path, items={game.key: [post]}, now=ts("2026-11-28T04:10:00"),
                       DISCORD_WEBHOOK_SCHEDULE=HOOK)
        ctx.games = [game]
        asyncio.run(schedule.run(ctx))
        assert not ctx.webhook.sent and ctx.state.schedule_records(game.key)[schedule.SILVER_LAUNCH_ID]["status"] == "seeded"


def test_silver_correction_conflicts_and_stale_reads_do_not_revert():
    game = GAMES["silverpalace"]
    base = item(game.key, "", "Official Launch Special Preview | Livestream Announcement\n"
                "The Official Launch Special Preview will air on 2026/12/05 19:00 (UTC+8).",
                published="2026-11-28T03:00:00")
    def program(post):
        extracted = schedule.extract(game, post)
        assert extracted is not None
        schedule.assign_silver_launch_identity(game, [extracted])
        assert extracted.version == schedule.SILVER_LAUNCH_ID
        return extracted
    def corrected(clock, *, pub="2026-11-28T04:00:00", ident="2", suffix=""):
        return replace(base, id=ident, url="https://x.com/SilverPalace_EN/status/" + ident,
                       published_ts=ts(pub), text="Official Launch Special Preview | Rescheduled\n"
                       f"The Official Launch Special Preview will air on 2026/12/05 {clock} (UTC+8)." + suffix)
    now = ts("2026-11-28T06:00:00")
    record = {}
    record["data"] = schedule.merge(game, schedule.SILVER_LAUNCH_ID, [program(base)], record, {}, {}, now)
    assert record["data"]["program_ts"] == ts("2026-12-05T11:00:00")
    a, b = corrected("20:00"), corrected("21:00", ident="3")
    notes = []
    record["data"] = schedule.merge(game, schedule.SILVER_LAUNCH_ID, [program(a), program(b)], record, {}, {}, now, notes)
    assert record["data"]["program_ts"] == ts("2026-12-05T11:00:00")
    assert any("conflicting rescheduling" in x for x in notes)
    # A rescheduling cue for some other subject is not evidence the preview moved.
    unrelated = replace(corrected("20:00", pub="2026-11-28T04:20:00"),
                        text="Official Launch Special Preview | Livestream Announcement\n"
                             "The Official Launch Special Preview will air on 2026/12/05 20:00 (UTC+8).\n"
                             "A private appointment was postponed.")
    record["data"] = schedule.merge(game, schedule.SILVER_LAUNCH_ID, [program(unrelated)], record, {}, {}, now)
    assert record["data"]["program_ts"] == ts("2026-12-05T11:00:00")
    notes = []
    ambiguous = corrected("20:00", pub="2026-11-28T04:30:00",
                          suffix=" Previously scheduled 2026/12/05 19:00 (UTC+8).")
    record["data"] = schedule.merge(game, schedule.SILVER_LAUNCH_ID, [program(ambiguous)], record, {}, {}, now, notes)
    assert record["data"]["program_ts"] == ts("2026-12-05T11:00:00")
    assert any("ambiguous rescheduling dates" in x for x in notes)
    later = corrected("22:00", pub="2026-11-28T05:00:00", ident="4")
    record["data"] = schedule.merge(game, schedule.SILVER_LAUNCH_ID, [program(later)], record, {}, {}, now)
    assert record["data"]["program_ts"] == ts("2026-12-05T14:00:00")
    # Old pinned announcement, old rescheduling post, and a stale version of the
    # new post cannot undo a newer official notice after reload.
    record = json.loads(json.dumps(record))
    stale_same_id = replace(later, text=later.text.replace("22:00", "18:00"))
    record["data"] = schedule.merge(game, schedule.SILVER_LAUNCH_ID,
                                    [program(base), program(a), program(stale_same_id)], record, {}, {}, now)
    assert record["data"]["program_ts"] == ts("2026-12-05T14:00:00")


def test_silver_discards_unofficial_and_giveaway_announcements():
    game = GAMES["silverpalace"]
    text = ("Official Launch Special Preview will air on 2026/12/05 19:00 (UTC+8).")
    fake = item(game.key, "", text, published="2026-11-28T03:00:00", official=False)
    giveaway = replace(fake, official=True, text="Giveaway Event: " + text)
    assert schedule.extract(game, fake) is None
    assert schedule.extract(game, giveaway) is None


def test_zzz_observed_screenshot_preload_estimate_upgrades_from_official_notice():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    # The notice excerpt and timestamps are taken from the supplied ZZZ screenshot;
    # Discord/API boundaries here are mocked, not a replay of production.
    notice = item("zzz", 'Version 3.4 "The Finality of the Day" Pre-Download & Update Notice',
                  "Dear Proxies,\nVersion 3.4 is now available for pre-download.\n"
                  "[Pre-Download Period]\n2026/11/30 12:00 (UTC+8) – 2026/12/02 05:50 (UTC+8)",
                  source="hoyolab", published="2026-11-30T04:05:00")
    opts = {"ONLY": "maintenance", "MAINTENANCE_ENABLED": "1", "MAINTENANCE_GAMES": "zzz",
            "DISCORD_WEBHOOK_MAINTENANCE_ZZZ": HOOK}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def context(now, items, sends=(), edits=()):
            ctx = make_ctx(path, items={"zzz": items}, now=now, versions={"zzz": {"live": "3.3"}}, **opts)
            ctx.games = [GAMES["zzz"]]
            ctx.webhook = ScriptedWebhook(list(edits), list(sends))
            return ctx
        with (patch.object(maintenance, "_ensure_inputs_for_games", new=AsyncMock()),
              patch.object(maintenance.launcher, "hoyoplay_basic_info", new=AsyncMock(return_value={})),
              patch.object(maintenance, "resolve_launch_media", new=AsyncMock(return_value=(5, None)))):
            ctx = context(ts("2026-11-30T03:55:00"), [])
            asyncio.run(maintenance.run(ctx))
            assert not ctx.webhook.sends and path.exists()
            ctx = context(ts("2026-11-30T04:00:10"), [], [SendResult(True, 200, message_id="preload")])
            asyncio.run(maintenance.run(ctx))
            assert not ctx.errors and len(ctx.webhook.sends) == 1
            assert "Pre-Load Started" in json.dumps(ctx.webhook.sends)
            assert "Estimated (version cadence)" in json.dumps(ctx.webhook.sends)
            ctx.state.save()
            ctx = context(ts("2026-11-30T04:10:00"), [notice], edits=[SendResult(True, 200)])
            asyncio.run(maintenance.run(ctx))
            assert not ctx.errors and not ctx.webhook.sends and len(ctx.webhook.edits) == 1
            assert ctx.webhook.edits[0][0] == "preload"
            assert "Estimated (version cadence)" not in json.dumps(ctx.webhook.edits)
            assert str(ts("2026-11-30T04:00:00")) in json.dumps(ctx.webhook.edits)
            assert ctx.state.maintenance_record("zzz")["versions"]["3.4"]["preload"]["provenance"] == "official"
            ctx.state.save()
            ctx = context(ts("2026-11-30T04:20:00"), [notice])
            asyncio.run(maintenance.run(ctx))
            assert not ctx.errors and not ctx.webhook.sends and not ctx.webhook.edits


def test_hna_ananta_unversioned_prelaunch_program_has_noninvented_identity():
    from test_smoke import make_ctx

    # Prospective examples only, not real publisher announcements.
    cases = (("hna", "Honkai: Nexus Anima Special Program"), ("ananta", "ANANTA Livestream"))
    for key, headline in cases:
        post = item(key, "", f"{headline}\nThe {headline} will air on 2027/01/10 19:00 (UTC+8).",
                    published="2027-01-01T00:00:00")
        game = replace(GAMES[key], prelaunch_program_identity=True)
        extracted = schedule.extract(game, post)
        assert extracted and extracted.kind == "program" and extracted.fields["program_ts"]
        assert extracted.version is None
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(Path(tmp) / "state.json", items={key: [post]}, now=ts("2027-01-01T01:00:00"))
            ctx.games = [game]
            identity = f"program:{ts('2027-01-10T11:00:00')}"
            assert schedule.version_extracts(ctx, GAMES[key]) == {}  # shipped flag is off
            assert set(schedule.version_extracts(ctx, game)) == {identity}
            assert cards.program_title(GAMES[key], {"version": identity, "program_name": GAMES[key].program_label}) == f"{GAMES[key].name} {GAMES[key].program_label}"
            assert not schedule.valid_version_identity(GAMES[key], identity)  # not a maintenance version


def test_prelaunch_programs_post_mirror_edit_hold_and_deduplicate():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    cases = (("hna", "Honkai: Nexus Anima Special Program"), ("ananta", "ANANTA Livestream"))
    for key, name in cases:
        game = replace(GAMES[key], prelaunch_program_identity=True)
        headline = f"{name}\nThe {name} will air on 2027/01/10 19:00 (UTC+8)."
        post = replace(item(key, "", headline, published="2027-01-01T00:00:00"),
                       url=f"https://x.com/example/status/{'2' * 19}")
        identity = f"program:{ts('2027-01-10T11:00:00')}"
        mirror = "https://discord.com/api/webhooks/222222222222222222/token"
        opts = {"DISCORD_WEBHOOK_SCHEDULE": HOOK, f"DISCORD_WEBHOOK_SCHEDULE_MIRROR_{key.upper()}": mirror}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            ctx = make_ctx(path, items={key: []}, now=ts("2026-12-31T23:55:00"), **opts)
            ctx.games = [game]
            ctx.reachable[key] = True
            asyncio.run(schedule.run(ctx))
            assert not ctx.webhook.sent
            ctx.state.save()
            ctx = make_ctx(path, items={key: [post]}, now=ts("2027-01-01T00:10:00"), **opts)
            ctx.games = [game]
            ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="primary"),
                                               SendResult(True, 200, message_id="mirror")])
            asyncio.run(schedule.run(ctx))
            assert not ctx.errors and len(ctx.webhook.sends) == 2
            assert "1.0" not in json.dumps(ctx.webhook.sends)
            assert game.name in json.dumps(ctx.webhook.sends)
            assert ctx.webhook.sends[1]["allowed_mentions"] == {"parse": []}
            assert set(ctx.state.schedule_records(key)) == {identity}
            ctx.state.save()
            # Same announcement gains artwork; both existing copies are edited once.
            with_art = replace(post, images=["https://pbs.twimg.com/media/example.jpg"])
            ctx = make_ctx(path, items={key: [with_art]}, now=ts("2027-01-01T00:20:00"), **opts)
            ctx.games = [game]
            ctx.webhook = ScriptedWebhook([SendResult(True, 200), SendResult(True, 200)])
            asyncio.run(schedule.run(ctx))
            assert not ctx.errors and not ctx.webhook.sends and len(ctx.webhook.edits) == 2
            assert "https://pbs.twimg.com/media/example.jpg" in json.dumps(ctx.webhook.edits)
            ctx.state.save()
            ctx = make_ctx(path, items={key: [with_art]}, now=ts("2027-01-01T00:30:00"), **opts)
            ctx.games = [game]
            ctx.webhook = ScriptedWebhook([])
            asyncio.run(schedule.run(ctx))
            assert not ctx.webhook.edits and not ctx.webhook.sends and not ctx.errors
            # Same-URL time edit is held because the mirror provides no ordered revision.
            edited = replace(with_art, text=headline.replace("19:00", "20:00"))
            ctx = make_ctx(path, items={key: [edited]}, now=ts("2027-01-01T00:40:00"), **opts)
            ctx.games = [game]
            ctx.webhook = ScriptedWebhook([])
            asyncio.run(schedule.run(ctx))
            assert not ctx.webhook.edits and not ctx.webhook.sends
            assert any("ordered revision evidence" in note for note in ctx.report)
            assert ctx.state.schedule_records(key)[identity]["data"]["program_ts"] == ts("2027-01-10T11:00:00")
            # A different, potentially rescheduled time cannot open a second card.
            new_url = replace(edited, id="another", url=f"https://x.com/example/status/{'3' * 19}")
            ctx = make_ctx(path, items={key: [new_url]}, now=ts("2027-01-01T00:50:00"), **opts)
            ctx.games = [game]
            ctx.webhook = ScriptedWebhook([])
            asyncio.run(schedule.run(ctx))
            assert not ctx.webhook.edits and not ctx.webhook.sends
            assert any("may be a correction" in note for note in ctx.report)
            assert set(ctx.state.schedule_records(key)) == {identity}


def test_prelaunch_identity_conflicts_seed_and_lookups_fail_closed():
    from test_smoke import HOOK, make_ctx

    from gamexpress import runner

    for key, name in (("hna", "Honkai: Nexus Anima Special Program"), ("ananta", "ANANTA Livestream")):
        game = replace(GAMES[key], prelaunch_program_identity=True)
        post = item(key, "", f"{name}\nThe {name} will air on 2027/01/10 19:00 (UTC+8).",
                    published="2027-01-01T00:00:00")
        identity = f"program:{ts('2027-01-10T11:00:00')}"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            ctx = make_ctx(path, items={key: [post]}, now=ts("2027-01-01T01:00:00"), DISCORD_WEBHOOK_SCHEDULE=HOOK)
            ctx.games = [game]
            ctx.reachable[key] = True
            asyncio.run(schedule.run(ctx))
            assert not ctx.webhook.sent and ctx.state.schedule_records(key)[identity]["status"] == "seeded"
            ctx.state.save()
            ctx = make_ctx(path, items={key: [post]}, now=ts("2027-01-01T01:10:00"), DISCORD_WEBHOOK_SCHEDULE=HOOK)
            ctx.games = [game]
            asyncio.run(schedule.run(ctx))
            assert not ctx.webhook.sent
            assert asyncio.run(runner.find_program(ctx, game, identity)) is None
            # A numbered post for the same event, but a different URL, is held
            # instead of making a second delivery or silently merging records.
            numbered = replace(post, text=post.text.replace(name, name + " Version 1.0"),
                               url="https://example.com/different")
            ctx.items[key] = [numbered]
            assert schedule.version_extracts(ctx, game) == {}
            assert any("may duplicate" in note for note in ctx.report)
        # Competing unnumbered times on first observation do not open two cards.
        second = replace(post, id="other", url="https://example.com/other",
                         text=post.text.replace("19:00", "20:00"))
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(Path(tmp) / "state.json", items={key: [post, second]}, now=ts("2027-01-01T01:00:00"))
            ctx.games = [game]
            assert schedule.version_extracts(ctx, game) == {}
            assert any("may be a correction" in note for note in ctx.report)
            ctx.items[key] = [post, replace(post, id="another", url="https://example.com/another")]
            assert schedule.version_extracts(ctx, game) == {}  # matching times do not prove identity


def test_prelaunch_identity_same_url_survives_numeric_and_live_without_automatic_notice_join():
    from test_smoke import make_ctx

    for key, headline in (("hna", "Honkai: Nexus Anima Special Program"), ("ananta", "ANANTA Livestream")):
        game = replace(GAMES[key], prelaunch_program_identity=True)
        post = item(key, "", f"{headline}\nThe {headline} will air on 2027/01/10 19:00 (UTC+8).",
                    published="2027-01-01T00:00:00")
        identity = f"program:{ts('2027-01-10T11:00:00')}"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            ctx = make_ctx(path, items={key: [post]}, now=ts("2027-01-01T01:00:00"))
            ctx.games = [game]
            asyncio.run(schedule.run(ctx))
            recs = ctx.state.schedule_records(key)
            assert identity in recs
            # The exact announcement is later edited to mention a numeric version.
            # Retain the existing delivery identity even after live data appears.
            numeric = replace(post, text=post.text.replace(headline, headline + " Version 1.0"))
            ctx.items[key] = [numeric]
            ctx.versions[key] = {"live": "1.0"}
            assert set(schedule.version_extracts(ctx, game)) == {identity}
            recs["1.0"] = {"status": "posted", "data": {"version": "1.0"}}
            assert schedule.version_extracts(ctx, game) == {}
            assert any("records collide" in note for note in ctx.report)
            # An unnumbered launch maintenance notice is never joined by date
            # to an anonymous program or treated as that program's identity.
            notice = item(key, "Maintenance Notice", "Maintenance begins 2027/01/11 06:00 (UTC+8).",
                          published="2027-01-09T00:00:00")
            plans = maintenance.resolve_version_plans(game, {identity: recs[identity]}, [notice], {}, {},
                                                      ts("2027-01-09T01:00:00"))
            assert identity not in plans


def test_non_numeric_programs_skip_unsafe_generic_announcement_lookup():
    from test_smoke import make_ctx

    from gamexpress import runner

    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json")
        for key, identity in (("hna", "program:1799588400"), ("ananta", "program:1799588400"),
                              ("silverpalace", schedule.SILVER_LAUNCH_ID)):
            assert asyncio.run(runner.find_program(ctx, GAMES[key], identity)) is None


def test_prelaunch_full_runner_real_x_adapter_primary_and_mirrors_offline():
    from test_smoke import HOOK

    from gamexpress import runner
    from gamexpress.config import load_settings
    from gamexpress.discord import SendResult
    from gamexpress.sources.twitter import XClient

    observed = {
        "honkaina": "Honkai: Nexus Anima Special Program\nThe Special Program will air on 2027/01/10 19:00 (UTC+8).",
        "ananta_en": "ANANTA Livestream\nThe ANANTA Livestream will air on 2027/01/10 20:00 (UTC+8).",
        "silverpalace_en": "Silver Palace Official Launch Special Preview | Livestream Announcement\n"
                           "The Silver Palace Official Launch Special Preview will air on 2027/01/10 21:00 (UTC+8).",
    }
    # HNA, ANANTA and this Silver date are hypothetical. Only the Silver wording
    # is sourced from its real launch announcement. No network or Discord is used.
    stage = {"value": 0}
    now = ts("2027-01-01T00:00:00")
    class Fetcher:
        def __init__(self, *args, **kwargs):
            pass
        def summary(self):
            return "offline"
    class X(XClient):
        async def timeline(self, account):
            self.reachable.add(account.lower())
            if not stage["value"]:
                return []
            return [{"id": str(2000000000000000000 + list(observed).index(account.lower())),
                     "ts": now, "text": observed[account.lower()], "images": [], "links": []}]
        async def tweet(self, ident, account=None):
            return None  # real XClient.items uses the verified mocked timeline fallback
        async def program_tweet(self, game, version):
            raise AssertionError("generic lookup must not run for an already-seen program")
    class Hook:
        def __init__(self, *args, **kwargs):
            self.sends, self.edits = [], []
            self.unconfirmed_post = False
        async def send(self, url, payload, **kwargs):
            self.sends.append((url, payload))
            return SendResult(True, 200, message_id=f"msg-{len(self.sends)}")
        async def edit(self, url, mid, payload):
            self.edits.append((url, mid, payload))
            return SendResult(True, 200)
    games = {key: replace(GAMES[key], enabled=True, prelaunch_program_identity=True)
             for key in ("hna", "ananta", "silverpalace")}
    hooks = {key: HOOK.replace("123456789012345678", f"{digit}23456789012345678")
             for digit, key in enumerate(games, 2)}
    with tempfile.TemporaryDirectory() as tmp:
        env = {"STATE_PATH": str(Path(tmp) / "state.json"), "ONLY": "schedule", "REDDIT_ENABLED": "0",
               "DISCORD_WEBHOOK_SCHEDULE": HOOK, "COUNTDOWN_ESTIMATES": "0", "BANNER_FEED": "0",
               "BANNER_SEARCH": "0", "BANNER_CALENDAR": "0", "GACHA_WIKI": "0"}
        env.update({f"DISCORD_WEBHOOK_SCHEDULE_MIRROR_{key.upper()}": url for key, url in hooks.items()})
        settings = load_settings(env)
        async def step(active, clock):
            stage["value"] = active
            with (patch.object(runner, "Fetcher", Fetcher), patch.object(runner, "XClient", X),
                  patch.object(runner, "WebhookClient", Hook), patch.object(runner.time, "time", return_value=clock),
                  patch.object(runner.hoyolab, "fetch_items", new=AsyncMock(return_value=[]))):
                result = await runner.run_once(settings, games_all=games, overrides={}, session=object())
            assert not result.errors, result.errors
            return result
        seeded = asyncio.run(step(0, now - 60))
        assert not seeded.webhook.sends and all(seeded.state.is_bootstrapped("schedule", k) for k in games)
        fresh = asyncio.run(step(1, now + 60))
        assert len(fresh.webhook.sends) == 6
        assert sum(url == HOOK for url, _ in fresh.webhook.sends) == 3
        assert {url for url, _ in fresh.webhook.sends if url != HOOK} == set(hooks.values())
        assert all(payload["allowed_mentions"] == {"parse": []}
                   for url, payload in fresh.webhook.sends if url != HOOK)
        assert all(fresh.state.schedule_records(k) for k in games)
        repeated = asyncio.run(step(1, now + 120))
        assert not repeated.webhook.sends and not repeated.webhook.edits


def test_anonymous_prelaunch_never_joins_speculative_notice_or_lookups():
    from test_smoke import make_ctx

    for key, title in (("hna", "Honkai: Nexus Anima Special Program"), ("ananta", "ANANTA Livestream")):
        game = replace(GAMES[key], prelaunch_program_identity=True)
        post = item(key, "", f"{title}\nThe {title} will air on 2027/01/10 19:00 (UTC+8).",
                    published="2027-01-01T00:00:00")
        identity = f"program:{ts('2027-01-10T11:00:00')}"
        with tempfile.TemporaryDirectory() as tmp:
            ctx = make_ctx(Path(tmp) / "state.json", items={key: [post]}, now=ts("2027-01-01T01:00:00"))
            ctx.games = [game]
            ctx.estimates[key] = {"maint_start_ts": ts("2027-01-13T00:00:00")}
            ctx.banners[key] = [{"name": "Unrelated"}]
            with patch.object(schedule, "gather_wiki_lineup", new=AsyncMock(side_effect=AssertionError("unsafe wiki"))):
                asyncio.run(schedule.run(ctx))
            assert not ctx.errors
            record = ctx.state.schedule_records(key)[identity]
            assert not record["data"].get("maint_start_ts")
            record["data"]["version_name"] = "Imaginary Update"
            notice = item(key, "Imaginary Update Maintenance Notice",
                          "Maintenance begins 2027/01/11 06:00 (UTC+8).",
                          published="2027-01-09T00:00:00")
            ctx.items[key] = [notice]
            assert identity not in schedule.version_extracts(ctx, game)
            with patch("gamexpress.sources.banner_search.find", new=AsyncMock(side_effect=AssertionError("unsafe search"))):
                asyncio.run(schedule.gather_banner_search(ctx, game, {identity: record}, {}))
            ctx.now = ts("2027-01-15T00:00:00")
            other = replace(post, url="https://example.com/another", text=post.text.replace("01/10", "01/20"))
            ctx.items[key] = [other]
            assert schedule.version_extracts(ctx, game) == {}  # even after the first broadcast


def test_anonymous_prelaunch_rejects_ambiguous_or_unofficial_sources():
    from test_smoke import make_ctx

    for key, title in (("hna", "Honkai: Nexus Anima Special Program"), ("ananta", "ANANTA Livestream")):
        post = item(key, "", f"{title}\nThe {title} will air on 2027/01/10 19:00 (UTC+8).",
                    published="2027-01-01T00:00:00")
        game = replace(GAMES[key], prelaunch_program_identity=True)
        bad = [replace(post, official=False), replace(post, url=""),
               replace(post, published_ts=ts("2027-01-03T00:00:00")),
               replace(post, text=post.text + " Another event begins 2027/01/11 19:00 (UTC+8).")]
        for candidate in bad:
            with tempfile.TemporaryDirectory() as tmp:
                ctx = make_ctx(Path(tmp) / "state.json", items={key: [candidate]}, now=ts("2027-01-01T01:00:00"))
                assert schedule.version_extracts(ctx, game) == {}


def test_reviewed_endfield_catalog_uses_exact_identity_and_real_observation_boundary():
    from gamexpress.config import load_overrides

    game = GAMES["endfield"]
    overrides = load_overrides()["endfield"]
    catalog = overrides["_reviewed_launch_media"]
    assert catalog["Dreamscape of Wind and Snow"]["launch_video"] == (
        "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/"
        "YDUTE5gscDZ229CW/36/07/3607ba2c86410df64d7eee11eb1d90e3.mp4")
    assert catalog["Dreamscape of Wind and Snow"]["observed_at"] == "2026-09-01T22:18:04Z"
    assert "Homecoming" not in catalog  # mid-patch 1.4 video phase is not established
    for name, number in (("Dreamscape of Wind and Snow", "1.5"), ("Sanctuary of Ink", "1.6"),
                         ("Meeting You in the World o'Shrooms", "1.7")):
        entry = catalog[name]
        observed = schedule._to_ts(entry["observed_at"])
        version = "name:" + name
        records = {version: {"data": {"version": version}}}
        early = maintenance.resolve_version_plans(game, records, [], {}, overrides, observed - 1)
        assert "launch_video" not in early[version]["override"]
        plan = maintenance.resolve_version_plans(game, records, [], {}, overrides, observed)[version]
        assert plan["override"]["launch_video"] == entry["launch_video"]
        assert cards._display_version(game, version) == number
        assert set(maintenance.resolve_version_plans(game, {}, [], {}, overrides, observed)) == set()
        class Fetcher:
            def __init__(self, video):
                self.video = video

            async def verify_media(self, url):
                return url == self.video
        ctx = type("Ctx", (), {"fetcher": Fetcher(entry["launch_video"]), "now": observed,
                                "versions": {"endfield": {}}})()
        chosen = asyncio.run(maintenance.resolve_launch_media(ctx, game, version, plan, {},
                              basic_info={}, program_pins={}))
        assert chosen == (1, entry["launch_video"])
        payload = cards.maintenance_payload(game, version, "maintenance", start_ts=observed, media_url=chosen[1])
        assert f"[AKE - {number}]" in json.dumps(payload) and chosen[1] in json.dumps(payload)
        assert not cards.validate_payload(payload)
        assert "phase2_media" not in plan["override"]  # not yet observed at first clip's boundary
        explicit = {**overrides, version: {"launch_video": ""}}
        plan = maintenance.resolve_version_plans(game, records, [], {}, explicit, observed)[version]
        assert plan["override"]["launch_video"] == ""  # explicit opt-out wins

    phase2 = catalog["Sanctuary of Ink"]["phase2_media"]
    phase_time = schedule._to_ts(phase2["observed_at"])
    identity = "name:Sanctuary of Ink"
    records = {identity: {"data": {"version": identity}}}
    before = maintenance.resolve_version_plans(game, records, [], {}, overrides, phase_time - 1)[identity]
    assert "phase2_media" not in before["override"]
    after = maintenance.resolve_version_plans(game, records, [], {}, overrides, phase_time)[identity]
    assert maintenance._reviewed_phase2(after, phase_time) == (phase2["video"], phase_time)
    no_phase2 = {**overrides, identity: {"phase2_media": {}}}
    assert maintenance.resolve_version_plans(game, records, [], {}, no_phase2, phase_time)[identity]["override"]["phase2_media"] == {}
    for bad_video in (phase2["video"] + "?v=123", phase2["video"].replace("gl-utils-public.hg-cdn.com", "peebify.net"),
                      phase2["video"] + "#x", "https://gl-utils-public.hg-cdn.com/bad.mp4"):
        bad_entry = {**catalog["Sanctuary of Ink"], "launch_video": bad_video,
                     "phase2_media": {**phase2, "video": bad_video}}
        bad_catalog = {"_reviewed_launch_media": {"Sanctuary of Ink": bad_entry}}
        bad_plan = maintenance.resolve_version_plans(game, records, [], {}, bad_catalog, phase_time)[identity]
        assert "launch_video" not in bad_plan["override"] and "phase2_media" not in bad_plan["override"]

    name = "Sanctuary of Ink"
    ver = "program:1800000000"
    when = 1800000001
    bound = {ver: {"data": {"version": ver, "endfield_bound_name": name}}}
    plan = maintenance.resolve_version_plans(game, bound, [], {}, overrides, when)
    assert set(plan) == {ver} and plan[ver]["override"]["launch_video"] == catalog[name]["launch_video"]
    unbound = {ver: {"data": {"version": ver}}}
    assert "launch_video" not in maintenance.resolve_version_plans(game, unbound, [], {}, overrides, when)[ver]["override"]
    conflicting = {ver: {"endfield_bound_name": "Meeting You in the World o'Shrooms", "observed_preinstall_ts": when}}
    result = maintenance.resolve_version_plans(game, bound, [], {}, overrides, when, maintenance_versions=conflicting)
    assert "launch_video" not in result[ver]["override"]
    unknown = {"name:Unknown Update": {"data": {"version": "name:Unknown Update"}}}
    assert "launch_video" not in maintenance.resolve_version_plans(game, unknown, [], {}, overrides, when)["name:Unknown Update"]["override"]


def test_reviewed_endfield_catalog_selects_video_and_falls_back_without_network():
    from gamexpress.config import load_overrides
    from gamexpress.http import Fetcher

    game = GAMES["endfield"]
    overrides = load_overrides()["endfield"]
    version = "name:Sanctuary of Ink"
    video = overrides["_reviewed_launch_media"]["Sanctuary of Ink"]["launch_video"]
    fallback = "https://pbs.twimg.com/media/example.jpg?name=orig"
    observed = schedule._to_ts(overrides["_reviewed_launch_media"]["Sanctuary of Ink"]["observed_at"])
    records = {version: {"data": {"version": version}}}
    plan = maintenance.resolve_version_plans(game, records, [], {}, overrides, observed)[version]
    plan["schedule_images"] = [fallback]
    fetcher = Fetcher(session=None)
    available = {video, fallback}
    calls = []
    async def prefix(url, **kwargs):
        calls.append(url)
        if url not in available:
            return None
        if url == video:
            return b"\x00\x00\x00\x18ftypisom" + bytes(20), "video/mp4"
        return b"\xff\xd8\xff" + bytes(20), "image/jpeg"
    fetcher._news_media_prefix = prefix
    ctx = type("Ctx", (), {"fetcher": fetcher, "now": observed, "versions": {"endfield": {}}})()
    async def run():
        state = {}
        tier, selected = await maintenance.resolve_launch_media(ctx, game, version, plan, state,
                           basic_info={}, program_pins={})
        assert (tier, selected) == (1, video) and state["launch_media"]["version"] == version
        payload = cards.maintenance_payload(game, version, "maintenance", start_ts=observed, media_url=selected)
        assert "[AKE - 1.6]" in json.dumps(payload) and video in json.dumps(payload)
        assert not cards.validate_payload(payload) and calls == [video]
        available.remove(video)
        tier, selected = await maintenance.resolve_launch_media(ctx, game, version, plan, {},
                           basic_info={}, program_pins={})
        assert (tier, selected) == (2, fallback)
        for bad in (False, None, "not-a-date"):
            altered = {"_reviewed_launch_media": {"Sanctuary of Ink": {
                "reviewed": True, "launch_video": video, "observed_at": bad}}}
            bad_plan = maintenance.resolve_version_plans(game, records, [], {}, altered, observed)[version]
            assert "launch_video" not in bad_plan["override"]
    asyncio.run(run())


def test_silver_maintenance_only_explicit_launch_identity_delivery_and_replay():
    # Prospective publisher notice wording and clock are synthetic, not a claim of a live source.
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    game = GAMES["silverpalace"]
    start = ts("2026-12-13T22:00:00")
    end = ts("2026-12-14T03:00:00")
    post = item(game.key, "Official Launch Version Maintenance Notice",
                "Maintenance begins December 14, 2026 at 06:00 (UTC+8) and ends December 14, 2026 at 11:00 (UTC+8).",
                published="2026-12-10T03:00:00")
    complete = item(game.key, "Official Launch Version Maintenance Completion Notice",
                    "Maintenance has been completed. Servers are now online.",
                    published="2026-12-14T02:00:00")
    name = schedule.SILVER_LAUNCH_ID
    plan = maintenance.resolve_version_plans(game, {}, [post], {}, {}, start - 60)
    assert set(plan) == {name}
    assert plan[name]["maint_start_ts"] == start and plan[name]["maint_end_ts"] == end
    assert plan[name]["preinstall_ts"] is None and plan[name]["live_ts"] is None
    for bad in (replace(post, official=False), replace(post, published_ts=0),
                replace(post, published_ts=start),
                replace(post, title="Maintenance Notice", text=post.text + " Official launch version.")):
        assert maintenance.resolve_version_plans(game, {}, [bad], {}, {}, start - 60) == {}
    opts = {"ONLY": "maintenance", "MAINTENANCE_GAMES": "silverpalace",
            "DISCORD_WEBHOOK_MAINTENANCE_SILVERPALACE": HOOK}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def ctx_at(now, posts, sends=(), edits=()):
            ctx = make_ctx(path, items={game.key: posts}, now=now, **opts)
            ctx.games = [game]
            ctx.webhook = ScriptedWebhook(list(edits), list(sends))
            return ctx
        ctx = ctx_at(start - 3600, [post])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.errors
        ctx.state.save()
        ctx = ctx_at(start + 60, [post], [SendResult(True, 200, message_id="maint")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        payload = ctx.webhook.sends[0]
        assert "[SILVERPALACE - 1.0]" in json.dumps(payload)
        assert "launch:official-preview" not in json.dumps(payload)
        assert "Maintenance Started" in json.dumps(payload) and not cards.validate_payload(payload)
        assert ctx.state.maintenance_record(game.key)["versions"][name]["maintenance"]["status"] == "posted"
        ctx.state.save()
        ctx = ctx_at(ts("2026-12-14T02:00:00") + 60, [post, complete],
                     [SendResult(True, 200, message_id="live")], [SendResult(True, 200)])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        assert "Servers Live" in json.dumps(ctx.webhook.sends[0])
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        assert len(ctx.webhook.edits) == 1
        ctx.state.save()
        replay = ctx_at(ctx.now + 60, [post, complete])
        asyncio.run(maintenance.run(replay))
        assert not replay.errors and not replay.webhook.sends and not replay.webhook.edits


def test_guarded_code_disagreement_posts_tba_and_survives_outage():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit
    from gamexpress.state import State
    for key, seed, tracker, official in (("nte", "gachafeed:nte", "gachafeed", "nte_official"),
                                         ("endfield", "ogc-case:endfield", "ogc", "endfield_official")):
        for deadline in (None, 1_799_999_900):
            game = replace(GAMES[key], codes={**GAMES[key].codes, "ready": True, "sources": [seed, "official:test"]})
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "state.json"
                ctx = make_ctx(path, now=1_800_000_000, codes_table={seed: [CodeHit("Baseline1", tracker)],
                               "official:test": []}, **{f"DISCORD_WEBHOOK_NEWS_{key.upper()}": HOOK})
                ctx.games, ctx.code_games = [], [game]
                asyncio.run(codeposter.run(ctx))
                ctx.code_sources.table[seed].append(CodeHit("NewCase12", tracker, expired=True, expires_at=deadline))
                ctx.code_sources.table["official:test"] = [CodeHit("NewCase12", official, verified=True)]
                asyncio.run(codeposter.run(ctx))
                rec = ctx.state.code_records(key)["NewCase12"]
                assert rec["status"] == "posted" and rec["expiry_disputed"] is True
                assert len(ctx.webhook.sent) == 1
                assert "Expiry: TBA" in json.dumps(ctx.webhook.sent[0]["payload"])
                peer = State.load(Path(tmp) / "peer.json")
                peer.code_records(key)["NewCase12"] = {"status": "pending", "durable": True}
                assert peer.merge_peer(ctx.state.data, durable_code_games={key}) > 0
                assert peer.code_records(key)["NewCase12"]["expiry_disputed"] is True
                assert ctx.state.save()
                ctx.state = State.load(path)
                ctx.code_sources.table[seed] = None
                ctx.now += 60
                asyncio.run(codeposter.run(ctx))
                assert ctx.state.code_records(key)["NewCase12"]["status"] == "posted"
                assert len(ctx.webhook.sent) == 1
    info = codeposter.group_hits([CodeHit("NewCase12", "x", verified=True),
                                  CodeHit("NewCase12", "ogc", expired=True)])["NewCase12"]
    assert not codeposter.gate(info)[0]


def test_guarded_seed_disagreement_does_not_block_or_backfill():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit
    from gamexpress.state import State
    game = replace(GAMES["nte"], codes={**GAMES["nte"].codes, "ready": True,
                                        "sources": ["gachafeed:nte", "other:test"]})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, now=1_800_000_000, codes_table={
            "gachafeed:nte": [CodeHit("Baseline1", "gachafeed"), CodeHit("NewCase12", "gachafeed")],
            "other:test": [CodeHit("NewCase12", "other", expired=True)]}, DISCORD_WEBHOOK_NEWS_NTE=HOOK)
        ctx.games, ctx.code_games = [], [game]
        asyncio.run(codeposter.run(ctx))
        rec = ctx.state.code_records("nte")["NewCase12"]
        assert ctx.state.is_bootstrapped("codes", "nte") and not ctx.webhook.sent
        assert rec["status"] == "seeded" and rec["expiry_disputed"] is True
        assert ctx.state.save()
        ctx.state = State.load(path)
        ctx.code_sources.table["other:test"] = None
        ctx.now += 60
        asyncio.run(codeposter.run(ctx))
        assert ctx.state.code_records("nte")["NewCase12"]["status"] == "seeded" and not ctx.webhook.sent


def test_legacy_deferred_seed_conflict_is_silently_migrated():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit
    game = replace(GAMES["endfield"], codes={**GAMES["endfield"].codes, "ready": True,
                                             "sources": ["ogc-case:endfield"]})
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=1_800_000_000,
                       codes_table={"ogc-case:endfield": [CodeHit("OldCode12", "ogc")]},
                       DISCORD_WEBHOOK_NEWS_ENDFIELD=HOOK)
        ctx.games, ctx.code_games = [], [game]
        ctx.state.code_records("endfield")["OldCode12"] = {
            "status": "pending", "durable": True, "seed_expiry_conflict": True,
            "expiry_conflict_specs": ["gachafeed:endfield"]}
        asyncio.run(codeposter.run(ctx))
        rec = ctx.state.code_records("endfield")["OldCode12"]
        assert ctx.state.is_bootstrapped("codes", "endfield") and not ctx.webhook.sent
        assert rec["status"] == "seeded" and rec["expiry_disputed"] is True
        assert "seed_expiry_conflict" not in rec and "expiry_conflict_specs" not in rec


def test_endfield_historical_official_expiry_settles_seed_without_posting():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit
    from gamexpress.sources import endfield_codes

    published = ts("2026-10-07T01:00:00")
    deadline = ts("2026-11-25T15:59:59")
    title = "Steam Wishlist Milestone Reached: 300,000 and Counting!"
    content = ('<p><strong>▼// Redemption Code</strong></p><p>ENDFIELDSTEAM</p>'
               '<p><strong>▼// Redemption Time</strong></p>'
               '<p>Asia Server: Oct. 6, 2026 at 19:30 – Nov. 25, 2026 at 23:59 (UTC+8)</p>'
               '<p>Americas / Europe Server: Oct. 6, 2026 at 06:30 – Nov. 25, 2026 at 10:59 (UTC-5)</p>')

    class Fetcher:
        def __init__(self):
            self.calls = []
            self.content = content
            self.detail_id = "3838"
            self.listed = True
            self.list_time = published

        async def get_json(self, url, **kw):
            self.calls.append(url)
            if url == endfield.BASE:
                rows = ([{"cid": "3838", "title": title, "displayTime": self.list_time}]
                        if self.listed else [])
                return {"code": 0, "data": {"current": 1, "pageSize": 20,
                                            "total": len(rows), "list": rows}}
            assert url == endfield.BASE + "/3838"
            return {"code": 0, "data": {"cid": self.detail_id, "title": title,
                                        "displayTime": self.list_time, "data": self.content}}

    fetcher = Fetcher()
    # An old-but-still-active official article must never be re-announced.
    assert asyncio.run(endfield_codes.fetch_codes(fetcher, now=deadline - 3600)) == []
    assert fetcher.calls == [endfield.BASE, endfield.BASE, endfield.BASE + "/3838"]
    fetcher.calls.clear()
    hits = asyncio.run(endfield_codes.fetch_codes(fetcher, now=deadline + 60))
    assert len(hits) == 1 and hits[0].code == "ENDFIELDSTEAM"
    assert hits[0].expired and hits[0].expires_at == deadline and hits[0].source == "endfield_official"
    assert fetcher.calls == [endfield.BASE, endfield.BASE, endfield.BASE + "/3838"]

    game = replace(GAMES["endfield"], codes={**GAMES["endfield"].codes, "ready": True,
        "sources": ["ogc-case:endfield", "gachafeed:endfield", "endfield-news"]})
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=deadline + 60, codes_table={
            "ogc-case:endfield": [CodeHit("Baseline1", "ogc"), CodeHit("ENDFIELDSTEAM", "ogc")],
            "gachafeed:endfield": [CodeHit("ENDFIELDSTEAM", "gachafeed", expired=True)],
            "endfield-news": hits}, DISCORD_WEBHOOK_NEWS_ENDFIELD=HOOK)
        ctx.games, ctx.code_games = [], [game]
        asyncio.run(codeposter.run(ctx))
        rec = ctx.state.code_records("endfield")["ENDFIELDSTEAM"]
        assert ctx.state.is_bootstrapped("codes", "endfield") and not ctx.webhook.sent
        assert rec["status"] == "seeded" and rec["expiry_disputed"] is True
        assert "seed_expiry_conflict" not in rec
        asyncio.run(codeposter.run(ctx))
        assert not ctx.webhook.sent and ctx.state.code_records("endfield")["ENDFIELDSTEAM"]["status"] == "seeded"

    fetcher.detail_id = "9999"
    assert asyncio.run(endfield_codes.fetch_codes(fetcher, now=deadline + 60)) is None
    fetcher.detail_id = "3838"
    fetcher.content = content.replace("ENDFIELDSTEAM", "OTHEREXAMPLE")
    assert asyncio.run(endfield_codes.fetch_codes(fetcher, now=deadline + 60)) == []
    fetcher.content = content.replace("Redemption Time", "Reward Time")
    assert asyncio.run(endfield_codes.fetch_codes(fetcher, now=deadline + 60)) == []
    fetcher.listed = False
    fetcher.calls.clear()
    assert asyncio.run(endfield_codes.fetch_codes(fetcher, now=deadline + 60)) == []
    assert fetcher.calls == [endfield.BASE, endfield.BASE]
    fetcher.listed, fetcher.list_time = True, deadline + 120
    fetcher.calls.clear()
    assert asyncio.run(endfield_codes.fetch_codes(fetcher, now=deadline + 60)) == []
    assert fetcher.calls == [endfield.BASE, endfield.BASE]


def test_prydwen_nte_fresh_cards_are_tracker_evidence_and_conflicts_hold():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit
    from gamexpress.sources import codes, reddit

    now = ts("2026-11-20T00:00:00")
    card = ('<article class="code-card" data-code="BLACKBIRDHERE" data-code-group="general" '
            'data-expires-at="" data-manually-expired="false" data-state="active">'
            '<div><h3><code>BLACKBIRDHERE</code></h3></div></article>')
    page = ('<p class="section-note codes-edited">Updated <time datetime="2026-11-17">17 Nov 2026</time></p>'
            '<div id="active-code-list">' + card + '</div>')
    hits = codes.parse_prydwen_nte(page, now)
    assert len(hits) == 1 and hits[0].code == "BLACKBIRDHERE" and hits[0].source == "prydwen"
    assert not hits[0].expired and not hits[0].verified
    assert codes.parse_prydwen_nte(page, now + 5 * 86400) is None
    assert codes.parse_prydwen_nte(page, ts("2026-11-16T23:59:59")) is None
    for bad in (page.replace('data-state="active"', 'data-state="expired"'),
                page.replace('data-code-group="general"', 'data-code-group="asia"'),
                page.replace('data-manually-expired="false"', 'data-manually-expired="true"'),
                page.replace('data-expires-at=""', 'data-expires-at="unparseable"'),
                page.replace('data-code="BLACKBIRDHERE"', 'data-code="bad token"'),
                page.replace(card, card + card),
                page.replace('id="active-code-list"', 'id="wrong"'),
                page + '<div id="active-code-list"></div>',
                page.replace('2026-11-17', '2026-99-17')):
        assert codes.parse_prydwen_nte(bad, now) is None
    expired_page = page.replace('data-expires-at=""', 'data-expires-at="2026-11-19T01:00:00Z"')
    expired = codes.parse_prydwen_nte(expired_page, now)
    assert expired[0].expired and expired[0].expires_at == ts("2026-11-19T01:00:00")
    live_card = ('<article class="code-card" data-code="RVRomance" data-code-group="livestream" '
                 'data-expires-at="2026-11-23T15:59:00Z" data-manually-expired="false" data-state="active">'
                 '<div><h3><code>RVRomance</code></h3></div></article>')
    with_stream = codes.parse_prydwen_nte(page + '<div id="livestream-code-list">' + live_card + '</div>', now)
    assert [h.code for h in with_stream] == ["BLACKBIRDHERE", "RVRomance"]
    assert with_stream[1].expires_at == ts("2026-11-23T15:59:00") and not with_stream[1].expired
    assert reddit._CANDIDATE_TRACKER_CITATION.search("Source: Prydwen")
    grouped = codeposter.group_hits([hits[0], CodeHit("BLACKBIRDHERE", "gachafeed")], now, codes_only=True)
    assert grouped["BLACKBIRDHERE"]["families"] == {"unverified-trackers"}
    assert codeposter.gate(grouped['BLACKBIRDHERE'], guarded=True)[0]

    class Fetcher:
        async def get_text(self, url, **kw):
            assert url == codes.PRYDWEN_NTE and kw["allow_redirects"] is False
            return page
    with patch("gamexpress.sources.codes.time.time", return_value=now):
        fetched = asyncio.run(codes.CodeSources(Fetcher()).fetch("prydwen:nte"))
    assert len(fetched) == 1 and fetched[0].code == "BLACKBIRDHERE"
    game = replace(GAMES["nte"], codes={**GAMES["nte"].codes, "ready": True,
                                       "sources": ["gachafeed:nte", "prydwen:nte"]})
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=now, codes_table={
            "gachafeed:nte": [CodeHit("Baseline1", "gachafeed"),
                              CodeHit("BLACKBIRDHERE", "gachafeed", expired=True)],
            "prydwen:nte": fetched}, DISCORD_WEBHOOK_CODES_NTE=HOOK)
        ctx.games, ctx.code_games = [], [game]
        asyncio.run(codeposter.run(ctx))
        assert ctx.state.is_bootstrapped("codes", "nte") and not ctx.webhook.sent
        rec = ctx.state.code_records("nte")["BLACKBIRDHERE"]
        assert rec["status"] == "seeded" and rec["expiry_disputed"] is True


def test_guarded_tracker_baselines_fallback_and_delayed_source_snapshot():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit
    from gamexpress.state import State

    for key, preferred, fallback, fallback_name, account in (
        ("nte", "gachafeed:nte", "ogc-case:nte", "ogc", "NTE_GL"),
        ("endfield", "ogc-case:endfield", "gachafeed:endfield", "gachafeed", "AKEndfield"),
    ):
        game = replace(GAMES[key], codes={**GAMES[key].codes, "codes_only": True, "ready": True,
                                         "sources": [preferred, fallback, f"reddit-case:{key}", "x"]})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            table = {preferred: None, fallback: [CodeHit("Baseline123", fallback_name)]}
            ctx = make_ctx(path, now=1_800_000_000, codes_table=table,
                           **{f"DISCORD_WEBHOOK_NEWS_{key.upper()}": HOOK})
            ctx.games, ctx.code_games = [], [game]
            asyncio.run(codeposter.run(ctx))
            assert ctx.state.is_bootstrapped("codes", key) and not ctx.webhook.sent
            assert ctx.state.code_records(key)["Baseline123"]["status"] == "seeded"
            marker = codeposter.guarded_tracker_marker(key, preferred)
            assert marker not in ctx.state.data["bootstrapped"]
            assert any("using " + fallback in line for line in ctx.report)
            assert ctx.state.save()
            ctx.state = State.load(path)
            # An empty answer is not enough to establish a delayed tracker's history.
            table[preferred] = []
            asyncio.run(codeposter.run(ctx))
            assert marker not in ctx.state.data["bootstrapped"]
            pref_name = "gachafeed" if key == "nte" else "ogc"
            table[preferred] = [CodeHit("OldCode123", pref_name), CodeHit("Official123", pref_name)]
            table[f"reddit-case:{key}"] = [CodeHit("OldCode123", "reddit")]
            ctx.items = {key: [Item("x", key, "1", f"https://x.com/{account}/status/1", "",
                                    "New code: Official123", ctx.now)]}
            asyncio.run(codeposter.run(ctx))
            recs = ctx.state.code_records(key)
            assert recs["OldCode123"]["status"] == "seeded"  # not a fresh Reddit + tracker post
            assert recs["Official123"]["status"] == "posted"  # preserve explicit official intake
            assert len(ctx.webhook.sent) == 1 and marker in ctx.state.data["bootstrapped"]
            assert ctx.state.save()
            ctx.state = State.load(path)
            ctx.items = {}
            table[preferred].append(CodeHit("FreshCode123", pref_name))
            table[f"reddit-case:{key}"].append(CodeHit("FreshCode123", "reddit"))
            asyncio.run(codeposter.run(ctx))
            assert ctx.state.code_records(key)["FreshCode123"]["status"] == "posted"
            assert len(ctx.webhook.sent) == 2
            asyncio.run(codeposter.run(ctx))
            assert len(ctx.webhook.sent) == 2


def test_guarded_source_snapshot_peer_merge_keeps_seeded_history():
    from gamexpress import codeposter
    from gamexpress.state import State

    with tempfile.TemporaryDirectory() as tmp:
        primary = State(Path(tmp) / "primary.json")
        marker = codeposter.guarded_tracker_marker("nte", "gachafeed:nte")
        primary.data["bootstrapped"].update({"codes:nte": 100, marker: 100})
        primary.code_records("nte")["OldCode123"] = {"status": "seeded", "durable": True, "first_seen": 100}
        standby = State(Path(tmp) / "standby.json")
        standby.merge_peer(primary.data, durable_code_games={"nte"})
        assert standby.data["bootstrapped"][marker] == 100
        assert standby.code_records("nte")["OldCode123"]["status"] == "seeded"
        assert standby.save()
        reloaded = State.load(standby.path)
        assert reloaded.data["bootstrapped"][marker] == 100
        assert reloaded.code_records("nte")["OldCode123"]["durable"] is True


def test_guarded_one_parsed_empty_tracker_snapshot_seeds_without_active_codes():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit

    preferred, other = "gachafeed:nte", "ogc-case:nte"
    game = replace(GAMES["nte"], codes={**GAMES["nte"].codes, "ready": True,
                                       "sources": [preferred, other, "reddit-case:nte", "x"]})
    with tempfile.TemporaryDirectory() as tmp:
        table = {preferred: [], other: None}
        ctx = make_ctx(Path(tmp) / "state.json", codes_table=table, DISCORD_WEBHOOK_NEWS_NTE=HOOK)
        ctx.games, ctx.code_games = [], [game]
        asyncio.run(codeposter.run(ctx))
        assert ctx.state.is_bootstrapped("codes", "nte") and not ctx.webhook.sent
        table[other] = []
        asyncio.run(codeposter.run(ctx))
        assert ctx.state.is_bootstrapped("codes", "nte") and not ctx.webhook.sent
        assert any("silently seeded an empty code snapshot" in line for line in ctx.report)
        assert codeposter.guarded_tracker_marker("nte", preferred) in ctx.state.data["bootstrapped"]
        assert codeposter.guarded_tracker_marker("nte", other) not in ctx.state.data["bootstrapped"]  # delayed empty source is not history proof
        table[preferred] = [CodeHit("FreshCode123", "gachafeed")]
        table["reddit-case:nte"] = [CodeHit("FreshCode123", "reddit")]
        asyncio.run(codeposter.run(ctx))
        assert ctx.state.code_records("nte")["FreshCode123"]["status"] == "posted"
        assert len(ctx.webhook.sent) == 1


def test_endfield_prydwen_and_silverpalace_gachafeed_prydwen_code_pipeline():
    from test_smoke import HOOK, make_ctx

    from gamexpress import cards, codeposter
    from gamexpress.config import load_settings
    from gamexpress.sources import codes, reddit

    # Config & routing invariants for Endfield + Silver Palace guarded codes.
    assert "prydwen:endfield" in GAMES["endfield"].codes["sources"]
    assert GAMES["silverpalace"].subreddits == ["SilverPalaceOfficial"]
    assert cards.SOURCE_LABELS["prydwen"] == "Prydwen"
    assert cards.SOURCE_LABELS["silverpalace_official"] == "Silver Palace official news"
    for key in ("nte", "endfield", "silverpalace"):
        upper = key.upper()
        catch_all = load_settings({"DISCORD_WEBHOOK_CODES": HOOK, "DISCORD_WEBHOOK_URL": HOOK})
        assert catch_all.webhook_source("codes", key) == ("", None)
        news_fallback = load_settings({f"DISCORD_WEBHOOK_NEWS_{upper}": HOOK})
        assert news_fallback.webhook_source("codes", key) == (f"DISCORD_WEBHOOK_NEWS_{upper}", HOOK)
        dedicated = HOOK.replace("123456789012345678", "923456789012345678")
        both = load_settings({f"DISCORD_WEBHOOK_CODES_{upper}": dedicated, f"DISCORD_WEBHOOK_NEWS_{upper}": HOOK})
        assert both.webhook_source("codes", key) == (f"DISCORD_WEBHOOK_CODES_{upper}", dedicated)
        assert both.expected_webhook_names("codes", key) == (
            f"DISCORD_WEBHOOK_CODES_{upper} (or DISCORD_WEBHOOK_NEWS_{upper})"
        )

    # Observed live Prydwen Silver Palace DOM shape: empty #active-code-list + #program-code-list
    # with data-code-group="program" and structured .code-reward items.
    sp_now = ts("2026-12-10T05:00:00")
    sp_prydwen_html = (
        '<p class="codes-edited">Updated <time dateTime="2026-12-05">5 Dec 2026</time></p>'
        '<div class="banner-grid codes-grid" id="active-code-list"></div>'
        '<p class="program-expiration" data-program-expiration="" data-program-deadline="" hidden=""></p>'
        '<div class="codes-grid program-ledger" id="program-code-list">'
        '<article class="code-card" data-code="SILVERPALACE1214" data-code-group="program" '
        'data-expires-at="2026-12-21T15:59:00Z" data-manually-expired="false" data-state="active">'
        '<div class="code-card-heading"><h3><code>SILVERPALACE1214</code></h3></div>'
        '<p class="code-rewards">'
        '<span class="code-reward"><img src="https://cdn.prydwen.gg/x.webp" alt=""/>'
        '<span>Reactor Crystal <strong>× 1,600</strong></span></span>'
        '<span class="code-reward"><span>Twin Argent Strands <strong>×1</strong></span></span>'
        '</p></article></div>'
    )
    sp_prydwen_hits = codes.parse_prydwen(sp_prydwen_html, "silverpalace", sp_now)
    assert sp_prydwen_hits is not None and len(sp_prydwen_hits) == 1
    assert sp_prydwen_hits[0].code == "SILVERPALACE1214"
    assert sp_prydwen_hits[0].url == "https://www.prydwen.gg/silver-palace/codes"
    assert sp_prydwen_hits[0].expires_at == ts("2026-12-21T15:59:00")
    assert not sp_prydwen_hits[0].expired
    assert sp_prydwen_hits[0].rewards == ["Reactor Crystal ×1,600", "Twin Argent Strands ×1"]

    # Program-level shared deadline fallback + fail-closed malformed program deadline.
    prog_shared = sp_prydwen_html.replace(
        'data-program-deadline=""', 'data-program-deadline="2026-12-14T07:59:00Z"'
    ).replace('data-expires-at="2026-12-21T15:59:00Z"', 'data-expires-at=""')
    prog_hits = codes.parse_prydwen(prog_shared, "nte", sp_now)
    assert prog_hits is not None and prog_hits[0].expires_at == ts("2026-12-14T07:59:00")
    assert codes.parse_prydwen(
        prog_shared.replace("2026-12-14T07:59:00Z", "not-a-date"), "nte", sp_now
    ) is None

    # Observed live Prydwen Endfield DOM shape: stale (>7d) returns None; fresh returns active hits.
    ef_prydwen_html = (
        '<p class="codes-edited">Updated <time dateTime="2026-11-24">24 Nov 2026</time></p>'
        '<div class="banner-grid codes-grid" id="active-code-list">'
        '<article class="code-card" data-code="ENDFIELD4PC" data-code-group="general" '
        'data-expires-at="" data-manually-expired="false" data-state="active">'
        '<p class="code-rewards"><span class="code-reward"><span>T-Credits <strong>×13,000</strong></span></span></p>'
        '</article>'
        '<article class="code-card" data-code="AKEGACHAGAMING" data-code-group="general" '
        'data-expires-at="2027-12-31T15:59:00Z" data-manually-expired="false" data-state="active"></article>'
        '</div>'
    )
    assert codes.parse_prydwen(ef_prydwen_html, "endfield", sp_now) is None
    ef_fresh = codes.parse_prydwen(ef_prydwen_html, "endfield", ts("2026-11-26T00:00:00"))
    assert ef_fresh is not None and [h.code for h in ef_fresh] == ["ENDFIELD4PC", "AKEGACHAGAMING"]
    assert ef_fresh[0].url == "https://www.prydwen.gg/arknights-endfield/codes"
    assert ef_fresh[0].rewards == ["T-Credits ×13,000"] and ef_fresh[1].rewards is None

    # Observed live Gachafeed Silver Palace embedded JSON shape.
    sp_gachafeed_html = (
        '<section class="panel" data-codes="silverpalace">'
        '<script type="application/json">'
        '[{"game":"silverpalace","code":"SILVERPALACE1214","rewards":"Reactor Crystal ×1600",'
        '"expiresAt":"2026-12-21T15:59:00.000Z","firstSeenAt":"2026-12-05T13:38:43.000Z",'
        '"lastSeenAt":"2026-12-05T13:38:43.000Z","sources":["manual","x-fan"],"status":"active","reports":0}]'
        '</script></section>'
    )
    sp_gf_hits = codes.parse_gachafeed(sp_gachafeed_html, "silverpalace", sp_now)
    assert sp_gf_hits is not None and len(sp_gf_hits) == 1
    assert sp_gf_hits[0].code == "SILVERPALACE1214" and not sp_gf_hits[0].expired
    assert sp_gf_hits[0].expires_at == ts("2026-12-21T15:59:00")
    assert codes.parse_gachafeed(sp_gachafeed_html.replace('"silverpalace"', '"nte"', 1), "silverpalace", sp_now) is None

    # CodeSources.fetch wiring for prydwen:endfield, prydwen:silverpalace, and gachafeed:silverpalace.
    pages = {
        codes.PRYDWEN_URLS["endfield"]: ef_prydwen_html,
        codes.PRYDWEN_URLS["silverpalace"]: sp_prydwen_html,
        codes.GACHAFEED.format("silverpalace"): sp_gachafeed_html,
    }

    class Fetcher:
        async def get_text(self, url, **kw):
            assert kw.get("allow_redirects") is False
            return pages[url]

    with patch("gamexpress.sources.codes.time.time", return_value=sp_now):
        src = codes.CodeSources(Fetcher())
        assert asyncio.run(src.fetch("prydwen:endfield")) is None
    # A later fresh publisher update resumes this configured route without changing policy.
    fresh_now = ts("2026-11-26T00:00:00")
    with patch("gamexpress.sources.codes.time.time", return_value=fresh_now):
        fresh_src = codes.CodeSources(Fetcher())
        fetched = asyncio.run(fresh_src.fetch("prydwen:endfield"))
        assert [h.code for h in fetched] == ["ENDFIELD4PC", "AKEGACHAGAMING"]
        assert fetched == ef_fresh
        assert codes.parse_prydwen(
            ef_prydwen_html.replace('data-state="active"', 'data-state="broken"'), "endfield", fresh_now
        ) is None
        empty_page = '<p class="codes-edited"><time datetime="2026-11-24">Updated</time></p><div id="active-code-list"></div>'
        assert codes.parse_prydwen(empty_page, "endfield", fresh_now) == []
    with patch("gamexpress.sources.codes.time.time", return_value=sp_now):
        sp_pr = asyncio.run(src.fetch("prydwen:silverpalace"))
        sp_gf = asyncio.run(src.fetch("gachafeed:silverpalace"))
        assert [h.code for h in sp_pr] == ["SILVERPALACE1214"]
        assert [h.code for h in sp_gf] == ["SILVERPALACE1214"]

    # Reddit SilverPalaceOfficial PC-only restriction rejects ENDFIELD4PC (only allowed on Endfield).
    rc = reddit.RedditClient(Fetcher(), load_settings({"INTAKE_READER": "off"}))

    async def fake_sub(name):
        assert name == "SilverPalaceOfficial"
        return [
            {"id": "1", "ts": sp_now - 60, "title": "PC only code", "text": "Code: ENDFIELD4PC (PC only)",
             "url": "https://www.reddit.com/r/SilverPalaceOfficial/comments/1/a/", "links": []},
            {"id": "2", "ts": sp_now - 60, "title": "Launch code", "text": "Redeem Code: LAUNCHDAY2026",
             "url": "https://www.reddit.com/r/SilverPalaceOfficial/comments/2/b/", "links": []},
        ]

    rc.subreddit = fake_sub
    with patch("gamexpress.sources.reddit.time.time", return_value=sp_now):
        red_hits = asyncio.run(rc.community_codes("SilverPalaceOfficial", preserve_case=True))
    assert [h.code for h in red_hits] == ["LAUNCHDAY2026"]

    # End-to-end Silver Palace silent seed -> tracker post -> Reddit source enrichment.
    with tempfile.TemporaryDirectory() as tmp:
        table = {
            "gachafeed:silverpalace": list(sp_gf),
            "prydwen:silverpalace": list(sp_pr),
            "reddit-case:SilverPalaceOfficial": [],
        }
        ctx = make_ctx(Path(tmp) / "state.json", now=sp_now, codes_table=table,
                       DISCORD_WEBHOOK_CODES_SILVERPALACE=HOOK)
        ctx.games, ctx.code_games = [], [GAMES["silverpalace"]]
        asyncio.run(codeposter.run(ctx))
        assert ctx.state.is_bootstrapped("codes", "silverpalace") and not ctx.webhook.sent
        assert ctx.state.code_records("silverpalace")["SILVERPALACE1214"]["status"] == "seeded"

        # Tracker family is descriptive; their active reports qualify without waiting.
        new_gf = replace(sp_gf[0], code="SILVERLAUNCH99")
        new_pr = replace(sp_pr[0], code="SILVERLAUNCH99")
        table["gachafeed:silverpalace"].append(new_gf)
        table["prydwen:silverpalace"].append(new_pr)
        asyncio.run(codeposter.run(ctx))
        assert len(ctx.webhook.sent) == 1
        assert ctx.state.code_records("silverpalace")["SILVERLAUNCH99"]["status"] == "posted"

        # Later Reddit enriches the existing card; a distinct Reddit-only code stays pending.
        table["reddit-case:SilverPalaceOfficial"] = red_hits + [
            replace(red_hits[0], code="SILVERLAUNCH99")
        ]
        asyncio.run(codeposter.run(ctx))
        assert [x["method"] for x in ctx.webhook.sent] == ["POST", "PATCH"]
        assert ctx.state.code_records("silverpalace")["LAUNCHDAY2026"]["status"] == "pending"
        sent_payload = ctx.webhook.sent[1]["payload"]
        sent_json = json.dumps(sent_payload, ensure_ascii=False)
        assert "SILVERLAUNCH99" in sent_json
        assert "Gachafeed, Prydwen, Reddit" in sent_json
        assert not cards.validate_payload(sent_payload)

        # Relaxed expiry + official Silver Palace item intake: conflicting tracker expiry renders TBA
        # when an official Silver Palace post confirms the code.
        table["gachafeed:silverpalace"].append(replace(sp_gf[0], code="SILVEROFFICIAL1", expired=True))
        table["prydwen:silverpalace"].append(replace(sp_pr[0], code="SILVEROFFICIAL1"))
        ctx.items = {
            "silverpalace": [
                replace(
                    item("silverpalace", "Launch Gift", "Redeem Code: SILVEROFFICIAL1", published="2026-12-10T04:00:00"),
                    source="silverpalace",
                )
            ]
        }
        asyncio.run(codeposter.run(ctx))
        assert [x["method"] for x in ctx.webhook.sent] == ["POST", "PATCH", "POST"]
        second_json = json.dumps(ctx.webhook.sent[2]["payload"], ensure_ascii=False)
        assert "SILVEROFFICIAL1" in second_json and "Expiry: TBA" in second_json
        assert "Silver Palace official news" in second_json


def test_guarded_disagreement_rewrites_prior_deadline_to_tba_without_reposting():
    from test_smoke import HOOK, make_ctx

    from gamexpress import codeposter
    from gamexpress.models import CodeHit
    from gamexpress.state import State

    game = replace(GAMES["endfield"], codes={**GAMES["endfield"].codes, "ready": True,
                   "sources": ["ogc-case:endfield", "official:test"]})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, now=1_800_000_000, DISCORD_WEBHOOK_NEWS_ENDFIELD=HOOK,
                       codes_table={"ogc-case:endfield": [CodeHit("Baseline1", "ogc")], "official:test": []})
        ctx.games, ctx.code_games = [], [game]
        asyncio.run(codeposter.run(ctx))
        deadline = ctx.now + 3600
        ctx.code_sources.table["official:test"] = [CodeHit("NewCode123", "endfield_official", verified=True,
                                                            expires_at=deadline)]
        asyncio.run(codeposter.run(ctx))
        assert len(ctx.webhook.sent) == 1 and f"<t:{deadline}:f>" in json.dumps(ctx.webhook.sent[0]["payload"])
        ctx.code_sources.table["ogc-case:endfield"].append(CodeHit("NewCode123", "ogc", expired=True))
        asyncio.run(codeposter.run(ctx))
        assert len(ctx.webhook.sent) == 2 and ctx.webhook.sent[-1]["method"] == "PATCH"
        assert "Expiry: TBA" in json.dumps(ctx.webhook.sent[-1]["payload"])
        assert ctx.state.code_records("endfield")["NewCode123"]["expiry_disputed"] is True
        assert ctx.state.save()
        ctx.state = State.load(path)
        ctx.code_sources.table["ogc-case:endfield"] = None
        ctx.now += 4000
        asyncio.run(codeposter.run(ctx))
        assert len(ctx.webhook.sent) == 2
        assert ctx.state.code_records("endfield")["NewCode123"]["status"] == "posted"


def test_new_game_update_without_program_is_not_mislabeled_as_stream():
    for key, version in (("nte", "1.5"), ("endfield", "name:Meeting You in the World o'Shrooms")):
        game = GAMES[key]
        notice = {"version": version, "maint_start_ts": 1794348000}
        assert cards.program_title(game, notice).endswith(" Update")
        assert "Special Program" not in cards.program_title(game, notice)
        assert "Special Program" in cards.program_title(game, {**notice, "program_ts": 1794000000})
        assert cards.program_title(game, {"version": version, "preinstall_available": True}).endswith(" Update")
    assert "Special Program" in cards.program_title(GAMES["genshin"],
                                                     {"version": "7.1", "maint_start_ts": 1794348000})


def test_reviewed_endfield_link_works_in_first_batch_and_rejects_collisions():
    from gamexpress.config import load_overrides

    g = GAMES["endfield"]
    ver = "program:1795260600"
    name = "Meeting You in the World o'Shrooms"
    program = item("endfield", "", "Arknights: Endfield New Version & 2.0 Reveal Special Program "
                   "will air on Nov. 21 at 19:30 (UTC+8).", published="2026-11-16T03:00:04")
    program.url = "https://x.com/AKEndfield/status/2122162758519025850"
    notice = item("endfield", f"[{name}] Version Pre-Download & Update Notice",
                  f"Pre-download for the [{name}] version is now available. "
                  "Maintenance Time: Nov. 25, 2026 at 06:00 – Nov. 25, 2026 at 12:00 (UTC+8).",
                  source="endfield", published="2026-11-23T00:00:00")
    notice.url = "https://endfield.gryphline.com/en-us/news/3835"
    opts = load_overrides()["endfield"]

    def group(p=program, n=notice, records=None, maint=None):
        extracts = [schedule.extract(g, p), schedule.extract(g, n)]
        assert all(extracts)
        schedule.assign_endfield_identities(g, extracts, records or {}, opts, maint)
        return extracts

    extracts = group()
    assert [e.version for e in extracts] == [ver, ver]
    assert all(e.fields.get("endfield_bound_name") == name for e in extracts)
    data = schedule.merge(g, ver, extracts, {}, {}, {}, ts("2026-11-23T01:00:00"), [])
    assert "Version 1.7 Special Program" in cards.program_title(g, data)
    assert data["maint_start_ts"] == ts("2026-11-24T22:00:00")
    assert data["program_ts"] == 1795260600
    for p, n in ((replace(program, url=program.url + "0"), notice),
                 (replace(program, official=False), notice),
                 (program, replace(notice, url=notice.url + "0")),
                 (program, replace(notice, official=False))):
        es = group(p, n)
        assert not any(e.fields.get("endfield_bound_name") for e in es)
    for records, maint in (({ver: {}}, None), ({"name:" + name: {"status": "posted"}}, None),
                           ({}, {"name:" + name: {"maintenance": {"status": "posted"}}})):
        es = group(records=records, maint=maint)
        assert not any(e.fields.get("endfield_bound_name") for e in es)


def test_new_game_maintenance_alone_does_not_open_schedule_card():
    from test_smoke import FanOutWebhook, make_ctx

    cases = (("nte", "1.5", "Version 1.5 [Once Upon a Glitched Call] Patch Notes",
              "NTE will undergo maintenance on Nov 11, 06:00 – 11:00 (UTC+8). "
              "Once it's done, the all-new Version 1.5 goes live.\n"
              "[Maintenance & Compensation]\nMaintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8)", "nte"),
             ("endfield", "name:Meeting You in the World o'Shrooms",
              "[Meeting You in the World o'Shrooms] Version Pre-Download & Update Notice",
              "Pre-download for the [Meeting You in the World o'Shrooms] version is now available. "
              "We plan to begin maintenance on Nov. 25, 2026 at 06:00 (UTC+8). "
              "Asia Server: Nov. 25, 2026 at 06:00 – Nov. 25, 2026 at 12:00 (UTC+8).", "endfield"))
    with tempfile.TemporaryDirectory() as tmp:
        for key, ver, title, body, source in cases:
            ctx = make_ctx(Path(tmp) / (key + ".json"), now=ts("2026-11-10T00:00:00"))
            ctx.webhook = FanOutWebhook()
            extract = schedule.extract(GAMES[key], item(key, title, body, source=source))
            assert extract and extract.kind == "maintenance"
            records = {}
            asyncio.run(schedule._handle_version(ctx, GAMES[key], ver, [extract], records, {}, {}, True))
            assert ctx.webhook.calls == [] and records[ver]["status"] == "tracked"



def test_nte_midversion_postponement_and_reschedule_do_not_replace_launch():
    # These are safety regressions, not standalone-event delivery coverage.
    g = GAMES["nte"]
    launch_start = ts("2026-11-10T22:00:00")
    day = ts("2026-11-30T00:00:00")
    previous = {"1.5": {"data": {"maint_start_ts": launch_start},
                        "prov": {"maint_start_ts": [schedule.PRIORITY["nte"], day - 21 * 86400]}}}
    texts = (
        "Server maintenance on December 2, 2026, 06:00 – 11:00 (UTC+8) is postponed until further notice.",
        "Server maintenance will take place on December 3, 2026, 06:00 – 11:00 (UTC+8).",
    )
    for text in texts:
        post = item("nte", "Server Maintenance Notice: December 2, 2026 (UTC+8)",
                    text + " Eligibility: Appraisers who created a character before Version 1.5 ends.",
                    source="nte")
        post = replace(post, published_ts=0, reference_ts=day,
                       url="https://nte.perfectworld.com/en/article/news/gamebroad/20261130/265298.html")
        plans = maintenance.resolve_version_plans(g, previous, [post], {"live": "1.5"}, {}, day + 3600)
        assert plans["1.5"]["maint_start_ts"] == launch_start
        assert not plans["1.5"].get("postponed")
        assert not any(k.startswith("nte-maint:") for k in plans)



def _standalone_nte_notice(*, url_id="265298", start_day=2, clock="06:00", published_day=30, text_extra=""):
    return Item("nte", "nte", url_id,
                f"https://nte.perfectworld.com/en/article/news/gamebroad/20261130/{url_id}.html",
                "Server Maintenance Notice: December 2",
                f"NTE will undergo maintenance on December {start_day}, from {clock} to 11:00 (UTC+8).\n"
                f"[Maintenance & Compensation]\n● Duration: December {start_day}, 2026, {clock} – 11:00 (UTC+8)\n"
                "● Compensation: Annulith x300\n" + text_extra,
                0, reference_ts=ts(f"2026-11-{published_day:02d}T00:00:00"))


def test_nte_standalone_event_real_planner_delivery_replay_and_source_outage():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    start = ts("2026-12-01T22:00:00")
    notice = _standalone_nte_notice()
    duplicate = replace(notice, id="265321", url="https://nte.perfectworld.com/en/article/news/gamenews/20261201/265321.html",
                        reference_ts=ts("2026-12-01T00:00:00"))
    opts = {"ONLY": "maintenance", "MAINTENANCE_ENABLED": "1", "MAINTENANCE_GAMES": "nte",
            "DISCORD_WEBHOOK_MAINTENANCE_NTE": HOOK}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def step(now, posts, sends=(), *, evidence=(), edit_results=()):
            ctx = make_ctx(path, items={"nte": posts}, now=now, **opts)
            ctx.games = [GAMES["nte"]]
            ctx.versions["nte"] = {"live": "1.5"}
            ctx.nte_completion_items = list(evidence)
            ctx.webhook = ScriptedWebhook(list(edit_results), list(sends))
            asyncio.run(maintenance.run(ctx))
            assert not ctx.errors
            ctx.state.save()
            return ctx
        ctx = step(ts("2026-11-29T00:00:00"), [])
        assert not ctx.webhook.sends
        ctx = step(ts("2026-12-01T03:00:00"), [duplicate, notice])
        event = ctx.state.maintenance_record("nte")["nte_events"]["2026-12-02"]
        assert len(event["urls"]) == 2 and not event.get("hold")
        assert not ctx.webhook.sends
        ctx = step(start + 60, [], [SendResult(True, 200, message_id="321")])
        assert len(ctx.webhook.sends) == 1
        card = json.dumps(ctx.webhook.sends[0])
        assert "Maintenance Started" in card and "[NTE] Maintenance Started" in card
        assert "Servers Live" not in card and "1.5" not in card
        assert "Scheduled end; actual reopening may be earlier or later" not in card
        assert f"<t:{start + 18000}:t>" in card
        assert ctx.state.maintenance_record("nte")["nte_events"]["2026-12-02"]["status"] == "posted"
        ctx = step(start + 120, [notice, duplicate])
        assert not ctx.webhook.sends and not ctx.webhook.edits
        # The window closes with no completion evidence: nothing is posted. The
        # Maintenance Started card already carries the scheduled end time, and a
        # Scheduled Maintenance End filler card would only duplicate it
        # (operator-directed removal); a reopening claim is never fabricated.
        assert not step(start + 5 * 3600 + 60, [notice, duplicate]).webhook.sends
        assert not step(start + 6 * 3600, [notice, duplicate]).webhook.sends  # no replay or backfill
        event = ctx.state.maintenance_record("nte")["nte_events"]["2026-12-02"]
        assert not event.get("live_status")
        # Official completion evidence posts Servers Live as its own message.
        completion = _nte_completion(text=(
            "Server Maintenance Complete: Dec 2, 2026\n"
            "Maintenance is complete and the servers are back online."), published=start + 5 * 3600 + 1200)
        ctx = step(completion.published_ts + 10, [], [SendResult(True, 200, message_id="live")],
                   evidence=[completion])
        assert not ctx.webhook.edits and len(ctx.webhook.sends) == 1
        promoted = json.dumps(ctx.webhook.sends[0])
        assert "Servers Live" in promoted and "exact reopening time is not established" in promoted
        assert "[NTE] Servers Live" in promoted
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        event = ctx.state.maintenance_record("nte")["nte_events"]["2026-12-02"]
        assert event["live_status"] == "posted" and event["live_message_id"] == "live"


def test_nte_standalone_conflict_postponement_and_date_move_hold():
    from gamexpress import nte_maintenance

    now = ts("2026-12-01T10:00:00")
    original = _standalone_nte_notice()
    moved = _standalone_nte_notice(start_day=3)
    record = {}
    assert nte_maintenance.observe(record, [original], now)
    assert nte_maintenance.observe(record, [moved], now)
    assert set(record["nte_events"]) == {"2026-12-02"}
    assert record["nte_events"]["2026-12-02"]["hold"]
    nte_maintenance.observe(record, [], now + 3600)
    assert record["nte_events"]["2026-12-02"]["hold"]  # loss is not a resolution
    record = {}
    nte_maintenance.observe(record, [original, _standalone_nte_notice(url_id="777", start_day=3)], now)
    assert len(record["nte_events"]) == 2 and all(e.get("hold") for e in record["nte_events"].values())
    cancelled = replace(original, title="Server Maintenance Notice: Postponed",
                        text="Server maintenance is postponed until further notice.", id="888",
                        url="https://nte.perfectworld.com/en/article/news/gamebroad/20261130/888.html")
    record = {}
    nte_maintenance.observe(record, [cancelled], now)
    nte_maintenance.observe(record, [original], now + 3600)
    assert record["nte_events"]["2026-12-02"]["hold"]  # cancellation survives source loss
    record = {}
    nte_maintenance.observe(record, [original, _standalone_nte_notice(url_id="777", clock="07:00")], now)
    assert record["nte_events"]["2026-12-02"]["hold"]
    for invalid in (replace(original, official=False), replace(original, source="reddit"),
                    replace(original, url="https://nte.perfectworld.com.evil.test/en/article/news/gamebroad/20261130/1.html")):
        record = {}
        nte_maintenance.observe(record, [invalid], now)
        assert not record["nte_events"]


def test_nte_standalone_ambiguous_peer_merge_and_expiry():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult
    from gamexpress.state import State

    notice = _standalone_nte_notice()
    start = ts("2026-12-01T22:00:00")
    opts = {"ONLY": "maintenance", "MAINTENANCE_ENABLED": "1", "MAINTENANCE_GAMES": "nte",
            "DISCORD_WEBHOOK_MAINTENANCE_NTE": HOOK}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def ctx_at(now, sends):
            ctx = make_ctx(path, items={"nte": [notice]}, now=now, **opts)
            ctx.games = [GAMES["nte"]]
            ctx.webhook = ScriptedWebhook([], list(sends))
            return ctx
        ctx = ctx_at(start - 3600, [])
        asyncio.run(maintenance.run(ctx))
        ctx.state.save()
        ctx = ctx_at(start + 60, [SendResult(False, 0, ambiguous=True)])
        asyncio.run(maintenance.run(ctx))
        assert len(ctx.webhook.sends) == 1
        ctx.state.save()
        ctx = ctx_at(start + 120, [SendResult(True, 200, message_id="should-not-send")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends
        event = ctx.state.maintenance_record("nte")["nte_events"]["2026-12-02"]
        assert event["status"] == "ambiguous"
        standby = State.load(Path(tmp) / "standby.json")
        assert standby.merge_peer(ctx.state.data, include_maintenance=True) > 0
        assert standby.maintenance_record("nte")["nte_events"]["2026-12-02"]["status"] == "ambiguous"
        standby.prune_maintenance(keep_versions=1)
        assert "2026-12-02" in standby.maintenance_record("nte")["nte_events"]
        other_path = Path(tmp) / "late.json"
        late = make_ctx(other_path, items={"nte": [notice]}, now=start + 13 * 3600, **opts)
        late.games = [GAMES["nte"]]
        late.state.maintenance_record("nte")["seeded_at"] = start - 3600
        late.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="late")])
        asyncio.run(maintenance.run(late))
        assert not late.webhook.sends



def test_nte_standalone_numeric_launch_collision_and_conflict_never_double_send():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    start = ts("2026-12-01T22:00:00")
    notice = _standalone_nte_notice()
    launch = replace(notice, title="Version 1.6 Patch Notes", id="123",
                     url="https://nte.perfectworld.com/en/article/news/gamenews/20261130/123.html")
    opts = {"ONLY": "maintenance", "MAINTENANCE_ENABLED": "1", "MAINTENANCE_GAMES": "nte",
            "DISCORD_WEBHOOK_MAINTENANCE_NTE": HOOK}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, items={"nte": [notice, launch]}, now=start + 60, **opts)
        ctx.games = [GAMES["nte"]]
        ctx.state.maintenance_record("nte")["seeded_at"] = start - 3600
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="launch")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        assert "[NTE - 1.6] Phase 1: Maintenance Started" in json.dumps(ctx.webhook.sends[0])
        assert ctx.state.maintenance_record("nte")["nte_events"]["2026-12-02"]["status"] == "versioned"
        ctx.state.save()
        replay = make_ctx(path, items={"nte": [notice, launch]}, now=start + 120, **opts)
        replay.games = [GAMES["nte"]]
        replay.webhook = ScriptedWebhook([], [])
        asyncio.run(maintenance.run(replay))
        assert not replay.webhook.sends and not replay.errors
        conflicted = make_ctx(Path(tmp) / "conflict.json", items={"nte": [notice, launch,
                              _standalone_nte_notice(url_id="222", clock="07:00")]}, now=start + 60, **opts)
        conflicted.games = [GAMES["nte"]]
        conflicted.state.maintenance_record("nte")["seeded_at"] = start - 3600
        conflicted.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="should-not-send")])
        asyncio.run(maintenance.run(conflicted))
        assert not conflicted.webhook.sends and not conflicted.errors
        assert conflicted.state.maintenance_record("nte")["nte_events"]["2026-12-02"]["hold"]
        # A numbered launch at a different hour on the same day is a conflict,
        # not proof that two independent maintenance windows should be sent.
        shifted_launch = replace(launch, text=launch.text.replace("06:00", "07:00"),
                                 reference_ts=launch.reference_ts + 86400)
        conflict2 = make_ctx(Path(tmp) / "conflict2.json", items={"nte": [notice, shifted_launch]},
                             now=start + 3700, **opts)
        conflict2.games = [GAMES["nte"]]
        conflict2.state.maintenance_record("nte")["seeded_at"] = start - 3600
        conflict2.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="should-not-send")])
        asyncio.run(maintenance.run(conflict2))
        assert not conflict2.webhook.sends and not conflict2.errors
        assert conflict2.state.maintenance_record("nte")["nte_events"]["2026-12-02"]["hold"]


def test_nte_standalone_peer_conflict_and_interrupted_intent_are_held():
    from gamexpress.state import State

    start = ts("2026-12-01T22:00:00")
    with tempfile.TemporaryDirectory() as tmp:
        primary = State.load(Path(tmp) / "primary.json")
        mine = primary.maintenance_record("nte")
        mine["nte_events"] = {"2026-12-02": {"start_ts": start, "end_ts": start + 18000, "urls": []}}
        peer = {"maintenance": {"nte": {"nte_events": {"2026-12-02": {
            "start_ts": start + 3600, "end_ts": start + 18000, "urls": [], "status": "posting"}}}}}
        assert primary.merge_peer(peer, include_maintenance=True) > 0
        event = mine["nte_events"]["2026-12-02"]
        assert event["hold"] and event["status"] == "ambiguous"
        assert primary.merge_peer(peer, include_maintenance=True) == 0



def test_nte_standalone_runner_cancellation_outage_and_interrupted_post():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    start = ts("2026-12-01T22:00:00")
    notice = _standalone_nte_notice()
    cancelled = replace(notice, title="Server Maintenance Notice: Postponed",
                        text="Server maintenance is postponed until further notice.", id="888",
                        url="https://nte.perfectworld.com/en/article/news/gamebroad/20261130/888.html")
    opts = {"ONLY": "maintenance", "MAINTENANCE_ENABLED": "1", "MAINTENANCE_GAMES": "nte",
            "DISCORD_WEBHOOK_MAINTENANCE_NTE": HOOK}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def step(now, posts, *, result=()):
            ctx = make_ctx(path, items={"nte": posts}, now=now, **opts)
            ctx.games = [GAMES["nte"]]
            ctx.webhook = ScriptedWebhook([], list(result))
            asyncio.run(maintenance.run(ctx))
            assert not ctx.errors
            ctx.state.save()
            return ctx
        step(start - 7200, [notice])
        held = step(start - 3600, [notice, cancelled])
        assert held.state.maintenance_record("nte")["nte_events"]["2026-12-02"]["hold"]
        outage = step(start + 60, [], result=[SendResult(True, 200, message_id="not-allowed")])
        assert not outage.webhook.sends
        # If a process dies after persisting an intent, the next run cannot retry.
        path2 = Path(tmp) / "interrupted.json"
        ctx = make_ctx(path2, items={"nte": [notice]}, now=start - 3600, **opts)
        ctx.games = [GAMES["nte"]]
        asyncio.run(maintenance.run(ctx))
        ctx.state.maintenance_record("nte")["nte_events"]["2026-12-02"]["status"] = "posting"
        ctx.state.save()
        ctx = make_ctx(path2, items={"nte": [notice]}, now=start + 60, **opts)
        ctx.games = [GAMES["nte"]]
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="not-allowed")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends
        assert ctx.state.maintenance_record("nte")["nte_events"]["2026-12-02"]["status"] == "ambiguous"



def test_nte_historical_maintenance_am_range_is_not_a_version_launch():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress import nte_maintenance
    from gamexpress.discord import SendResult

    start = ts("2026-05-12T22:00:00")
    post = Item("nte", "nte", "262144",
                "https://nte.perfectworld.com/en/article/news/gamebroad/20260512/262144.html",
                "Server Maintenance: 2026-05-13",
                "NTE will undergo maintenance on May 13, 2026, from 06:00 to 11:00 AM (UTC+8).\n"
                "Maintenance Window & Compensation\n● Duration: May 13, 2026, 06:00 – 11:00 AM (UTC+8).",
                0, reference_ts=ts("2026-05-12T00:00:00"))
    extracted = schedule.extract_maintenance(post)
    assert extracted["maint_start_ts"] == start and extracted["maint_end_ts"] == start + 18000
    state = {}
    nte_maintenance.observe(state, [post], start - 3600)
    assert state["nte_events"]["2026-05-13"]["start_ts"] == start
    opts = {"ONLY": "maintenance", "MAINTENANCE_ENABLED": "1", "MAINTENANCE_GAMES": "nte",
            "DISCORD_WEBHOOK_MAINTENANCE_NTE": HOOK}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, items={"nte": [post]}, now=start + 60, **opts)
        ctx.games = [GAMES["nte"]]
        ctx.state.maintenance_record("nte")["seeded_at"] = start - 3600
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="history")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        assert "[NTE] Maintenance Started" in json.dumps(ctx.webhook.sends[0])
        assert not ctx.state.maintenance_record("nte")["versions"]




def _nte_completion(*, text=None, url_id="2069582914850005346", published=None):
    return Item("x", "nte", url_id, f"https://x.com/NTE_GL/status/{url_id}", "",
                text or "12/2 Maintenance Completed\nHey Appraiser, Maintenance is now complete and the servers are back online.",
                published or ts("2026-12-02T03:01:00"))


def test_nte_verified_completion_identity_and_regional_denial_safety():
    from gamexpress import nte_maintenance

    now = ts("2026-12-02T04:00:00")
    item = _nte_completion()
    assert nte_maintenance.completion_identity(item, now) == ("2026-12-02", item.published_ts, "complete")
    sept = _nte_completion(text="Server Maintenance Complete: Sept 9, 2026 🎉\n"
                           "Maintenance is complete and the servers are back online.",
                           published=ts("2026-09-09T00:29:00"))
    assert nte_maintenance.completion_identity(sept, now)[0] == "2026-09-09"
    assert nte_maintenance.completion_identity(replace(item, official=False), now) is None
    assert nte_maintenance.completion_identity(replace(item, url="https://x.com/other/status/" + item.id), now) is None
    assert nte_maintenance.completion_identity(replace(item, published_ts=now + 1), now) is None
    assert nte_maintenance.completion_identity(replace(item, text="Asia & SEA " + item.text), now) is None
    assert nte_maintenance.completion_identity(replace(item, text="Maintenance is complete and servers are back online."), now) is None
    assert nte_maintenance.completion_identity(replace(item, text=item.text + " The servers are not online."), now)[2] == "hold"
    assert nte_maintenance.completion_identity(replace(item, text=item.text.replace("are back", "will be back")), now) is None


def test_nte_completion_support_advice_is_not_a_reopening_condition():
    from gamexpress import nte_maintenance

    post = _nte_completion(url_id="2127924566454661130", published=ts("2026-12-02T00:35:00"), text=(
        "Server Maintenance Complete: Dec 2, 2026 🎉\nHey Appraiser,\n"
        "Maintenance is complete and the servers are back online. You're all clear to log back in.\n"
        "Meet the new S-class character Exe! Log in now to dive into new events and claim your rewards. "
        "There's even more waiting for you to discover, so jump in and explore!\n"
        "Thanks for your patience and support! If you run into any issues logging in or playing, "
        "please contact us through the in-game Support Center. Have fun out there!"))
    now = ts("2026-12-02T01:00:00")
    assert nte_maintenance.completion_identity(post, now) == ("2026-12-02", post.published_ts, "complete")
    conditional = post.text.replace("the servers are back online", "if the servers are back online")
    assert nte_maintenance.completion_identity(replace(post, text=conditional), now) is None
    assert nte_maintenance.completion_identity(replace(post, text=post.text + " The servers are not online."), now)[2] == "hold"
    regional = post.text.replace("the servers are back online", "the Asia servers are back online")
    assert nte_maintenance.completion_identity(replace(post, text=regional), now) is None


def test_nte_standalone_completion_delivery_correction_and_peer_safety():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult
    from gamexpress.state import State

    start = ts("2026-12-01T22:00:00")
    completion = _nte_completion(text=(
        "Server Maintenance Complete: Dec 2, 2026\n"
        "Maintenance is complete and the servers are back online. "
        "If you run into any issues logging in or playing, please contact support."))
    opts = {"ONLY": "maintenance", "MAINTENANCE_ENABLED": "1", "MAINTENANCE_GAMES": "nte",
            "DISCORD_WEBHOOK_MAINTENANCE_NTE": HOOK, "PING_SERVERS_LIVE": "1296268365593186426"}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def step(now, posts=(), evidence=(), sends=()):
            ctx = make_ctx(path, items={"nte": list(posts)}, now=now, **opts)
            ctx.games = [GAMES["nte"]]
            ctx.versions["nte"] = {"live": "1.5"}
            ctx.nte_completion_items = list(evidence)
            ctx.webhook = ScriptedWebhook([], list(sends))
            asyncio.run(maintenance.run(ctx))
            assert not ctx.errors
            ctx.state.save()
            return ctx
        step(start - 86400)
        step(start - 3600, [_standalone_nte_notice()])
        step(start + 1, sends=[SendResult(True, 200, message_id="123")])
        ctx = step(completion.published_ts + 10, evidence=[completion],
                   sends=[SendResult(True, 200, message_id="456")])
        assert len(ctx.webhook.sends) == 1
        rendered = json.dumps(ctx.webhook.sends[0])
        assert "Servers Live" in rendered and "exact reopening time is not established" in rendered
        assert "@everyone" not in rendered
        assert "<@&1296268365593186426>" in rendered
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": [], "roles": ["1296268365593186426"]}
        event = ctx.state.maintenance_record("nte")["nte_events"]["2026-12-02"]
        assert event["live_status"] == "posted"
        assert not step(completion.published_ts + 100, evidence=[completion]).webhook.sends
        # A later correction is sticky and merged to the peer; no automatic repost or claim of retraction.
        denial = replace(completion, id="2069582914850005347",
                         url="https://x.com/NTE_GL/status/2069582914850005347",
                         text=completion.text + " Correction: the servers are not online.",
                         published_ts=completion.published_ts + 120)
        held = step(denial.published_ts + 1, evidence=[completion, denial])
        assert held.state.maintenance_record("nte")["nte_events"]["2026-12-02"]["completion_hold"]
        assert not held.webhook.sends and held.warnings
        peer = State.load(Path(tmp) / "peer.json")
        peer.merge_peer(held.state.data, include_maintenance=True)
        assert peer.maintenance_record("nte")["nte_events"]["2026-12-02"]["completion_hold"]
        assert peer.maintenance_record("nte")["nte_events"]["2026-12-02"]["live_status"] == "posted"
        # A pre-send intent received from the peer cannot be retried.
        interrupted = held.state.data
        src = interrupted["maintenance"]["nte"]["nte_events"]["2026-12-02"]
        src["live_status"] = "posting"
        other = State.load(Path(tmp) / "other.json")
        other.merge_peer(interrupted, include_maintenance=True)
        assert other.maintenance_record("nte")["nte_events"]["2026-12-02"]["live_status"] == "ambiguous"


def test_nte_completion_intake_checks_real_detail_author_and_id():
    from test_smoke import HOOK, make_ctx

    from gamexpress import runner
    from gamexpress.sources.twitter import XClient

    start = ts("2026-12-01T22:00:00")
    done = _nte_completion()
    class Fetcher:
        def __init__(self, author):
            self.author = author
        async def get_json(self, url, **kwargs):
            return {"tweet": {"id": done.id, "author": {"screen_name": self.author},
                              "text": done.text, "url": done.url, "created_timestamp": done.published_ts}}
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=done.published_ts + 1, ONLY="maintenance",
                       MAINTENANCE_GAMES="nte", DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK)
        ctx.games = [GAMES["nte"]]
        ctx.state.maintenance_record("nte")["nte_events"] = {
            "2026-12-02": {"start_ts": start, "end_ts": start + 18000, "status": "posted", "urls": []}}
        for author, expected in (("impostor", 0), ("NTE_GL", 1)):
            x = XClient(Fetcher(author), ctx.settings)
            x._timelines["nte_gl"] = [{"id": done.id, "text": done.text, "ts": done.published_ts}]
            ctx.x = x
            asyncio.run(runner.gather_nte_completion(ctx))
            assert len(ctx.nte_completion_items) == expected


def test_nte_old_cancellation_does_not_poison_later_unrelated_events():
    from gamexpress import nte_maintenance

    original = _standalone_nte_notice()
    cancelled = replace(original, id="888",
        title="Server Maintenance Notice: Postponed",
        text="Server maintenance is postponed until further notice.",
        url="https://nte.perfectworld.com/en/article/news/gamebroad/20261130/888.html")
    later = replace(original, id="999", title="Server Maintenance Notice: December 30",
        text="NTE will undergo maintenance on December 30, 2026, 06:00 – 11:00 (UTC+8).",
        url="https://nte.perfectworld.com/en/article/news/gamebroad/20261228/999.html",
        reference_ts=ts("2026-12-28T00:00:00"))
    record = {}
    nte_maintenance.observe(record, [cancelled], ts("2026-12-01T00:00:00"))
    # A late-arriving notice published before or on the cancellation remains held.
    nte_maintenance.observe(record, [original], ts("2026-12-01T01:00:00"))
    assert record["nte_events"]["2026-12-02"]["hold"]
    nte_maintenance.observe(record, [later], ts("2026-12-29T01:00:00"))
    assert not record["nte_events"]["2026-12-30"].get("hold")
    assert record["nte_events"]["2026-12-02"]["hold"]  # no silent clearing
    # A later notice very close to the cancellation might be an unlinked move.
    moved = replace(later, id="998", title="Server Maintenance Notice: December 3",
        text="NTE will undergo maintenance on December 3, 2026, 06:00 – 11:00 (UTC+8).",
        url="https://nte.perfectworld.com/en/article/news/gamebroad/20261201/998.html",
        reference_ts=ts("2026-12-01T00:00:00"))
    unlinked = {"nte_cancel_days": [ts("2026-11-30T00:00:00")]}
    nte_maintenance.observe(unlinked, [moved], ts("2026-12-01T02:00:00"))
    assert unlinked["nte_events"]["2026-12-03"]["hold"]
    # Duplicate listings of the same window cannot conceal the older notice.
    newer_alias = replace(original, id="111", reference_ts=ts("2026-12-01T00:00:00"),
        url="https://nte.perfectworld.com/en/article/news/gamenews/20261201/111.html")
    batch = {}
    nte_maintenance.observe(batch, [cancelled, original, newer_alias], ts("2026-12-01T02:00:00"))
    assert batch["nte_events"]["2026-12-02"]["hold"]
    assert batch["nte_events"]["2026-12-02"]["first_notice_day"] == ts("2026-11-30T00:00:00")
    from gamexpress.state import State
    with tempfile.TemporaryDirectory() as tmp:
        primary = State.load(Path(tmp) / "primary.json")
        standby = State.load(Path(tmp) / "standby.json")
        nte_maintenance.observe(primary.maintenance_record("nte"), [newer_alias], ts("2026-12-01T02:00:00"))
        nte_maintenance.observe(standby.maintenance_record("nte"), [cancelled, original], ts("2026-12-01T02:00:00"))
        primary.merge_peer(standby.data, include_maintenance=True)
        merged = primary.maintenance_record("nte")["nte_events"]["2026-12-02"]
        assert merged["first_notice_day"] == ts("2026-11-30T00:00:00") and merged["hold"]
        # Old persisted events lack a trusted minimum, so fail closed.
        legacy = {"nte_events": {"2026-12-02": {"start_ts": ts("2026-12-01T22:00:00"),
                   "end_ts": ts("2026-12-02T03:00:00"), "day": ts("2026-12-01T00:00:00"),
                   "urls": []}}, "nte_cancel_days": [ts("2026-11-30T00:00:00")]}
        nte_maintenance.observe(legacy, [], ts("2026-12-01T02:00:00"))
        assert legacy["nte_events"]["2026-12-02"]["hold"]


def test_nte_regional_or_corrected_completion_never_reopens_numbered_launch():
    game = GAMES["nte"]
    start = ts("2026-09-15T16:00:00")
    post = item("nte", "Version 1.3 Update Maintenance Notice",
                "Version 1.3 maintenance begins September 16, 2026 at 00:00 (UTC+8) "
                "and ends at 12:00 (UTC+8).", source="nte", published="2026-09-15T00:00:00")
    # Official Sept 16 region-only wording, with a version reference added to
    # verify it cannot bind to a numbered launch either.
    regional = item("nte", "", "Asia & SEA Server Maintenance Complete\n"
                    "Maintenance is complete and the servers are back online. Version 1.3.",
                    source="x", published="2026-09-16T02:44:00")
    assert schedule.extract(game, regional) is None
    plans = maintenance.resolve_version_plans(game, {}, [post, regional], {}, {}, start + 12 * 3600)
    assert plans["1.3"]["live_ts"] is None
    correction = replace(regional, text="Version 1.3 maintenance completed. Correction: servers are not online.")
    assert schedule.extract(game, correction) is None
    good = replace(regional, text="Version 1.3 maintenance completed. The servers are back online.")
    assert schedule.extract(game, good).fields.get("maint_completed_ts")


def test_nte_dedicated_delivery_planner_guards_and_replay():
    # The delivery tool is intentionally not synced to the production repository.
    if not (ROOT / "tools/nte_dedicated_completion_delivery.py").exists():
        return
    from importlib import import_module

    from gamexpress.config import load_settings
    from gamexpress.discord import SendResult
    from gamexpress.sources.twitter import XClient

    delivery = import_module("tools.nte_dedicated_completion_delivery")
    start, observed = delivery.START, delivery.SOCIAL_TIME
    post = Item("nte", "nte", "262810", delivery.ROW["url"], delivery.ROW["title"],
                "Server maintenance on June 24, 2026, 06:00 – 11:00 (UTC+8).",
                0, reference_ts=ts("2026-06-23T00:00:00"))
    body = "6/24 Maintenance Completed\nMaintenance is now complete and the servers are back online."
    class Fetcher:
        async def get_json(self, url, **kwargs):
            return {"tweet": {"id": delivery.POST_ID, "author": {"screen_name": "NTE_GL"},
                              "text": body, "url": "https://x.com/NTE_GL/status/" + delivery.POST_ID,
                              "created_timestamp": observed}}
        async def verify_media(self, url):
            return False
        async def get_text(self, url, **kwargs):
            return None
    fetcher = Fetcher()
    settings = load_settings({"ONLY": "maintenance", "MAINTENANCE_GAMES": "nte"})
    x = XClient(fetcher, settings)
    x._timelines["nte_gl"] = [{"id": delivery.POST_ID, "ts": observed, "text": body}]
    calls = []
    async def accepted(payload):
        calls.append(payload)
        return SendResult(True, 200, message_id=str(len(calls)))
    boundary = delivery.Boundary(accepted)
    asyncio.run(delivery.exercise(fetcher, post, x, boundary))
    assert len(calls) == 2 and all(p["allowed_mentions"] == {"parse": []} for p in calls)
    assert all(delivery.NOTE in json.dumps(p, ensure_ascii=False) for p in calls)
    assert "Maintenance Started" in json.dumps(calls[0]) and "Servers Live" in json.dumps(calls[1])
    assert not asyncio.run(boundary.send(delivery.ROUTE, calls[0])).ok and len(calls) == 2
    async def uncertain(payload):
        calls.append(payload)
        return SendResult(False, 0, ambiguous=True)
    failing = delivery.Boundary(uncertain)
    try:
        asyncio.run(delivery.exercise(fetcher, post, x, failing))
    except ValueError as exc:
        assert "held" in str(exc)
    else:
        raise AssertionError("ambiguous delivery must hold")
    assert failing.held and failing.attempts == 1 and len(calls) == 3
    valid = {"GITHUB_REPOSITORY": "uesu/Game-Express", "GITHUB_REF": "refs/heads/main",
             "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1"}
    assert delivery.trusted_main(valid)
    for key, value in (("GITHUB_REF", "refs/heads/feature"), ("GITHUB_RUN_ATTEMPT", "2"),
                       ("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_REPOSITORY", "fork/repo")):
        assert not delivery.trusted_main({**valid, key: value})
    assert start < observed < start + maintenance.LIVE_WINDOW_S


def test_candidate_news_summary_does_not_contradict_legacy_reader():
    from test_smoke import make_ctx

    from gamexpress import runner

    with tempfile.TemporaryDirectory() as tmp:
        for enabled in ("0", "1"):
            ctx = make_ctx(Path(tmp) / (enabled + ".json"), NEWS_ENABLED="1",
                           NEWS_GAMES="nte,endfield,silverpalace", NEWS_CANDIDATES_BACKFILL=enabled)
            ctx.games = [GAMES[key] for key in ("nte", "endfield", "silverpalace")]
            asyncio.run(runner.run_news(ctx))
            assert not ctx.errors and not ctx.warnings
            assert not ctx.state.data.get("news")  # reporting never opens a ledger
            if enabled == "1":
                assert ctx.report == []  # the official-site runner reports its own status
            else:
                assert len(ctx.report) == 3
                assert all("standard news: inactive (no HoYoLAB/Kuro reader)" in line for line in ctx.report)
                assert not any("no verified source" in line for line in ctx.report)


def test_latest_zzz_dedicated_planner_replays_and_holds_uncertain_transport():
    if not (ROOT / "tools/zzz_latest_dedicated_delivery.py").exists():
        return  # Rehearsal tools are deliberately excluded from production sync.
    from gamexpress.discord import SendResult
    from tools import zzz_latest_dedicated_delivery as trial

    notices = []
    for case in trial.CASES:
        pre = datetime.fromtimestamp(trial.ts(case["pre"]) + 8 * 3600, tz=timezone.utc)
        start = datetime.fromtimestamp(trial.ts(case["start"]) + 8 * 3600, tz=timezone.utc)
        text = (f"[Pre-Download Period]\n{pre:%Y/%m/%d %H:%M} (UTC+8) – "
                f"{start:%Y/%m/%d} 05:50 (UTC+8)\n[Version Update Time]\n"
                f"{start:%Y/%m/%d %H:%M} (UTC+8): We estimate this will take five hours.")
        notices.append(Item("hoyolab", "zzz", case["id"], "https://www.hoyolab.com/article/" + case["id"],
                            case["title"], text, trial.ts(case["pre"]) + 300))
    fetcher = trial.HistoricalFetcher({row[2] for row in trial.EXPECTED})
    accepted = []
    async def fake(payload):
        accepted.append(payload)
        return SendResult(True, 200, message_id=str(len(accepted)))
    asyncio.run(trial.exercise(fetcher, notices, trial.Boundary(fake)))
    assert len(accepted) == 5
    assert all(payload["allowed_mentions"] == {"parse": []} for payload in accepted)
    assert all(trial.NOTE in json.dumps(payload, ensure_ascii=False) for payload in accepted)
    assert not any("Servers Live" in json.dumps(payload) for payload in accepted)

    async def uncertain(_payload):
        return SendResult(False, 0, ambiguous=True)
    boundary = trial.Boundary(uncertain)
    try:
        asyncio.run(trial.exercise(fetcher, notices, boundary))
    except ValueError:
        pass
    else:
        raise AssertionError("unconfirmed send must stop the rehearsal")
    assert boundary.held and boundary.attempts == 1


def test_new_games_history_dedicated_replay_and_ambiguous_hold():
    if not (ROOT / "tools/new_games_history_dedicated.py").exists():
        return  # Rehearsal tools are deliberately excluded from production sync.
    from gamexpress.config import load_settings
    from gamexpress.discord import SendResult
    from gamexpress.sources.twitter import XClient
    from tools import new_games_history_dedicated as trial

    posts = []
    for cid, name, _, start in trial.END_CASES:
        day = datetime.fromtimestamp(start + 8 * 3600, tz=timezone.utc)
        text = (f"Pre-download for the [{name}] version is now available.\n"
                f"Maintenance Time: {day:%b. %d, %Y} at 06:00 – {day:%b. %d, %Y} at 12:00 (UTC+8).")
        posts.append(Item("endfield", "endfield", cid, "https://endfield.gryphline.com/en-us/news/" + cid,
                          f"[{name}] Version Pre-Download & Update Notice", text, start - 2 * 86400))
    nte = Item("nte", "nte", trial.NTE_ROW["id"], trial.NTE_ROW["url"], trial.NTE_ROW["title"],
               "Server maintenance on September 9, 2026, 06:00 – 11:00 (UTC+8).", 0,
               reference_ts=ts("2026-09-08T00:00:00"))
    body = "Server Maintenance Complete: Sept 9, 2026\nMaintenance is complete and the servers are back online."
    class Fetcher:
        async def get_json(self, url, **kwargs):
            return {"tweet": {"id": trial.NTE_ID, "author": {"screen_name": "NTE_GL"}, "text": body,
                              "url": "https://x.com/NTE_GL/status/" + trial.NTE_ID, "created_timestamp": trial.NTE_OBS}}
        async def verify_media(self, url): return False
        async def get_text(self, url, **kwargs): return None
    fetcher = Fetcher()
    x = XClient(fetcher, load_settings({}))
    x._timelines["nte_gl"] = [{"id": trial.NTE_ID, "ts": trial.NTE_OBS, "text": body}]
    accepted = []
    async def send(game, payload):
        accepted.append((game, payload))
        return SendResult(True, 200, message_id=str(len(accepted)))
    asyncio.run(trial.exercise(posts, nte, x, fetcher, trial.Boundary(send)))
    # Endfield 1.5-1.7 each deliver Pre-Load + Maintenance Started (no
    # Scheduled Maintenance End card anymore); NTE adds its September standalone
    # Maintenance Started + Servers Live pair.
    assert [game for game, _ in accepted] == ["endfield"] * 6 + ["nte"] * 2
    assert all(payload["allowed_mentions"] == {"parse": []} for _, payload in accepted)
    assert sum("Scheduled Maintenance End" in json.dumps(p) for _, p in accepted) == 0
    assert sum("Servers Live" in json.dumps(p) for _, p in accepted) == 1
    async def uncertain(*_args): return SendResult(False, 0, ambiguous=True)
    boundary = trial.Boundary(uncertain)
    try:
        asyncio.run(trial.exercise(posts, nte, x, fetcher, boundary))
    except ValueError:
        pass
    else:
        raise AssertionError("unconfirmed send must stop the rehearsal")
    assert boundary.held and boundary.attempts == 1


def test_milestone_media_dedicated_tool_scripts_and_fallbacks():
    """Offline run of the current-version milestone media rehearsal: both games'
    milestone scripts complete with the reviewed videos live, and with the videos
    deliberately dead every milestone still carries a real lower-tier asset —
    never a media-less card."""
    if not (ROOT / "tools/new_games_milestones_dedicated.py").exists():
        return  # Rehearsal tools are deliberately excluded from production sync.
    from gamexpress.config import load_overrides
    from gamexpress.discord import SendResult, payload_media_urls
    from gamexpress.http import NTE_REVIEWED_VIDEO, NTE_REVIEWED_VIDEO_SHA256
    from tools import new_games_milestones_dedicated as trial

    name = trial.END_NAME
    start = ts("2026-11-24T22:00:00")
    end = start + 6 * 3600
    day = datetime.fromtimestamp(start + 8 * 3600, tz=timezone.utc)
    end_post = Item("endfield", "endfield", trial.END_NOTICE_ID,
                    f"https://endfield.gryphline.com/en-us/news/{trial.END_NOTICE_ID}",
                    f"[{name}] Version Pre-Download & Update Notice",
                    f"Pre-download for the [{name}] version is now available.\n"
                    f"Maintenance Time: {day:%b. %d, %Y} at 06:00 – {day:%b. %d, %Y} at 12:00 (UTC+8).",
                    start - 2 * 86400, images=["https://img.gryphline.example/ake-kv.png"])
    end_completion = Item("endfield", "endfield", "3836",
                          "https://endfield.gryphline.com/en-us/news/3836",
                          f"[{name}] Version Update Completion Notice",
                          "Update maintenance has been completed and the servers are "
                          "back online. Thank you for your patience.",
                          end + 1200)
    nte_start = ts("2026-12-01T22:00:00")
    nte_end = nte_start + 5 * 3600
    nte_post = Item("nte", "nte", trial.NTE_NOTICE_ID,
                    "https://nte.perfectworld.com/en/article/news/gamenews/20261201/264948.html",
                    "Version 1.5 Patch Notes",
                    "NTE will undergo maintenance.\n"
                    "Maintenance Period: Dec 2, 2026, 06:00 – 11:00 (UTC+8).",
                    nte_start - 2 * 86400,
                    images=["https://img.perfectworld.example/nte-kv.png"])
    nte_completion = _nte_completion(url_id="2144582914850005346", published=nte_end + 1200, text=(
        "Server Maintenance Complete: Dec 2, 2026\n"
        "Maintenance is complete and the servers are back online."))
    video_end = load_overrides()["endfield"]["_reviewed_launch_media"][name]["launch_video"]
    video_nte = NTE_REVIEWED_VIDEO
    # The run loop reads the real program pins: the fallback card's primary.
    from gamexpress import maintenance as _mx
    program_art = str((((_mx._program_pins().get("nte") or {}).get("1.5") or {}).get("image")) or "")
    lower_end = {"https://img.gryphline.example/ake-kv.png"}
    nte_images = {"https://img.perfectworld.example/nte-kv.png", program_art}

    feed = {"backgrounds": [{"backgroundFile": video_nte, "backgroundFileHash": NTE_REVIEWED_VIDEO_SHA256,
                             "backgroundFileType": "video"}],
            "backgroundFile": video_nte, "backgroundFileHash": NTE_REVIEWED_VIDEO_SHA256,
            "backgroundFileType": "video"}

    class _Live:
        async def get_json(self, _url, **_kwargs):
            return feed

        async def verify_media(self, _url):
            return True

        async def verify_reviewed_nte_video(self, url):
            return url == NTE_REVIEWED_VIDEO

        async def verify_nte_feed_video(self, _url, _digest):
            return True

    class _Dead:
        async def get_json(self, _url, **_kwargs):
            return feed

        async def verify_media(self, url):
            return url not in (video_end, video_nte)

        async def verify_reviewed_nte_video(self, url):
            return url == NTE_REVIEWED_VIDEO and url not in (video_end, video_nte)

        async def verify_nte_feed_video(self, url, _digest):
            return url not in (video_end, video_nte)

    sent, edited = [], []

    async def send(_game, payload):
        sent.append(payload)
        return SendResult(True, 200, message_id=str(len(sent)))

    async def edit(_game, message_id, payload):
        edited.append((message_id, payload))
        return SendResult(True, 204, message_id=message_id)

    def boundary(script):
        return trial.Boundary(send, edit, script)

    # Scenario A: every tier-1 video verified; the Endfield maintenance card is
    # upgraded in place (with its recomputed second gallery), and both Servers
    # Live cards post as their own messages (no Scheduled Maintenance End filler
    # card exists anymore).
    asyncio.run(trial.run_endfield(boundary(trial.script_endfield("1.7", video_end, lower_end, True, True)),
                                   _Live(), "1.7", end_post, end_completion, video_end, lower_end, True, True,
                                   notes_post=None))
    asyncio.run(trial.run_nte(boundary(trial.script_nte(video_nte, nte_images, True,
                                                        program_art=program_art)),
                              _Live(), nte_post, video_nte, nte_images, True,
                              evidence=[nte_completion], program_art=program_art))
    assert len(sent) == 5 and len(edited) == 2
    # The first two cards post before the reviewed clip's observation instant
    # (tier-2 notice cover); every later card pairs the verified video with its
    # recomputed second gallery (the notice's article cover).
    assert [len(payload_media_urls(p)) for p in sent] == [1, 1, 2, 2, 2]
    assert payload_media_urls(edited[0][1]) == {video_end, *lower_end}    # late-media maintenance upgrade
    assert "Maintenance Started" in json.dumps(edited[1][1])  # End Time corrected in place
    flat_sent = [json.dumps(p, ensure_ascii=False) for p in sent]
    assert sum("Servers Live" in f for f in flat_sent) == 2
    assert sum("Scheduled Maintenance End" in f for f in flat_sent) == 0
    assert all(p["allowed_mentions"] == {"parse": []} for p in sent)

    # Scenario B: both reviewed videos dead — every milestone still carries the
    # real lower-tier asset, and no card ever shows the dead video.
    sent.clear()
    edited.clear()
    # The 1.7 dead-video scenario mirrors publisher reality today: no completion
    # notice exists (the family is hard-deleted publisher-side), so Servers Live
    # delivers from the operator-reviewed reopening authorization in the
    # catalog — still never a fabricated or media-less claim, and the reviewed
    # reopening equals the scheduled end so the End-Time correction is skipped.
    asyncio.run(trial.run_endfield(boundary(trial.script_endfield("1.7", video_end, lower_end, False, True,
                                                                 correct_end=False)),
                                   _Dead(), "1.7", end_post, None, video_end, lower_end, False, True,
                                   notes_post=None, correct_end=False))
    asyncio.run(trial.run_nte(boundary(trial.script_nte(video_nte, nte_images, False,
                                                        program_art=program_art)),
                              _Dead(), nte_post, video_nte, nte_images, False,
                              evidence=[nte_completion], program_art=program_art))
    assert len(sent) == 5 and not edited
    assert [len(payload_media_urls(p)) for p in sent] == [1, 1, 1, 2, 2]
    for payload in sent:
        assert not (payload_media_urls(payload) & {video_end, video_nte})
    live = json.dumps(sent, ensure_ascii=False)
    assert "[NTE - 1.5] Phase 1: Servers Live" in live and "official completion post" in live
    assert "Scheduled Maintenance End" not in live


def test_milestone_preflight_carries_the_feed_sha_into_the_kv_artwork_verification():
    """Regression (claim -4 hold, 2026-12-04): the preflight verified the live
    feed KV through the peebify artwork branch without carrying the feed's
    sha256 — that branch requires the digest, so `nte-feed-kv-live` could never
    pass even on perfectly healthy live media and the delivery held before any
    post. The verification call must carry the pair's sha256."""
    if not (ROOT / "tools/new_games_milestones_dedicated.py").exists():
        return  # Rehearsal tools are deliberately excluded from production sync.
    source = (ROOT / "tools/new_games_milestones_dedicated.py").read_text(encoding="utf-8")
    assert "nte-feed-kv-live" in source
    assert 'expected_sha256=str(feed.get("image_sha256") or "")' in source
    # And the healthy live pair really does verify end to end through the
    # production verifier with that digest carried (offline fake bytes check).
    from gamexpress import maintenance

    image = "https://peebify.net/launcher/wallpaper/neverness-to-everness/static-custom.webp?v=d624c57e"
    sha = "d624c57ec4db0a4327799c9cb0afdbb5b2999565afd5e6441642889648897cfb"
    assert nte_launcher.valid_image(image, sha)

    class Fetcher:
        async def verify_nte_feed_image(self, url, digest):
            return url == image and digest == sha

    ctx = type("Ctx", (), {"now": 1794276000, "versions": {}, "fetcher": Fetcher()})()
    # The sha is mandatory for peebify stills: a sha-less call is rejected even
    # for a healthy pair (the exact shape that held claim -4).
    assert not asyncio.run(maintenance._verify_launch_artwork(ctx.fetcher, image, ctx.now))
    assert asyncio.run(maintenance._verify_launch_artwork(ctx.fetcher, image, ctx.now,
                                                          expected_sha256=sha))


def test_milestone_history_program_posts_the_program_tweet_not_a_notice():
    """Regression (claim -5 hold, 2026-12-04): the history-program stage's
    notices loop reused the `post` variable that held the program tweet, so the
    card's announcement post became the last Chartered notice — or None when
    the live listing carries no second Chartered post (Endfield 1.1), raising
    AttributeError inside schedule.extract and holding the delivery."""
    if not (ROOT / "tools/new_games_milestones_dedicated.py").exists():
        return  # Rehearsal tools are deliberately excluded from production sync.
    source = (ROOT / "tools/new_games_milestones_dedicated.py").read_text(encoding="utf-8")
    assert '"post": program_post' in source
    assert 'for notice in (launch["pre_post"], launch["notes_post"],' in source
    assert 'for post in (launch["pre_post"], launch["notes_post"],' not in source


def test_delivery_profiles_are_whitelisted_in_the_tool():
    """Regression (claim -6 hold, 2026-12-04): minting a delivery profile
    extended the ledger's DELIVERY_PROFILES and the workflow job but not the
    tool's own CLAIM_PROFILES whitelist, so the real dispatch held "unlabelled"
    at init after the preview had already verified every live source and both
    media scenarios. Every milestone profile the ledger can dispatch must be
    accepted by the tool's init require."""
    if not (ROOT / "tools/new_games_milestones_dedicated.py").exists():
        return  # Rehearsal tools are deliberately excluded from production sync.
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "rehearsal_claims_whitelist", ROOT / ".github" / "scripts" / "rehearsal_claims.py")
    rc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rc)
    from tools import new_games_milestones_dedicated as trial
    for profile, target in rc.DELIVERY_PROFILES.items():
        if target == "new_games_milestones_dedicated.py":
            assert profile in trial.CLAIM_PROFILES, (
                f"delivery profile {profile!r} is dispatchable by the ledger but missing "
                "from tools/new_games_milestones_dedicated.py CLAIM_PROFILES")


def test_program_phase_schedule_fanout_boundary_and_history_titles():
    """The program phase delivers on the schedule fan-out exactly as
    schedule.run issues it — primary send then mirror send, mirror edit then
    primary edit — and historical program tweets that name their version get
    the numbered headline from the first post."""
    if not (ROOT / "tools/new_games_milestones_dedicated.py").exists():
        return  # Rehearsal tools are deliberately excluded from production sync.
    from gamexpress.cards import IS_COMPONENTS_V2, validate_payload
    from gamexpress.discord import SendResult
    from tools import new_games_milestones_dedicated as trial

    trial.SCHEDULE_ROUTES.update({"primary": "https://discord.com/api/webhooks/10/primary",
                                  "nte": "https://discord.com/api/webhooks/20/nte",
                                  "endfield": "https://discord.com/api/webhooks/30/endfield"})

    def payload(title):
        return {"flags": IS_COMPONENTS_V2, "components": [{"type": 17, "components": [
            {"type": 10, "content": f"{title} — Maintenance details follow"}]}]}

    # Historical Endfield tweets name their version; the current reveal tweet
    # does not, so its pre-merge card honestly reads "Version Upcoming".
    history_script = trial.script_program_phase("endfield", "1.6", "1.6",
                                                lambda marked, flat: "Maintenance" in flat)
    assert history_script[0][6] == "Version 1.6 Special Program"
    assert history_script[1][6] == "Version 1.6 Special Program"
    current_script = trial.script_program_phase("endfield", "1.7", "",
                                                lambda marked, flat: "Maintenance" in flat)
    assert current_script[0][6] == "Version Upcoming Special Program"
    assert current_script[1][6] == "Version 1.7 Special Program"

    posts, edits = [], []

    async def send(route_key, marked):
        posts.append((route_key, marked))
        return SendResult(True, 200, message_id=str(len(posts)))

    async def edit(route_key, message_id, marked):
        edits.append((route_key, message_id, marked))
        return SendResult(True, 204, message_id=message_id)

    card = payload("Version 1.6 Special Program")
    merged = payload("Version 1.6 Special Program — Maintenance Time: Nov 14, 06:00 (UTC+8)")

    async def check():
        boundary = trial.ProgramBoundary(send, edit, history_script)
        assert (await boundary.send(trial.SCHEDULE_ROUTES["primary"], card)).ok
        assert (await boundary.send(trial.SCHEDULE_ROUTES["endfield"], card)).ok
        assert (await boundary.edit(trial.SCHEDULE_ROUTES["endfield"], "2", merged)).ok
        assert (await boundary.edit(trial.SCHEDULE_ROUTES["primary"], "1", merged)).ok
        assert boundary.attempts == len(boundary.expected) == 4 and not boundary.held
        assert [route for route, _p in posts] == ["primary", "endfield"]
        # The primary send took id 1, the mirror send id 2; the edits bind to
        # the message each route actually holds.
        assert [(route, mid) for route, mid, _p in edits] == [("endfield", "2"), ("primary", "1")]
        for _route, marked in posts:
            assert not validate_payload(marked) and trial.NOTE in json.dumps(marked, ensure_ascii=False)
            assert marked["allowed_mentions"] == {"parse": []}
        flat = json.dumps(edits, ensure_ascii=False)
        assert "Maintenance Time" in flat and trial.NOTE in flat

        # Any deviation holds: a wrong route, a wrong target id, an extra send.
        # The fake ids keep counting from the shared list, so each block starts
        # from a cleared slate and its own fresh boundary.
        held = trial.ProgramBoundary(send, edit, history_script)
        with contextlib.redirect_stderr(io.StringIO()) as diagnostics:
            rejected = await held.send(trial.SCHEDULE_ROUTES["nte"], card)
        assert not rejected.ok and rejected.ambiguous and held.held
        assert diagnostics.getvalue() == "::error::milestones-program-unexpected 0 why=route=s/20/nte want=primary head=\n"
        posts.clear()
        held = trial.ProgramBoundary(send, edit, history_script)
        assert (await held.send(trial.SCHEDULE_ROUTES["primary"], card)).ok
        assert (await held.send(trial.SCHEDULE_ROUTES["endfield"], card)).ok
        with contextlib.redirect_stderr(io.StringIO()) as diagnostics:
            rejected = await held.edit(trial.SCHEDULE_ROUTES["endfield"], "999", merged)
        assert not rejected.ok and rejected.ambiguous and held.held
        assert diagnostics.getvalue() == (
            "::error::milestones-program-unexpected 2 why=edit-route=endfield want=endfield target=Special Program head=\n")
        # (the mirror holds message id 2; 999 is nobody's)
        posts.clear()
        held = trial.ProgramBoundary(send, edit, history_script)
        assert (await held.send(trial.SCHEDULE_ROUTES["primary"], card)).ok
        assert (await held.send(trial.SCHEDULE_ROUTES["endfield"], card)).ok
        assert (await held.edit(trial.SCHEDULE_ROUTES["endfield"], "2", merged)).ok
        assert (await held.edit(trial.SCHEDULE_ROUTES["primary"], "1", merged)).ok
        with contextlib.redirect_stderr(io.StringIO()) as diagnostics:
            rejected = await held.send(trial.SCHEDULE_ROUTES["primary"], card)
        assert not rejected.ok and rejected.ambiguous and held.held
        assert diagnostics.getvalue() == "::error::milestones-program-unexpected 4 why=exhausted head=\n"

    asyncio.run(check())


def test_nte_two_window_cycle_offline_full_machinery():
    """The offline two-window cycle: the Phase 1 ladder promotes on the real
    completion evidence, the Phase 2 standalone notice then drives the
    nte_events machinery (Phase 2 card with the reviewed second video, the
    in-place numbered label, the mirrored window, the Phase 2 Servers Live
    promotion) — all on one state, never inventing a post."""
    if not (ROOT / "tools/new_games_milestones_dedicated.py").exists():
        return  # Rehearsal tools are deliberately excluded from production sync.
    from unittest.mock import AsyncMock, patch

    from gamexpress.discord import SendResult
    from gamexpress.http import NTE_REVIEWED_VIDEO, NTE_REVIEWED_VIDEO_SHA256
    from gamexpress.sources import new_schedule
    from tools import new_games_milestones_dedicated as trial

    # The launch-history fixture mirrors the publisher's real notice shape (the
    # numbered identity and the Phase 2 association both read its URL pattern,
    # window and board anchor), exactly as fetch_nte_launch_history returns it.
    launch = trial.Item("nte", "nte", trial.NTE_NOTICE_ID,
                        "https://nte.perfectworld.com/en/article/news/gamenews/20261109/264948.html",
                        "Version 1.5 [Once Upon a Glitched Call] Patch Notes",
                        "NTE will undergo maintenance.\n"
                        "Maintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8).\n"
                        '※ Elyms\'s "Android Dreams" Limited Board is available until December 2, 2026, 05:59 (UTC+8).\n'
                        "● New Limited S-Class Character: Elyms\n"
                        "Available: Nov 11 (after update) – Dec 2, 05:59 (UTC+8)\n"
                        'Board Details: The "Android Dreams" Limited Board features the S-class character Elyms, '
                        "along with A-class characters Mint, Edgar, and Adler.",
                        ts("2026-11-09T00:00:00"))

    kv = "https://peebify.net/launcher/wallpaper/neverness-to-everness/static-custom.webp?v=d624c57e"
    kv_sha = "d624c57ec4db0a4327799c9cb0afdbb5b2999565afd5e6441642889648897cfb"
    feed = {"backgrounds": [{"backgroundFile": NTE_REVIEWED_VIDEO,
                             "backgroundFileHash": NTE_REVIEWED_VIDEO_SHA256,
                             "backgroundFileType": "video"}],
            "backgroundFile": NTE_REVIEWED_VIDEO, "backgroundFileHash": NTE_REVIEWED_VIDEO_SHA256,
            "backgroundFileType": "video"}

    class _Live:
        async def get_json(self, _url, **_kwargs):
            return feed

        async def verify_media(self, _url):
            return True

        async def verify_reviewed_nte_video(self, url):
            return url == NTE_REVIEWED_VIDEO

        async def verify_nte_feed_video(self, _url, _digest):
            return True

        async def verify_nte_feed_image(self, url, digest):
            return url == kv and digest == kv_sha

    sent, edited = [], []

    async def send(_game, marked):
        sent.append(marked)
        return SendResult(True, 200, message_id=str(10 ** 6 + len(sent)))

    async def edit(_game, message_id, marked):
        edited.append((message_id, marked))
        return SendResult(True, 204, message_id=message_id)

    with patch.object(new_schedule, "fetch_nte_launch_history", new=AsyncMock(return_value=[launch])):
        asyncio.run(trial.run_nte_two_windows(
            lambda script, tolerate=None: trial.Boundary(send, edit, script, tolerate),
            _Live(), {}, live=False))
        baseline = list(sent)
        sent.clear()
        edited.clear()
        pair = {"staticFile": kv, "staticFileHash": kv_sha, "staticFileType": "image"}
        feed.update(pair)
        feed["backgrounds"][0].update(pair)
        asyncio.run(trial.run_nte_two_windows(
            lambda script, tolerate=None: trial.Boundary(send, edit, script, tolerate),
            _Live(), {"kv_nte": kv}, live=False))
        assert len(baseline) == 4
        for payload in sent[:2]:
            assert trial._media_urls(payload) == {NTE_REVIEWED_VIDEO, kv}

    # Four cards, no filler: the Phase 1 card, Phase 1 Servers Live (its own
    # message on the publisher's completion post), the Phase 2 card (numbered
    # label resolved before the post) and the Phase 2 Servers Live.
    assert len(sent) == 4 and not edited
    flat = json.dumps(sent, ensure_ascii=False)
    assert "[NTE - 1.5] Phase 1: Maintenance Started" in flat
    assert "[NTE - 1.5] Phase 2: Maintenance Started" in flat
    assert "[NTE - 1.5] Phase 2: Servers Live" in flat
    assert "Scheduled Maintenance End" not in flat
    for marked in sent:
        assert marked["allowed_mentions"] == {"parse": []}

    # Exercise the live-shaped branch too: the real code must consume explicitly
    # verified Phase 2 detail rather than discard it for the Phase 1 timeline.
    sent.clear()
    edited.clear()
    p2_notice, _fixture_completion = trial._nte_phase2_fixtures()
    first = trial.Item("x", "nte", trial.NTE_COMPLETION_ID,
                       f"https://x.com/NTE_GL/status/{trial.NTE_COMPLETION_ID}", "",
                       "Server Maintenance Complete: Nov 11, 2026 🎉\n"
                       "Maintenance is complete and the servers are back online.",
                       trial.ts("2026-11-10T22:00:00") + 9660)
    second = trial.Item("x", "nte", trial.NTE_COMPLETION_ID_2,
                        f"https://x.com/NTE_GL/status/{trial.NTE_COMPLETION_ID_2}", "",
                        "Server Maintenance Complete: Dec 2, 2026 🎉\n"
                        "Maintenance is complete and the servers are back online.", 1796171726)
    social = types.SimpleNamespace(official_code_items=AsyncMock(return_value=[first]))
    data = {"nte_post": launch, "x": social, "phase2_notice": p2_notice,
            "phase2_completion": second, "video_nte": NTE_REVIEWED_VIDEO,
            "nte_images": [], "video_nte_live": True, "kv_nte": kv}
    with patch.object(new_schedule, "fetch_nte_launch_history", new=AsyncMock(return_value=[launch])):
        asyncio.run(trial.run_nte_two_windows(
            lambda script, tolerate=None: trial.Boundary(send, edit, script, tolerate), _Live(), data, live=True))
    assert len(sent) == 4 and not edited
    assert "[NTE - 1.5] Phase 2: Servers Live" in json.dumps(sent[-1], ensure_ascii=False)
    social.official_code_items.assert_awaited_once()  # Phase 1 only; Phase 2 uses verified supplied detail


def test_endfield_server_local_banner_date_is_association_only():
    g = GAMES["endfield"]
    post = item("endfield", "[The Hearth Fire Beckons the Starry Flow] Chartered Headhunting",
                "During [The Hearth Fire Beckons the Starry Flow] Chartered Headhunting, "
                "the 6★ operator [Argent Flow] is Rate-UP!\n"
                "· Availability: Nov. 5, 2026 at 12:00 (server time) – Before version update and maintenance",
                source="endfield", published="2026-11-04T10:00:00")
    extract = schedule.extract(g, post)
    assert extract.kind == "banner" and extract.version is None
    assert extract.fields["banner_start_ts"] == ts("2026-11-05T04:00:00")
    records = {"name:Sanctuary of Ink": {
        "data": {"maint_start_ts": ts("2026-10-14T22:00:00")},
        "prov": {"maint_start_ts": [schedule.PRIORITY["endfield"], post.published_ts]}}}
    schedule.assign_endfield_identities(g, [extract], records)
    assert extract.version == "name:Sanctuary of Ink"
    data = schedule.merge(g, extract.version, [extract], records[extract.version], {}, {}, post.published_ts, [])
    assert data["banners"]["phase2"] == ["Argent Flow"]
    assert data["maint_start_ts"] == records[extract.version]["data"]["maint_start_ts"]
    assert "banner_start_ts" not in data  # never display a fabricated global time
    assert schedule.extract(g, replace(post, text=post.text.replace("Before version update and maintenance", "Other"))) is None


def test_endfield_published_single_chartered_inventory_and_reward_not_phantom_phase():
    g = GAMES["endfield"]
    post = Item("endfield", "endfield", "5208", "https://endfield.gryphline.com/en-us/news/5208",
                "[Dreamscape of Wind and Snow] Version Update Notes",
                "■ New Operators\n6★ operator [Typhoeus], 5★ operator [Purrchena]\n"
                "■ New Headhunting Events and Issues\n"
                "1. [Winter Hunt] Chartered Headhunting\n"
                "· Availability: After [Dreamscape of Wind and Snow] version update – Sept. 30, 2026 at 11:59 (server time)\n"
                "· Headhunting Details: [Winter Hunt] Chartered Headhunting features the Rate-UP 6★ operator [Typhoeus].\n"
                "6★ operators that may appear include: Typhoeus / Liino / Arcane.\n"
                "2. [Resplendent Spectrum] RE-Factor Headhunting #1\n"
                "· Availability: Sept. 24, 2026 at 12:00 (server time) – Before version update and maintenance\n"
                "· Headhunting Details: [Resplendent Spectrum] RE-Factor #1 Headhunting features the Rate-UP 6★ operator [Yvonne].\n"
                "■ New Events\n6. [Purry Big Feline! RAWR!] Giveaway Event\n"
                "· Event Details: During the event, log into the game and participate in various game modes to claim new "
                "5★ operator [Purrchena], [Purrchena's Token]×5, and new 5★ weapon [Dessert Moment (Sword)]×6.\n"
                "▼// Other Content", ts("2026-09-01T00:00:00"))
    now = post.published_ts + 3600
    def merged(p, previous=None):
        extracts = schedule.extract_all(g, p)
        schedule.assign_endfield_identities(g, extracts, {})
        return schedule.merge(g, "name:Dreamscape of Wind and Snow", extracts, previous or {}, {}, {}, now, [])
    data = merged(post)
    rendered = cards.banners_block(g, data)
    assert data["endfield_chartered_count"] == 1
    assert "✦ Chartered Headhunting: Typhoeus" in rendered
    assert "Second Chartered" not in rendered and "First Chartered" not in rendered and "TBA" not in rendered
    assert "RE-Factor — Resplendent Spectrum: Yvonne" in rendered and "Liino" not in rendered
    assert "5★ Purrchena (Event Reward)" in rendered and rendered.count("Purrchena") == 1
    assert "Dessert Moment" not in rendered
    # No negative conclusion about all future banners: missing/truncated notes
    # cannot create this inventory and later phase-two evidence still displays.
    for bad in (replace(post, official=False), replace(post, source="x"),
                replace(post, text=post.text.split("■ New Events")[0]),
                replace(post, text=post.text.replace("[Winter Hunt] Chartered Headhunting features", "[Other] Chartered Headhunting features"))):
        assert "endfield_chartered_count" not in merged(bad)
    assert "Second Chartered Headhunting: TBA" in cards.banners_block(g, {"version": "1.7"})
    corrected = {**data, "banners": {**data["banners"], "phase2": ["Later Operator"]}}
    assert "Second Chartered Headhunting: Later Operator" in cards.banners_block(g, corrected)
    for words in ("claim the new", "claim new"):
        assert merged(replace(post, text=post.text.replace("claim new", words)))["endfield_event_rewards"] == {"5": ["Purrchena"], "4": []}
    for words in ("might claim new", "claim new 5★ weapon", "not to claim new"):
        bad = replace(post, text=post.text.replace("to claim new 5★ operator", words))
        assert "endfield_event_rewards" not in merged(bad)


def test_nte_phase2_reopening_keeps_verified_media_ladder_and_persisted_evidence():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.config import load_overrides
    from gamexpress.discord import SendResult, payload_media_urls, webhook_fingerprint
    from gamexpress.http import NTE_REVIEWED_VIDEO
    from gamexpress.state import State

    start = ts("2026-12-01T22:00:00")
    image = "https://ntevmg.perfectworld.com/webops/nte/121en.jpg"
    art = "https://pbs.twimg.com/media/program15.jpg?name=orig"
    completion = _nte_completion(text="Server Maintenance Complete: Dec 2, 2026\n"
                                  "Maintenance is complete and the servers are back online.", published=1796171726)
    class Fetch:
        def __init__(self, usable):
            self.usable, self.calls = usable, []
        async def verify_media(self, url):
            self.calls.append(url)
            return url in self.usable
        async def verify_reviewed_nte_video(self, url):
            self.calls.append(url)
            return url in self.usable

    # Both new cards use the same source-selection rules, not the raw notice
    # alone. Reopening revalidates sources; a missing video falls back safely.
    for available, expected, tier, bound, expires in (
        ({NTE_REVIEWED_VIDEO, art, image}, {NTE_REVIEWED_VIDEO, image}, 1, True, False),
        ({NTE_REVIEWED_VIDEO, art, image}, {NTE_REVIEWED_VIDEO, image}, 1, True, True),
        ({art, image}, {art, image}, 4, True, False),
        ({image}, {image}, 4, True, False),
        (set(), set(), 5, True, False),
        ({art, image}, {image}, 4, False, False),
    ):
        with tempfile.TemporaryDirectory() as tmp, patch.object(maintenance, "_program_pins", return_value={"nte": {"1.5": {"image": art}}}):
            path = Path(tmp) / "state.json"
            ctx = make_ctx(path, items={"nte": []}, now=start + 60, ONLY="maintenance", MAINTENANCE_GAMES="nte",
                           DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK, overrides=load_overrides())
            ctx.games = [GAMES["nte"]]
            ctx.fetcher = Fetch(available)
            record = ctx.state.maintenance_record("nte")
            event = {"start_ts": start, "end_ts": start + 18000, "urls": [], "images": [image]}
            if bound:
                event.update(display_version="1.5", event_phase=2)
            record.update(seeded_at=start - 3600, nte_events={"2026-12-02": event})
            ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="maint")])
            async def run(ctx=ctx, record=record):
                await maintenance._run_nte_standalone(ctx, GAMES["nte"], HOOK, webhook_fingerprint(HOOK), record, {},
                                                       ephemeral=False, verified_cache={})
            asyncio.run(run())
            assert payload_media_urls(ctx.webhook.sends[0]) == expected
            assert event["media_tier"] == tier and event["status"] == "posted"
            if expires:
                ctx.fetcher.usable = {art, image}
                expected, tier = {art, image}, 4
            ctx.now = completion.published_ts + 60
            ctx.nte_completion_items = [completion]
            ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="live")])
            asyncio.run(run())
            assert not ctx.webhook.edits and len(ctx.webhook.sends) == 1
            payload = ctx.webhook.sends[0]
            assert payload_media_urls(payload) == expected and payload["allowed_mentions"] == {"parse": []}
            assert "official completion post" in json.dumps(payload) and event["live_media_tier"] == tier
            saved = State.load(path).maintenance_record("nte")["nte_events"]["2026-12-02"]
            assert saved["live_status"] == "posted" and saved["live_message_id"] == "live"
            assert {u for u in (saved["live_media_url"], saved["live_additional_media_url"]) if u} == expected
            before = len(ctx.fetcher.calls)
            ctx.webhook = ScriptedWebhook([])
            asyncio.run(run())
            assert not ctx.webhook.sends and not ctx.webhook.edits
            assert len(ctx.fetcher.calls) == before


def test_known_official_post_requires_detail_id_author_and_time_without_timeline():
    from gamexpress.config import load_settings
    from gamexpress.sources.twitter import XClient

    post_id = "2127924566454661130"
    record = {"id": post_id, "author": {"screen_name": "NTE_GL"}, "created_timestamp": 1796171726,
              "text": "Server Maintenance Complete: Dec 2, 2026 🎉\n"
                      "Maintenance is complete and the servers are back online."}

    async def check():
        fetcher = types.SimpleNamespace(get_json=AsyncMock(return_value={"tweet": record}))
        x = XClient(fetcher, load_settings({}))
        x.timeline = AsyncMock(side_effect=AssertionError("known detail must not require timeline discovery"))
        result = await x.official_post(GAMES["nte"], "NTE_GL", post_id)
        assert result.id == post_id and result.published_ts == 1796171726
        assert result.url == f"https://x.com/NTE_GL/status/{post_id}"
        for patch_data in ({"id": "2120313364949995882"}, {"author": {"screen_name": "not_official"}},
                           {"created_timestamp": 0}, {"text": "RT @other: maintenance complete"}):
            fetcher.get_json = AsyncMock(return_value={"tweet": {**record, **patch_data}})
            assert await x.official_post(GAMES["nte"], "NTE_GL", post_id) is None
        fetcher.get_json = AsyncMock(return_value={"tweet": record})
        assert await x.official_post(GAMES["nte"], "Other", post_id) is None
        assert fetcher.get_json.await_count == 0
        assert await x.official_post(GAMES["nte"], "NTE_GL", post_id, 1796171727) is None
        x.timeline.assert_not_awaited()
    asyncio.run(check())


def test_zzz_historical_schedule_primary_mirror_edits_and_replay():
    if not (ROOT / "tools/zzz_schedule_history_dedicated.py").exists():
        return  # Rehearsal tools are deliberately excluded from production sync.
    from gamexpress.discord import SendResult
    from tools import zzz_schedule_history_dedicated as trial

    programs, notices = [], []
    for case, tid in zip(trial.CASES, trial.PROGRAM_IDS, strict=True):
        start = trial.ts(case["start"])
        air = start - 12 * 86400
        aired = datetime.fromtimestamp(air + 8 * 3600, tz=timezone.utc)
        pre = datetime.fromtimestamp(trial.ts(case["pre"]) + 8 * 3600, tz=timezone.utc)
        at = datetime.fromtimestamp(start + 8 * 3600, tz=timezone.utc)
        title = f'Zenless Zone Zero Version {case["version"]} Special Program Announcement'
        programs.append(Item("x", "zzz", tid, "https://x.com/ZZZ_EN/status/" + tid, "",
                             title + f" The Version {case['version']} Special Program will begin on "
                             f"{aired:%B %d} at {aired:%H:%M} (UTC+8).", air - 2 * 86400))
        title = case.get("title", f'Version {case["version"]} "{case.get("name")}" Pre-Download & Update Notice')
        text = (f"[Pre-Download Period]\n{pre:%Y/%m/%d %H:%M} (UTC+8) – {at:%Y/%m/%d} 05:50 (UTC+8)\n"
                f"[Version Update Time]\n{at:%Y/%m/%d %H:%M} (UTC+8): We estimate this will take five hours.")
        notices.append(Item("hoyolab", "zzz", case["id"], "https://www.hoyolab.com/article/" + case["id"],
                            title, text, trial.ts(case["pre"]) + 300))
    posts = []
    async def fake(method, route, payload, mid):
        if method == "POST":
            posts.append((route, payload))
            return SendResult(True, 200, message_id=str(len(posts)))
        return SendResult(True, 200, message_id=mid)
    boundary = trial.Boundary(fake)
    asyncio.run(trial.exercise(programs, notices, boundary))
    assert len(boundary.sends) == 14
    assert len(boundary.edits) == 10  # two exact confirmations has no visible change without the estimate footer
    assert all(p["allowed_mentions"] == {"parse": []} for _, p in posts)


def test_early_new_games_dedicated_planner_is_idempotent_and_holds_unknown():
    if not (ROOT / "tools/new_games_early_dedicated.py").exists():
        return  # Rehearsal tools are deliberately excluded from production sync.
    from gamexpress.discord import SendResult
    from tools import new_games_early_dedicated as trial

    ends, ntes = [], []
    for cid, name, _, start in trial.END_CASES:
        day = datetime.fromtimestamp(start + 8 * 3600, tz=timezone.utc)
        body = (f"Pre-download for the [{name}] version is now available.\n"
                f"Maintenance Time: {day:%b. %d, %Y} at 06:00 – {day:%b. %d, %Y} at 12:00 (UTC+8).")
        ends.append(Item("endfield", "endfield", cid, "https://endfield.gryphline.com/en-us/news/" + cid,
                         f"[{name}] Version Pre-Download & Update Notice", body, start - 2 * 86400))
    for cid, version, start in trial.NTE_CASES:
        day = datetime.fromtimestamp(start + 8 * 3600, tz=timezone.utc)
        body = (f"NTE will undergo version maintenance on {day:%B %d, %Y} from 06:00 to 11:00 (UTC+8). "
                f"\n[Maintenance & Compensation]\n● Duration: {day:%B %d, %Y}, 06:00 – 11:00 (UTC+8)")
        ntes.append(Item("nte", "nte", cid, f"https://nte.perfectworld.com/en/article/news/gamenews/20261109/{cid}.html",
                         f"Version {version} Patch Notes", body, 0, reference_ts=start - 2 * 86400))
    calls = []
    async def send(game, payload):
        calls.append((game, payload))
        return SendResult(True, 200, message_id=str(len(calls)))
    boundary = trial.Boundary(send)
    asyncio.run(trial.exercise(ends, ntes, boundary))
    # Endfield delivers Pre-Load + Maintenance Started per version; NTE keeps
    # its Phase 1 card per version. No scheduled-end filler anywhere.
    assert [g for g, _ in calls] == ["endfield"] * 4 + ["nte"] * 5
    assert all(p["allowed_mentions"] == {"parse": []} for _, p in calls)
    assert sum("Scheduled Maintenance End" in json.dumps(p) for _, p in calls) == 0
    assert sum("Servers Live" in json.dumps(p) for _, p in calls) == 0
    async def uncertain(*_args): return SendResult(False, 0, ambiguous=True)
    boundary = trial.Boundary(uncertain)
    try:
        asyncio.run(trial.exercise(ends, ntes, boundary))
    except ValueError:
        pass
    else:
        raise AssertionError("unconfirmed send must stop")
    assert boundary.held and boundary.attempts == 1



def test_matching_publisher_notice_image_is_media_fallback_not_other_version():
    g = GAMES["nte"]
    now = ts("2026-11-10T12:00:00")
    image = "https://nte.perfectworld.com/images/maintenance.png"
    post = item("nte", "Version 1.5 Patch Notes",
                "NTE will undergo maintenance on Nov 11, 06:00 – 11:00 (UTC+8).\n"
                "[Maintenance & Compensation]\n● Maintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8)",
                source="nte", published="2026-11-09T00:00:00")
    post = replace(post, images=[image])
    plans = maintenance.resolve_version_plans(g, {}, [post], {}, {}, now)
    assert image in plans["1.5"]["schedule_images"]
    ctx = type("Ctx", (), {"now": now, "versions": {"nte": {}}, "fetcher":
                            type("Fetch", (), {"verify_media": AsyncMock(return_value=True)})()})()
    assert asyncio.run(maintenance.resolve_launch_media(ctx, g, "1.5", plans["1.5"], {},
                       basic_info={}, program_pins={})) == (4, image)
    future = replace(post, published_ts=now + 1)
    future_plan = maintenance.resolve_version_plans(g, {}, [future], {}, {}, now)["1.5"]
    # This new fallback never treats an article published in the future as observed.
    assert image not in future_plan["schedule_images"]



def _zzz_banner_notice(title, body, **kwargs):
    return Item("hoyolab", "zzz", "1", "https://www.hoyolab.com/article/1", title, body, 1786942807, **kwargs)


def test_official_28_phase_two_spaced_hyphen_agent_and_second_channel():
    item = _zzz_banner_notice("V2.8 Limited-Time Channels (Phase II)",
                  'During the event, the limited S-Rank Agent Starlight - Billy (Physical - Rupture) '
                  'and A-Rank Agents Pan Yinhu (Physical - Defense) & Komano Manato (Fire - Rupture) '
                  'have significantly boosted reception rates!\n'
                  'During the event, the limited S-Rank Agent Orphie & Magus (Fire - Attack) '
                  'and A-Rank Agents Pan Yinhu (Physical - Defense) & Komano Manato (Fire - Rupture) '
                  'have significantly boosted reception rates!')
    fields = schedule.extract_banner(item)
    assert fields["banner_five"] == ["Starlight - Billy", "Orphie & Magus"]
    assert fields["banner_four"] == ["Pan Yinhu", "Komano Manato"]
    assert fields["banner_phase"] == 2


def test_official_31_rescreening_keeps_first_selectable_agent():
    item = _zzz_banner_notice("V3.1 Limited-Time Channels (Phase II)",
                  'During the event, the limited S-Rank Agent Sigrid (Ice - Attack) and default A-Rank Agents '
                  'Soukaku (Ice - Support) & Lucy (Fire - Support) have significantly boosted reception rates!\n'
                  'In this period\'s channels, the limited S-Rank Agents available for selection include: '
                  'Dialyn (Physical - Stun), Ukinami Yuzuha (Physical - Support), and Asaba Harumasa '
                  '(Electric - Attack).')
    fields = schedule.extract_banner(item)
    assert fields["banner_five"] == ["Sigrid", "Dialyn", "Ukinami Yuzuha", "Asaba Harumasa"]
    assert fields["banner_four"] == ["Soukaku", "Lucy"]
    assert fields["banner_phase"] == 2


def test_rescreening_prefix_not_generalized_to_unofficial_or_other_titles():
    body = "The limited S-Rank Agents available for selection include: Dialyn (Physical - Stun)."
    assert not schedule.extract_banner(_zzz_banner_notice("Unrelated promotional article", body)).get("banner_five")
    assert not schedule.extract_banner(_zzz_banner_notice("V3.1 Limited-Time Channels (Phase II)", body, official=False)).get("banner_five")


def test_nte_history_label_reuses_post_and_never_converts_event_identity():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    game = GAMES["nte"]
    start = ts("2026-12-01T22:00:00")
    old = item("nte", "Version 1.5 [Once Upon a Glitched Call] Patch Notes",
               "NTE will undergo maintenance.\n[Maintenance & Compensation]\nMaintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8).",
               source="nte", published="2026-11-09T00:00:00")
    old = replace(old, url="https://nte.perfectworld.com/en/article/news/gamenews/20261109/264948.html")
    future = replace(old, id="x", title="Version 1.6 Patch Notes",
                     text="NTE will undergo maintenance.\n[Maintenance & Compensation]\nMaintenance Period: Dec 9, 2026, 06:00 – 11:00 (UTC+8).")
    assert maintenance._nte_history_version(game, [old, future], start, start + 60) == "1.5"
    assert not maintenance._nte_history_version(game, [old, replace(old, title="Version 1.6 Patch Notes")], start, start + 60)
    assert not maintenance._nte_history_version(game, [old, replace(future, text="No timing yet")], start, start + 60)
    assert not maintenance._nte_history_version(game, [replace(old, official=False)], start, start + 60)
    assert not maintenance._nte_history_version(game, None, start, start + 60)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, items={"nte": []}, now=start + 60, ONLY="maintenance",
                       MAINTENANCE_GAMES="nte", DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK)
        ctx.games = [game]
        record = ctx.state.maintenance_record("nte")
        record.update(seeded_at=start - 3600, nte_events={"2026-12-02": {
            "start_ts": start, "end_ts": start + 18000, "status": "posted", "urls": [],
            "message_id": "existing", "media_url": "https://ntevmg.perfectworld.com/webops/nte/121en.jpg",
            "display_version": ""}})
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)])
        with patch.object(new_schedule, "fetch_nte_launch_history", new=AsyncMock(return_value=[old])):
            asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends and len(ctx.webhook.edits) == 1
        mid, payload = ctx.webhook.edits[0]
        assert mid == "existing" and "[NTE - 1.5] Phase 1: Maintenance Started" in json.dumps(payload)
        assert "Version inferred" not in json.dumps(payload) and payload["allowed_mentions"] == {"parse": []}
        event = record["nte_events"]["2026-12-02"]
        assert event["status"] == "posted" and event["message_id"] == "existing"
        assert event["display_version"] == "1.5" and event["display_version_inferred"]
        ctx.state.save()
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits


def test_nte_history_reader_bounded_and_all_or_nothing():
    game, now = GAMES["nte"], ts("2026-12-01T23:00:00")
    row = {"id": "264948", "date": "2026-11-09", "title": "Version 1.5 [Once Upon a Glitched Call] Patch Notes",
           "url": "https://nte.perfectworld.com/en/article/news/gamenews/20261109/264948.html"}
    article = item("nte", row["title"], "", source="nte", published="2026-11-09T00:00:00")
    article = replace(article, url=row["url"], article_blocks=[{"kind": "text", "text":
                      "NTE will undergo maintenance.\n[Maintenance & Compensation]\nMaintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8)."}])
    class Fetch:
        async def get_text(self, *args, **kwargs):
            return None
    async def check():
        with patch.object(nte_candidate, "snapshot", new=AsyncMock(return_value=[row])), \
             patch.object(nte_candidate, "news_article", new=AsyncMock(return_value=article)):
            found = await new_schedule.fetch_nte_launch_history(Fetch(), game, now)
            assert maintenance._nte_history_version(game, found, ts("2026-12-01T22:00:00"), now) == "1.5"
        with patch.object(nte_candidate, "snapshot", new=AsyncMock(return_value=[row])), \
             patch.object(nte_candidate, "news_article", new=AsyncMock(return_value=None)):
            assert await new_schedule.fetch_nte_launch_history(Fetch(), game, now) is None
        with patch.object(nte_candidate, "snapshot", new=AsyncMock(return_value=[row] * 13)):
            assert await new_schedule.fetch_nte_launch_history(Fetch(), game, now) is None
    asyncio.run(check())


def test_nte_inferred_initial_send_and_failed_label_edit_retry():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    game, start = GAMES["nte"], ts("2026-12-01T22:00:00")
    old = item("nte", "Version 1.5 [Once Upon a Glitched Call] Patch Notes",
               "NTE will undergo maintenance.\n[Maintenance & Compensation]\nMaintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8).",
               source="nte", published="2026-11-09T00:00:00")
    old = replace(old, url="https://nte.perfectworld.com/en/article/news/gamenews/20261109/264948.html")
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", items={"nte": []}, now=start + 60, ONLY="maintenance",
                       MAINTENANCE_GAMES="nte", DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK)
        ctx.games = [game]
        record = ctx.state.maintenance_record("nte")
        event = {"start_ts": start, "end_ts": start + 18000, "urls": [], "images": []}
        record.update(seeded_at=start - 3600, nte_events={"2026-12-02": event})
        ctx.webhook = ScriptedWebhook([], sends=[SendResult(True, 200, message_id="new")])
        with patch.object(new_schedule, "fetch_nte_launch_history", new=AsyncMock(return_value=[old])):
            asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        assert "[NTE - 1.5] Phase 1: Maintenance Started" in json.dumps(ctx.webhook.sends[0])
        assert event["display_version"] == "1.5" and event["status"] == "posted"
        event["display_version"] = ""
        record.pop("nte_version_probe_at", None)
        ctx.webhook = ScriptedWebhook([SendResult(False, 500)])
        with patch.object(new_schedule, "fetch_nte_launch_history", new=AsyncMock(return_value=[old])):
            asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and len(ctx.webhook.edits) == 1 and event["display_version"] == ""
        ctx.now += 3601
        ctx.warnings.clear()
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)])
        with patch.object(new_schedule, "fetch_nte_launch_history", new=AsyncMock(return_value=[old])):
            asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and len(ctx.webhook.edits) == 1 and event["display_version"] == "1.5"



def test_refresh_current_nte_boundary_holds_wrong_routes_and_duplicate_posts():
    # The private delivery tooling is intentionally excluded from production sync.
    if not (ROOT / "tools" / "new_games_refresh_dedicated.py").exists():
        return
    from gamexpress.cards import maintenance_payload
    from gamexpress.discord import SendResult
    from tools.new_games_history_dedicated import ROUTES
    from tools.new_games_refresh_dedicated import CurrentNTEBoundary

    async def check():
        calls = []
        async def send(game, payload):
            calls.append((game, payload))
            return SendResult(True, 200, message_id="123")
        payload = maintenance_payload(GAMES["nte"], "1.5", "maintenance", start_ts=1796162400,
                                      end_ts=1796180400, scheduled_end=True, version_inferred=True, event_phase=2)
        unproven = maintenance_payload(GAMES["nte"], "1.5", "maintenance", start_ts=1796162400,
                                       end_ts=1796180400, scheduled_end=True, version_inferred=True)
        assert not (await CurrentNTEBoundary(send).send(ROUTES["nte"], unproven)).ok and not calls
        wrong = CurrentNTEBoundary(send)
        assert not (await wrong.send(ROUTES["endfield"], payload)).ok and wrong.held and not calls
        good = CurrentNTEBoundary(send)
        assert (await good.send(ROUTES["nte"], payload)).ok
        assert len(calls) == 1 and calls[0][1]["allowed_mentions"] == {"parse": []}
        assert "HISTORICAL TEST" in json.dumps(calls[0][1])
        assert not (await good.send(ROUTES["nte"], payload)).ok and good.held and len(calls) == 1
    asyncio.run(check())


def test_nte_unnumbered_official_midversion_board_requires_unique_official_launch():
    """The 2026-12-01 notice names outgoing and incoming boards, not a version."""
    g = GAMES["nte"]
    post = item("nte", "Server Maintenance Notice: December 2",
                "NTE will undergo maintenance on December 2, 2026, 06:00 – 11:00 (UTC+8).\n"
                '※ Elyms\'s "Android Dreams" Limited Board is available until December 2, 2026, 05:59 (UTC+8).\n'
                "● New Limited S-Class Character: Exe\n"
                "Available: December 2 (after update) – December 23, 05:59 (UTC+8)\n"
                'Board Details: The "Offline Equations" Limited Board features the exclusive S-class character Exe, '
                "along with A-class characters Haniel, Aurelia, and Skia.\n"
                "● Returning Limited S-Class Character: Chaos\n"
                "Available: December 2 (after update) – December 23, 05:59 (UTC+8)\n"
                'Board Details: The "Forsaken Path" Limited Board features the exclusive S-class character Chaos, '
                "along with A-class characters Haniel, Aurelia, and Skia.",
                source="nte", published="2026-12-01T00:00:00")
    launch = ts("2026-11-10T22:00:00")
    records = {"1.5": {"data": {"maint_start_ts": launch, "banners": {"phase1": ["Elyms", "Shinku"]}},
                       "prov": {"maint_start_ts": [schedule.PRIORITY["nte"], launch - 86400],
                                "b_phase1": [schedule.PRIORITY["nte"], launch - 86400]}}}
    es = schedule.extract_all(g, post)
    assert [(e.kind, e.version) for e in es] == [("maintenance", None), ("banner", None)]
    schedule.infer_versions(es, None, records)
    assert es[0].version is None  # never turn a mid-version event into launch maintenance
    assert es[1].version == "1.5" and es[1].version_inferred
    assert es[1].fields["banner_five"] == ["Exe", "Chaos"]
    assert es[1].fields["banner_four"] == ["Haniel", "Aurelia", "Skia"]
    merged = schedule.merge(g, "1.5", [es[1]], records["1.5"], {}, {}, post.published_ts, [])
    assert merged["banners"]["phase2"] == ["Exe", "Chaos"]
    assert merged["banners"]["phase2_4"] == ["Haniel", "Aurelia", "Skia"]
    assert merged["maint_start_ts"] == launch
    assert merged["maint_phase2_start_ts"] == ts("2026-12-01T22:00:00")
    assert merged["maint_phase2_end_ts"] == ts("2026-12-02T03:00:00")
    assert "Maintenance Phase 2: TBA" not in cards.maintenance_block(g, merged)

    for bad in ({},
                {"1.5": {**records["1.5"], "prov": {"maint_start_ts": [schedule.PRIORITY["nte"], launch]}}},
                {"1.5": {**records["1.5"], "data": {**records["1.5"]["data"], "estimated": ["maint_start_ts"]}}},
                {**records, "1.6": {"data": {"maint_start_ts": launch + 86400},
                                    "prov": {"maint_start_ts": [schedule.PRIORITY["nte"], launch]}}},
                {**records, "1.6": records["1.5"]}):
        es = schedule.extract_all(g, post)
        schedule.infer_versions(es, "1.5", bad)
        assert es[1].version is None
    es = schedule.extract_all(g, replace(post, text=post.text.replace("Elyms's", "Other's")))
    schedule.infer_versions(es, None, records)
    assert es[1].version is None
    assert not schedule.extract_all(g, replace(post, official=False))[1:]


def test_nte_unnumbered_phase2_silently_edits_both_existing_cards_once():
    from test_smoke import ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult, webhook_fingerprint

    g = replace(GAMES["nte"], enabled=True, codes={**GAMES["nte"].codes, "codes_only": False})
    launch = ts("2026-11-10T22:00:00")
    record = {"message_id": "primary", "mirror_message_id": "mirror", "status": "posted",
              "data": {"version": "1.5", "program_ts": ts("2026-10-28T11:30:00"),
                       "program_seen": True, "announcement_locked": True,
                       "source_url": "https://x.com/NTE_GL/status/2113193643674681498",
                       "title_url": "https://x.com/NTE_GL/status/2113193643674681498",
                       "maint_start_ts": launch, "maint_end_ts": launch + 18000,
                       "banners": {"phase1": ["Elyms", "Shinku"], "phase1_4": ["Mint", "Edgar", "Adler"]}},
              "prov": {"maint_start_ts": [schedule.PRIORITY["nte"], launch - 86400],
                       "maint_end_ts": [schedule.PRIORITY["nte"], launch - 86400],
                       "b_phase1": [schedule.PRIORITY["nte"], launch - 86400],
                       "b_phase1_4": [schedule.PRIORITY["nte"], launch - 86400]}}
    post = item("nte", "Server Maintenance Notice: December 2",
                "NTE will undergo maintenance on December 2, 2026, 06:00 – 11:00 (UTC+8).\n"
                '※ Elyms\'s "Android Dreams" Limited Board is available until December 2, 2026, 05:59 (UTC+8).\n'
                "● New Limited S-Class Character: Exe\n"
                "Available: December 2 (after update) – December 23, 05:59 (UTC+8)\n"
                'Board Details: The "Offline Equations" Limited Board features the exclusive S-class character Exe, '
                "along with A-class characters Haniel, Aurelia, and Skia.\n"
                "● Returning Limited S-Class Character: Chaos\n"
                "Available: December 2 (after update) – December 23, 05:59 (UTC+8)\n"
                'Board Details: The "Forsaken Path" Limited Board features the exclusive S-class character Chaos, '
                "along with A-class characters Haniel, Aurelia, and Skia.",
                source="nte", published="2026-12-01T00:00:00")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        env = {"DISCORD_WEBHOOK_SCHEDULE_MIRROR_NTE": "https://discord.com/api/webhooks/9876543210/abc",
               "PING_ROLE_ID": "", "BANNER_FEED": "0", "BANNER_SEARCH": "0", "BANNER_CALENDAR": "0", "GACHA_WIKI": "0"}
        ctx = make_ctx(path, items={"nte": [post]}, now=post.published_ts + 3600, **env)
        ctx.games = [g]
        ctx.reachable["nte"] = True
        ctx.state.mark_bootstrapped("schedule", "nte")
        record["webhook_fp"] = webhook_fingerprint(ctx.settings.webhook("schedule", "nte"))
        record["mirror_webhook_fp"] = webhook_fingerprint(ctx.settings.mirror_webhook_source("schedule", "nte")[1])
        ctx.state.schedule_records("nte")["1.5"] = record
        ctx.webhook = ScriptedWebhook([SendResult(True, 200), SendResult(True, 200)])
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends
        assert {mid for mid, _ in ctx.webhook.edits} == {"primary", "mirror"}, ctx.report
        for _, payload in ctx.webhook.edits:
            rendered = json.dumps(payload)
            assert all(name in rendered for name in ("Exe", "Chaos", "Haniel", "Aurelia", "Skia"))
            assert payload["allowed_mentions"] == {"parse": []}
        saved = ctx.state.schedule_records("nte")["1.5"]["data"]
        assert saved["maint_start_ts"] == launch
        assert saved["source_url"] == record["data"]["source_url"]
        ctx.state.save()
        ctx = make_ctx(path, items={"nte": [post]}, now=post.published_ts + 3660, **env)
        ctx.games = [g]
        ctx.reachable["nte"] = True
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends and not ctx.webhook.edits


def test_endfield_quoted_program_name_supplies_stable_named_identity():
    g = GAMES["endfield"]
    program = item("endfield", "", 'Arknights: Endfield "Sanctuary of Ink" Special Program goes live '
                   'on October 6 at 19:30 (UTC+8).', published="2026-10-01T04:00:01")
    e = schedule.extract(g, program)
    assert e and e.kind == "program" and e.version is None
    schedule.assign_endfield_identities(g, [e], {})
    assert e.version == "name:Sanctuary of Ink" and e.fields["version_name"] == "Sanctuary of Ink"
    later = item("endfield", "[Sanctuary of Ink] Version Pre-Download & Update Notice",
                 "Maintenance Time: October 15, 2026 at 06:00 – October 15, 2026 at 12:00 (UTC+8).",
                 source="endfield", published="2026-10-12T00:00:00")
    notice = schedule.extract(g, later)
    records = {e.version: {"data": {"version_name": "Sanctuary of Ink", "program_ts": e.fields["program_ts"]}}}
    schedule.assign_endfield_identities(g, [notice], records)
    assert notice.version == e.version
    untrusted = replace(program, official=False)
    bad = schedule.extract(g, untrusted)
    assert bad is not None
    schedule.assign_endfield_identities(g, [bad], {})
    assert bad.version != "name:Sanctuary of Ink"


def test_nte_midversion_reviewed_video_silent_update_and_version_phase_guards():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.config import load_overrides
    from gamexpress.discord import SendResult, payload_media_urls, webhook_fingerprint
    from gamexpress.http import NTE_REVIEWED_VIDEO

    start = ts("2026-12-01T22:00:00")
    image = "https://ntevmg.perfectworld.com/webops/nte/121en.jpg"
    class Fetch:
        def __init__(self):
            self.verified = True
            self.calls = 0
        async def verify_reviewed_nte_video(self, url):
            assert url == NTE_REVIEWED_VIDEO
            self.calls += 1
            return self.verified
        async def verify_media(self, _url):
            return True
    plans = {"1.5": {"maint_start_ts": ts("2026-11-10T22:00:00"), "maint_provenance": "official"}}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, items={"nte": []}, now=start + 60, ONLY="maintenance", MAINTENANCE_GAMES="nte",
                       DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK, overrides=load_overrides())
        ctx.games = [GAMES["nte"]]
        ctx.fetcher = Fetch()
        record = ctx.state.maintenance_record("nte")
        record.update(seeded_at=start - 3600, nte_events={"2026-12-02": {
            "start_ts": start, "end_ts": start + 18000, "status": "posted", "urls": [],
            "message_id": "existing", "media_url": image, "display_version": "1.5",
            "display_version_inferred": True}})
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)])
        asyncio.run(maintenance._run_nte_standalone(ctx, GAMES["nte"], HOOK, webhook_fingerprint(HOOK), record,
                                                   plans, ephemeral=False, verified_cache={}))
        assert not ctx.webhook.sends and len(ctx.webhook.edits) == 1
        mid, payload = ctx.webhook.edits[0]
        assert mid == "existing" and payload["allowed_mentions"] == {"parse": []}
        assert payload_media_urls(payload) == {NTE_REVIEWED_VIDEO, image}
        assert "Reviewed version-level video; phase not confirmed" not in json.dumps(payload)
        event = record["nte_events"]["2026-12-02"]
        assert event["midversion_video_url"] == NTE_REVIEWED_VIDEO and event["media_url"] == image
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance._run_nte_standalone(ctx, GAMES["nte"], HOOK, webhook_fingerprint(HOOK), record,
                                                   plans, ephemeral=False, verified_cache={}))
        assert not ctx.webhook.edits and ctx.fetcher.calls == 1
        assert not asyncio.run(maintenance._nte_midversion_video(ctx, "1.6", start, {}))
        assert not asyncio.run(maintenance._nte_midversion_video(ctx, "1.5", ts("2026-11-01T00:00:00"), {}))
        ctx.fetcher.verified = False
        assert not asyncio.run(maintenance._nte_midversion_video(ctx, "1.5", start, {}))
        assert not asyncio.run(maintenance._nte_midversion_video(ctx, "", start, {}))

        # A new unversioned event uses no borrowed video when there is no
        # authoritative version association, even if a reviewed override exists.
        record["nte_events"] = {"2026-12-02": {"start_ts": start, "end_ts": start + 18000,
                                                  "images": [image], "urls": []}}
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="new")])
        asyncio.run(maintenance._run_nte_standalone(ctx, GAMES["nte"], HOOK, webhook_fingerprint(HOOK), record,
                                                   {}, ephemeral=False, verified_cache={}))
        assert len(ctx.webhook.sends) == 1 and payload_media_urls(ctx.webhook.sends[0]) == {image}


def test_polish_media_boundary_holds_bad_route_unverified_and_duplicates():
    if not (ROOT / "tools/new_games_polish_dedicated.py").exists():
        return  # private rehearsal tools are excluded from production sync
    from gamexpress.cards import maintenance_payload
    from gamexpress.discord import SendResult
    from gamexpress.http import NTE_REVIEWED_VIDEO
    from tools.new_games_history_dedicated import ROUTES
    from tools.new_games_polish_dedicated import MEDIA_NOTE, MediaBoundary

    async def check():
        calls = []
        async def send(game, payload):
            calls.append((game, payload))
            return SendResult(True, 200, message_id="123")
        image = "https://ntevmg.perfectworld.com/webops/nte/121en.jpg"
        payload = maintenance_payload(GAMES["nte"], "1.5", "maintenance", start_ts=1796162400,
                                      end_ts=1796180400, media_url=NTE_REVIEWED_VIDEO,
                                      additional_media_url=image, scheduled_end=True,
                                      version_inferred=True, media_version_level=True, event_phase=2)
        bad = MediaBoundary(send, "nte", "1.5", NTE_REVIEWED_VIDEO, current_nte=True)
        assert not (await bad.send(ROUTES["endfield"], payload)).ok and bad.held and not calls
        bad = MediaBoundary(send, "nte", "1.5", NTE_REVIEWED_VIDEO, current_nte=True)
        no_video = maintenance_payload(GAMES["nte"], "1.5", "maintenance", start_ts=1796162400)
        assert not (await bad.send(ROUTES["nte"], no_video)).ok and bad.held and not calls
        bad = MediaBoundary(send, "nte", "1.5", NTE_REVIEWED_VIDEO, current_nte=True)
        no_phase = maintenance_payload(GAMES["nte"], "1.5", "maintenance", start_ts=1796162400,
                                       end_ts=1796180400, media_url=NTE_REVIEWED_VIDEO, additional_media_url=image)
        assert not (await bad.send(ROUTES["nte"], no_phase)).ok and bad.held and not calls
        good = MediaBoundary(send, "nte", "1.5", NTE_REVIEWED_VIDEO, current_nte=True)
        assert (await good.send(ROUTES["nte"], payload)).ok
        assert len(calls) == 1 and calls[0][1]["allowed_mentions"] == {"parse": []}
        assert MEDIA_NOTE in json.dumps(calls[0][1], ensure_ascii=False)
        assert not (await good.send(ROUTES["nte"], payload)).ok and good.held and len(calls) == 1
    asyncio.run(check())


def test_nte_phase2_official_board_history_and_silent_edit():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult, webhook_fingerprint
    from gamexpress.state import State

    game, start = GAMES["nte"], ts("2026-12-01T22:00:00")
    notice = _standalone_nte_notice(url_id="265321", published_day=30, text_extra=(
        '\n※ Elyms\'s "Android Dreams" Limited Board is available until December 2, 2026, 05:59 (UTC+8).\n'
        '● New Limited S-Class Character: Exe\n'
        'Available: December 2 (after update) – December 23, 05:59 (UTC+8)\n'
        'Board Details: The "Offline Equations" Limited Board features the exclusive S-class character Exe, '
        'along with A-class characters Haniel, Aurelia, and Skia.'))
    launch = item("nte", "Version 1.5 [Once Upon a Glitched Call] Patch Notes",
                  'NTE will undergo maintenance.\nMaintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8).\n'
                  '● New Limited S-Class Character: Elyms\n'
                  'Available: Nov 11 (after update) – Dec 2, 05:59 (UTC+8)\n'
                  'Board Details: The "Android Dreams" Limited Board features the S-class character Elyms, '
                  'along with A-class characters Mint, Edgar, and Adler.',
                  source="nte", published="2026-11-09T00:00:00")
    launch = replace(launch, url="https://nte.perfectworld.com/en/article/news/gamenews/20261109/264948.html")
    event = {"start_ts": start, "end_ts": start + 18000, "urls": [notice.url], "status": "posted",
             "message_id": "existing", "media_url": "", "display_version": "1.5"}
    assert maintenance._nte_phase2_from_sources(game, event, [notice], {}, [launch], start + 60) == "1.5"
    assert not maintenance._nte_phase2_from_sources(game, event, [notice], {}, None, start + 60)
    assert not maintenance._nte_phase2_from_sources(game, event, [replace(notice, official=False)], {}, [launch], start + 60)
    assert not maintenance._nte_phase2_from_sources(game, event, [notice], {}, [replace(launch, text=launch.text.replace('Elyms', 'Other'))], start + 60)
    assert not maintenance._nte_phase2_from_sources(game, event, [notice], {}, [launch, replace(launch, title='Version 1.6 Patch Notes')], start + 60)
    assert not maintenance._nte_phase2_from_sources(game, {**event, "start_ts": start + 60}, [notice], {}, [launch], start + 60)
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", items={"nte": [notice]}, now=start + 60, ONLY="maintenance",
                       MAINTENANCE_GAMES="nte", DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK)
        ctx.games = [game]
        record = ctx.state.maintenance_record("nte")
        record.update(seeded_at=start - 3600, nte_events={"2026-12-02": copy.deepcopy(event)})
        ctx.webhook = ScriptedWebhook([SendResult(False, 500)])
        with patch.object(new_schedule, "fetch_nte_launch_history", new=AsyncMock(return_value=[launch])):
            asyncio.run(maintenance._run_nte_standalone(ctx, game, HOOK, webhook_fingerprint(HOOK), record, {},
                                                       ephemeral=False, verified_cache={}))
        assert len(ctx.webhook.edits) == 1 and not record["nte_events"]["2026-12-02"].get("event_phase")
        record.pop("nte_version_probe_at", None)
        ctx.webhook = ScriptedWebhook([SendResult(True, 200)])
        # The version's schedule record exists (the launch was delivered there);
        # the confirmed phase-2 window must mirror into it for the card render.
        ctx.state.data.setdefault("schedule", {}).setdefault("nte", {})["1.5"] = {"data": {}, "prov": {}}
        with patch.object(new_schedule, "fetch_nte_launch_history", new=AsyncMock(return_value=[launch])):
            asyncio.run(maintenance._run_nte_standalone(ctx, game, HOOK, webhook_fingerprint(HOOK), record, {},
                                                       ephemeral=False, verified_cache={}))
        assert len(ctx.webhook.edits) == 1 and not ctx.webhook.sends
        payload = ctx.webhook.edits[0][1]
        assert "[NTE - 1.5] Phase 2: Maintenance Started" in json.dumps(payload)
        assert payload["allowed_mentions"] == {"parse": []}
        assert record["nte_events"]["2026-12-02"]["event_phase"] == 2
        data = ctx.state.data["schedule"]["nte"]["1.5"]["data"]
        assert data["maint_phase2_start_ts"] == start and data["maint_phase2_end_ts"] == start + 18000
        block = cards.maintenance_block(game, data)
        assert "Maintenance Phase 1:" in block and "Maintenance Phase 2:" in block
        assert "TBA" not in block.split("Maintenance Phase 2:")[1]
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance._run_nte_standalone(ctx, game, HOOK, webhook_fingerprint(HOOK), record, {},
                                                   ephemeral=False, verified_cache={}))
        assert not ctx.webhook.edits and not ctx.webhook.sends
        complete = _nte_completion(published=ts("2026-12-02T00:35:00"), text=(
            "Server Maintenance Complete: Dec 2, 2026\n"
            "Maintenance is complete and the servers are back online. "
            "If you run into any issues, contact support."))
        ctx.now = complete.published_ts + 1
        ctx.nte_completion_items = [complete]
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="live")])
        asyncio.run(maintenance._run_nte_standalone(ctx, game, HOOK, webhook_fingerprint(HOOK), record, {},
                                                   ephemeral=False, verified_cache={}))
        assert len(ctx.webhook.sends) == 1 and "[NTE - 1.5] Phase 2: Servers Live" in json.dumps(ctx.webhook.sends[0])
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance._run_nte_standalone(ctx, game, HOOK, webhook_fingerprint(HOOK), record, {},
                                                   ephemeral=False, verified_cache={}))
        assert not ctx.webhook.sends and not ctx.webhook.edits
        peer = State.load(Path(tmp) / "peer.json")
        peer.merge_peer(ctx.state.data, include_maintenance=True)
        assert peer.maintenance_record("nte")["nte_events"]["2026-12-02"]["event_phase"] == 2


def test_nte_screenshot_completion_formats_do_not_use_support_advice():
    from gamexpress import nte_maintenance

    examples = [
        ("2127924566454661130", "Dec 2", "2026-12-02T00:35:00", "2026-12-02"),
        ("2120313364949995882", "Nov 11", "2026-11-11T00:31:00", "2026-11-11"),
        ("2112706952543580393", "Oct 21", "2026-10-21T00:46:00", "2026-10-21"),
        ("2105094231308345770", "Sept 30", "2026-09-30T00:35:00", "2026-09-30"),
        ("2097482582846017857", "Sept 9", "2026-09-09T00:29:00", "2026-09-09"),
    ]
    for post_id, date, published, expected in examples:
        body = (f"Server Maintenance Complete: {date}, 2026 🎉\nHey Appraiser,\n"
                "Maintenance is complete and the servers are back online. You're all clear to log back in.\n"
                "Thanks for your patience and support! If you run into any issues logging in or playing, "
                "please contact us through the in-game Support Center. Have fun out there!")
        post = _nte_completion(url_id=post_id, text=body, published=ts(published))
        assert nte_maintenance.completion_identity(post, post.published_ts + 1) == (expected, post.published_ts, "complete")
        unrelated = body + " Some rewards are not available if you missed the event."
        assert nte_maintenance.completion_identity(replace(post, text=unrelated), post.published_ts + 1)[2] == "complete"
    regional = _nte_completion(url_id="2100053273499885887", published=ts("2026-09-16T02:44:00"), text=(
        "Asia & SEA Server Maintenance Complete\nMaintenance is complete and the servers are back online."))
    assert nte_maintenance.completion_identity(regional, regional.published_ts + 1) is None


def test_nte_numbered_launch_verified_completion_replay_and_corrections():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress import runner
    from gamexpress.discord import SendResult
    from gamexpress.state import State

    game = GAMES["nte"]
    start = ts("2026-11-10T22:00:00")
    post = item("nte", "Version 1.5 [Once Upon a Glitched Call] Patch Notes",
                "NTE will undergo maintenance.\nMaintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8).",
                source="nte", published="2026-11-09T00:00:00")
    completion = _nte_completion(url_id="2120313364949995882", published=ts("2026-11-11T00:31:00"), text=(
        "Server Maintenance Complete: Nov 11, 2026 🎉\nHey Appraiser,\n"
        "Maintenance is complete and the servers are back online. You're all clear to log back in.\n"
        "The new version awaits. If you run into any issues, contact support."))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def make(now, evidence=()):
            ctx = make_ctx(path, items={"nte": [post]}, now=now, ONLY="maintenance",
                           MAINTENANCE_ENABLED="1", MAINTENANCE_GAMES="nte", DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK)
            ctx.games = [game]
            ctx.nte_completion_items = list(evidence)
            return ctx
        ctx = make(start - 3600)
        asyncio.run(maintenance.run(ctx))
        ctx.state.save()
        ctx = make(start + 60)
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="maint")])
        asyncio.run(maintenance.run(ctx))
        assert len(ctx.webhook.sends) == 1 and "Maintenance Started" in json.dumps(ctx.webhook.sends[0])
        ctx.state.save()
        ctx = make(completion.published_ts + 60, [completion])
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="live")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 1
        rendered = json.dumps(ctx.webhook.sends[0])
        assert "[NTE - 1.5] Phase 1: Servers Live" in rendered and "official completion post" in rendered
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        assert not ctx.webhook.edits  # observation is not an exact reopening time
        entry = ctx.state.maintenance_record("nte")["versions"]["1.5"]
        assert not entry["maintenance"].get("end_actual") and entry["live"]["provenance"] == "observed"
        ctx.state.save()
        ctx = make(completion.published_ts + 120, [completion])
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits
        denial = replace(completion, id="2120313364949995883",
                         url="https://x.com/NTE_GL/status/2120313364949995883",
                         published_ts=completion.published_ts + 180,
                         text=completion.text + " Correction: the servers are not online.")
        ctx = make(denial.published_ts + 1, [completion, denial])
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert ctx.state.maintenance_record("nte")["versions"]["1.5"]["nte_completion_hold"]
        peer = State.load(Path(tmp) / "peer.json")
        peer.merge_peer(ctx.state.data, include_maintenance=True)
        assert peer.maintenance_record("nte")["versions"]["1.5"]["nte_completion_hold"]
        # The collector must also activate for versioned launch records.
        ctx.x = type("X", (), {"official_code_items": AsyncMock(return_value=[completion])})()
        asyncio.run(runner.gather_nte_completion(ctx))
        assert ctx.nte_completion_items == [completion]


def test_endfield_scheduled_end_fallback_promotes_on_completion_and_no_version_wait_noise():
    """Endfield mirrors NTE's honest end handling, and standalone NTE notices never
    log `has no version yet` from the version-schedule path they can never satisfy."""
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    game = GAMES["endfield"]
    start = ts("2026-10-14T22:00:00")
    end = start + 6 * 3600
    post = Item("endfield", "endfield", "0744",
                "https://endfield.gryphline.com/en-us/news/0744",
                "[Sanctuary of Ink] Version Pre-Download & Update Notice",
                "Pre-download for the [Sanctuary of Ink] version is now available.\n"
                "Maintenance Time: Oct. 15, 2026 at 06:00 – Oct. 15, 2026 at 12:00 (UTC+8).",
                start - 2 * 86400)
    completion = Item("endfield", "endfield", "0745",
                      "https://endfield.gryphline.com/en-us/news/0745",
                      "[Sanctuary of Ink] Version Update Completion Notice",
                      "Update maintenance has been completed and the servers are "
                      "back online. Thank you for your patience.",
                      end + 1200)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"

        def make(now, items=(), hook_sends=(), hook_edits=()):
            ctx = make_ctx(path, items={"endfield": list(items)}, now=now, ONLY="maintenance",
                           MAINTENANCE_ENABLED="1", MAINTENANCE_GAMES="endfield",
                           DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD=HOOK)
            ctx.games = [game]
            ctx.webhook = ScriptedWebhook(list(hook_edits), list(hook_sends))
            return ctx

        ctx = make(start - 3600, [post])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends
        ctx.state.save()
        ctx = make(start + 60, [post], hook_sends=[SendResult(True, 200, message_id="maint")])
        asyncio.run(maintenance.run(ctx))
        assert len(ctx.webhook.sends) == 1 and "[AKE - 1.6] Maintenance Started" in json.dumps(ctx.webhook.sends[0])
        entry = ctx.state.maintenance_record("endfield")["versions"]["name:Sanctuary of Ink"]
        assert entry["maintenance"]["status"] == "posted" and entry["maintenance"]["ts"] == start
        ctx.state.save()
        # The official window closes with no completion evidence: nothing is
        # posted — the Maintenance Started card already carries the scheduled end
        # time, and a Scheduled Maintenance End filler card would only duplicate
        # it (operator-directed removal). A reopening claim is never fabricated.
        ctx = make(end + 60, [post])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends and not ctx.webhook.edits
        entry = ctx.state.maintenance_record("endfield")["versions"]["name:Sanctuary of Ink"]
        assert not entry.get("live") and not entry.get("scheduled_end_fallback")
        ctx.state.save()
        ctx = make(end + 120, [post])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits  # no replay or backfill
        # Official completion evidence posts Servers Live as its own message, and
        # the Maintenance Started card's End Time is corrected in place to the
        # actual reopening (the useful part of the retired Scheduled Maintenance
        # End card, transferred to the Maintenance Started card).
        ctx = make(end + 1260, [post, completion], hook_sends=[SendResult(True, 200, message_id="live")],
                   hook_edits=[SendResult(True, 200)])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and len(ctx.webhook.sends) == 1 and len(ctx.webhook.edits) == 1
        rendered = json.dumps(ctx.webhook.sends[0])
        assert "[AKE - 1.6] Servers Live" in rendered and "Scheduled Maintenance End" not in rendered
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        # The in-place correction rewrites the posted Maintenance Started card's
        # End Time to the actual reopening moment.
        corrected = json.dumps(ctx.webhook.edits[0][1])
        assert "[AKE - 1.6] Maintenance Started" in corrected and "Scheduled Maintenance End" not in corrected
        entry = ctx.state.maintenance_record("endfield")["versions"]["name:Sanctuary of Ink"]
        assert entry["live"]["status"] == "posted" and entry["live"]["message_id"] == "live"
        assert entry["maintenance"]["end_actual"] and entry["maintenance"]["end_ts"] == int(
            ctx.state.maintenance_record("endfield")["versions"]["name:Sanctuary of Ink"]["live"]["ts"])

    # The monitor's version grouping must stay silent about NTE standalone
    # notices: those are owned by the separate event ledger and can never be
    # version-scheduled, so "waiting for another source" would be pure noise.
    import logging

    from gamexpress.state import State as _State

    notice = _standalone_nte_notice()
    duplicate = replace(notice, id="265321",
                        url="https://nte.perfectworld.com/en/article/news/gamenews/20261201/265321.html",
                        reference_ts=ts("2026-12-01T00:00:00"))
    versioned = item("nte", "Version 1.5 Patch Notes",
                     "NTE will undergo maintenance.\nMaintenance Period: Nov 11, 2026, 06:00 – 11:00 (UTC+8).",
                     source="nte", published="2026-11-09T00:00:00")
    logged: list[str] = []

    class _List(logging.Handler):
        def emit(self, record):
            logged.append(record.getMessage())

    handler = _List()
    schedule.log.addHandler(handler)
    try:
        ctx = types.SimpleNamespace(
            versions={"nte": {}}, overrides={},
            state=_State(Path("/tmp/nonexistent-nte-scope-state.json")),
            items={"nte": [notice, duplicate, versioned]}, now=ts("2026-12-02T10:00:00"))
        schedule.version_extracts(ctx, GAMES["nte"], log_missing=True)
    finally:
        schedule.log.removeHandler(handler)
    assert not any("has no version yet" in m for m in logged), logged


def test_nte_numbered_scheduled_end_fallback_promotes_on_completion():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult
    from gamexpress.state import State

    game = GAMES["nte"]
    start = ts("2026-12-01T22:00:00")
    end = start + 5 * 3600
    post = item("nte", "Version 1.6 Patch Notes",
                "NTE will undergo maintenance.\nMaintenance Period: Dec 2, 2026, 06:00 – 11:00 (UTC+8).",
                source="nte", published="2026-11-29T00:00:00")
    completion = _nte_completion(url_id="2144582914850005346", published=end + 1200, text=(
        "Server Maintenance Complete: Dec 2, 2026\n"
        "Maintenance is complete and the servers are back online."))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def make(now, evidence=()):
            ctx = make_ctx(path, items={"nte": [post]}, now=now, ONLY="maintenance",
                           MAINTENANCE_ENABLED="1", MAINTENANCE_GAMES="nte", DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK)
            ctx.games = [game]
            ctx.nte_completion_items = list(evidence)
            return ctx
        ctx = make(start - 3600)
        asyncio.run(maintenance.run(ctx))
        ctx.state.save()
        ctx = make(start + 60)
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="maint")])
        asyncio.run(maintenance.run(ctx))
        assert len(ctx.webhook.sends) == 1 and "Maintenance Started" in json.dumps(ctx.webhook.sends[0])
        entry = ctx.state.maintenance_record("nte")["versions"]["1.6"]
        assert entry["maintenance"]["status"] == "posted" and entry["maintenance"]["ts"] == start
        ctx.state.save()
        # The window closes with no completion evidence: nothing is posted —
        # the numbered Maintenance Started card already carries the scheduled end
        # time (operator-directed: no Scheduled Maintenance End filler), and a
        # numbered live claim is never guessed instead.
        ctx = make(end + 60)
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends and not ctx.webhook.edits
        entry = ctx.state.maintenance_record("nte")["versions"]["1.6"]
        assert not entry.get("live") and not entry.get("scheduled_end_fallback")
        ctx.state.save()
        ctx = make(end + 120)
        ctx.webhook = ScriptedWebhook([])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits  # no replay, no backfill
        # Official completion evidence posts Servers Live as its own message.
        ctx = make(completion.published_ts + 60, [completion])
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="live")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.edits and len(ctx.webhook.sends) == 1
        rendered = json.dumps(ctx.webhook.sends[0])
        assert "[NTE - 1.6] Phase 1: Servers Live" in rendered and "official completion post" in rendered
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        entry = ctx.state.maintenance_record("nte")["versions"]["1.6"]
        assert entry["live"]["status"] == "posted" and entry["live"]["message_id"] == "live"
        ctx.state.save()
        peer = State.load(Path(tmp) / "peer.json")
        peer.merge_peer(ctx.state.data, include_maintenance=True)
        pentry = peer.maintenance_record("nte")["versions"]["1.6"]
        assert pentry["live"]["status"] == "posted" and pentry["live"]["message_id"] == "live"


def test_live_card_carries_observed_launch_media():
    """A Servers Live card must never be media-less while a real verified source
    has content: the observed launcher feed video rides the Phase 1 maintenance
    card (tier 1) and the Servers Live card that the publisher's completion post
    delivers as its own message."""
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult, payload_media_urls

    class _FeedFetcher:
        async def verify_nte_feed_video(self, _url, _digest):
            return True

        async def verify_nte_feed_image(self, _url, _digest):
            return True

    game = GAMES["nte"]
    start = ts("2026-12-01T22:00:00")
    end = start + 5 * 3600
    post = item("nte", "Version 1.6 Patch Notes",
                "NTE will undergo maintenance.\nMaintenance Period: Dec 2, 2026, 06:00 – 11:00 (UTC+8).",
                source="nte", published="2026-11-29T00:00:00")
    completion = _nte_completion(url_id="2144582914850005346", published=end + 1200, text=(
        "Server Maintenance Complete: Dec 2, 2026\n"
        "Maintenance is complete and the servers are back online."))
    old_video = "https://peebify.net/launcher/wallpaper/neverness-to-everness/wallpaper-old.mp4?v=11111111"
    new_video = "https://peebify.net/launcher/wallpaper/neverness-to-everness/wallpaper-custom.mp4?v=22222222"
    old_digest, new_digest = "1" * 64, "2" * 64
    assert nte_launcher.valid_video(old_video, old_digest) and nte_launcher.valid_video(new_video, new_digest)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"

        def make(now, evidence=(), sends=(), edits=()):
            ctx = make_ctx(path, items={"nte": [post]}, now=now, ONLY="maintenance",
                           MAINTENANCE_ENABLED="1", MAINTENANCE_GAMES="nte", DISCORD_WEBHOOK_MAINTENANCE_NTE=HOOK)
            ctx.games = [game]
            ctx.fetcher = _FeedFetcher()
            ctx.nte_completion_items = list(evidence)
            ctx.webhook = ScriptedWebhook(list(edits), list(sends))
            return ctx

        # A launcher feed change lands inside the launch window: the fresh
        # wallpaper is observed after an older one (both full-file digests).
        ctx = make(start - 7200)
        record = ctx.state.maintenance_record("nte")
        assert maintenance._nte_background_observation(record, {"video": old_video, "sha256": old_digest}, start - 7200)
        ctx.state.save()
        ctx = make(start - 3600, evidence=[completion])
        record = ctx.state.maintenance_record("nte")
        assert maintenance._nte_background_observation(record, {"video": new_video, "sha256": new_digest}, start - 3600)
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.warnings
        assert ctx.state.maintenance_record("nte")["nte_background"]["owner"] == "1.6"
        ctx.state.save()
        # The Maintenance Started card carries the tier-1 observed feed video.
        ctx = make(start + 60, sends=[SendResult(True, 200, message_id="maint")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.warnings and len(ctx.webhook.sends) == 1
        assert "[NTE - 1.6] Phase 1: Maintenance Started" in json.dumps(ctx.webhook.sends[0])
        assert new_video in payload_media_urls(ctx.webhook.sends[0])
        entry = ctx.state.maintenance_record("nte")["versions"]["1.6"]
        assert entry["maintenance"]["media_tier"] == 1 and entry["maintenance"]["media_url"] == new_video
        ctx.state.save()
        # The official window closes with no completion evidence: nothing is
        # posted (no Scheduled Maintenance End filler card anymore).
        ctx = make(end + 60)
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends and not ctx.webhook.edits
        ctx.state.save()
        # Official completion evidence posts Servers Live as its own message with
        # the same verified launch video — never a media-less Servers Live card.
        ctx = make(end + 1200, evidence=[completion], sends=[SendResult(True, 200, message_id="live")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.webhook.edits and len(ctx.webhook.sends) == 1
        promoted = json.dumps(ctx.webhook.sends[0])
        assert "[NTE - 1.6] Phase 1: Servers Live" in promoted and "official completion post" in promoted
        assert new_video in payload_media_urls(ctx.webhook.sends[0])
        entry = ctx.state.maintenance_record("nte")["versions"]["1.6"]
        assert entry["live"]["status"] == "posted" and entry["live"]["message_id"] == "live"
        assert entry["live"]["media_tier"] == 1 and entry["live"]["media_url"] == new_video
        assert entry["launch_media"]["video"] == new_video


def test_nte_numbered_completion_requires_unique_official_posted_launch():
    from test_smoke import make_ctx

    start = ts("2026-11-10T22:00:00")
    post = _nte_completion(url_id="2120313364949995882", published=ts("2026-11-11T00:31:00"), text=(
        "Server Maintenance Complete: Nov 11, 2026\nMaintenance is complete and the servers are back online."))
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", now=post.published_ts + 1)
        ctx.nte_completion_items = [post]
        p = {"maint_start_ts": start, "maint_provenance": "official",
             "timing_notice": {"rank": schedule.PRIORITY["nte"], "start_ts": start}}
        record = {"versions": {"1.5": {"maintenance": {"status": "posted", "ts": start}}}}
        ambiguous = {"1.5": copy.deepcopy(p), "1.6": copy.deepcopy(p)}
        assert not maintenance._apply_nte_numbered_completion(ctx, ambiguous, record)
        assert not any(plan.get("live_ts") for plan in ambiguous.values())
        for mutation in ({"maint_provenance": "estimated"}, {"timing_hold": 1},
                         {"nte_event_suppressed": True}, {"timing_notice": {}}):
            plans = {"1.5": {**p, **mutation}}
            maintenance._apply_nte_numbered_completion(ctx, plans, record)
            assert not plans["1.5"].get("live_ts")
        plans = {"1.5": copy.deepcopy(p)}
        record["versions"]["1.5"]["maintenance"]["status"] = "seeded"
        maintenance._apply_nte_numbered_completion(ctx, plans, record)
        assert not plans["1.5"].get("live_ts")
        record["versions"]["1.5"]["maintenance"]["status"] = "posted"
        ctx.nte_completion_items = [replace(post, text=post.text.replace("servers are back", "Asia servers are back"))]
        maintenance._apply_nte_numbered_completion(ctx, plans, record)
        assert not plans["1.5"].get("live_ts")
        ctx.nte_completion_items = []
        maintenance._apply_nte_numbered_completion(ctx, plans, record)
        assert not plans["1.5"].get("live_ts")  # scheduled end is not reopening


def test_endfield_explicit_new_operator_event_rewards_are_not_rateups():
    game = GAMES["endfield"]
    name = "Meeting You in the World o'Shrooms"
    post = item("endfield", f"[{name}] Version Update Notes", (
        "▼// New Version Content\n■ New Headhunting Events and Issues\n"
        "1. [Chartered] Chartered Headhunting. Rate-UP 6★ operator [Kay].\n"
        "■ New Events\n"
        "1. [A Special Event] Narrative Event\n"
        "· Event Details: During the event, log into the game and participate in various game modes "
        "to claim the new max-potential 5★ operator [Mimino] and new max-potential 5★ weapon [Star of Tomorrow (Handcannon)].\n"
        "▼// Other Updates\n"
        "Event Details: to claim the new 5★ operator [Unrelated]."),
        source="endfield", published="2026-11-23T00:00:00")
    post = replace(post, id="0740", url="https://endfield.gryphline.com/en-us/news/0740")
    extracts = schedule.extract_all(game, post)
    schedule.assign_endfield_identities(game, extracts, {})
    rewards = [e for e in extracts if e.kind == "event_operator_reward"]
    assert len(rewards) == 1 and rewards[0].version == "name:" + name
    assert rewards[0].fields["endfield_event_rewards"] == {"5": ["Mimino"], "4": []}
    record = {}
    data = schedule.merge(game, "name:" + name, extracts, record, {}, {}, post.published_ts + 1, [])
    assert data["endfield_event_rewards"] == {"5": ["Mimino"], "4": []}
    assert "Mimino" not in json.dumps(data.get("banners") or {})
    rendered = cards.banners_block(game, data)
    assert "5★ event reward operators: Mimino" in rendered
    assert "Star of Tomorrow" not in rendered and "Unrelated" not in rendered
    # A replay keeps the same state; unverified, future, pool, weapon, and
    # non-event claims are not turned into event rewards or banner rate-ups.
    saved = {"data": data, "prov": record.get("prov", {})}
    assert schedule.merge(game, "name:" + name, extracts, saved, {}, {}, post.published_ts + 2, [])["endfield_event_rewards"] == data["endfield_event_rewards"]
    for changed in (
        replace(post, official=False),
        replace(post, source="x"),
        replace(post, url="https://example.com/news/0740"),
        replace(post, title="Unrelated Notice"),
        replace(post, text=post.text.replace("■ New Events", "■ Other Items")),
        replace(post, text=post.text.replace("to claim the new max-potential 5★ operator", "the pool includes the 5★ operator")),
        replace(post, text=post.text.replace("to claim the new max-potential 5★ operator", "not to claim the new max-potential 5★ operator")),
        replace(post, text=post.text.replace("5★ operator [Mimino]", "5★ weapon [Mimino]")),
    ):
        assert not schedule._endfield_event_operator_rewards(changed)
    future = schedule.merge(game, "name:" + name, extracts, {}, {}, {}, post.published_ts - 1, [])
    assert "endfield_event_rewards" not in future


def test_endfield_event_reward_phase_binding_remains_independent():
    game = GAMES["endfield"]
    post = item("endfield", "[Test Update] Version Update Notes",
                "■ New Events\nEvent Details: to claim the new 4★ operator [Example Operator].",
                source="endfield", published="2026-11-23T00:00:00")
    post = replace(post, id="740", url="https://endfield.gryphline.com/en-us/news/740")
    ext = schedule.extract_all(game, post)
    schedule.assign_endfield_identities(game, ext, {})
    data = schedule.merge(game, "name:Test Update", ext, {}, {}, {}, post.published_ts + 1, [])
    assert data["endfield_event_rewards"] == {"5": [], "4": ["Example Operator"]}
    assert "4★ event reward operators: Example Operator" in cards.banners_block(game, data)
    assert not (data.get("banners") or {}).get("phase1_4")


def test_endfield_update_notes_debut_operators_reach_the_card():
    """The publisher's `■ New Operators` section is the debut ground truth.

    1.7's update notes list the debuts as `6★ operator [Kay], 5★ operator
    [Mimino]`; the 5★ debut has no Chartered phase line and must reach the
    card on its own line. Pool lists and the weapon roster never count.
    """
    game = GAMES["endfield"]
    name = "Meeting You in the World o'Shrooms"
    post = item("endfield", f"[{name}] Version Update Notes", (
        "▼// New Version Content\n■ New Operators\n"
        "6★ operator [Kay], 5★ operator [Mimino]\n\n"
        "■ New Weapons\n6★ Weapon [Sweet Deal (Polearm)], "
        "5★ Weapon [Star of Tomorrow (Handcannon)]\n\n"
        "■ New Headhunting Events and Issues\n"
        "1. [Anvil, Backpack, Plus A Pot o'Honey] Chartered Headhunting\n"
        "· Availability: After [Meeting You in the World o'Shrooms] version update – "
        "Dec. 23, 2026 at 11:59 (server time)\n"
        "Headhunting Details: [Anvil, Backpack, Plus A Pot o'Honey] Chartered Headhunting "
        "features the Rate-UP 6★ operator [Kay]. 6★ operators that may appear in this "
        "Chartered Headhunting include: Kay / Argent Flow / Si.\n"),
        source="endfield", published="2026-11-18T00:00:00")
    post = replace(post, id="0740", url="https://endfield.gryphline.com/en-us/news/0740")
    extracts = schedule.extract_all(game, post)
    schedule.assign_endfield_identities(game, extracts, {})
    debuts = [e for e in extracts if "endfield_new_operators" in e.fields]
    assert len(debuts) == 1
    assert debuts[0].fields["endfield_new_operators"] == {"6": ["Kay"], "5": ["Mimino"]}
    record = {}
    data = schedule.merge(game, "name:" + name, extracts, record, {}, {}, post.published_ts + 1, [])
    assert data["endfield_new_operators"] == {"6": ["Kay"], "5": ["Mimino"]}
    rendered = cards.banners_block(game, data)
    assert "※ New Operators: 6★ Kay · 5★ Mimino" in rendered
    # The rate-up pool, the weapon roster, and the reward wording are not debuts.
    assert "Argent Flow" not in rendered and "Sweet Deal" not in rendered
    # A replay keeps the same debut state; non-official, foreign-host, unnumbered,
    # section-less, and weapon-worded variants extract nothing.
    saved = {"data": data, "prov": record.get("prov", {})}
    replay = schedule.merge(game, "name:" + name, extracts, saved, {}, {}, post.published_ts + 2, [])
    assert replay["endfield_new_operators"] == data["endfield_new_operators"]
    for changed in (
        replace(post, official=False),
        replace(post, url="https://example.com/news/0740"),
        replace(post, title="Unrelated Notice"),
        replace(post, text=post.text.replace("■ New Operators", "■ New Outfits")),
        replace(post, text=post.text.replace("6★ operator [Kay], 5★ operator [Mimino]",
                                             "Debuting this version: 6★ Kay and 5★ Mimino")),
    ):
        assert not schedule._endfield_new_operators(changed)
    # A weapon-worded debut never counts; the genuine 6★ line still does.
    weaponed = schedule._endfield_new_operators(
        replace(post, text=post.text.replace("5★ operator [Mimino]", "5★ weapon [Mimino]")))
    assert weaponed and weaponed[0].fields["endfield_new_operators"] == {"6": ["Kay"], "5": []}
    future = schedule.merge(game, "name:" + name, extracts, {}, {}, {}, post.published_ts - 1, [])
    assert "endfield_new_operators" not in future


def test_tool_archive_history_supplies_endfield_phase_provenance():
    """The launcher-background archive's updatedAt history is the phase-1
    provenance: the reviewed video first appears inside the version window and
    no later entry switches away again before the window closes (the real 1.6
    and 1.7 histories from daydreamer-json/ak-endfield-api-archive)."""
    # The private delivery tooling is intentionally excluded from production sync.
    if not (ROOT / "tools" / "new_games_milestones_dedicated.py").exists():
        return
    from tools.new_games_milestones_dedicated import _archive_phase_provenance
    v16, v16b = "https://gl-utils-public.hg-cdn.com/x/96b5.mp4", "https://gl-utils-public.hg-cdn.com/x/3e78.mp4"
    v17 = "https://gl-utils-public.hg-cdn.com/x/1aac.mp4"
    rows = [
        {"updatedAt": "2026-08-09T04:21:44.455+00:00",
         "rsp": {"main_bg_image": {"video_url": "https://gl-utils-public.hg-cdn.com/x/aaf5.mp4"}}},
        {"updatedAt": "2026-10-14T22:06:50.957+00:00", "rsp": {"main_bg_image": {"video_url": v16}}},
        {"updatedAt": "2026-11-05T04:02:36.423+00:00", "rsp": {"main_bg_image": {"video_url": v16b}}},
        {"updatedAt": "2026-11-24T22:13:50.659+09:00", "rsp": {"main_bg_image": {"video_url": v17}}},
    ]
    start_16, start_17 = ts("2026-10-14T14:00:00"), ts("2026-11-24T14:00:00")
    assert _archive_phase_provenance(rows, v16, start_16 - 21 * 86400, start_16 + 3 * 86400)
    assert _archive_phase_provenance(rows, v17, start_17 - 21 * 86400, start_17 + 3 * 86400)
    # The phase-2 swap is not phase 1, and a video first appearing before the
    # window belongs to the previous version.
    assert not _archive_phase_provenance(rows, v16b, start_16 - 21 * 86400, start_16 + 3 * 86400)
    assert not _archive_phase_provenance(rows, rows[0]["rsp"]["main_bg_image"]["video_url"],
                                         start_17 - 21 * 86400, start_17 + 3 * 86400)
    # A switch away and back inside the window is not clean provenance.
    flapping = rows + [{"updatedAt": "2026-11-25T00:00:00+00:00",
                        "rsp": {"main_bg_image": {"video_url": "https://gl-utils-public.hg-cdn.com/x/other.mp4"}}}]
    assert not _archive_phase_provenance(flapping, v17, start_17 - 21 * 86400, start_17 + 3 * 86400)
    assert not _archive_phase_provenance([], v17, 0, 1)
    assert not _archive_phase_provenance([{"updatedAt": "nonsense", "rsp": {}}], v17, 0, 1)
    assert not _archive_phase_provenance([{"rsp": {"main_bg_image": {"video_url": v17}}}], v17, 0, 1)


def test_endfield_event_reward_silently_updates_existing_primary_and_mirror():
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    name = "Meeting You in the World o'Shrooms"
    program = item("endfield", "", f"Arknights: Endfield [{name}] Version Preview Special Program "
                   "goes live on Nov. 21, 2026 at 19:30 (UTC+8).", published="2026-11-16T03:00:00")
    program.url = "https://x.com/AKEndfield/status/2122162758519025850"
    reward = item("endfield", f"[{name}] Version Update Notes", "■ New Events\n"
                  "· Event Details: During the event, log in to claim the new max-potential 5★ operator [Mimino].",
                  source="endfield", published="2026-11-23T00:00:00")
    reward = replace(reward, id="0740", url="https://endfield.gryphline.com/en-us/news/0740")
    env = {"DISCORD_WEBHOOK_SCHEDULE": HOOK,
           "DISCORD_WEBHOOK_SCHEDULE_MIRROR_ENDFIELD": "https://discord.com/api/webhooks/9876543210/abc"}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        def ctx_at(now, posts, edits=(), sends=()):
            ctx = make_ctx(path, items={"endfield": posts}, now=now, **env)
            ctx.games = [GAMES["endfield"]]
            ctx.reachable["endfield"] = True
            ctx.webhook = ScriptedWebhook(list(edits), list(sends))
            return ctx
        ctx = ctx_at(ts("2026-11-16T02:00:00"), [])
        asyncio.run(schedule.run(ctx))
        ctx.state.save()
        ctx = ctx_at(ts("2026-11-16T04:00:00"), [program], sends=[
            SendResult(True, 200, message_id="primary"), SendResult(True, 200, message_id="mirror")])
        asyncio.run(schedule.run(ctx))
        assert len(ctx.webhook.sends) == 2
        ctx.state.save()
        ctx = ctx_at(ts("2026-11-23T00:01:00"), [reward],
                     edits=[SendResult(True, 200), SendResult(True, 200)])
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and not ctx.webhook.sends
        assert {mid for mid, _ in ctx.webhook.edits} == {"primary", "mirror"}
        for _, payload in ctx.webhook.edits:
            assert "5★ event reward operators: Mimino" in json.dumps(payload, ensure_ascii=False)
        mirror = next(payload for mid, payload in ctx.webhook.edits if mid == "mirror")
        assert mirror["allowed_mentions"] == {"parse": []}
        ctx.state.save()
        ctx = ctx_at(ts("2026-11-23T00:02:00"), [reward])
        asyncio.run(schedule.run(ctx))
        assert not ctx.webhook.sends and not ctx.webhook.edits

def test_reviewed_servers_live_authorization_and_honest_live_note():
    """The operator-reviewed Servers Live authorization is accepted only with an
    explicit reviewed instant, a publisher news source URL and outside downtime,
    never ahead of an official completion claim — and its card carries the
    honest operator-authorization note instead of an official-completion one."""
    from test_smoke import HOOK, ScriptedWebhook, make_ctx

    from gamexpress.discord import SendResult

    game = GAMES["endfield"]
    name = "Meeting You in the World o'Shrooms"
    start = ts("2026-11-24T22:00:00")
    end = start + 6 * 3600
    day = datetime.fromtimestamp(start + 8 * 3600, tz=timezone.utc)
    post = Item("endfield", "endfield", "3835",
                "https://endfield.gryphline.com/en-us/news/3835",
                f"[{name}] Version Pre-Download & Update Notice",
                f"Pre-download for the [{name}] version is now available.\n"
                f"Maintenance Time: {day:%b. %d, %Y} at 06:00 – {day:%b. %d, %Y} at 12:00 (UTC+8).",
                start - 2 * 86400)
    override = {"endfield": {"_reviewed_launch_media": {name: {
        "reviewed": True,
        "launch_video": "https://gl-utils-public.hg-cdn.com/hg-utils/prod/eppcsuwqpaueijqk/"
                        "YDUTE5gscDZ229CW/1a/ac/1aaccbf685888149b299a1a854d68546.mp4",
        "observed_at": "2026-11-24T22:13:51Z",
        "servers_live": {"reviewed": True, "reopening_ts": end,
                         "source_url": "https://endfield.gryphline.com/en-us/news/0740"}}}}}

    def plan_with(review_patch=None, now=None):
        catalog = json.loads(json.dumps(override))
        if review_patch is not None:
            catalog["endfield"]["_reviewed_launch_media"][name]["servers_live"] = review_patch
        probe = maintenance.resolve_version_plans(game, {}, [post], {}, catalog.get("endfield", {}),
                                                  now if now is not None else end + 1260)
        return probe.get(f"name:{name}") or {}

    plan = plan_with()
    assert plan.get("live_ts") == end and plan.get("live_provenance") == "override"
    assert plan.get("live_source") == "reviewed operator authorization"
    # Never during downtime, never in the future, never without the reviewed
    # instant, never with a non-publisher source.
    assert plan_with({"reviewed": True, "reopening_ts": start + 60,
                      "source_url": "https://endfield.gryphline.com/en-us/news/0740"},
                     now=end + 1260).get("live_ts") is None
    assert plan_with({"reviewed": True, "reopening_ts": end + 9 * 3600,
                      "source_url": "https://endfield.gryphline.com/en-us/news/0740"},
                     now=end + 1260).get("live_ts") is None
    assert plan_with({"reviewed": True, "reopening_ts": end,
                      "source_url": "https://example.com/en-us/news/0740"},
                     now=end + 1260).get("live_ts") is None
    assert plan_with(None, now=end - 60).get("live_ts") is None
    # An official completion claim always outranks the override.
    completion = Item("endfield", "endfield", "3836",
                      "https://endfield.gryphline.com/en-us/news/3836",
                      f"[{name}] Version Update Completion Notice",
                      "Update maintenance has been completed and the servers are back online.",
                      ts("2026-11-25T04:20:00"))
    probe = maintenance.resolve_version_plans(game, {}, [post, completion], {},
                                              override.get("endfield", {}), end + 1260)
    official = probe.get(f"name:{name}") or {}
    assert official.get("live_provenance") == "official" and int(official.get("live_ts") or 0) == ts("2026-11-25T04:20:00")

    # The override-driven live card carries the operator-authorization note,
    # stays silent, and its state entry keeps the override provenance.
    with tempfile.TemporaryDirectory() as tmp:
        def make(now, items):
            ctx = make_ctx(Path(tmp) / "state.json", items={"endfield": list(items)}, now=now,
                           ONLY="maintenance", MAINTENANCE_ENABLED="1", MAINTENANCE_GAMES="endfield",
                           DISCORD_WEBHOOK_MAINTENANCE_ENDFIELD=HOOK)
            ctx.games = [game]
            ctx.overrides["endfield"] = override["endfield"]
            return ctx
        ctx = make(start - 3600, [post])
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="pre")])
        ctx.state.schedule_records("endfield")[f"name:{name}"] = {
            "status": "posted", "data": {"version": f"name:{name}", "maint_start_ts": start,
                                         "maint_end_ts": end, "images": []},
            "prov": {"maint_start_ts": [50, 1], "maint_end_ts": [50, 1]}}
        asyncio.run(maintenance.run(ctx))
        ctx.state.save()
        ctx = make(start + 60, [post])
        ctx.webhook = ScriptedWebhook([], [SendResult(True, 200, message_id="maint")])
        asyncio.run(maintenance.run(ctx))
        ctx.state.save()
        ctx = make(end + 1260, [post])
        # The reviewed clip's observation instant is now inside the late-media
        # window: the media-less maintenance card first upgrades to it in place,
        # then Servers Live posts as its own message on the authorization.
        ctx.webhook = ScriptedWebhook([SendResult(True, 204)],
                                      [SendResult(True, 200, message_id="live")])
        asyncio.run(maintenance.run(ctx))
        assert not ctx.errors and not ctx.warnings and len(ctx.webhook.sends) == 1
        rendered = json.dumps(ctx.webhook.sends[0], ensure_ascii=False)
        assert "Servers Live" in rendered and "Reviewed reopening confirmed by the operator" in rendered
        assert "official completion post" not in rendered
        assert ctx.webhook.sends[0]["allowed_mentions"] == {"parse": []}
        # The reviewed reopening IS the scheduled end: no End-Time correction.
        assert len(ctx.webhook.edits) == 1 and ctx.webhook.edits[0][1]["components"] is not None
        entry = ctx.state.maintenance_record("endfield")["versions"][f"name:{name}"]["live"]
        assert entry["status"] == "posted" and entry.get("provenance") == "override"
        assert entry.get("observed_source") == "reviewed operator authorization"



def test_silver_published_preload_availability_is_not_an_exact_clock_or_maintenance():
    from test_smoke import HOOK, make_ctx

    from gamexpress.config import load_overrides
    from gamexpress.timeparse import find_datetimes

    capture = json.loads((ROOT / "tests/fixtures/silverpalace/launch_predownload_2131214891998761461.json").read_text())
    capture.pop("_provenance")
    post = Item(**capture)
    game = GAMES["silverpalace"]
    opening = ts("2026-12-14T03:00:00")
    # The published launch clock IS readable, but is neither downtime nor a preload clock.
    assert {d.ts for d in find_datetimes(post.full, post.published_ts)} == {opening}
    fields = schedule.extract_maintenance(post)
    assert not {"preinstall_ts", "maint_start_ts", "maint_end_ts", "maint_completed_ts"} & fields.keys()
    assert schedule.extract(game, post) is None
    # Exercise both actual consumers with fake routes/state: no fresh card and no silent edit
    # to an established launch preview just because this notice was published.
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", items={game.key: [post]}, now=post.published_ts + 60,
                       DISCORD_WEBHOOK_SCHEDULE=HOOK, MAINTENANCE_GAMES=game.key,
                       DISCORD_WEBHOOK_MAINTENANCE_SILVERPALACE=HOOK)
        ctx.games = [game]
        ctx.overrides = load_overrides()  # include the reviewed artwork, not an empty override table
        rec = {"message_id": "123456789012345678", "status": "posted",
               "data": {"version": schedule.SILVER_LAUNCH_ID, "program_ts": ts("2026-12-05T11:00:00"),
                        "announcement_locked": True}, "prov": {}}
        ctx.state.schedule_records(game.key)[schedule.SILVER_LAUNCH_ID] = copy.deepcopy(rec)
        assert schedule.version_extracts(ctx, game) == {}
        plans = maintenance.resolve_version_plans(game, ctx.state.schedule_records(game.key), [post], {}, ctx.overrides[game.key], ctx.now)
        assert not any(p.get(k) for p in plans.values()
                       for k in ("preinstall_ts", "maint_start_ts", "maint_end_ts", "live_ts"))
        asyncio.run(schedule.run(ctx))
        asyncio.run(maintenance.run(ctx))
        assert not ctx.webhook.sent
        retained = ctx.state.schedule_records(game.key)[schedule.SILVER_LAUNCH_ID]
        assert retained["message_id"] == rec["message_id"]
        assert retained["data"]["program_ts"] == rec["data"]["program_ts"]
        assert "preinstall_ts" not in retained["data"]


def test_silver_explicit_preload_clock_and_hoyo_availability_are_distinct():
    # Prospective explicit publisher wording is synthetic, not a new historical notice.
    post = item("silverpalace", "Official Launch Version Pre-Download Notice",
                "Pre-download begins on December 11, 2026 at 10:00 (UTC+8).",
                published="2026-12-10T02:00:00")
    fields = schedule.extract_maintenance(post)
    assert fields["preinstall_ts"] == ts("2026-12-11T02:00:00")
    assert "maint_start_ts" not in fields and "maint_end_ts" not in fields
    e = schedule.extract(GAMES["silverpalace"], post)
    assert e and e.fields["preinstall_ts"] == fields["preinstall_ts"]
    schedule.assign_silver_launch_identity(GAMES["silverpalace"], [e])
    assert e.version == schedule.SILVER_LAUNCH_ID
    # HoYoverse publication confirms availability, not the exact opening clock.
    hoyo = item("genshin", "Version 7.3 Pre-Installation Notice",
                "Pre-installation is now available.", published="2026-12-11T02:00:00")
    hoyo_fields = schedule.extract_maintenance(hoyo)
    assert "preinstall_ts" not in hoyo_fields
    assert hoyo_fields["preinstall_announced_ts"] == hoyo.published_ts
    assert hoyo_fields["preinstall_available"] is True


def test_silver_reviewed_artwork_selection_is_hashed_and_launch_scoped():
    from gamexpress.config import load_overrides
    from gamexpress.sources import silver_launcher as silver

    game, version = GAMES["silverpalace"], schedule.SILVER_LAUNCH_ID
    overrides = load_overrides()[game.key]
    now = ts("2026-12-13T00:00:00")
    records = {version: {"data": {"version": version, "program_ts": ts("2026-12-05T11:00:00")}}}
    plans = maintenance.resolve_version_plans(game, records, [], {}, overrides, now)
    plan = plans[version]
    assert not any(plan.get(k) for k in ("preinstall_ts", "maint_start_ts", "maint_end_ts", "live_ts"))
    future = maintenance.resolve_version_plans(game, {"1.1": {"data": {"version": "1.1"}}}, [], {}, overrides, now)
    assert "launch_image" not in future["1.1"]["override"]
    assert "1.0" not in plans  # no duplicate numeric delivery identity

    class Fetcher:
        def __init__(self):
            self.calls, self.good = [], True
        async def verify_silver_launch_image(self, url, digest):
            self.calls.append((url, digest))
            return self.good
        async def verify_media(self, url):
            raise AssertionError("reviewed mirror must never use a generic media probe")

    async def check():
        fetcher = Fetcher()
        ctx = types.SimpleNamespace(fetcher=fetcher, now=now, versions={})
        state, cache = {}, {}
        chosen = await maintenance.resolve_launch_media(ctx, game, version, plan, state,
                            basic_info={}, program_pins={}, verified_cache=cache)
        assert chosen == (2, silver.OFFICIAL_LAUNCH_IMAGE)
        assert fetcher.calls == [(silver.OFFICIAL_LAUNCH_IMAGE, silver.OFFICIAL_LAUNCH_IMAGE_SHA256)]
        assert state["launch_media"]["version"] == version
        assert state["launch_media"]["artwork_meta"]["hash"] == silver.OFFICIAL_LAUNCH_IMAGE_SHA256
        payload = cards.maintenance_payload(game, version, "preload", start_ts=now, media_url=chosen[1])
        assert silver.OFFICIAL_LAUNCH_IMAGE in json.dumps(payload, ensure_ascii=False) and "1.0" in json.dumps(payload)
        assert not cards.validate_payload(payload)
        # Cache is digest-keyed; a repeated selection in this run makes no second GET.
        assert await maintenance.resolve_launch_media(ctx, game, version, plan, state,
                       basic_info={}, program_pins={}, verified_cache=cache) == chosen
        assert len(fetcher.calls) == 1
        # Reverify on a new run. Changed bytes omit art, not a permissive probe or new URL.
        fetcher.good = False
        assert await maintenance.resolve_launch_media(ctx, game, version, plan, state,
                       basic_info={}, program_pins={}, verified_cache={}) == (5, None)
        assert len(fetcher.calls) == 2
        assert await maintenance.resolve_launch_media(ctx, game, "1.1", future["1.1"], {},
                       basic_info={}, program_pins={}) == (5, None)
        assert len(fetcher.calls) == 2
    asyncio.run(check())


def test_silver_reviewed_image_policy_and_shared_bounded_verifier():
    from gamexpress.http import Fetcher
    from gamexpress.sources import silver_launcher as silver

    async def check():
        fetcher = Fetcher(None)
        # Byte/transport checks are the same implementation exercised with real
        # chunked responses by test_nte_still_full_hash_and_transport_rejection.
        with patch.object(fetcher, "_verify_wallpaper_image", new=AsyncMock(return_value=True)) as verify:
            assert await fetcher.verify_silver_launch_image(silver.LAUNCH_IMAGE, silver.LAUNCH_IMAGE_SHA256)
            verify.assert_awaited_once_with(silver.LAUNCH_IMAGE, silver.LAUNCH_IMAGE_SHA256, "silver-reviewed-image")
            for url, digest in ((silver.LAUNCH_IMAGE, "0" * 64),
                                (silver.LAUNCH_IMAGE + "&x=1", silver.LAUNCH_IMAGE_SHA256),
                                (silver.LAUNCH_IMAGE.replace("peebify.net", "evil.test"), silver.LAUNCH_IMAGE_SHA256),
                                (silver.LAUNCH_IMAGE.replace("static_0", "static_1"), silver.LAUNCH_IMAGE_SHA256),
                                (silver.LAUNCH_IMAGE.replace("https:", "http:"), silver.LAUNCH_IMAGE_SHA256)):
                assert not await fetcher.verify_silver_launch_image(url, digest)
                assert not await maintenance._verify_launch_artwork(fetcher, url, 1, expected_sha256=digest)
            assert verify.await_count == 1
    asyncio.run(check())


def test_silver_partial_launch_roster_uses_reviewed_source_without_clock_inference():
    from test_smoke import HOOK, make_ctx

    from gamexpress.config import load_overrides
    from gamexpress.discord import webhook_fingerprint

    capture = json.loads((ROOT / "tests/fixtures/silverpalace/launch_banner_2131573504407445816.json").read_text())
    post = item("silverpalace", capture["title"], capture["text"], published="2026-12-12T02:15:00")
    fields = schedule.extract_banner(post)
    game, version = GAMES["silverpalace"], schedule.SILVER_LAUNCH_ID
    overrides = load_overrides()
    roster = overrides[game.key][version]["banners"]
    assert roster == {"phase1": fields["banner_five"], "phase1_4": fields["banner_four"]}
    assert roster == {"phase1": ["Cinderella"], "phase1_4": ["Bentham", "Argos", "Firtho"]}
    assert fields["banner_phase"] is None and "banner_start_ts" not in fields
    assert "From server launch until" in post.full  # reviewed first-banner association, not a parser's guess
    assert capture["_provenance"]["url"] in overrides[game.key][version]["_why"]
    now = ts("2026-12-13T00:00:00")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        ctx = make_ctx(path, now=now, overrides=overrides, DISCORD_WEBHOOK_SCHEDULE=HOOK)
        ctx.games = [game]
        data = {"version": version, "version_name": "Burned to Cinders",
                "program_ts": ts("2026-12-05T11:00:00"), "program_seen": True,
                "announcement_locked": True, "title_url": "https://x.com/SilverPalace_EN/status/2126511416332943639",
                "images": ["https://s.elementagames.com/retained.png"]}
        previous = replace(game, card=replace(game.card, show_banners=False))
        record = {"status": "posted", "message_id": "123456789012345678", "data": data, "prov": {},
                  "webhook_fp": webhook_fingerprint(HOOK), "payload_hash": schedule.stable_hash(
                      schedule.schedule_payload(previous, data, ctx.settings, ctx.settings.ping("schedule", game.key))["components"])}
        ctx.state.schedule_records(game.key)[version] = record
        ctx.state.mark_bootstrapped("schedule", game.key)
        asyncio.run(schedule.run(ctx))
        assert not ctx.errors and not ctx.warnings
        assert len(ctx.webhook.sent) == 1 and ctx.webhook.sent[0]["method"] == "PATCH"
        outgoing = ctx.webhook.sent[0]["payload"]
        text = json.dumps(outgoing, ensure_ascii=False)
        assert "Phase I: Cinderella" in text and "Bentham, Argos, Firtho" in text
        assert "Phase II: TBA" in text and "Red Rose" not in text
        assert "2027" not in text  # server-local end was not converted or rendered
        assert data["title_url"] in text and data["images"][0] in text
        assert not cards.validate_payload(outgoing)
        assert record["message_id"] == "123456789012345678"
        assert record["data"]["program_ts"] == data["program_ts"]
        assert not any(record["data"].get(k) for k in ("preinstall_ts", "maint_start_ts", "maint_end_ts"))
        assert "1.0" not in ctx.state.schedule_records(game.key)
        assert ctx.state.save()
        ctx.webhook.sent.clear()
        asyncio.run(schedule.run(ctx))
        assert not ctx.webhook.sent  # idempotent, zero new source reads (fetcher is None)
        future = schedule.merge(game, "1.1", [], {}, {}, {}, now)
        assert not future.get("banners")  # no inherited launch roster


def test_silver_regional_notice_research_does_not_invent_feature4_milestones():
    """Archived English notices are not a maintenance/live contract (no network/send).

    pushTime below is a simulated Item timestamp for a negative planner experiment,
    NOT an approved production mapping of notice display time to publication.
    """
    from gamexpress.textutil import html_to_text

    raw = (ROOT / "tests/fixtures/silverpalace/feature4_notice_projection.json").read_text()
    capture = json.loads(raw)
    game = GAMES["silverpalace"]
    for region, data in capture["regions"].items():
        items = []
        for row in data["response"]["ret"]["data"]:
            en = row["contentList"][0]
            text, links, images = html_to_text(en["noticeContent"])
            items.append(Item(source="silverpalace", game="silverpalace", id=str(row["noticeId"]),
                              url=f"https://pd-release-{region.lower()}-notice.silverpalacegame.com/1.0/Release",
                              title=en["shortTitle"], text=text, published_ts=row["pushTime"] // 1000,
                              links=links, images=images, official=True))
        # Both the release metadata and mutable notice display clocks must not
        # become an unsolicited historical preload/maintenance/live plan.
        plans = maintenance.resolve_version_plans(game, {}, items, {}, {}, 1797287100)
        assert plans == {}, (region, plans)
    assert json.loads(raw) == capture


def test_silver_stabiliser_gift_and_new_template_do_not_authorize_feature4():
    """Real archived gift dates/UI revisions must not become downtime or phases.

    Display pushTime is used as a simulated publication epoch only for this
    negative experiment, not proposed as a production timestamp contract.
    """
    from test_smoke import HOOK, make_ctx

    from gamexpress.sources import silver_launcher
    from gamexpress.textutil import html_to_text

    capture = json.loads((ROOT / "tests/fixtures/silverpalace/feature4_stabiliser_template_projection.json").read_text())
    row, template = capture["notice"], capture["template"]
    en = row["contentList"][0]
    text, links, images = html_to_text(en["noticeContent"])
    game = GAMES["silverpalace"]
    item = Item(source="silverpalace", game=game.key, id="580",
                url="https://pd-release-asia-notice.silverpalacegame.com/1.0/Release",
                title=en["shortTitle"], text=text, published_ts=row["pushTime"] // 1000,
                links=links, images=images, official=True)
    assert "until the commencement of version update maintenance" in item.full
    assert "2027/01/25" in item.full
    assert schedule.extract(game, item) is None
    assert not {"preinstall_ts", "maint_start_ts", "maint_end_ts", "maint_completed_ts"} & schedule.extract_maintenance(item).keys()
    assert not schedule.maintenance_completed(item)
    assert template["templateVersion"] == "v20261216001" and capture["client_build"] == "1.0.1.0"
    assert not silver_launcher.valid_reviewed_image(template["cdnPath"], template["zipMd5"])
    assert not silver_launcher.valid_reviewed_image(template["cdnPath"], template["manifestJsonHash"])
    for version_info in ({}, {"live": "1.0"}):
        for now in (item.published_ts + 60, row["endTime"] // 1000):
            plans = maintenance.resolve_version_plans(game, {}, [item], version_info, {}, now)
            assert "1.1" not in plans  # package/UI revisions do not name a content update
            assert not any(p.get(k) for p in plans.values()
                           for k in ("preinstall_ts", "maint_start_ts", "maint_end_ts", "live_ts"))
    with tempfile.TemporaryDirectory() as tmp:
        ctx = make_ctx(Path(tmp) / "state.json", items={game.key: [item]}, now=item.published_ts + 60,
                       ONLY="maintenance", MAINTENANCE_GAMES=game.key,
                       DISCORD_WEBHOOK_MAINTENANCE_SILVERPALACE=HOOK)
        ctx.games, ctx.versions = [game], {game.key: {"live": "1.0"}}
        for _ in range(2):
            asyncio.run(maintenance.run(ctx))
            assert not ctx.errors and not ctx.webhook.sent
            ctx.state.save()
            ctx.state = type(ctx.state).load(ctx.state.path)
        assert not ctx.state.maintenance_record(game.key).get("observed_background_posts")


def test_silver_owner_template_separates_main_launch_art_from_promotional_carousel():
    from gamexpress.sources import silver_launcher

    capture = json.loads((ROOT / "tests/fixtures/silverpalace/template15_owner_manifest_projection.json").read_text())
    assert (capture["schemaVersion"], capture["templateId"], capture["version"]) == (2, 15, "v20261216001")
    modules = capture["modules"]
    assert len(modules["mainThumbnail"]) == 1 and len(modules["carousel"]) == 7
    main = modules["mainThumbnail"][0]
    image = main["langs"]["en_US"]
    assert main["slotId"] == 244
    assert image["local"] == "localization/en_US/assets/OB启动器底图-2560X1440_EN.jpg"
    assert image["hash"] == "00603ea1d30893eab18c657b520b509e05523e10e7556123092ca84e7433a5c2"
    # Owner-reviewed mapping is allowed, but admission still verifies actual bytes.
    assert silver_launcher.valid_reviewed_image(image["cdn"], image["hash"])
    for slot in modules["carousel"]:
        promo = slot["langs"]["en_US"]["image"]
        assert "/carousel/" in promo["local"]
        assert promo["hash"] != image["hash"] and slot["slotId"] != main["slotId"]
        assert not silver_launcher.valid_reviewed_image(promo["cdn"], promo["hash"])
    assert silver_launcher.valid_reviewed_image(silver_launcher.LAUNCH_IMAGE, silver_launcher.LAUNCH_IMAGE_SHA256)


def test_silver_official_launch_image_exact_policy_and_full_byte_transport():
    import hashlib

    import gamexpress.http as http
    from gamexpress.sources import silver_launcher as silver

    url, digest = silver.OFFICIAL_LAUNCH_IMAGE, silver.OFFICIAL_LAUNCH_IMAGE_SHA256
    async def policy():
        fetcher = http.Fetcher(None)
        with patch.object(fetcher, "_verify_wallpaper_image", new=AsyncMock(return_value=True)) as full:
            assert await fetcher.verify_silver_launch_image(url, digest)
            full.assert_awaited_once_with(url, digest, "silver-reviewed-image")
            for bad, sha in ((url, ""), (url, "0" * 64), (url, silver.LAUNCH_IMAGE_SHA256),
                             (url + "?x=1", digest), (url + "#x", digest),
                             (url.replace("_EN.jpg", "_JP.jpg"), digest),
                             (url.replace("https:", "http:"), digest),
                             (url.replace("p7m2vn8h.elementagames.com", "evil.test"), digest),
                             (url.replace("https://", "https://user@"), digest)):
                assert not await fetcher.verify_silver_launch_image(bad, sha)
            # Unknown official-host media must not fall through a generic URL probe.
            fetcher.verify_media = AsyncMock(side_effect=AssertionError("generic bypass"))
            assert not await maintenance._verify_launch_artwork(fetcher, url + "?x=1", 1, expected_sha256=digest)
            assert not await maintenance._verify_launch_artwork(fetcher, url, 1, expected_sha256="0" * 64)
            assert not await maintenance._verify_launch_artwork(fetcher, "https://[malformed/", 1, expected_sha256=digest)
            assert full.await_count == 1
    asyncio.run(policy())
    # Synthetic transport bytes exercise the real bounded verifier. This is not
    # an assertion that these bytes/hash are the production JPG or its manifest.
    body = b"\xff\xd8\xff" + b"synthetic jpeg signature test" * 4
    synthetic_digest = hashlib.sha256(body).hexdigest()
    class Response:
        def __init__(self, data=body, status=200, mime="image/jpeg", encoding="identity", length=None):
            self.body, self.status, self.content = data, status, self
            self.headers = {"Content-Type": mime, "Content-Encoding": encoding,
                            "Content-Length": str(len(data) if length is None else length)}
        async def __aenter__(self): return self
        async def __aexit__(self, *_): return False
        async def iter_chunked(self, _):
            yield self.body[:2]
            yield self.body[2:]
    class Session:
        def __init__(self): self.response = Response()
        def get(self, target, **kw):
            assert target == url and kw["allow_redirects"] is False
            assert kw["headers"]["Accept-Encoding"] == "identity" and kw["timeout"].total == 30
            return self.response
    async def transport():
        session = Session()
        fetcher = http.Fetcher(session)
        with patch.dict(silver.REVIEWED_IMAGES, {url: synthetic_digest}):
            assert await fetcher.verify_silver_launch_image(url, synthetic_digest)
            for response in (Response(data=body + b"changed"), Response(status=302), Response(status=404),
                             Response(mime="text/html"), Response(encoding="gzip"),
                             Response(length=http.MAX_BYTES + 1), Response(data=b"not an image"),
                             Response(length=len(body) + 1)):
                session.response = response
                assert not await fetcher.verify_silver_launch_image(url, synthetic_digest)
    asyncio.run(transport())


def test_silver_launch_alias_preserves_locked_mirror_and_deduplicates_kv():
    from gamexpress import launch_kv
    from gamexpress.config import load_overrides
    from gamexpress.sources import silver_launcher as silver

    feed = json.loads((ROOT / "tests/fixtures/silverpalace/peebify_launch_still_projection.json").read_text())["response"]
    assert feed["backgroundFileType"] == "image" and len(feed["backgrounds"]) == 1
    assert feed["backgrounds"][0]["backgroundFileType"] == "image"
    assert silver.valid_reviewed_image(feed["backgroundFile"], feed["backgroundFileHash"])
    game, version = GAMES["silverpalace"], schedule.SILVER_LAUNCH_ID
    override = load_overrides()[game.key][version]
    plan = {"override": override}
    async def check():
        fetcher = types.SimpleNamespace(verify_silver_launch_image=AsyncMock(return_value=True), media_prefixes={})
        ctx = types.SimpleNamespace(fetcher=fetcher, now=ts("2026-12-16T12:30:00"), versions={})
        state = {"launch_media": {"version": version, "locked": True,
                  "artwork": silver.LAUNCH_IMAGE, "artwork_meta": {"hash": silver.LAUNCH_IMAGE_SHA256}}}
        snapshot = copy.deepcopy(state)
        chosen = await maintenance.resolve_launch_media(ctx, game, version, plan, state,
                      basic_info={}, program_pins={}, verified_cache={})
        assert chosen == (2, silver.LAUNCH_IMAGE) and state == snapshot
        for primary, expected in ((silver.LAUNCH_IMAGE, silver.LAUNCH_IMAGE),
                                  (silver.OFFICIAL_LAUNCH_IMAGE, silver.OFFICIAL_LAUNCH_IMAGE),
                                  (None, silver.OFFICIAL_LAUNCH_IMAGE)):
            companions = await launch_kv.select(ctx, game, version, plan, primary, None,
                                  basic_info={}, versions_state={}, cache={})
            assert companions == [expected]
            payload = cards.maintenance_payload(game, version, "preload", start_ts=ctx.now,
                                                media_url=primary, kv_media_urls=companions)
            galleries = [c for c in payload["components"][0]["components"] if c["type"] == 12]
            assert sum(len(g["items"]) for g in galleries) == 1
            assert not cards.validate_payload(payload)
        assert await launch_kv.select(ctx, game, version, plan, None, None,
                      basic_info={}, versions_state={}, cache={}, retained=[silver.LAUNCH_IMAGE]) == [silver.LAUNCH_IMAGE]
        # A failed byte/hash check supplies no companion, not a generic fallback.
        fetcher.verify_silver_launch_image.return_value = False
        assert await launch_kv.select(ctx, game, version, plan, None, None,
                                     basic_info={}, versions_state={}, cache={}) == []
        future_plan = {"override": load_overrides()[game.key].get("1.1", {})}
        assert await launch_kv.select(ctx, game, "1.1", future_plan, None, None,
                                     basic_info={}, versions_state={}, cache={}) == []
    asyncio.run(check())


if __name__ == "__main__":
    for name, fn in sorted(globals().copy().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
