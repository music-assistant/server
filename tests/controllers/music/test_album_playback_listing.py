"""
Tests for the listing an album is played from.

Each source of an album lists its tracks under an item id of its own. The playback listing keeps,
per provider instance, the id it lists each track under, on the evidence the album page trusts:
the provider id, then the ISRC, then the position or a unique title. Assembling it also links a
library track to a streaming service's track that the strict track match finds.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.enums import ExternalID, SortDirection, SortField
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import ProviderMapping, Track

from music_assistant.controllers.music.media.album_tracks import (
    album_listing,
    mapped_album_listing,
    select_album_tracks,
    version_listing,
)

from .helpers import create_album, create_track

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant_models.media_items import Album

    from music_assistant.mass import MusicAssistant

FILESYSTEM = "filesystem_local--a"
QOBUZ = "qobuz--a"
SPOTIFY = "spotify--a"
TIDAL = "tidal--a"
FILES = "filesystem_1"


def _isrc(number: int) -> str:
    """Return a valid ISRC, distinct per number."""
    return f"GBAYC21{number:05d}"


def _mapping(instance: str, item_id: str) -> ProviderMapping:
    """Build a mapping of a track on the given provider instance."""
    return ProviderMapping(
        item_id=item_id,
        provider_domain=instance.split("--", maxsplit=1)[0],
        provider_instance=instance,
    )


def _row(
    row_id: str,
    position: int,
    *mappings: ProviderMapping,
    isrc: str | None = None,
    name: str | None = None,
) -> Track:
    """Build a library row of the album at the given position."""
    return Track(
        item_id=row_id,
        provider="library",
        name=name or f"Song {position}",
        external_ids={(ExternalID.ISRC, isrc)} if isrc else set(),
        provider_mappings=set(mappings),
        disc_number=1,
        track_number=position,
    )


def _entry(
    instance: str,
    item_id: str,
    position: int,
    isrc: str | None = None,
    name: str | None = None,
) -> Track:
    """Build an entry of a provider's listing of the album; position 0 is no position."""
    return Track(
        item_id=item_id,
        provider=instance,
        name=name or f"Song {position}",
        external_ids={(ExternalID.ISRC, isrc)} if isrc else set(),
        provider_mappings={_mapping(instance, item_id)},
        disc_number=1 if position else 0,
        track_number=position,
    )


def test_a_row_with_two_copies_on_one_instance_is_listed_under_the_albums_entry() -> None:
    """A track the library also has from a compilation is listed under the album's own entry."""
    row = _row("1", 1, _mapping(SPOTIFY, "a_compilation"), _mapping(SPOTIFY, "b_album"))

    listing = album_listing([row], [(SPOTIFY, [_entry(SPOTIFY, "b_album", 1)])])

    assert listing.tracks == [row]
    assert listing.listed_ids == {SPOTIFY: {row.uri: "b_album"}}
    # without the album's listing, the lowest of the track's ids stands for it
    assert mapped_album_listing([row]).listed_ids == {SPOTIFY: {row.uri: "a_compilation"}}


@pytest.mark.parametrize(
    ("handed_back", "listed"),
    [
        (["Album (2009)/01.flac"], "Album (2009)/01.flac"),
        # an album id that is no folder hands back all of the track's files
        (["Album (2009)/01.flac", "Album (1969)/01.flac"], "Album (1969)/01.flac"),
    ],
)
def test_a_library_row_handed_back_is_listed_under_its_own_copy(
    handed_back: list[str], listed: str
) -> None:
    """A filesystem listing hands back the library rows, each with its files of the album."""
    row = _row(
        "1",
        1,
        _mapping(FILESYSTEM, "Album (1969)/01.flac"),
        _mapping(FILESYSTEM, "Album (2009)/01.flac"),
        _mapping(TIDAL, "t1"),
    )
    copy = replace(row, provider_mappings={_mapping(FILESYSTEM, path) for path in handed_back})

    listing = album_listing([row], [(FILESYSTEM, [copy])])

    assert listing.tracks == [row]
    assert listing.listed_ids == {FILESYSTEM: {row.uri: listed}}


def test_every_copy_an_instance_lists_of_a_track_is_kept() -> None:
    """The copies of two folders of an album are kept, of those the track is mapped under."""
    row = _row(
        "1",
        1,
        _mapping(FILESYSTEM, "Album (5.1)/01.flac"),
        _mapping(FILESYSTEM, "Album/01.flac"),
        _mapping(FILESYSTEM, "Compilation/09.flac"),
        _mapping(TIDAL, "250"),
        isrc=_isrc(1),
    )
    folders = [
        (FILESYSTEM, [replace(row, provider_mappings={_mapping(FILESYSTEM, path)})])
        for path in ("Album (5.1)/01.flac", "Album/01.flac")
    ]
    # the track is not mapped under the first of these
    tidal = [(TIDAL, [_entry(TIDAL, item_id, 1, _isrc(1))]) for item_id in ("100", "250")]

    listing = album_listing([row], [*folders, *tidal])

    assert listing.copy_ids == {
        FILESYSTEM: {row.uri: {"Album (5.1)/01.flac", "Album/01.flac"}},
        TIDAL: {row.uri: {"250"}},
    }
    # the album page lists the track once
    assert listing.tracks == [row]
    # not told which copies are of this album, the lowest id stands for the track
    assert mapped_album_listing([row]).copy_ids == {}


def test_a_bonus_track_is_listed_under_the_entry_each_source_has() -> None:
    """A track only the sources have is listed once, under the entry each source has of it."""
    row = _row("1", 1, _mapping(TIDAL, "t1"), _mapping(QOBUZ, "q1"), isrc=_isrc(1))
    tidal = [_entry(TIDAL, "t1", 1, _isrc(1)), _entry(TIDAL, "t2", 2, _isrc(2))]
    qobuz = [_entry(QOBUZ, "q1", 1, _isrc(1)), _entry(QOBUZ, "q2", 2, _isrc(2))]

    listing = album_listing([row], [(TIDAL, tidal), (QOBUZ, qobuz)])

    # the album page lists the bonus track as the entry of the first source by instance id
    assert listing.tracks == [row, qobuz[1]]
    bonus = listing.tracks[1]
    assert listing.listed_ids == {
        TIDAL: {row.uri: "t1", bonus.uri: "t2"},
        QOBUZ: {row.uri: "q1", bonus.uri: "q2"},
    }
    # the other source keeps its own entry of it, to play in its place
    assert listing.own_entries == {TIDAL: {bonus.uri: tidal[1]}}


def test_a_source_keeps_the_entry_with_the_lowest_id_of_a_track() -> None:
    """An instance that lists a track twice (as two of its albums) keeps the lowest id of it."""
    album = [_entry(QOBUZ, "q1", 1, _isrc(1))]
    first = [_entry(TIDAL, "t9", 1, _isrc(1))]
    second = [_entry(TIDAL, "t5", 1, _isrc(1))]

    listing = album_listing([], [(TIDAL, first), (QOBUZ, album), (TIDAL, second)])

    assert listing.tracks == album
    assert listing.listed_ids == {QOBUZ: {album[0].uri: "q1"}, TIDAL: {album[0].uri: "t5"}}
    assert listing.own_entries == {TIDAL: {album[0].uri: second[0]}}


def test_a_source_lists_a_track_under_the_id_the_track_is_mapped_under() -> None:
    """An account listing a track as two of its albums lists it as the copy the track has."""
    # another service happens to know the track under the other id
    row = _row("1", 1, _mapping(TIDAL, "250"), _mapping(QOBUZ, "100"), isrc=_isrc(1))
    duplicate = [_entry(TIDAL, "100", 1, _isrc(1))]
    album = [_entry(TIDAL, "250", 1, _isrc(1))]

    listing = album_listing([row], [(TIDAL, duplicate), (TIDAL, album)])

    assert listing.listed_ids == {TIDAL: {row.uri: "250"}}


@pytest.mark.parametrize(
    ("name", "isrc", "kept"),
    [
        ("Song 12", _isrc(13), True),
        ("Something (Studio Demo)", None, True),
        ("Something (Studio Demo)", _isrc(13), False),
    ],
    ids=["the same title", "no ISRC to tell", "another title and ISRC"],
)
def test_a_source_keeps_its_entry_at_a_shared_position_only_for_the_same_track(
    name: str, isrc: str | None, kept: bool
) -> None:
    """Two sources' entries at one position play in each other's place only as one track."""
    qobuz = [_entry(QOBUZ, "q12", 12, _isrc(12))]
    tidal = [_entry(TIDAL, "t12", 12, isrc, name=name)]

    listing = album_listing([], [(TIDAL, tidal), (QOBUZ, qobuz)])

    # the album page lists the position once, as the entry of the first source by instance id
    assert listing.tracks == qobuz
    assert listing.listed_ids[TIDAL] == {qobuz[0].uri: "t12"}
    assert listing.own_entries == ({TIDAL: {qobuz[0].uri: tidal[0]}} if kept else {})


@pytest.mark.parametrize(
    "entry",
    [
        # the same recording, listed at another position
        _entry(TIDAL, "t2", 5, _isrc(2), name="Bonus edit"),
        # no ISRC, at the row's position
        _entry(TIDAL, "t2", 2, name="Andante (live)"),
        # neither an ISRC nor a position, under the row's title
        _entry(TIDAL, "t2", 0, name="Andante"),
    ],
    ids=["isrc", "position", "title"],
)
def test_an_entry_is_listed_for_the_row_its_evidence_names(entry: Track) -> None:
    """An entry the library row has no mapping of is matched to it as the album page does."""
    row = _row("1", 2, _mapping(FILESYSTEM, "02.flac"), isrc=_isrc(2), name="Andante")

    listing = album_listing([row], [(TIDAL, [entry])])

    assert listing.tracks == [row]
    assert listing.listed_ids == {TIDAL: {row.uri: "t2"}}


def test_another_recording_at_a_rows_position_is_not_listed_for_it() -> None:
    """An entry at the row's position whose ISRC names another recording is no copy of the row."""
    row = _row("1", 2, _mapping(FILESYSTEM, "02.flac"), isrc=_isrc(2))

    listing = album_listing([row], [(TIDAL, [_entry(TIDAL, "t9", 2, _isrc(9))])])

    assert listing.tracks == [row]
    assert listing.listed_ids == {}


def test_the_tracks_are_the_ones_the_album_page_selects() -> None:
    """The listing's tracks are the library rows followed by what the album page lists next to them."""

    def _listings() -> list[tuple[str, list[Track]]]:
        return [
            (TIDAL, [_entry(TIDAL, "t1", 1, _isrc(1)), _entry(TIDAL, "t3", 3, _isrc(3))]),
            (QOBUZ, [_entry(QOBUZ, "q3", 3, _isrc(3)), _entry(QOBUZ, "q4", 0, name="Hidden")]),
        ]

    library = [_row("1", 1, _mapping(TIDAL, "t1"), isrc=_isrc(1))]

    listing = album_listing(library, _listings())

    selected = select_album_tracks(library, [tracks for _, tracks in _listings()])
    assert [track.uri for track in listing.tracks] == [track.uri for track in [*library, *selected]]


@pytest.fixture(name="mass")
def mass_fixture(music_mass_with_cache: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a cache store: album listings are cached."""
    return music_mass_with_cache


def _album_track(instance: str, position: int) -> Track:
    """Return the album's track at the given position, as the given instance has it."""
    track = create_track(instance, f"t{position}", name=f"Song {position}", isrc=_isrc(position))
    track.disc_number, track.track_number = 1, position
    return track


async def _library_album(mass: MusicAssistant, instance: str, *positions: int) -> Album:
    """Add an album of the given instance to the library, with its tracks at the given positions."""
    album = await mass.music.albums.add_item_to_library(create_album(instance, "album_1"))
    for position in positions:
        track = _album_track(instance, position)
        track.album = create_album(instance, "album_1")
        await mass.music.tracks.add_item_to_library(track)
    await set_global_cache_values({"available_providers": {instance}})
    return album


def _listed_tracks(instance: str, *positions: int) -> list[Track]:
    """Return a provider's listing of the album, its entries at the given positions."""
    return [_album_track(instance, position) for position in positions]


async def test_a_sibling_account_lists_for_an_unavailable_mapped_instance(
    mass: MusicAssistant,
) -> None:
    """The listing counts under the account that served it, which plays the same item ids."""
    album = await _library_album(mass, "spotify_a", 1)
    get_provider = mass.get_provider

    def _resolve(provider_id: str, *args: Any, **kwargs: Any) -> Any:
        # the mapped account is unavailable, another account of the service answers for it
        if provider_id == "spotify_a":
            return SimpleNamespace(instance_id="spotify_b")
        return get_provider(provider_id, *args, **kwargs)

    with (
        patch.object(mass, "get_provider", side_effect=_resolve),
        patch.object(
            mass.music.albums,
            "_get_provider_album_tracks",
            AsyncMock(side_effect=lambda *_: _listed_tracks("spotify_b", 1)),
        ),
    ):
        listing = await mass.music.albums.playback_listing(album.item_id, "library")

    assert [track.name for track in listing.tracks] == ["Song 1"]
    assert listing.listed_ids == {"spotify_b": {listing.tracks[0].uri: "t1"}}


async def test_the_tracks_to_play_are_the_album_tracks_listing(mass: MusicAssistant) -> None:
    """The tracks to play are the album's tracks listing, in its order."""
    album = await _library_album(mass, "qobuz_1", 2)
    fetch = AsyncMock(side_effect=lambda *_: _listed_tracks("qobuz_1", 3, 2, 1))

    with patch.object(mass.music.albums, "_get_provider_album_tracks", fetch):
        listed = await mass.music.albums.tracks(album.item_id, "library")
        listing = await mass.music.albums.playback_listing(album.item_id, "library")

    assert [track.uri for track in listing.tracks] == [track.uri for track in listed]
    assert [track.name for track in listing.tracks] == ["Song 1", "Song 2", "Song 3"]
    assert listing.listed_ids == {"qobuz_1": {track.uri: f"t{track.name[-1]}" for track in listed}}


async def test_the_tracks_to_play_follow_the_sort_of_the_album_tracks_listing(
    mass: MusicAssistant,
) -> None:
    """A sorted album plays in the order its tracks listing shows for that sort."""
    album = await _library_album(mass, "qobuz_1", 2)
    fetch = AsyncMock(side_effect=lambda *_: _listed_tracks("qobuz_1", 1, 3, 2))

    with patch.object(mass.music.albums, "_get_provider_album_tracks", fetch):
        listed = await mass.music.albums.tracks(
            album.item_id, "library", sort_field=SortField.NAME, sort_direction=SortDirection.DESC
        )
        listing = await mass.music.albums.playback_listing(
            album.item_id, "library", sort_field=SortField.NAME, sort_direction=SortDirection.DESC
        )

    assert [track.uri for track in listing.tracks] == [track.uri for track in listed]
    assert [track.name for track in listing.tracks] == ["Song 3", "Song 2", "Song 1"]


async def test_a_sort_album_tracks_do_not_offer_is_rejected_before_any_source_is_asked(
    mass: MusicAssistant,
) -> None:
    """A field the album tracks listing does not offer fails before the album is assembled."""
    album = await _library_album(mass, "qobuz_1", 1)
    fetch = AsyncMock(side_effect=lambda *_: _listed_tracks("qobuz_1", 1))

    with (
        patch.object(mass.music.albums, "_get_provider_album_tracks", fetch),
        pytest.raises(InvalidDataError),
    ):
        await mass.music.albums.playback_listing(
            album.item_id, "library", sort_field=SortField.POSITION
        )

    fetch.assert_not_awaited()


async def test_only_the_library_tracks_are_listed_under_their_own_copies(
    mass: MusicAssistant,
) -> None:
    """With only the library tracks there is no listing to fetch: a track's lowest id counts."""
    album = await _library_album(mass, "qobuz_1", 1)
    row = (await mass.music.albums.get_library_album_tracks(album.item_id))[0]
    await mass.music.tracks.add_provider_mappings(
        row.item_id,
        [ProviderMapping(item_id="t0", provider_domain="qobuz", provider_instance="qobuz_1")],
    )
    fetch = AsyncMock(side_effect=lambda *_: _listed_tracks("qobuz_1", 1, 2))

    with patch.object(mass.music.albums, "_get_provider_album_tracks", fetch):
        listing = await mass.music.albums.playback_listing(
            album.item_id, "library", in_library_only=True
        )

    fetch.assert_not_awaited()
    assert [track.uri for track in listing.tracks] == [row.uri]
    assert listing.listed_ids == {"qobuz_1": {row.uri: "t0"}}


async def test_a_sources_own_entry_is_listed_on_the_library_album(mass: MusicAssistant) -> None:
    """A source's own entry of a track that is not in the library is a track of the album too."""
    album = create_album("qobuz_1", "album_q")
    album.provider_mappings.add(
        ProviderMapping(item_id="album_t", provider_domain="tidal", provider_instance="tidal_1")
    )
    library_album = await mass.music.albums.add_item_to_library(album)
    await set_global_cache_values({"available_providers": {"qobuz_1", "tidal_1"}})
    listings = {"qobuz_1": _listed_tracks("qobuz_1", 1, 2), "tidal_1": _listed_tracks("tidal_1", 1)}

    with patch.object(
        mass.music.albums,
        "_get_provider_album_tracks",
        AsyncMock(side_effect=lambda _item_id, instance: listings[instance]),
    ):
        listing = await mass.music.albums.playback_listing(library_album.item_id, "library")

    assert [(track.provider, track.item_id) for track in listing.tracks] == [
        ("qobuz_1", "t1"),
        ("qobuz_1", "t2"),
    ]
    own_entry = listing.own_entries["tidal_1"][str(listing.tracks[0].uri)]
    assert (own_entry.provider, own_entry.item_id) == ("tidal_1", "t1")
    assert own_entry.album is not None
    assert own_entry.album.uri == library_album.uri


async def test_an_album_outside_the_library_lists_each_track_under_its_own_id(
    mass: MusicAssistant,
) -> None:
    """An album that is not in the library plays as its provider lists it."""
    fetch = AsyncMock(side_effect=lambda *_: _listed_tracks("qobuz_1", 2, 1))
    provider = SimpleNamespace(instance_id="qobuz_1", available=True, get_album_tracks=fetch)
    with (
        patch.object(mass, "get_provider", return_value=provider),
        patch.object(mass.music.albums, "_backfill_album_on_tracks", AsyncMock()),
    ):
        listing = await mass.music.albums.playback_listing("album_x", "qobuz_1")

    assert [track.item_id for track in listing.tracks] == ["t1", "t2"]
    assert listing.listed_ids == {"qobuz_1": {track.uri: track.item_id for track in listing.tracks}}


def _source_track(
    instance: str,
    item_id: str,
    position: int,
    *,
    isrc: str | None = None,
    name: str | None = None,
    duration: float = 200,
) -> Track:
    """Return a track of the album as the given source lists it, without an ISRC by default."""
    track = create_track(instance, item_id, name=name or f"Song {position}", duration=duration)
    track.external_ids = {(ExternalID.ISRC, isrc)} if isrc else set()
    track.disc_number, track.track_number = 1, position
    return track


async def _album_of_files(mass: MusicAssistant, source: str, *files: Track) -> Album:
    """Add an album of local files to the library, also mapped to the album on the given source."""
    album = create_album(FILES, "album_f")
    album.provider_mappings.add(
        ProviderMapping(
            item_id="album_s",
            provider_domain=source.split("_", maxsplit=1)[0],
            provider_instance=source,
        )
    )
    library_album = await mass.music.albums.add_item_to_library(album)
    for file in files:
        file.album = create_album(FILES, "album_f")
        await mass.music.tracks.add_item_to_library(file)
    await set_global_cache_values({"available_providers": {FILES, source}})
    return library_album


@contextmanager
def _sources(
    mass: MusicAssistant, source: str, listings: dict[str, list[Track]], streaming: bool = True
) -> Iterator[AsyncMock]:
    """Load the local files and the given source, each serving its listing of the album."""
    providers = {
        instance: SimpleNamespace(
            instance_id=instance,
            domain=instance.split("_", maxsplit=1)[0],
            available=True,
            is_streaming_provider=is_streaming,
        )
        for instance, is_streaming in ((FILES, False), (source, streaming))
    }
    fetch = AsyncMock(side_effect=lambda _item_id, instance: listings[instance])
    with (
        patch.object(
            mass, "get_provider", side_effect=lambda instance, *_, **__: providers.get(instance)
        ),
        patch.object(mass.music.albums, "_get_provider_album_tracks", fetch),
    ):
        yield fetch


def _copies(track: Track, instance: str) -> set[str]:
    """Return the ids of a track's copies on the given instance."""
    return {x.item_id for x in track.provider_mappings if x.provider_instance == instance}


async def _stored_copies(mass: MusicAssistant, track: Track, instance: str) -> set[str]:
    """Return the ids of the copies on the given instance that a library track holds stored."""
    return _copies(await mass.music.tracks.get_library_item(track.item_id), instance)


async def test_a_streaming_service_of_the_album_is_linked_to_its_library_tracks_by_isrc(
    mass: MusicAssistant,
) -> None:
    """Library tracks of local files are linked to the service's tracks with their ISRCs."""
    album = await _album_of_files(
        mass,
        "qobuz_1",
        _source_track(FILES, "01.flac", 1, isrc=_isrc(1)),
        _source_track(FILES, "02.flac", 2, isrc=_isrc(2)),
    )
    # the service's edition opens with an intro, so its other tracks sit one position later
    qobuz = [
        _source_track("qobuz_1", "q0", 1, isrc=_isrc(9), name="Intro"),
        _source_track("qobuz_1", "q1", 2, isrc=_isrc(1), name="Song 1"),
        _source_track("qobuz_1", "q2", 3, isrc=_isrc(2), name="Song 2"),
    ]
    files = [_source_track(FILES, "01.flac", 1), _source_track(FILES, "02.flac", 2)]

    with _sources(mass, "qobuz_1", {FILES: files, "qobuz_1": qobuz}):
        listing = await mass.music.albums.playback_listing(album.item_id, "library")

    rows = listing.tracks
    assert [row.name for row in rows] == ["Song 1", "Song 2"]
    assert [_copies(row, "qobuz_1") for row in rows] == [{"q1"}, {"q2"}]
    assert [await _stored_copies(mass, row, "qobuz_1") for row in rows] == [{"q1"}, {"q2"}]
    assert listing.listed_ids["qobuz_1"] == {rows[0].uri: "q1", rows[1].uri: "q2"}


async def test_without_isrcs_a_track_is_linked_at_its_position_under_its_title_and_length(
    mass: MusicAssistant,
) -> None:
    """Without ISRCs, only a track at the same position, title and length is linked."""
    album = await _album_of_files(
        mass,
        "qobuz_1",
        _source_track(FILES, "01.flac", 1),
        _source_track(FILES, "02.flac", 2),
        _source_track(FILES, "03.flac", 3),
    )
    qobuz = [
        _source_track("qobuz_1", "q1", 1),
        _source_track("qobuz_1", "q2", 2, name="Another Song"),
        _source_track("qobuz_1", "q3", 3, duration=300),
    ]

    with _sources(mass, "qobuz_1", {FILES: [], "qobuz_1": qobuz}):
        listing = await mass.music.albums.playback_listing(album.item_id, "library")

    rows = listing.tracks
    assert [row.name for row in rows] == ["Song 1", "Song 2", "Song 3"]
    assert [await _stored_copies(mass, row, "qobuz_1") for row in rows] == [{"q1"}, set(), set()]
    assert [_copies(row, "qobuz_1") for row in rows] == [{"q1"}, set(), set()]


async def test_a_library_track_with_a_copy_on_the_service_keeps_it(mass: MusicAssistant) -> None:
    """A library track the service already has a copy of is not linked a second time."""
    album = await _album_of_files(
        mass,
        "qobuz_1",
        _source_track(FILES, "01.flac", 1, isrc=_isrc(1)),
        _source_track(FILES, "02.flac", 2, isrc=_isrc(2)),
    )
    first = (await mass.music.albums.get_library_album_tracks(album.item_id))[0]
    # the copy of the track on a compilation of the service
    await mass.music.tracks.add_provider_mappings(
        first.item_id,
        [ProviderMapping(item_id="q_comp", provider_domain="qobuz", provider_instance="qobuz_1")],
    )
    qobuz = [
        _source_track("qobuz_1", "q1", 1, isrc=_isrc(1)),
        _source_track("qobuz_1", "q2", 2, isrc=_isrc(2)),
    ]

    with _sources(mass, "qobuz_1", {FILES: [], "qobuz_1": qobuz}):
        listing = await mass.music.albums.playback_listing(album.item_id, "library")

    rows = listing.tracks
    assert [row.name for row in rows] == ["Song 1", "Song 2"]
    assert [await _stored_copies(mass, row, "qobuz_1") for row in rows] == [{"q_comp"}, {"q2"}]


async def test_a_local_servers_listing_links_no_library_track(mass: MusicAssistant) -> None:
    """A source that is no streaming service pushes its own track links, so none are made."""
    album = await _album_of_files(mass, "plex_1", _source_track(FILES, "01.flac", 1, isrc=_isrc(1)))
    plex = [_source_track("plex_1", "p1", 1, isrc=_isrc(1))]

    with _sources(mass, "plex_1", {FILES: [], "plex_1": plex}, streaming=False):
        listing = await mass.music.albums.playback_listing(album.item_id, "library")

    row = listing.tracks[0]
    assert _copies(row, "plex_1") == set()
    assert await _stored_copies(mass, row, "plex_1") == set()


async def test_the_album_page_keeps_the_links_its_listing_made(mass: MusicAssistant) -> None:
    """The album's cached tracks listing carries the copies linked while it was assembled."""
    album = await _album_of_files(
        mass, "qobuz_1", _source_track(FILES, "01.flac", 1, isrc=_isrc(1))
    )
    qobuz = [_source_track("qobuz_1", "q1", 1, isrc=_isrc(1))]

    with _sources(mass, "qobuz_1", {FILES: [], "qobuz_1": qobuz}) as fetch:
        assembled = await mass.music.albums.tracks(album.item_id, "library")
        cached = await mass.music.albums.tracks(album.item_id, "library")

    # the second listing is served from the cache
    assert fetch.await_count == 2
    assert [_copies(row, "qobuz_1") for row in assembled] == [{"q1"}]
    assert [_copies(row, "qobuz_1") for row in cached] == [{"q1"}]


def test_a_version_lists_each_of_its_tracks_once() -> None:
    """The library rows keep their slot, and every entry of the version is listed once."""
    linked = _row("1", 1, _mapping(TIDAL, "v1"), _mapping(TIDAL, "other1"))
    other_recording = _row("2", 2, _mapping(TIDAL, "other2"), isrc=_isrc(2))
    missing = _row("3", 3, _mapping(TIDAL, "other3"))
    version = [
        _entry(TIDAL, "v1", 1),
        _entry(TIDAL, "v2", 2, isrc=_isrc(12)),
        # another track than the row at its position
        _entry(TIDAL, "v4", 4),
    ]

    listing = version_listing([linked, other_recording, missing], TIDAL, version)

    assert listing.tracks == [linked, other_recording, missing, version[2]]
    assert listing.listed_ids == {
        TIDAL: {linked.uri: "v1", other_recording.uri: "v2", version[2].uri: "v4"}
    }
    assert listing.copy_ids[TIDAL][str(linked.uri)] == {"v1"}
    assert listing.own_entries[TIDAL][str(other_recording.uri)] is version[1]


def test_two_entries_of_a_version_never_share_a_row() -> None:
    """A version that numbers both its discs from one as disc one keeps all of its tracks."""
    row = _row("1", 1, _mapping(QOBUZ, "q1"))
    version = [_entry(TIDAL, "a", 1, name="Song 1"), _entry(TIDAL, "b", 1, name="Live 1")]

    listing = version_listing([row], TIDAL, version)

    assert listing.tracks == [row, version[1]]
    assert listing.listed_ids == {TIDAL: {row.uri: "a", version[1].uri: "b"}}


def test_a_version_numbered_differently_plays_each_track_once() -> None:
    """An edition with a track more still plays the library rows as its own recordings of them."""
    rows = [_row(str(x), x, _mapping(TIDAL, f"other{x}"), isrc=_isrc(x)) for x in (1, 2, 3)]
    version = [
        _entry(TIDAL, "v1", 1, isrc=_isrc(11), name="Song 1"),
        _entry(TIDAL, "v2", 2, isrc=_isrc(14), name="Bonus"),
        _entry(TIDAL, "v3", 3, isrc=_isrc(12), name="Song 2"),
        _entry(TIDAL, "v4", 4, isrc=_isrc(13), name="Song 3"),
    ]

    listing = version_listing(rows, TIDAL, version)

    assert listing.tracks == [*rows, version[1]]
    assert [listing.listed_ids[TIDAL][str(x.uri)] for x in listing.tracks] == [
        "v1",
        "v3",
        "v4",
        "v2",
    ]
    assert [listing.own_entries[TIDAL][str(x.uri)] for x in rows] == [
        version[0],
        version[2],
        version[3],
    ]
    assert [x.track_number for x in listing.tracks] == [1, 3, 4, 2]


def test_a_version_spells_a_title_its_own_way() -> None:
    """A title that only differs in punctuation is the same track at the same position."""
    row = _row("1", 1, _mapping(TIDAL, "other"), isrc=_isrc(1), name="Don't Stop")
    entry = _entry(TIDAL, "v1", 1, isrc=_isrc(11), name="Don\u2019t Stop")

    listing = version_listing([row], TIDAL, [entry])

    assert listing.tracks == [row]
    assert listing.own_entries[TIDAL][str(row.uri)] is entry


def test_another_track_at_a_rows_position_does_not_stand_in_for_it() -> None:
    """Without an identifier, a position alone does not make an entry the version's copy of a row."""
    row = _row("1", 1, _mapping(QOBUZ, "q1"), name="Song A")
    entry = _entry(TIDAL, "v1", 1, name="Intro")

    listing = version_listing([row], TIDAL, [entry])

    assert listing.tracks == [row, entry]
    assert listing.listed_ids == {TIDAL: {entry.uri: "v1"}}
    assert not listing.own_entries


@pytest.mark.parametrize("in_library_only", [False, True])
async def test_one_version_of_an_album_is_listed_from_its_own_listing(
    mass: MusicAssistant, in_library_only: bool
) -> None:
    """Only the version asked for is fetched; a library track it does not have stays listed."""
    album = await _album_of_files(
        mass, "qobuz_1", _source_track(FILES, "01.flac", 1), _source_track(FILES, "02.flac", 2)
    )
    qobuz = [_source_track("qobuz_1", "q1", 1), _source_track("qobuz_1", "q3", 3)]

    with _sources(mass, "qobuz_1", {"qobuz_1": qobuz}) as fetch:
        listing = await mass.music.albums.playback_listing(
            album.item_id,
            "library",
            in_library_only=in_library_only,
            version=("qobuz_1", "album_s"),
        )

    fetch.assert_awaited_once_with("album_s", "qobuz_1")
    names = ["Song 1", "Song 2"] + ([] if in_library_only else ["Song 3"])
    assert [track.name for track in listing.tracks] == names
    assert set(listing.listed_ids) == {"qobuz_1"}
    assert listing.listed_ids["qobuz_1"][str(listing.tracks[0].uri)] == "q1"
    assert str(listing.tracks[1].uri) not in listing.listed_ids["qobuz_1"]
    # the track is linked to the service, so the library track itself plays from it
    assert _copies(listing.tracks[0], "qobuz_1") == {"q1"}


async def test_a_version_is_listed_in_its_own_order(mass: MusicAssistant) -> None:
    """A version that orders the album's tracks differently is listed in that order."""
    album = await _album_of_files(
        mass, "qobuz_1", _source_track(FILES, "01.flac", 1), _source_track(FILES, "02.flac", 2)
    )
    qobuz = [
        _source_track("qobuz_1", "q1", 1),
        _source_track("qobuz_1", "q2", 2, name="Bonus"),
        _source_track("qobuz_1", "q3", 3, name="Song 2"),
    ]

    with _sources(mass, "qobuz_1", {"qobuz_1": qobuz}):
        listing = await mass.music.albums.playback_listing(
            album.item_id, "library", version=("qobuz_1", "album_s")
        )

    assert [track.name for track in listing.tracks] == ["Song 1", "Bonus", "Song 2"]
    assert [listing.listed_ids["qobuz_1"][str(x.uri)] for x in listing.tracks] == ["q1", "q2", "q3"]


@pytest.mark.parametrize(
    ("version", "listed"),
    [
        # another account of the streaming service names the same album
        (("qobuz_2", "album_s"), True),
        (("qobuz_1", "album_x"), False),
        # a folder of the same name on another file source is another album
        (("filesystem_2", "album_f"), False),
    ],
)
async def test_a_version_is_the_albums_own_mapping(
    mass: MusicAssistant, version: tuple[str, str], listed: bool
) -> None:
    """A version the album has no mapping of lists nothing, its library tracks stay."""
    album = await _album_of_files(mass, "qobuz_1", _source_track(FILES, "01.flac", 1))
    domain = version[0].split("_", maxsplit=1)[0]
    asked_for = SimpleNamespace(
        instance_id=version[0],
        domain=domain,
        available=True,
        is_streaming_provider=domain == "qobuz",
    )

    with _sources(mass, "qobuz_1", {"qobuz_1": [_source_track("qobuz_1", "q1", 1)]}) as fetch:
        loaded = mass.get_provider
        with patch.object(
            mass,
            "get_provider",
            side_effect=lambda instance, *_, **__: (
                loaded(instance) or (asked_for if instance == version[0] else None)
            ),
        ):
            listing = await mass.music.albums.playback_listing(
                album.item_id, "library", version=version
            )

    assert [track.name for track in listing.tracks] == ["Song 1"]
    assert bool(listing.listed_ids) is listed
    assert fetch.await_count == int(listed)


async def test_a_version_on_a_source_hidden_from_the_user_lists_nothing(
    mass: MusicAssistant,
) -> None:
    """A version the current user may not see is not fetched, the library tracks stay."""
    album = await _album_of_files(mass, "qobuz_1", _source_track(FILES, "01.flac", 1))

    with (
        _sources(mass, "qobuz_1", {"qobuz_1": [_source_track("qobuz_1", "q1", 1)]}) as fetch,
        patch.object(mass.music, "get_visible_provider", return_value=None),
    ):
        listing = await mass.music.albums.playback_listing(
            album.item_id, "library", version=("qobuz_1", "album_s")
        )

    assert [track.name for track in listing.tracks] == ["Song 1"]
    assert not listing.listed_ids
    fetch.assert_not_awaited()
