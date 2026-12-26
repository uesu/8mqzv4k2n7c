"""Bounded tier-one KV companions, independent of the primary-video lock.

A KV never displaces a retained video, manufactures a phase, or borrows an
unowned feed image. The caller persists the selection only after Discord PATCH
or POST succeeds. Existing primary-media tier numbers remain migration-safe;
``kv_media_tier=1`` describes this independent top-priority artwork slot.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit


def reviewed_urls(plan):
    value = (plan.get("override") or {}).get("launch_kv")
    if not isinstance(value, dict) or value.get("reviewed") is not True:
        return []
    urls = value.get("urls")
    if not isinstance(urls, list) or not 1 <= len(urls) <= 2 or any(not isinstance(u, str) for u in urls):
        return []
    return urls


def image_url(url):
    if not isinstance(url, str) or url != url.strip():
        return False
    try:
        p = urlsplit(url)
        return bool(p.scheme == "https" and p.hostname and not p.username and not p.password
                    and p.port in (None, 443) and not p.fragment
                    and not re.search(r"[\s\\<>]", url)
                    and re.search(r"\.(?:webp|png|jpe?g)$", p.path, re.I))
    except ValueError:
        return False


async def select(ctx, game, version, plan, primary, secondary, *, basic_info, versions_state,
                 cache, kuro_media=None, retained=None, kind=None, kuro_notice=None):
    # `kuro_notice` is the version's Update Maintenance Notice article image (the
    # KV); `kind` gates the launcher first frame to live/maintenance video cards.
    # Lazy import avoids a maintenance/module cycle and reuses its exact launch
    # identity, prior-use, byte-signature and hash verification rules.
    from . import maintenance as m
    from .sources import nte_official
    from .textutil import find_version

    candidates = []
    retained_urls = [u for u in retained[:2] if image_url(u)] if isinstance(retained, list) else []
    if len(retained_urls) == 2:
        return retained_urls
    override = plan.get("override") or {}
    reviewed = reviewed_urls(plan)
    if "launch_kv" in override:
        pins = override["launch_kv"] if isinstance(override["launch_kv"], dict) else {}
        digests = pins.get("sha256") if isinstance(pins.get("sha256"), dict) else {}
        candidates = [(u, str(digests.get(u) or "")) for u in reviewed if image_url(u)]
    elif image_url(override.get("launch_image")):
        # Existing explicitly version-pinned launch art is already reviewed
        # identity, including Silver's exact full-hash launch still.
        candidates = [(override["launch_image"], str(override.get("launch_image_sha256") or ""))]
    elif game.launcher.get("type") == "hoyoplay":
        info = ctx.versions.get(game.key) or {}
        matches = version in (info.get("pre"), info.get("live"))
        for row in basic_info.get(str(game.launcher.get("game_id") or "")) or []:
            if not isinstance(row, dict):
                continue
            # A same-slot video/poster relationship is explicit. Never call an
            # unrelated static event/banner slot this video's KV by upload date.
            if not (any(v and m._same_url_locator(row.get("video") or "", v) for v in (primary, secondary))
                    or (not row.get("video") and primary and m._same_url_locator(row.get("background") or "", primary))):
                continue
            url = row.get("background")
            linked = [v for link in row.get("links") or [] if (v := find_version(link))]
            if (not image_url(url) or urlsplit(url).hostname not in m._HOYOPLAY_BACKGROUND_HOSTS.get(game.key, ())
                    or (linked and version not in linked) or (not linked and not matches)
                    or not m._is_launch_window_compatible(url, now=ctx.now,
                        preinstall_ts=plan.get("preinstall_ts"), maint_start_ts=plan.get("maint_start_ts"),
                        explicit_version_link=version in linked)
                    or (version not in linked and m._url_used_by_prior_version(url, version, versions_state,
                        preinstall_ts=plan.get("preinstall_ts"), maint_start_ts=plan.get("maint_start_ts")))):
                continue
            candidates.append((url, row.get("background_md5") or ""))
    elif game.launcher.get("type") == "kuro":
        # Card order: [KV article] then [KV first frame]. The notice article is
        # the version's KV and posts days before pre-load; the launcher first
        # frame rides only on live/maintenance video cards — a pre-load frame
        # would name a pre-load with the next version's splash art.
        if kuro_notice and image_url(kuro_notice):
            candidates.append((kuro_notice, ""))
        if (kind in ("maintenance", "live") and isinstance(kuro_media, dict)
                and kuro_media.get("version") == version and primary == kuro_media.get("video")
                and image_url(kuro_media.get("artwork") or "")):
            candidates.append((kuro_media.get("artwork"), ""))
    elif game.key in ("nte", "endfield"):
        background = plan.get(game.key + "_observed_background") or {}
        if background.get("owner") == version and primary == background.get("video"):
            candidates.append((background.get("image"), background.get("image_sha256") or ""))
    if game.key == "silverpalace":
        from .sources import silver_launcher

        # The two exact reviewed launch stills are visual aliases, not two KVs.
        # Keep a delivered mirror primary instead of adding a duplicate official
        # encoding; never infer equivalence for a future feed row/unknown URL.
        alias = next((u for u in [*retained_urls, primary] if silver_launcher.reviewed_digest(u)), None)
        if alias:
            candidates = [(alias, silver_launcher.reviewed_digest(alias))
                          if silver_launcher.valid_reviewed_image(u, digest) else (u, digest)
                          for u, digest in candidates]
    # Add only missing companions. Never rotate a delivered KV merely because
    # a launcher slot changed; transient failures also retain its receipt.
    result = list(retained_urls)
    for url, digest in candidates:
        if (image_url(url) and not any(m._same_url_locator(url, previous) for previous in result)
                and await m._verify_launch_artwork(ctx.fetcher, url, ctx.now, cache=cache,
                                                   expected_sha256=digest)):
            prefixes = getattr(ctx.fetcher, "media_prefixes", None)
            # Reviewed mirror/Silver images were checked in full against their required
            # SHA-256 and image signature by the dedicated verifier above.
            if (isinstance(prefixes, dict) and not url.startswith("https://peebify.net/")
                    and not nte_official.valid_vault_url(url, digest)
                    and not (game.key == "silverpalace" and silver_launcher.valid_reviewed_image(url, digest))):
                observed = prefixes.get(url)
                if not isinstance(observed, tuple) or len(observed) != 2:
                    continue
                data, mime = observed
                if not (isinstance(data, bytes) and isinstance(mime, str) and mime.split(";", 1)[0].strip().lower()
                        in ("image/webp", "image/png", "image/jpeg", "application/octet-stream")
                        and (data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"))
                             or (data.startswith(b"RIFF") and data[8:12] == b"WEBP"))):
                    continue
            result.append(url)
        if len(result) == 2:
            break
    return result
