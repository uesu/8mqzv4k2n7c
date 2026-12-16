"""Text helpers: HTML / HoYoLAB structured content -> plain text, version and link extraction."""

from __future__ import annotations

import html
import json
import re
from html.parser import HTMLParser

VERSION_RE = re.compile(r"\b(?:Version|Ver\.?|V)\s?(\d{1,2}\.\d{1,2})\b", re.I)
_QUOTED_AFTER = r"\s*[\"“”「『]([^\"“”」』\n]{2,80})[\"“”」』]"
URL_RE = re.compile(r"https?://[^\s<>\"'）)\]]+", re.I)
YOUTUBE_ID_RE = re.compile(
    r"(?:youtube(?:-nocookie)?\.com/(?:watch\?(?:[^\s]*&)?v=|live/|shorts/|embed/)|"
    r"youtu\.be/|piped\.video/(?:watch\?(?:[^\s]*&)?v=)?)([A-Za-z0-9_-]{11})")


_DIRECT_MEDIA_RE = re.compile(r"\.(?:mp4|webm|mov|gif|jpe?g|png|webp)(?:[?#]|$)", re.I)


def _http_media_url(raw: str | None) -> str:
    url = html.unescape(str(raw or "")).strip()
    return url if url.lower().startswith(("http://", "https://")) else ""


class _HTMLText(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self.images: list[str] = []
        self._skip = 0
        self._in_video = 0
        self._video_src = ""
        self._video_poster = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self._skip += 1
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        if tag == "img":
            src = _http_media_url(a.get("src"))
            if src:
                self.images.append(src)
        if tag == "iframe":
            src = _http_media_url(a.get("src"))
            if src:
                self.links.append(src)
        if tag == "video":
            self._in_video += 1
            src = _http_media_url(a.get("src"))
            poster = _http_media_url(a.get("poster"))
            if src:
                self.links.append(src)
                self._video_src = src
            if poster and not self._video_poster:
                self._video_poster = poster
        if tag == "source" and self._in_video:
            src = _http_media_url(a.get("src"))
            if src and not self._video_src:
                self._video_src = src

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        if tag == "video" and self._in_video:
            self._in_video -= 1
            if not self._in_video:
                pick = self._video_src or self._video_poster
                if pick:
                    self.images.append(pick)
                self._video_src = ""
                self._video_poster = ""
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)

    def close(self) -> None:
        super().close()
        pick = self._video_src or self._video_poster
        if pick:
            self.images.append(pick)
        self._in_video = 0
        self._video_src = ""
        self._video_poster = ""


def html_to_text(raw: str) -> tuple[str, list[str], list[str]]:
    """Return (text, links, images) from an HTML fragment."""
    p = _HTMLText()
    try:
        p.feed(raw or "")
        p.close()
    except Exception:  # malformed HTML: fall back to tag stripping
        return clean_text(re.sub(r"<[^>]+>", "\n", html.unescape(raw or ""))), [], []
    return clean_text("".join(p.parts)), dedupe(p.links), dedupe(p.images)


def structured_to_text(structured: str) -> tuple[str, list[str], list[str]]:
    """HoYoLAB 'structured_content' (Quill delta JSON) -> (text, links, images).

    getPostFull sometimes returns content == 'en-us' (a HoYoLAB quirk — the
    real body is only in structured_content)."""
    try:
        ops = json.loads(structured or "[]")
    except (json.JSONDecodeError, TypeError):
        return "", [], []
    parts: list[str] = []
    links: list[str] = []
    images: list[str] = []
    for op in ops if isinstance(ops, list) else []:
        ins = op.get("insert") if isinstance(op, dict) else None
        attrs = (op.get("attributes") or {}) if isinstance(op, dict) else {}
        if isinstance(ins, str):
            parts.append(ins)
            if attrs.get("link"):
                links.append(attrs["link"])
        elif isinstance(ins, dict):
            img = _http_media_url(ins.get("image"))
            if img:
                images.append(img)
            vid = _http_media_url(ins.get("video"))
            if vid:
                links.append(vid)
                if _DIRECT_MEDIA_RE.search(vid):
                    images.append(vid)
            lc = ins.get("link_card")
            if isinstance(lc, dict):
                lc_url = _http_media_url(lc.get("origin_url") or lc.get("landing_url") or lc.get("url"))
                lc_title = str(lc.get("title") or ins.get("backup_text") or "").strip()
                if lc_title:
                    parts.append(f"\n{lc_title}\n")
                if lc_url:
                    links.append(lc_url)
    return clean_text("".join(parts)), dedupe(links), dedupe(images)


# Characters that must never reach a Discord card. Scraped text passes through here, and these
# are invisible or layout-controlling: C0/C1 controls, zero-width joiners/spaces, the bidi
# overrides (U+202A-202E, U+2066-2069) that can display "NEWS" as "SWEN" or hide a URL's real
# host inside a line of text, and the BOM. Stripping them keeps a card honest about what it
# says. \n and \t are kept - they are real formatting.
_INVISIBLE = re.compile(
    "[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f"
    "\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]"
)


def strip_invisible(text: str) -> str:
    return _INVISIBLE.sub("", text or "")


def clean_text(text: str, *, preserve_list_indent: bool = False) -> str:
    text = html.unescape(text or "").replace("\r", "")
    text = strip_invisible(text).replace("\u00a0", " ")
    if preserve_list_indent:
        lines = []
        for line in text.split("\n"):
            marker = re.match(r"^( *)(?=(?:- |\d+\. ))", line)
            indent = marker[1] if marker else ""
            lines.append(indent + re.sub(r"[ \t]+", " ", line).strip())
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def dedupe(seq):
    out, seen = [], set()
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def find_versions(text: str) -> list[str]:
    return dedupe(m.group(1) for m in VERSION_RE.finditer(text or ""))


def find_version(text: str) -> str | None:
    v = find_versions(text)
    return v[0] if v else None


def find_version_name(text: str, version: str | None) -> str | None:
    """Version 4.5 "To Roll the Stars in Astropolis"  ->  To Roll the Stars in Astropolis"""
    if not text:
        return None
    if version:
        v = re.escape(version)
        for rx in (r"(?:Version|Ver\.?|V)\s?" + v + _QUOTED_AFTER,
                   r"[\"“「『]([^\"”」』\n]{2,80})[\"”」』]\s*(?:Version|Ver\.?|V)\s?" + v):
            m = re.search(rx, text, re.I)
            if m:
                name = m.group(1).strip().rstrip(".,!")
                if not re.search(r"special|program|broadcast", name, re.I):
                    return name
    return None


def version_key(v: str | None) -> tuple[int, int]:
    try:
        a, b = (v or "0.0").split(".")[:2]
        return int(a), int(b)
    except ValueError:
        return (0, 0)


def bump_minor(v: str) -> str:
    a, b = version_key(v)
    return f"{a}.{b + 1}"


def short_version(tag: str | None) -> str | None:
    """'7.1.0' -> '7.1'"""
    if not tag:
        return None
    m = re.match(r"(\d+)\.(\d+)", tag)
    return f"{int(m.group(1))}.{int(m.group(2))}" if m else None


def find_urls(text: str) -> list[str]:
    return dedupe(u.rstrip(".,!?;:") for u in URL_RE.findall(text or ""))


def youtube_id(url_or_text: str) -> str | None:
    m = YOUTUBE_ID_RE.search(url_or_text or "")
    return m.group(1) if m else None


def youtube_video_url(links: list[str], text: str = "") -> str | None:
    for candidate in list(links) + find_urls(text):
        vid = youtube_id(candidate)
        if vid:
            return f"https://www.youtube.com/watch?v={vid}"
    return None


def twitch_url(links: list[str], text: str = "") -> str | None:
    for candidate in list(links) + find_urls(text):
        if re.search(r"twitch\.tv/[A-Za-z0-9_]+", candidate):
            return candidate.split("?")[0].rstrip("/")
    return None


_SENT_SPLIT = re.compile(r"(?<!\bVer\.)(?<!\bNo\.)(?<!approx\.)(?<!\bvs\.)(?<=[.!?。！？])\s+(?=\S)")


def sentences(text: str) -> list[str]:
    """Split into sentence-ish chunks: lines, HoYoverse section markers (〓Title〓 ▌ ■ ●),
    then sentence punctuation (abbreviations like 'Ver. 4.6' stay intact)."""
    text = re.sub(r"〓([^〓\n]{1,60})〓", r"\n\1\n", text or "")
    text = re.sub(r"\s*[▌■●]\s*", "\n", text)
    out: list[str] = []
    for line in text.split("\n"):
        line = line.strip(" ※")
        if not line:
            continue
        for part in _SENT_SPLIT.split(line):
            part = part.strip()
            if part:
                out.append(part)
    return out


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


# Ordered article blocks are deliberately separate from schedule/code extraction.
# No image ranking/aspect-ratio dedup here: two different same-shaped pictures are not duplicates.
MARKDOWN_LINK_INSIDE = r"(?:\[[^\[\]\n]*\]|[^\[\]\n])+"
MARKDOWN_LINK_RE = re.compile(rf"\[({MARKDOWN_LINK_INSIDE})\]\((https?://[^)\s]+)\)")
_BARE_HTTP_URL_RE = re.compile(r"^https?://[^\s<>\[\]]+$", re.I)
_INLINE_HTTP_URL_RE = re.compile(r"https?://[^\s<>\[\]()]+", re.I)


def _escape_cms_stars(text: str) -> str:
    """Escape literal '*' in CMS/HTML prose without altering URLs or already-escaped '\\*'."""
    if "*" not in text:
        return text
    out: list[str] = []
    last = 0
    for m in _INLINE_HTTP_URL_RE.finditer(text):
        out.append(re.sub(r"(?<!\\)\*", r"\*", text[last:m.start()]))
        out.append(m.group(0))
        last = m.end()
    out.append(re.sub(r"(?<!\\)\*", r"\*", text[last:]))
    return "".join(out)


def _coalesce_bold(text: str) -> str:
    """Merge adjacent **...** runs separated only by horizontal spaces/tabs."""
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        line = re.sub(r"(?<!\\)\*\*([ \t]*)\*\*", r"\1", line)
        if len(re.findall(r"(?<!\\)\*\*", line)) > 2:
            lifted = re.sub(
                r"\[\*\*((?:\[[^\[\]\n]*\]|[^*\[\]\n])+)\*\*\]\((https?://[^)\s]+)\)",
                r"**[\1](\2)**",
                line,
            )
            if lifted != line:
                line = re.sub(r"(?<!\\)\*\*([ \t]*)\*\*", r"\1", lifted)
        line = re.sub(r"~~([ \t]*)~~", r"\1", line)
        out.append(line)
    return "".join(out)


def _wrap_inline_marker(text: str, marker: str) -> str:
    """Wrap each non-empty line in marker...marker ('_' or '~~'), skipping bare URLs."""
    if not text or not text.strip():
        return text
    esc_m = re.escape(marker)
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        m = re.match(r"^([ \t]*)(.*?)([ \t\r\n]*)$", line, re.S)
        lead, core, tail = m.groups()
        if not core.strip() or _BARE_HTTP_URL_RE.fullmatch(core.strip()):
            out.append(line)
            continue
        pieces: list[str] = []
        pos = 0
        for um in _INLINE_HTTP_URL_RE.finditer(core):
            if um.start() >= 2 and core[um.start() - 2:um.start()] == "](":
                continue
            seg = core[pos:um.start()]
            if seg.strip():
                sm = re.match(r"^([ \t]*)(.*?)([ \t]*)$", seg, re.S)
                pieces.append(f"{sm.group(1)}{marker}{sm.group(2)}{marker}{sm.group(3)}")
            else:
                pieces.append(seg)
            pieces.append(um.group(0))
            pos = um.end()
        rem = core[pos:]
        if rem.strip():
            sm = re.match(r"^([ \t]*)(.*?)([ \t]*)$", rem, re.S)
            pieces.append(f"{sm.group(1)}{marker}{sm.group(2)}{marker}{sm.group(3)}")
        else:
            pieces.append(rem)
        joined = re.sub(rf"{esc_m}([ \t]*){esc_m}", r"\1", "".join(pieces))
        out.append(f"{lead}{joined}{tail}")
    return "".join(out)


def _bold_text_run(text: str) -> str:
    """Wrap each non-empty line in **...**, keeping outer spaces/newlines and bare URLs clean."""
    if not text or not text.strip():
        return text
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        m = re.match(r"^([ \t]*)(.*?)([ \t\r\n]*)$", line, re.S)
        lead, core, tail = m.groups()
        core_clean = re.sub(r"(?<!\\)\*\*", "", core)
        if not core_clean.strip():
            out.append(line)
            continue
        if _BARE_HTTP_URL_RE.fullmatch(core_clean):
            out.append(f"{lead}{core_clean}{tail}")
            continue
        pieces: list[str] = []
        pos = 0
        for um in _INLINE_HTTP_URL_RE.finditer(core_clean):
            if um.start() >= 2 and core_clean[um.start() - 2:um.start()] == "](":
                continue
            seg = core_clean[pos:um.start()]
            if seg.strip():
                sm = re.match(r"^([ \t]*)(.*?)([ \t]*)$", seg, re.S)
                pieces.append(f"{sm.group(1)}**{sm.group(2)}**{sm.group(3)}")
            else:
                pieces.append(seg)
            pieces.append(um.group(0))
            pos = um.end()
        rem = core_clean[pos:]
        if rem.strip():
            sm = re.match(r"^([ \t]*)(.*?)([ \t]*)$", rem, re.S)
            pieces.append(f"{sm.group(1)}**{sm.group(2)}**{sm.group(3)}")
        else:
            pieces.append(rem)
        out.append(f"{lead}{_coalesce_bold(''.join(pieces))}{tail}")
    return "".join(out)


def news_link(label: str, url: str) -> str:
    """One Discord masked link, with its label and destination kept separate.

    Discord masked links do not unescape ``\\[`` / ``\\]`` inside ``[label](url)`` display
    titles (backslashes render literally), while balanced unescaped depth-1 ``[...]`` spans
    inside ``[label](url)`` render literal brackets cleanly across Discord and CommonMark.
    Excess/nested/unmatched brackets are emitted outside link spans as ``\\[`` / ``\\]``.
    """
    from urllib.parse import urlsplit

    label = html.unescape(label)
    url = html.unescape(str(url or "")).strip()
    try:
        parts = urlsplit(url)
        valid = (parts.scheme in ("http", "https") and bool(parts.hostname)
                 and not parts.username and not parts.password and not re.search(r"[\s<>\[\]]", url))
    except ValueError:
        valid = False
    if not valid:
        return label
    raw_url = url
    # Parentheses terminate a Markdown destination unless escaped/encoded.
    url = url.replace("(", "%28").replace(")", "%29")
    label_norm = _coalesce_bold(label)
    m_ws = re.match(r"^([ \t]*)(.*?)([ \t]*)$", label_norm, re.S)
    lead_ws, core_label, tail_ws = m_ws.groups()
    core_unbold = re.sub(r"(?:(?<!\\)\*\*|~~)", "", core_label).strip("_ \t")
    if core_unbold in (raw_url, url) or _BARE_HTTP_URL_RE.fullmatch(core_unbold):
        return f"{lead_ws}{url}{tail_ws}"  # bare URL avoids broken anti-phishing masked links
    if "\n" not in label:
        stripped = MARKDOWN_LINK_RE.sub("", label)
        if stripped != label and re.fullmatch(r"(?:\\\[|\\\]|\s)*", stripped):
            urls_present = [m.group(2) for m in MARKDOWN_LINK_RE.finditer(label)]
            if urls_present and all(u == url for u in urls_present):
                return label
        if re.fullmatch(rf"(?:\\\[|\\\])+ {re.escape(url)}", label):
            return label
    clean = label.replace(r"\[", "[").replace(r"\]", "]")
    if "[" not in clean and "]" not in clean:
        return f"[{clean}]({url})"

    keep_in_link = [True] * len(clean)
    inner_open = [False] * len(clean)
    inner_close = [False] * len(clean)
    stack: list[tuple[int, bool]] = []
    for idx, ch in enumerate(clean):
        if ch == "\n":
            for open_idx, _ in stack:
                keep_in_link[open_idx] = False
            stack.clear()
        elif ch == "[":
            stack.append((idx, False))
        elif ch == "]":
            if not stack:
                keep_in_link[idx] = False
            else:
                open_idx, has_child = stack.pop()
                if has_child:
                    keep_in_link[open_idx] = False
                    keep_in_link[idx] = False
                else:
                    inner_open[open_idx] = True
                    inner_close[idx] = True
                if stack:
                    parent_idx, _ = stack[-1]
                    stack[-1] = (parent_idx, True)
    for open_idx, _ in stack:
        keep_in_link[open_idx] = False

    out: list[str] = []
    seg: list[str] = []
    has_link = False
    saw_pair_without_nonspace = False
    for idx, ch in enumerate(clean):
        if not keep_in_link[idx]:
            if seg:
                out.append(f"[{''.join(seg)}]({url})")
                seg.clear()
                has_link = True
            out.append(r"\[" if ch == "[" else r"\]")
            saw_pair_without_nonspace = False
            continue
        if inner_open[idx] and saw_pair_without_nonspace and seg:
            out.append(f"[{''.join(seg)}]({url})")
            seg.clear()
            has_link = True
            saw_pair_without_nonspace = False
        seg.append(ch)
        if inner_close[idx]:
            saw_pair_without_nonspace = True
        elif not ch.isspace() and not inner_open[idx]:
            saw_pair_without_nonspace = False
    if seg:
        out.append(f"[{''.join(seg)}]({url})")
        has_link = True
    if not has_link:
        return f"{''.join(out)} {url}" if out else url
    return "".join(out)


class _NewsTable(HTMLParser):
    """Rectangular CMS tables -> mobile-readable rows, never Markdown pipes.

    Only explicit th/thead or fully bold first rows become labels. Headerless
    rows stay ordered cell lists; unknown spans/nesting/media fail closed rather
    than silently losing associations or content. Duplicate labels/values stay.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None
        self.cell_tag = None
        self.in_head = False
        self.stack = []

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in {"br", "col", "img", "source", "hr"}:
            self.handle_endtag(tag)

    def handle_starttag(self, tag, attrs):
        parents = {
            "table": {None}, "thead": {"table"}, "tbody": {"table"}, "tfoot": {"table"},
            "tr": {"table", "thead", "tbody", "tfoot"}, "td": {"tr"}, "th": {"tr"},
            "colgroup": {"table"}, "col": {"table", "colgroup"},
        }
        parent = self.stack[-1] if self.stack else None
        if tag in parents:
            if parent not in parents[tag]:
                raise ValueError("invalid table structure")
        elif self.cell is None or tag not in {
                "p", "div", "span", "b", "strong", "i", "em", "s", "strike", "del", "a", "br"}:
            raise ValueError("unsupported table content")
        if tag not in {"br", "col"}:
            self.stack.append(tag)
        if tag == "thead":
            self.in_head = True
        if tag == "tr":
            if self.row is not None or len(self.rows) >= 1024:
                raise ValueError("invalid or excessive table rows")
            self.row = []
        elif tag in ("td", "th"):
            if self.row is None or self.cell is not None or len(self.row) >= 32:
                raise ValueError("invalid table cell")
            if any(value != "1" for key, value in attrs if key in ("colspan", "rowspan")):
                raise ValueError("merged table cells require review")
            self.cell, self.cell_tag = [], tag
        elif self.cell is not None:
            self.cell.append(self.get_starttag_text())
        elif tag not in ("table", "tbody", "tfoot", "thead", "colgroup", "col"):
            raise ValueError("unknown table structure")

    def handle_data(self, value):
        if self.cell is not None:
            self.cell.append(html.escape(value))
        elif value.strip():
            raise ValueError("unassociated table text")

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            raise ValueError("unbalanced table markup")
        if tag in ("td", "th"):
            if self.cell is None or self.cell_tag != tag:
                raise ValueError("unmatched table cell")
            blocks = news_blocks("".join(self.cell))
            if any(block["kind"] != "text" for block in blocks):
                raise ValueError("table media requires review")
            value = " ".join(block["text"] for block in blocks).strip()
            self.row.append((value, tag == "th" or self.in_head))
            self.cell = self.cell_tag = None
        elif tag == "tr":
            if self.row is None or self.cell is not None:
                raise ValueError("unclosed table cell")
            self.rows.append(self.row)
            self.row = None
        elif self.cell is not None:
            self.cell.append(f"</{tag}>")
        elif tag == "thead":
            self.in_head = False

    def render(self):
        if self.stack or self.row is not None or self.cell is not None or not self.rows or not self.rows[0]:
            raise ValueError("incomplete table")
        width = len(self.rows[0])
        if any(len(row) != width for row in self.rows):
            raise ValueError("ragged table requires review")
        first = [value for value, _ in self.rows[0]]
        # Silver's known penalty schema is also unambiguous if the CMS uses
        # plain td cells rather than semantic th or bold HTML for its header.
        penalty_header = first in (["UID", "Ban Reasons", "Ban Duration"],
                                   ["UID", "Ban Reasons", "Ban Duration"] * 2)
        labelled = all(first) and (all(header for _, header in self.rows[0]) or penalty_header or
                                  all(re.fullmatch(r"\*\*.+\*\*", value, re.S) for value in first))
        labels = [value[2:-2] if value.startswith("**") and value.endswith("**") else value for value in first]
        rows = self.rows[1:] if labelled else self.rows
        # CMS pages may lay identical field groups side by side. Stack those
        # groups vertically on mobile, in row-major order; never deduplicate.
        group_width = width
        if labelled:
            group_width = next((n for n in range(1, width) if width % n == 0
                                and labels == labels[:n] * (width // n)), width)
        rendered = []
        for row in rows:
            for start in range(0, width, group_width):
                group = row[start:start + group_width]
                if not any(value for value, _ in group):
                    continue
                cells = []
                for label, (value, _) in zip(labels[start:start + group_width], group, strict=True):
                    if labelled:
                        prefix = f"{label}:" if any(c in label for c in "*_[]~") else f"**{label}:**"
                        cells.append(f"{prefix} {value or '—'}")
                    else:
                        cells.append(value or "—")
                rendered.append("- " + " · ".join(cells))
        # A header-only table still has meaningful publisher text.
        if not rendered:
            rendered = [" · ".join(first)]
        return [{"kind": "text", "text": "\n\n".join(rendered)}]


class _NewsHTML(HTMLParser):
    def __init__(self, *, escape_literal_tildes=False, join_table_cells=False, readable_tables=False):
        super().__init__(convert_charrefs=True)
        self.escape_literal_tildes = escape_literal_tildes
        self.join_table_cells = join_table_cells
        self.readable_tables = readable_tables
        self.table_html = None
        self.row_cells = None
        self.cell_start = None
        self.blocks = []
        self.parts = []
        self.skip = 0
        self.anchor = None
        self.bold_depth = 0
        self.bold_open = False
        self.italic_depth = 0
        self.italic_open = False
        self.strike_depth = 0
        self.strike_open = False
        self.list_prefix_pending = False
        self.list_stack = []

    def _lift_trailing_ws(self) -> str:
        trailing = ""
        if self.parts:
            last = self.parts[-1]
            trailing = last[len(last.rstrip(" \t")):]
            self.parts[-1] = last.rstrip(" \t")
        return trailing

    def close_inline(self):
        if self.italic_open:
            self.parts.append("_" + self._lift_trailing_ws())
            self.italic_open = False
        if self.strike_open:
            self.parts.append("~~" + self._lift_trailing_ws())
            self.strike_open = False
        self.close_bold()

    def close_bold(self):
        if self.bold_open:
            self.parts.append("**" + self._lift_trailing_ws())
            self.bold_open = False

    def flush(self):
        self.close_inline()
        value = clean_text("".join(self.parts), preserve_list_indent=True)
        # Adjacent HTML spans carrying the same emphasis form one run.
        value = _coalesce_bold(value)
        self.parts = []
        if value:
            self.blocks.append({"kind": "text", "text": value})

    def handle_startendtag(self, tag, attrs):
        if self.table_html is not None:
            self.table_html.append(self.get_starttag_text())
        else:
            super().handle_startendtag(tag, attrs)

    def handle_starttag(self, tag, attrs):
        if self.table_html is not None:
            if tag == "table":
                raise ValueError("nested article table")
            self.table_html.append(self.get_starttag_text())
            return
        a = dict(attrs)
        if tag in ("script", "style"):
            self.skip += 1
        if self.skip:
            return
        if self.readable_tables and tag == "table":
            self.flush()
            self.table_html = [self.get_starttag_text()]
            return
        if self.join_table_cells and tag == "tr":
            if self.row_cells is not None:
                raise ValueError("nested table row")
            self.row_cells = 0
        elif self.join_table_cells and tag in ("td", "th") and self.row_cells is not None:
            if self.cell_start is not None:
                raise ValueError("nested table cell")
            self.close_inline()
            self.cell_start = len(self.parts)
        if self.cell_start is not None and tag in ("img", "video", "source", "iframe"):
            raise ValueError("media within table cell requires review")
        if tag == "hr":
            self.close_inline()
            self.parts.append("\n──────────\n")
            return
        if tag in _HTMLText.BLOCK and not self.list_prefix_pending:
            self.close_inline()
            self.parts.append("\n")
        if tag in ("b", "strong", "h1", "h2", "h3", "h4", "h5", "h6"):
            self.close_inline()
            self.bold_depth += 1
        elif tag in ("i", "em"):
            self.close_inline()
            self.italic_depth += 1
        elif tag in ("s", "strike", "del"):
            self.close_inline()
            self.strike_depth += 1
        elif tag in ("ol", "ul"):
            if tag == "ol" and ("reversed" in a or a.get("type", "1") != "1"):
                raise ValueError("non-decimal or reversed article list requires review")
            # Keep ordered/unordered identity and nested counters. CMS start /
            # item value attributes are real publisher numbering, not prose.
            start = str(a.get("start") or "1")
            self.list_stack.append([tag, int(start) if re.fullmatch(r"-?\d{1,9}", start) else 1])
        elif tag == "li":
            self.close_inline()
            marker = "- "
            if self.list_stack and self.list_stack[-1][0] == "ol":
                value = str(a.get("value") or "")
                if re.fullmatch(r"-?\d{1,9}", value):
                    self.list_stack[-1][1] = int(value)
                marker = f"{self.list_stack[-1][1]}. "
                self.list_stack[-1][1] += 1
            self.parts.append("  " * max(0, len(self.list_stack) - 1) + marker)
            self.list_prefix_pending = True
        if tag == "a":
            self.anchor = (a.get("href"), len(self.parts), self.bold_open)
        if tag in ("img", "video", "source", "iframe"):
            url = _http_media_url(a.get("src") or a.get("data-src"))
            if url:
                self.flush()
                self.blocks.append({"kind": "image" if tag == "img" else "link" if tag == "iframe" else "video",
                                    "url": url})

    def handle_endtag(self, tag):
        if self.table_html is not None:
            self.table_html.append(f"</{tag}>")
            if tag == "table":
                table = _NewsTable()
                table.feed("".join(self.table_html))
                table.close()
                # Text blocks are concatenated verbatim by the shared card renderer.
                # flush() trims the surrounding prose, so a separate table block
                # must carry BOTH paragraph boundaries itself. Do not globally
                # separate text fragments: Quill/inline runs rely on concatenation.
                rendered = table.render()
                rendered[0]["text"] = "\n\n" + rendered[0]["text"] + "\n\n"
                self.blocks.extend(rendered)
                self.table_html = None
            return
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif not self.skip:
            if self.join_table_cells and tag in ("td", "th") and self.cell_start is not None:
                self.close_inline()
                value = "".join(self.parts[self.cell_start:]).strip()
                self.parts[self.cell_start:] = []
                self.cell_start = None
                if value:
                    if self.row_cells:
                        self.parts.append(", ")
                    self.parts.append(value)
                    self.row_cells += 1
                return
            if self.join_table_cells and tag == "tr":
                if self.cell_start is not None:
                    raise ValueError("unclosed table cell")
                self.row_cells = None
            if tag in ("i", "em"):
                self.italic_depth = max(0, self.italic_depth - 1)
                if not self.italic_depth:
                    self.close_inline()
            elif tag in ("s", "strike", "del"):
                self.strike_depth = max(0, self.strike_depth - 1)
                if not self.strike_depth:
                    self.close_inline()
            if tag in ("b", "strong", "h1", "h2", "h3", "h4", "h5", "h6"):
                self.bold_depth = max(0, self.bold_depth - 1)
                if not self.bold_depth:
                    self.close_inline()
            if tag == "a" and self.anchor:
                url, start, was_bold_open = self.anchor
                self.close_inline()
                label = "".join(self.parts[start:])
                rendered = news_link(label, url)
                self.parts[start:] = []
                self.bold_open = was_bold_open
                if _BARE_HTTP_URL_RE.fullmatch(rendered.strip()):
                    self.close_bold()
                    self.parts.append(rendered)
                elif self.bold_depth or was_bold_open:
                    m_lead = re.match(r"^([ \t]*)(.*)$", rendered, re.S)
                    lead_ws, rest = m_lead.groups()
                    if lead_ws:
                        self.parts.append(lead_ws)
                    if not self.bold_open and rest.strip():
                        self.parts.append("**")
                        self.bold_open = True
                    self.parts.append(re.sub(r"(?<!\\)\*\*", "", rest))
                else:
                    self.parts.append(rendered)
                    self.bold_open = False
                self.anchor = None
            if tag == "li":
                self.list_prefix_pending = False
            if tag in ("ol", "ul") and self.list_stack:
                self.list_stack.pop()
            if tag in _HTMLText.BLOCK:
                self.close_inline()
                self.parts.append("\n")

    def handle_data(self, value):
        if self.table_html is not None:
            self.table_html.append(html.escape(value))
            return
        if not self.skip:
            if self.list_prefix_pending:
                if not value.strip():
                    return
                self.list_prefix_pending = False
            value = _escape_cms_stars(value)
            if self.escape_literal_tildes:
                # Literal CMS prose is not Discord strikethrough. Leave URLs alone.
                pieces, last = [], 0
                for match in _INLINE_HTTP_URL_RE.finditer(value):
                    pieces.append(re.sub(r"(?<!\\)~", r"\~", value[last:match.start()]))
                    pieces.append(match.group(0))
                    last = match.end()
                pieces.append(re.sub(r"(?<!\\)~", r"\~", value[last:]))
                value = "".join(pieces)
            need_open = (
                (self.bold_depth and not self.bold_open)
                or (self.strike_depth and not self.strike_open)
                or (self.italic_depth and not self.italic_open)
            )
            if need_open and value.strip():
                m_ws = re.match(r"^([ \t\r\n]+)(.*)$", value, re.S)
                if m_ws:
                    self.parts.append(m_ws.group(1))
                    value = m_ws.group(2)
                if self.bold_depth and not self.bold_open:
                    self.parts.append("**")
                    self.bold_open = True
                if self.strike_depth and not self.strike_open:
                    self.parts.append("~~")
                    self.strike_open = True
                if self.italic_depth and not self.italic_open:
                    self.parts.append("_")
                    self.italic_open = True
            self.parts.append(value)


def news_blocks(content: str, structured: str = "", videos: dict[str, str] | None = None, *,
                escape_literal_tildes: bool = False, join_table_cells: bool = False,
                readable_tables: bool = False) -> list[dict]:
    """Full HTML/Quill article in source order, including linked external players.

    Prefer Quill when provided: it retains media that HoYoLAB's plain content can omit.
    Unknown structured embeds are not silently represented as a complete article.
    """
    if structured:
        ops = json.loads(structured)
        if isinstance(ops, dict):
            ops = ops.get("ops")
        if not isinstance(ops, list):
            raise ValueError("unrecognised article structure")
        blocks: list[dict] = []
        last_was_str = False
        ordered_counts: dict[int, int] = {}
        for op in ops:
            if not isinstance(op, dict) or "insert" not in op:
                continue
            value = op["insert"]
            if isinstance(value, str):
                attributes = op.get("attributes") or {}
                if value == "\n" and (attributes.get("header") or attributes.get("list")) and blocks and blocks[-1]["kind"] == "text":
                    previous = blocks[-1]["text"]
                    prefix, delimiter, line = previous.rpartition("\n")
                    if attributes.get("header") and line.strip():
                        line = _bold_text_run(line)
                    elif attributes.get("list") and line.strip():
                        raw_indent = attributes.get("indent", 0)
                        indent = raw_indent if type(raw_indent) is int and 0 <= raw_indent <= 8 else 0
                        ordered_counts = {k: v for k, v in ordered_counts.items() if k <= indent}
                        if attributes["list"] == "ordered":
                            ordered_counts[indent] = ordered_counts.get(indent, 0) + 1
                            marker = f"{ordered_counts[indent]}. "
                        else:
                            ordered_counts.pop(indent, None)
                            marker = "- "
                        if not re.match(r"(?:[-•●] |\d+[.)] )", line.lstrip()):
                            line = "  " * indent + marker + line.lstrip()
                    blocks[-1]["text"] = prefix + delimiter + line
                else:
                    if "\n" in value:
                        ordered_counts.clear()
                    link = attributes.get("link")
                    is_bold = bool(attributes.get("bold") and value.strip())
                    is_italic = bool(attributes.get("italic") and value.strip())
                    is_strike = bool(attributes.get("strike") and value.strip())
                    value = _escape_cms_stars(value)
                    if is_italic:
                        value = _wrap_inline_marker(value, "_")
                    if is_strike:
                        value = _wrap_inline_marker(value, "~~")
                    if link:
                        # Never let the following newline/heading become part of the link.
                        parts_out = []
                        for line in value.splitlines(keepends=True):
                            core = line.rstrip("\r\n")
                            nl = line[len(core):]
                            if core:
                                linked = news_link(_bold_text_run(core) if is_bold else core, str(link))
                                parts_out.append(linked + nl)
                            else:
                                parts_out.append(line)
                        value = "".join(parts_out)
                    elif is_bold:
                        value = _bold_text_run(value)
                if last_was_str and blocks and blocks[-1]["kind"] == "text":
                    blocks[-1]["text"] += value
                else:
                    blocks.append({"kind": "text", "text": value})
                last_was_str = True
            elif isinstance(value, dict):
                ordered_counts.clear()
                last_was_str = False
                if "divider" in value:
                    blocks.append({"kind": "text", "text": "\n──────────\n"})
                    continue
                if isinstance(value.get("link_card"), dict):
                    lc = value["link_card"]
                    lc_url = _http_media_url(lc.get("origin_url") or lc.get("landing_url") or lc.get("url"))
                    if not lc_url:
                        blocks.append({"kind": "text", "text": "\n[Embedded media unavailable — open the original article.]\n"})
                        continue
                    lc_label = clean_text(str(lc.get("title") or value.get("backup_text") or "")).replace("\n", " ").strip()
                    blocks.append({"kind": "text", "text": f"\n{news_link(lc_label or lc_url, lc_url)}\n"})
                    continue
                kind = next((k for k in ("image", "video", "vod") if k in value), None)
                if not kind:
                    blocks.append({"kind": "text", "text": "\n[Unsupported embedded content — open the original article.]\n"})
                    continue
                url = value[kind]
                if isinstance(url, dict):
                    url = (url.get("url") or url.get("src")
                           or (videos or {}).get(str(url.get("id") or url.get("video_id") or url.get("vod_id") or "")))
                elif kind == "vod":
                    url = (videos or {}).get(str(url))
                if not isinstance(url, str) or not _http_media_url(url):
                    blocks.append({"kind": "text", "text": "\n[Embedded media unavailable — open the original article.]\n"})
                    continue
                blocks.append({"kind": "video" if kind == "vod" else kind, "url": _http_media_url(url)})
        for block in blocks:
            if block["kind"] == "text":
                block["text"] = _coalesce_bold(block["text"])
        return blocks
    if re.fullmatch(r"[a-z]{2}-[a-z]{2}", (content or "").strip()):
        raise ValueError("article body unavailable")
    parser = _NewsHTML(escape_literal_tildes=escape_literal_tildes, join_table_cells=join_table_cells,
                       readable_tables=readable_tables)
    parser.feed(content or "")
    parser.close()
    if parser.table_html is not None:
        raise ValueError("unclosed article table")
    parser.flush()
    return parser.blocks


def has_mixed_article_list(blocks: list[dict]) -> bool:
    """Whether old marker normalization can turn publisher numbers into bullets."""
    pending = ""
    for block in [*blocks, {"kind": "end"}]:
        if block.get("kind") == "text":
            pending += block.get("text", "")
        else:
            if re.search(r"(?m)^[^\n]*[•●][^\n]*\n(?:[ \t]*\n)*[ \t]*\d+[.)][ \t]+", pending):
                return True
            pending = ""
    return False
