"""Offline Feature 6 API and guarded delivery tests; no network or real credentials."""
from __future__ import annotations

import asyncio
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gamexpress.sources import youtube  # noqa: E402

CHANNEL = youtube.Channel("wuwa", "Wuthering Waves", "UC0Bi5KMcECRVYis5Gb_ZYZQ")
OTHER = youtube.Channel("zzz", "Zenless Zone Zero", "UC2SpC8rL9LaeQriE4YNdyzA")
OLD, NEW = "NAKZwsghrDg", "m9bFS7JHFUQ"
PLAYLIST = "UUfixture"
KEY = "synthetic-api-credential"


def video(vid=OLD, *, channel=CHANNEL, stamp="2026-12-01T01:00:00Z", live="none", privacy="public"):
    return {"id": vid, "snippet": {"channelId": channel.channel_id, "title": "Fixture & title",
            "publishedAt": stamp, "liveBroadcastContent": live},
            "status": {"privacyStatus": privacy, "uploadStatus": "processed"}}


def item(vid=OLD, *, channel=CHANNEL):
    return {"id": "opaque-item-id-not-a-video-id", "snippet": {"channelId": channel.channel_id,
            "publishedAt": "2020-01-01T00:00:00Z", "resourceId": {"videoId": vid}},
            "contentDetails": {"videoId": vid, "videoPublishedAt": "2026-12-01T01:00:00Z"}}


class APIFetcher:
    def __init__(self, *, pages=None, videos=None):
        self.pages = pages if pages is not None else {None: {"items": [item()]}}
        self.videos = videos if videos is not None else [video()]
        self.calls = []

    async def get_json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        resource = url.removeprefix(youtube.API)
        params = kwargs["params"]
        if resource == "channels":
            return {"items": [{"id": CHANNEL.channel_id, "contentDetails": {"relatedPlaylists": {"uploads": PLAYLIST}}}]}
        if resource == "playlistItems":
            return copy.deepcopy(self.pages[params.get("pageToken")])
        if resource == "videos":
            return {"items": [copy.deepcopy(v) for v in self.videos if v["id"] in params["id"].split(",")]}
        raise AssertionError("Unexpected network endpoint")


class YouTubeAPITests(unittest.TestCase):
    def read(self, fetcher=None, **kwargs):
        fetcher = fetcher or APIFetcher()
        return asyncio.run(youtube.fetch_uploads(fetcher, CHANNEL, KEY, **kwargs))

    def test_manifest_ten_webhook_channels_and_one_events_only_channel(self):
        channels = youtube.load_channels()
        self.assertEqual(len(channels), 11)
        self.assertEqual(len({c.channel_id for c in channels}), 11)
        self.assertEqual(len([c for c in channels if not c.events_only]), 10)
        self.assertEqual(
            [c for c in channels if c.events_only],
            [youtube.Channel("hoyofair", "HoYoFair", "UCb7ve-ncnLh41F4sYpFTcXA", events_only=True)],
        )
        self.assertEqual(next(c for c in channels if c.key == "wuwa"), CHANNEL)
        self.assertEqual(CHANNEL.webhook_secret, "DISCORD_WEBHOOK_YOUTUBE_WUWA")
        row = {"key": CHANNEL.key, "name": CHANNEL.name, "channel_id": CHANNEL.channel_id}
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "channels.json"
            for rows in (None, {}, [row, row], [dict(row, key="WUWA")], [dict(row, channel_id="bad")],
                         [dict(row, name="line\nbreak")], [dict(row, webhook="not allowed")],
                         [dict(row, events_only="yes")], [dict(row, events_only=1)]):
                path.write_text(json.dumps(rows))
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    youtube.load_channels(path)

    def test_documented_api_only_key_in_header_no_redirects_retries_or_query_secret(self):
        fetcher = APIFetcher()
        result = self.read(fetcher)
        self.assertEqual(result.uploads, (youtube.Upload(OLD, "Fixture & title", 1796086800),))
        self.assertEqual(result.playlist_id, PLAYLIST)
        self.assertEqual(result.pages, 1)
        self.assertIsInstance(result.checked_ts, int)
        self.assertEqual([url for url, _ in fetcher.calls], [youtube.API + r for r in ("channels", "playlistItems", "videos")])
        for url, kwargs in fetcher.calls:
            self.assertEqual(kwargs["headers"]["X-Goog-Api-Key"], KEY)
            self.assertNotIn(KEY, url + repr(kwargs["params"]) + repr(result))
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(kwargs["retries"], 0)
            self.assertEqual(kwargs["timeout"], 8)
        self.assertEqual(fetcher.calls[1][1]["params"]["maxResults"], 50)

    def test_missing_key_is_zero_requests_and_no_baseline(self):
        fetcher = APIFetcher()
        result = asyncio.run(youtube.fetch_uploads(fetcher, CHANNEL, ""))
        self.assertIsNone(result.uploads)
        self.assertEqual(result.error, "YouTube API key not configured")
        self.assertFalse(fetcher.calls)

    def test_saved_mapping_skips_channel_request_and_known_confirmed_ids_skip_metadata(self):
        fetcher = APIFetcher()
        known = {OLD: {"status": "posted", "published_ts": 1}}
        result = self.read(fetcher, playlist_id=PLAYLIST, known=known)
        self.assertEqual(len(fetcher.calls), 1)
        self.assertEqual(result.uploads[0].video_id, OLD)
        self.assertFalse(result.uploads[0].ready)
        self.assertEqual(result.uploads[0].published_ts, 1)

    def test_multiple_uploads_identical_timestamps_dedup_and_oldest_first(self):
        fetcher = APIFetcher(pages={None: {"items": [item(NEW), item(OLD), item(NEW)]}}, videos=[video(NEW), video(OLD)])
        self.assertEqual([u.video_id for u in self.read(fetcher).uploads], [OLD, NEW])
        self.assertEqual(fetcher.calls[-1][1]["params"]["id"], NEW + "," + OLD)

    def test_pagination_to_overlap_and_pending_outside_window_gets_validated(self):
        fetcher = APIFetcher(pages={None: {"items": [item(NEW)], "nextPageToken": "two"},
                                  "two": {"items": [item(OLD)], "nextPageToken": "more"}}, videos=[video(NEW), video(OLD)])
        result = self.read(fetcher, known={OLD: {"status": "pending", "published_ts": 1}}, playlist_id=PLAYLIST)
        self.assertEqual(result.pages, 2)
        self.assertEqual({u.video_id for u in result.uploads if u.ready}, {OLD, NEW})
        self.assertEqual(fetcher.calls[1][1]["params"]["pageToken"], "two")
        fetcher = APIFetcher(pages={None: {"items": [item(NEW)]}}, videos=[video(NEW), video(OLD)])
        result = self.read(fetcher, known={OLD: {"status": "pending", "published_ts": 1}})
        self.assertEqual({u.video_id for u in result.uploads if u.ready}, {OLD, NEW})

    def test_missing_overlap_window_limit_and_repeated_token_are_fail_closed(self):
        for pages in ({None: {"items": [item(NEW)], "nextPageToken": "two"},
                       "two": {"items": [], "nextPageToken": "three"},
                       "three": {"items": [], "nextPageToken": "four"}},
                      {None: {"items": [], "nextPageToken": "loop"}, "loop": {"items": [], "nextPageToken": "loop"}}):
            fetcher = APIFetcher(pages=pages)
            result = self.read(fetcher, known={OLD: {"status": "posted", "published_ts": 1}})
            self.assertIsNone(result.uploads)
            self.assertLessEqual(len(fetcher.calls), 4)
            self.assertFalse(any(url.endswith("videos") for url, _ in fetcher.calls))

    def test_api_errors_malformed_responses_and_wrong_identities_never_become_empty_success(self):
        for body in (None, {}, {"error": {"message": KEY}}, {"items": "invalid"}, {"items": []},
                     {"items": [{"id": OTHER.channel_id}]}):
            fetcher = type("Bad", (), {"get_json": AsyncMock(return_value=body)})()
            result = self.read(fetcher)
            self.assertIsNone(result.uploads)
            self.assertNotIn(KEY, repr(result))
        for bad in (item(channel=OTHER), {"snippet": {}, "contentDetails": {"videoId": "invalid"}}):
            self.assertIsNone(self.read(APIFetcher(pages={None: {"items": [bad]}})).uploads)
        for bad in (video(channel=OTHER), video(stamp="invalid"), video(stamp="2026-01-01T00:00:00")):
            self.assertIsNone(self.read(APIFetcher(videos=[bad])).uploads)
        fetcher = type("Throwing", (), {"get_json": AsyncMock(side_effect=RuntimeError(KEY))})()
        self.assertNotIn(KEY, repr(self.read(fetcher)))

    def test_empty_playlist_valid_but_missing_initial_video_metadata_does_not_seed(self):
        self.assertEqual(self.read(APIFetcher(pages={None: {"items": []}})).uploads, ())
        self.assertIsNone(self.read(APIFetcher(videos=[])).uploads)
        self.assertIsNone(self.read(APIFetcher(videos=[video(privacy="private")])).uploads)
        # Existing pending IDs survive omissions without turning an inaccessible ID into a POST.
        result = self.read(APIFetcher(videos=[]), known={OLD: {"status": "pending", "published_ts": 1}})
        self.assertEqual(result.uploads, ())

    def test_premiere_live_regular_and_short_share_identity_not_duration_heuristics(self):
        upcoming = self.read(APIFetcher(videos=[video(live="upcoming")])).uploads[0]
        self.assertFalse(upcoming.ready)
        for live in ("live", "none"):
            self.assertTrue(self.read(APIFetcher(videos=[video(live=live)])).uploads[0].ready)

    def test_video_metadata_batched_at_50_and_pending_checks_bounded(self):
        ids = [f"{i:011d}" for i in range(51)]
        fetcher = APIFetcher(videos=[video(v) for v in ids])
        result = asyncio.run(youtube.video_metadata(fetcher, KEY, CHANNEL, ids))
        self.assertEqual(len(result), 51)
        self.assertEqual([len(c[1]["params"]["id"].split(",")) for c in fetcher.calls], [50, 1])
        known = {v: {"status": "pending", "published_ts": i + 1} for i, v in enumerate(ids)}
        self.assertEqual(youtube.pending_ids(known), ids[:50])

    def test_request_budget_and_invalid_playlist_prevent_http(self):
        fetcher = APIFetcher()
        self.assertIsNone(self.read(fetcher, deadline=0).uploads)
        self.assertFalse(fetcher.calls)
        self.assertIsNone(self.read(fetcher, playlist_id="https://evil.invalid").uploads)
        self.assertFalse(fetcher.calls)


class YouTubeDeliveryTests(unittest.TestCase):
    def context(self, path, **env):
        from types import SimpleNamespace

        from gamexpress.config import load_settings
        from gamexpress.discord import SendResult
        from gamexpress.state import State

        opts = {"ONLY": "youtube", "GAME": "wuwa", "YOUTUBE_API_KEY": "api-fixture", CHANNEL.webhook_secret:
                "https://discord.com/api/webhooks/100000000000000001/fixture", **env}
        return SimpleNamespace(settings=load_settings(opts), active=True, youtube_authorized=True,
            state=State.load(path), now=1800000000, candidate_deadline=None, report=[], warnings=[], errors=[],
            fetcher=SimpleNamespace(), webhook=SimpleNamespace(unconfirmed_post=False,
            send_plain=AsyncMock(return_value=SendResult(True, 200, message_id="123")),
            fetch=AsyncMock(), edit_plain=AsyncMock(return_value=SendResult(True, 200, message_id="123"))))

    def execute(self, ctx, uploads, *, preview=True, clock=None, source_error=None):
        from gamexpress import youtube as delivery

        pending = [youtube.Upload(vid, "pending", row["published_ts"], ready=preview)
                   for record in ctx.state.data.get("youtube", {}).values() if isinstance(record, dict)
                   for vid, row in record.get("videos", {}).items() if isinstance(row, dict) and row.get("status") == "pending"]
        observed = None if uploads is None else tuple(
            youtube.Upload(u.video_id, u.title, u.published_ts, ready=preview and u.ready) for u in uploads)
        if observed is not None:
            observed += tuple(u for u in pending if u.video_id not in {x.video_id for x in observed})
        with patch.object(youtube, "load_channels", return_value=(CHANNEL, OTHER)), \
             patch.object(youtube, "fetch_uploads", new_callable=AsyncMock,
                          return_value=youtube.Discovery(CHANNEL, observed, playlist_id="UUfixture"), side_effect=source_error) as api_mock, \
             patch.object(youtube, "fetch_pending", new_callable=AsyncMock, return_value=tuple(pending)) as check, \
             patch.object(delivery.time, "time", side_effect=clock, return_value=ctx.now):
            asyncio.run(delivery.run(ctx))
        return api_mock, check

    def seeded(self, path):
        ctx = self.context(path)
        self.execute(ctx, (youtube.Upload("NAKZwsghrDg", "baseline", 1),))
        self.assertFalse(ctx.webhook.send_plain.called)
        return self.context(path)

    def test_api_adoption_preserves_receipts_and_catches_new_ids_without_old_archive_flood(self):
        from gamexpress import youtube as delivery

        ancient = "VnFwQQD3z1U"
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.context(path)
            ctx.fetcher = APIFetcher()
            with patch.object(youtube, "load_channels", return_value=(CHANNEL,)):
                asyncio.run(delivery.run(ctx))
            baseline = copy.deepcopy(ctx.state.data["youtube"]["wuwa"]["videos"][OLD])
            # Emulate an established pre-upgrade ledger; no reset or separate migration command.
            record = ctx.state.data["youtube"]["wuwa"]
            for key in ("api_backend", "uploads_playlist_id", "api_history_floor_ts"):
                del record[key]
            ctx.state.save()
            ctx = self.context(path)
            ctx.fetcher = APIFetcher(pages={None: {"items": [item(NEW), item(OLD), item(ancient)]}},
                                     videos=[video(NEW, stamp="2026-12-02T00:00:00Z"),
                                             video(ancient, stamp="2020-01-01T00:00:00Z")])
            with patch.object(youtube, "load_channels", return_value=(CHANNEL,)):
                asyncio.run(delivery.run(ctx))
            ctx.webhook.send_plain.assert_awaited_once_with(ctx.settings.env[CHANNEL.webhook_secret], delivery._payload(CHANNEL, NEW))
            record = ctx.state.data["youtube"]["wuwa"]
            self.assertEqual(record["videos"][OLD], baseline)
            self.assertEqual(record["videos"][ancient]["status"], "seeded")
            self.assertEqual(record["videos"][NEW]["status"], "posted")
            self.assertEqual(record["api_backend"], youtube.BACKEND)
            self.assertEqual(record["api_history_floor_ts"], 1796086800)
            self.assertEqual(ctx.youtube_channels[0]["new"], 1)
            self.assertEqual(ctx.youtube_channels[0]["archived"], 1)
            self.assertEqual(ctx.youtube_channels[0]["posted"], 1)
            self.assertEqual(ctx.youtube_channels[0]["pending"], 0)
            before = path.read_bytes()
            ctx = self.context(path)
            ctx.fetcher = APIFetcher(pages={None: {"items": [item(NEW), item(OLD), item(ancient)]}})
            with patch.object(youtube, "load_channels", return_value=(CHANNEL,)):
                asyncio.run(delivery.run(ctx))
            self.assertEqual(path.read_bytes(), before)
            ctx.webhook.send_plain.assert_not_called()
            self.assertEqual([url for url, _ in ctx.fetcher.calls], [youtube.API + "playlistItems"])

    def test_initial_upcoming_is_pending_then_live_once_without_waiting_for_oembed(self):
        from gamexpress import youtube as delivery

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            for live, expected_posts in (("upcoming", 0), ("upcoming", 0), ("live", 1), ("none", 0)):
                ctx = self.context(path)
                ctx.fetcher = APIFetcher(videos=[video(live=live)])
                with patch.object(youtube, "load_channels", return_value=(CHANNEL,)):
                    asyncio.run(delivery.run(ctx))
                self.assertEqual(ctx.webhook.send_plain.await_count, expected_posts)
                self.assertTrue(all(url.startswith(youtube.API) for url, _ in ctx.fetcher.calls))
                self.assertFalse(ctx.errors)
            self.assertEqual(ctx.state.data["youtube"]["wuwa"]["videos"][OLD]["status"], "posted")

    def test_key_removal_defers_existing_pending_without_reseeding_or_sending(self):
        from gamexpress import youtube as delivery

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            self.execute(ctx, (youtube.Upload(NEW, "pending", 2),), preview=False)
            ctx = self.context(path, YOUTUBE_API_KEY="")
            ctx.fetcher = APIFetcher()
            before = copy.deepcopy(ctx.state.data)
            with patch.object(youtube, "load_channels", return_value=(CHANNEL,)):
                asyncio.run(delivery.run(ctx))
            self.assertEqual(ctx.state.data, before)
            self.assertFalse(ctx.fetcher.calls or ctx.webhook.send_plain.called or ctx.errors)
            self.assertTrue(ctx.warnings)

    def test_playlist_failure_uses_official_api_to_validate_pending_not_an_unchecked_post(self):
        from gamexpress import youtube as delivery

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            self.execute(ctx, (youtube.Upload(NEW, "pending", 2),), preview=False)
            ctx = self.context(path)
            class PartialFailure(APIFetcher):
                async def get_json(self, url, **kwargs):
                    if url.endswith("playlistItems"):
                        self.calls.append((url, kwargs))
                        return None
                    return await super().get_json(url, **kwargs)
            ctx.fetcher = PartialFailure(videos=[video(NEW)])
            with patch.object(youtube, "load_channels", return_value=(CHANNEL,)):
                asyncio.run(delivery.run(ctx))
            self.assertEqual([url for url, _ in ctx.fetcher.calls], [youtube.API + "playlistItems", youtube.API + "videos"])
            ctx.webhook.send_plain.assert_awaited_once()
            self.assertEqual(ctx.state.data["youtube"]["wuwa"]["videos"][NEW]["status"], "posted")

    def test_retirement_and_invalid_api_binding_precede_all_source_requests(self):

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            with patch("gamexpress.lifecycle.retired_games", return_value={CHANNEL.key}):
                f, pending = self.execute(ctx, ())
            self.assertFalse(f.called or pending.called)
            for field, value in (("api_backend", "unknown"), ("uploads_playlist_id", "https://invalid"),
                                 ("api_history_floor_ts", True)):
                ctx = self.context(path)
                ctx.state.data["youtube"]["wuwa"][field] = value
                f, pending = self.execute(ctx, ())
                self.assertFalse(f.called or pending.called or ctx.webhook.send_plain.called)

    def test_all_ten_channels_and_more_than_five_each_deliver_in_one_run_then_deduplicate(self):
        from gamexpress import youtube as delivery

        channels = tuple(c for c in youtube.load_channels() if not c.events_only)
        class TenChannelFetcher:
            def __init__(self, count):
                self.calls, self.count = [], count
                self.playlists = {"UU" + str(i): c for i, c in enumerate(channels)}
                self.rows = [video(f"{i * 100 + n:011d}", channel=c,
                                   stamp=f"2026-12-0{1 if n == 0 else 2}T00:00:00Z")
                             for i, c in enumerate(channels) for n in range(count)]

            async def get_json(self, url, **kwargs):
                self.calls.append(url)
                params = kwargs["params"]
                if url.endswith("channels"):
                    c = next(c for c in channels if c.channel_id == params["id"])
                    playlist = next(p for p, owner in self.playlists.items() if owner == c)
                    return {"items": [{"id": c.channel_id, "contentDetails": {"relatedPlaylists": {"uploads": playlist}}}]}
                if url.endswith("playlistItems"):
                    c = self.playlists[params["playlistId"]]
                    return {"items": [item(v["id"], channel=c) for v in self.rows if v["snippet"]["channelId"] == c.channel_id]}
                if url.endswith("videos"):
                    return {"items": [v for v in self.rows if v["id"] in params["id"].split(",")]}
                raise AssertionError("Unexpected endpoint")

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            routes = {c.webhook_secret: f"https://discord.com/api/webhooks/{100000000000000001 + i}/fixture"
                      for i, c in enumerate(channels)}
            ctx = self.context(path, GAME="", **routes)
            ctx.fetcher = TenChannelFetcher(1)
            asyncio.run(delivery.run(ctx))
            ctx.webhook.send_plain.assert_not_called()
            self.assertEqual(len(ctx.youtube_channels), 10)
            self.assertTrue(all(r["status"] == "baseline seeded" for r in ctx.youtube_channels))
            baseline = copy.deepcopy(ctx.state.data)
            ctx = self.context(path, GAME="", **routes)
            ctx.fetcher = TenChannelFetcher(7)
            asyncio.run(delivery.run(ctx))
            # Sixty real-adapter candidates, with six per channel, not merely a larger constant.
            self.assertEqual(ctx.webhook.send_plain.await_count, 60)
            self.assertEqual(len(ctx.youtube_deliveries), 60)
            for i, c in enumerate(channels):
                expected = [delivery._payload(c, f"{i * 100 + n:011d}") for n in range(1, 7)]
                calls = [call.args[1] for call in ctx.webhook.send_plain.await_args_list if call.args[0] == routes[c.webhook_secret]]
                self.assertEqual(calls, expected)
                self.assertEqual(ctx.state.data["youtube"][c.key]["videos"][f"{i * 100:011d}"],
                                 baseline["youtube"][c.key]["videos"][f"{i * 100:011d}"])
            self.assertTrue(all(r["posted"] == 6 and r["pending"] == 0 and r["status"] == "delivered"
                                for r in ctx.youtube_channels))
            ctx = self.context(path, GAME="", **routes)
            ctx.fetcher = TenChannelFetcher(7)
            before = path.read_bytes()
            asyncio.run(delivery.run(ctx))
            ctx.webhook.send_plain.assert_not_called()
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(len(ctx.fetcher.calls), 10)  # cached mapping/known IDs: playlists only

    def test_after_fifth_send_deadline_still_defers_safely_and_reports_remaining_ids(self):
        from gamexpress import youtube as delivery

        with tempfile.TemporaryDirectory() as td:
            ctx = self.seeded(Path(td) / "state.json")
            uploads = tuple(youtube.Upload(f"{n:011d}", "new", 2) for n in range(7))
            ctx.candidate_deadline = 1000
            with patch.object(delivery.time, "monotonic", side_effect=lambda: 980 if ctx.webhook.send_plain.await_count >= 5 else 0):
                self.execute(ctx, uploads)
            self.assertEqual(ctx.webhook.send_plain.await_count, 5)
            self.assertEqual(ctx.youtube_channels[0]["status"], "budget deferred")
            self.assertEqual(ctx.youtube_channels[0]["posted"], 5)
            self.assertEqual(ctx.youtube_channels[0]["ready_pending"], 2)
            self.assertEqual(ctx.youtube_channels[0]["pending"], 2)

    def test_rate_limit_after_fifth_send_stops_channel_without_retry_and_preserves_pending(self):
        from gamexpress.discord import SendResult

        with tempfile.TemporaryDirectory() as td:
            ctx = self.seeded(Path(td) / "state.json")
            uploads = tuple(youtube.Upload(f"{n:011d}", "new", 2) for n in range(8))
            ctx.webhook.send_plain.side_effect = [SendResult(True, 200, message_id=str(n + 1)) for n in range(5)] + [SendResult(False, 429)]
            self.execute(ctx, uploads)
            self.assertEqual(ctx.webhook.send_plain.await_count, 6)
            self.assertEqual(ctx.youtube_channels[0]["status"], "delivery rejected")
            self.assertEqual(ctx.youtube_channels[0]["posted"], 5)
            self.assertEqual(ctx.youtube_channels[0]["pending"], 3)
            self.assertIn("429", ctx.youtube_channels[0]["detail"])
            self.assertFalse(ctx.errors)

    def test_unknown_sixth_send_holds_without_sending_seventh_and_reports_uncertainty(self):
        from gamexpress.discord import SendResult

        with tempfile.TemporaryDirectory() as td:
            ctx = self.seeded(Path(td) / "state.json")
            uploads = tuple(youtube.Upload(f"{n:011d}", "new", 2) for n in range(8))
            ctx.webhook.send_plain.side_effect = [SendResult(True, 200, message_id=str(n + 1)) for n in range(5)] + [SendResult(False, 500, ambiguous=True)]
            self.execute(ctx, uploads)
            self.assertEqual(ctx.webhook.send_plain.await_count, 6)
            self.assertEqual(ctx.youtube_channels[0]["status"], "delivery unconfirmed")
            self.assertEqual(ctx.youtube_channels[0]["posted"], 5)
            self.assertEqual(len(ctx.youtube_deliveries), 5)
            self.assertTrue(ctx.errors)
            before = ctx.webhook.send_plain.await_count
            self.execute(ctx, uploads)
            self.assertEqual(ctx.webhook.send_plain.await_count, before)
            self.assertEqual(ctx.youtube_channels[0]["status"], "held")

    def test_baseline_id_identity_pending_reload_same_timestamp_and_plain_payload(self):
        from gamexpress import youtube as delivery

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            fresh = youtube.Upload("m9bFS7JHFUQ", "new", 1)  # same timestamp as baseline
            self.execute(ctx, (fresh,), preview=False)
            self.assertFalse(ctx.errors)
            self.assertFalse(ctx.webhook.send_plain.called)
            self.assertEqual(ctx.state.data["youtube"]["wuwa"]["videos"][fresh.video_id]["status"], "pending")
            ctx = self.context(path)
            def send(hook, payload):
                from gamexpress.discord import SendResult
                stored = json.loads(path.read_text())
                self.assertEqual(stored["youtube"]["wuwa"]["videos"][fresh.video_id]["status"], "posting")
                self.assertEqual(payload, delivery._payload(CHANNEL, fresh.video_id))
                self.assertEqual(set(payload), {"content", "allowed_mentions"})
                return SendResult(True, 200, message_id="123")
            ctx.webhook.send_plain.side_effect = send
            self.execute(ctx, ())  # pending is not dropped outside current playlist window
            self.assertEqual(ctx.webhook.send_plain.await_count, 1)
            self.assertEqual(json.loads(path.read_text())["youtube"]["wuwa"]["videos"][fresh.video_id]["status"], "posted")
            ctx = self.context(path)
            api_mock, check = self.execute(ctx, (youtube.Upload(fresh.video_id, "changed title", 42),))
            self.assertFalse(check.called or ctx.webhook.send_plain.called)
            self.assertEqual(set(ctx.state.data["youtube"]["wuwa"]["videos"]), {"NAKZwsghrDg", "m9bFS7JHFUQ"})

    def test_delivery_clock_records_confirmation_not_run_start_and_first_seen_survives_reload(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            fresh = youtube.Upload("m9bFS7JHFUQ", "new", ctx.now - 1200)
            self.execute(ctx, (fresh,), preview=False)
            self.assertEqual(ctx.state.data["youtube"]["wuwa"]["videos"][fresh.video_id]["first_seen_ts"], ctx.now)
            ctx = self.context(path)
            self.execute(ctx, (), clock=lambda: ctx.now + 90)
            saved = json.loads(path.read_text())["youtube"]["wuwa"]["videos"][fresh.video_id]
            self.assertEqual(saved["first_seen_ts"], ctx.now)
            self.assertEqual(saved["posted_ts"], ctx.now + 90)
            self.assertEqual(ctx.youtube_deliveries, [{"channel": CHANNEL.name, "video_id": fresh.video_id,
                "published_ts": ctx.now - 1200, "first_seen_ts": ctx.now, "confirmed_ts": ctx.now + 90}])
            self.assertEqual(ctx.youtube_channels[0]["posted"], 1)
            self.assertEqual(ctx.youtube_channels[0]["pending"], 0)

    def test_pending_delivery_survives_playlist_outage_or_reader_exception(self):
        from gamexpress.models import RetryableWarning

        for error in (None, RuntimeError("reader unavailable")):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "state.json"
                ctx = self.seeded(path)
                self.execute(ctx, (youtube.Upload("m9bFS7JHFUQ", "new", 2),), preview=False)
                ctx = self.context(path)
                self.execute(ctx, None, source_error=error)
                self.assertEqual(ctx.webhook.send_plain.await_count, 1)
                self.assertEqual(ctx.state.data["youtube"]["wuwa"]["videos"]["m9bFS7JHFUQ"]["status"], "posted")
                self.assertFalse(ctx.errors)
                self.assertTrue(ctx.warnings and all(isinstance(w, RetryableWarning) for w in ctx.warnings))
                ctx = self.context(path)
                self.execute(ctx, None, source_error=error)
                self.assertFalse(ctx.webhook.send_plain.called)

    def test_first_playlist_outage_never_establishes_baseline_and_cold_pending_never_posts(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.context(path)
            _, check = self.execute(ctx, None)
            self.assertFalse(check.called or ctx.webhook.send_plain.called or path.exists())
            ctx = self.seeded(path)
            self.execute(ctx, (youtube.Upload("m9bFS7JHFUQ", "new", 2),), preview=False)
            ctx = self.context(path)
            self.execute(ctx, None, preview=False)
            self.assertFalse(ctx.webhook.send_plain.called or ctx.errors)
            self.assertEqual(ctx.state.data["youtube"]["wuwa"]["videos"]["m9bFS7JHFUQ"]["status"], "pending")

    def test_existing_pending_without_observation_timestamp_is_not_reseeded_or_backdated(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            ctx.state.data["youtube"]["wuwa"]["videos"]["m9bFS7JHFUQ"] = {"status": "pending", "published_ts": 2}
            ctx.state.save()
            self.execute(ctx, ())
            saved = json.loads(path.read_text())["youtube"]["wuwa"]["videos"]["m9bFS7JHFUQ"]
            self.assertNotIn("first_seen_ts", saved)
            self.assertEqual(saved["status"], "posted")
            self.assertIsNone(ctx.youtube_deliveries[0]["first_seen_ts"])

    def test_pending_outage_retry_never_bypasses_pause_routes_or_ambiguous_fence(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            self.execute(ctx, (youtube.Upload("m9bFS7JHFUQ", "new", 2),), preview=False)
            for env in ({"ENABLED_FEATURES": "none"}, {CHANNEL.webhook_secret: ""},
                        {CHANNEL.webhook_secret: "https://discord.com/api/webhooks/100000000000000002/changed"},
                        {"INSTANCE_ROLE": "standby"}):
                ctx = self.context(path, **env)
                f, check = self.execute(ctx, None)
                self.assertFalse(f.called or check.called or ctx.webhook.send_plain.called)
            ctx = self.context(path)
            ctx.webhook.unconfirmed_post = True
            f, check = self.execute(ctx, None)
            self.assertFalse(f.called or check.called or ctx.webhook.send_plain.called)

    def test_repair_grace_uses_wall_clock_instead_of_stale_run_start(self):
        from gamexpress import youtube as delivery

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            self.execute(ctx, (youtube.Upload("m9bFS7JHFUQ", "new", 2),))
            ctx = self.context(path, YOUTUBE_REPAIR="wuwa:m9bFS7JHFUQ")
            ctx.webhook.fetch.return_value = {"id": "123", "content": delivery._payload(CHANNEL, "m9bFS7JHFUQ")["content"], "embeds": []}
            self.execute(ctx, (), clock=lambda: ctx.now + 61)
            self.assertEqual(ctx.webhook.edit_plain.await_count, 1)
            self.assertFalse(ctx.webhook.send_plain.called)

    def test_up_to_date_api_has_per_run_freshness_diagnostics_without_state_churn(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            before = path.read_bytes()
            self.execute(ctx, (youtube.Upload("NAKZwsghrDg", "baseline", 1),))
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(ctx.youtube_channels[0]["latest_id"], "NAKZwsghrDg")
            self.assertEqual(ctx.youtube_channels[0]["status"], "up to date")
            self.assertFalse(ctx.youtube_deliveries)
            self.assertFalse(ctx.webhook.send_plain.called)

    def test_global_pause_passive_test_and_missing_routes_have_zero_requests(self):
        with tempfile.TemporaryDirectory() as td:
            for env in ({"ENABLED_FEATURES": "none"}, {CHANNEL.webhook_secret: " "},
                        {CHANNEL.webhook_secret: "", "FORCE_WEBHOOK": "ignored"},
                        {"TEST_MODE": "1"}, {CHANNEL.webhook_secret: "https://evil.example/webhook"}):
                ctx = self.context(Path(td) / "state.json", **env)
                api_mock, check = self.execute(ctx, ())
                self.assertFalse(api_mock.called or check.called or ctx.webhook.send_plain.called)
            for active, authorized, role in ((False, True, "primary"), (True, False, "primary"), (True, True, "standby")):
                ctx = self.context(Path(td) / "state.json", INSTANCE_ROLE=role)
                ctx.active, ctx.youtube_authorized = active, authorized
                api_mock, check = self.execute(ctx, ())
                self.assertFalse(api_mock.called or check.called)

    def test_route_removal_rotation_missing_or_malformed_ledger_never_reseeds(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            self.seeded(path)
            for env in ({CHANNEL.webhook_secret: ""}, {CHANNEL.webhook_secret:
                        "https://discord.com/api/webhooks/100000000000000002/changed"}):
                ctx = self.context(path, **env)
                api_mock, check = self.execute(ctx, ())
                self.assertFalse(api_mock.called or check.called or ctx.webhook.send_plain.called)
            for damaged in ({}, {"wuwa": []}):
                ctx = self.context(path)
                ctx.state.data["youtube"] = damaged
                api_mock, check = self.execute(ctx, ())
                self.assertFalse(api_mock.called or check.called or ctx.webhook.send_plain.called)

    def test_ambiguous_send_and_crash_preserve_intent_without_retry(self):
        from gamexpress.discord import SendResult
        from gamexpress.state import State

        for result in (SendResult(False, 500, ambiguous=True), SendResult(True, 200)):
            with tempfile.TemporaryDirectory() as td:
                path = Path(td) / "state.json"
                ctx = self.seeded(path)
                ctx.webhook.send_plain.return_value = result
                self.execute(ctx, (youtube.Upload("m9bFS7JHFUQ", "new", 2),))
                self.assertTrue(ctx.errors)
                self.assertEqual(ctx.webhook.send_plain.await_count, 1)
                ctx = self.context(path)
                f, check = self.execute(ctx, ())
                self.assertFalse(f.called or check.called or ctx.webhook.send_plain.called)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            ctx.webhook.send_plain.side_effect = RuntimeError("crash after request started")
            with self.assertRaises(RuntimeError):
                self.execute(ctx, (youtube.Upload("m9bFS7JHFUQ", "new", 2),))
            self.assertEqual(State.load(path).data["youtube"]["wuwa"]["videos"]["m9bFS7JHFUQ"]["status"], "posting")
            f, check = self.execute(self.context(path), ())
            self.assertFalse(f.called or check.called)

    def test_definite_rejection_remains_pending_and_save_failure_prevents_send(self):
        from gamexpress.discord import SendResult

        for status in (0, 400, 401, 403, 404, 429):
            with tempfile.TemporaryDirectory() as td:
                path = Path(td) / "state.json"
                ctx = self.seeded(path)
                ctx.webhook.send_plain.return_value = SendResult(False, status)
                self.execute(ctx, (youtube.Upload("m9bFS7JHFUQ", "new", 2),))
                self.assertFalse(ctx.errors)
                self.assertEqual(ctx.state.data["youtube"]["wuwa"]["videos"]["m9bFS7JHFUQ"]["status"], "pending")
        with tempfile.TemporaryDirectory() as td:
            ctx = self.seeded(Path(td) / "state.json")
            with patch.object(ctx.state, "save", side_effect=OSError("disk full")), self.assertRaises(OSError):
                self.execute(ctx, (youtube.Upload("m9bFS7JHFUQ", "new", 2),))
            self.assertFalse(ctx.webhook.send_plain.called)

    def test_source_outage_isolated_across_channels_and_retryable_not_global_hold(self):
        from gamexpress import youtube as delivery
        from gamexpress.models import RetryableWarning

        with tempfile.TemporaryDirectory() as td:
            ctx = self.context(Path(td) / "state.json", GAME="", **{OTHER.webhook_secret:
                               "https://discord.com/api/webhooks/100000000000000002/fixture"})
            with patch.object(youtube, "load_channels", return_value=(CHANNEL, OTHER)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, side_effect=[
                     youtube.Discovery(CHANNEL, None), youtube.Discovery(OTHER, (), playlist_id="UUother")]) as f:
                asyncio.run(delivery.run(ctx))
            self.assertEqual(f.await_count, 2)
            self.assertTrue(all(isinstance(w, RetryableWarning) for w in ctx.warnings))
            self.assertFalse(ctx.errors)
            self.assertNotIn("wuwa", ctx.state.data["youtube"])
            self.assertTrue(ctx.state.data["youtube"]["zzz"]["baseline"])

    def test_optional_nonfresh_repair_is_one_patch_and_never_a_repost(self):
        from gamexpress import youtube as delivery

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            self.execute(ctx, (youtube.Upload("m9bFS7JHFUQ", "new", 2),))
            ctx = self.context(path, YOUTUBE_REPAIR="wuwa:m9bFS7JHFUQ")
            ctx.now += 86400
            ctx.webhook.fetch.return_value = {"id": "123", "content": delivery._payload(CHANNEL, "m9bFS7JHFUQ")["content"], "embeds": []}
            f, check = self.execute(ctx, ())
            self.assertFalse(f.called or check.called or ctx.webhook.send_plain.called)
            ctx.webhook.edit_plain.assert_awaited_once_with(ctx.settings.env[CHANNEL.webhook_secret], "123",
                delivery._payload(CHANNEL, "m9bFS7JHFUQ", share=True))
            ctx = self.context(path, YOUTUBE_REPAIR="wuwa:m9bFS7JHFUQ")
            self.execute(ctx, ())
            self.assertFalse(ctx.webhook.fetch.called or ctx.webhook.edit_plain.called)

    def test_repair_dryrun_resolved_deleted_changed_and_too_fresh_make_no_patch(self):
        from gamexpress import youtube as delivery

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            self.execute(ctx, (youtube.Upload("m9bFS7JHFUQ", "new", 2),))
            for message in (None, {"id": "123", "content": "edited by someone", "embeds": []},
                            {"id": "123", "content": delivery._payload(CHANNEL, "m9bFS7JHFUQ")["content"],
                             "embeds": [{"type": "video"}]}):
                ctx = self.context(path, YOUTUBE_REPAIR="wuwa:m9bFS7JHFUQ")
                ctx.now += 86400
                ctx.webhook.fetch.return_value = message
                self.execute(ctx, ())
                self.assertFalse(ctx.webhook.edit_plain.called or ctx.webhook.send_plain.called)
            for env in ({"DRY_RUN": "1"}, {}):
                ctx = self.context(path, YOUTUBE_REPAIR="wuwa:m9bFS7JHFUQ", **env)
                self.execute(ctx, ())
                self.assertFalse(ctx.webhook.fetch.called or ctx.webhook.edit_plain.called or ctx.webhook.send_plain.called)

    def test_default_feature_and_canonical_dedicated_route_no_fallback(self):
        from gamexpress.config import load_settings

        self.assertIn("youtube", load_settings({}).features)
        for token in ("none", "off", "standby", "0"):
            self.assertNotIn("youtube", load_settings({"ENABLED_FEATURES": token}).features)
        s = load_settings({"FORCE_WEBHOOK": "ignored", "DISCORD_WEBHOOK_URL": "ignored",
                           "DISCORD_WEBHOOK_YOUTUBE": "ignored", "DISCORD_WEBHOOK_NEWS_WUWA": "ignored"})
        self.assertIsNone(s.webhook("youtube", "wuwa"))
        self.assertIsNone(s.mirror_webhook_source("youtube", "wuwa")[1])

    def test_youtube_variable_defaults_selectors_json_and_other_features(self):
        from gamexpress.config import load_settings

        default = load_settings({}).features
        for value in ('', ' ', 'on', 'ON', '1', 'true', 'yes'):
            with self.subTest(enabled=value):
                self.assertEqual(load_settings({'YOUTUBE_ENABLED': value}).features, default)
        for value in ('off', ' OFF ', '0', 'false', 'no', 'typo'):
            for selector in ({}, {'ENABLED_FEATURES': 'youtube'}, {'ONLY': 'youtube'}):
                with self.subTest(disabled=value, selector=selector):
                    settings = load_settings({**selector, 'YOUTUBE_ENABLED': value})
                    self.assertNotIn('youtube', settings.features)
                    self.assertEqual(settings.features, load_settings(selector).features - {'youtube'})
        self.assertEqual(load_settings({'YOUTUBE_ENABLED': 'off'}).features, default - {'youtube'})
        settings = load_settings({'GE_VARS_JSON': json.dumps({'YOUTUBE_ENABLED': 'off'})})
        self.assertEqual(settings.features, default - {'youtube'})
        self.assertNotIn('youtube', load_settings({'ENABLED_FEATURES': 'none', 'YOUTUBE_ENABLED': 'on'}).features)
        self.assertNotIn('youtube', load_settings({'ONLY': 'codes', 'YOUTUBE_ENABLED': 'on'}).features)
        self.assertIn('youtube', load_settings({'YOUTUBE_ENABLED': 'on',
                      'GE_VARS_JSON': json.dumps({'YOUTUBE_ENABLED': 'off'})}).features)

    def test_youtube_off_blocks_manifest_reads_repair_and_preserves_pending_receipts(self):
        from gamexpress import youtube as delivery

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'state.json'
            self.seeded(path)
            ctx = self.context(path)
            self.execute(ctx, (youtube.Upload('m9bFS7JHFUQ', 'confirmed', 2),))
            confirmed = json.loads(json.dumps(ctx.state.data['youtube']['wuwa']['videos']['m9bFS7JHFUQ']))
            pending = youtube.Upload('CvIycOsxBM8', 'pending', 3)
            ctx = self.context(path)
            self.execute(ctx, (pending,), preview=False)
            before = path.read_bytes()
            ledger = json.loads(json.dumps(ctx.state.data))
            for env in ({'YOUTUBE_ENABLED': 'off'},
                        {'GE_VARS_JSON': json.dumps({'YOUTUBE_ENABLED': 'off'})}):
                ctx = self.context(path, YOUTUBE_REPAIR='wuwa:m9bFS7JHFUQ', **env)
                # Execute directly: execute() intentionally mocks the manifest for other tests.
                with patch.object(youtube, 'load_channels', side_effect=AssertionError('disabled must not read manifest')), \
                     patch.object(youtube, 'fetch_uploads', new_callable=AsyncMock) as api_mock, \
                     patch.object(youtube, 'fetch_pending', new_callable=AsyncMock) as check:
                    asyncio.run(delivery.run(ctx))
                api_mock.assert_not_called()
                check.assert_not_called()
                ctx.webhook.send_plain.assert_not_called()
                ctx.webhook.fetch.assert_not_called()
                ctx.webhook.edit_plain.assert_not_called()
                self.assertEqual(ctx.state.data, ledger)
                self.assertEqual(path.read_bytes(), before)
            ctx = self.context(path, YOUTUBE_ENABLED='on')
            self.execute(ctx, (pending,))
            ctx.webhook.send_plain.assert_awaited_once()
            self.assertEqual(ctx.state.data['youtube']['wuwa']['videos']['m9bFS7JHFUQ'], confirmed)
            self.assertEqual(ctx.state.data['youtube']['wuwa']['videos']['NAKZwsghrDg']['status'], 'seeded')
            ctx = self.context(path)
            self.execute(ctx, (pending,))
            ctx.webhook.send_plain.assert_not_called()

    def test_live_workflow_passes_nonsecret_repository_variables(self):
        # This suite also runs in the minimal requirements-only research job.
        workflow = (ROOT / '.github/workflows/game_express.yml').read_text()
        monitor = workflow.split('  monitor:', 1)[1]
        self.assertIn('      GE_VARS_JSON: ${{ toJSON(vars) }}\n', monitor)


    def test_runner_variable_off_never_enters_notifier(self):
        from gamexpress import runner
        from gamexpress.config import load_settings

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'state.json'
            ctx = self.seeded(path)
            before = json.loads(json.dumps(ctx.state.data['youtube']))
            opts = load_settings({'ONLY': 'youtube', 'GAME': 'wuwa', 'STATE_PATH': str(path),
                                  'GE_VARS_JSON': json.dumps({'YOUTUBE_ENABLED': 'off'}),
                                  CHANNEL.webhook_secret: ctx.settings.env[CHANNEL.webhook_secret]})
            with patch.object(runner.youtube, 'run', new_callable=AsyncMock) as notify, \
                 patch.object(runner, 'gather_items', new_callable=AsyncMock) as other, \
                 patch.object(youtube, 'fetch_uploads', new_callable=AsyncMock) as api_mock:
                result = asyncio.run(runner.run_once(opts, session=object()))
            notify.assert_not_called()
            api_mock.assert_not_called()
            other.assert_not_called()
            self.assertEqual(result.state.data['youtube'], before)
            self.assertFalse(result.errors)

    def test_runner_reaches_youtube_after_guard_without_gathering_other_features(self):
        from gamexpress import runner
        from gamexpress.config import load_settings
        from gamexpress.state import State

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            state = State(path)
            state.data["candidate_news_storage"] = "shared-v1"
            state.save()
            opts = load_settings({"ONLY": "youtube", "GAME": "wuwa", "STATE_PATH": str(path),
                 CHANNEL.webhook_secret: "https://discord.com/api/webhooks/100000000000000001/fixture"})
            with patch("gamexpress.candidate_news_checkpoint.verify_monitor_run") as guard, \
                 patch.object(runner, "gather_items", new_callable=AsyncMock) as other, \
                 patch.object(youtube, "load_channels", return_value=(CHANNEL,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(CHANNEL, (), playlist_id="UUfixture")) as f:
                ctx = asyncio.run(runner.run_once(opts, session=object()))
            guard.assert_called_once()
            self.assertTrue(ctx.youtube_authorized)
            self.assertFalse(ctx.errors or other.called)
            self.assertEqual(f.await_count, 1)
            self.assertTrue(State.load(path).data["youtube"]["wuwa"]["baseline"])


class YouTubeTransportTests(unittest.TestCase):
    def transport(self, status=200, body='{"id":"123"}', error=None):
        from types import SimpleNamespace

        from gamexpress.discord import WebhookClient

        calls = []
        class Response:
            async def __aenter__(self):
                if error:
                    raise error
                return SimpleNamespace(status=status, text=AsyncMock(return_value=body))
            async def __aexit__(self, *args):
                return False
        def request(method, url, **kwargs):
            calls.append((method, url, kwargs))
            return Response()
        client = WebhookClient(SimpleNamespace(request=request))
        client._pace = AsyncMock()
        return client, calls

    def test_plain_post_uses_wait_true_no_components_and_preserves_native_link(self):
        from gamexpress.youtube import _payload
        client, calls = self.transport()
        payload = _payload(CHANNEL, "NAKZwsghrDg")
        result = asyncio.run(client.send_plain("https://discord.com/api/webhooks/100/fixture", payload))
        self.assertTrue(result.ok and not result.ambiguous)
        self.assertEqual(result.message_id, "123")
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][1].endswith("?wait=true"))
        self.assertEqual(calls[0][2]["json"], payload)
        self.assertFalse(calls[0][2]["allow_redirects"])

    def test_429_defers_but_5xx_timeout_and_missing_id_never_retry_a_post(self):
        from gamexpress.youtube import _payload
        for status, body, error, ambiguous in ((429, '{}', None, False), (500, '{}', None, True),
                (200, '{}', None, True), (200, '{}', asyncio.TimeoutError(), True)):
            with self.subTest(status=status, error=error):
                client, calls = self.transport(status, body, error)
                result = asyncio.run(client.send_plain("https://discord.com/api/webhooks/100/fixture", _payload(CHANNEL, "NAKZwsghrDg")))
                self.assertEqual(result.ambiguous, ambiguous)
                self.assertEqual(client.unconfirmed_post, ambiguous)
                self.assertEqual(len(calls), 1)

    def test_invalid_plain_payload_and_deleted_repair_never_post_replacements(self):
        from gamexpress.youtube import _payload
        client, calls = self.transport(404, '{}')
        result = asyncio.run(client.send_plain("https://discord.com/api/webhooks/100/fixture", {"content": "bad"}))
        self.assertFalse(result.ok or calls)
        result = asyncio.run(client.edit_plain("https://discord.com/api/webhooks/100/fixture", "123", _payload(CHANNEL, "NAKZwsghrDg", share=True)))
        self.assertFalse(result.ok)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "PATCH")


class YouTubeDiscordEventTests(unittest.TestCase):
    GUILD = "1234567890123456789"
    TOKEN = "secret-bot-token-value-123456"
    # Valid 1280x720 (0x0500 x 0x02d0) JPEG SOF0 + 120x90 (0x0078 x 0x005a) YouTube placeholder JPEG
    JPEG_BYTES = b"\xff\xd8\xff\xc0\x00\x0b\x08\x02\xd0\x05\x00\x01\x01\x11\x00\xff\xd9"
    PLACEHOLDER_120X90_JPEG = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x5a\x00\x78\x01\x01\x11\x00\xff\xd9"
    PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x05\x00\x00\x00\x02\xd0\x08\x02\x00\x00\x00"
    GIF_BYTES = b"GIF89a\x80\x02\x68\x01\x00\x00\x00;"

    def make_session(self, routes):
        from types import SimpleNamespace

        calls = []

        class FakeContent:
            def __init__(self, payload: bytes):
                self._payload = payload

            async def iter_chunked(self, size):
                for idx in range(0, len(self._payload), size):
                    yield self._payload[idx : idx + size]

        class Response:
            def __init__(self, spec):
                if callable(spec):
                    spec = spec()
                self._spec = spec

            async def __aenter__(self):
                if isinstance(self._spec, Exception):
                    raise self._spec
                status, body = self._spec[:2]
                headers = self._spec[2] if len(self._spec) > 2 else {}
                if isinstance(body, (dict, list)):
                    raw_text = json.dumps(body)
                    raw_bytes = raw_text.encode("utf-8")
                elif isinstance(body, bytes):
                    raw_bytes = body
                    raw_text = ""
                else:
                    raw_text = str(body)
                    raw_bytes = raw_text.encode("utf-8")
                return SimpleNamespace(
                    status=status,
                    headers=headers,
                    text=AsyncMock(return_value=raw_text),
                    content=FakeContent(raw_bytes),
                )

            async def __aexit__(self, *args):
                return False

        def request(method, url, **kwargs):
            calls.append((method, url, kwargs))
            key = (method, url)
            spec = routes.get(key)
            if isinstance(spec, list):
                item = spec.pop(0) if len(spec) > 1 else spec[0]
            elif spec is not None:
                item = spec
            else:
                raise AssertionError(f"unexpected HTTP call: {method} {url}")
            return Response(item)

        return SimpleNamespace(request=request), calls

    def make_ctx(self, path: Path, session, **extra_env):
        from types import SimpleNamespace

        from gamexpress.config import load_settings
        from gamexpress.discord import SendResult
        from gamexpress.state import State

        env = {
            "ONLY": "youtube",
            "GAME": "starrail",
            "YOUTUBE_API_KEY": "fixture-api-key",
            "DISCORD_WEBHOOK_YOUTUBE_STARRAIL": "https://discord.com/api/webhooks/100000000000000009/fixture",
            "DISCORD_BOT_TOKEN": self.TOKEN,
            "DISCORD_GUILD_ID": self.GUILD,
            **extra_env,
        }
        state = State.load(path)
        state.data["candidate_news_storage"] = "shared-v1"
        return SimpleNamespace(
            settings=load_settings(env),
            active=True,
            youtube_authorized=True,
            state=state,
            now=1764800000,
            candidate_deadline=None,
            report=[],
            warnings=[],
            errors=[],
            fetcher=SimpleNamespace(session=session),
            webhook=SimpleNamespace(
                session=session,
                unconfirmed_post=False,
                send_plain=AsyncMock(return_value=SendResult(True, 200, message_id="777001")),
                fetch=AsyncMock(return_value=None),
                edit_plain=AsyncMock(return_value=SendResult(True, 200, message_id="777001")),
            ),
        )

    def test_video_metadata_parses_live_streaming_details_best_thumbnail_and_tracked_ids(self):
        hsr = next(c for c in youtube.load_channels() if c.key == "starrail")
        fetcher = APIFetcher(videos=[{
            "id": "6turusoT2lU",
            "status": {"privacyStatus": "public", "uploadStatus": "uploaded"},
            "snippet": {
                "channelId": hsr.channel_id,
                "title": "Version 3.8 Special Program — Honkai: Star Rail",
                "description": "Tune in Dec 11!\n\nFollow us:\nX: https://x.com/honkaistarrail\n#HonkaiStarRail",
                "publishedAt": "2026-12-04T04:00:00Z",
                "liveBroadcastContent": "upcoming",
                "thumbnails": {
                    "default": {"url": "https://i.ytimg.com/vi/6turusoT2lU/default.jpg"},
                    "high": {"url": "https://i.ytimg.com/vi/6turusoT2lU/hqdefault.jpg"},
                    "maxres": {"url": "https://i.ytimg.com/vi/6turusoT2lU/maxresdefault.jpg"},
                    "standard": {"url": "https://i.ytimg.com/vi/6turusoT2lU/sddefault.jpg"},
                    "medium": {"url": "https://evil.example/untrusted.jpg"},
                },
            },
            "liveStreamingDetails": {
                "scheduledStartTime": "2026-12-11T11:30:00Z",
            },
        }])
        self.assertEqual(youtube.THUMBNAIL_KEYS, ("maxres", "standard", "high", "medium"))
        data = asyncio.run(youtube.video_metadata(fetcher, "api-key", hsr, ("6turusoT2lU",)))
        up = data[0]
        self.assertFalse(up.ready)
        self.assertEqual(up.live_broadcast, "upcoming")
        self.assertEqual(up.scheduled_start_ts, 1796988600)
        self.assertEqual(up.thumbnail_url, "https://i.ytimg.com/vi/6turusoT2lU/maxresdefault.jpg")
        self.assertEqual(
            up.thumbnail_urls,
            (
                "https://i.ytimg.com/vi/6turusoT2lU/maxresdefault.jpg",
                "https://i.ytimg.com/vi/6turusoT2lU/sddefault.jpg",
                "https://i.ytimg.com/vi/6turusoT2lU/hqdefault.jpg",
            ),
        )
        known = {
            "6turusoT2lU": {"status": "pending", "published_ts": 100},
            "Rlbmlj8yP78": {
                "status": "posted", "published_ts": 200, "message_id": "1", "posted_ts": 205,
                "event": {
                    "id": "9001", "guild_id": self.GUILD, "status": "active",
                    "scheduled_start_ts": 200, "scheduled_end_ts": 14600, "saw_live": True,
                },
            },
            "347on91Y0GM": {
                "status": "posted", "published_ts": 300, "message_id": "2", "posted_ts": 305,
                "event": {
                    "id": "9002", "guild_id": self.GUILD, "status": "completed",
                    "scheduled_start_ts": 300, "scheduled_end_ts": 14700, "saw_live": True,
                },
            },
        }
        self.assertEqual(youtube.pending_ids(known), ["6turusoT2lU"])
        self.assertEqual(youtube.open_event_ids(known), ["Rlbmlj8yP78"])
        self.assertEqual(youtube.open_event_ids(known, guild_id=None), [])
        self.assertEqual(youtube.open_event_ids(known, guild_id="999999999999999999"), [])
        self.assertEqual(youtube.tracked_ids(known), ["6turusoT2lU", "Rlbmlj8yP78"])
        self.assertEqual(youtube.tracked_ids(known, guild_id=None), ["6turusoT2lU"])

    def test_payload_formatting_title_description_cleaner_and_cover_encoder(self):
        from gamexpress.youtube_events import (
            build_create_payload,
            extract_youtube_id,
            format_event_description,
            format_event_name,
            image_data_uri,
            image_dimensions,
            resolve_working_thumbnail,
        )

        raw_desc = (
            "Hi, Trailblazers! The Version 3.8 Special Program airs December 11 at 19:30 (UTC+8).\n"
            "Redemption codes and #Preview highlights will be shared during the broadcast!\n\n"
            "────────────────────────────────\n"
            "Follow us for the latest news:\n"
            "▸ Official Website: https://hsr.hoyoverse.com/\n"
            "- X (Twitter): https://x.com/honkaistarrail\n"
            "Download Now: https://hoyo.link/abc123\n\n"
            "#HonkaiStarRail #HSR #HoYoverse"
        )
        cleaned = format_event_description(raw_desc)
        self.assertIn("Version 3.8 Special Program airs December 11", cleaned)
        self.assertIn("#Preview highlights", cleaned)
        self.assertNotIn("Follow us", cleaned)
        self.assertNotIn("hsr.hoyoverse.com", cleaned)
        self.assertNotIn("#HonkaiStarRail", cleaned)
        wuwa_desc = (
            "Wuthering Waves Version 4.0 Preview Special Broadcast airs December 11 at 19:00 (UTC+8).\n\n"
            "✦Download Wuthering Waves for free!✦\n"
            "https://wuwa.kurogames-global.com/WutheringWaves\n\n"
            "✦Follow our official social media for the latest news and updates✦\n"
            "X/Twitter: https://twitter.com/Wuthering_Waves\n"
            "#WutheringWaves"
        )
        wuwa_cleaned = format_event_description(wuwa_desc)
        self.assertEqual(
            wuwa_cleaned,
            "Wuthering Waves Version 4.0 Preview Special Broadcast airs December 11 at 19:00 (UTC+8).",
        )
        self.assertIsNone(format_event_description("#TagOne #TagTwo\nOfficial Website: https://example.com"))

        self.assertEqual(format_event_name("X", "Honkai: Star Rail"), "Honkai: Star Rail Livestream")
        long_name = format_event_name("A" * 140, "Honkai: Star Rail")
        self.assertLessEqual(len(long_name), 100)

        self.assertEqual(image_dimensions(self.JPEG_BYTES), (1280, 720))
        self.assertEqual(image_dimensions(self.PLACEHOLDER_120X90_JPEG), (120, 90))
        self.assertEqual(image_dimensions(self.PNG_BYTES), (1280, 720))
        self.assertEqual(image_dimensions(self.GIF_BYTES), (640, 360))
        self.assertTrue(image_data_uri(self.JPEG_BYTES).startswith("data:image/jpeg;base64,"))
        self.assertTrue(image_data_uri(self.PNG_BYTES).startswith("data:image/png;base64,"))
        self.assertTrue(image_data_uri(self.GIF_BYTES).startswith("data:image/gif;base64,"))
        # YouTube 120x90 gray [...] placeholder JPEG must NEVER pass cover validation even on HTTP 200!
        self.assertIsNone(image_data_uri(self.PLACEHOLDER_120X90_JPEG))
        self.assertIsNone(image_data_uri(b"<html>not an image</html>"))
        self.assertIsNone(image_data_uri(b"\xff\xd8\xff" + b"0" * (8 * 1024 * 1024)))

        # Verify 1280x720 maxresdefault.jpg is picked immediately when valid, and steps down cleanly
        # to sddefault.jpg / hqdefault.jpg if a tier returns 404 or a 120x90 placeholder.
        maxres_url = "https://i.ytimg.com/vi/6turusoT2lU/maxresdefault.jpg?v=6b168750"
        sd_url = "https://i.ytimg.com/vi/6turusoT2lU/sddefault.jpg?v=6b168750"
        hq_url = "https://i.ytimg.com/vi/6turusoT2lU/hqdefault.jpg?v=6b168750"
        direct_sess, direct_calls = self.make_session({
            ("GET", maxres_url): (200, self.JPEG_BYTES),
            ("GET", sd_url): (200, self.JPEG_BYTES),
        })
        sel_url, sel_uri, sel_dims = asyncio.run(
            resolve_working_thumbnail(direct_sess, (maxres_url, sd_url, hq_url))
        )
        self.assertEqual(sel_url, maxres_url)
        self.assertEqual(sel_dims, (1280, 720))
        self.assertEqual([c[1] for c in direct_calls], [maxres_url])

        fb_sess, fb_calls = self.make_session({
            ("GET", maxres_url): (404, self.PLACEHOLDER_120X90_JPEG),
            ("GET", sd_url): (200, self.PLACEHOLDER_120X90_JPEG),
            ("GET", hq_url): (200, self.JPEG_BYTES),
        })
        sel_url2, sel_uri2, sel_dims2 = asyncio.run(
            resolve_working_thumbnail(fb_sess, (maxres_url, sd_url, hq_url))
        )
        self.assertEqual(sel_url2, hq_url)
        self.assertEqual(sel_dims2, (1280, 720))
        self.assertEqual(sel_uri2, image_data_uri(self.JPEG_BYTES))
        self.assertEqual([c[1] for c in fb_calls], [maxres_url, sd_url, hq_url])

        up = youtube.Upload(
            "6turusoT2lU", "Version 3.8 Special Program", 1796350000,
            ready=False, live_broadcast="upcoming", scheduled_start_ts=1796988600,
            description=raw_desc, thumbnail_url="https://i.ytimg.com/vi/6turusoT2lU/maxresdefault.jpg",
        )
        payload = build_create_payload(up, "Honkai: Star Rail", now_ts=1796360000, cover_data_uri="data:image/jpeg;base64,AA==")
        self.assertEqual(payload["name"], "Version 3.8 Special Program")
        self.assertEqual(payload["entity_type"], 3)
        self.assertEqual(payload["privacy_level"], 2)
        self.assertIsNone(payload["channel_id"])
        self.assertEqual(payload["entity_metadata"], {"location": "https://www.youtube.com/watch?v=6turusoT2lU"})
        self.assertEqual(payload["scheduled_start_time"], "2026-12-11T11:30:00+00:00")
        self.assertEqual(payload["scheduled_end_time"], "2026-12-11T15:30:00+00:00")
        self.assertEqual(extract_youtube_id(payload["entity_metadata"]["location"]), "6turusoT2lU")

    def test_already_pending_upcoming_and_reschedule_golive_completion_lifecycle(self):
        from gamexpress import youtube as delivery
        from gamexpress.discord import webhook_fingerprint

        hsr = next(c for c in youtube.load_channels() if c.key == "starrail")
        events_url = f"https://discord.com/api/v10/guilds/{self.GUILD}/scheduled-events"
        event_url = f"{events_url}/555000000000000001"
        thumb_url = "https://i.ytimg.com/vi/6turusoT2lU/maxresdefault.jpg"

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            # Pre-seed established ledger with an already-pending upcoming stream (exact HSR Dec 11 shape).
            hook = "https://discord.com/api/webhooks/100000000000000009/fixture"
            initial_state = {
                "bootstrapped": {"youtube": ["starrail"]},
                "candidate_news_storage": "shared-v1",
                "youtube": {
                    "starrail": {
                        "channel_id": hsr.channel_id,
                        "route": webhook_fingerprint(hook),
                        "baseline": True,
                        "api_backend": youtube.BACKEND,
                        "uploads_playlist_id": "UU2SpC8rL9LaeQriE4YNdyzA",
                        "api_history_floor_ts": 1764000000,
                        "videos": {
                            "6turusoT2lU": {
                                "status": "pending",
                                "published_ts": 1764790000,
                                "first_seen_ts": 1764790100,
                            }
                        },
                    }
                },
            }
            path.write_text(json.dumps(initial_state), encoding="utf-8")

            # Run 1: already-pending upcoming stream -> creates SCHEDULED Discord event, no channel post yet.
            routes = {
                ("GET", events_url): (200, []),
                ("GET", thumb_url): (200, self.JPEG_BYTES),
                ("POST", events_url): (200, {"id": "555000000000000001", "status": 1}),
            }
            session, calls = self.make_session(routes)
            ctx = self.make_ctx(path, session)
            upcoming = youtube.Upload(
                "6turusoT2lU", "Version 3.8 Special Program", 1764790000,
                ready=False, live_broadcast="upcoming", scheduled_start_ts=1765452600,
                description="Join the special program!\nFollow us:\nX: https://x.com/honkaistarrail",
                thumbnail_url=thumb_url,
            )
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (upcoming,), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA", checked_ids=("6turusoT2lU",))):
                asyncio.run(delivery.run(ctx))
            ctx.webhook.send_plain.assert_not_called()
            ev = ctx.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["event"]
            self.assertEqual(ev["id"], "555000000000000001")
            self.assertEqual(ev["status"], "scheduled")
            self.assertEqual(ev["scheduled_start_ts"], 1765452600)
            post_call = next(c for c in calls if c[0] == "POST")
            self.assertTrue(post_call[2]["json"]["image"].startswith("data:image/jpeg;base64,"))
            self.assertEqual(ctx.youtube_channels[0]["events_created"], 1)

            # Run 2: publisher shifts scheduledStartTime by +30m -> PATCHes start & end without re-uploading cover.
            rescheduled_ts = 1765454400
            routes2 = {
                ("GET", events_url): (200, [{
                    "id": "555000000000000001", "status": 1,
                    "scheduled_start_time": "2025-12-11T11:30:00+00:00",
                    "entity_metadata": {"location": "https://www.youtube.com/watch?v=6turusoT2lU"},
                }]),
                ("PATCH", event_url): (200, {"id": "555000000000000001", "status": 1}),
            }
            session2, calls2 = self.make_session(routes2)
            ctx2 = self.make_ctx(path, session2)
            moved = youtube.Upload(
                "6turusoT2lU", "Version 3.8 Special Program", 1764790000,
                ready=False, live_broadcast="upcoming", scheduled_start_ts=rescheduled_ts,
                thumbnail_url=thumb_url,
            )
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (moved,), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA", checked_ids=("6turusoT2lU",))):
                asyncio.run(delivery.run(ctx2))
            patch_call = next(c for c in calls2 if c[0] == "PATCH")
            self.assertIn("scheduled_start_time", patch_call[2]["json"])
            self.assertNotIn("image", patch_call[2]["json"])
            self.assertEqual(ctx2.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["event"]["scheduled_start_ts"], rescheduled_ts)

            # Run 3: stream goes LIVE early -> channel webhook posts ONCE AND Discord event transitions SCHEDULED -> ACTIVE.
            routes3 = {
                ("GET", events_url): (200, [{
                    "id": "555000000000000001", "status": 1,
                    "entity_metadata": {"location": "https://www.youtube.com/watch?v=6turusoT2lU"},
                }]),
                ("PATCH", event_url): (200, {"id": "555000000000000001", "status": 2}),
            }
            session3, calls3 = self.make_session(routes3)
            ctx3 = self.make_ctx(path, session3)
            live_now = youtube.Upload(
                "6turusoT2lU", "Version 3.8 Special Program", 1764790000,
                ready=True, live_broadcast="live", scheduled_start_ts=rescheduled_ts,
                actual_start_ts=1765454000,
            )
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (live_now,), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA", checked_ids=("6turusoT2lU",))):
                asyncio.run(delivery.run(ctx3))
            ctx3.webhook.send_plain.assert_awaited_once()
            self.assertEqual(ctx3.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["status"], "posted")
            self.assertEqual(ctx3.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["event"]["status"], "active")
            self.assertEqual(next(c for c in calls3 if c[0] == "PATCH")[2]["json"], {"status": 2})

            # Run 4: stream ends (liveBroadcastContent == "none") -> Discord event transitions ACTIVE -> COMPLETED.
            routes4 = {
                ("GET", events_url): (200, [{
                    "id": "555000000000000001", "status": 2,
                    "entity_metadata": {"location": "https://www.youtube.com/watch?v=6turusoT2lU"},
                }]),
                ("PATCH", event_url): (200, {"id": "555000000000000001", "status": 3}),
            }
            session4, calls4 = self.make_session(routes4)
            ctx4 = self.make_ctx(path, session4)
            ended = youtube.Upload(
                "6turusoT2lU", "Version 3.8 Special Program", 1764790000,
                ready=True, live_broadcast="none", scheduled_start_ts=rescheduled_ts,
                actual_start_ts=1765454000, actual_end_ts=1765458000,
            )
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (ended,), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA", checked_ids=("6turusoT2lU",))):
                asyncio.run(delivery.run(ctx4))
            ctx4.webhook.send_plain.assert_not_called()
            self.assertEqual(ctx4.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["event"]["status"], "completed")
            self.assertEqual(next(c for c in calls4 if c[0] == "PATCH")[2]["json"], {"status": 3})
            self.assertEqual(ctx4.youtube_channels[0]["events_completed"], 1)

            # Run 5: settled completed event -> ZERO Discord event calls on subsequent quiet runs.
            session5, calls5 = self.make_session({})
            ctx5 = self.make_ctx(path, session5)
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (ended,), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA")):
                asyncio.run(delivery.run(ctx5))
            self.assertEqual(calls5, [])

    def test_direct_live_without_waiting_room_and_postlive_private_vod_completion(self):
        from gamexpress import youtube as delivery
        from gamexpress.discord import webhook_fingerprint

        hsr = next(c for c in youtube.load_channels() if c.key == "starrail")
        events_url = f"https://discord.com/api/v10/guilds/{self.GUILD}/scheduled-events"
        event_url = f"{events_url}/555000000000000002"
        hook = "https://discord.com/api/webhooks/100000000000000009/fixture"

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text(json.dumps({
                "bootstrapped": {"youtube": ["starrail"]},
                "candidate_news_storage": "shared-v1",
                "youtube": {
                    "starrail": {
                        "channel_id": hsr.channel_id,
                        "route": webhook_fingerprint(hook),
                        "baseline": True,
                        "api_backend": youtube.BACKEND,
                        "uploads_playlist_id": "UU2SpC8rL9LaeQriE4YNdyzA",
                        "api_history_floor_ts": 1764000000,
                        "videos": {"NAKZwsghrDg": {"status": "seeded", "published_ts": 1764000000}},
                    }
                },
            }), encoding="utf-8")

            # Surprise live stream: POST creates SCHEDULED then immediately PATCHes status=2 (ACTIVE).
            routes = {
                ("GET", events_url): (200, []),
                ("POST", events_url): (200, {"id": "555000000000000002", "status": 1}),
                ("PATCH", event_url): (200, {"id": "555000000000000002", "status": 2}),
            }
            session, calls = self.make_session(routes)
            ctx = self.make_ctx(path, session)
            surprise = youtube.Upload(
                "Rlbmlj8yP78", "Surprise Developer Stream", 1764799900,
                ready=True, live_broadcast="live", actual_start_ts=1764799900,
            )
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (surprise,), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA", checked_ids=("Rlbmlj8yP78",))):
                asyncio.run(delivery.run(ctx))
            self.assertEqual([c[0] for c in calls], ["GET", "POST", "PATCH"])
            ev = ctx.state.data["youtube"]["starrail"]["videos"]["Rlbmlj8yP78"]["event"]
            self.assertEqual(ev["status"], "active")
            self.assertTrue(ev["saw_live"])

            # Publisher privates VOD immediately after broadcast ends: omitted from healthy videos.list -> COMPLETED.
            routes2 = {
                ("GET", events_url): (200, [{
                    "id": "555000000000000002", "status": 2,
                    "entity_metadata": {"location": "https://www.youtube.com/watch?v=Rlbmlj8yP78"},
                }]),
                ("PATCH", event_url): (200, {"id": "555000000000000002", "status": 3}),
            }
            session2, calls2 = self.make_session(routes2)
            ctx2 = self.make_ctx(path, session2)
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA", checked_ids=("Rlbmlj8yP78",))):
                asyncio.run(delivery.run(ctx2))
            self.assertEqual(ctx2.state.data["youtube"]["starrail"]["videos"]["Rlbmlj8yP78"]["event"]["status"], "completed")
            self.assertEqual(next(c for c in calls2 if c[0] == "PATCH")[2]["json"], {"status": 3})

    def test_prelive_cancelled_room_waits_two_healthy_omissions_and_ignores_api_outages(self):
        from gamexpress import youtube as delivery

        hsr = next(c for c in youtube.load_channels() if c.key == "starrail")
        events_url = f"https://discord.com/api/v10/guilds/{self.GUILD}/scheduled-events"
        event_url = f"{events_url}/555000000000000003"

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            # Initial baseline with an upcoming waiting room creates SCHEDULED event immediately.
            routes = {
                ("GET", events_url): (200, []),
                ("POST", events_url): (200, {"id": "555000000000000003", "status": 1}),
            }
            session, _ = self.make_session(routes)
            ctx = self.make_ctx(path, session)
            upcoming = youtube.Upload(
                "6turusoT2lU", "Upcoming Premiere", 1764790000,
                ready=False, live_broadcast="upcoming", scheduled_start_ts=1765452600,
            )
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (upcoming,), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA")):
                asyncio.run(delivery.run(ctx))
            self.assertEqual(ctx.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["event"]["status"], "scheduled")

            guild_open = [{
                "id": "555000000000000003", "status": 1,
                "entity_metadata": {"location": "https://www.youtube.com/watch?v=6turusoT2lU"},
            }]
            # Outage run (checked_ids is empty because videos.list did not succeed): must NOT increment missing_checks!
            session_outage, calls_outage = self.make_session({
                ("GET", events_url): (200, guild_open),
            })
            ctx_outage = self.make_ctx(path, session_outage)
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, None, "videos.list HTTP 503")), \
                 patch.object(youtube, "fetch_pending", new_callable=AsyncMock, return_value=()):
                asyncio.run(delivery.run(ctx_outage))
            self.assertEqual([c[0] for c in calls_outage], ["GET"])
            self.assertEqual(
                ctx_outage.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["event"].get("missing_checks", 0),
                0,
            )

            # First healthy omission -> missing_checks == 1, still scheduled.
            session_miss1, calls_miss1 = self.make_session({
                ("GET", events_url): (200, guild_open),
            })
            ctx_miss1 = self.make_ctx(path, session_miss1)
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA", checked_ids=("6turusoT2lU",))):
                asyncio.run(delivery.run(ctx_miss1))
            self.assertEqual([c[0] for c in calls_miss1], ["GET"])
            self.assertEqual(ctx_miss1.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["event"]["missing_checks"], 1)

            # Second consecutive healthy omission -> PATCH status=4 (CANCELED).
            session_miss2, calls_miss2 = self.make_session({
                ("GET", events_url): (200, guild_open),
                ("PATCH", event_url): (200, {"id": "555000000000000003", "status": 4}),
            })
            ctx_miss2 = self.make_ctx(path, session_miss2)
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA", checked_ids=("6turusoT2lU",))):
                asyncio.run(delivery.run(ctx_miss2))
            self.assertEqual(next(c for c in calls_miss2 if c[0] == "PATCH")[2]["json"], {"status": 4})
            self.assertEqual(ctx_miss2.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["event"]["status"], "canceled")
            self.assertEqual(ctx_miss2.youtube_channels[0]["events_canceled"], 1)

    def test_crash_adoption_cover_fallback_and_admin_deletion_never_duplicate_events(self):
        from gamexpress import youtube as delivery
        from gamexpress.discord import webhook_fingerprint

        hsr = next(c for c in youtube.load_channels() if c.key == "starrail")
        events_url = f"https://discord.com/api/v10/guilds/{self.GUILD}/scheduled-events"
        thumb_url = "https://i.ytimg.com/vi/6turusoT2lU/maxresdefault.jpg"
        hook = "https://discord.com/api/webhooks/100000000000000009/fixture"

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text(json.dumps({
                "bootstrapped": {"youtube": ["starrail"]},
                "candidate_news_storage": "shared-v1",
                "youtube": {
                    "starrail": {
                        "channel_id": hsr.channel_id,
                        "route": webhook_fingerprint(hook),
                        "baseline": True,
                        "api_backend": youtube.BACKEND,
                        "uploads_playlist_id": "UU2SpC8rL9LaeQriE4YNdyzA",
                        "api_history_floor_ts": 1764000000,
                        "videos": {"6turusoT2lU": {"status": "pending", "published_ts": 1764790000}},
                    }
                },
            }), encoding="utf-8")

            # Crash recovery: Discord guild already has an open event for watch?v=6turusoT2lU -> adopts ID, 0 POST!
            session, calls = self.make_session({
                ("GET", events_url): (200, [{
                    "id": "555000000000000099",
                    "status": 1,
                    "scheduled_start_time": "2025-12-11T11:30:00Z",
                    "scheduled_end_time": "2025-12-11T15:30:00Z",
                    "entity_metadata": {"location": "https://www.youtube.com/watch?v=6turusoT2lU"},
                }]),
            })
            ctx = self.make_ctx(path, session)
            upcoming = youtube.Upload(
                "6turusoT2lU", "Version 3.8 Special Program", 1764790000,
                ready=False, live_broadcast="upcoming", scheduled_start_ts=1765452600,
                thumbnail_url=thumb_url,
            )
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (upcoming,), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA", checked_ids=("6turusoT2lU",))):
                asyncio.run(delivery.run(ctx))
            self.assertEqual([c[0] for c in calls], ["GET"])
            adopted_ev = ctx.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["event"]
            self.assertEqual(adopted_ev["id"], "555000000000000099")
            self.assertEqual(adopted_ev["guild"], youtube.guild_fingerprint(self.GUILD))
            self.assertNotIn("guild_id", adopted_ev)
            self.assertNotIn(self.GUILD, path.read_text(encoding="utf-8"))

            # Admin manually deletes the event in Discord -> guild list is now empty -> settled as canceled, NEVER recreated!
            session2, calls2 = self.make_session({
                ("GET", events_url): (200, []),
            })
            ctx2 = self.make_ctx(path, session2)
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (upcoming,), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA", checked_ids=("6turusoT2lU",))):
                asyncio.run(delivery.run(ctx2))
            self.assertEqual([c[0] for c in calls2], ["GET"])
            self.assertEqual(ctx2.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["event"]["status"], "canceled")

            # Cover image HTTP 400 fallback on a brand-new stream -> retries POST once without image!
            session3, calls3 = self.make_session({
                ("GET", events_url): (200, []),
                ("GET", thumb_url): (200, self.JPEG_BYTES),
                ("POST", events_url): [
                    (400, {"message": "Invalid image data"}),
                    (200, {"id": "555000000000000100", "status": 1}),
                ],
            })
            ctx3 = self.make_ctx(path, session3)
            second_upcoming = youtube.Upload(
                "347on91Y0GM", "NTE Special Stream", 1764795000,
                ready=False, live_broadcast="upcoming", scheduled_start_ts=1765500000,
                thumbnail_url=thumb_url,
            )
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (upcoming, second_upcoming), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA",
                     checked_ids=("6turusoT2lU", "347on91Y0GM"))):
                asyncio.run(delivery.run(ctx3))
            post_calls = [c for c in calls3 if c[0] == "POST"]
            self.assertEqual(len(post_calls), 2)
            self.assertIn("image", post_calls[0][2]["json"])
            self.assertNotIn("image", post_calls[1][2]["json"])
            self.assertEqual(ctx3.state.data["youtube"]["starrail"]["videos"]["347on91Y0GM"]["event"]["id"], "555000000000000100")

    def test_disabled_unconfigured_dryrun_and_api_errors_are_retryable_and_never_block_posts(self):
        from gamexpress import __main__ as cli
        from gamexpress import youtube as delivery
        from gamexpress.discord import webhook_fingerprint
        from gamexpress.models import RetryableWarning

        hsr = next(c for c in youtube.load_channels() if c.key == "starrail")
        events_url = f"https://discord.com/api/v10/guilds/{self.GUILD}/scheduled-events"
        hook = "https://discord.com/api/webhooks/100000000000000009/fixture"

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text(json.dumps({
                "bootstrapped": {"youtube": ["starrail"]},
                "candidate_news_storage": "shared-v1",
                "youtube": {
                    "starrail": {
                        "channel_id": hsr.channel_id,
                        "route": webhook_fingerprint(hook),
                        "baseline": True,
                        "api_backend": youtube.BACKEND,
                        "uploads_playlist_id": "UU2SpC8rL9LaeQriE4YNdyzA",
                        "api_history_floor_ts": 1764000000,
                        "videos": {"6turusoT2lU": {"status": "pending", "published_ts": 1764790000}},
                    }
                },
            }), encoding="utf-8")

            upcoming = youtube.Upload(
                "6turusoT2lU", "Version 3.8 Special Program", 1764790000,
                ready=False, live_broadcast="upcoming", scheduled_start_ts=1765452600,
            )
            # Unset guild ID, unset token, explicit off, and dry-run all make ZERO Discord event HTTP calls.
            for env in (
                {"DISCORD_GUILD_ID": ""},
                {"DISCORD_GUILD_ID": "", "DISCORD_BOT_TOKEN": ""},
                {"YOUTUBE_EVENTS_ENABLED": "off"},
                {"GE_VARS_JSON": json.dumps({"YOUTUBE_EVENTS_ENABLED": "0"})},
                {"DRY_RUN": "1"},
            ):
                with self.subTest(env=env):
                    session, calls = self.make_session({})
                    ctx = self.make_ctx(path, session, **env)
                    with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                         patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                             hsr, (upcoming,), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA")):
                        asyncio.run(delivery.run(ctx))
                    self.assertEqual(calls, [])
                    self.assertFalse(ctx.errors)

            # Event API 500 error while stream goes live: channel webhook still posts & saves, RetryableWarning only, token redacted!
            session_err, _ = self.make_session({
                ("GET", events_url): (500, f"upstream error {self.TOKEN}"),
            })
            ctx_err = self.make_ctx(path, session_err)
            live_stream = youtube.Upload(
                "6turusoT2lU", "Version 3.8 Special Program", 1764790000,
                ready=True, live_broadcast="live", actual_start_ts=1764799000,
            )
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (live_stream,), playlist_id="UU2SpC8rL9LaeQriE4YNdyzA", checked_ids=("6turusoT2lU",))):
                asyncio.run(delivery.run(ctx_err))
            ctx_err.webhook.send_plain.assert_awaited_once()
            self.assertEqual(ctx_err.state.data["youtube"]["starrail"]["videos"]["6turusoT2lU"]["status"], "posted")
            self.assertFalse(ctx_err.errors)
            self.assertTrue(ctx_err.warnings)
            self.assertTrue(all(isinstance(w, RetryableWarning) for w in ctx_err.warnings))
            self.assertNotIn(self.TOKEN, " ".join(str(w) for w in ctx_err.warnings))

        # cmd_validate rejects malformed DISCORD_GUILD_ID without echoing secret value.
        import contextlib
        import io
        with patch.dict("os.environ", {"DISCORD_GUILD_ID": "not-a-snowflake"}, clear=False), \
             contextlib.redirect_stdout(io.StringIO()) as bad_out:
            self.assertEqual(cli.cmd_validate(None), 1)
        self.assertIn("DISCORD_GUILD_ID", bad_out.getvalue())
        self.assertNotIn("not-a-snowflake", bad_out.getvalue())

    def test_short_premiere_fast_finish_and_marathon_stream_end_extension(self):
        from gamexpress import youtube as delivery
        from gamexpress.discord import webhook_fingerprint

        hsr = next(c for c in youtube.load_channels() if c.key == "starrail")
        events_url = f"https://discord.com/api/v10/guilds/{self.GUILD}/scheduled-events"
        ev_short_url = f"{events_url}/900010"
        ev_long_url = f"{events_url}/900020"
        hook = "https://discord.com/api/webhooks/100000000000000009/fixture"

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({
                "bootstrapped": {"youtube": ["starrail"]},
                "candidate_news_storage": "shared-v1",
                "youtube": {"starrail": {
                    "channel_id": hsr.channel_id,
                    "route": webhook_fingerprint(hook),
                    "baseline": True,
                    "api_backend": youtube.BACKEND,
                    "uploads_playlist_id": "UU2SpC8rL9LaeQriE4YNdyzA",
                    "api_history_floor_ts": 1764000000,
                    "videos": {
                        # Short Premiere (<10m): was pending + had SCHEDULED event; started & ended between polls,
                        # and YouTube stripped liveStreamingDetails (so actual_start_ts is None, ready=True)!
                        "6turusoT2lU": {
                            "status": "pending",
                            "published_ts": 1764790000,
                            "event": {
                                "id": "900010",
                                "guild_id": self.GUILD,
                                "status": "scheduled",
                                "scheduled_start_ts": 1764799500,
                                "scheduled_end_ts": 1764813900,
                                "saw_live": False,
                            },
                        },
                        # Marathon stream running >3.5h (<3600s left before scheduled_end_ts):
                        "Kb8wSnPD7FE": {
                            "status": "posted",
                            "published_ts": 1764780000,
                            "message_id": "777009",
                            "posted_ts": 1764786000,
                            "event": {
                                "id": "900020",
                                "guild_id": self.GUILD,
                                "status": "active",
                                "scheduled_start_ts": 1764786000,
                                "scheduled_end_ts": 1764801800,  # only 1800s ahead of ctx.now=1764800000!
                                "saw_live": True,
                            },
                        },
                    },
                }},
            }))
            session, calls = self.make_session({
                ("GET", events_url): (200, [
                    {
                        "id": "900010", "guild_id": self.GUILD, "name": "Short Premiere",
                        "status": 1, "entity_type": 3,
                        "scheduled_start_time": "2025-12-03T22:05:00+00:00",
                        "scheduled_end_time": "2025-12-04T02:05:00+00:00",
                        "entity_metadata": {"location": "https://www.youtube.com/watch?v=6turusoT2lU"},
                    },
                    {
                        "id": "900020", "guild_id": self.GUILD, "name": "Marathon Broadcast",
                        "status": 2, "entity_type": 3,
                        "scheduled_start_time": "2025-12-03T18:20:00+00:00",
                        "scheduled_end_time": "2025-12-03T22:43:20+00:00",
                        "entity_metadata": {"location": "https://www.youtube.com/watch?v=Kb8wSnPD7FE"},
                    },
                ]),
                ("PATCH", ev_short_url): [
                    (200, {"id": "900010", "status": 2, "entity_type": 3,
                           "entity_metadata": {"location": "https://www.youtube.com/watch?v=6turusoT2lU"}}),
                    (200, {"id": "900010", "status": 3, "entity_type": 3,
                           "entity_metadata": {"location": "https://www.youtube.com/watch?v=6turusoT2lU"}}),
                ],
                ("PATCH", ev_long_url): (200, {
                    "id": "900020", "status": 2, "entity_type": 3,
                    "scheduled_start_time": "2025-12-03T18:20:00+00:00",
                    "scheduled_end_time": "2025-12-04T02:13:20+00:00",
                    "entity_metadata": {"location": "https://www.youtube.com/watch?v=Kb8wSnPD7FE"},
                }),
            })
            ctx = self.make_ctx(path, session)
            short_premiere_done = youtube.Upload(
                "6turusoT2lU", "Short Premiere", 1764790000,
                ready=True, live_broadcast="none", actual_start_ts=None, actual_end_ts=None,
            )
            marathon_live = youtube.Upload(
                "Kb8wSnPD7FE", "Marathon Broadcast", 1764780000,
                ready=True, live_broadcast="live", actual_start_ts=1764786000,
            )
            with patch.object(youtube, "load_channels", return_value=(hsr,)), \
                 patch.object(youtube, "fetch_uploads", new_callable=AsyncMock, return_value=youtube.Discovery(
                     hsr, (short_premiere_done, marathon_live),
                     playlist_id="UU2SpC8rL9LaeQriE4YNdyzA",
                     checked_ids=("6turusoT2lU", "Kb8wSnPD7FE"))):
                asyncio.run(delivery.run(ctx))

            # Short Premiere posted to channel webhook AND transitioned 1 -> 2 -> 3 (COMPLETED, NOT CANCELED!)
            ctx.webhook.send_plain.assert_awaited_once()
            vids = ctx.state.data["youtube"]["starrail"]["videos"]
            self.assertEqual(vids["6turusoT2lU"]["status"], "posted")
            self.assertEqual(vids["6turusoT2lU"]["event"]["status"], "completed")
            short_patches = [c[2]["json"] for c in calls if c[0] == "PATCH" and c[1] == ev_short_url]
            self.assertEqual(short_patches, [{"status": 2}, {"status": 3}])

            # Marathon stream scheduled_end_time extended by +4h from ctx.now!
            long_patches = [c[2]["json"] for c in calls if c[0] == "PATCH" and c[1] == ev_long_url]
            self.assertEqual(len(long_patches), 1)
            self.assertIn("scheduled_end_time", long_patches[0])
            self.assertEqual(vids["Kb8wSnPD7FE"]["event"]["scheduled_end_ts"], 1764800000 + 4 * 3600)

    def test_pre_api_seeded_upcoming_broadcast_reconciled_once_per_guild(self):
        """Reproduces exact live prod wuwa Kb8wSnPD7FE ('status': 'seeded' from XML baseline while still upcoming)."""
        from gamexpress import youtube as delivery
        from gamexpress.discord import webhook_fingerprint

        wuwa = CHANNEL
        hook = "https://discord.com/api/webhooks/100000000000000010/fixture"
        events_url = f"https://discord.com/api/v10/guilds/{self.GUILD}/scheduled-events"
        thumb_url = "https://i.ytimg.com/vi/Kb8wSnPD7FE/maxresdefault.jpg?v=6b1145d1"

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({
                "bootstrapped": {"youtube": ["wuwa"]},
                "candidate_news_storage": "shared-v1",
                "youtube": {"wuwa": {
                    "channel_id": wuwa.channel_id,
                    "route": webhook_fingerprint(hook),
                    "baseline": True,
                    "api_backend": youtube.BACKEND,
                    "uploads_playlist_id": PLAYLIST,
                    "api_history_floor_ts": 1794971700,
                    "videos": {
                        "Kb8wSnPD7FE": {"status": "seeded", "published_ts": 1796294095},
                        OLD: {"status": "seeded", "published_ts": 1796086800},
                    },
                }},
            }))
            session, calls = self.make_session({
                ("GET", events_url): [(200, []), (200, [{
                    "id": "900099", "guild_id": self.GUILD,
                    "name": "Wuthering Waves Version 4.0 Preview Special Broadcast",
                    "status": 1, "entity_type": 3,
                    "scheduled_start_time": "2026-12-11T11:00:00+00:00",
                    "scheduled_end_time": "2026-12-11T15:00:00+00:00",
                    "entity_metadata": {"location": "https://www.youtube.com/watch?v=Kb8wSnPD7FE"},
                }])],
                ("GET", thumb_url): (200, self.JPEG_BYTES),
                ("POST", events_url): (201, {
                    "id": "900099", "guild_id": self.GUILD,
                    "name": "Wuthering Waves Version 4.0 Preview Special Broadcast",
                    "status": 1, "entity_type": 3,
                    "scheduled_start_time": "2026-12-11T11:00:00+00:00",
                    "scheduled_end_time": "2026-12-11T15:00:00+00:00",
                    "entity_metadata": {"location": "https://www.youtube.com/watch?v=Kb8wSnPD7FE"},
                }),
            })
            ctx = self.make_ctx(path, session, GAME="wuwa", DISCORD_WEBHOOK_YOUTUBE_WUWA=hook)
            upcoming_meta = {
                "id": "Kb8wSnPD7FE",
                "status": {"privacyStatus": "public", "uploadStatus": "uploaded"},
                "snippet": {
                    "channelId": wuwa.channel_id,
                    "title": "Wuthering Waves Version 4.0 Preview Special Broadcast",
                    "description": "Broadcast airs Dec 11!",
                    "publishedAt": "2026-12-03T11:14:55Z",
                    "liveBroadcastContent": "upcoming",
                    "thumbnails": {
                        "maxres": {"url": thumb_url},
                    },
                },
                "liveStreamingDetails": {"scheduledStartTime": "2026-12-11T11:00:00Z"},
            }
            ctx.fetcher = APIFetcher(
                pages={None: {"items": [item("Kb8wSnPD7FE"), item(OLD)]}},
                videos=[upcoming_meta, video(OLD)],
            )
            ctx.fetcher.session = session
            with patch.object(youtube, "load_channels", return_value=(wuwa,)):
                asyncio.run(delivery.run(ctx))

            # Old normal seeded video remains seeded; upcoming Kb8wSnPD7FE promoted to pending + Discord event created!
            ctx.webhook.send_plain.assert_not_called()
            rec = ctx.state.data["youtube"]["wuwa"]
            self.assertEqual(rec["events_reconciled_guild"], youtube.guild_fingerprint(self.GUILD))
            self.assertNotIn(self.GUILD, path.read_text(encoding="utf-8"))
            self.assertEqual(rec["videos"][OLD]["status"], "seeded")
            self.assertEqual(rec["videos"]["Kb8wSnPD7FE"]["status"], "pending")
            self.assertEqual(rec["videos"]["Kb8wSnPD7FE"]["event"]["id"], "900099")
            post_calls = [c for c in calls if c[0] == "POST" and c[1] == events_url]
            self.assertEqual(len(post_calls), 1)
            self.assertTrue(post_calls[0][2]["json"]["image"].startswith("data:image/jpeg;base64,"))

            # Run #2: already reconciled for this guild -> videos.list ONLY queries pending Kb8wSnPD7FE (not OLD)!
            ctx2 = self.make_ctx(path, session, GAME="wuwa", DISCORD_WEBHOOK_YOUTUBE_WUWA=hook)
            ctx2.fetcher = APIFetcher(
                pages={None: {"items": [item("Kb8wSnPD7FE"), item(OLD)]}},
                videos=[upcoming_meta],
            )
            ctx2.fetcher.session = session
            with patch.object(youtube, "load_channels", return_value=(wuwa,)):
                asyncio.run(delivery.run(ctx2))
            vid_calls = [kw["params"]["id"] for url, kw in ctx2.fetcher.calls if url.endswith("/videos")]
            self.assertEqual(vid_calls, ["Kb8wSnPD7FE"])

    def test_hoyofair_events_only_lifecycle_and_no_text_posts(self):
        from dataclasses import replace

        from gamexpress import youtube as delivery

        hf = next(c for c in youtube.load_channels() if c.key == "hoyofair")
        url = f"https://discord.com/api/v10/guilds/{self.GUILD}/scheduled-events"
        upcoming = youtube.Upload(NEW, "Red Velvet Friday", 1796086800, ready=False,
                                  live_broadcast="upcoming", scheduled_start_ts=1796992200)
        regular = youtube.Upload(OLD, "Fan MV", 1796086700)
        short = youtube.Upload("HFnewShrt02", "Teaser #Shorts", 1796086900)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"

            def run(uploads, routes, checked=(NEW,), **env):
                session, calls = self.make_session(routes)
                ctx = self.make_ctx(path, session, GAME="hoyofair", DISCORD_WEBHOOK_YOUTUBE_STARRAIL="", **env)
                with patch.object(youtube, "load_channels", return_value=(hf,)), patch.object(
                    youtube, "fetch_uploads", new_callable=AsyncMock,
                    return_value=youtube.Discovery(hf, tuple(uploads), playlist_id=PLAYLIST, checked_ids=checked),
                ):
                    asyncio.run(delivery.run(ctx))
                ctx.webhook.send_plain.assert_not_called()
                ctx.webhook.fetch.assert_not_called()
                ctx.webhook.edit_plain.assert_not_called()
                self.assertEqual(ctx.errors, [])
                self.assertEqual(ctx.warnings, [])
                self.assertEqual(ctx.youtube_channels[0]["ready_pending"], 0)
                self.assertEqual(ctx.youtube_channels[0]["would_post"], 0)
                return ctx, calls

            # Baseline waiting room creates an event immediately; no webhook secrets at all.
            ctx, calls = run((regular, upcoming), {
                ("GET", url): (200, []), ("POST", url): (201, {"id": "9121101", "status": 1}),
            })
            rec = ctx.state.data["youtube"]["hoyofair"]
            self.assertEqual(rec["route"], youtube.guild_fingerprint(self.GUILD))
            self.assertNotIn(self.GUILD, path.read_text())
            self.assertEqual(rec["videos"][OLD]["status"], "seeded")
            self.assertEqual(rec["videos"][NEW]["event"]["status"], "scheduled")
            self.assertEqual(ctx.youtube_channels[0]["events_created"], 1)
            self.assertEqual(next(c for c in calls if c[0] == "POST")[2]["json"]["name"], "Red Velvet Friday")

            # New regular uploads/Shorts seed silently; same event activates when the broadcast goes live.
            live = replace(upcoming, ready=True, live_broadcast="live", actual_start_ts=1796992205)
            ctx, _ = run((live, short), {
                ("GET", url): (200, [{"id": "9121101", "status": 1}]),
                ("PATCH", url + "/9121101"): (200, {"id": "9121101", "status": 2}),
            })
            rows = ctx.state.data["youtube"]["hoyofair"]["videos"]
            self.assertEqual(rows[short.video_id]["status"], "seeded")
            self.assertEqual(rows[NEW]["event"]["status"], "active")
            self.assertEqual(ctx.youtube_channels[0]["events_updated"], 1)

            ended = replace(live, live_broadcast="none", actual_end_ts=1796998500)
            ctx, _ = run((ended,), {
                ("GET", url): (200, [{"id": "9121101", "status": 2}]),
                ("PATCH", url + "/9121101"): (200, {"id": "9121101", "status": 3}),
            })
            row = ctx.state.data["youtube"]["hoyofair"]["videos"][NEW]
            self.assertEqual(row["event"]["status"], "completed")
            self.assertEqual(row["status"], "seeded")
            self.assertEqual(ctx.youtube_channels[0]["pending"], 0)
            self.assertEqual(ctx.youtube_channels[0]["events_completed"], 1)
            ctx, calls = run((), {}, checked=())
            self.assertEqual(calls, [])
            self.assertEqual(ctx.youtube_channels[0]["pending"], 0)

    def test_events_only_actual_adapter_rechecks_pending_and_skips_seeded(self):
        hf = next(c for c in youtube.load_channels() if c.key == "hoyofair")
        fetcher = APIFetcher(
            pages={None: {"items": [item(NEW, channel=hf), item(OLD, channel=hf)]}},
            videos=[video(NEW, channel=hf, live="live")],
        )
        result = asyncio.run(youtube.fetch_uploads(
            fetcher, hf, KEY, playlist_id=PLAYLIST, event_guild_id=self.GUILD,
            known={NEW: {"status": "pending", "published_ts": 1796086800},
                   OLD: {"status": "seeded", "published_ts": 1796086700}},
        ))
        self.assertIsNotNone(result.uploads)
        self.assertEqual(result.checked_ids, (NEW,))
        self.assertEqual(next(u for u in result.uploads if u.video_id == NEW).live_broadcast, "live")
        self.assertEqual([kw["params"]["id"] for url, kw in fetcher.calls if url.endswith("/videos")], [NEW])

    def test_events_only_activation_filters_retirement_and_route_guards(self):
        from gamexpress import youtube as delivery

        hf = next(c for c in youtube.load_channels() if c.key == "hoyofair")
        hook = "https://discord.com/api/webhooks/123456789012345678/stray"
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            session, calls = self.make_session({})
            for env in (
                {"YOUTUBE_EVENTS_ENABLED": "off"}, {"DISCORD_GUILD_ID": ""},
                {"DISCORD_GUILD_ID": "bad"}, {"DISCORD_BOT_TOKEN": ""},
                {"GAME": "starrail"}, {"YOUTUBE_ENABLED": "off"},
            ):
                ctx = self.make_ctx(path, session, **{"GAME": "hoyofair",
                                    "DISCORD_WEBHOOK_YOUTUBE_HOYOFAIR": hook, **env})
                with patch.object(youtube, "load_channels", return_value=(hf,)), \
                     patch.object(youtube, "fetch_uploads", new_callable=AsyncMock) as fetch:
                    asyncio.run(delivery.run(ctx))
                fetch.assert_not_called()
                ctx.webhook.send_plain.assert_not_called()
            with patch("gamexpress.lifecycle.retired_games", return_value={"hoyofair"}):
                self.assertEqual(youtube.configured_channels((hf,), {}, events_ready=True), ())
            self.assertEqual(calls, [])

    def test_events_only_guild_or_webhook_mode_change_holds_and_dry_run_never_writes(self):
        from gamexpress import youtube as delivery

        hf = next(c for c in youtube.load_channels() if c.key == "hoyofair")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            session, calls = self.make_session({})
            ctx = self.make_ctx(path, session, GAME="hoyofair", DRY_RUN="1")
            upcoming = youtube.Upload(NEW, "No title filter", 1796086800, ready=False,
                                      live_broadcast="upcoming", scheduled_start_ts=1796992200)
            with patch.object(youtube, "load_channels", return_value=(hf,)), patch.object(
                youtube, "fetch_uploads", new_callable=AsyncMock,
                return_value=youtube.Discovery(hf, (upcoming,), playlist_id=PLAYLIST, checked_ids=(NEW,)),
            ):
                asyncio.run(delivery.run(ctx))
            self.assertFalse(path.exists())
            self.assertEqual(calls, [])
            ctx.webhook.send_plain.assert_not_called()
            # Persist a valid baseline to prove route/mode changes cannot silently redirect its history.
            ctx.state.save()
            before = path.read_bytes()
            for manifest, env in (
                ((hf,), {"DISCORD_GUILD_ID": "999999999999999999"}),
                ((youtube.Channel(hf.key, hf.name, hf.channel_id),), {
                    "DISCORD_WEBHOOK_YOUTUBE_HOYOFAIR": "https://discord.com/api/webhooks/123456789012345678/fixture",
                }),
            ):
                ctx2 = self.make_ctx(path, session, GAME="hoyofair", **env)
                with patch.object(youtube, "load_channels", return_value=manifest), \
                     patch.object(youtube, "fetch_uploads", new_callable=AsyncMock) as fetch:
                    asyncio.run(delivery.run(ctx2))
                fetch.assert_not_called()
                ctx2.webhook.send_plain.assert_not_called()
                self.assertEqual(ctx2.youtube_channels[0]["status"], "held")
                self.assertEqual(path.read_bytes(), before)

    def test_events_only_already_live_baseline_and_canceled_or_absent_settlement(self):
        from gamexpress import youtube as delivery

        hf = next(c for c in youtube.load_channels() if c.key == "hoyofair")
        url = f"https://discord.com/api/v10/guilds/{self.GUILD}/scheduled-events"
        for baseline_live, create_ok in ((True, True), (False, True), (False, False)):
            with self.subTest(live=baseline_live, create_ok=create_ok), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "state.json"
                session, calls = self.make_session({
                    ("GET", url): (200, []),
                    ("POST", url): (201, {"id": "9121102", "status": 1}) if create_ok else (403, {}),
                    ("PATCH", url + "/9121102"): (200, {"id": "9121102", "status": 2}),
                })
                upload = youtube.Upload(NEW, "Any title: no scope filter", 1796086800,
                                        ready=baseline_live, live_broadcast="live" if baseline_live else "upcoming",
                                        scheduled_start_ts=1796992200)
                ctx = self.make_ctx(path, session, GAME="hoyofair", DISCORD_WEBHOOK_YOUTUBE_STARRAIL="")
                with patch.object(youtube, "load_channels", return_value=(hf,)), patch.object(
                    youtube, "fetch_uploads", new_callable=AsyncMock,
                    return_value=youtube.Discovery(hf, (upload,), playlist_id=PLAYLIST, checked_ids=(NEW,)),
                ):
                    asyncio.run(delivery.run(ctx))
                ctx.webhook.send_plain.assert_not_called()
                row = ctx.state.data["youtube"]["hoyofair"]["videos"][NEW]
                if baseline_live:
                    self.assertEqual(row["event"]["status"], "active")
                    continue
                # Missing metadata closes a scheduled event only after two successful checks.
                for n in range(2 if create_ok else 1):
                    session, _ = self.make_session({
                        ("GET", url): (200, [{"id": "9121102", "status": 1}]),
                        ("PATCH", url + "/9121102"): (200, {"id": "9121102", "status": 4}),
                    })
                    ctx = self.make_ctx(path, session, GAME="hoyofair")
                    with patch.object(youtube, "load_channels", return_value=(hf,)), patch.object(
                        youtube, "fetch_uploads", new_callable=AsyncMock,
                        return_value=youtube.Discovery(hf, (), playlist_id=PLAYLIST, checked_ids=(NEW,)),
                    ):
                        asyncio.run(delivery.run(ctx))
                    ctx.webhook.send_plain.assert_not_called()
                    if create_ok and n == 0:
                        self.assertEqual(ctx.youtube_channels[0]["pending"], 1)
                self.assertEqual(ctx.youtube_channels[0]["pending"], 0)
                self.assertEqual(ctx.state.data["youtube"]["hoyofair"]["videos"][NEW]["status"], "seeded")


if __name__ == "__main__":
    unittest.main()
