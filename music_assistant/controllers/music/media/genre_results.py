"""Result models of the genre management API commands."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from mashumaro import DataClassDictMixin


class TagStatus(StrEnum):
    """What a raw genre tag resolves to."""

    MAPPED = "mapped"
    EXCLUDED = "excluded"
    UNRESOLVED = "unresolved"


class TagVia(StrEnum):
    """How a raw genre tag resolves to a genre."""

    NAME = "name"
    ALIAS = "alias"


@dataclass
class MediaTypeCounts(DataClassDictMixin):
    """Item counts per media type."""

    track: int = 0
    album: int = 0
    artist: int = 0


@dataclass
class GenreSource(DataClassDictMixin):
    """Why a media item is mapped to one genre."""

    genre_id: int
    tags: list[str]
    is_manual: bool
    is_derived: bool


@dataclass
class GenreRef(DataClassDictMixin):
    """Reference to a genre."""

    genre_id: int
    name: str
    translation_key: str | None


@dataclass
class TagGenre(DataClassDictMixin):
    """A genre a tag resolves to, and how."""

    genre_id: int
    name: str
    translation_key: str | None
    via: TagVia


@dataclass
class TagEntry(DataClassDictMixin):
    """One distinct raw genre tag of the library."""

    tag: str
    count: int
    counts: MediaTypeCounts
    genres: list[TagGenre]
    status: TagStatus
    # items carrying the tag that are excluded from the requested genre, not part of the counts
    excluded: MediaTypeCounts = field(default_factory=MediaTypeCounts)


@dataclass
class TagPage(DataClassDictMixin):
    """A page of raw genre tags."""

    items: list[TagEntry]
    total: int
    unused_aliases: list[str] = field(default_factory=list)
    # items in the requested genre through propagation from their tracks, not through a tag
    inherited: MediaTypeCounts = field(default_factory=MediaTypeCounts)


@dataclass
class AliasRemovalPreview(DataClassDictMixin):
    """The effect of removing an alias from a genre."""

    leaving: MediaTypeCounts
    staying: MediaTypeCounts
    resolves_to_after: list[GenreRef] = field(default_factory=list)
    # no genre is left for the tag, so the next scan creates one named after it
    becomes_own_genre: bool = False
