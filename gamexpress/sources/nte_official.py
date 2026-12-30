"""Bounded reader for the publisher's NTE launcher media manifest.

Perfect World does not publish NTE launcher KV/video as web media: the files
ship inside a versioned launcher package as ZIPs listed in ``AllFiles.xml``.
This module follows that chain (``Version.ini`` -> ``AllFiles.xml`` ->
``bgimgs/config.json`` -> packaged media), verifies every artifact against
the manifest's own MD5s, and extracts with hard size caps. It returns bytes
plus SHA-256 identities; hosting/delivery (Discord vault upload) lives in
``maintenance`` so this source stays a pure, offline-testable reader.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from urllib.parse import urlsplit

from ..http import BROWSER_UA

APP_ID = "3000001"
VERSION_URLS = (
    "https://ntecdn2.perfectworld.com/hd/publish_PC/launcher/Version.ini",
    "https://ntecdn1.perfectworld.com/hd/publish_PC/launcher/Version.ini",
)
REFERER = "https://nte.perfectworld.com/"
CDN_HOST_RE = r"ntecdn\d+\.perfectworld\.com"

MANIFEST_MAX = 24 * 1024 * 1024
CONFIG_ZIP_MAX = 512 * 1024
CONFIG_ENTRY_MAX = 256 * 1024
MEDIA_ZIP_MAX = 48 * 1024 * 1024
MEDIA_ENTRY_MAX = 64 * 1024 * 1024
MAX_MANIFEST_FILES = 200_000

_MD5_RE = re.compile(r"[0-9a-f]{32}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_VAULT_URL_RE = re.compile(
    r"https://cdn\.discordapp\.com/attachments/\d+/\d+/[^/\s?#]+(?:\?[^/\s?#]*)?\Z")


def valid_cdn_url(url: object) -> bool:
    """Only the publisher launcher CDN roots may be followed."""
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and bool(re.fullmatch(CDN_HOST_RE, parts.hostname or ""))
            and parts.path.startswith("/hd/publish_PC/launcher/"))


def valid_vault_url(url: object, digest: object) -> bool:
    """A vault attachment URL bound to a full SHA-256 identity (no ``?v=`` games)."""
    return (isinstance(url, str) and isinstance(digest, str)
            and bool(_SHA256_RE.fullmatch(digest)) and bool(_VAULT_URL_RE.fullmatch(url)))


def vault_ids(url: object) -> tuple[str, str] | None:
    """(channel_id, attachment_id) from a vault attachment URL path.

    The second segment is the ATTACHMENT id, not the message id (live probe
    2026-12-29: channel-listed messages carry different ids, and only the
    listed id fetches HTTP 200; the attachment id 404s ``10008``). Never use
    it as a message id — legacy ledger entries recover the real message id
    via a bot channel list (see maintenance._vault_discover_message_id)."""
    if not isinstance(url, str):
        return None
    m = re.match(r"https://cdn\.discordapp\.com/attachments/(\d+)/(\d+)/", url)
    return (m.group(1), m.group(2)) if m else None


def vault_expiry(url: object) -> int:
    """Epoch seconds when a signed vault URL stops resolving; 0 when unsigned/absent."""
    if not isinstance(url, str):
        return 0
    m = re.search(r"[?&]ex=([0-9a-fA-F]+)", url)
    if not m:
        return 0
    try:
        return int(m.group(1), 16)
    except ValueError:
        return 0


def md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()  # noqa: S324 - publisher manifest checksum, identity only


def _safe_rel(path: object) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    rel = path.replace("\\", "/").lstrip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def parse_version_ini(text: object) -> tuple[str, str] | None:
    """(launcher version, FileListURL) from Version.ini, following nothing yet."""
    if not isinstance(text, str):
        return None
    version = ""
    file_list_url = ""
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == "version" and value and not version:
            version = value[:64]
        elif key == "filelisturl" and value and not file_list_url:
            file_list_url = value
    if not version or not valid_cdn_url(file_list_url) or not file_list_url.endswith("/AllFiles.xml"):
        return None
    return version, file_list_url


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _attrs(elem: ET.Element) -> dict[str, str]:
    return {k.rsplit("}", 1)[-1].lower(): v for k, v in elem.attrib.items()}


def parse_all_files(data: bytes, file_list_url: str) -> dict | None:
    """Manifest identity: product version, base URLs, and per-file MD5/size records."""
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MANIFEST_MAX:
        return None
    try:
        root = ET.fromstring(bytes(data))
    except (ET.ParseError, ValueError):
        return None
    product_version = ""
    base_urls: list[str] = []
    files: dict[str, dict] = {}
    for elem in root.iter():
        kind = _local(elem.tag)
        if kind == "productversion":
            if not product_version:
                product_version = (_attrs(elem).get("version") or "").strip().strip("/")
        elif kind == "url":
            base = (_attrs(elem).get("baseurl") or "").strip().rstrip("/")
            if base and valid_cdn_url(base + "/") and base not in base_urls:
                base_urls.append(base)
        elif kind == "file":
            if len(files) >= MAX_MANIFEST_FILES:
                return None
            a = _attrs(elem)
            rel = _safe_rel(a.get("path"))
            if rel is None:
                continue

            def _int(v: object) -> int:
                try:
                    return max(0, int(str(v or "0").strip()))
                except ValueError:
                    return 0

            files[rel.lower()] = {
                "path": rel,
                "size": _int(a.get("size")),
                "md5": (a.get("checksum") or "").strip().lower(),
                "zip_size": _int(a.get("zipsize")),
                "zip_md5": (a.get("zipchecksum") or "").strip().lower(),
            }
    if not product_version or not files:
        return None
    # Fallback base: the manifest's own folder, mirroring Dolphin Launcher — the
    # publisher <Url> should exist, but a derived mirror keeps the chain alive.
    trimmed = file_list_url.rstrip("/")
    parent = trimmed.rsplit("/", 1)[0] if "/" in trimmed else ""
    grand = parent.rsplit("/", 1)[0] if "/" in parent else ""
    if grand and valid_cdn_url(grand + "/") and grand not in base_urls:
        base_urls.append(grand)
    if not base_urls:
        return None
    return {"product_version": product_version, "base_urls": base_urls, "files": files}


def _media_rel(name: object) -> str | None:
    """Resolve one config.json media name under ResFilesM/<app>/bgimgs only."""
    rel = _safe_rel(name)
    if rel is None:
        return None
    low = rel.lower()
    prefix = f"resfilesm/{APP_ID}/bgimgs"
    if low.startswith(prefix + "/"):
        return rel
    if low.startswith("bgimgs/"):
        return f"ResFilesM/{APP_ID}/{rel}"
    if "/" not in rel:
        return f"ResFilesM/{APP_ID}/bgimgs/{rel}"
    return None


def _name_of(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("file", "name", "url", "path"):
            v = value.get(key)
            if isinstance(v, str) and v:
                return v
    return None


def parse_bg_config(data: bytes) -> dict | None:
    """The launcher background JSON: one video plus still images, names only."""
    try:
        cfg = json.loads(bytes(data).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(cfg, dict):
        return None
    video = _media_rel(_name_of(cfg.get("video")))
    if video is None:
        return None
    images: list[str] = []
    raw_images = cfg.get("imgs") or cfg.get("images") or cfg.get("image")
    if isinstance(raw_images, list):
        for item in raw_images:
            rel = _media_rel(_name_of(item))
            if rel is not None and rel not in images:
                images.append(rel)
    elif isinstance(raw_images, str):
        rel = _media_rel(raw_images)
        if rel is not None:
            images.append(rel)
    return {"video": video, "images": images}


def extract_entry(zip_bytes: bytes, *, zip_md5: str = "", max_entry: int = MEDIA_ENTRY_MAX) -> bytes | None:
    """Extract the first regular file entry with hard caps; never trusts sizes."""
    if not isinstance(zip_bytes, (bytes, bytearray)) or not zip_bytes:
        return None
    if zip_md5 and md5_hex(bytes(zip_bytes)) != zip_md5:
        return None
    try:
        archive = zipfile.ZipFile(io.BytesIO(bytes(zip_bytes)))
    except (zipfile.BadZipFile, OSError):
        return None
    for info in archive.infolist():
        if info.is_dir():
            continue
        if info.file_size > max_entry:
            return None
        out = bytearray()
        try:
            with archive.open(info) as fh:
                while True:
                    chunk = fh.read(1024 * 64)
                    if not chunk:
                        break
                    out += chunk
                    if len(out) > max_entry:
                        return None
        except (zipfile.BadZipFile, OSError, RuntimeError):
            return None
        return bytes(out)
    return None


def _headers() -> dict[str, str]:
    return {"User-Agent": BROWSER_UA, "Referer": REFERER, "Accept-Encoding": "identity"}


async def _get_bytes(fetcher, url: str, *, max_bytes: int, source: str) -> bytes | None:
    read = getattr(fetcher, "get_bytes", None)
    if not callable(read):
        return None
    try:
        data = await read(url, source=source, max_bytes=max_bytes, headers=_headers(),
                          retries=1, timeout=30, host_re=CDN_HOST_RE)
    except TypeError:
        data = await read(url, source=source, max_bytes=max_bytes, headers=_headers())
    return data if isinstance(data, (bytes, bytearray)) else None


async def fetch_version(fetcher) -> tuple[str, str] | None:
    """Cheap discovery read: (launcher version, FileListURL) from either mirror."""
    for url in VERSION_URLS:
        data = await _get_bytes(fetcher, url, max_bytes=64 * 1024, source="nte-official-version")
        if data:
            parsed = parse_version_ini(data.decode("utf-8", errors="replace"))
            if parsed is not None:
                return parsed
    return None


async def resolve_manifest(fetcher, file_list_url: str, version: str) -> dict | None:
    """Fetch + parse AllFiles.xml and locate the bgimgs config record."""
    data = await _get_bytes(fetcher, file_list_url, max_bytes=MANIFEST_MAX, source="nte-official-manifest")
    manifest = parse_all_files(data, file_list_url) if data else None
    if manifest is None:
        return None
    suffix = f"resfilesm/{APP_ID.lower()}/bgimgs/config.json"
    config_path = next((e["path"] for k, e in manifest["files"].items() if k.endswith(suffix)), None)
    if config_path is None:
        return None
    manifest.update(version=version, file_list_url=file_list_url, config_path=config_path)
    return manifest


async def _fetch_entry_zip(fetcher, manifest: dict, rel: str) -> bytes | None:
    product = manifest["product_version"].strip("/")
    for base in manifest["base_urls"]:
        url = f"{base.rstrip('/')}/{product}/{rel}.zip"
        data = await _get_bytes(fetcher, url, max_bytes=MEDIA_ZIP_MAX, source="nte-official-media")
        if data:
            return bytes(data)
    return None


def _verified_extract(zip_bytes: bytes | None, entry: dict, *, max_entry: int) -> bytes | None:
    if not zip_bytes:
        return None
    out = extract_entry(zip_bytes, zip_md5=entry.get("zip_md5") or "", max_entry=max_entry)
    if out is None:
        return None
    expected_md5 = entry.get("md5") or ""
    if expected_md5 and md5_hex(out) != expected_md5:
        return None
    if entry.get("size") and len(out) != entry["size"]:
        return None
    return out


async def fetch_media(fetcher, manifest: dict) -> dict | None:
    """Download+verify the config-selected video (required) and first still (optional)."""
    files: dict = manifest["files"]
    config_entry = files.get(manifest["config_path"].lower())
    if config_entry is None:
        return None
    config_zip = await _fetch_entry_zip(fetcher, manifest, config_entry["path"])
    if config_zip is None or len(config_zip) > CONFIG_ZIP_MAX:
        return None
    config_bytes = _verified_extract(config_zip, config_entry, max_entry=CONFIG_ENTRY_MAX)
    if config_bytes is None:
        return None
    cfg = parse_bg_config(config_bytes)
    if cfg is None:
        return None

    video_entry = files.get(cfg["video"].lower())
    if video_entry is None:
        return None
    video_zip = await _fetch_entry_zip(fetcher, manifest, video_entry["path"])
    video_bytes = _verified_extract(video_zip, video_entry, max_entry=MEDIA_ENTRY_MAX)
    if video_bytes is None:
        return None
    result = {
        "config_md5": config_entry.get("md5") or md5_hex(config_bytes),
        "video_name": video_entry["path"].rsplit("/", 1)[-1],
        "video_bytes": video_bytes,
        "video_sha256": hashlib.sha256(video_bytes).hexdigest(),
        "image_name": None,
        "image_bytes": None,
        "image_sha256": None,
    }
    for rel in cfg["images"]:
        entry = files.get(rel.lower())
        if entry is None:
            continue
        image_zip = await _fetch_entry_zip(fetcher, manifest, entry["path"])
        image_bytes = _verified_extract(image_zip, entry, max_entry=MEDIA_ENTRY_MAX)
        if image_bytes is not None:
            result.update(image_name=entry["path"].rsplit("/", 1)[-1],
                          image_bytes=image_bytes,
                          image_sha256=hashlib.sha256(image_bytes).hexdigest())
            break
    return result
