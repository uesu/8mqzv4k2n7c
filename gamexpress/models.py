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
