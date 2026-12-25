"""Tests for how a user's music sources narrow the single-item read commands."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import ExitStack
from typing import cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import (
    ArtistType,
    ContentType,
    ExternalID,
    MediaType,
    ProviderFeature,
    ProviderSharing,
    ProviderType,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    MediaNotFoundError,
    ProviderUnavailableError,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    AudioFormat,
    MediaItemCollection,
    MediaItemType,
    Playlist,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    Radio,
    SearchResults,
    Track,
    UniqueList,
)

from music_assistant.constants import CONF_PROVIDERS, DB_TABLE_ALBUM_TRACKS
from music_assistant.controllers.music import MusicController
from music_assistant.helpers.collections import get_collection_item_id
from music_assistant.helpers.provider_access import visible_items
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from tests.common import set_music_source_access

from .helpers import ISRC, create_album, create_track

# the owner's Spotify and the member's Tidal; a Spotify account of the member is added
# where a test needs the member's own account of the owner's service
THEIRS = "spotify_theirs"
MINE = "tidal_mine"
MY_SPOTIFY = "spotify_mine"
SHARED_SPOTIFY = "spotify_shared"
OWNER = User(user_id="user-owner", username="owner", role=UserRole.USER)
MEMBER = User(user_id="user-member", username="member", role=UserRole.USER)
GUEST = User(user_id="user-guest", username="guest", role=UserRole.GUEST)


def _provider(instance_id: str) -> MagicMock:
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = instance_id
    provider.domain = instance_id.split("_", maxsplit=1)[0]
    provider.type = ProviderType.MUSIC
    provider.available = True
    provider.is_streaming_provider = True
    provider.supported_features = set()
    provider.get_track = AsyncMock(return_value=create_track(instance_id, "t1"))
    provider.get_track_by_external_id = AsyncMock(return_value=None)
    provider.get_playlist_tracks = AsyncMock(return_value=[])
    return provider


def _mock(music: MusicController, instance_id: str) -> MagicMock:
    """Return the mocked provider instance loaded under the given id."""
    return cast("MagicMock", music.mass._providers[instance_id])


def _add_my_spotify(music: MusicController) -> MagicMock:
    """Give the member an account of the owner's service, loaded after the library was seeded."""
    provider = _provider(MY_SPOTIFY)
    music.mass._providers[MY_SPOTIFY] = provider
    set_music_source_access(
        music.mass,
        {MY_SPOTIFY: ProviderAccess(owner=MEMBER.user_id, sharing=ProviderSharing.PRIVATE)},
    )
    return provider


def _add_shared_spotify(music: MusicController) -> MagicMock:
    """Give the home a shared account of the owner's service."""
    provider = _provider(SHARED_SPOTIFY)
    music.mass._providers[SHARED_SPOTIFY] = provider
    set_music_source_access(music.mass, {SHARED_SPOTIFY: None})
    return provider


@pytest.fixture
async def music(mass_minimal: MusicAssistant) -> AsyncGenerator[MusicController]:
    """Return a music controller whose server has a private source of each of two members."""
    controller = MusicController(mass_minimal)
    mass_minimal.music = controller
    mass_minimal.streams = MagicMock()
    mass_minimal.streams.audio_analysis.delete_audio_analysis = AsyncMock()
    mass_minimal.streams.audio_analysis.get_track_audio_metadata = AsyncMock(return_value=None)
    mass_minimal.streams.audio_analysis.get_tracks_audio_metadata = AsyncMock(
        side_effect=lambda tracks: [None] * len(tracks)
    )
    mass_minimal.metadata = MagicMock()
    # MusicBrainz as the real controller finds it: on the providers this server loaded
    type(mass_minimal.metadata).musicbrainz = PropertyMock(
        side_effect=lambda: mass_minimal.get_provider("musicbrainz")
    )
    mass_minimal.webserver = MagicMock()
    mass_minimal.webserver.auth.get_user = AsyncMock(return_value=None)
    mass_minimal.webserver.auth.list_users = AsyncMock(return_value=[])
    # the minimal server runs no cache database
    mass_minimal.cache.get = AsyncMock(return_value=None)  # type: ignore[method-assign]
    mass_minimal.cache.set = AsyncMock()  # type: ignore[method-assign]
    mass_minimal.cache.delete = AsyncMock()  # type: ignore[method-assign]
    await controller._setup_database()
    mass_minimal._providers = {THEIRS: _provider(THEIRS), MINE: _provider(MINE)}
    set_music_source_access(
        mass_minimal,
        {
            THEIRS: ProviderAccess(owner=OWNER.user_id, sharing=ProviderSharing.PRIVATE),
            MINE: ProviderAccess(owner=MEMBER.user_id, sharing=ProviderSharing.PRIVATE),
        },
    )
    yield controller
    if controller._database:
        await controller._database.close()


def _artist(provider_instance: str, item_id: str) -> Artist:
    return Artist(
        item_id=item_id,
        provider=provider_instance,
        name="Test Artist",
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain=provider_instance.split("_", maxsplit=1)[0],
                provider_instance=provider_instance,
            )
        },
    )


def _as_user(user: User | None) -> ExitStack:
    """Run the enclosed block as the given user (None for an internal caller)."""
    stack = ExitStack()
    for module in ("media.base", "controller"):
        stack.enter_context(
            patch(f"music_assistant.controllers.music.{module}.get_current_user", return_value=user)
        )
    return stack


def _keep_listings(music: MusicController) -> None:
    """Keep what the listings store, like the cache database does."""
    store: dict[tuple[str | None, str], object] = {}

    async def _get(key: str, provider: str | None = None, **_: object) -> object | None:
        return store.get((provider, key))

    async def _set(key: str, data: object, provider: str | None = None, **_: object) -> None:
        store[(provider, key)] = data

    music.mass.cache.get = AsyncMock(side_effect=_get)  # type: ignore[method-assign]
    music.mass.cache.set = AsyncMock(side_effect=_set)  # type: ignore[method-assign]


async def test_resolve_visible_provider(music: MusicController) -> None:
    """A source is served to its owner, swapped for the member's own account, or refused."""
    with _as_user(OWNER):
        assert music.resolve_visible_provider(THEIRS).instance_id == THEIRS
    with _as_user(MEMBER), pytest.raises(InsufficientPermissions):
        music.resolve_visible_provider(THEIRS)
    with _as_user(GUEST), pytest.raises(ProviderUnavailableError):
        music.resolve_visible_provider("unknown")

    # a shared account of the service stands in for the hidden one...
    _add_shared_spotify(music)
    with _as_user(MEMBER):
        assert music.resolve_visible_provider(THEIRS).instance_id == SHARED_SPOTIFY
    # ...the member's own account comes first, although it was loaded after the shared one...
    _add_my_spotify(music)
    with _as_user(MEMBER):
        assert music.resolve_visible_provider(THEIRS).instance_id == MY_SPOTIFY
        # ...unless exactly the hidden account is required
        with pytest.raises(InsufficientPermissions):
            music.resolve_visible_provider(THEIRS, strict=True)
    # an unavailable hidden account is replaced the same way, own account first, also when
    # it is not loaded at all
    _mock(music, THEIRS).available = False
    with _as_user(MEMBER):
        assert music.resolve_visible_provider(THEIRS).instance_id == MY_SPOTIFY
    their_spotify = music.mass._providers.pop(THEIRS)
    music.mass.config.set(f"{CONF_PROVIDERS}/{THEIRS}/domain", "spotify")
    with _as_user(MEMBER):
        assert music.resolve_visible_provider(THEIRS).instance_id == MY_SPOTIFY
    music.mass._providers[THEIRS] = their_spotify
    # a visible source that is not loaded is unavailable, not forbidden
    _mock(music, MINE).available = False
    with _as_user(MEMBER), pytest.raises(ProviderUnavailableError):
        music.resolve_visible_provider(MINE, strict=True)


async def test_get_serves_a_library_item_only_from_a_visible_source(
    music: MusicController,
) -> None:
    """A library item on a hidden source is fetched from the user's own account instead."""
    library_track = await music.tracks.add_item_to_library(create_track(THEIRS, "t1"))
    my_spotify = _add_my_spotify(music)

    with _as_user(OWNER):
        assert (await music.tracks.get("t1", THEIRS)).item_id == library_track.item_id
    with _as_user(MEMBER):
        assert (await music.tracks.get("t1", THEIRS)).provider == MY_SPOTIFY
    my_spotify.get_track.assert_awaited_once_with("t1")
    with _as_user(GUEST), pytest.raises(InsufficientPermissions):
        await music.tracks.get("t1", THEIRS)


async def test_get_does_not_fall_back_to_a_library_item_of_a_hidden_source(
    music: MusicController,
) -> None:
    """When the user's own account misses the id, the hidden library item is not handed out."""
    await music.tracks.add_item_to_library(create_track(THEIRS, "t1"))
    _add_my_spotify(music).get_track.side_effect = MediaNotFoundError("not on this account")

    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await music.tracks.get("t1", THEIRS)


@pytest.mark.parametrize(
    "read",
    [
        pytest.param(lambda music, item_id: music.tracks.get(item_id, "library"), id="get"),
        pytest.param(
            lambda music, item_id: music.get_item(MediaType.TRACK, item_id, "library"), id="item"
        ),
        pytest.param(
            lambda music, item_id: music.get_item_by_uri(f"library://track/{item_id}"),
            id="item_by_uri",
        ),
    ],
)
async def test_library_reads_hide_an_item_of_a_hidden_source(
    music: MusicController, read: Callable[[MusicController, str], Awaitable[object]]
) -> None:
    """A library item whose only source is hidden is not found when read as a library item."""
    library_track = await music.tracks.add_item_to_library(create_track(THEIRS, "t1"))

    with _as_user(OWNER):
        assert await read(music, library_track.item_id) is not None
    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await read(music, library_track.item_id)


async def test_get_library_item_command_hides_items_of_hidden_sources(
    music: MusicController,
) -> None:
    """The library lookup command only hands out an item on one of the user's sources."""
    library_track = await music.tracks.add_item_to_library(create_track(THEIRS, "t1"))
    lookup = music.get_library_item_by_prov_id

    with _as_user(OWNER):
        found = await lookup(MediaType.TRACK, "t1", THEIRS)
        assert found is not None
        assert found.item_id == library_track.item_id
    with _as_user(MEMBER):
        assert await lookup(MediaType.TRACK, "t1", THEIRS) is None
    with _as_user(None):
        assert await lookup(MediaType.TRACK, "t1", THEIRS) is not None


async def test_get_item_by_external_id_skips_a_library_item_of_a_hidden_source(
    music: MusicController,
) -> None:
    """An external id lookup passes over a hidden library item and asks the user's sources."""
    library_track = await music.tracks.add_item_to_library(create_track(THEIRS, "t1"))
    for instance_id in (THEIRS, MINE):
        provider = _mock(music, instance_id)
        provider.supported_features = {ProviderFeature.TRACK_BY_EXTERNAL_ID}
        provider.get_track_by_external_id.return_value = create_track(instance_id, "t2")

    with _as_user(OWNER):
        found = await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC)
        assert found is not None
        assert found.item_id == library_track.item_id
    with _as_user(MEMBER):
        found = await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC)
        assert found is not None
        assert found.provider == MINE
    _mock(music, THEIRS).get_track_by_external_id.assert_not_awaited()


async def test_get_item_by_external_id_takes_the_first_library_item_the_user_may_see(
    music: MusicController,
) -> None:
    """Two library items share an external id; a hidden one does not shadow the visible one."""
    await music.tracks.add_item_to_library(create_track(THEIRS, "t1"))
    mine = await music.tracks.add_item_to_library(
        create_track(MINE, "t2", name="Zz Track", isrc="GBUM71505078")
    )
    # a second row with the same identifier, as a match that was not made leaves behind
    await music.tracks.set_external_ids(mine.item_id, {(ExternalID.ISRC, ISRC)})

    with _as_user(MEMBER):
        found = await music.tracks.get_item_by_external_id(ISRC, ExternalID.ISRC)
    assert found is not None
    assert (found.provider, found.item_id) == ("library", mine.item_id)
    _mock(music, MINE).get_track_by_external_id.assert_not_awaited()


async def test_get_takes_the_first_library_row_the_user_may_see_for_a_provider_id(
    music: MusicController,
) -> None:
    """Two library rows carry the same catalog id; the hidden one does not shadow the other."""
    await music.tracks.add_item_to_library(create_track(THEIRS, "t1"))
    mine = await music.tracks.add_item_to_library(
        create_track(MY_SPOTIFY, "t2", name="Zz Track", isrc="GBUM71505078")
    )
    # a second row with the same catalog id on the member's account, as a missed match leaves
    await music.tracks.set_provider_mappings(
        mine.item_id,
        {ProviderMapping(item_id="t1", provider_domain="spotify", provider_instance=MY_SPOTIFY)},
    )
    _add_my_spotify(music)

    with _as_user(MEMBER):
        found = await music.tracks.get("t1", "spotify")
    assert (found.provider, found.item_id) == ("library", mine.item_id)


async def test_get_collection_needs_a_visible_source(music: MusicController) -> None:
    """A collection whose books are all on hidden sources does not exist for the user."""
    book = Audiobook(
        item_id="b1",
        provider=THEIRS,
        name="Book",
        provider_mappings={
            ProviderMapping(
                item_id="b1", provider_domain="spotify", provider_instance=THEIRS, in_library=True
            )
        },
    )
    book.metadata.collections = UniqueList([MediaItemCollection(title="Saga")])
    await music.audiobooks.add_item_to_library(book)
    collection_id = get_collection_item_id("Saga", MediaType.AUDIOBOOK)

    with _as_user(OWNER):
        assert (await music.audiobooks.get_collection(collection_id)).name == "Saga"
    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await music.audiobooks.get_collection(collection_id)


async def test_playlist_tracks_are_served_by_one_visible_provider(music: MusicController) -> None:
    """Playlist pages come from the resolved visible account; a hidden one is refused."""
    with _as_user(MEMBER), pytest.raises(InsufficientPermissions):
        await music.playlists.tracks("p1", THEIRS)

    my_spotify = _add_my_spotify(music)
    my_spotify.get_playlist_tracks.side_effect = [[create_track(MY_SPOTIFY, "t1")], []]
    with _as_user(MEMBER):
        tracks = await music.playlists.tracks("p1", THEIRS)
    assert [track.item_id for track in tracks] == ["t1"]
    assert my_spotify.get_playlist_tracks.await_count == 2
    _mock(music, THEIRS).get_playlist_tracks.assert_not_awaited()


async def test_sound_effect_of_a_hidden_source_is_not_found(music: MusicController) -> None:
    """A sound effect is only resolved through a music source the user may see."""
    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await music.get_item(MediaType.SOUND_EFFECT, "rain", THEIRS)


async def test_database_is_not_an_alias_of_library(music: MusicController) -> None:
    """The old `database` provider name is an unknown provider, not the library."""
    await music.tracks.add_item_to_library(create_track(THEIRS, "t1"))
    library_item = await music.get_item(MediaType.TRACK, "1", "library")

    with pytest.raises(ProviderUnavailableError):
        await music.get_item(MediaType.TRACK, library_item.item_id, "database")


def _mapping(instance_id: str, item_id: str) -> ProviderMapping:
    return ProviderMapping(
        item_id=item_id,
        provider_domain=instance_id.split("_", maxsplit=1)[0],
        provider_instance=instance_id,
        in_library=True,
    )


async def test_search_asks_only_a_provider_the_user_may_see(music: MusicController) -> None:
    """The search behind version scans is answered by a visible account or not at all."""
    theirs = _mock(music, THEIRS)
    theirs.supported_features = {ProviderFeature.SEARCH}
    theirs.supported_media_types = {MediaType.TRACK}
    theirs.search = AsyncMock(return_value=SearchResults())

    with _as_user(MEMBER):
        assert await music.tracks.search("query", THEIRS) == []
    theirs.search.assert_not_awaited()
    with _as_user(OWNER):
        await music.tracks.search("query", THEIRS)
    theirs.search.assert_awaited_once()


async def test_search_does_not_ask_a_hidden_account_for_an_unavailable_one(
    music: MusicController,
) -> None:
    """The global search skips a service whose only visible account is down."""
    theirs = _mock(music, THEIRS)
    theirs.supported_features = {ProviderFeature.SEARCH}
    theirs.supported_media_types = {MediaType.TRACK}
    theirs.search = AsyncMock(return_value=SearchResults())
    _add_my_spotify(music).available = False

    with _as_user(MEMBER):
        await music.search("query", media_types=[MediaType.TRACK])
    theirs.search.assert_not_awaited()
    with _as_user(OWNER):
        await music.search("query", media_types=[MediaType.TRACK])
    theirs.search.assert_awaited_once()


@pytest.mark.parametrize(
    "listing",
    [
        pytest.param(lambda music: music.albums.tracks("a1", THEIRS), id="album_tracks"),
        pytest.param(lambda music: music.artists.albums("ar1", THEIRS), id="artist_albums"),
        pytest.param(lambda music: music.artists.tracks("ar1", THEIRS), id="artist_tracks"),
        pytest.param(lambda music: music.artists.top_tracks("ar1", THEIRS), id="top_tracks"),
        pytest.param(lambda music: music.artists.top_albums("ar1", THEIRS), id="top_albums"),
        pytest.param(
            lambda music: music.artists.similar_artists("ar1", THEIRS), id="similar_artists"
        ),
        pytest.param(
            lambda music: music.artists.audiobooks("ar1", THEIRS, ArtistType.AUTHOR),
            id="artist_audiobooks",
        ),
        pytest.param(lambda music: music.podcasts.episodes("p1", THEIRS), id="podcast_episodes"),
        pytest.param(lambda music: music.podcasts.episode("e1", THEIRS), id="podcast_episode"),
        pytest.param(
            lambda music: music.podcasts.episode_transcript("e1", THEIRS),
            id="podcast_episode_transcript",
        ),
    ],
)
async def test_provider_listings_refuse_a_hidden_source(
    music: MusicController, listing: Callable[[MusicController], Awaitable[object]]
) -> None:
    """A listing asked of a source the user may not see is refused, not served empty."""
    with _as_user(MEMBER), pytest.raises(InsufficientPermissions):
        await listing(music)
    assert not _mock(music, THEIRS).method_calls


async def test_album_tracks_come_from_the_resolved_visible_account(
    music: MusicController,
) -> None:
    """The member's own account serves the tracks, and the album they are backfilled from."""
    my_spotify = _add_my_spotify(music)
    my_spotify.get_album_tracks = AsyncMock(return_value=[create_track(MY_SPOTIFY, "t1")])
    my_spotify.get_album = AsyncMock(
        return_value=Album(item_id="a1", provider=MY_SPOTIFY, name="Album", provider_mappings=set())
    )

    with _as_user(MEMBER):
        tracks = await music.albums.tracks("a1", THEIRS)

    assert [track.item_id for track in tracks] == ["t1"]
    assert tracks[0].album is not None
    my_spotify.get_album_tracks.assert_awaited_once_with("a1")
    my_spotify.get_album.assert_awaited_once_with("a1")
    _mock(music, THEIRS).get_album_tracks.assert_not_called()


async def test_album_tracks_are_not_backfilled_from_another_account(
    music: MusicController,
) -> None:
    """An account dropping mid-request does not hand the album backfill to another account."""
    shared_spotify = _add_shared_spotify(music)
    my_spotify = _add_my_spotify(music)

    async def _list_and_drop(*_: object) -> list[Track]:
        my_spotify.available = False
        return [create_track(MY_SPOTIFY, "t1")]

    my_spotify.get_album_tracks = AsyncMock(side_effect=_list_and_drop)

    with _as_user(MEMBER), pytest.raises(ProviderUnavailableError):
        await music.albums.tracks("a1", THEIRS)

    shared_spotify.get_album.assert_not_called()


async def test_album_tracks_of_an_account_dropping_before_the_fill_are_not_cached(
    music: MusicController,
) -> None:
    """An account dropping between its resolution and the fill raises, not an empty listing."""
    my_spotify = _add_my_spotify(music)

    async def _read_and_drop(*_: object, **__: object) -> None:
        my_spotify.available = False

    music.mass.cache.get = AsyncMock(side_effect=_read_and_drop)  # type: ignore[method-assign]

    with _as_user(MEMBER), pytest.raises(ProviderUnavailableError):
        await music.albums.tracks("a1", THEIRS)

    music.mass.cache.set.assert_not_called()  # type: ignore[attr-defined]


async def test_album_tracks_of_a_hidden_library_album_come_from_the_users_account(
    music: MusicController,
) -> None:
    """A library album held only by a hidden account does not turn the listing empty."""
    await music.albums.add_item_to_library(create_album(THEIRS, "a1"))
    my_spotify = _add_my_spotify(music)
    my_spotify.get_album_tracks = AsyncMock(return_value=[create_track(MY_SPOTIFY, "t1")])
    my_spotify.get_album = AsyncMock(return_value=create_album(MY_SPOTIFY, "a1"))

    with _as_user(MEMBER):
        tracks = await music.albums.tracks("a1", THEIRS)

    assert [track.item_id for track in tracks] == ["t1"]


async def test_library_album_tracks_of_a_hidden_album_are_not_found(
    music: MusicController,
) -> None:
    """Reading the tracks of a library album held only by a hidden source is a miss."""
    library_album = await music.albums.add_item_to_library(create_album(THEIRS, "a1"))
    track = create_track(THEIRS, "t1")
    track.album = library_album
    library_track = await music.tracks.add_item_to_library(track)

    with _as_user(OWNER):
        tracks = await music.albums.tracks(library_album.item_id, "library", in_library_only=True)
    assert [item.item_id for item in tracks] == [library_track.item_id]
    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await music.albums.tracks(library_album.item_id, "library")


@pytest.mark.parametrize(
    "listing",
    [
        pytest.param(lambda music, db_id: music.artists.tracks(db_id, "library"), id="tracks"),
        pytest.param(lambda music, db_id: music.artists.albums(db_id, "library"), id="albums"),
        pytest.param(
            lambda music, db_id: music.artists.appears_on(db_id, "library"), id="appears_on"
        ),
        pytest.param(
            lambda music, db_id: music.artists.discography(db_id, "library"), id="discography"
        ),
        pytest.param(
            lambda music, db_id: music.artists.top_tracks(db_id, "library"), id="top_tracks"
        ),
        pytest.param(
            lambda music, db_id: music.artists.top_albums(db_id, "library"), id="top_albums"
        ),
        pytest.param(
            lambda music, db_id: music.artists.similar_artists(db_id, "library"),
            id="similar_artists",
        ),
        pytest.param(
            lambda music, db_id: music.artists.audiobooks(db_id, "library", ArtistType.AUTHOR),
            id="audiobooks",
        ),
    ],
)
async def test_library_listings_of_a_hidden_artist_are_not_found(
    music: MusicController, listing: Callable[[MusicController, str], Awaitable[list[object]]]
) -> None:
    """Listing a library artist held only by a hidden source is a miss, not an empty list."""
    library_artist = await music.artists.add_item_to_library(_artist(THEIRS, "ar1"))

    with _as_user(OWNER):
        assert await listing(music, library_artist.item_id) == []
    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await listing(music, library_artist.item_id)


async def test_library_album_tracks_are_not_kept_while_the_users_account_is_down(
    music: MusicController,
) -> None:
    """A hidden account standing in for the user's own one does not complete the listing."""
    my_spotify = _add_my_spotify(music)
    library_album = await music.albums.add_item_to_library(create_album(MY_SPOTIFY, "a1"))
    my_spotify.available = False

    with _as_user(MEMBER):
        assert await music.albums.tracks(library_album.item_id, "library") == []

    _mock(music, THEIRS).get_album_tracks.assert_not_called()
    music.mass.cache.set.assert_not_awaited()  # type: ignore[attr-defined]


async def test_episodes_of_a_hidden_library_podcast_are_not_found(
    music: MusicController,
) -> None:
    """Listing the episodes of a library podcast held only by a hidden source is a plain miss."""
    library_podcast = await music.podcasts.add_item_to_library(
        Podcast(
            item_id="p1",
            provider=THEIRS,
            name="Hidden Feed",
            provider_mappings={_mapping(THEIRS, "p1")},
        )
    )

    async def _episodes(_: str) -> AsyncGenerator[PodcastEpisode]:
        yield PodcastEpisode(
            item_id="e1",
            provider=THEIRS,
            name="Episode",
            provider_mappings={_mapping(THEIRS, "e1")},
            podcast=library_podcast,
            position=1,
        )

    _mock(music, THEIRS).get_podcast_episodes = _episodes

    with _as_user(OWNER):
        episodes = await music.podcasts.episodes(library_podcast.item_id, "library")
    assert [episode.item_id for episode in episodes] == ["e1"]
    with _as_user(MEMBER), pytest.raises(MediaNotFoundError) as excinfo:
        await music.podcasts.episodes(library_podcast.item_id, "library")
    # the miss names neither the podcast nor its sources
    assert "Hidden Feed" not in str(excinfo.value)


@pytest.mark.parametrize(
    "listing",
    [
        pytest.param(lambda music, prov: music.artists.top_tracks("ar1", prov), id="top_tracks"),
        pytest.param(lambda music, prov: music.artists.top_albums("ar1", prov), id="top_albums"),
        pytest.param(
            lambda music, prov: music.artists.similar_artists("ar1", prov), id="similar_artists"
        ),
    ],
)
async def test_provider_listings_keep_the_served_item_over_a_hidden_library_copy(
    music: MusicController,
    listing: Callable[[MusicController, str], Awaitable[Sequence[MediaItemType]]],
) -> None:
    """A library copy held only by a hidden account is not swapped in for the served item."""
    await music.tracks.add_item_to_library(create_track(THEIRS, "t1"))
    await music.albums.add_item_to_library(create_album(THEIRS, "a1"))
    await music.artists.add_item_to_library(_artist(THEIRS, "ar2"))
    for account in (_add_my_spotify(music), _mock(music, THEIRS)):
        # a streaming provider stamps its domain on the items it serves
        account.get_artist_toptracks = AsyncMock(return_value=[create_track("spotify", "t1")])
        account.get_artist_topalbums = AsyncMock(return_value=[create_album("spotify", "a1")])
        account.get_similar_artists = AsyncMock(return_value=[_artist("spotify", "ar2")])

    with _as_user(MEMBER):
        assert [item.provider for item in await listing(music, MY_SPOTIFY)] == ["spotify"]
    with _as_user(OWNER):
        assert [item.provider for item in await listing(music, THEIRS)] == ["library"]


@pytest.mark.parametrize(
    ("listing", "provider_method", "create_item"),
    [
        pytest.param(
            lambda music: music.artists.top_tracks("ar1", SHARED_SPOTIFY),
            "get_artist_toptracks",
            create_track,
            id="top_tracks",
        ),
        pytest.param(
            lambda music: music.artists.top_albums("ar1", SHARED_SPOTIFY),
            "get_artist_topalbums",
            create_album,
            id="top_albums",
        ),
        pytest.param(
            lambda music: music.artists.similar_artists("ar1", SHARED_SPOTIFY),
            "get_similar_artists",
            _artist,
            id="similar_artists",
        ),
    ],
)
async def test_provider_listings_are_kept_per_users_sources(
    music: MusicController,
    listing: Callable[[MusicController], Awaitable[Sequence[MediaItemType]]],
    provider_method: str,
    create_item: Callable[[str, str], MediaItemType],
) -> None:
    """A listing assembled for one user is not served to a user with other sources."""
    _keep_listings(music)
    shared_spotify = _add_shared_spotify(music)
    setattr(
        shared_spotify, provider_method, AsyncMock(return_value=[create_item(SHARED_SPOTIFY, "i1")])
    )

    with _as_user(OWNER):
        assert [item.item_id for item in await listing(music)] == ["i1"]
    setattr(
        shared_spotify, provider_method, AsyncMock(return_value=[create_item(SHARED_SPOTIFY, "i2")])
    )
    with _as_user(MEMBER):
        assert [item.item_id for item in await listing(music)] == ["i2"]


async def test_similar_tracks_skip_a_mapping_on_a_hidden_source(music: MusicController) -> None:
    """Only the mappings on the user's sources are asked, whatever listing another user kept."""
    _keep_listings(music)
    # the owner sees the member's source too, so the listing is complete for them and kept
    set_music_source_access(
        music.mass, {MINE: ProviderAccess(owner=MEMBER.user_id, sharing=ProviderSharing.MEMBERS)}
    )
    track = create_track(THEIRS, "t1")
    # the better quality puts the (hidden) mapping first in line to be asked
    next(iter(track.provider_mappings)).audio_format = AudioFormat(
        content_type=ContentType.FLAC, sample_rate=96000, bit_depth=24
    )
    track.provider_mappings.add(_mapping(MINE, "t1-mine"))
    library_track = await music.tracks.add_item_to_library(track)
    for instance_id in (THEIRS, MINE):
        provider = _mock(music, instance_id)
        provider.get_similar_tracks = AsyncMock(return_value=[create_track(instance_id, "s1")])
    _mock(music, THEIRS).supported_features = {ProviderFeature.SIMILAR_TRACKS}

    with _as_user(OWNER):
        similar = await music.tracks.similar_tracks(library_track.item_id, "library")
    assert [item.provider for item in similar] == [THEIRS]

    _mock(music, MINE).supported_features = {ProviderFeature.SIMILAR_TRACKS}
    with _as_user(MEMBER):
        # the hidden mapping is no gap in the member's listing: it is complete, kept, and the
        # second read is served from the cache
        for _ in range(2):
            similar = await music.tracks.similar_tracks(library_track.item_id, "library")
            assert [item.provider for item in similar] == [MINE]
    _mock(music, THEIRS).get_similar_tracks.assert_awaited_once()
    _mock(music, MINE).get_similar_tracks.assert_awaited_once()


async def test_export_radios_lists_only_the_users_sources(music: MusicController) -> None:
    """The radio export carries the stations of the user's sources only."""
    for instance_id, name in ((THEIRS, "Their Station"), (MINE, "My Station")):
        await music.radio.add_item_to_library(
            Radio(
                item_id=f"r-{instance_id}",
                provider=instance_id,
                name=name,
                provider_mappings={_mapping(instance_id, f"r-{instance_id}")},
            )
        )

    with _as_user(MEMBER):
        export = await music.radio.export_radios()

    assert "My Station" in export
    assert "Their Station" not in export


async def test_library_artist_types_follow_the_users_sources(music: MusicController) -> None:
    """The artist types listed are those of artists on the user's sources."""
    await music.artists.add_item_to_library(
        Artist(
            item_id="au1",
            provider=THEIRS,
            name="Author",
            artist_type=ArtistType.AUTHOR,
            provider_mappings={_mapping(THEIRS, "au1")},
        )
    )

    with _as_user(OWNER):
        assert await music.artists.get_library_artist_types() == [ArtistType.AUTHOR]
    with _as_user(MEMBER):
        assert await music.artists.get_library_artist_types() == []


async def test_a_library_track_only_carries_an_album_on_the_users_sources(
    music: MusicController,
) -> None:
    """An album only on hidden sources is left off a library track and out of its albums."""
    track = create_track(THEIRS, "t1")
    track.provider_mappings.add(_mapping(MINE, "t1-mine"))
    library_track = await music.tracks.add_item_to_library(track)
    album = await music.albums.add_item_to_library(
        Album(
            item_id="a1", provider=THEIRS, name="Album", provider_mappings={_mapping(THEIRS, "a1")}
        )
    )
    await music.database.insert(
        DB_TABLE_ALBUM_TRACKS,
        {
            "track_id": int(library_track.item_id),
            "album_id": int(album.item_id),
            "disc_number": 1,
            "track_number": 1,
        },
    )

    with _as_user(OWNER):
        read = await music.tracks.get(library_track.item_id, "library")
        assert read.album is not None
        assert read.album.item_id == album.item_id
        assert await music.tracks.get_library_track_albums(library_track.item_id) == [album]
    with _as_user(MEMBER):
        # read by its library id, and by the id on the member's own source
        assert (await music.tracks.get(library_track.item_id, "library")).album is None
        assert (await music.tracks.get("t1-mine", MINE)).album is None
        assert await music.tracks.get_library_track_albums(library_track.item_id) == []


async def test_a_library_playlist_on_hidden_sources_is_a_plain_miss(music: MusicController) -> None:
    """A household playlist held only by a hidden source is not found, and its name not told."""
    playlist = await music.playlists.add_item_to_library(
        Playlist(
            item_id="p1",
            provider=THEIRS,
            name="Secret Mixtape",
            provider_mappings={_mapping(THEIRS, "p1")},
        )
    )

    with _as_user(OWNER):
        assert await music.playlists.tracks(playlist.item_id, "library") == []
    with _as_user(MEMBER), pytest.raises(MediaNotFoundError) as err:
        await music.playlists.tracks(playlist.item_id, "library")
    assert "Secret Mixtape" not in str(err.value)
    with _as_user(MEMBER), pytest.raises(MediaNotFoundError):
        await music.playlists.export_playlist(playlist.item_id)


async def test_visible_items_keep_a_library_item_only_on_its_own_accounts(
    music: MusicController,
) -> None:
    """The user's own account stands in for a hidden one for a provider item, not a library one."""
    library_track = await music.tracks.add_item_to_library(create_track(THEIRS, "t1"))
    provider_track = create_track(THEIRS, "t2")
    _add_my_spotify(music)

    assert visible_items(music.mass, [library_track, provider_track], OWNER) == [
        library_track,
        provider_track,
    ]
    (visible,) = visible_items(music.mass, [library_track, provider_track], MEMBER)
    assert visible.uri == "spotify_mine://track/t2"


@pytest.mark.parametrize(
    "item",
    [_artist(THEIRS, "a1"), create_album(THEIRS, "al1"), create_track(THEIRS, "t1")],
    ids=lambda item: item.media_type.value,
)
async def test_visible_items_address_an_item_on_the_users_own_account(
    music: MusicController, item: Artist | Album | Track
) -> None:
    """An item another member's private account listed is handed out on the user's own one."""
    next(iter(item.provider_mappings)).in_library = True
    before = item.to_dict()
    _add_shared_spotify(music)
    _add_my_spotify(music)
    assert not music.is_item_playable_for_user(item, MEMBER)

    (visible,) = visible_items(music.mass, [item], MEMBER)

    assert music.is_item_playable_for_user(visible, MEMBER)
    assert visible.provider == MY_SPOTIFY
    assert visible.uri == f"{MY_SPOTIFY}://{item.media_type.value}/{item.item_id}"
    (mapping,) = visible.provider_mappings
    assert (mapping.provider_instance, mapping.item_id) == (MY_SPOTIFY, item.item_id)
    # it says nothing about the library of the user's own account
    assert mapping.in_library is None
    # the listing is shared by all users, so the item in it stays what it is
    assert item.to_dict() == before
    assert visible_items(music.mass, [item], OWNER)[0] is item


async def test_visible_items_address_an_item_on_a_shared_account(music: MusicController) -> None:
    """A shared account serves a user who has none of their own."""
    track = create_track(THEIRS, "t1")
    assert visible_items(music.mass, [track], MEMBER) == []
    _add_shared_spotify(music)

    (visible,) = visible_items(music.mass, [track], MEMBER)

    assert visible.provider == SHARED_SPOTIFY
    assert music.is_item_playable_for_user(visible, MEMBER)


async def test_visible_items_leave_other_items_as_they_are(music: MusicController) -> None:
    """A library item, a playlist and an item on a source of the user are handed out untouched."""
    track = create_track(THEIRS, "t1")
    track.provider_mappings.add(_mapping(MINE, "t1-mine"))
    library_track = await music.tracks.add_item_to_library(track)
    playlist = Playlist(
        item_id="p1", provider=THEIRS, name="Mix", provider_mappings={_mapping(THEIRS, "p1")}
    )
    own_track = create_track(MINE, "t2")
    _add_my_spotify(music)
    items = [library_track, playlist, own_track]

    visible = visible_items(music.mass, items, MEMBER)

    assert [id(item) for item in visible] == [id(item) for item in items]


async def test_a_nested_item_of_a_hidden_account_opens_on_the_users_own_account(
    music: MusicController,
) -> None:
    """The artist of a listed track, still named on the hidden account, opens for the user."""
    _add_my_spotify(music).get_artist = AsyncMock(
        side_effect=lambda item_id: _artist(MY_SPOTIFY, item_id)
    )
    (track,) = visible_items(music.mass, [create_track(THEIRS, "t1")], MEMBER)

    with _as_user(MEMBER):
        artist = await music.artists.get(track.artists[0].item_id, track.artists[0].provider)

    assert artist.provider == MY_SPOTIFY
    assert music.is_item_playable_for_user(artist, MEMBER)
