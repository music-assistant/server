"""Helpers for Audiobookshelf provider."""

import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from mashumaro.mixins.dict import DataClassDictMixin

if TYPE_CHECKING:
    from aioaudiobookshelf.schema.media_progress import MediaProgress
    from aioaudiobookshelf.schema.series_books import SeriesBooksMinified


@dataclass(kw_only=True)
class NarratorHelper(DataClassDictMixin):
    """Store narrator's name and id."""

    id_: str
    name: str

    def __hash__(self) -> int:
        """Hash."""
        return hash(self.id_)


@dataclass(kw_only=True)
class SeriesHelper(DataClassDictMixin):
    """Store series' name and id."""

    id_: str
    name: str


@dataclass(kw_only=True)
class LibraryHelper(DataClassDictMixin):
    """Lib name + media items' uuids."""

    name: str
    item_ids: set[str] = field(default_factory=set)
    # ABS series id -> the series above it, as of the last sync
    series_ancestors: dict[str, list[SeriesHelper]] = field(default_factory=dict)


@dataclass(kw_only=True)
class LibrariesHelper(DataClassDictMixin):
    """
    Helper class to store ABSLibrary name, id and the uuids of its media items.

    Dictionary is lib_id:LibraryHelper or lib_id:set[playlist_ids/narrator_ids/author_ids].
    """

    audiobooks: dict[str, LibraryHelper] = field(default_factory=dict)
    podcasts: dict[str, LibraryHelper] = field(default_factory=dict)
    playlists_audiobooks: dict[str, set[str]] = field(default_factory=dict)
    playlists_podcasts: dict[str, set[str]] = field(default_factory=dict)
    authors: dict[str, set[str]] = field(default_factory=dict)
    narrators: dict[str, set[str]] = field(default_factory=dict)


def get_series_ancestors(series: Sequence[SeriesBooksMinified]) -> dict[str, list[SeriesHelper]]:
    """
    Return the series above each series by its id, outermost first.

    ABS knows no nested series, so the parent of a series is the smallest one that has all its
    audiobooks and more. The list of an outermost series is empty, and a series without any
    nesting is left out.

    :param series: All series of a library.
    """
    # ebook only books are not synced
    book_ids = {x.id_: {book.id_ for book in x.books if book.media.num_tracks} for x in series}
    names = {x.id_: x.name for x in series}
    series_by_book: defaultdict[str, set[str]] = defaultdict(set)
    for series_id, books in book_ids.items():
        for book_id in books:
            series_by_book[book_id].add(series_id)

    parents: dict[str, str] = {}
    for series_id, books in book_ids.items():
        if not books:
            continue
        candidates = set.intersection(*(series_by_book[x] for x in books))
        larger = [x for x in candidates if len(book_ids[x]) > len(books)]
        if larger:
            parents[series_id] = min(larger, key=lambda x: (len(book_ids[x]), names[x], x))

    ancestors: dict[str, list[SeriesHelper]] = {}
    for series_id in {*parents, *parents.values()}:
        ancestors[series_id] = []
        parent = parents.get(series_id)
        while parent is not None:
            ancestors[series_id].insert(0, SeriesHelper(id_=parent, name=names[parent]))
            parent = parents.get(parent)
    return ancestors


@dataclass(kw_only=True)
class SessionHelper:
    """Helper class to store some session information."""

    abs_session_id: str
    device_slot: int
    last_sync_time: float


@dataclass(kw_only=True)
class _ProgressHelper:
    id_: str  # audiobook or podcast id
    episode_id: str | None = None
    last_update_ms: int  # last update in ms epoch (same as last_update in abs)


class ProgressGuard:
    """
    Class used to avoid ping pong between abs and mass.

    We continuously update the progress from mass to abs with the provider's on_played function.
    We also register callbacks for progress reports from abs to mass. This is not only triggered
    on external updates, but also on our own update. To avoid messages going back and forth, this
    class is used.
    """

    def __init__(self) -> None:
        """Init."""
        self._progresses: list[_ProgressHelper] = []
        self._max_progresses = 100
        # 8s have to have passed before we accept an external progress update
        # abs updates every 10 s
        self._min_time_between_updates_ms = 8000

    def remove_progress(self, item_id: str, episode_id: str | None = None) -> None:
        """Remove a helper progress."""
        progress = self._get_progress(item_id=item_id, episode_id=episode_id)
        if progress is not None:
            self._progresses.remove(progress)

    def add_progress(self, item_id: str, episode_id: str | None = None) -> None:
        """Store a timestamp for the last update of an audiobook or podcast episode, mass ids."""
        if len(self._progresses) > self._max_progresses:
            self._remove_oldest()
        self.remove_progress(item_id=item_id, episode_id=episode_id)
        progress = _ProgressHelper(
            id_=item_id, episode_id=episode_id, last_update_ms=int(time.time() * 1000)
        )
        self._progresses.append(progress)

    def guard_ok_abs(self, abs_progress: MediaProgress) -> bool:
        """
        Check, if we may update against an abs media progress.

        The abs media progress has a property last_update_ms, which also reflects non
        mass external updates. Here, we compare this property against a potential
        stored one.
        """
        # abs sends no library item id for a progress it could not map to an item
        if abs_progress.library_item_id is None:
            return False
        return self.guard_ok_mass(abs_progress.library_item_id, abs_progress.episode_id)

    def guard_ok_mass(self, item_id: str, episode_id: str | None = None) -> bool:
        """
        Check, if we may update against a mass internal item.

        Here, we use the current time and compare it against the stored time.
        """
        stored_progress = self._get_progress(item_id=item_id, episode_id=episode_id)
        if stored_progress is None:
            return True
        return (
            int(time.time() * 1000) - stored_progress.last_update_ms
            >= self._min_time_between_updates_ms
        )

    def _get_progress(self, item_id: str, episode_id: str | None = None) -> _ProgressHelper | None:
        """Get a helper progress."""
        for x in self._progresses:
            if x.id_ == item_id and x.episode_id == episode_id:
                return x
        return None

    def _remove_oldest(self) -> None:
        """Remove oldest helper progress."""
        progresses = sorted(self._progresses, key=lambda x: x.last_update_ms)
        if len(progresses) > 0:
            self._progresses.remove(progresses[0])
