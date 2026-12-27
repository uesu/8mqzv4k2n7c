"""Devvit relay intake reader (2026-11-02) — offline, no network, no secrets.

Run:  python tests/test_reddit_intake.py     (CI runs it next to test_smoke.py)

Records below are the first live relay records (owner screenshots, 2026-11-02 PHT):
1xlhem9 (gallery, x.com link with `\\_` escapes), 1xli6di (video + poster, truncated body),
1xlh3fw (text post with inline preview.redd.it images), 1xlkfrm (YouTube link post),
1xljyzj (.gif) and the leak-sub record 1xliq84 the old chain posted at 08:20 after the relay had
it at 08:15.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gamexpress import http  # noqa: E402
from gamexpress.config import Game, Settings, load_games, load_settings  # noqa: E402
from gamexpress.http import Fetcher, SourceHealth  # noqa: E402
from gamexpress.sources import reddit_intake as ri  # noqa: E402
from gamexpress.sources.reddit import RedditClient, _is_official_subreddit_post  # noqa: E402
from gamexpress.sources.twitter import XClient  # noqa: E402

NOW = 1_793_583_400.0  # 2026-11-02 00:16:40Z, right after the screenshots


def _fence(rec: dict) -> str:
    return "```json\n" + json.dumps(rec, ensure_ascii=False) + "\n```"


def _rec(**kw) -> dict:
    base = {"v": 1, "id": "1xliq84", "sub": "Zenlesszonezeroleaks_",
            "title": "[3.4.2 Beta] Sunbringers' Form Selection Menu",
            "permalink": "/r/Zenlesszonezeroleaks_/comments/1xliq84/342_beta_sunbringers_form_selection_menu/",
            "url": "https://i.redd.it/rd8d9f59d3zh1.png", "created": 1793578392, "author": "adrigamer2950",
            "flair": "Reliable", "distinguished": None, "spoiler": False, "nsfw": False, "score": 20,
            "comments": 3, "removed": None, "xpost": None,
            "media": ["https://preview.redd.it/rd8d9f59d3zh1.png?auto=webp&s=75101ea0f3f82e170c0b2c483a92efd9160720dc"],
            "body": "yea, we'll be able to switch to any sunbringer in the overworld.", "bodyTruncated": False}
    base.update(kw)
    return base


def _msgs(records: list[dict], ages: list[int], noise: int = 0) -> list[dict]:
    out = [{"id": str(ri.snowflake_from_epoch(NOW - age)), "content": _fence(r)} for r, age in zip(records, ages)]
    out += [{"id": str(ri.snowflake_from_epoch(NOW - 3 - i)), "content": f"wick: member joined #{i}"}
            for i in range(noise)]
    return out


class _Fetcher:
    """Stands in for `Fetcher`: serves Discord pages newest-first, honours `before`."""

    def __init__(self, messages: list[dict] | None = None, fail: str | None = None,
                 files: dict[str, object] | None = None) -> None:
        self.messages = messages or []
        self.fail = fail
        self.files = files or {}          # 0.0.7: record.json attachments by CDN URL
        self.calls: list[tuple[str, dict, dict]] = []
        self.cdn_calls: list[str] = []
        self.health: dict[str, SourceHealth] = {}

    async def get_json(self, url, *, source, headers=None, params=None, retries=2, timeout=None):
        if source == "intake-cdn":
            self.cdn_calls.append(url)
            assert "Authorization" not in (headers or {}), "the bot token never goes to the CDN"
            return self.files.get(url)
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        if self.fail:
            self.health[source] = SourceHealth(fail=1, last_error=self.fail)
            return None
        before = (params or {}).get("before")
        page = [m for m in self.messages if before is None or int(m["id"]) < int(before)]
        page.sort(key=lambda m: int(m["id"]), reverse=True)
        return page[:100]

    async def get_text(self, url, **kw):  # the old chain must never be reached in relay mode
        self.calls.append((url, {}, {}))
        return None


def _settings(**kw) -> Settings:
    # Compatibility tests explicitly enable the retained legacy engine; runtime defaults off.
    s = load_settings({"REDDIT_LEGACY_ENABLED": "on", "DISCORD_BOT_TOKEN": "tok", "INTAKE_CHANNEL_ID": "1296308518470549606", **kw})
    return s


def _run(coro):
    return asyncio.run(coro)


def test_legacy_default_off_never_fetches_old_endpoints_with_or_without_quiet_flag():
    for mode in ('primary', 'shadow', 'off'):
        for quiet in ('', '0', '1'):
            for status in ('ok', 'empty', 'stale', 'error', 'unconfigured', 'off'):
                f = _Fetcher()
                settings = load_settings({'INTAKE_READER': mode, 'INTAKE_QUIET_TARGETS': quiet,
                                          'REDDIT_FEED_TOKEN': 'fixture',
                                          'REDDIT_INSTANCES': 'https://www.reddit.com,https://redlib.example'})
                assert not settings.reddit_legacy_enabled
                client = RedditClient(f, settings)
                client.intake._result = {'status': status, 'records': [], 'newest_age': None,
                                         'covered': {'sub': False, 'user': False}}
                assert _run(client.subreddit('NevernessToEverness')) is None
                assert _run(client.user('publisher')) is None
                assert _run(client.resolve_post('NevernessToEverness', 'abc123')) is None
                assert _run(client._get_text('https://redlib.example/r/test')) is None
                assert _run(client._get_json('https://arctic.example/api/posts/ids')) is None
                assert not f.calls and not f.cdn_calls
                assert not client.reachable
                summary = client.intake.summary_line()
                assert 'chain used' not in summary and 'old chain decided' not in summary
                if status != 'off':
                    assert 'legacy disabled' in summary


def test_legacy_off_preserves_actual_devvit_records_and_absence_is_unavailable():
    f = _Fetcher(_msgs([_rec(sub='Genshin_Impact', author='publisher')], [60]))
    settings = _settings(REDDIT_LEGACY_ENABLED='off')
    client = RedditClient(f, settings, targets={'sub': ['Genshin_Impact', 'NevernessToEverness']})
    client.intake.now = NOW
    rows = _run(client.subreddit('Genshin_Impact'))
    assert rows and rows[0]['id'] == '1xliq84'
    assert _run(client.subreddit('NevernessToEverness')) is None
    assert 'r/nevernesstoeverness' not in client.reachable
    assert all('discord.com' in call[0] for call in f.calls)
    assert 'deferred (legacy disabled) r/NevernessToEverness' in client.intake.summary_line()
    assert len(f.calls) == 1  # Relay cached once, no first-party/Redlib/proxy/archive follow-up.
    assert load_settings({'GE_VARS_JSON': '{"REDDIT_LEGACY_ENABLED":"on"}'}).reddit_legacy_enabled
    assert not load_settings({'GE_VARS_JSON': '{"REDDIT_LEGACY_ENABLED":"off"}'}).reddit_legacy_enabled


def test_settings_defaults_and_env_wiring():
    s = load_settings({})
    assert (s.intake_reader, s.discord_bot_token, s.intake_channel_id) == ("primary", "", "")
    assert (s.intake_stale_seconds, s.intake_lookback_seconds) == (1800, 21600)
    s = load_settings({"INTAKE_READER": "Shadow", "INTAKE_CHANNEL_ID": " 1296308518470549606 ",
                       "INTAKE_STALE_SECONDS": "600", "INTAKE_LOOKBACK_SECONDS": "7200"})
    assert (s.intake_reader, s.intake_channel_id, s.intake_stale_seconds, s.intake_lookback_seconds) == \
        ("shadow", "1296308518470549606", 600, 7200)
    assert load_settings({"INTAKE_READER": "bogus"}).intake_reader == "primary"
    # INTAKE_QUIET_TARGETS: off unless explicitly switched on (`_bool`: 1/true/yes/on/y)
    assert load_settings({}).intake_quiet_targets is False
    assert load_settings({"INTAKE_QUIET_TARGETS": "1"}).intake_quiet_targets is True
    assert load_settings({"INTAKE_QUIET_TARGETS": "On"}).intake_quiet_targets is True
    assert load_settings({"INTAKE_QUIET_TARGETS": "off"}).intake_quiet_targets is False
    assert load_settings({"INTAKE_QUIET_TARGETS": "0"}).intake_quiet_targets is False
    # GE_SECRETS_JSON / GE_VARS_JSON carry the two settings without any workflow edit
    s = load_settings({"GE_SECRETS_JSON": json.dumps({"DISCORD_BOT_TOKEN": "t"}),
                       "GE_VARS_JSON": json.dumps({"INTAKE_CHANNEL_ID": "1296308518470549606"})})
    assert s.discord_bot_token == "t" and s.intake_channel_id == "1296308518470549606"


def test_record_parsing_and_listing_shape():
    assert ri.parse_intake_record("hello") is None
    assert ri.parse_intake_record(_fence({"v": 2, "id": "abc"})) is None
    assert ri.parse_intake_record(_fence(_rec()))["id"] == "1xliq84"
    e = ri.record_to_entry(_rec())
    assert e["subreddit"] == "Zenlesszonezeroleaks_" and e["author"] == "adrigamer2950" and e["ts"] == 1793578392
    assert e["url"] == "https://www.reddit.com/r/Zenlesszonezeroleaks_/comments/1xliq84/342_beta_sunbringers_form_selection_menu/"
    assert e["images"] == ["https://i.redd.it/rd8d9f59d3zh1.png",
                           "https://preview.redd.it/rd8d9f59d3zh1.png?auto=webp&s=75101ea0f3f82e170c0b2c483a92efd9160720dc"]
    assert e["videos"] == [] and e["links"] == [] and e["comments"] == [] and e["stickied"] is False
    assert e["flair"] == "Reliable" and e["relay"] is True and e["body_truncated"] is False

    # 1xlhem9: gallery + x.com link with markdown escapes inside the bare URL
    gal = ri.record_to_entry(_rec(id="1xlhem9", sub="HonkaiStarRail", url="https://www.reddit.com/gallery/1xlhem9",
                                  permalink="/r/HonkaiStarRail/comments/1xlhem9/mydei_halloween_event_in_china/",
                                  media=["https://preview.redd.it/6ymlc2ap23zh1.jpeg?width=1706&s=b",
                                         "https://preview.redd.it/a5jn0lcp23zh1.jpeg?width=1290&s=d",
                                         "https://preview.redd.it/ks74vkdp23zh1.jpeg?width=2048&s=6"],
                                  body="https://x.com/minmyouk\\_xx/status/2113590961083429023?a=2RST8IJE8ot\\_RtI82vg&s=19"))
    assert len(gal["images"]) == 3 and gal["links"] == ["https://x.com/minmyouk_xx/status/2113590961083429023?a=2RST8IJE8ot_RtI82vg&s=19"]
    assert "minmyouk_xx" in gal["text"] and "\\_" not in gal["text"]

    # 1xli6di: v.redd.it video -> canonical CMAF_720 candidate (the muxed-audio proxy chain takes it
    # from there, as for every JSON/redlib entry); the external poster stays an image; body truncated
    vid = ri.record_to_entry(_rec(id="1xli6di", sub="Genshin_Impact", url="https://v.redd.it/awoc4x5w73zh1",
                                  permalink="/r/Genshin_Impact/comments/1xli6di/i_made_my_very_first_game/",
                                  media=["https://v.redd.it/awoc4x5w73zh1/CMAF_1080.mp4?source=fallback",
                                         "https://external-preview.redd.it/NHhv.png?format=pjpg&auto=webp&s=79d1"],
                                  body="Hi everyone! \\n\\n# How it works\\n\\n\\\\- Pick Pyro", bodyTruncated=True))
    assert vid["videos"] == ["https://v.redd.it/awoc4x5w73zh1/CMAF_720.mp4"]
    assert vid["images"] == ["https://external-preview.redd.it/NHhv.png?format=pjpg&auto=webp&s=79d1"]
    assert vid["links"] == [] and vid["body_truncated"] is True and vid["text"].startswith("Hi everyone!")

    # 1xlh3fw: text post, images pasted inline in the markdown body, media: []
    inl = ri.record_to_entry(_rec(id="1xlh3fw", sub="Genshin_Impact", media=[],
                                  url="https://www.reddit.com/r/Genshin_Impact/comments/1xlh3fw/i_wish/",
                                  permalink="/r/Genshin_Impact/comments/1xlh3fw/i_wish/",
                                  body="https://preview.redd.it/fg9aonrlz2zh1.png?width=1805&s=3f05\n\n"
                                       "https://preview.redd.it/d6jmman303zh1.png?width=1809&s=7efc\n\nhot take"))
    assert inl["images"] == ["https://preview.redd.it/fg9aonrlz2zh1.png?width=1805&s=3f05",
                             "https://preview.redd.it/d6jmman303zh1.png?width=1809&s=7efc"] and inl["links"] == []

    # 1xlkfrm: YouTube link post -> the destination is a link, the poster an image
    yt = ri.record_to_entry(_rec(id="1xlkfrm", sub="Genshin_Impact", url="https://youtu.be/6Lwi4vskUR0?is=N5kYk",
                                 permalink="/r/Genshin_Impact/comments/1xlkfrm/here_is/",
                                 media=["https://external-preview.redd.it/KTTh.jpeg?auto=webp&s=bde7"], body="fun fight"))
    assert yt["links"] == ["https://youtu.be/6Lwi4vskUR0?is=N5kYk"] and len(yt["images"]) == 1

    # 1xljyzj: .gif (i.redd.it destination, preview copy in media[])
    gif = ri.record_to_entry(_rec(id="1xljyzj", sub="ZZZ_Official", url="https://i.redd.it/gf8qf6o1o3zh1.gif",
                                  permalink="/r/ZZZ_Official/comments/1xljyzj/ohhh/",
                                  media=["https://preview.redd.it/gf8qf6o1o3zh1.gif?s=f1d9"], body=""))
    assert gif["images"] == ["https://i.redd.it/gf8qf6o1o3zh1.gif", "https://preview.redd.it/gf8qf6o1o3zh1.gif?s=f1d9"]
    assert gif["links"] == []

    # official-post rule unchanged: flair / distinguished / verified author
    hsr = load_games()["starrail"]
    off = ri.record_to_entry(_rec(id="1xljt2l", sub="HonkaiStarRail", author="Lumpy-Manager8580", flair="Official Media"))
    assert _is_official_subreddit_post(hsr, off)
    assert not _is_official_subreddit_post(hsr, ri.record_to_entry(_rec(id="1xlia06", sub="HonkaiStarRail",
                                                                        author="chunga-bunga69", flair="Meme / Fluff")))
    assert _is_official_subreddit_post(hsr, ri.record_to_entry(_rec(id="1xlzzzz", sub="HonkaiStarRail",
                                                                    author="HonkaiStarRail", flair="")))


def test_reader_statuses_paging_and_shared_channel():
    recs = [_rec(id=f"1xl{i:04d}", created=int(NOW) - 40 - i * 60) for i in range(3)]
    # healthy, with other bots chatting in the same channel: age comes from the newest RECORD
    f = _Fetcher(_msgs(recs, [40, 100, 160], noise=150))
    r = _run(ri.IntakeReader(f, _settings()).fetch(NOW))
    assert r["status"] == "ok" and r["newest_age"] == 40 and r["seen"] == 3 and len(r["records"]) == 3
    assert f.calls[0][0] == f"{ri.INTAKE_API}/channels/1296308518470549606/messages"
    assert f.calls[0][2]["Authorization"] == "Bot tok" and "before" not in f.calls[0][1]
    assert "tok" not in f.calls[0][0] and "tok" not in json.dumps(f.calls[0][1])
    # newest-first paging with `before`, bounded, stops at the lookback cutoff
    many = [_rec(id=f"1xm{i:04d}", created=int(NOW) - 40 - i) for i in range(230)]
    f = _Fetcher(_msgs(many, [40 + i for i in range(230)]))
    r = _run(ri.IntakeReader(f, _settings()).fetch(NOW))
    assert r["status"] == "ok" and len(r["records"]) == 230 and len(f.calls) == 3
    assert int(f.calls[2][1]["before"]) < int(f.calls[1][1]["before"])
    old = _msgs([_rec(id="1xoldd1")], [21600 + 600])
    f = _Fetcher(_msgs(recs, [40, 100, 160]) + old)
    r = _run(ri.IntakeReader(f, _settings()).fetch(NOW))
    assert len(r["records"]) == 3 and len(f.calls) == 1
    # relay silent while other bots chat -> stale; empty content (intent off) -> empty with the hint
    assert _run(ri.IntakeReader(_Fetcher(_msgs(recs, [5000, 5100, 5200], noise=20)), _settings()).fetch(NOW))["status"] == "stale"
    blank = _run(ri.IntakeReader(_Fetcher([{"id": m["id"], "content": ""} for m in _msgs(recs, [40, 100, 160])]),
                                 _settings()).fetch(NOW))
    assert blank["status"] == "empty" and "Message Content Intent" in blank["detail"]
    assert _run(ri.IntakeReader(_Fetcher([]), _settings()).fetch(NOW))["status"] == "empty"
    # HTTP errors map to the owner-readable hints; unconfigured / off never touch the network
    assert _run(ri.IntakeReader(_Fetcher(fail="HTTP 403"), _settings()).fetch(NOW))["status"] == "http_403"
    assert "Read Message History" in _run(ri.IntakeReader(_Fetcher(fail="HTTP 403"), _settings()).fetch(NOW))["detail"]
    f = _Fetcher()
    assert _run(ri.IntakeReader(f, load_settings({})).fetch(NOW))["status"] == "unconfigured" and not f.calls
    f = _Fetcher()
    assert _run(ri.IntakeReader(f, _settings(INTAKE_READER="off")).fetch(NOW))["status"] == "off" and not f.calls
    # a removed record never becomes a listing entry
    gone = _run(ri.IntakeReader(_Fetcher(_msgs([_rec(id="1xgone1", removed="moderator")], [40])), _settings()).fetch(NOW))
    assert gone["records"] == [] and gone["status"] == "ok"


def test_client_serves_relay_first_and_falls_back_per_target():
    recs = [
        _rec(id="1xliq84"),
        _rec(id="1xljt2l", sub="HonkaiStarRail", author="Lumpy-Manager8580", flair="Official Media",
             permalink="/r/HonkaiStarRail/comments/1xljt2l/aha/", created=int(NOW) - 300),
        _rec(id="1xlfast", sub="Genshin_Impact", author="genshinimpact", flair="Official Media",
             permalink="/r/Genshin_Impact/comments/1xlfast/v/", created=int(NOW) - 200,
             title="Version 7.3 Special Program Preview", body="Premieres on 2026-11-20 at 08:00 (UTC-4)!"),
    ]
    f = _Fetcher(_msgs(recs, [60, 300, 200], noise=10))
    s = _settings()
    rc = RedditClient(f, s)  # type: ignore[arg-type]
    rc.intake.now = NOW
    sub = _run(rc.subreddit("HonkaiStarRail"))
    assert sub and [e["id"] for e in sub] == ["1xljt2l"] and "r/honkaistarrail" in rc.reachable
    user = _run(rc.user("genshinimpact"))
    assert user and user[0]["id"] == "1xlfast" and "u/genshinimpact" in rc.reachable
    # one channel read for the whole run, zero redlib / reddit.com requests for served targets
    assert len([c for c in f.calls if "discord.com" in c[0]]) == 1
    assert all("discord.com" in c[0] for c in f.calls)
    # a target without records in the window falls back to the old chain (which the stub fails)
    assert _run(rc.user("AnantaOfficial")) is None
    assert any("discord.com" not in c[0] for c in f.calls)
    assert rc.intake.summary_line().startswith("📡 reddit intake: relay ok — 3 record(s)")
    assert "r/HonkaiStarRail" in rc.intake.summary_line() and "u/genshinimpact" in rc.intake.summary_line()

    # items(): games with a publisher account read `u/<account>`; the relay serves it from the
    # records authored by that account (its subreddit is polled too, so dormant accounts simply
    # have no record and fall back to the old chain exactly as before)
    f5 = _Fetcher(_msgs(recs + [_rec(id="1xlhsr1", sub="HonkaiStarRail", author="HonkaiStarRail",
                                     flair="Official Media", permalink="/r/HonkaiStarRail/comments/1xlhsr1/v/",
                                     created=int(NOW) - 120, title="Version 3.9 Special Program Preview")],
                        [60, 300, 200, 120]))
    rc5 = RedditClient(f5, _settings())  # type: ignore[arg-type]
    rc5.intake.now = NOW
    items = _run(rc5.items(load_games()["starrail"], lambda text: True, int(NOW) - 3600))
    assert [it.id for it in items] == ["1xlhsr1"] and items[0].official is True and items[0].source == "reddit"
    assert items[0].title == "Version 3.9 Special Program Preview" and items[0].author == "HonkaiStarRail"
    assert all("discord.com" in c[0] for c in f5.calls)   # zero redlib requests
    # WuWa has no publisher account: the subreddit listing + flair rule, served by the relay
    f6 = _Fetcher(_msgs([_rec(id="1xlwuwa", sub="WutheringWaves", author="WutheringWavesMod", flair="Official News",
                              permalink="/r/WutheringWaves/comments/1xlwuwa/v/", created=int(NOW) - 90,
                              title="Version 3.2 Special Broadcast")], [90]))
    rc6 = RedditClient(f6, _settings())  # type: ignore[arg-type]
    rc6.intake.now = NOW
    wuwa = _run(rc6.items(load_games()["wuwa"], lambda text: True, int(NOW) - 3600))
    assert [it.id for it in wuwa] == ["1xlwuwa"] and wuwa[0].official is True

    # shadow: reads, logs, but the old chain decides
    f2 = _Fetcher(_msgs(recs, [60, 300, 200]))
    rc2 = RedditClient(f2, _settings(INTAKE_READER="shadow"))  # type: ignore[arg-type]
    rc2.intake.now = NOW
    assert _run(rc2.subreddit("HonkaiStarRail")) is None
    assert "shadow" in rc2.intake.summary_line()
    # stale relay -> old chain, summary says why
    f3 = _Fetcher(_msgs(recs, [5000, 5300, 5200]))
    rc3 = RedditClient(f3, _settings())  # type: ignore[arg-type]
    rc3.intake.now = NOW
    assert _run(rc3.subreddit("HonkaiStarRail")) is None
    assert rc3.intake.summary_line().startswith("📡 reddit intake: relay stale")
    # unconfigured: identical to before the round — no Discord call, old chain, one summary line
    f4 = _Fetcher()
    rc4 = RedditClient(f4, load_settings({}))  # type: ignore[arg-type]
    assert _run(rc4.subreddit("HonkaiStarRail")) is None
    assert not any("discord.com" in c[0] for c in f4.calls)
    assert "unconfigured" in rc4.intake.summary_line()


def test_quiet_targets_skip_the_fleet_only_for_a_kind_the_relay_lists():
    """`INTAKE_QUIET_TARGETS=1`: a covered relay answers `[]` ("no new post") instead of `None`."""
    recs = [
        _rec(id="1xlhsr1", sub="HonkaiStarRail", author="HonkaiStarRail", flair="Official Media",
             permalink="/r/HonkaiStarRail/comments/1xlhsr1/v/", created=int(NOW) - 120,
             title="Version 3.9 Special Program Preview"),
    ]
    want = {"sub": ["HonkaiStarRail", "AnantaOfficial"], "user": ["HonkaiStarRail", "AnantaOfficial"]}

    # 1. the covered subreddit is served; the same kind without a record is quiet, no fleet request
    f = _Fetcher(_msgs(recs, [120]))
    rc = RedditClient(f, _settings(INTAKE_QUIET_TARGETS="1"), targets=want)  # type: ignore[arg-type]
    rc.intake.now = NOW
    assert [e["id"] for e in _run(rc.subreddit("HonkaiStarRail")) or []] == ["1xlhsr1"]
    assert _run(rc.subreddit("AnantaOfficial")) == []
    assert "r/anantaofficial" in rc.reachable          # quiet is reachable, not unavailable
    assert all("discord.com" in c[0] for c in f.calls)  # zero redlib / reddit.com requests
    assert _run(rc.community_codes("AnantaOfficial")) == []   # "no codes", never "unavailable"
    line = rc.intake.summary_line()
    assert "served r/HonkaiStarRail" in line and "quiet (no new post) r/AnantaOfficial" in line

    # 2. a user target is trusted only once the relay lists an ACCOUNT -> per-kind coverage
    f2 = _Fetcher(_msgs(recs, [120]))
    rc2 = RedditClient(f2, _settings(INTAKE_QUIET_TARGETS="1"),  # type: ignore[arg-type]
                       targets={"sub": ["HonkaiStarRail"], "user": ["AnantaOfficial"]})
    rc2.intake.now = NOW
    assert _run(rc2.subreddit("HonkaiStarRail")) is not None
    assert _run(rc2.user("AnantaOfficial")) is None            # no account listed -> old chain
    assert any("discord.com" not in c[0] for c in f2.calls)
    assert "quiet" not in rc2.intake.summary_line()

    # 3. default off, shadow, off, stale and a reader without targets all keep the per-target
    #    fallback exactly as before (the stub fleet fails, so the answer is None either way)
    for kw, targets in [({"INTAKE_QUIET_TARGETS": ""}, want),                        # default: off
                        ({"INTAKE_QUIET_TARGETS": "1", "INTAKE_READER": "shadow"}, want),
                        ({"INTAKE_QUIET_TARGETS": "1", "INTAKE_READER": "off"}, want),
                        ({"INTAKE_QUIET_TARGETS": "1"}, None)]:                      # no targets known
        settings = _settings(**kw)
        fx = _Fetcher(_msgs(recs, [120]))
        rcx = RedditClient(fx, settings, targets=targets)  # type: ignore[arg-type]
        rcx.intake.now = NOW
        assert _run(rcx.subreddit("AnantaOfficial")) is None, (kw, targets)
        assert any("discord.com" not in c[0] for c in fx.calls), (kw, targets)
    fs = _Fetcher(_msgs(recs, [5000]))            # stale relay: not a listing, quiet or not
    rcs = RedditClient(fs, _settings(INTAKE_QUIET_TARGETS="1"), targets=want)  # type: ignore[arg-type]
    rcs.intake.now = NOW
    assert _run(rcs.subreddit("AnantaOfficial")) is None
    assert rcs.intake.summary_line().startswith("📡 reddit intake: relay stale")


def test_quiet_trusts_a_relay_that_only_removed_a_post():
    """A removed post is still proof the relay polls that subreddit: quiet, not "fetch it again"."""
    recs = [_rec(id="1xgone3", sub="AnantaOfficial", removed="moderator")]
    f = _Fetcher(_msgs(recs, [30]))
    rc = RedditClient(f, _settings(INTAKE_QUIET_TARGETS="1"),  # type: ignore[arg-type]
                      targets={"sub": ["AnantaOfficial"], "user": []})
    rc.intake.now = NOW
    assert _run(rc.subreddit("AnantaOfficial")) == []
    assert all("discord.com" in c[0] for c in f.calls)
    # targets are normalised (case / padding) and absent targets cover nothing
    reader = ri.IntakeReader(_Fetcher(), _settings(INTAKE_QUIET_TARGETS="1"),  # type: ignore[arg-type]
                             {"sub": [" AnantaOfficial "], "user": ["", "  "]})
    assert reader._targets() == {"sub": {"anantaofficial"}, "user": set()}
    assert reader._coverage([(_rec(sub="anantaofficial", removed="moderator"), {})]) == \
        {"sub": True, "user": False}
    assert reader._coverage([]) == {"sub": False, "user": False}


def test_quiet_scope_is_game_express_only_and_leak_traffic_proves_nothing():
    """The shared relay also carries News-Express leak subs (PRs #100/#107); a `*_Leaks` record
    must never make a Game-Express target look quiet."""
    leak = [_rec(id="1xleak01", sub="Genshin_Impact_Leaks", author="leaker",
                 permalink="/r/Genshin_Impact_Leaks/comments/1xleak01/x/", created=int(NOW) - 60)]
    want = {"sub": ["Genshin_Impact", "AnantaOfficial"], "user": ["genshinimpact"]}

    f = _Fetcher(_msgs(leak, [60]))
    rc = RedditClient(f, _settings(INTAKE_QUIET_TARGETS="1"), targets=want)  # type: ignore[arg-type]
    rc.intake.now = NOW
    assert _run(rc.subreddit("AnantaOfficial")) is None      # leak record grants no coverage
    assert any("discord.com" not in c[0] for c in f.calls)
    assert "quiet" not in rc.intake.summary_line()

    # inside the engine's own scope it is trusted
    f2 = _Fetcher(_msgs(leak + [_rec(id="1xoff01", sub="Genshin_Impact", author="genshinimpact",
                                     permalink="/r/Genshin_Impact/comments/1xoff01/x/",
                                     created=int(NOW) - 120)], [60, 120]))
    rc2 = RedditClient(f2, _settings(INTAKE_QUIET_TARGETS="1"), targets=want)  # type: ignore[arg-type]
    rc2.intake.now = NOW
    assert [e["id"] for e in _run(rc2.subreddit("Genshin_Impact")) or []] == ["1xoff01"]
    assert _run(rc2.subreddit("AnantaOfficial")) == []
    assert "quiet (no new post) r/AnantaOfficial" in rc2.intake.summary_line()


def test_game_express_reddit_scope_is_the_configured_official_subs_and_its_accounts():
    """Scope invariant: Game-Express reads the official subreddits + its accounts, never a leak sub."""
    from gamexpress.config import load_games
    from gamexpress.runner import reddit_targets

    targets = reddit_targets([g for g in load_games().values() if g.enabled])
    assert targets["sub"] == {"Genshin_Impact", "HonkaiStarRail", "ZZZ_Official", "WutheringWaves",
                              "HonkaiNexusAnima", "Endfield", "NevernessToEverness", "SilverPalaceOfficial", "AnantaOfficial"}
    assert targets["user"] == {"genshinimpact", "HonkaiStarRail", "ZZZ_Official",
                               "HonkaiNexusAnima", "AnantaOfficial"}
    assert not [t for t in targets["sub"] | targets["user"] if "leak" in t.lower()]


def test_reddit_targets_collects_code_sources_too():
    """A `reddit:<sub>` code source is a listing target like any other; junk specs are ignored."""
    from gamexpress.config import Game
    from gamexpress.runner import reddit_targets

    game = Game(key="x", name="X", short="X", enabled=True, color=0,
                subreddits=["OfficialSub"], reddit_official=["acct"],
                codes={"sources": ["reddit:CodesSub", "reddit: OfficialSub ", "reddit:", "x",
                                   "hoyolab:2", ""]})
    assert reddit_targets([game]) == {"sub": {"OfficialSub", "CodesSub"}, "user": {"acct"}}
    assert reddit_targets([]) == {"sub": set(), "user": set()}


def _update_msg(age: int, posts: list[dict]) -> dict:
    return {"id": str(ri.snowflake_from_epoch(NOW - age)),
            "content": "```json\n" + json.dumps({"v": 2, "kind": "update", "at": int(NOW - age), "posts": posts}) + "\n```"}


def _item(pid: str, **over) -> dict:
    base = {"id": pid, "sub": "HonkaiStarRail_leaks", "age": 640, "stage": 1, "removed": None, "deleted": False,
            "edited": False, "spoiler": False, "nsfw": False, "locked": False, "score": 3, "comments": 1}
    base.update(over)
    return base


_CDN = "https://cdn.discordapp.com/attachments/1/{}/record.json?ex=1&is=2&hm=3"


def _att(msg: dict, pid: str) -> dict:
    msg["attachments"] = [{"id": "9", "filename": "record.json", "url": _CDN.format(pid),
                           "content_type": "application/json"}]
    return msg


def test_three_candidate_subreddits_are_parseable_but_not_automatically_official():
    """Synthetic records based on the shown relay shapes; no production routes or posts."""
    names = ["NevernessToEverness", "Endfield", "SilverPalaceOfficial"]
    records = [
        _rec(id="1nte001", sub=names[0], permalink=f"/r/{names[0]}/comments/1nte001/video/",
             url="https://v.redd.it/examplevid", media=["https://v.redd.it/examplevid/CMAF_1080.mp4"],
             author="community_user", flair="Discussion", body="Fan discussion", full=True),
        _rec(id="1end001", sub=names[1], permalink=f"/r/{names[1]}/comments/1end001/discussion/",
             url="https://i.redd.it/example.png", media=["https://i.redd.it/example.png"],
             author="community_user", flair="Discussion", body="Partial body", bodyTruncated=True, full=True),
        _rec(id="1sil001", sub=names[2], permalink=f"/r/{names[2]}/comments/1sil001/question/",
             url="https://i.redd.it/example.jpg", media=["https://i.redd.it/example.jpg"],
             author="community_user", flair="Guides & Tips", body="", full=True),
    ]
    messages = _msgs(records, [40, 50, 60])
    _att(messages[1], "1end001")
    full = dict(records[1], body="Complete synthetic body", bodyTruncated=False)
    fetcher = _Fetcher(messages, files={_CDN.format("1end001"): full})
    client = RedditClient(fetcher, _settings())  # type: ignore[arg-type]
    client.intake.now = NOW
    for sub, expected in zip(names, records):
        entries = _run(client.subreddit(sub))
        assert entries and [entry["id"] for entry in entries] == [expected["id"]]
        assert entries[0]["subreddit"] == sub and entries[0]["relay_complete"] is True
        game = Game(key="example", name="Example", short="EX", enabled=False, color=0, subreddits=[sub])
        assert not _is_official_subreddit_post(game, entries[0]), "a community post is not an official announcement"
    assert _run(client.subreddit(names[1]))[0]["text"] == "Complete synthetic body"
    assert len(fetcher.cdn_calls) == 1
    assert len(fetcher.calls) == 1 and "discord.com" in fetcher.calls[0][0]
    assert load_games()["nte"].enabled and load_games()["endfield"].enabled and load_games()["silverpalace"].enabled


def test_candidate_code_relay_reads_exact_case_and_ignores_expired_or_old():
    from unittest.mock import patch

    from gamexpress.runner import reddit_targets
    from gamexpress.sources.codes import CodeSources

    sub = "NevernessToEverness"
    records = [
        _rec(id="1nte001", sub=sub, permalink=f"/r/{sub}/comments/1nte001/new/", created=int(NOW - 100),
             title="New code: NTEvtuber200", body="", full=True, removed=None),
        _rec(id="1nte002", sub=sub, permalink=f"/r/{sub}/comments/1nte002/old/", created=int(NOW - 1000000),
             title="New code: OLDCode123", body="", full=True, removed=None),
        _rec(id="1nte003", sub=sub, permalink=f"/r/{sub}/comments/1nte003/expired/", created=int(NOW - 50),
             title="New code: DeadCode1", body="This code expired", full=True, removed=None),
    ]
    fetcher = _Fetcher(_msgs(records, [40, 50, 60]))
    game = load_games()["nte"]
    targets = reddit_targets([game])
    assert sub in targets["sub"] and not targets["user"]
    client = RedditClient(fetcher, _settings(), targets=targets)
    client.intake.now = NOW
    with patch("gamexpress.sources.reddit.time.time", return_value=NOW):
        hits = _run(CodeSources(fetcher, reddit=client).fetch("reddit-case:NevernessToEverness"))
    assert [(h.code, h.source) for h in hits] == [("NTEvtuber200", "reddit")]
    assert len(fetcher.calls) == 1 and "discord.com" in fetcher.calls[0][0]


def test_new_subreddit_relay_code_patterns_and_ambiguous_posts():
    """Synthetic relay records based on public subreddit post structures, not live captures."""
    from unittest.mock import patch

    from gamexpress.runner import reddit_targets
    from gamexpress.sources.codes import CodeSources

    def post(pid, sub, title, body, **kw):
        return _rec(id=pid, sub=sub, permalink=f"/r/{sub}/comments/{pid}/example/",
                    title=title, body=body, created=int(NOW - 100), full=True, removed=None, **kw)

    records = [
        post("1nte101", "NevernessToEverness", "1.5 Preview Redeem Codes", "INVALIDNUMBER\nHIOLDFRIEND\nEXENORESPONSE"),
        post("1nte102", "NevernessToEverness", "Redeem Code", "Found these two from a community post.\nNTEKokushi\nNTEMusou"),
        post("1nte103", "NevernessToEverness", "Can't redeem codes?", "Code: FALSE123"),
        post("1nte104", "NevernessToEverness", "New code: STALE123", "Expires tomorrow"),
        post("1nte105", "NevernessToEverness", "Redeem Code", "First part\nTRUNC123", bodyTruncated=True),
        post("1nte106", "NevernessToEverness", "New Code - NTE429vtuber for 30k Fons + Beetle Coins", ""),
        post("1nte107", "NevernessToEverness", "All currently active codes to redeem", "NTEFirst1\nNTESecond2"),
        # Screenshot-shaped ordinary discussion is not a code, even with complete relay bodies.
        post("1nte108", "NevernessToEverness", "How do I find the last missing stone from one Area?", "Please help!"),
        post("1end104", "Endfield", "I just wanted to share my mess.", "I am proud of my factories."),
        post("1end105", "Endfield", "New code: REGIONAL12", "Available in the Asia region only"),
        post("1end106", "Endfield", "New code: ENDFIELD4PC", "PC only and region-locked"),
        post("1end107", "Endfield", "New code: ENDFIELD4PC", "PC only"),
        post("1end101", "Endfield", "New code", "New code: **ENDFIELDSTEAM**\n- 8000 T-creds"),
        post("1end102", "Endfield", "New code: ENDFIELD4PC", "This code expired"),
        post("1end103", "Endfield", "Question about codes?", "Code: WRONG123"),
    ]
    fetcher = _Fetcher(_msgs(records, list(range(30, 30 + len(records)))))
    games = load_games()
    client = RedditClient(fetcher, _settings(), targets=reddit_targets([games["nte"], games["endfield"]]))
    client.intake.now = NOW
    with patch("gamexpress.sources.reddit.time.time", return_value=NOW):
        sources = CodeSources(fetcher, reddit=client)
        nte = _run(sources.fetch("reddit-case:NevernessToEverness"))
        endfield = _run(sources.fetch("reddit-case:Endfield"))
    assert {h.code for h in nte} == {"INVALIDNUMBER", "HIOLDFRIEND", "EXENORESPONSE", "NTEKokushi", "NTEMusou",
                                   "NTE429vtuber", "NTEFirst1", "NTESecond2"}
    assert {h.code for h in endfield} == {"ENDFIELDSTEAM", "ENDFIELD4PC"}
    assert all(h.source == "reddit" and not h.verified and h.url.startswith("https://www.reddit.com/r/")
               for h in nte + endfield)
    assert len(fetcher.calls) == 1 and "discord.com" in fetcher.calls[0][0]


def test_reddit_relay_deadlines_are_retained_and_conflicts_are_not_hidden():
    from unittest.mock import patch

    from gamexpress.codeposter import gate, group_hits
    from gamexpress.runner import reddit_targets

    def record(pid, deadline):
        return _rec(id=pid, sub="Endfield", title="New code",
                    permalink=f"/r/Endfield/comments/{pid}/example/",
                    body=f"Code: MixedCase123\nValid until {deadline}", created=int(NOW - 100), full=True)

    records = [record("1end201", "2026-11-02 02:16 UTC"),
               record("1end202", "2026-11-01 01:16 UTC"),
               record("1end203", "tomorrow")]
    fetcher = _Fetcher(_msgs(records, [30, 40, 50]))
    client = RedditClient(fetcher, _settings(), targets=reddit_targets([load_games()["endfield"]]))
    client.intake.now = NOW
    with patch("gamexpress.sources.reddit.time.time", return_value=NOW):
        hits = _run(client.community_codes("Endfield", preserve_case=True))
    assert len(hits) == 2
    assert sorted(hit.expired for hit in hits) == [False, True]
    assert all(hit.expires_at is not None and not hit.verified for hit in hits)
    info = group_hits(hits, NOW)["MixedCase123"]
    assert info["valid_until"] > NOW and info["expired_until"] < NOW
    assert not gate(info)[0]


def test_code_reddit_title_patterns_do_not_turn_prose_into_codes():
    from gamexpress.sources.codes import extract_reddit_code_candidates

    assert extract_reddit_code_candidates("1.5 Preview Redeem Codes", "INVALIDNUMBER\nHIOLDFRIEND\nEXENORESPONSE") == [
        "INVALIDNUMBER", "HIOLDFRIEND", "EXENORESPONSE"]
    assert extract_reddit_code_candidates("Redeem Code", "Found these.\nNTEKokushi\nNTEMusou") == ["NTEKokushi", "NTEMusou"]
    assert extract_reddit_code_candidates("Redeem Code", "Please help me.\nTHANKYOU") == []
    assert extract_reddit_code_candidates("Can't redeem codes?", "Code: FAKE123") == []
    assert extract_reddit_code_candidates("New code", "New code: **ENDFIELDSTEAM**") == ["ENDFIELDSTEAM"]
    assert extract_reddit_code_candidates("New Code - 304738355FTUDHET", "") == ["304738355FTUDHET"]
    assert extract_reddit_code_candidates("New Code - NTE429vtuber for 30k Fons + Beetle Coins", "") == ["NTE429vtuber"]
    assert extract_reddit_code_candidates("New Code - NTE429vtuber for 30k Fons?", "") == []
    assert extract_reddit_code_candidates("New Code - NTE429vtuber for 30k Fons", "Expired") == []
    assert extract_reddit_code_candidates("All currently active codes to redeem", "NTEFirst1\nNTESecond2") == [
        "NTEFirst1", "NTESecond2"]
    assert extract_reddit_code_candidates("PSA: Yes the Porsche 918 Spyder Is Worth Over 1M Fons In Game Code", "") == []
    assert extract_reddit_code_candidates("All 5 redemption codes available at launch (copy in comments)", "") == []
    assert extract_reddit_code_candidates("1.5 Preview Redeem Codes", "hello there\nhttps://example.org/secret") == []
    # Live 2026-12-09 NTE 1.6 & Endfield 2.0 stream code patterns:
    assert extract_reddit_code_candidates(
        "1.6 live stream redeem code",
        "CRAZYPUKALAND\n\nRVRomance\n\nFINALE1223\n\nThese are three redeem code",
    ) == ["CRAZYPUKALAND", "RVRomance", "FINALE1223"]
    assert extract_reddit_code_candidates(
        "Special program codes",
        "today's special program codes:\n\n* `CRAZYPUKALAND `\n* `RVRomance `\n* `FINALE1223 `\n\n",
    ) == ["CRAZYPUKALAND", "RVRomance", "FINALE1223"]
    assert extract_reddit_code_candidates(
        "Endfield 2.0 Special Program Redeem Codes",
        "- `ENDFIELD20LIVE`\n- `GYPSOSIA2027`",
    ) == ["ENDFIELD20LIVE", "GYPSOSIA2027"]
    assert extract_reddit_code_candidates("Initial thoughts on the 1.6 livestream?", "FINALE1223") == []
    assert extract_reddit_code_candidates("Codes", "FINALE1223") == []


def test_relay_edited_revision_supersedes_older_recheck_and_corroborates_nte_codes():
    from dataclasses import replace
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    from gamexpress import codeposter
    from gamexpress.discord import WebhookClient
    from gamexpress.models import CodeHit
    from gamexpress.runner import Ctx, reddit_targets
    from gamexpress.sources.codes import CodeSources
    from gamexpress.state import State

    game = replace(load_games()["nte"], codes={**load_games()["nte"].codes, "ready": True})
    rev1 = _rec(
        id="1ygofpm", sub="NevernessToEverness", title="1.6 live stream redeem code",
        permalink="/r/NevernessToEverness/comments/1ygofpm/16_live_stream_redeem_code/",
        body="CRAZYPUKALAND\n\nRVromance\n\nFINALE1223\n\nThese are three redeem code",
        created=int(NOW - 3600), full=True,
    )
    old_hold_upd = {
        "v": 2, "kind": "update", "at": int(NOW - 2400),
        "posts": [{"id": "1ygofpm", "sub": "NevernessToEverness", "age": 20, "stage": "30m",
                   "removed": "moderator", "deleted": False, "edited": False}],
    }
    rev2 = _rec(
        id="1ygofpm", sub="NevernessToEverness", title="1.6 live stream redeem code",
        permalink="/r/NevernessToEverness/comments/1ygofpm/16_live_stream_redeem_code/",
        body="CRAZYPUKALAND\n\nRVRomance\n\nFINALE1223\n\nThese are three redeem code",
        created=int(NOW - 3600), edited=True, revision=2, resent="edited",
    )
    # Chronological ages: rev1 (3600s ago) -> temporary v:2 removal (2400s ago) -> rev2 resend (600s ago).
    fetcher = _Fetcher(_msgs([rev2, old_hold_upd, rev1], [600, 2400, 3600]))
    settings = _settings(DISCORD_WEBHOOK_NEWS_NTE="https://discord.com/api/webhooks/123456789012345678/test")
    client = RedditClient(fetcher, settings, targets=reddit_targets([game]))
    client.intake.now = NOW
    entries = asyncio.run(client.subreddit("NevernessToEverness"))
    assert len(entries) == 1
    assert entries[0]["id"] == "1ygofpm"
    assert entries[0]["revision"] == 2 and entries[0]["resent"] == "edited" and entries[0]["edited"] is True
    assert "RVRomance" in entries[0]["text"] and "RVromance" not in entries[0]["text"]

    # Newer v:2 removal AFTER rev2 does suppress 1ygofpm while leaving other subreddit posts intact.
    benign = _rec(
        id="1ygohqu", sub="NevernessToEverness", title="Initial thoughts on the 1.6 livestream?",
        permalink="/r/NevernessToEverness/comments/1ygohqu/initial_thoughts_on_the_16_livestream/",
        body="Thoughts?", created=int(NOW - 500),
    )
    later_upd = {
        "v": 2, "kind": "update", "at": int(NOW - 100),
        "posts": [{"id": "1ygofpm", "sub": "NevernessToEverness", "age": 60, "stage": "2h",
                   "removed": "moderator", "deleted": False, "edited": True}],
    }
    fetcher_removed = _Fetcher(_msgs([later_upd, benign, rev2, rev1], [100, 500, 600, 3600]))
    client_removed = RedditClient(fetcher_removed, settings, targets=reddit_targets([game]))
    client_removed.intake.now = NOW
    surviving = asyncio.run(client_removed.subreddit("NevernessToEverness"))
    assert [e["id"] for e in surviving] == ["1ygohqu"]

    # End-to-end NTE guarded code flow:
    # Run 0 (bootstrap): gachafeed has expired COMEBACK + active BaselineSeed, ogc-case is reachable [] -> both marked bootstrapped!
    # Run 1 (rev1): all parsed active reports qualify, including the unverified case typo.
    # Run 2 (rev2 edit): enrich the RVRomance source list, without renaming/reposting either code.
    deadline = int(NOW + 3 * 86400)
    with TemporaryDirectory() as tmp:
        state = State(Path(tmp) / "state.json")
        webhook = WebhookClient(None, dry_run=True)
        table = {
            "gachafeed:nte": [CodeHit("COMEBACK", "gachafeed", expired=True), CodeHit("BaselineSeed", "gachafeed")],
            "ogc-case:nte": [],
            "ntebuild:nte": None,
            "prydwen:nte": [],
        }
        relay_holder = {"msgs": _msgs([_rec(id="1noise0", sub="NevernessToEverness", title="Fan art",
                                            permalink="/r/NevernessToEverness/comments/1noise0/art/",
                                            body="nice", created=int(NOW - 4000))], [4000])}

        class DynamicSources:
            async def fetch(self, spec):
                if spec == "reddit-case:NevernessToEverness":
                    f_dyn = _Fetcher(relay_holder["msgs"])
                    rc = RedditClient(f_dyn, settings, targets=reddit_targets([game]))
                    rc.intake.now = NOW
                    return await CodeSources(f_dyn, reddit=rc).fetch(spec)
                return table.get(spec)

        def run_tick(tick_now: int):
            ctx = Ctx(settings=settings, games=[], code_games=[game], state=state,
                      fetcher=_Fetcher([]), webhook=webhook, x=None,
                      code_sources=DynamicSources(), overrides={}, now=tick_now)
            with patch("gamexpress.sources.reddit.time.time", return_value=float(tick_now)):
                asyncio.run(codeposter.run(ctx))

        run_tick(int(NOW - 5000))
        assert state.data["bootstrapped"].get(codeposter.guarded_tracker_marker("nte", "ogc-case:nte")) == int(NOW - 5000)
        assert not webhook.sent

        # Stream codes appear on gachafeed + ogc-case; rev1 on Reddit has RVromance typo.
        # Also simulate a post-bootstrap quiet_history seed with future valid_until (like live CRAZYPUKALAND)
        # alongside pre-bootstrap BaselineSeed (first_seen == boot_ts, which must never backfill).
        state.code_records("nte")["CRAZYPUKALAND"] = {
            "status": "seeded", "durable": True, "first_seen": int(NOW - 200), "valid_until": deadline,
        }
        table["gachafeed:nte"] = [
            CodeHit("COMEBACK", "gachafeed", expired=True),
            CodeHit("BaselineSeed", "gachafeed"),
            CodeHit("CRAZYPUKALAND", "gachafeed", expires_at=deadline),
            CodeHit("RVRomance", "gachafeed", expires_at=deadline),
            CodeHit("FINALE1223", "gachafeed", expires_at=deadline),
        ]
        table["ogc-case:nte"] = [
            CodeHit("CRAZYPUKALAND", "ogc"),
            CodeHit("RVRomance", "ogc"),
            CodeHit("FINALE1223", "ogc"),
        ]
        relay_holder["msgs"] = _msgs([rev1], [120])
        run_tick(int(NOW - 100))
        assert len(webhook.sent) == 1
        first_body = json.dumps(webhook.sent[0]["payload"])
        assert "CRAZYPUKALAND" in first_body and "FINALE1223" in first_body
        assert "RVromance" not in first_body and "RVRomance" in first_body  # Reddit-only case typo waits
        assert "COMEBACK" not in first_body and "BaselineSeed" not in first_body
        assert state.code_records("nte")["RVromance"]["status"] == "pending"
        assert state.code_records("nte")["CRAZYPUKALAND"]["status"] == "posted"

        # Author edit confirms the exact tracker spelling; the unmatched typo was never posted.
        relay_holder["msgs"] = _msgs([rev2, rev1], [20, 120])
        run_tick(int(NOW))
        assert len(webhook.sent) == 2
        second_body = json.dumps(webhook.sent[1]["payload"])
        assert "RVRomance" in second_body and "RVromance" not in second_body
        assert webhook.sent[1]["method"] == "PATCH"  # source enrichment, never a second code POST
        assert "COMEBACK" not in second_body and "BaselineSeed" not in second_body
        assert state.code_records("nte")["RVRomance"]["status"] == "posted"



def test_new_relay_code_waits_for_a_current_tracker_report_then_posts_once():
    from dataclasses import replace
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    from gamexpress import codeposter
    from gamexpress.discord import WebhookClient
    from gamexpress.models import CodeHit
    from gamexpress.runner import Ctx, reddit_targets
    from gamexpress.sources.codes import CodeSources
    from gamexpress.state import State

    game = load_games()["nte"]
    game = replace(game, codes={**game.codes, "ready": True})
    record = _rec(id="1nte201", sub="NevernessToEverness", title="1.5 Preview Redeem Codes",
                  permalink="/r/NevernessToEverness/comments/1nte201/test/",
                  body="MixCase123\nOtherCode456", created=int(NOW - 100), full=True)
    fetcher = _Fetcher(_msgs([record], [40]))
    settings = _settings(DISCORD_WEBHOOK_NEWS_NTE="https://discord.com/api/webhooks/123456789012345678/test")
    client = RedditClient(fetcher, settings, targets=reddit_targets([game]))
    client.intake.now = NOW
    real_codes = CodeSources(fetcher, reddit=client)

    class Sources:
        tracker_active = False

        async def fetch(self, spec):
            if spec == "reddit-case:NevernessToEverness":
                return await real_codes.fetch(spec)
            if spec == "gachafeed:nte":
                return [CodeHit("MixCase123", "gachafeed")] if self.tracker_active else []
            return None

    async def scenario(ctx):
        await codeposter.run(ctx)
        assert not ctx.webhook.sent
        assert ctx.state.code_records("nte")["MixCase123"]["status"] == "pending"
        assert ctx.state.code_records("nte")["OtherCode456"]["status"] == "pending"
        assert set(ctx.state.code_records("nte")["MixCase123"]["sources"]) == {"reddit"}
        ctx.code_sources.tracker_active = True
        await codeposter.run(ctx)
        assert [x["method"] for x in ctx.webhook.sent] == ["POST"]
        from gamexpress.discord import webhook_fingerprint
        assert ctx.webhook.sent[0]["fp"] == webhook_fingerprint(settings.env["DISCORD_WEBHOOK_NEWS_NTE"])
        assert "MixCase123" in json.dumps(ctx.webhook.sent[0]["payload"])
        assert ctx.state.code_records("nte")["MixCase123"]["status"] == "posted"
        await codeposter.run(ctx)
        assert len(ctx.webhook.sent) == 1
        assert ctx.state.code_records("nte")["OtherCode456"]["status"] == "pending"

    with TemporaryDirectory() as tmp, patch("gamexpress.sources.reddit.time.time", return_value=NOW):
        state = State.load(Path(tmp) / "state.json")
        state.mark_bootstrapped("codes", "nte")
        ctx = Ctx(settings=settings, games=[], code_games=[game], state=state, fetcher=fetcher,
                  webhook=WebhookClient(None, dry_run=True), x=None, code_sources=Sources(),
                  overrides={}, now=int(NOW))
        _run(scenario(ctx))
    assert len(fetcher.calls) == 1 and "discord.com" in fetcher.calls[0][0]


def test_endfield_relay_waits_for_active_confirmation_and_keeps_expiry_dispute_tba():
    from dataclasses import replace
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    from gamexpress import codeposter
    from gamexpress.discord import WebhookClient, webhook_fingerprint
    from gamexpress.models import CodeHit
    from gamexpress.runner import Ctx, reddit_targets
    from gamexpress.sources.codes import CodeSources
    from gamexpress.state import State

    game = load_games()["endfield"]
    game = replace(game, codes={**game.codes, "ready": True})
    record = _rec(id="1end401", sub="Endfield", title="New code", body="Code: EndMix123",
                  permalink="/r/Endfield/comments/1end401/example/", created=int(NOW - 100), full=True)
    fetcher = _Fetcher(_msgs([record], [40]))
    settings = _settings(DISCORD_WEBHOOK_NEWS_ENDFIELD="https://discord.com/api/webhooks/123456789012345678/test")
    client = RedditClient(fetcher, settings, targets=reddit_targets([game]))
    client.intake.now = NOW
    real_codes = CodeSources(fetcher, reddit=client)

    class Sources:
        tracker = None

        async def fetch(self, spec):
            if spec == "reddit-case:Endfield":
                return await real_codes.fetch(spec)
            if spec == "ogc-case:endfield":
                return self.tracker
            return None

    with TemporaryDirectory() as tmp, patch("gamexpress.sources.reddit.time.time", return_value=NOW):
        state = State.load(Path(tmp) / "state.json")
        state.mark_bootstrapped("codes", "endfield")
        ctx = Ctx(settings=settings, games=[], code_games=[game], state=state, fetcher=fetcher,
                  webhook=WebhookClient(None, dry_run=True), x=None, code_sources=Sources(),
                  overrides={}, now=int(NOW))
        _run(codeposter.run(ctx))
        assert ctx.state.code_records("endfield")["EndMix123"]["status"] == "pending"
        assert not ctx.webhook.sent
        ctx.code_sources.tracker = [CodeHit("EndMix123", "ogc", expired=True)]
        _run(codeposter.run(ctx))
        assert not ctx.webhook.sent
        assert "non-Reddit" in ctx.state.code_records("endfield")["EndMix123"]["gate"]
        assert ctx.state.code_records("endfield")["EndMix123"]["expiry_disputed"] is True
        ctx.code_sources.tracker = [CodeHit("EndMix123", "ogc", expires_at=int(NOW + 3600))]
        _run(codeposter.run(ctx))
        assert [x["method"] for x in ctx.webhook.sent] == ["POST"]
        assert ctx.webhook.sent[0]["fp"] == webhook_fingerprint(settings.env["DISCORD_WEBHOOK_NEWS_ENDFIELD"])
        assert "EndMix123" in json.dumps(ctx.webhook.sent[0]["payload"])
        rec = ctx.state.code_records("endfield")["EndMix123"]
        assert rec["status"] == "posted" and rec["expiry_disputed"] is True
        assert "Expiry: TBA" in json.dumps(ctx.webhook.sent[0]["payload"])
        assert rec["gate"] == "active source report (redemption unverified)"
        assert state.save()
        ctx.state = State.load(Path(tmp) / "state.json")
        _run(codeposter.run(ctx))
        assert len(ctx.webhook.sent) == 1
        assert ctx.state.code_records("endfield")["EndMix123"]["status"] == "posted"
    assert len(fetcher.calls) == 1


def test_candidate_reddit_cited_tracker_is_not_a_second_vote():
    from unittest.mock import patch

    from gamexpress.codeposter import gate, group_hits
    from gamexpress.models import CodeHit
    from gamexpress.runner import reddit_targets

    records = [
        _rec(id="1end301", sub="Endfield", title="New code", body="Code: CopyCode123\nSource: Game8",
             permalink="/r/Endfield/comments/1end301/example/", created=int(NOW - 100), full=True),
        _rec(id="1end302", sub="Endfield", title="New code", body="Code: CopyCode123\nhttps://gachafeed.moe/endfield/codes/",
             permalink="/r/Endfield/comments/1end302/example/", created=int(NOW - 100), full=True),
        _rec(id="1end303", sub="Endfield", title="New code", body="Code: MixCase123",
             permalink="/r/Endfield/comments/1end303/example/", created=int(NOW - 100), full=True),
        _rec(id="1end304", sub="Endfield", title="New code", body="Code: MixCase123\nFrom Mobalytics",
             permalink="/r/Endfield/comments/1end304/example/", created=int(NOW - 100), full=True),
    ]
    fetcher = _Fetcher(_msgs(records, [20, 30, 40, 50]))
    client = RedditClient(fetcher, _settings(), targets=reddit_targets([load_games()["endfield"]]))
    client.intake.now = NOW
    with patch("gamexpress.sources.reddit.time.time", return_value=NOW):
        hits = _run(client.community_codes("Endfield", preserve_case=True))
    assert [(h.code, h.origin) for h in hits].count(("CopyCode123", "unverified-trackers")) == 1
    assert {(h.code, h.origin) for h in hits} == {("CopyCode123", "unverified-trackers"),
                                                   ("MixCase123", ""), ("MixCase123", "unverified-trackers")}
    tracker = [CodeHit("CopyCode123", "ogc"), CodeHit("MixCase123", "gachafeed")]
    grouped = group_hits(hits + tracker, NOW, codes_only=True)
    assert grouped["CopyCode123"]["families"] == {"unverified-trackers"}
    assert gate(grouped["CopyCode123"])[0]
    assert grouped["MixCase123"]["families"] == {"reddit", "unverified-trackers"}
    assert gate(grouped["MixCase123"])[0]
    reddit_only = group_hits(hits, NOW, codes_only=True)
    assert reddit_only["MixCase123"]["families"] == {"reddit"}
    assert not gate(reddit_only["MixCase123"])[0]
    assert not gate(reddit_only["CopyCode123"])[0]
    assert len(fetcher.calls) == 1


def test_candidate_reddit_no_cross_target_quiet_assumption():
    from unittest.mock import AsyncMock

    record = _rec(id="1aaa001", sub="Genshin_Impact", permalink="/r/Genshin_Impact/comments/1aaa001/test/",
                  title="Routine", body="body", created=int(NOW - 100), removed=None)
    fetcher = _Fetcher(_msgs([record], [40]))
    client = RedditClient(fetcher, _settings(INTAKE_QUIET_TARGETS="1"),
                          targets={"sub": {"Genshin_Impact", "ArknightsEndfield", "SilverPalaceOfficial"}})
    client.intake.now = NOW
    client._probe_batch = AsyncMock(return_value=[])
    for target in ("ArknightsEndfield", "SilverPalaceOfficial"):
        before = client._probe_batch.await_count
        assert _run(client.subreddit(target)) is None
        assert f"r/{target}" not in client.intake.quiet
        assert client._probe_batch.await_count > before



def test_silver_probe_folds_into_intake_served_list_and_never_prints_prose():
    from pathlib import Path as _Path

    import gamexpress.runner as runner_module
    from gamexpress.runner import reddit_silverpalace_scope_probe, reddit_targets

    games = load_games()
    settings = load_settings({"NEWS_GAMES": "silverpalace"})
    active = [games["nte"], games["endfield"]]
    assert "SilverPalaceOfficial" not in reddit_targets(active)["sub"]

    class _FakeIntake:
        def __init__(self, status, records, listing=None):
            self._status, self._records, self._listing = status, records, listing
            self.calls = []
            self.served = []

        async def fetch(self):
            self.calls.append("fetch")
            return {"status": self._status, "records": self._records}

        async def listing(self, kind, target, *, allow_quiet=True):
            self.calls.append(("listing", kind, target))
            if self._listing is not None:
                self.served.append("r/" + target)
            return self._listing

    class _FakeReddit:
        def __init__(self, intake):
            self.intake = intake

    def probe(intake):
        return _run(reddit_silverpalace_scope_probe(settings, games, active, {"news"}, _FakeReddit(intake)))

    # Gating: only the Silver Palace news scope asks the relay at all, and it never prints prose.
    gated = _FakeIntake("ok", [])
    assert not _run(reddit_silverpalace_scope_probe(settings, games, active + [games["silverpalace"]], {"news"}, _FakeReddit(gated)))
    assert gated.calls == []
    gated = _FakeIntake("ok", [])
    assert not _run(reddit_silverpalace_scope_probe(settings, games, active, {"schedule"}, _FakeReddit(gated)))
    assert gated.calls == []
    gated = _FakeIntake("ok", [])
    assert not _run(reddit_silverpalace_scope_probe(load_settings({"NEWS_GAMES": "silverpalace", "REDDIT_ENABLED": "0"}),
                                                     games, active, {"news"}, _FakeReddit(gated)))
    assert gated.calls == []
    off = _FakeIntake("off", [])
    assert probe(off) == ""
    assert off.calls == ["fetch"]
    quiet = _FakeIntake("ok", [])
    assert probe(quiet) == ""
    assert quiet.calls == ["fetch", ("listing", "sub", "SilverPalaceOfficial")]
    assert quiet.served == []
    # Relay evidence folds into the served list; the probe itself returns nothing.
    relay_records = [{"subreddit": "SilverPalaceOfficial"}, {"subreddit": "SilverPalaceLeak"}]
    intake = _FakeIntake("ok", relay_records, listing=relay_records)
    assert probe(intake) == ""
    assert intake.calls == ["fetch", ("listing", "sub", "SilverPalaceOfficial")]
    assert intake.served == ["r/SilverPalaceOfficial"]
    # The runner orders the probe BEFORE the summary renders, so the served list
    # carries r/SilverPalaceOfficial, and no separate SilverPalace line exists.
    source = _Path(runner_module.__file__).read_text(encoding="utf-8")
    assert source.index("await reddit_silverpalace_scope_probe(settings, games_all") \
        < source.index("reddit.intake.summary_line()")
    assert "ctx.report.append(scope_note)" not in source
    assert "SILVERPALACE Reddit:" not in source

def test_candidate_x_account_shapes_work_in_isolated_non_live_test():
    """Generic X client can use the named accounts; this does not enable any game."""
    for key, account in (("nte", "NTE_GL"), ("endfield", "AKEndfield"), ("silverpalace", "SilverPalace_EN")):
        game = Game(key=key, name="Synthetic game", short="EX", enabled=False, color=0, x_accounts=[account])
        client = XClient(None, load_settings({}))  # type: ignore[arg-type]
        calls = []

        async def timeline(name, *, _calls=calls):
            _calls.append(name)
            return [{"id": "100", "text": "Synthetic update", "ts": 1000, "images": [], "links": []}]

        async def tweet(tweet_id, name, *, _account=account):
            assert tweet_id == "100" and name == _account
            return None

        client.timeline, client.tweet = timeline, tweet
        items = _run(client.items(game, lambda text: "update" in text, since_ts=500))
        assert calls == [account] and len(items) == 1 and items[0].game == key
        assert items[0].url == f"https://x.com/{account}/status/100"
    assert load_games()["nte"].enabled and load_games()["endfield"].enabled and load_games()["silverpalace"].enabled


def test_relay_007_updates_attachments_and_edits():
    """Relay 0.0.7: v2 re-check messages, `record.json` completion, re-sent records after edits."""
    # -- update parser ------------------------------------------------------------------------
    upd = ri.parse_intake_update(_update_msg(30, [_item("1xl0000"), {"id": "bad id"}, _item("1xl0001", removed="moderator")])["content"])
    assert upd and [p["id"] for p in upd["posts"]] == ["1xl0000", "1xl0001"] and upd["posts"][1]["removed"] == "moderator"
    assert ri.parse_intake_update(_fence(_rec())) is None
    assert ri.parse_intake_record(_update_msg(30, [])["content"]) is None
    assert ri.parse_intake_update("```json\n{\"v\": 2, \"kind\": \"other\"}\n```") is None

    # -- re-checks: freshness, latest look wins, removed/deleted posts leave the listing ---------
    recs = [_rec(id=f"1xl000{i}", permalink=f"/r/HonkaiStarRail_leaks/comments/1xl000{i}/t/") for i in range(3)]
    msgs = ([_update_msg(20, [_item("1xl0000", stage=2, removed="moderator")]),
             _update_msg(200, [_item("1xl0000"), _item("1xl0001", deleted=True, removed="deleted")])]
            + _msgs(recs, [900, 960, 1020]))
    res = _run(ri.IntakeReader(_Fetcher(msgs), _settings()).fetch(NOW))
    assert res["status"] == "ok" and res["newest_age"] == 20, res
    assert res["update_msgs"] == 2 and res["updates"] == 2 and res["seen"] == 3
    assert [e["id"] for e in res["records"]] == ["1xl0002"], "removed (latest look) and deleted posts are not listed"
    # an initially removed record that the re-check later shows live IS listed (approved from the queue)
    approved = [_update_msg(20, [_item("1xl0000", stage=1)])] + _msgs([_rec(id="1xl0000", removed="automod_filtered",
                                                                           permalink="/r/HonkaiStarRail_leaks/comments/1xl0000/t/")], [900])
    assert [e["id"] for e in _run(ri.IntakeReader(_Fetcher(approved), _settings()).fetch(NOW))["records"]] == ["1xl0000"]
    # a channel holding only re-check messages is a live relay with nothing new (not stale)
    only_upd = _run(ri.IntakeReader(_Fetcher([_update_msg(20, [_item("1xl0000")])]), _settings()).fetch(NOW))
    assert only_upd["status"] == "empty" and only_upd["newest_age"] == 20 and only_upd["seen"] == 0
    assert only_upd["detail"].startswith("relay alive"), only_upd["detail"]

    # -- record.json completion -----------------------------------------------------------------
    cut = _rec(id="1xlcut1", permalink="/r/HonkaiStarRail_leaks/comments/1xlcut1/c/", url="https://www.reddit.com/gallery/1xlcut1",
               body="first part…", bodyTruncated=True, media=["https://preview.redd.it/a1.png?width=2048&s=1"],
               mediaTruncated=True, full=True)
    full = dict(cut, body="first part, then the whole code list " * 40, bodyTruncated=False,
                media=[f"https://preview.redd.it/a{i}.png?width=2048&s={i}" for i in range(1, 9)], mediaTruncated=False, parent=None)
    xp = _rec(id="1xlxpst", permalink="/r/HonkaiStarRail_leaks/comments/1xlxpst/x/",
              url="https://www.reddit.com/r/HonkaiStarRail/comments/1xlpar0/parent/", body="", media=[], xpost="t3_1xlpar0", full=True)
    parent = _rec(id="1xlpar0", sub="HonkaiStarRail", permalink="/r/HonkaiStarRail/comments/1xlpar0/parent/",
                  media=["https://i.redd.it/parent1.png", "https://i.redd.it/parent2.png"], body="parent body")
    plain = _rec(id="1xlplain", permalink="/r/HonkaiStarRail_leaks/comments/1xlplain/p/", full=True)
    cut2 = dict(cut, id="1xlcut2", permalink="/r/HonkaiStarRail_leaks/comments/1xlcut2/c/")
    cut3 = dict(cut, id="1xlcut3", permalink="/r/HonkaiStarRail_leaks/comments/1xlcut3/c/")
    msgs = _msgs([cut, xp, plain, cut2, cut3], [100, 200, 300, 400, 500])
    for m, r in zip(msgs, [cut, xp, plain, cut2, cut3]):
        _att(m, r["id"])
    f = _Fetcher(msgs, files={_CDN.format("1xlcut1"): full, _CDN.format("1xlxpst"): dict(xp, parent=parent, xpostPermalink=parent["permalink"]),
                              _CDN.format("1xlcut2"): dict(full, id="1xlother"), _CDN.format("1xlplain"): full})
    res = _run(ri.IntakeReader(f, _settings()).fetch(NOW))
    by = {e["id"]: e for e in res["records"]}
    assert res["completed"] == 2, res
    assert by["1xlcut1"]["body_truncated"] is False and len(by["1xlcut1"]["text"]) > 1000 and len(by["1xlcut1"]["images"]) == 8
    assert by["1xlxpst"]["crosspost_url"] == "https://www.reddit.com/r/HonkaiStarRail/comments/1xlpar0/parent/"
    assert by["1xlxpst"]["images"] == parent["media"], "a crosspost shows its parent's media"
    assert by["1xlcut2"]["body_truncated"] is True and by["1xlcut2"]["text"] == "first part…", "wrong-post attachment ignored"
    assert by["1xlcut3"]["body_truncated"] is True, "missing attachment -> inline record kept"
    assert sorted(f.cdn_calls) == sorted(_CDN.format(x) for x in ("1xlcut1", "1xlxpst", "1xlcut2", "1xlcut3")), "complete records cost no CDN request"
    many = _msgs([dict(cut, id=f"1xlcu{i:02d}", permalink=f"/r/HonkaiStarRail_leaks/comments/1xlcu{i:02d}/c/") for i in range(15)],
                 [10 + i for i in range(15)])
    for i, m in enumerate(many):
        _att(m, f"1xlcu{i:02d}")
    f2 = _Fetcher(many)
    _run(ri.IntakeReader(f2, _settings()).fetch(NOW))
    assert len(f2.cdn_calls) == ri.INTAKE_ATTACHMENT_FETCHES == 10

    # -- edits: the re-sent record (newer message, revision 2) supersedes ----------------------------
    e1 = _msgs([dict(plain, body="v1 body")], [600])[0]
    e2 = _msgs([dict(plain, body="v2 body (edited)", edited=True, revision=2)], [60])[0]
    ed = _run(ri.IntakeReader(_Fetcher([e2, e1]), _settings()).fetch(NOW))["records"]
    assert len(ed) == 1 and ed[0]["text"] == "v2 body (edited)" and ed[0]["edited"] is True

    # -- summary line mentions re-checks without ids --------------------------------------------------
    r = ri.IntakeReader(_Fetcher(msgs[:1] + [_update_msg(20, [_item("1xlcut1")])]), _settings())
    _run(r.fetch(NOW))
    line = r.summary_line()
    assert "re-checked" in line and "1xl" not in line, line


def test_relay_008_complete_records_need_no_resolve():
    """Relay 0.0.8 / round 104: a complete record needs no post-page resolve (redlib / reddit.com) —
    `items()` and `program_post()` alike. (The relay's record.json carries no comments; the
    owner dropped the publisher-comment follow-up.)"""
    inline = _rec(id="1xlofcl", sub="HonkaiStarRail", author="HonkaiStarRail", flair="Official Media",
                  permalink="/r/HonkaiStarRail/comments/1xlofcl/o/", created=int(NOW) - 100,
                  title="Version 3.9 Maintenance Notice", body="Servers go down at 06:00 (UTC+8).",
                  resent="approved", revision=2)
    plain = _rec(id="1xlplain", sub="HonkaiStarRail", author="HonkaiStarRail", flair="Official Media",
                 permalink="/r/HonkaiStarRail/comments/1xlplain/p/", created=int(NOW) - 200,
                 title="Version 3.9 Special Program Preview", body="")
    msgs = _msgs([inline, plain], [100, 200])
    _att(msgs[0], "1xlofcl")
    f = _Fetcher(msgs, files={_CDN.format("1xlofcl"): dict(inline, parent=None)})
    rc = RedditClient(f, _settings())  # type: ignore[arg-type]
    rc.intake.now = NOW
    res = _run(rc.intake.fetch(NOW))
    by = {e["id"]: e for e in res["records"]}
    assert res["completed"] == 0 and f.cdn_calls == [], "a re-sent complete record costs no CDN request"
    assert by["1xlofcl"]["relay_complete"] is True and by["1xlplain"]["relay_complete"] is True
    assert by["1xlofcl"]["comments"] == [] and by["1xlofcl"]["edited"] is False
    assert ri.record_to_entry(_rec(id="1xlcutx", bodyTruncated=True))["relay_complete"] is False
    assert ri.record_to_entry(_rec(id="1xlxpnp", xpost="t3_abc"))["relay_complete"] is False

    # items(): the empty-text complete record (title-only post) is NOT resolved through the old
    # chain — zero redlib / reddit.com requests for relay-served targets
    items = _run(rc.items(load_games()["starrail"], lambda text: True, int(NOW) - 3600))
    assert sorted(it.id for it in items) == ["1xlofcl", "1xlplain"], [it.id for it in items]
    assert all("discord.com" in c[0] for c in f.calls), [c[0] for c in f.calls if "discord.com" not in c[0]]
    # a cut record the CDN could not complete still takes the old-chain resolve (budgeted)
    f2 = _Fetcher(_msgs([dict(plain, body="", bodyTruncated=True)], [200]))
    rc2 = RedditClient(f2, _settings())  # type: ignore[arg-type]
    rc2.intake.now = NOW
    _run(rc2.items(load_games()["starrail"], lambda text: True, int(NOW) - 3600))
    assert any("discord.com" not in c[0] for c in f2.calls), "fallback resolve kept for cut records"

    # program_post(): a complete relay record with the announcement in its body needs no resolve
    prog = _rec(id="1xlprog", sub="HonkaiStarRail", author="HonkaiStarRail", flair="Official Media",
                permalink="/r/HonkaiStarRail/comments/1xlprog/v/", created=int(NOW) - 150,
                title="Version 3.9 Special Program Preview",
                body="The Version 3.9 Special Program premieres on 2026-11-20 at 08:00 (UTC-4)!")
    f3 = _Fetcher(_msgs([prog], [150]))
    rc3 = RedditClient(f3, _settings())  # type: ignore[arg-type]
    rc3.intake.now = NOW
    hit = _run(rc3.program_post(load_games()["starrail"], "3.9"))
    assert hit is not None and hit.id == "1xlprog", hit
    assert all("discord.com" in c[0] for c in f3.calls), [c[0] for c in f3.calls if "discord.com" not in c[0]]
    src = inspect.getsource(RedditClient.program_post) + inspect.getsource(RedditClient.items)
    assert src.count('e.get("relay_complete")') == 2 and "resolvable = not e.get" in src
    assert not hasattr(ri, "parse_op_comments") and "opComments" not in inspect.getsource(ri)


def test_round107_post_approved_from_the_mod_queue_hours_later_is_a_plain_new_item():
    """News-Express round 107 cross-check (live 1xlrj90, 2026-11-02): a post created 08:11Z sat in
    the mod queue until ~12:35Z; the relay listed it at 12:36Z (`removed: null`, score 1). In
    News-Express an archive hold from the old chain suppressed it. Game-Express keeps no hold
    memory for Reddit (a removed post is simply not an item), so the same record must be a plain
    new item — listing time is the message, `published_ts` stays the Reddit creation time, and
    nothing older than the `lookback_hours` window is consulted through the old chain."""
    created = int(NOW) - 5 * 3600 - 300                       # 5 h 05 min before the relay listed it
    late = _rec(id="1xlrj90", sub="HonkaiStarRail", author="HonkaiStarRail", flair="Official Media",
                permalink="/r/HonkaiStarRail/comments/1xlrj90/full_m0r1_sunbringer/", created=created,
                title="Version 3.9 Maintenance Notice", body="Servers go down at 06:00 (UTC+8).",
                score=1, comments=0, spoiler=True)
    f = _Fetcher(_msgs([late], [240]))                        # relay message 4 min old
    rc = RedditClient(f, _settings())  # type: ignore[arg-type]
    rc.intake.now = NOW
    res = _run(rc.intake.fetch(NOW))
    assert [e["id"] for e in res["records"]] == ["1xlrj90"], "a fresh relay message lists an old post"
    assert res["records"][0]["ts"] == created and res["records"][0]["relay_complete"] is True
    items = _run(rc.items(load_games()["starrail"], lambda text: True, int(NOW) - 72 * 3600))
    assert [it.id for it in items] == ["1xlrj90"] and items[0].published_ts == created
    assert all("discord.com" in c[0] for c in f.calls), [c[0] for c in f.calls if "discord.com" not in c[0]]
    # outside the lookback window the item is dropped by `since_ts` alone (no memory, no probe)
    assert _run(rc.items(load_games()["starrail"], lambda text: True, int(NOW) - 3600)) == []
    # a record the relay itself reports removed is not an item; an approval re-check lists it again
    rc_gone = RedditClient(_Fetcher(_msgs([dict(late, removed="moderator")], [240])), _settings())  # type: ignore[arg-type]
    rc_gone.intake.now = NOW
    assert _run(rc_gone.intake.fetch(NOW))["records"] == [] and _run(rc_gone.intake.fetch(NOW))["seen"] == 1
    from gamexpress.sources import reddit as rmod
    src = inspect.getsource(rmod)
    assert "removal_notice" not in src and "pending_reddit" not in src and not hasattr(rc, "pending"), \
        "Game-Express must stay memory-free here: a hold store would need the round-107 restore rule"


def test_wiring_is_in_place():
    from gamexpress import runner
    from gamexpress.sources import reddit as rmod
    src = inspect.getsource(rmod.RedditClient._gather_listing)
    # Relay first, legacy fleet second — and no feed-token path exists anymore.
    assert src.index("await self.intake.listing(kind, target, allow_quiet=not unproven)") < src.index("self._eligible_instances()")
    assert "format_reddit_feed_query" not in inspect.getsource(rmod) and "reddit_token" not in inspect.getsource(rmod)
    assert "reddit.intake.summary_line()" in inspect.getsource(runner.run_once)
    src_once = inspect.getsource(runner.run_once)
    assert "targets=reddit_targets(code_games)" in src_once
    assert callable(runner.reddit_targets)   # the scope builder, covered by its own tests above
    assert isinstance(Fetcher.get_json, object) and time.time() > 0


def test_relay_body_shorthand_gif_refs_become_media():
    """News-Express round 115 / PR #148: Reddit's rich-text editor writes an inline GIF as the
    shorthand `![gif](<media-id>)` — the id IS the i.redd.it filename. The relay's `media[]` can
    omit it (the Devvit post payload has no URL for that form), so the body reference is resolved
    here, in source order, and deduped against `media[]` by exact URL. Nothing is guessed: only an
    explicit `gif` marker with an id-shaped target (5–64 chars of `[A-Za-z0-9_-]`) becomes media.
    """
    # live shape (1y2dxhl): gallery post, media[] carries only the cover, body has the GIF refs
    gif_ids = ["hvsluodja23i1", "gallerygif01id", "gallerygif02id"]
    rec = _rec(id="1y2dxhl", sub="WutheringWavesLeaks", url="https://www.reddit.com/gallery/1y2dxhl",
               permalink="/r/WutheringWavesLeaks/comments/1y2dxhl/gallery/",
               media=["https://i.redd.it/hvsluodja23i1.gif"],
               body="Gallery\n\n" + "\n".join(f"![gif]({gid})" for gid in gif_ids) + "\n\nthe end")
    out = ri.record_to_entry(rec)
    assert out["images"] == [f"https://i.redd.it/{gid}.gif" for gid in gif_ids], out["images"]
    assert out["videos"] == [] and out["links"] == [], (out["videos"], out["links"])
    assert "the end" in out["text"]

    # order: bare CDN URLs and shorthand refs interleave exactly as the markdown shows them,
    # and the record's own media[] stays first
    mixed = ri.record_to_entry(_rec(id="1ygifmix", sub="Genshin_Impact", media=["https://i.redd.it/cover.jpeg"],
                                    url="https://www.reddit.com/r/Genshin_Impact/comments/1ygifmix/x/",
                                    permalink="/r/Genshin_Impact/comments/1ygifmix/x/",
                                    body="![gif](firstgifid1)\n\nhttps://i.redd.it/middle.jpeg\n\n![gif](lastgifid2)"))
    assert mixed["images"] == ["https://i.redd.it/cover.jpeg", "https://i.redd.it/firstgifid1.gif",
                              "https://i.redd.it/middle.jpeg", "https://i.redd.it/lastgifid2.gif"], mixed["images"]

    # conservative: a non-GIF markdown image is never turned into a URL, a too-short id is not
    # media, and the marker is case/whitespace tolerant
    guard = ri.record_to_entry(_rec(id="1ygifbad", sub="Genshin_Impact", media=[],
                                    url="https://www.reddit.com/r/Genshin_Impact/comments/1ygifbad/y/",
                                    permalink="/r/Genshin_Impact/comments/1ygifbad/y/",
                                    body="![image](not-a-url) ![gif](abc) ![GIF]( validgifid123 )"))
    assert guard["images"] == ["https://i.redd.it/validgifid123.gif"], guard["images"]
    assert guard["links"] == [], guard["links"]

    # a body reference that merely repeats media[] costs no duplicate entry
    dup = ri.record_to_entry(_rec(id="1ygifdup", sub="Genshin_Impact", media=["https://i.redd.it/hvsluodja23i1.gif"],
                                  url="https://www.reddit.com/r/Genshin_Impact/comments/1ygifdup/d/",
                                  permalink="/r/Genshin_Impact/comments/1ygifdup/d/",
                                  body="![gif](hvsluodja23i1)"))
    assert dup["images"] == ["https://i.redd.it/hvsluodja23i1.gif"], dup["images"]

    # the entry keeps its shape: this is media discovery only, never a new gate on the post
    assert dup["relay"] is True and dup["relay_complete"] is True and dup["text"] == "![gif](hvsluodja23i1)"


def test_rate_limited_history_page_names_the_page_and_keeps_the_headers():
    """News-Express round 116 / PR #146: a Discord `429` on the channel history is the one failure
    where the page number and rate-limit headers decide the next move. They are surfaced in the
    intake summary — diagnostics only: the status stays `http_429`, the fallback chain runs, and
    nothing about retries changes."""
    note = http.rate_limit_note({"Retry-After": "7", "X-RateLimit-Scope": "user",
                                 "X-RateLimit-Global": "false", "X-RateLimit-Remaining": "0",
                                 "X-RateLimit-Bucket": "abc123"})
    assert note == " (retry-after=7, x-ratelimit-scope=user, x-ratelimit-global=false, " \
                   "x-ratelimit-remaining=0, x-ratelimit-bucket=abc123)", note
    assert http.rate_limit_note({}) == "" and http.rate_limit_note(None) == ""
    assert http.rate_limit_note({"Retry-After": "  "}) == ""

    bare = RedditClient(_Fetcher(fail="HTTP 429"), _settings())  # type: ignore[arg-type]
    assert _run(bare.subreddit("Genshin_Impact")) is None
    assert bare.intake.summary_line() == ("📡 reddit intake: relay http_429 (rate limited on history "
                                          "page 1) — redlib/reddit.com chain used"), bare.intake.summary_line()

    ev = RedditClient(_Fetcher(fail="HTTP 429 (retry-after=7, x-ratelimit-scope=user)"),
                      _settings())  # type: ignore[arg-type]
    assert _run(ev.subreddit("Genshin_Impact")) is None
    line = ev.intake.summary_line()
    assert line.startswith("📡 reddit intake: relay http_429 (rate limited on history page 1"), line
    assert "retry-after=7" in line and "x-ratelimit-scope=user" in line, line

    # a 503 keeps its old wording (no page number, no invented diagnostics)
    plain = RedditClient(_Fetcher(fail="HTTP 503"), _settings())  # type: ignore[arg-type]
    assert _run(plain.subreddit("Genshin_Impact")) is None
    assert plain.intake.summary_line() == ("📡 reddit intake: relay http_503 (HTTP 503) — "
                                          "redlib/reddit.com chain used"), plain.intake.summary_line()


def main() -> int:
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS  {name}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"  FAIL  {name}: {type(exc).__name__}: {exc}")
    print("REDDIT INTAKE TEST:", "ALL PASS" if not failed else f"{failed} FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
