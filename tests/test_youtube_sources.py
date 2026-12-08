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

    def test_manifest_ten_unique_channels_and_exact_secret_names(self):
        channels = youtube.load_channels()
        self.assertEqual(len(channels), 10)
        self.assertEqual(len({c.channel_id for c in channels}), 10)
        self.assertEqual(next(c for c in channels if c.key == "wuwa"), CHANNEL)
        self.assertEqual(CHANNEL.webhook_secret, "DISCORD_WEBHOOK_YOUTUBE_WUWA")
        row = {"key": CHANNEL.key, "name": CHANNEL.name, "channel_id": CHANNEL.channel_id}
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "channels.json"
            for rows in (None, {}, [row, row], [dict(row, key="WUWA")], [dict(row, channel_id="bad")],
                         [dict(row, name="line\nbreak")], [dict(row, webhook="not allowed")]):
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

        channels = youtube.load_channels()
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


if __name__ == "__main__":
    unittest.main()
