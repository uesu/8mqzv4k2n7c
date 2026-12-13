"""Normalized items shared by every source."""

from __future__ import annotations

from dataclasses import dataclass, field


class SourceUnavailable(ValueError):
    """A read-only article/media fetch cannot safely supply content yet; no POST."""


class RetryableWarning(str):
    """Audited source unavailability or bounded deferral, safe for a later tick.

    Mark only paths that cannot hide an uncertain delivery or state write. Other
    warnings retain the shared monitor hold. A str subclass preserves existing
    warning consumers and Actions annotations without matching warning prose.
    """


@dataclass
class Item:
    """One official post (HoYoLAB article, tweet, Kuro news article)."""
    source: str                      # hoyolab | x | kuro
    game: str
    id: str
    url: str
    title: str
    text: str
    published_ts: int
    images: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    official: bool = True
    # Only the news feature uses ordered content blocks; existing source consumers stay unchanged.
    article_blocks: list[dict] = field(default_factory=list)
    author: str = ""
    modified_ts: int = 0
    # Day-only official listings may supply a year-resolution and coarse day-order hint.
    # This is not a publication instant or milestone, nor proof of same-day ordering.
    reference_ts: int = 0

    @property
    def full(self) -> str:
        return f"{self.title}\n{self.text}" if self.title and self.title not in self.text else self.text

    @property
    def source_label(self) -> str:
        return {
            "hoyolab": "HoYoLAB",
            "x": "X Post",
            "kuro": "Official News",
            "nte": "Official News",
            "endfield": "Official News",
            "silverpalace": "Official News",
            "reddit": "Reddit",
        }.get(self.source, "Source")


@dataclass
class BetaSectionEntry:
    """One rendered skill / ability block inside a beta character kit.

    `category` is the kit heading it belongs to (Core Skills, Basic Attack, ...).
    `tag` is the change marker: **[NEW]** / **[CHANGED]** / **[BUFF]** / **[NERF]** /
    **[ADJUSTMENT]** / **[REWORK]** / **[TEXT FIX]**. `meta` carries the short
    descriptor line (e.g. "Single Target" / "Support"). `lines` are the description
    lines, already normalized for Discord markdown.
    """

    title: str = ""
    category: str = ""
    tag: str = "[NEW]"
    meta: str = ""
    lines: list[str] = field(default_factory=list)
    # Structured numbers behind the block (skill multipliers, costs, durations…). They are
    # kept beside the prose so two revisions can be compared value by value instead of
    # word by word — that is what produces `~~**200%**~~ -> **250%**` on a card.
    params: list[dict] = field(default_factory=list)
    # Named mechanics the block references, with the game's own definition text.
    defs: list[tuple[str, str]] = field(default_factory=list)
    # Label for the `params` row ("Lv. 12" for ZZZ skills, "Lv. 10" for GI/WW talents).
    values_label: str = ""


@dataclass
class BetaCharacter:
    """A character (agent / resonator / unit) whose beta kit is being published."""

    id: str = ""
    name: str = ""
    rarity: int = 5
    element: str = ""
    role: str = ""
    subtext: str = ""
    overview: str = ""
    faction: str = ""
    attack_type: str = ""
    stats_header: str = "Base Stats"
    stats_lines: list[str] = field(default_factory=list)
    sections: list[BetaSectionEntry] = field(default_factory=list)
    total_stat_bonuses: str = ""
    mechanic_defs: list[tuple[str, str]] = field(default_factory=list)
    image_url: str = ""
    eidolon_images: list[str] = field(default_factory=list)
    is_new: bool = True
    diff_url: str = ""
    page_url: str = ""


@dataclass
class BetaEquipment:
    """A weapon / W-Engine / light cone / disc drive / relic / echo set entry."""

    id: str = ""
    name: str = ""
    category_label: str = "Equipment"
    rarity: int | None = None
    sub_type: str = ""
    weapon_class: str = ""
    set_kind: str = ""
    set_parts: str = ""
    tag: str = "[NEW]"
    stats_line: str = ""
    effect_title: str = ""
    lines: list[str] = field(default_factory=list)
    glossary: list[tuple[str, str]] = field(default_factory=list)
    image_url: str = ""
    image_urls: list[str] = field(default_factory=list)
    diff_url: str = ""
    page_url: str = ""
    overview: str = ""


@dataclass
class BetaPatch:
    """One deliverable beta revision for one game."""

    game_key: str = ""
    beta_version: str = ""
    rev_label: str = ""
    rev_id: str = ""
    # Header range for a revision diff: `Rev. 3.8.1 → 3.8.3`, or `Rev. 19834130 → 19851435` when
    # only the build moved. Empty for a whole-kit card, which the header labels from the changelog.
    diff_range: str = ""
    characters: list[BetaCharacter] = field(default_factory=list)
    equipment: list[BetaEquipment] = field(default_factory=list)
    source_url: str = ""
    # Exact nanoka data build used to create this card.  It lets a scheduled run walk beta
    # revisions in order instead of silently jumping from v1 straight to the current build.
    source_version: str = ""
    source_revision: str = ""
    # Current full-kit snapshots to retain only after a successful delivery.  A later
    # revision compares against these to make honest inline diffs without re-fetching old data.
    snapshots: dict[str, dict] = field(default_factory=dict)
    # True only for an upstream revision that explicitly says it has no tracked changes.
    # It advances the observed build without creating an empty Discord card.
    no_changes: bool = False
    # Bounded batches can resume one source revision without duplicating an earlier page.
    item_keys: list[str] = field(default_factory=list)
    more: bool = False
    batch_id: str = ""
    # Set when the changelog could not be read and the card was built from the data listings
    # instead — narrower coverage, stated in the run summary rather than hidden.
    coverage_note: str = ""
    # Per-item probe result for a blocked-changelog revision (saved on the record, reused on resume).
    probe: dict = field(default_factory=dict)
    # Tracked items the changelog listed for this revision. When it exceeds what the card
    # delivered, the run summary says so instead of a gap passing unseen (no log access needed).
    listed: int = 0
    # Caveat printed under the card header when the revision's data may mix two builds (upstream
    # pushed next-version material into a hotfix). Empty for an ordinary revision.
    build_note: str = ""


@dataclass
class CodeHit:
    """One code as reported by one source."""
    code: str
    source: str                      # hoyolab | seria | humbao | ogc | ennead | fandom | wiki.gg | codehub | wuthering.gg | x
    rewards: str | list | None = None
    verified: bool = False           # redeem-validated (seria OK / humbao) or the official module
    url: str = ""
    expired: bool = False            # the source explicitly lists this code as EXPIRED / invalid
    expires_at: int | None = None    # explicit "valid until" time given by the source (unix seconds)
    origin: str = ""                 # known upstream family for copied or explicitly attributed evidence
    expiry_unconfirmed: bool = False # source's expired label may mean disappearance, not confirmed expiry
    expires_on: str = ""            # source's day-only end (YYYY-MM-DD); never render as an exact expiry clock
