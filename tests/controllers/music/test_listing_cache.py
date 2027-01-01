"""Tests for the cache of the listings assembled from the providers."""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import ListingType, MediaType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.helpers import create_uri
from music_assistant_models.media_items import (
    Album,
    ItemMapping,
    Playlist,
    PodcastEpisode,
    ProviderMapping,
    Track,
)

from music_assistant.controllers.music.listing_cache import (
    Listing,
    cached_listing,
    extend_listing,
    invalidate_all_listings,
    invalidate_listings,
    kept_listing,
)
from music_assistant.mass import MusicAssistant

from .helpers import create_album, create_track

USER_A = User(user_id="user-a", username="user-a", role=UserRole.USER)
USER_B = User(user_id="user-b", username="user-b", role=UserRole.USER)


@pytest.fixture(name="mass")
def mass_fixture(music_mass_with_cache: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a cache store."""
    return music_mass_with_cache


async def _album_tracks(
    mass: MusicAssistant,
    uri: str,
    assemble: AsyncMock,
    narrowed_to: list[str] | None = None,
) -> list[Track]:
    return await cached_listing(
        mass, ListingType.ALBUM_TRACKS, uri, assemble, item_type=Track, narrowed_to=narrowed_to
    )


async def _concurrent_requests(
    mass: MusicAssistant, uri: str, assemble: AsyncMock, assembling: asyncio.Event
) -> tuple[asyncio.Task[list[Track]], asyncio.Task[list[Track]]]:
    """Start two requests for a listing, the second one waiting on the first one's assembly."""
    # the reads skip the cache store, so the second request reaches the fill in its first step
    # instead of racing the first request's completion through the store's thread
    with patch.object(mass.cache, "get", AsyncMock(return_value=None)):
        first = asyncio.create_task(_album_tracks(mass, uri, assemble))
        second = asyncio.create_task(_album_tracks(mass, uri, assemble))
        await assembling.wait()
    return first, second


async def test_a_listing_is_assembled_once(mass: MusicAssistant) -> None:
    """The second call is served from the cache, with items rebuilt from it."""
    tracks = [create_track("spotify_1", "t1", name="One"), create_track("spotify_1", "t2")]
    assemble = AsyncMock(return_value=Listing(tracks))
    uri = create_uri(MediaType.ALBUM, "spotify_1", "assembled_once")

    first = await _album_tracks(mass, uri, assemble)
    second = await _album_tracks(mass, uri, assemble)

    assemble.assert_awaited_once()
    assert all(item is track for item, track in zip(first, tracks, strict=True))
    assert second == tracks
    assert second[0] is not tracks[0]
    assert second[0].name == "One"
    assert second[0].artists[0].name == "Test Artist"


async def test_the_users_music_sources_tell_listings_apart(mass: MusicAssistant) -> None:
    """A listing narrowed to the user's sources is kept apart from the whole one."""
    assemble = AsyncMock(return_value=Listing([create_track("spotify_1", "t1")]))
    uri = create_uri(MediaType.ALBUM, "spotify_1", "narrowed")

    await _album_tracks(mass, uri, assemble)
    await _album_tracks(mass, uri, assemble, narrowed_to=["spotify_1"])
    await _album_tracks(mass, uri, assemble, narrowed_to=["spotify_1"])

    assert assemble.await_count == 2


async def test_a_refresh_assembles_anew_and_replaces_the_cached_listing(
    mass: MusicAssistant,
) -> None:
    """A refresh request bypasses the cache and what it assembles is served from then on."""
    assemble = AsyncMock(return_value=Listing([create_track("spotify_1", "old")]))
    uri = create_uri(MediaType.ALBUM, "spotify_1", "refreshed")
    await _album_tracks(mass, uri, assemble)

    assemble.return_value = Listing([create_track("spotify_1", "new")])
    async with mass.cache.handle_refresh(True):
        refreshed = await _album_tracks(mass, uri, assemble)
    served = await _album_tracks(mass, uri, assemble)

    assert assemble.await_count == 2
    assert [track.item_id for track in refreshed] == ["new"]
    assert [track.item_id for track in served] == ["new"]


async def test_an_incomplete_listing_is_served_but_not_kept(mass: MusicAssistant) -> None:
    """A listing a source could not contribute to is assembled again on the next call."""
    assemble = AsyncMock(return_value=Listing([create_track("spotify_1", "t1")], complete=False))
    uri = create_uri(MediaType.ALBUM, "spotify_1", "incomplete")

    first = await _album_tracks(mass, uri, assemble)
    second = await _album_tracks(mass, uri, assemble)

    assert assemble.await_count == 2
    assert [track.item_id for track in first] == [track.item_id for track in second] == ["t1"]


async def test_a_playlist_edit_drops_its_cached_listing(mass: MusicAssistant) -> None:
    """An edit drops the listing under the playlist's library and provider ids."""
    playlist = Playlist(
        item_id="pl1",
        provider="spotify_1",
        name="Edited",
        provider_mappings={
            ProviderMapping(item_id="pl1", provider_domain="spotify", provider_instance="spotify_1")
        },
    )
    db_playlist = await mass.music.playlists.add_item_to_library(playlist)
    uris = [cast("str", db_playlist.uri), create_uri(MediaType.PLAYLIST, "spotify_1", "pl1")]
    assemble = AsyncMock(return_value=Listing([create_track("spotify_1", "t1")]))
    for uri in uris:
        await cached_listing(mass, ListingType.PLAYLIST_TRACKS, uri, assemble, item_type=Track)

    # what add_playlist_tracks and remove_playlist_tracks end with
    await mass.music.playlists._request_metadata_refresh(db_playlist)

    for uri in uris:
        await cached_listing(mass, ListingType.PLAYLIST_TRACKS, uri, assemble, item_type=Track)
    assert assemble.await_count == 4


async def test_a_refresh_of_the_item_drops_the_listings_under_every_id(
    mass: MusicAssistant,
) -> None:
    """Refreshing an item drops its listings under its library id and its provider ids."""
    db_album = await mass.music.albums.add_item_to_library(create_album("spotify_1", "alb"))
    uris = [cast("str", db_album.uri), create_uri(MediaType.ALBUM, "spotify_1", "alb")]
    assemble = AsyncMock(return_value=Listing([create_track("spotify_1", "t1")]))
    for uri in uris:
        await _album_tracks(mass, uri, assemble)

    await invalidate_listings(mass, db_album)

    for uri in uris:
        await _album_tracks(mass, uri, assemble)
    assert assemble.await_count == 4


async def test_a_reference_to_the_container_drops_its_listings(mass: MusicAssistant) -> None:
    """A container known only by a reference, as an episode knows its podcast, is dropped too."""
    podcast = ItemMapping(
        media_type=MediaType.PODCAST, item_id="show", provider="abs_1", name="Show"
    )
    episode = PodcastEpisode(
        item_id="episode",
        provider="abs_1",
        name="Episode",
        provider_mappings={
            ProviderMapping(item_id="episode", provider_domain="abs", provider_instance="abs_1")
        },
        position=1,
        podcast=podcast,
    )
    assemble = AsyncMock(return_value=Listing([episode]))
    uri = create_uri(MediaType.PODCAST, "abs_1", "show")
    await cached_listing(
        mass, ListingType.PODCAST_EPISODES, uri, assemble, item_type=PodcastEpisode
    )

    await invalidate_listings(mass, podcast)

    await cached_listing(
        mass, ListingType.PODCAST_EPISODES, uri, assemble, item_type=PodcastEpisode
    )
    assert assemble.await_count == 2


async def test_concurrent_misses_assemble_once(mass: MusicAssistant) -> None:
    """Two requests missing the cache at once share one assembly, each getting its own items."""
    uri = create_uri(MediaType.ALBUM, "spotify_1", "requested_twice")
    assembling, release = asyncio.Event(), asyncio.Event()

    async def _assemble() -> Listing[Track]:
        assembling.set()
        await release.wait()
        return Listing([create_track("spotify_1", "t1")])

    assemble = AsyncMock(side_effect=_assemble)
    first, second = await _concurrent_requests(mass, uri, assemble, assembling)
    release.set()
    first_items, second_items = await asyncio.gather(first, second)

    assemble.assert_awaited_once()
    assert [track.item_id for track in first_items] == [track.item_id for track in second_items]
    assert first_items == second_items
    assert first_items[0] is not second_items[0]


async def test_a_waiting_request_assembles_itself_when_the_first_one_is_cancelled(
    mass: MusicAssistant,
) -> None:
    """A request waiting on another's assembly takes over when that request goes away."""
    uri = create_uri(MediaType.ALBUM, "spotify_1", "abandoned")
    assembling, release = asyncio.Event(), asyncio.Event()

    async def _assemble() -> Listing[Track]:
        assembling.set()
        await release.wait()
        return Listing([create_track("spotify_1", "t1")])

    assemble = AsyncMock(side_effect=_assemble)
    first, second = await _concurrent_requests(mass, uri, assemble, assembling)
    first.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await first
    assert [track.item_id for track in await second] == ["t1"]
    assert assemble.await_count == 2


async def test_a_waiting_request_assembles_itself_when_nothing_was_kept(
    mass: MusicAssistant,
) -> None:
    """A request waiting on an incomplete assembly assembles its own, as the calling user."""
    uri = create_uri(MediaType.ALBUM, "spotify_1", "incomplete_twice")
    assembling, release = asyncio.Event(), asyncio.Event()

    async def _assemble() -> Listing[Track]:
        assembling.set()
        await release.wait()
        return Listing([create_track("spotify_1", "t1")], complete=False)

    assemble = AsyncMock(side_effect=_assemble)
    first, second = await _concurrent_requests(mass, uri, assemble, assembling)
    release.set()
    first_items, second_items = await asyncio.gather(first, second)

    assert assemble.await_count == 2
    assert first_items == second_items
    assert first_items[0] is not second_items[0]


async def test_a_waiting_request_shares_the_failure_of_the_assembly(mass: MusicAssistant) -> None:
    """A request waiting on an assembly that fails gets that failure, without asking again."""
    uri = create_uri(MediaType.ALBUM, "spotify_1", "failing")
    assembling, release = asyncio.Event(), asyncio.Event()

    async def _assemble() -> Listing[Track]:
        assembling.set()
        await release.wait()
        raise MediaNotFoundError("album withdrawn")

    assemble = AsyncMock(side_effect=_assemble)
    first, second = await _concurrent_requests(mass, uri, assemble, assembling)
    release.set()

    for request in (first, second):
        with pytest.raises(MediaNotFoundError):
            await request
    assemble.assert_awaited_once()


async def test_an_assembly_overtaken_by_an_invalidation_is_not_kept(mass: MusicAssistant) -> None:
    """A listing assembled across an edit of its container is served, but the next call asks again."""
    album = create_album("spotify_1", "edited_meanwhile")
    uri = cast("str", album.uri)
    assembling, release = asyncio.Event(), asyncio.Event()

    async def _assemble() -> Listing[Track]:
        assembling.set()
        await release.wait()
        return Listing([create_track("spotify_1", "before")])

    assemble = AsyncMock(side_effect=_assemble)
    in_flight = asyncio.create_task(_album_tracks(mass, uri, assemble))
    await assembling.wait()
    await invalidate_listings(mass, album)
    release.set()

    assert [track.item_id for track in await in_flight] == ["before"]
    await _album_tracks(mass, uri, assemble)
    assert assemble.await_count == 2


async def test_all_listings_are_dropped_whatever_their_container(mass: MusicAssistant) -> None:
    """The listings of every source go, like the versions of an album of another provider."""
    assemble = AsyncMock(return_value=Listing([create_album("tidal_1", "edition")]))
    listings = [
        (ListingType.ARTIST_ALBUMS, create_uri(MediaType.ARTIST, "tidal_1", "listed")),
        (ListingType.ARTIST_ALBUMS, create_uri(MediaType.ARTIST, "library", "9001")),
        (ListingType.VERSIONS, create_uri(MediaType.ALBUM, "qobuz_1", "listed")),
    ]
    for listing, uri in listings:
        await cached_listing(mass, listing, uri, assemble, item_type=Album)
        assert await kept_listing(mass, listing, uri, item_type=Album) is not None

    await invalidate_all_listings(mass)

    kept = [
        (listing, uri)
        for listing, uri in listings
        if await kept_listing(mass, listing, uri, item_type=Album) is not None
    ]
    assert kept == []


@pytest.mark.parametrize("provider", ["tidal_1", "library", "qobuz_1"])
async def test_an_assembly_overtaken_by_the_drop_of_all_listings_is_not_kept(
    mass: MusicAssistant, provider: str
) -> None:
    """The versions found while all listings are dropped are served but not kept."""
    uri = create_uri(MediaType.ALBUM, provider, "9002")

    async def _assemble() -> Listing[Album]:
        await invalidate_all_listings(mass)
        return Listing([create_album("tidal_1", "before")])

    versions = await cached_listing(mass, ListingType.VERSIONS, uri, _assemble, item_type=Album)

    assert [album.item_id for album in versions] == ["before"]
    assert await kept_listing(mass, ListingType.VERSIONS, uri, item_type=Album) is None


@pytest.mark.parametrize("provider", ["tidal_1", "library", "qobuz_1"])
async def test_an_extension_overtaken_by_the_drop_of_all_listings_is_not_kept(
    mass: MusicAssistant, provider: str
) -> None:
    """A next page fetched while all listings are dropped is served but not kept."""
    uri = create_uri(MediaType.ARTIST, provider, "9003")
    first_page = Listing([create_album("tidal_1", "first")], next_page="2")
    await cached_listing(
        mass, ListingType.ARTIST_ALBUMS, uri, AsyncMock(return_value=first_page), item_type=Album
    )

    async def _fetch_next(_next_page: str) -> Listing[Album]:
        await invalidate_all_listings(mass)
        return Listing([create_album("tidal_1", "second")])

    extended = await extend_listing(
        mass, ListingType.ARTIST_ALBUMS, uri, _fetch_next, item_type=Album, loaded=1
    )

    assert [album.item_id for album in extended or ()] == ["first", "second"]
    assert await kept_listing(mass, ListingType.ARTIST_ALBUMS, uri, item_type=Album) is None


async def test_an_invalidation_during_the_write_wins(mass: MusicAssistant) -> None:
    """A listing written while its container is invalidated is not left behind."""
    album = create_album("spotify_1", "edited_while_written")
    uri = cast("str", album.uri)
    writing, release = asyncio.Event(), asyncio.Event()
    cache_set = mass.cache.set

    async def _slow_set(*args: Any, **kwargs: Any) -> None:
        writing.set()
        await release.wait()
        await cache_set(*args, **kwargs)

    assemble = AsyncMock(return_value=Listing([create_track("spotify_1", "before")]))
    with patch.object(mass.cache, "set", _slow_set):
        in_flight = asyncio.create_task(_album_tracks(mass, uri, assemble))
        await writing.wait()
        await invalidate_listings(mass, album)
        release.set()
        await in_flight

    await _album_tracks(mass, uri, assemble)
    assert assemble.await_count == 2


async def test_favorite_state_follows_the_calling_user(mass: MusicAssistant) -> None:
    """A cached listing carries the likes of whoever asks, never of whoever filled it."""
    library_track = await mass.music.tracks.add_item_to_library(create_track("spotify_1", "liked"))
    await mass.music.favorites.set(MediaType.TRACK, int(library_track.item_id), True, ["user-a"])
    library_track.favorite = True
    assemble = AsyncMock(return_value=Listing([library_track]))
    uri = create_uri(MediaType.ALBUM, "spotify_1", "favorites")
    await _album_tracks(mass, uri, assemble)

    with patch(
        "music_assistant.controllers.music.listing_cache.get_current_user", return_value=USER_B
    ):
        assert [track.favorite for track in await _album_tracks(mass, uri, assemble)] == [None]
    with patch(
        "music_assistant.controllers.music.listing_cache.get_current_user", return_value=USER_A
    ):
        assert [track.favorite for track in await _album_tracks(mass, uri, assemble)] == [True]
    assemble.assert_awaited_once()
