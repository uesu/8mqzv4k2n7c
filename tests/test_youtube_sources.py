"""Offline Feature 6 discovery tests; fixtures do not verify live channel ownership."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gamexpress.models import SourceUnavailable  # noqa: E402
from gamexpress.sources import youtube  # noqa: E402

CHANNEL = youtube.Channel("wuwa", "Wuthering Waves", "UC0Bi5KMcECRVYis5Gb_ZYZQ")
OTHER = youtube.Channel("zzz", "Zenless Zone Zero", "UC2SpC8rL9LaeQriE4YNdyzA")


def entry(video="NAKZwsghrDg", published="2026-12-01T01:00:00Z", channel=CHANNEL):
    return (f"<entry><id>yt:video:{video}</id><yt:videoId>{video}</yt:videoId>"
            f"<yt:channelId>{channel.channel_id}</yt:channelId><title>Fixture &amp; title</title>"
            f"<published>{published}</published><updated>2026-12-02T00:00:00Z</updated>"
            '<link rel="alternate" href="https://untrusted.example/not-a-video"/></entry>')


def feed(entries="", channel=CHANNEL):
    return ('<feed xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:yt="http://www.youtube.com/xml/schemas/2015">'
            f"<yt:channelId>{channel.channel_id}</yt:channelId>{entries}</feed>")


class Fetcher:
    def __init__(self, bodies):
        self.bodies, self.calls = bodies, []

    async def get_text(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.bodies.get(url)


class YouTubeDiscoveryTests(unittest.TestCase):
    def test_owner_manifest_ten_unique_channels_and_exact_secret_names(self):
        channels = youtube.load_channels()
        self.assertEqual(len(channels), 10)
        self.assertEqual({c.key for c in channels}, {
            "silverpalace", "nte", "endfield", "genshin", "starrail", "zzz", "hna",
            "wuwa", "burnnorblaze", "ananta"})
        self.assertEqual(next(c for c in channels if c.key == "wuwa"), CHANNEL)
        self.assertEqual(CHANNEL.webhook_secret, "DISCORD_WEBHOOK_YOUTUBE_WUWA")

    def test_manifest_invalid_or_duplicate_rows_are_not_silently_skipped(self):
        row = {"key": CHANNEL.key, "name": CHANNEL.name, "channel_id": CHANNEL.channel_id}
        bad = [None, {}, [row, row], [dict(row, key="WUWA")], [dict(row, channel_id="bad")],
               [dict(row, name="line\nbreak")], [dict(row, webhook="not allowed")]]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "channels.json"
            for rows in bad:
                with self.subTest(rows=rows):
                    path.write_text(json.dumps(rows))
                    with self.assertRaises(ValueError):
                        youtube.load_channels(path)

    def test_missing_empty_removed_webhook_is_zero_requests_and_no_manifest_read(self):
        fetcher = Fetcher({CHANNEL.feed_url: feed(entry())})
        for env in ({}, {CHANNEL.webhook_secret: ""}, {CHANNEL.webhook_secret: " \t"}):
            with patch.object(youtube, "load_channels", side_effect=AssertionError("must skip")):
                self.assertEqual(asyncio.run(youtube.discover(fetcher, env)), {})
        self.assertEqual(fetcher.calls, [])

    def test_fallback_and_force_webhooks_cannot_activate_discovery(self):
        fetcher = Fetcher({})
        env = {"DISCORD_WEBHOOK_URL": "unused", "DISCORD_WEBHOOK_NEWS_WUWA": "unused",
               "DISCORD_WEBHOOK_YOUTUBE": "unused", "FORCE_WEBHOOK": "unused"}
        self.assertEqual(asyncio.run(youtube.discover(fetcher, env)), {})
        self.assertEqual(fetcher.calls, [])

    def test_only_configured_channel_is_fetched_once_without_retries_or_redirects(self):
        fetcher = Fetcher({CHANNEL.feed_url: feed(entry())})
        result = asyncio.run(youtube.discover(fetcher, {CHANNEL.webhook_secret: "private-value"},
                                             channels=(CHANNEL, OTHER)))
        self.assertEqual(set(result), {"wuwa"})
        self.assertEqual(len(result["wuwa"].uploads), 1)
        self.assertEqual(fetcher.calls, [(CHANNEL.feed_url, {
            "source": "youtube:wuwa", "retries": 0,
            "headers": {"Accept": "application/atom+xml", "Cache-Control": "no-cache", "Pragma": "no-cache"},
            "allow_redirects": False, "timeout": 8, "response_headers": {}})])
        self.assertNotIn("private-value", repr(result))

    def test_feed_cache_diagnostics_are_bounded_typed_and_optional(self):
        class CachedFetcher:
            async def get_text(self, url, **kwargs):
                kwargs["response_headers"].update({"Age": "123", "Date": "Sun, 06 Dec 2026 03:30:40 GMT"})
                return feed(entry())
        result = asyncio.run(youtube.fetch_feed(CachedFetcher(), CHANNEL))
        self.assertEqual(result.cache_age, 123)
        self.assertEqual(result.response_date_ts, 1796527840)
        self.assertIsInstance(result.checked_ts, int)
        class OddFetcher:
            async def get_text(self, url, **kwargs):
                kwargs["response_headers"].update({"Age": "not-a-number", "Date": "bad date"})
                return feed(entry())
        result = asyncio.run(youtube.fetch_feed(OddFetcher(), CHANNEL))
        self.assertIsNone(result.cache_age)
        self.assertIsNone(result.response_date_ts)
        self.assertEqual(len(result.uploads), 1)

    def test_real_http_path_revalidates_and_captures_only_public_cache_headers(self):
        from types import SimpleNamespace

        from gamexpress.http import Fetcher as HttpFetcher

        calls = []
        class Body:
            async def iter_chunked(self, size):
                yield feed(entry()).encode()
        class Response:
            async def __aenter__(self):
                return SimpleNamespace(status=200, charset="utf-8", content=Body(), headers={
                    "Age": "600", "Date": "Sun, 06 Dec 2026 03:30:40 GMT", "Set-Cookie": "never-record"})
            async def __aexit__(self, *args):
                return False
        def get(url, **kwargs):
            calls.append((url, kwargs))
            return Response()
        async def fetch():
            return await youtube.fetch_feed(HttpFetcher(SimpleNamespace(get=get)), CHANNEL)
        result = asyncio.run(fetch())
        self.assertEqual(result.cache_age, 600)
        self.assertEqual(result.response_date_ts, 1796527840)
        self.assertEqual(calls[0][0], CHANNEL.feed_url)  # no random query/cache-busting URL
        self.assertEqual(calls[0][1]["headers"]["Cache-Control"], "no-cache")
        self.assertEqual(calls[0][1]["headers"]["Pragma"], "no-cache")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("never-record", repr(result))
        async def observe():
            headers = {"old": "discard"}
            await HttpFetcher(SimpleNamespace(get=get)).get_text(CHANNEL.feed_url, source="fixture", response_headers=headers)
            return headers
        self.assertEqual(asyncio.run(observe()), {"Age": "600", "Date": "Sun, 06 Dec 2026 03:30:40 GMT"})

    def test_secret_removal_stops_later_requests(self):
        fetcher = Fetcher({CHANNEL.feed_url: feed(entry())})
        env = {CHANNEL.webhook_secret: "private-value"}
        asyncio.run(youtube.discover(fetcher, env, channels=(CHANNEL,)))
        env.pop(CHANNEL.webhook_secret)
        self.assertEqual(asyncio.run(youtube.discover(fetcher, env, channels=(CHANNEL,))), {})
        self.assertEqual(len(fetcher.calls), 1)

    def test_unknown_secret_does_not_activate_known_channels(self):
        fetcher = Fetcher({})
        self.assertEqual(asyncio.run(youtube.discover(
            fetcher, {"DISCORD_WEBHOOK_YOUTUBE_UNKNOWN": "unused"}, channels=(CHANNEL,))), {})
        self.assertEqual(fetcher.calls, [])

    def test_same_timestamp_distinct_ids_are_both_retained_and_canonicalized(self):
        uploads = youtube.parse_feed(feed(entry() + entry("m9bFS7JHFUQ")), CHANNEL)
        self.assertEqual([u.video_id for u in uploads], ["NAKZwsghrDg", "m9bFS7JHFUQ"])
        self.assertEqual(uploads[0].url, "https://www.youtube.com/watch?v=NAKZwsghrDg")
        self.assertEqual(uploads[0].title, "Fixture & title")
        self.assertEqual(uploads[0].published_ts, 1796086800)

    def test_oldest_first_independent_of_feed_order(self):
        uploads = youtube.parse_feed(feed(entry("m9bFS7JHFUQ", "2026-12-02T00:00:00Z") + entry()), CHANNEL)
        self.assertEqual([u.video_id for u in uploads], ["NAKZwsghrDg", "m9bFS7JHFUQ"])

    def test_exact_duplicate_is_deduplicated(self):
        self.assertEqual(len(youtube.parse_feed(feed(entry() + entry()), CHANNEL)), 1)

    def test_conflicting_duplicate_fails_closed(self):
        with self.assertRaises(SourceUnavailable):
            youtube.parse_feed(feed(entry() + entry(published="2026-12-02T01:00:00Z")), CHANNEL)

    def test_empty_valid_feed_distinguished_from_failure(self):
        self.assertEqual(youtube.parse_feed(feed(), CHANNEL), ())
        fetcher = Fetcher({CHANNEL.feed_url: None})
        result = asyncio.run(youtube.discover(fetcher, {CHANNEL.webhook_secret: "private"}, channels=(CHANNEL,)))
        self.assertIsNone(result["wuwa"].uploads)
        self.assertEqual(result["wuwa"].error, "YouTube feed unavailable")

    def test_bad_responses_never_become_empty_baselines(self):
        bad = ["", "<html>blocked</html>", "<feed>", feed(entry(), OTHER),
               feed(entry(channel=OTHER)), feed(entry("invalid")),
               feed(entry(published="bad")), feed(entry(published="2026-12-01T00:00:00")),
               feed(entry()).replace("<id>yt:video:", "<id>foreign:"),
               '<!DOCTYPE feed [<!ENTITY x "expanded">]>' + feed(),
               "x" * (youtube.MAX_FEED_BYTES + 1)]
        for body in bad:
            with self.subTest(body=body[:90]), self.assertRaises(SourceUnavailable):
                youtube.parse_feed(body, CHANNEL)

    def test_partial_bad_feed_is_not_partially_accepted(self):
        with self.assertRaises(SourceUnavailable):
            youtube.parse_feed(feed(entry() + entry("bad")), CHANNEL)

    def test_bad_source_does_not_mask_other_channel_discovery(self):
        fetcher = Fetcher({CHANNEL.feed_url: "blocked", OTHER.feed_url: feed(entry(channel=OTHER), OTHER)})
        result = asyncio.run(youtube.discover(fetcher, {
            CHANNEL.webhook_secret: "private1", OTHER.webhook_secret: "private2"}, channels=(CHANNEL, OTHER)))
        self.assertIsNone(result["wuwa"].uploads)
        self.assertIn("XML", result["wuwa"].error)
        self.assertEqual(len(result["zzz"].uploads), 1)
        self.assertEqual(len(fetcher.calls), 2)

    def test_live_prefixless_channel_identifiers_bind_to_the_configured_channel(self):
        body = feed(entry()).replace(CHANNEL.channel_id, CHANNEL.channel_id[2:])
        body = body.replace("<yt:channelId>", f"<id>yt:channel:{CHANNEL.channel_id[2:]}</id><yt:channelId>", 1)
        self.assertEqual(youtube.parse_feed(body, CHANNEL)[0].video_id, "NAKZwsghrDg")
        with self.assertRaises(SourceUnavailable):
            youtube.parse_feed(body.replace(CHANNEL.channel_id[2:], OTHER.channel_id[2:]), CHANNEL)

    def test_conflicting_feed_id_rejected_even_if_channel_field_matches(self):
        body = feed(entry()).replace("<yt:channelId>", f"<id>yt:channel:{OTHER.channel_id[2:]}</id><yt:channelId>", 1)
        with self.assertRaises(SourceUnavailable):
            youtube.parse_feed(body, CHANNEL)

    def test_entry_count_bound(self):
        with self.assertRaises(SourceUnavailable):
            youtube.parse_feed(feed(entry() * (youtube.MAX_FEED_ENTRIES + 1)), CHANNEL)


def oembed(video="NAKZwsghrDg"):
    return {"type": "video", "provider_name": "YouTube", "title": "Fixture video",
            "author_name": "Fixture channel", "html": f'<iframe src="https://www.youtube.com/embed/{video}?feature=oembed"></iframe>'}


class PreviewCheckTests(unittest.TestCase):
    def test_watch_share_shorts_live_and_tracking_are_canonicalized(self):
        expected = "https://www.youtube.com/watch?v=NAKZwsghrDg"
        urls = ["NAKZwsghrDg", "https://youtu.be/NAKZwsghrDg?si=tracking",
                "http://m.youtube.com/watch?v=NAKZwsghrDg&feature=share",
                "https://www.youtube.com/shorts/NAKZwsghrDg?si=tracking",
                "https://www.youtube.com/live/NAKZwsghrDg",
                "https://www.youtube-nocookie.com/embed/NAKZwsghrDg?autoplay=1"]
        for url in urls:
            self.assertEqual(youtube.canonical_video_url(url), expected)

    def test_untrusted_or_ambiguous_urls_fail_before_requests(self):
        urls = ["https://youtube.com.evil.test/watch?v=NAKZwsghrDg",
                "https://youtu.be/NAKZwsghrDg/extra", "file:///etc/passwd",
                "https://u:p@youtube.com/watch?v=NAKZwsghrDg",
                "https://youtube.com:443/watch?v=NAKZwsghrDg",
                "https://youtube.com/watch?v=NAKZwsghrDg&v=m9bFS7JHFUQ",
                "https://youtube.com/watch?v=invalid", "https://localhost/NAKZwsghrDg"]
        fetcher = type("MetadataFetcher", (), {"get_json": AsyncMock()})()
        for url in urls:
            with self.assertRaises(ValueError):
                asyncio.run(youtube.check_preview(fetcher, url))
        fetcher.get_json.assert_not_called()

    def test_ready_metadata_uses_one_request_without_fetching_thumbnail_or_media(self):
        fetcher = type("MetadataFetcher", (), {"get_json": AsyncMock(return_value=oembed())})()
        result = asyncio.run(youtube.check_preview(fetcher, "https://youtu.be/NAKZwsghrDg?si=x"))
        self.assertEqual(result.status, "metadata_ready")
        self.assertEqual(result.attempts, 1)
        fetcher.get_json.assert_awaited_once_with(
            "https://www.youtube.com/oembed", source="youtube:oembed:NAKZwsghrDg",
            params={"url": "https://www.youtube.com/watch?v=NAKZwsghrDg", "format": "json"},
            retries=0, timeout=8, allow_redirects=False)

    def test_upcoming_stream_oembed_without_optional_title_is_not_falsely_cold(self):
        # Response shape observed live for Silver Palace's upcoming stream:
        # valid YouTube video/iframe but no top-level title. No playback claim.
        data = oembed()
        data.pop("title")
        fetcher = type("MetadataFetcher", (), {"get_json": AsyncMock(return_value=data)})()
        result = asyncio.run(youtube.check_preview(fetcher, "NAKZwsghrDg"))
        self.assertEqual(result.status, "metadata_ready")
        self.assertEqual(result.title, "")
        self.assertEqual(result.attempts, 1)
        fetcher.get_json.assert_awaited_once()

    def test_cold_metadata_retries_once_and_keeps_same_video_url(self):
        fetcher = type("MetadataFetcher", (), {"get_json": AsyncMock(side_effect=[None, oembed()])})()
        with patch.object(youtube.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            result = asyncio.run(youtube.check_preview(fetcher, "NAKZwsghrDg"))
        self.assertEqual(result.status, "metadata_ready")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(fetcher.get_json.await_count, 2)
        self.assertEqual(fetcher.get_json.call_args_list[0], fetcher.get_json.call_args_list[1])
        sleep.assert_awaited_once_with(1)

    def test_malformed_oembed_html_defers_preparation_instead_of_crashing(self):
        data = {**oembed(), "html": '<![unexpected]><iframe src="https://www.youtube.com/embed/NAKZwsghrDg"></iframe>'}
        fetcher = type("MetadataFetcher", (), {"get_json": AsyncMock(return_value=data)})()
        # This declaration raises in Python 3.11; newer HTMLParser versions may
        # recover it. Pin the parser-failure boundary on every supported runtime.
        with patch.object(youtube._Iframe, "feed", side_effect=AssertionError("unknown status keyword")) as parse, \
                patch.object(youtube.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            result = asyncio.run(youtube.prepare_notification(
                fetcher, {CHANNEL.webhook_secret: "private"}, CHANNEL, youtube.Upload("NAKZwsghrDg", "fixture", 1)))
        self.assertIsNone(result.payload)
        self.assertEqual(result.preview.status, "metadata_unavailable")
        self.assertEqual(result.preview.reason, "invalid_oembed_metadata")
        self.assertEqual(fetcher.get_json.await_count, 2)
        self.assertEqual(parse.call_count, 2)
        sleep.assert_awaited_once_with(1)

    def test_unknown_metadata_is_not_a_deleted_video_or_discord_embed_failure(self):
        fetcher = type("MetadataFetcher", (), {"get_json": AsyncMock(return_value=None)})()
        with patch.object(youtube.asyncio, "sleep", new_callable=AsyncMock):
            result = asyncio.run(youtube.check_preview(fetcher, "NAKZwsghrDg"))
        self.assertEqual(result.status, "metadata_unavailable")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(fetcher.get_json.await_count, 2)

    def test_wrong_video_or_provider_or_bad_html_is_not_ready(self):
        for data in [oembed("m9bFS7JHFUQ"), {**oembed(), "provider_name": "other"},
                     {**oembed(), "html": '<iframe src="https://evil.test/embed/NAKZwsghrDg"></iframe>'},
                     {**oembed(), "html": ""}, [],
                     {**oembed(), "html": oembed()["html"] * 2}]:
            self.assertFalse(youtube._valid_oembed(data, "https://www.youtube.com/watch?v=NAKZwsghrDg"))

    def test_absent_blank_removed_and_fallback_routes_do_not_check_metadata(self):
        fetcher = type("MetadataFetcher", (), {"get_json": AsyncMock()})()
        for env in [{}, {CHANNEL.webhook_secret: " "}, {"DISCORD_WEBHOOK_URL": "unused"},
                    {"DISCORD_WEBHOOK_NEWS_WUWA": "unused"}, {"FORCE_WEBHOOK": "unused"}]:
            self.assertIsNone(asyncio.run(youtube.prepare_notification(
                fetcher, env, CHANNEL, youtube.Upload("NAKZwsghrDg", "fixture", 1))))
        fetcher.get_json.assert_not_called()

    def test_prepared_message_is_plain_watch_link_not_components_or_suppressed_embed(self):
        fetcher = type("MetadataFetcher", (), {"get_json": AsyncMock(return_value=oembed())})()
        result = asyncio.run(youtube.prepare_notification(
            fetcher, {CHANNEL.webhook_secret: "private"}, CHANNEL, youtube.Upload("NAKZwsghrDg", "fixture", 1)))
        self.assertEqual(result.payload, {
            "content": "New upload from Wuthering Waves! https://www.youtube.com/watch?v=NAKZwsghrDg",
            "allowed_mentions": {"parse": []}})
        self.assertNotIn("private", repr(result))

    def test_cold_notification_is_deferred_without_transport_or_state_changes(self):
        fetcher = type("MetadataFetcher", (), {"get_json": AsyncMock(return_value=None)})()
        with patch.object(youtube.asyncio, "sleep", new_callable=AsyncMock):
            result = asyncio.run(youtube.prepare_notification(
                fetcher, {CHANNEL.webhook_secret: "private"}, CHANNEL, youtube.Upload("NAKZwsghrDg", "fixture", 1)))
        self.assertIsNone(result.payload)
        self.assertEqual(result.preview.status, "metadata_unavailable")


class YouTubeDeliveryTests(unittest.TestCase):
    def context(self, path, **env):
        from types import SimpleNamespace

        from gamexpress.config import load_settings
        from gamexpress.discord import SendResult
        from gamexpress.state import State

        opts = {"ONLY": "youtube", "GAME": "wuwa", CHANNEL.webhook_secret:
                "https://discord.com/api/webhooks/100000000000000001/fixture", **env}
        return SimpleNamespace(settings=load_settings(opts), active=True, youtube_authorized=True,
            state=State.load(path), now=1800000000, candidate_deadline=None, report=[], warnings=[], errors=[],
            fetcher=SimpleNamespace(), webhook=SimpleNamespace(unconfirmed_post=False,
            send_plain=AsyncMock(return_value=SendResult(True, 200, message_id="123")),
            fetch=AsyncMock(), edit_plain=AsyncMock(return_value=SendResult(True, 200, message_id="123"))))

    def execute(self, ctx, uploads, *, preview=True, clock=None, feed_error=None):
        from gamexpress import youtube as delivery

        metadata = youtube.PreviewCheck("", "metadata_ready" if preview else "metadata_unavailable", 1)
        with patch.object(youtube, "load_channels", return_value=(CHANNEL, OTHER)), \
             patch.object(youtube, "fetch_feed", new_callable=AsyncMock,
                          return_value=youtube.Discovery(CHANNEL, uploads), side_effect=feed_error) as feed_mock, \
             patch.object(youtube, "check_preview", new_callable=AsyncMock, return_value=metadata) as check, \
             patch.object(delivery.time, "time", side_effect=clock, return_value=ctx.now):
            asyncio.run(delivery.run(ctx))
        return feed_mock, check

    def seeded(self, path):
        ctx = self.context(path)
        self.execute(ctx, (youtube.Upload("NAKZwsghrDg", "baseline", 1),))
        self.assertFalse(ctx.webhook.send_plain.called)
        return self.context(path)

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
            self.execute(ctx, ())  # pending is not dropped outside finite rolling feed
            self.assertEqual(ctx.webhook.send_plain.await_count, 1)
            self.assertEqual(json.loads(path.read_text())["youtube"]["wuwa"]["videos"][fresh.video_id]["status"], "posted")
            ctx = self.context(path)
            feed_mock, check = self.execute(ctx, (youtube.Upload(fresh.video_id, "changed title", 42),))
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
            self.assertTrue(any("first_seen_to_confirmation_s=90" in line for line in ctx.report))
            self.assertTrue(any("publication_to_confirmation_s=1290" in line for line in ctx.report))

    def test_pending_delivery_survives_feed_outage_or_reader_exception(self):
        from gamexpress.models import RetryableWarning

        for error in (None, RuntimeError("reader unavailable")):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "state.json"
                ctx = self.seeded(path)
                self.execute(ctx, (youtube.Upload("m9bFS7JHFUQ", "new", 2),), preview=False)
                ctx = self.context(path)
                self.execute(ctx, None, feed_error=error)
                self.assertEqual(ctx.webhook.send_plain.await_count, 1)
                self.assertEqual(ctx.state.data["youtube"]["wuwa"]["videos"]["m9bFS7JHFUQ"]["status"], "posted")
                self.assertFalse(ctx.errors)
                self.assertTrue(ctx.warnings and all(isinstance(w, RetryableWarning) for w in ctx.warnings))
                ctx = self.context(path)
                self.execute(ctx, None, feed_error=error)
                self.assertFalse(ctx.webhook.send_plain.called)

    def test_first_feed_outage_never_establishes_baseline_and_cold_pending_never_posts(self):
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
            self.assertTrue(any("first_seen_to_confirmation_s=unknown" in line for line in ctx.report))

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

    def test_up_to_date_feed_has_per_run_freshness_diagnostics_without_state_churn(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            ctx = self.seeded(path)
            before = path.read_bytes()
            self.execute(ctx, (youtube.Upload("NAKZwsghrDg", "baseline", 1),))
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(any("newest_id=NAKZwsghrDg" in line and "publication time is not" in line for line in ctx.report))
            self.assertFalse(ctx.webhook.send_plain.called)

    def test_global_pause_passive_test_and_missing_routes_have_zero_requests(self):
        with tempfile.TemporaryDirectory() as td:
            for env in ({"ENABLED_FEATURES": "none"}, {CHANNEL.webhook_secret: " "},
                        {CHANNEL.webhook_secret: "", "FORCE_WEBHOOK": "ignored"},
                        {"TEST_MODE": "1"}, {CHANNEL.webhook_secret: "https://evil.example/webhook"}):
                ctx = self.context(Path(td) / "state.json", **env)
                feed_mock, check = self.execute(ctx, ())
                self.assertFalse(feed_mock.called or check.called or ctx.webhook.send_plain.called)
            for active, authorized, role in ((False, True, "primary"), (True, False, "primary"), (True, True, "standby")):
                ctx = self.context(Path(td) / "state.json", INSTANCE_ROLE=role)
                ctx.active, ctx.youtube_authorized = active, authorized
                feed_mock, check = self.execute(ctx, ())
                self.assertFalse(feed_mock.called or check.called)

    def test_route_removal_rotation_missing_or_malformed_ledger_never_reseeds(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            self.seeded(path)
            for env in ({CHANNEL.webhook_secret: ""}, {CHANNEL.webhook_secret:
                        "https://discord.com/api/webhooks/100000000000000002/changed"}):
                ctx = self.context(path, **env)
                feed_mock, check = self.execute(ctx, ())
                self.assertFalse(feed_mock.called or check.called or ctx.webhook.send_plain.called)
            for damaged in ({}, {"wuwa": []}):
                ctx = self.context(path)
                ctx.state.data["youtube"] = damaged
                feed_mock, check = self.execute(ctx, ())
                self.assertFalse(feed_mock.called or check.called or ctx.webhook.send_plain.called)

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
                 patch.object(youtube, "fetch_feed", new_callable=AsyncMock, side_effect=[
                     youtube.Discovery(CHANNEL, None), youtube.Discovery(OTHER, ())]) as f:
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
                     patch.object(youtube, 'fetch_feed', new_callable=AsyncMock) as feed_mock, \
                     patch.object(youtube, 'check_preview', new_callable=AsyncMock) as check:
                    asyncio.run(delivery.run(ctx))
                feed_mock.assert_not_called()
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
                 patch.object(youtube, 'fetch_feed', new_callable=AsyncMock) as feed_mock:
                result = asyncio.run(runner.run_once(opts, session=object()))
            notify.assert_not_called()
            feed_mock.assert_not_called()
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
                 patch.object(youtube, "fetch_feed", new_callable=AsyncMock, return_value=youtube.Discovery(CHANNEL, ())) as f:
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
