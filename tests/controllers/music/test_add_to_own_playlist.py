"""Tests for adding items of a music service to a playlist of Music Assistant itself."""

from __future__ import annotations

import asyncio
import gc
import weakref
from copy import deepcopy
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import (
    ImageType,
    MediaType,
    ProviderFeature,
    ProviderSharing,
    ProviderType,
    TaskStatus,
)
from music_assistant_models.errors import (
    InvalidProviderURI,
    MediaNotFoundError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.media_items import (
    Album,
    ItemMapping,
    MediaItemImage,
    Playlist,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import CONF_PROVIDERS, EXTERNAL_ID_PROVIDER
from music_assistant.controllers.player_queues.helpers import (
    build_queue_item,
    media_item_with_image,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)
from music_assistant.helpers.playlists import (
    PlaylistItem,
    generate_m3u,
    media_item_to_playlist_item,
    parse_m3u,
)
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.plugin import PluginProvider
from music_assistant.providers.builtin import BuiltinProvider
from tests.common import set_music_source_access

from .helpers import create_track

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.background_task import BackgroundTask

    from music_assistant.constants import PlaylistPlayableItem
    from music_assistant.mass import MusicAssistant

SERVICE = "spotify_1"
SOURCE_PLAYLIST = f"{SERVICE}://playlist/source"
SOURCE_ALBUM = f"{SERVICE}://album/source"
MEMBER = User(user_id="user-member", username="member", role=UserRole.USER)
OTHER_MEMBER = User(user_id="user-other", username="other", role=UserRole.USER)


class _Service(MusicProvider):
    """Music service that lists the same tracks as a playlist and as an album."""

    def __init__(self, mass: MusicAssistant, *track_ids: str) -> None:
        """
        Initialize the stub service.

        :param mass: The MusicAssistant instance.
        :param track_ids: The ids of the tracks the playlist and the album list, in order.
        """
        super().__init__(
            mass,
            MagicMock(domain="spotify", type=ProviderType.MUSIC),
            MagicMock(instance_id=SERVICE, get_value=MagicMock(return_value="GLOBAL")),
            {ProviderFeature.LIBRARY_PLAYLISTS},
        )
        self.available = True
        self.initialized.set()
        self.tracks = [_track(track_id) for track_id in track_ids]
        # the ids the service was asked the details of, one by one
        self.lookups: list[str] = []
        # the lookup of one of these ids raises the error, or waits when it is None
        self.lookup_errors: dict[str, Exception | None] = {}
        # the pages of the playlist the service was asked for
        self.listed_pages: list[int] = []
        # listing this page of the playlist raises the error
        self.listing_error: Exception | None = None
        self.failing_page = 0

    async def get_track(self, prov_track_id: str) -> Track:
        """Return the details of one track, noting the request."""
        self.lookups.append(prov_track_id)
        if prov_track_id in self.lookup_errors:
            if error := self.lookup_errors[prov_track_id]:
                raise error
            await asyncio.Event().wait()
        return _track(prov_track_id)

    async def get_playlist(self, prov_playlist_id: str) -> Any:
        """Return no details."""
        raise MediaNotFoundError(prov_playlist_id)

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Any]:
        """Return all tracks as the first page."""
        self.listed_pages.append(page)
        if self.listing_error and page == self.failing_page:
            raise self.listing_error
        return [] if page else list(self.tracks)

    async def get_album(self, prov_album_id: str) -> Album:
        """Return the album."""
        return Album(
            item_id=prov_album_id,
            provider=SERVICE,
            name="Album",
            provider_mappings={
                ProviderMapping(
                    item_id=prov_album_id, provider_domain="spotify", provider_instance=SERVICE
                )
            },
        )

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Return all tracks."""
        return list(self.tracks)


class _Plugin(PluginProvider):
    """Plugin that composes a playlist of a service's tracks."""

    def __init__(self, mass: MusicAssistant, tracks: list[Track]) -> None:
        """
        Initialize the stub plugin.

        :param mass: The MusicAssistant instance.
        :param tracks: The tracks the playlist lists, in order.
        """
        super().__init__(
            mass,
            MagicMock(domain="plugin", type=ProviderType.PLUGIN),
            MagicMock(instance_id="plugin", get_value=MagicMock(return_value="GLOBAL")),
            set(),
        )
        self.available = True
        self.initialized.set()
        self.tracks = tracks
        # the users the playlist was composed for, one per time
        self.composed_for: list[User | None] = []

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Return the playlist."""
        return Playlist(
            item_id=prov_playlist_id,
            provider="plugin",
            name="Composed",
            provider_mappings={
                ProviderMapping(
                    item_id=prov_playlist_id, provider_domain="plugin", provider_instance="plugin"
                )
            },
        )

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Return all tracks as the first page."""
        if page:
            return []
        self.composed_for.append(get_current_user())
        return list(self.tracks)


@pytest.fixture(name="mass")
def mass_fixture(music_mass_with_audio_analysis: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance with a cache store and the stored audio analysis."""
    return music_mass_with_audio_analysis


@pytest.fixture(name="builtin")
async def builtin_fixture(mass: MusicAssistant) -> BuiltinProvider:
    """Load the provider of Music Assistant's own playlists, keeping its files on disk."""
    provider = BuiltinProvider(
        mass,
        MagicMock(domain="builtin", type=ProviderType.MUSIC),
        MagicMock(instance_id="builtin", get_value=MagicMock(return_value="GLOBAL")),
        {
            ProviderFeature.PLAYLIST_CREATE,
            ProviderFeature.PLAYLIST_CREATE_MIXED,
            ProviderFeature.PLAYLIST_TRACKS_EDIT,
        },
    )
    provider.available = True
    provider.initialized.set()
    with patch.object(provider, "_migrate_playlists", AsyncMock()):
        await provider.loaded_in_mass()
    mass._providers["builtin"] = provider
    return provider


def _track(track_id: str, instance: str = SERVICE) -> Track:
    track = create_track(instance, track_id, name=f"Song {track_id}")
    track.album = ItemMapping(
        media_type=MediaType.ALBUM, item_id="a1", provider=instance, name="Album", year=1999
    )
    return track


def _track_with_album(track_id: str, image_on: str) -> Track:
    """
    Return a track with full details of its artist and album.

    :param track_id: The id of the track.
    :param image_on: What the image is on, "track" or "album".
    """
    track = _track(track_id)
    track.album = Album(
        item_id="a1",
        provider=SERVICE,
        name="Album",
        year=1999,
        provider_mappings={
            ProviderMapping(item_id="a1", provider_domain="spotify", provider_instance=SERVICE)
        },
    )
    image = MediaItemImage(
        type=ImageType.THUMB,
        path=f"https://img.example/{track_id}.jpg",
        provider=SERVICE,
        remotely_accessible=True,
    )
    owner = track if image_on == "track" else track.album
    owner.metadata.images = UniqueList([image])
    return track


def _stored(entry: PlaylistItem) -> PlaylistItem:
    """Return a playlist entry as it is read back from its file."""
    (stored,) = parse_m3u(generate_m3u("Mine", [entry]))
    return stored


def _service(mass: MusicAssistant, *track_ids: str) -> _Service:
    """Load a service that lists the given tracks."""
    service = _Service(mass, *track_ids)
    mass._providers[SERVICE] = service
    return service


def _uris(*track_ids: str) -> list[str]:
    return [f"{SERVICE}://track/{track_id}" for track_id in track_ids]


async def _target(mass: MusicAssistant, builtin: BuiltinProvider) -> tuple[str, str]:
    """Create an empty playlist and return its library id and its id on the provider."""
    playlist = await builtin.create_playlist("Mine", {MediaType.TRACK})
    added = await mass.music.playlists.add_item_to_library(playlist)
    return added.item_id, playlist.item_id


async def _entries(builtin: BuiltinProvider, playlist_id: str) -> list[PlaylistItem]:
    """Return the entries stored for a playlist."""
    return parse_m3u(await builtin._read_m3u_file(playlist_id))


async def _names(builtin: BuiltinProvider, playlist_id: str) -> list[str]:
    """Return the names of the entries stored for a playlist."""
    return [(entry.metadata or {})["name"] for entry in await _entries(builtin, playlist_id)]


async def _wait_for(condition: Callable[[], bool]) -> None:
    """Wait until the condition holds."""
    for _ in range(300):
        if condition():
            return
        await asyncio.sleep(0.01)
    pytest.fail("condition was never met")


async def _finished(mass: MusicAssistant, task: BackgroundTask) -> BackgroundTask:
    """Return the task once it is done, whatever its outcome."""
    await _wait_for(
        lambda: mass.tasks.get_task(task.id).status not in (TaskStatus.PENDING, TaskStatus.RUNNING)
    )
    return mass.tasks.get_task(task.id)


async def test_a_whole_playlist_looks_up_no_song(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """The songs of a playlist are saved as it lists them."""
    service = _service(mass, "t1", "t2", "t3")
    db_id, playlist_id = await _target(mass, builtin)

    task = await _finished(
        mass, await mass.music.playlists.add_playlist_tracks(db_id, [SOURCE_PLAYLIST])
    )

    assert task.status == TaskStatus.SUCCESS
    assert service.lookups == []
    entries = await _entries(builtin, playlist_id)
    assert [entry.path for entry in entries] == [f"spotify://track/t{x}" for x in (1, 2, 3)]
    assert entries[0].title == "Test Artist - Song t1"
    assert entries[0].providers[0].instance_id == SERVICE


async def test_a_selection_from_its_playlist_looks_up_no_song(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """Songs picked from a playlist are saved as it lists them, in the order picked."""
    service = _service(mass, "t1", "t2", "t3")
    db_id, playlist_id = await _target(mass, builtin)

    await _finished(
        mass,
        await mass.music.playlists.add_playlist_tracks(
            db_id, _uris("t3", "t1"), parent_uri=SOURCE_PLAYLIST
        ),
    )

    assert service.lookups == []
    assert await _names(builtin, playlist_id) == ["Song t3", "Song t1"]


@pytest.mark.parametrize(
    ("uris", "parent_uri"),
    [([SOURCE_ALBUM], None), (_uris("t1", "t2"), SOURCE_ALBUM)],
    ids=["whole album", "selection"],
)
async def test_the_songs_of_an_album_are_looked_up(
    mass: MusicAssistant, builtin: BuiltinProvider, uris: list[str], parent_uri: str | None
) -> None:
    """An album can list its songs without their ISRC, so their full details are saved."""
    service = _service(mass, "t1", "t2")
    db_id, playlist_id = await _target(mass, builtin)

    await _finished(
        mass, await mass.music.playlists.add_playlist_tracks(db_id, uris, parent_uri=parent_uri)
    )

    assert service.lookups == ["t1", "t2"]
    assert await _names(builtin, playlist_id) == ["Song t1", "Song t2"]


async def test_a_selection_from_an_opened_playlist_does_not_list_it_again(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """The listing the songs were picked from is used while Music Assistant still has it."""
    service = _service(mass, "t1", "t2", "t3")
    # a playlist that is known not to be dynamic is kept
    service.get_playlist = AsyncMock(  # type: ignore[method-assign]
        return_value=Playlist(
            item_id="source",
            provider=SERVICE,
            name="Source",
            provider_mappings={
                ProviderMapping(
                    item_id="source", provider_domain="spotify", provider_instance=SERVICE
                )
            },
        )
    )
    await mass.music.playlists.tracks("source", SERVICE)
    service.listed_pages.clear()
    db_id, playlist_id = await _target(mass, builtin)

    await _finished(
        mass,
        await mass.music.playlists.add_playlist_tracks(
            db_id, _uris("t3", "t1"), parent_uri=SOURCE_PLAYLIST
        ),
    )

    assert service.listed_pages == []
    assert service.lookups == []
    assert await _names(builtin, playlist_id) == ["Song t3", "Song t1"]


@pytest.mark.parametrize(
    ("opened_by", "composed_for"),
    [(MEMBER, [MEMBER]), (OTHER_MEMBER, [OTHER_MEMBER, MEMBER])],
    ids=["same user", "another user"],
)
async def test_a_selection_from_an_opened_playlist_of_a_plugin(
    mass: MusicAssistant,
    builtin: BuiltinProvider,
    opened_by: User,
    composed_for: list[User],
) -> None:
    """A plugin composes the playlist again only for a user that did not open it."""
    service = _service(mass, "t1", "t2", "t3")
    plugin = mass._providers["plugin"] = _Plugin(mass, service.tracks)
    with user_auth_context(opened_by):
        await mass.music.playlists.tracks("source", "plugin")
    db_id, playlist_id = await _target(mass, builtin)

    with patch.object(mass.webserver.auth, "get_user", AsyncMock(return_value=MEMBER)):
        await asyncio.create_task(
            mass.music.playlists._handle_add_playlist_tracks(
                db_id, _uris("t3", "t1"), MEMBER.user_id, "plugin://playlist/source"
            )
        )

    assert plugin.composed_for == composed_for
    assert service.lookups == []
    assert await _names(builtin, playlist_id) == ["Song t3", "Song t1"]


async def test_a_song_its_parent_does_not_list_is_looked_up(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """Only the song that is missing from the listing of the parent is looked up."""
    service = _service(mass, "t1", "t2")
    db_id, playlist_id = await _target(mass, builtin)

    await _finished(
        mass,
        await mass.music.playlists.add_playlist_tracks(
            db_id, _uris("t1", "gone", "t2"), parent_uri=SOURCE_PLAYLIST
        ),
    )

    assert service.lookups == ["gone"]
    assert await _names(builtin, playlist_id) == ["Song t1", "Song gone", "Song t2"]


async def test_songs_are_looked_up_when_their_parent_can_not_be_listed(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """A parent that can not be listed does not stop its songs from being added."""
    service = _service(mass, "t1", "t2")
    service.listing_error = MediaNotFoundError("no such playlist")
    db_id, playlist_id = await _target(mass, builtin)

    task = await _finished(
        mass,
        await mass.music.playlists.add_playlist_tracks(
            db_id, _uris("t1", "t2"), parent_uri=SOURCE_PLAYLIST
        ),
    )

    assert task.status == TaskStatus.SUCCESS
    assert service.lookups == ["t1", "t2"]
    assert await _names(builtin, playlist_id) == ["Song t1", "Song t2"]


@pytest.mark.parametrize(
    "error",
    [
        RetriesExhausted("asks to wait"),
        ResourceTemporarilyUnavailable("busy"),
        TimeoutError("slow"),
    ],
    ids=["retries exhausted", "busy", "timeout"],
)
@pytest.mark.parametrize("page", [0, 1], ids=["first page", "second page"])
async def test_no_song_is_looked_up_while_the_service_can_not_answer(
    mass: MusicAssistant, builtin: BuiltinProvider, error: Exception, page: int
) -> None:
    """A service that fails to list the parent for now is not asked for each of its songs."""
    service = _service(mass, "t1", "t2")
    service.listing_error = error
    service.failing_page = page
    db_id, playlist_id = await _target(mass, builtin)

    task = await _finished(
        mass,
        await mass.music.playlists.add_playlist_tracks(
            db_id, _uris("t1", "t3"), parent_uri=SOURCE_PLAYLIST
        ),
    )

    assert task.status == TaskStatus.FAILED
    assert service.lookups == []
    assert await _entries(builtin, playlist_id) == []


@pytest.mark.parametrize("parent_uri", ["no uri", f"{SOURCE_PLAYLIST}\nx"])
async def test_an_invalid_parent_uri_is_refused(
    mass: MusicAssistant, builtin: BuiltinProvider, parent_uri: str
) -> None:
    """The parent uri is validated like the uris of the items."""
    _service(mass, "t1", "t2")
    db_id, _ = await _target(mass, builtin)

    with pytest.raises(InvalidProviderURI):
        await mass.music.playlists._handle_add_playlist_tracks(
            db_id, _uris("t1", "t2"), None, parent_uri
        )


@pytest.mark.parametrize("image_on", ["track", "album"])
async def test_the_songs_of_a_queue_are_saved_as_a_lookup_would_save_them(
    mass: MusicAssistant, builtin: BuiltinProvider, image_on: str
) -> None:
    """Songs on a queue are not looked up, and their entries miss nothing."""
    service = _service(mass)
    await mass._update_available_providers_cache()
    # as the service returns it, before the queue drops what it does not need
    full_track = _track_with_album("t1", image_on)
    queued = [
        media_item_with_image(build_queue_item("queue", deepcopy(track), userid=None))
        for track in (full_track, _track("t2"), full_track)
    ]
    db_id, playlist_id = await _target(mass, builtin)

    task = await _finished(
        mass,
        await mass.music.playlists.add_playlist_items(
            db_id, cast("list[PlaylistPlayableItem]", queued)
        ),
    )

    assert task.status == TaskStatus.SUCCESS
    assert service.lookups == []
    entries = await _entries(builtin, playlist_id)
    assert await _names(builtin, playlist_id) == ["Song t1", "Song t2"]
    assert entries[0].images
    assert entries[0] == _stored(media_item_to_playlist_item(full_track))


async def test_a_finished_add_does_not_hold_on_to_its_songs(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """The songs handed over are let go once they are added, though the task stays listed."""
    _service(mass)
    track = _track("t1")
    song = weakref.ref(track)
    db_id, _ = await _target(mass, builtin)

    task = await _finished(mass, await mass.music.playlists.add_playlist_items(db_id, [track]))
    del track
    gc.collect()

    assert mass.tasks.get_task(task.id).status == TaskStatus.SUCCESS
    assert song() is None


@pytest.mark.parametrize("lacks", ["isrc", "album on the service"])
async def test_a_song_of_a_queue_without_all_its_details_is_looked_up(
    mass: MusicAssistant, builtin: BuiltinProvider, lacks: str
) -> None:
    """A song listed without its ISRC, or by an album of the library, is saved in full."""
    service = _service(mass)
    track = _track("t1")
    if lacks == "isrc":
        track.external_ids = set()
    else:
        track.album = ItemMapping(
            media_type=MediaType.ALBUM, item_id="12", provider="library", name="Album", year=1999
        )
    db_id, playlist_id = await _target(mass, builtin)

    await _finished(mass, await mass.music.playlists.add_playlist_items(db_id, [track]))

    assert service.lookups == ["t1"]
    (entry,) = await _entries(builtin, playlist_id)
    assert (entry.metadata or {})["isrc"]
    assert entry.album is not None
    assert (entry.album.provider_instance, entry.album.item_id) == (SERVICE, "a1")


async def test_a_listed_song_of_the_library_keeps_all_its_sources(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """A song in the library is saved with the mappings of all its sources."""
    service = _service(mass, "t1", "t2")
    library_track = _track("t1")
    library_track.provider_mappings.update(_track("q1", "qobuz_1").provider_mappings)
    await mass.music.tracks.add_item_to_library(library_track)
    service.lookups.clear()
    db_id, playlist_id = await _target(mass, builtin)

    await _finished(mass, await mass.music.playlists.add_playlist_tracks(db_id, [SOURCE_PLAYLIST]))

    assert service.lookups == []
    first, second = await _entries(builtin, playlist_id)
    assert {(prov.instance_id, prov.item_id) for prov in first.providers} == {
        (SERVICE, "t1"),
        ("qobuz_1", "q1"),
    }
    assert [(prov.instance_id, prov.item_id) for prov in second.providers] == [(SERVICE, "t2")]


async def test_the_library_is_searched_once_for_all_listed_songs(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """The library is asked for the songs of a playlist together, not one by one."""
    _service(mass, "t1", "t2", "t3")
    db_id, playlist_id = await _target(mass, builtin)
    search = mass.music.tracks.get_library_items_by_prov_id

    with patch.object(
        mass.music.tracks, "get_library_items_by_prov_id", AsyncMock(side_effect=search)
    ) as searched:
        await _finished(
            mass, await mass.music.playlists.add_playlist_tracks(db_id, [SOURCE_PLAYLIST])
        )

    assert searched.await_count == 1
    assert len(await _entries(builtin, playlist_id)) == 3


@pytest.mark.parametrize(
    "details",
    [
        {"album": None},
        {
            "album": ItemMapping(
                media_type=MediaType.ALBUM,
                item_id="Album",
                provider=SERVICE,
                name="Album",
                year=1999,
            )
        },
        {
            "album": ItemMapping(
                media_type=MediaType.ALBUM, item_id="a1", provider=SERVICE, name="Album"
            )
        },
        {"external_ids": set()},
        {"artists": UniqueList()},
        {"duration": 0},
    ],
    ids=[
        "no album",
        "name of the album as its id",
        "no year",
        "no ISRC",
        "no artists",
        "no length",
    ],
)
async def test_a_song_that_is_not_listed_in_full_is_looked_up(
    mass: MusicAssistant, builtin: BuiltinProvider, details: dict[str, Any]
) -> None:
    """Only the song the playlist lists without all its details is looked up."""
    service = _service(mass, "t1", "t2")
    for name, value in details.items():
        setattr(service.tracks[1], name, value)
    db_id, playlist_id = await _target(mass, builtin)

    await _finished(mass, await mass.music.playlists.add_playlist_tracks(db_id, [SOURCE_PLAYLIST]))

    assert service.lookups == ["t2"]
    assert await _names(builtin, playlist_id) == ["Song t1", "Song t2"]


async def test_a_listed_song_known_by_an_external_id_is_still_looked_up(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """A song listed by an external id alone is saved as its lookup finds it."""
    service = _service(mass, "t1")
    external = _track("isrc:USRC17607839", EXTERNAL_ID_PROVIDER)
    external.provider_mappings = set()
    service.tracks.append(external)
    db_id, playlist_id = await _target(mass, builtin)

    with patch.object(
        mass.music.tracks, "_get_external_item", AsyncMock(return_value=_track("found"))
    ):
        await _finished(
            mass, await mass.music.playlists.add_playlist_tracks(db_id, [SOURCE_PLAYLIST])
        )

    assert await _names(builtin, playlist_id) == ["Song t1", "Song found"]


@pytest.mark.parametrize(
    "error",
    [RetriesExhausted("Spotify asks to wait"), ResourceTemporarilyUnavailable("rate limited")],
    ids=["retries exhausted", "rate limited"],
)
async def test_a_lookup_failing_part_way_keeps_the_songs_before_it(
    mass: MusicAssistant, builtin: BuiltinProvider, error: Exception
) -> None:
    """The task fails and says how far it got, and its retry adds only the rest."""
    service = _service(mass)
    service.lookup_errors = {"t3": error}
    db_id, playlist_id = await _target(mass, builtin)

    task = await _finished(
        mass,
        await mass.music.playlists.add_playlist_tracks(db_id, _uris("t1", "t2", "t3", "t4")),
    )

    assert task.status == TaskStatus.FAILED
    assert task.last_error == f"Added 2 of 4 item(s), retry to add the rest: {error}"
    assert await _names(builtin, playlist_id) == ["Song t1", "Song t2"]

    service.lookup_errors.clear()
    service.lookups.clear()
    task = await _finished(mass, mass.tasks.retry_task(task.id))

    assert task.status == TaskStatus.SUCCESS
    assert service.lookups == ["t3", "t4"]
    assert await _names(builtin, playlist_id) == ["Song t1", "Song t2", "Song t3", "Song t4"]


async def test_an_unexpected_error_is_not_presented_as_worth_a_retry(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """An error that is no failed lookup is shown as it is, and the songs before it are kept."""
    service = _service(mass)
    service.lookup_errors = {"t2": KeyError("broken")}
    db_id, playlist_id = await _target(mass, builtin)

    task = await _finished(
        mass, await mass.music.playlists.add_playlist_tracks(db_id, _uris("t1", "t2"))
    )

    assert task.status == TaskStatus.FAILED
    assert task.last_error == "'broken'"
    assert await _names(builtin, playlist_id) == ["Song t1"]


async def test_a_cancelled_add_keeps_the_songs_it_looked_up(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """An add cancelled during a lookup keeps the songs before it."""
    service = _service(mass)
    service.lookup_errors = {"t3": None}
    db_id, playlist_id = await _target(mass, builtin)

    task = await mass.music.playlists.add_playlist_tracks(db_id, _uris("t1", "t2", "t3"))
    await _wait_for(lambda: "t3" in service.lookups)
    mass.tasks.cancel_task(task.id)
    task = await _finished(mass, task)

    assert task.status == TaskStatus.CANCELLED
    assert await _names(builtin, playlist_id) == ["Song t1", "Song t2"]


async def test_a_repeated_song_is_not_counted_and_is_named_in_the_report(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """A repeat is left out without failing the task, which counts and names it."""
    _service(mass, "t1", "t2", "t3", "t4", "t5", "t2", "t6")
    db_id, playlist_id = await _target(mass, builtin)

    task = await _finished(
        mass, await mass.music.playlists.add_playlist_tracks(db_id, [SOURCE_PLAYLIST])
    )

    assert len(await _entries(builtin, playlist_id)) == 6
    assert task.status == TaskStatus.SUCCESS
    assert task.progress_text == "Added 6 item(s) to playlist, 1 left out"
    assert task.report is not None
    assert "| Test Artist - Song t2 | Already in the playlist |" in task.report
    assert "Song t1" not in task.report


async def test_an_add_that_leaves_nothing_out_has_no_report(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """The items left out are only mentioned when there are any."""
    _service(mass, "t1", "t2")
    db_id, _ = await _target(mass, builtin)

    task = await _finished(
        mass, await mass.music.playlists.add_playlist_tracks(db_id, [SOURCE_PLAYLIST])
    )

    assert task.progress_text == "Added 2 item(s) to playlist"
    assert task.report is None


async def test_a_song_that_can_not_be_found_is_named_in_the_report(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """A song the service does not know is left out, and still counts as an issue."""
    service = _service(mass)
    service.lookup_errors = {"t2": MediaNotFoundError("unknown")}
    db_id, playlist_id = await _target(mass, builtin)

    task = await _finished(
        mass, await mass.music.playlists.add_playlist_tracks(db_id, _uris("t1", "t2"))
    )

    assert await _names(builtin, playlist_id) == ["Song t1"]
    assert task.status == TaskStatus.PARTIAL_SUCCESS
    assert task.progress_text == "Added 1 item(s) to playlist, 1 left out"
    assert task.report is not None
    assert "spotify" in task.report


async def test_a_listed_song_of_a_hidden_source_stays_out(
    mass: MusicAssistant, builtin: BuiltinProvider
) -> None:
    """A shared playlist gives no song of a source the user may not see to a copy of it."""
    mine, theirs = "spotify--mine", "qobuz--theirs"
    for instance in (mine, theirs):
        mass._providers[instance] = MagicMock(
            spec=MusicProvider,
            instance_id=instance,
            domain=instance.split("--", maxsplit=1)[0],
            type=ProviderType.MUSIC,
            available=True,
            is_streaming_provider=True,
            initialized=MagicMock(),
        )
    set_music_source_access(
        mass,
        {
            "builtin": None,
            mine: ProviderAccess(owner=MEMBER.user_id, sharing=ProviderSharing.PRIVATE),
            theirs: ProviderAccess(owner="user-other", sharing=ProviderSharing.PRIVATE),
        },
    )
    source_db_id, source_id = await _target(mass, builtin)
    await builtin._write_m3u_file(
        source_id,
        "Shared",
        [
            media_item_to_playlist_item(_listed_on("visible", mine)),
            media_item_to_playlist_item(_listed_on("hidden", theirs)),
        ],
    )
    db_id, playlist_id = await _target(mass, builtin)
    source = f"library://playlist/{source_db_id}"

    with patch.object(mass.webserver.auth, "get_user", AsyncMock(return_value=MEMBER)):
        # as a whole playlist, and as a selection from it
        for uris, parent_uri in (
            ([source], None),
            ([f"{mine}://track/visible", f"{theirs}://track/hidden"], source),
        ):
            await asyncio.create_task(
                mass.music.playlists._handle_add_playlist_tracks(
                    db_id, uris, MEMBER.user_id, parent_uri
                )
            )
            assert await _names(builtin, playlist_id) == ["Song visible"]
            await builtin.remove_playlist_tracks(playlist_id, (1,))


@pytest.mark.parametrize("also_on_mine", [False, True], ids=["only theirs", "also mine"])
async def test_a_queued_song_of_a_hidden_account_is_looked_up(
    mass: MusicAssistant, builtin: BuiltinProvider, also_on_mine: bool
) -> None:
    """A song on another user's own account is saved from the account of the user alone."""
    service = _service(mass)
    set_music_source_access(
        mass,
        {
            "builtin": None,
            SERVICE: ProviderAccess(owner=MEMBER.user_id, sharing=ProviderSharing.PRIVATE),
            "spotify--theirs": ProviderAccess(owner="user-other", sharing=ProviderSharing.PRIVATE),
        },
    )
    mass.config.set(f"{CONF_PROVIDERS}/{SERVICE}/domain", "spotify")
    track = _listed_on("t1", "spotify--theirs")
    # some services name themselves in their items and not the account
    track.provider = "spotify"
    track.uri = "spotify://track/t1"
    if also_on_mine:
        track.provider_mappings |= _track("t1").provider_mappings
    db_id, playlist_id = await _target(mass, builtin)

    with patch.object(mass.webserver.auth, "get_user", AsyncMock(return_value=MEMBER)):
        await asyncio.create_task(
            mass.music.playlists._handle_add_playlist_tracks(
                db_id, [track.uri], MEMBER.user_id, known_items={track.uri: track}
            )
        )

    assert service.lookups == ["t1"]
    (entry,) = await _entries(builtin, playlist_id)
    assert [provider.instance_id for provider in entry.providers] == [SERVICE]


def _listed_on(track_id: str, instance: str) -> Track:
    """Return a track on an account of a service, whose instance id names its domain."""
    track = _track(track_id, instance)
    track.provider_mappings = {
        ProviderMapping(
            item_id=track_id,
            provider_domain=instance.split("--", maxsplit=1)[0],
            provider_instance=instance,
        )
    }
    return track
