"""Tests for the albums controller."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.enums import ExternalID, ImageType, SortDirection, SortField
from music_assistant_models.errors import (
    InvalidDataError,
    MediaNotFoundError,
    ProviderUnavailableError,
)
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import (
    ItemMapping,
    MediaItemImage,
    ProviderMapping,
    UniqueList,
)

from music_assistant.controllers.music.media.album_tracks import select_album_tracks

from .helpers import create_album, create_track

if TYPE_CHECKING:
    from music_assistant_models.media_items import Album, Track

    from music_assistant.mass import MusicAssistant

RELEASE_GROUP_MBID = "7d4d1f70-1c99-4c1b-b0f1-9f2c1b2a3d44"
ALBUM_IMAGE = "http://images/album1.jpg"


@pytest.fixture(name="mass")
def mass_fixture(music_mass_with_cache: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a cache store: album listings are cached."""
    return music_mass_with_cache


def _detailed_album(item_id: str = "album1") -> Album:
    """Return an album carrying the details only a full provider fetch delivers."""
    album = create_album("spotify_1", item_id)
    album.year = 1999
    album.external_ids = {(ExternalID.MB_RELEASEGROUP, RELEASE_GROUP_MBID)}
    album.metadata.genres = {"rock"}
    album.metadata.images = UniqueList(
        [MediaItemImage(type=ImageType.THUMB, path=ALBUM_IMAGE, provider="spotify_1")]
    )
    return album


def _tidal_mapping() -> ProviderMapping:
    """Return the album mapping cross-provider matching would have added."""
    return ProviderMapping(
        item_id="tidal_album1", provider_domain="tidal", provider_instance="tidal_1"
    )


async def test_overwrite_update_keeps_artists_when_none_are_given(
    mass: MusicAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An overwrite update carrying no artists must not clear the stored ones."""
    db_album = await mass.music.albums.add_item_to_library(create_album("spotify_1", "album1"))

    update = create_album("spotify_1", "album1", artist_name=None)
    await mass.music.albums.update_item_in_library(db_album.item_id, update, overwrite=True)

    refreshed = await mass.music.albums.get_library_item(db_album.item_id)
    assert [artist.name for artist in refreshed.artists] == ["Test Artist"]
    assert "Ignoring request to clear all artists" in caplog.text


async def test_overwrite_update_replaces_artists(mass: MusicAssistant) -> None:
    """An overwrite update carrying artists still replaces the stored ones."""
    db_album = await mass.music.albums.add_item_to_library(create_album("spotify_1", "album1"))

    # a distinct artist id, so the stored relation is replaced rather than renamed
    update = create_album(
        "spotify_1", "album1", artist_name="Other Artist", artist_item_id="other_artist"
    )
    await mass.music.albums.update_item_in_library(db_album.item_id, update, overwrite=True)

    refreshed = await mass.music.albums.get_library_item(db_album.item_id)
    assert [artist.name for artist in refreshed.artists] == ["Other Artist"]


async def test_overwrite_update_keeps_artists_when_lookup_fails(mass: MusicAssistant) -> None:
    """A failing artist lookup during an overwrite update must not clear the stored artists."""
    db_album = await mass.music.albums.add_item_to_library(create_album("spotify_1", "album1"))

    update = create_album(
        "spotify_1", "album1", artist_name="Other Artist", artist_item_id="other_artist"
    )
    with (
        patch.object(
            mass.music.artists,
            "get_or_add_library_artist_id",
            AsyncMock(side_effect=MediaNotFoundError("lookup failed")),
        ),
        pytest.raises(MediaNotFoundError),
    ):
        await mass.music.albums.update_item_in_library(db_album.item_id, update, overwrite=True)

    refreshed = await mass.music.albums.get_library_item(db_album.item_id)
    assert [artist.name for artist in refreshed.artists] == ["Test Artist"]


async def test_track_overwrite_keeps_album_artists(mass: MusicAssistant) -> None:
    """A track update carrying an artist-less album must not clear that album's artists."""
    db_album = await mass.music.albums.add_item_to_library(create_album("spotify_1", "album1"))
    track = create_track("spotify_1", "track1")
    track.album = create_album("spotify_1", "album1")
    db_track = await mass.music.tracks.add_item_to_library(track)

    # a provider that builds an album object without artists (as qqmusic does)
    update = create_track("spotify_1", "track1")
    update.album = create_album("spotify_1", "album1", artist_name=None)
    await mass.music.tracks.update_item_in_library(db_track.item_id, update, overwrite=True)

    refreshed = await mass.music.albums.get_library_item(db_album.item_id)
    assert [artist.name for artist in refreshed.artists] == ["Test Artist"]


async def test_track_overwrite_keeps_album_details(mass: MusicAssistant) -> None:
    """A track update carrying a bare album stub must not blank that album's details."""
    db_album = await mass.music.albums.add_item_to_library(_detailed_album())
    track = create_track("spotify_1", "track1")
    track.album = create_album("spotify_1", "album1")
    db_track = await mass.music.tracks.add_item_to_library(track)

    # a provider that embeds a bare album stub in every track (as emby does)
    update = create_track("spotify_1", "track1")
    update.album = create_album("spotify_1", "album1")
    await mass.music.tracks.update_item_in_library(db_track.item_id, update, overwrite=True)

    refreshed = await mass.music.albums.get_library_item(db_album.item_id)
    assert refreshed.year == 1999
    assert refreshed.external_ids == {(ExternalID.MB_RELEASEGROUP, RELEASE_GROUP_MBID)}
    assert refreshed.metadata.genres == {"rock"}
    assert [image.path for image in refreshed.metadata.images or []] == [ALBUM_IMAGE]


async def test_track_overwrite_keeps_other_provider_album_mapping(mass: MusicAssistant) -> None:
    """A track update must not unlink its album from the other providers it matched."""
    db_album = await mass.music.albums.add_item_to_library(create_album("spotify_1", "album1"))
    await mass.music.albums.add_provider_mappings(db_album.item_id, [_tidal_mapping()])
    track = create_track("spotify_1", "track1")
    track.album = create_album("spotify_1", "album1")
    db_track = await mass.music.tracks.add_item_to_library(track)

    update = create_track("spotify_1", "track1")
    update.album = create_album("spotify_1", "album1")
    await mass.music.tracks.update_item_in_library(db_track.item_id, update, overwrite=True)

    refreshed = await mass.music.albums.get_library_item(db_album.item_id)
    assert {mapping.provider_instance for mapping in refreshed.provider_mappings} == {
        "spotify_1",
        "tidal_1",
    }


async def test_overwrite_update_replaces_album_details(mass: MusicAssistant) -> None:
    """An overwrite update carrying details still replaces the stored ones."""
    db_album = await mass.music.albums.add_item_to_library(_detailed_album())

    update = _detailed_album()
    update.year = 2001
    update.external_ids = {(ExternalID.MB_RELEASEGROUP, "11111111-2222-3333-4444-555555555555")}
    update.metadata.genres = {"jazz"}
    update.metadata.images = UniqueList(
        [MediaItemImage(type=ImageType.THUMB, path="http://images/new.jpg", provider="spotify_1")]
    )
    await mass.music.albums.update_item_in_library(db_album.item_id, update, overwrite=True)

    refreshed = await mass.music.albums.get_library_item(db_album.item_id)
    assert refreshed.year == 2001
    assert refreshed.external_ids == {
        (ExternalID.MB_RELEASEGROUP, "11111111-2222-3333-4444-555555555555")
    }
    assert refreshed.metadata.genres == {"jazz"}
    assert [image.path for image in refreshed.metadata.images or []] == ["http://images/new.jpg"]


async def test_overwrite_update_replaces_only_its_own_provider_mapping(
    mass: MusicAssistant,
) -> None:
    """An overwrite replaces the mapping of its own provider and keeps the others."""
    db_album = await mass.music.albums.add_item_to_library(create_album("spotify_1", "album1"))
    await mass.music.albums.add_provider_mappings(db_album.item_id, [_tidal_mapping()])

    # the same album under a new id on its own provider, as a moved folder produces
    update = create_album("spotify_1", "album2")
    await mass.music.albums.update_item_in_library(db_album.item_id, update, overwrite=True)

    refreshed = await mass.music.albums.get_library_item(db_album.item_id)
    assert {
        (mapping.provider_instance, mapping.item_id) for mapping in refreshed.provider_mappings
    } == {("spotify_1", "album2"), ("tidal_1", "tidal_album1")}


async def test_track_overwrite_keeps_album_details_with_an_empty_image_list(
    mass: MusicAssistant,
) -> None:
    """An empty image list is not metadata, so it must not replace the stored details."""
    full = _detailed_album()
    full.metadata.description = "About this album"
    db_album = await mass.music.albums.add_item_to_library(full)
    track = create_track("spotify_1", "track1")
    track.album = create_album("spotify_1", "album1")
    db_track = await mass.music.tracks.add_item_to_library(track)

    # a provider that always assigns an image list, empty or not (as spotify does)
    update = create_track("spotify_1", "track1")
    stub = create_album("spotify_1", "album1")
    stub.metadata.images = UniqueList([])
    update.album = stub
    await mass.music.tracks.update_item_in_library(db_track.item_id, update, overwrite=True)

    refreshed = await mass.music.albums.get_library_item(db_album.item_id)
    assert refreshed.metadata.genres == {"rock"}
    assert refreshed.metadata.description == "About this album"
    assert [image.path for image in refreshed.metadata.images or []] == [ALBUM_IMAGE]


async def test_track_overwrite_keeps_album_version(mass: MusicAssistant) -> None:
    """A track update carrying a version-less album must not blank the stored edition."""
    full = create_album("spotify_1", "album1")
    full.version = "Deluxe Edition"
    db_album = await mass.music.albums.add_item_to_library(full)
    track = create_track("spotify_1", "track1")
    track.album = create_album("spotify_1", "album1")
    db_track = await mass.music.tracks.add_item_to_library(track)

    update = create_track("spotify_1", "track1")
    update.album = create_album("spotify_1", "album1")
    await mass.music.tracks.update_item_in_library(db_track.item_id, update, overwrite=True)

    refreshed = await mass.music.albums.get_library_item(db_album.item_id)
    assert refreshed.version == "Deluxe Edition"


async def test_merge_update_keeps_the_stored_year_and_version(mass: MusicAssistant) -> None:
    """A second provider matching an existing album does not restate its release."""
    full = _detailed_album()
    full.version = "Deluxe Edition"
    db_album = await mass.music.albums.add_item_to_library(full)

    # the same album on another provider, carrying a reissue year and no edition
    update = create_album("tidal_1", "tidal_album1")
    update.year = 2011
    await mass.music.albums.update_item_in_library(db_album.item_id, update)

    refreshed = await mass.music.albums.get_library_item(db_album.item_id)
    assert refreshed.year == 1999
    assert refreshed.version == "Deluxe Edition"


def _album_track(provider_instance: str, name: str, track_number: int, available: bool) -> Track:
    """Return a provider album track, playable or not."""
    track = create_track(
        provider_instance,
        f"{provider_instance}_{track_number}",
        name=name,
        isrc=f"GBAYC21{track_number:05d}",
    )
    track.track_number = track_number
    for mapping in track.provider_mappings:
        mapping.available = available
    return track


@pytest.mark.parametrize("unplayable", ["qobuz_1", "spotify_1"])
@pytest.mark.parametrize("with_isrc", ["shared", "absent", "different"])
async def test_album_tracks_prefer_a_playable_copy(
    mass: MusicAssistant, unplayable: str, with_isrc: str
) -> None:
    """A track one provider cannot play is filled in from another provider that can."""
    playable = "spotify_1" if unplayable == "qobuz_1" else "qobuz_1"
    album = create_album("qobuz_1", "album_q")
    album.provider_mappings.add(
        ProviderMapping(item_id="album_s", provider_domain="spotify", provider_instance="spotify_1")
    )
    library_album = await mass.music.albums.add_item_to_library(album)
    await set_global_cache_values({"available_providers": {"qobuz_1", "spotify_1"}})
    provider_tracks = {
        unplayable: [
            _album_track(unplayable, "Shared", 1, available=False),
            _album_track(unplayable, "Bonus", 2, available=False),
        ],
        playable: [_album_track(playable, "Shared", 1, available=True)],
    }
    if with_isrc == "absent":
        for listing in provider_tracks.values():
            for track in listing:
                track.external_ids = set()
    elif with_isrc == "different":
        # a re-release of the same recording under another ISRC (not the ISRC of "Bonus",
        # which would make the playable copy that recording instead)
        provider_tracks[playable][0].external_ids = {(ExternalID.ISRC, "GBAYC2100099")}
        provider_tracks[unplayable][0].external_ids = {(ExternalID.ISRC, "GBAYC2100001")}

    with patch.object(
        mass.music.albums,
        "_get_provider_album_tracks",
        AsyncMock(side_effect=lambda _item_id, instance: provider_tracks[instance]),
    ):
        tracks = await mass.music.albums.tracks(library_album.item_id, "library")

    # whichever provider is asked first, the shared track comes from the one that can play it
    assert [(track.name, track.provider, track.available) for track in tracks] == [
        ("Shared", playable, True),
        ("Bonus", unplayable, False),
    ]


async def test_album_tracks_survive_a_dead_provider_mapping(mass: MusicAssistant) -> None:
    """A provider that no longer lists the album does not hide the other providers' tracks."""
    album = create_album("qobuz_1", "album_q")
    album.provider_mappings.add(
        ProviderMapping(item_id="album_s", provider_domain="spotify", provider_instance="spotify_1")
    )
    library_album = await mass.music.albums.add_item_to_library(album)
    await set_global_cache_values({"available_providers": {"qobuz_1", "spotify_1"}})

    async def _provider_tracks(_item_id: str, instance: str) -> list[Track]:
        if instance == "spotify_1":
            raise MediaNotFoundError("album withdrawn")
        return [_album_track("qobuz_1", "Shared", 1, available=True)]

    with patch.object(
        mass.music.albums, "_get_provider_album_tracks", AsyncMock(side_effect=_provider_tracks)
    ):
        tracks = await mass.music.albums.tracks(library_album.item_id, "library")

    assert [(track.name, track.provider) for track in tracks] == [("Shared", "qobuz_1")]


async def test_album_tracks_raise_when_no_provider_lists_the_album(mass: MusicAssistant) -> None:
    """With nothing in the library and every provider failing, the caller learns why."""
    album = create_album("qobuz_1", "album_q")
    album.provider_mappings.add(
        ProviderMapping(item_id="album_s", provider_domain="spotify", provider_instance="spotify_1")
    )
    library_album = await mass.music.albums.add_item_to_library(album)
    await set_global_cache_values({"available_providers": {"qobuz_1", "spotify_1"}})

    with (
        patch.object(
            mass.music.albums,
            "_get_provider_album_tracks",
            AsyncMock(side_effect=MediaNotFoundError("album withdrawn")),
        ),
        pytest.raises(MediaNotFoundError),
    ):
        await mass.music.albums.tracks(library_album.item_id, "library")


async def test_album_tracks_fall_back_to_the_library_when_every_provider_fails(
    mass: MusicAssistant,
) -> None:
    """The in-library tracks are still listed when no provider answers."""
    library_album = await mass.music.albums.add_item_to_library(create_album("qobuz_1", "album_q"))
    track = create_track("qobuz_1", "track_q", name="Kept")
    track.album = create_album("qobuz_1", "album_q")
    await mass.music.tracks.add_item_to_library(track)
    await set_global_cache_values({"available_providers": {"qobuz_1"}})

    with patch.object(
        mass.music.albums,
        "_get_provider_album_tracks",
        AsyncMock(side_effect=MediaNotFoundError("album withdrawn")),
    ):
        tracks = await mass.music.albums.tracks(library_album.item_id, "library")

    assert [track.name for track in tracks] == ["Kept"]


@pytest.mark.parametrize("same_provider", [True, False])
@pytest.mark.parametrize("same_isrc", [True, False])
@pytest.mark.parametrize("position", [1, 2])
def test_album_track_slots(same_provider: bool, same_isrc: bool, position: int) -> None:
    """
    Across sources the ISRC, then the position, decides a slot; one source never collapses.

    A source listing two entries means two entries, whatever their ISRCs say. Another
    source's entry with the same ISRC is the same recording wherever it lists it, and
    without a shared ISRC the position decides.
    """
    base = create_track("qobuz_1", "first", name="I. Allegro")
    candidate = create_track(
        "qobuz_1" if same_provider else "spotify_1", "second", name="I. Allegro"
    )
    base.track_number, candidate.track_number = 1, position
    base.external_ids = {(ExternalID.ISRC, "GBAYC2100001")}
    candidate.external_ids = {(ExternalID.ISRC, "GBAYC2100001" if same_isrc else "GBAYC2100002")}
    if same_provider:
        expected = 2
    elif same_isrc:
        expected = 1
    else:
        expected = position
    tracklists = [[base, candidate]] if same_provider else [[base], [candidate]]
    assert len(select_album_tracks([], tracklists)) == expected


async def test_album_tracks_fetch_a_listing_once_per_answering_provider(
    mass: MusicAssistant,
) -> None:
    """Two mappings one available instance answers for are fetched, and listed, once."""
    album = create_album("qobuz_1", "album_q")
    album.provider_mappings.add(
        ProviderMapping(item_id="album_q", provider_domain="qobuz", provider_instance="qobuz_2")
    )
    library_album = await mass.music.albums.add_item_to_library(album)
    await set_global_cache_values({"available_providers": {"qobuz_1", "qobuz_2"}})
    provider_tracks = [create_track("qobuz_1", "t1", name="One"), create_track("qobuz_1", "t2")]
    for number, track in enumerate(provider_tracks, start=1):
        track.track_number = number
    qobuz = SimpleNamespace(instance_id="qobuz_1", domain="qobuz", is_streaming_provider=True)
    get_provider = mass.get_provider

    def _resolve(provider_id: str, *args: Any, **kwargs: Any) -> Any:
        # the unavailable second instance is answered for by the first
        if provider_id in ("qobuz_1", "qobuz_2"):
            return qobuz
        return get_provider(provider_id, *args, **kwargs)

    with (
        patch.object(mass, "get_provider", side_effect=_resolve),
        patch.object(
            mass.music.albums, "_get_provider_album_tracks", AsyncMock(return_value=provider_tracks)
        ) as fetch,
    ):
        tracks = await mass.music.albums.tracks(library_album.item_id, "library")

    fetch.assert_awaited_once()
    assert [track.item_id for track in tracks] == ["t1", "t2"]


async def test_album_tracks_sort_an_unknown_disc_as_the_first(mass: MusicAssistant) -> None:
    """A track whose provider reports no disc sorts with disc one, not ahead of it."""
    album = await mass.music.albums.add_item_to_library(create_album("qobuz_1", "album_q"))
    first = create_track("qobuz_1", "t1", name="One")
    second = create_track("qobuz_1", "t2", name="Two")
    first.disc_number, first.track_number = 1, 1
    second.disc_number, second.track_number = 0, 2
    with patch.object(
        mass.music.albums, "_get_provider_album_tracks", AsyncMock(return_value=[first, second])
    ):
        tracks = await mass.music.albums.tracks(album.item_id, "library")
    assert [track.item_id for track in tracks] == ["t1", "t2"]


async def test_album_tracks_show_the_album_image_through_the_album(mass: MusicAssistant) -> None:
    """A provider track listed on a library album shows its album image, its own images untouched."""
    album = await mass.music.albums.add_item_to_library(_detailed_album())
    track = create_track("spotify_1", "t1", name="One")
    track_image = MediaItemImage(
        type=ImageType.THUMB, path="http://images/track1.jpg", provider="spotify_1"
    )
    track.metadata.images = UniqueList([track_image])
    with patch.object(
        mass.music.albums, "_get_provider_album_tracks", AsyncMock(return_value=[track])
    ):
        tracks = await mass.music.albums.tracks(album.item_id, "library")
    assert tracks[0].image is not None
    assert tracks[0].image.path == ALBUM_IMAGE
    assert tracks[0].metadata.images == [track_image]
    # a reference to the album, so the listing carries no user's state of the album
    assert isinstance(tracks[0].album, ItemMapping)
    assert tracks[0].album.item_id == album.item_id


async def test_album_tracks_follow_the_listing_contract(mass: MusicAssistant) -> None:
    """The tracks are searched, sorted and paged on the server, from one assembly of the album."""
    album = await mass.music.albums.add_item_to_library(create_album("qobuz_1", "album_q"))
    provider_tracks = [
        create_track("qobuz_1", "t1", name="Zebra", duration=100),
        create_track("qobuz_1", "t2", name="Apple", duration=300),
        create_track("qobuz_1", "t3", name="Mango", duration=200),
    ]
    for number, track in enumerate(provider_tracks, start=1):
        track.track_number = number
    fetch = AsyncMock(return_value=provider_tracks)

    async def _tracks(**kwargs: Any) -> list[str]:
        tracks = await mass.music.albums.tracks(album.item_id, "library", **kwargs)
        return [track.item_id for track in tracks]

    with (
        patch.object(
            mass,
            "get_provider",
            return_value=SimpleNamespace(
                instance_id="qobuz_1", domain="qobuz", is_streaming_provider=True
            ),
        ),
        patch.object(mass.music.albums, "_get_provider_album_tracks", fetch),
    ):
        assert await _tracks() == ["t1", "t2", "t3"]
        assert await _tracks(sort_field=SortField.DURATION, sort_direction=SortDirection.DESC) == [
            "t2",
            "t3",
            "t1",
        ]
        assert await _tracks(search="mango") == ["t3"]
        assert await _tracks(sort_field=SortField.NAME, limit=1, offset=1) == ["t3"]
        assert await _tracks(limit=None) == ["t1", "t2", "t3"]
        with pytest.raises(InvalidDataError):
            await _tracks(sort_field=SortField.YEAR)
    fetch.assert_awaited_once()


async def test_library_album_tracks_are_the_whole_album(mass: MusicAssistant) -> None:
    """The library tracks of an album are read without the listing page size."""
    with patch.object(
        mass.music.tracks, "get_library_items_by_query", AsyncMock(return_value=[])
    ) as query:
        await mass.music.albums.get_library_album_tracks("1")
    assert query.await_args is not None
    assert query.await_args.kwargs["limit"] == 0


async def test_album_tracks_outside_the_library_are_listed_once(mass: MusicAssistant) -> None:
    """An album that is not in the library is fetched once, from the instance its provider resolves to."""
    fetch = AsyncMock(return_value=[create_track("qobuz_1", "t1"), create_track("qobuz_1", "t2")])
    with (
        patch.object(
            mass,
            "get_provider",
            return_value=SimpleNamespace(
                instance_id="qobuz_1", available=True, get_album_tracks=fetch
            ),
        ),
        patch.object(mass.music.albums, "_backfill_album_on_tracks", AsyncMock()),
    ):
        # the domain and the instance it resolves to share one listing
        first = await mass.music.albums.tracks("album_x", "qobuz")
        second = await mass.music.albums.tracks("album_x", "qobuz_1")
    fetch.assert_awaited_once_with("album_x")
    assert [track.item_id for track in first] == [track.item_id for track in second] == ["t1", "t2"]


async def test_album_tracks_of_an_unavailable_provider_are_not_kept(mass: MusicAssistant) -> None:
    """Without the provider there is nothing to list, and nothing is cached as the listing."""
    with pytest.raises(ProviderUnavailableError):
        await mass.music.albums.tracks("album_x", "qobuz_1")
    fetch = AsyncMock(return_value=[create_track("qobuz_1", "t1")])
    with (
        patch.object(
            mass,
            "get_provider",
            return_value=SimpleNamespace(
                instance_id="qobuz_1", available=True, get_album_tracks=fetch
            ),
        ),
        patch.object(mass.music.albums, "_backfill_album_on_tracks", AsyncMock()),
    ):
        tracks = await mass.music.albums.tracks("album_x", "qobuz_1")
    assert [track.item_id for track in tracks] == ["t1"]


async def test_provider_album_tracks_carry_the_album_held(mass: MusicAssistant) -> None:
    """Tracks listed without their album get the album held already, without a new lookup."""
    fetch = AsyncMock(return_value=[create_track("spotify_1", "t1")])
    lookup = AsyncMock()
    with (
        patch.object(
            mass,
            "get_provider",
            return_value=SimpleNamespace(
                instance_id="spotify_1", available=True, get_album_tracks=fetch
            ),
        ),
        patch.object(mass.music.albums, "get_provider_item", lookup),
    ):
        tracks = await mass.music.albums.provider_album_tracks(_detailed_album())
    lookup.assert_not_awaited()
    assert isinstance(tracks[0].album, ItemMapping)
    assert tracks[0].album.item_id == "album1"
    assert tracks[0].image is not None
    assert tracks[0].image.path == ALBUM_IMAGE


async def test_provider_album_tracks_look_up_an_album_without_image(mass: MusicAssistant) -> None:
    """An album held without the image its tracks lack is looked up for it after all."""
    fetch = AsyncMock(return_value=[create_track("spotify_1", "t1")])
    lookup = AsyncMock(return_value=_detailed_album())
    held = create_album("spotify_1", "album1")
    with (
        patch.object(
            mass,
            "get_provider",
            return_value=SimpleNamespace(
                instance_id="spotify_1", available=True, get_album_tracks=fetch
            ),
        ),
        patch.object(mass.music.albums, "get_provider_item", lookup),
    ):
        tracks = await mass.music.albums.provider_album_tracks(held)
    lookup.assert_awaited_once_with("album1", "spotify_1", strict_provider_instance=True)
    assert tracks[0].image is not None
    assert tracks[0].image.path == ALBUM_IMAGE


async def test_provider_album_tracks_of_a_library_album_come_from_the_library(
    mass: MusicAssistant,
) -> None:
    """A provider album that is in the library lists the tracks of the library album."""
    library_album = await mass.music.albums.add_item_to_library(_detailed_album())
    fetch = AsyncMock(return_value=[create_track("spotify_1", "t1")])
    with patch.object(mass.music.albums, "_get_provider_album_tracks", fetch):
        tracks = await mass.music.albums.provider_album_tracks(_detailed_album())
    assert [track.item_id for track in tracks] == ["t1"]
    assert isinstance(tracks[0].album, ItemMapping)
    assert tracks[0].album.item_id == library_album.item_id


async def test_album_tracks_of_a_source_not_loaded_are_assembled_again(
    mass: MusicAssistant,
) -> None:
    """A listing assembled while one of the album's sources is not loaded is not kept."""
    library_album = await mass.music.albums.add_item_to_library(create_album("qobuz_1", "album_q"))
    fetch = AsyncMock(return_value=[_album_track("qobuz_1", "Shared", 1, available=True)])
    # the library-only fixture loads no provider at all
    with patch.object(mass.music.albums, "_get_provider_album_tracks", fetch):
        for _ in range(2):
            tracks = await mass.music.albums.tracks(library_album.item_id, "library")
            assert [track.name for track in tracks] == ["Shared"]
    assert fetch.await_count == 2


async def test_album_tracks_missing_a_provider_are_assembled_again(mass: MusicAssistant) -> None:
    """A listing one provider could not contribute to is not kept: the next call asks again."""
    album = create_album("qobuz_1", "album_q")
    album.provider_mappings.add(
        ProviderMapping(item_id="album_s", provider_domain="spotify", provider_instance="spotify_1")
    )
    library_album = await mass.music.albums.add_item_to_library(album)
    await set_global_cache_values({"available_providers": {"qobuz_1", "spotify_1"}})

    async def _provider_tracks(_item_id: str, instance: str) -> list[Track]:
        if instance == "spotify_1":
            raise MediaNotFoundError("album withdrawn")
        return [_album_track("qobuz_1", "Shared", 1, available=True)]

    fetch = AsyncMock(side_effect=_provider_tracks)
    with patch.object(mass.music.albums, "_get_provider_album_tracks", fetch):
        for _ in range(2):
            tracks = await mass.music.albums.tracks(library_album.item_id, "library")
            assert [track.name for track in tracks] == ["Shared"]
    assert fetch.await_count == 4


async def test_album_tracks_keep_distinct_classical_movements(mass: MusicAssistant) -> None:
    """Distinct IDs and ISRCs preserve repeated movement names across two discs."""
    # this listing is one source: it is kept as-is whatever its identifiers say
    album = await mass.music.albums.add_item_to_library(create_album("qobuz_1", "kbiz0u05dkexb"))
    names = [
        "I. Allegro",
        "II. Andante",
        "III. Allegro",
        "IV. Finale",
        "V. Finale",
        "VI. Finale",
        "VII. Finale",
        "Introduction",
        "I. Allegro",
        "II. Andante",
        "III. Rondo",
        "Interlude",
        "I. Allegro",
        "II. Andante",
    ]
    # Synthetic identifiers reproduce the observed 14 distinct IDs/ISRCs, not recordings
    # shared by the repeated movement titles (disc 2 tracks 2, 3, 6 and 7).
    provider_tracks = []
    for index, name in enumerate(names):
        track = create_track("qobuz_1", str(index + 1), name=name)
        track.disc_number = index // 7 + 1
        track.track_number = index % 7 + 1
        track.external_ids = {(ExternalID.ISRC, f"GBAYC21{index + 1:05d}")}
        provider_tracks.append(track)
    with patch.object(
        mass.music.albums, "_get_provider_album_tracks", AsyncMock(return_value=provider_tracks)
    ):
        tracks = await mass.music.albums.tracks(album.item_id, "library")
    assert [track.item_id for track in tracks] == [track.item_id for track in provider_tracks]


async def test_album_tracks_keep_library_copy_and_provider_filter(mass: MusicAssistant) -> None:
    """Provider copies cannot replace a library entry or bypass the user's filter."""
    album = create_album("qobuz_1", "album_q")
    album.provider_mappings.add(_tidal_mapping())
    library_track = create_track("library", "42", name="I. Allegro")
    provider_track = _album_track("qobuz_1", "I. Allegro", 1, available=True)
    library_track.provider_mappings = provider_track.provider_mappings
    library_track.track_number = 1
    fetch = AsyncMock(return_value=[provider_track])
    library_fetch = AsyncMock(return_value=[library_track])
    with (
        patch.object(
            mass.music.albums, "get_library_item_by_prov_id", AsyncMock(return_value=album)
        ),
        patch.object(mass.music.albums, "get_library_album_tracks", library_fetch),
        patch.object(mass.music.albums, "_ensure_provider_filter", return_value={"qobuz_1"}),
        patch.object(mass.music.albums, "_get_provider_album_tracks", fetch),
    ):
        tracks = await mass.music.albums.tracks("album_q", "qobuz_1")
    assert len(tracks) == 1
    assert tracks[0] is library_track
    fetch.assert_awaited_once_with("album_q", "qobuz_1")
    library_fetch.assert_awaited_once_with(album.item_id, provider_filter={"qobuz_1"})


def test_album_from_library_item_mapping_has_no_self_mapping(mass: MusicAssistant) -> None:
    """A library item mapping has no provider of its own, so it gets no provider mapping."""
    item = ItemMapping(item_id="42", provider="library", name="Test Album")

    album = mass.music.albums.album_from_item_mapping(item)

    assert album.provider == "library"
    assert album.item_id == "42"
    assert album.provider_mappings == set()


def test_album_from_provider_item_mapping_keeps_mapping(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider item mapping is converted into a real, resolvable provider mapping."""
    monkeypatch.setattr(
        mass,
        "get_provider",
        lambda _: SimpleNamespace(domain="spotify", instance_id="spotify_1"),
    )
    item = ItemMapping(item_id="abc", provider="spotify_1", name="Test Album")

    album = mass.music.albums.album_from_item_mapping(item)

    assert album.provider_mappings == {
        ProviderMapping(item_id="abc", provider_domain="spotify", provider_instance="spotify_1")
    }
