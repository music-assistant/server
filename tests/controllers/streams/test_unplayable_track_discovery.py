"""
Tests for playing a track its own sources list as unplayable.

Such a track, like a playlist entry its service only lists, is searched for on the other
streaming services with the strict match when its stream is selected. A copy found is stored,
so a later play of the same track finds it without a search, and a service without a match is
not searched for the track again for a while.
"""

from __future__ import annotations

import asyncio
from functools import partial
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    ProviderFeature,
    ProviderType,
    StreamType,
)
from music_assistant_models.errors import InvalidDataError, MediaNotFoundError
from music_assistant_models.media_items import (
    AudioFormat,
    ItemMapping,
    ProviderMapping,
    Track,
)
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails
from music_assistant_models.unique_list import UniqueList

import music_assistant.controllers.streams.audio as audio_mod
from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.constants import (
    CACHE_CATEGORY_NO_TRACK_MATCH,
    CONF_UPGRADE_BELOW_QUALITY,
    UNPLAYABLE_TRACK_MATCH_TIMEOUT,
)
from music_assistant.helpers.provider_access import PlaybackSources
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.musicbrainz.models import (
    MusicBrainzRecording,
    MusicBrainzRelation,
    MusicBrainzUrl,
)
from tests.common import bare_queue_controller
from tests.controllers.streams.stream_slot_rig import INSTANCE as SLOT_INSTANCE
from tests.controllers.streams.stream_slot_rig import (
    OTHER_QUEUE_ID,
    PCM_FORMAT,
    SingleStreamProvider,
    SlotRig,
    track_item,
)
from tests.controllers.streams.stream_slot_rig import source as slot_source

QUEUE_ID = "q1"
IHEART = "iheartradio--free"
SPOTIFY = "spotify--ogg"
MUSICME = "musicme--own"
LIBRARY_ID = "42"
IHEART_ID = "catalog-1"
SPOTIFY_ID = "spotify-1"
MUSICME_ID = "musicme-1"
LINKED_ID = "3n3Ppam7vgaVa1iaRUc9Lp"

OGG = AudioFormat(content_type=ContentType.OGG, bit_rate=320)
# seconds within which what happens at once has happened
SOON = 2.0
# seconds a request may wait for a stream slot when the test decides what ends that wait
LONG_WAIT = 30.0


def _provider(instance: str, *, has_slot: bool = True) -> MagicMock:
    """
    Build a loaded streaming provider that streams whatever it is asked for.

    :param instance: The provider instance id, its domain before the separator.
    :param has_slot: Whether the provider can start a stream right now.
    """
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = instance
    provider.domain = instance.split("--", maxsplit=1)[0]
    provider.name = provider.domain
    provider.type = ProviderType.MUSIC
    provider.available = True
    provider.is_streaming_provider = True
    provider.has_available_stream_slot = has_slot
    provider.supported_features = {ProviderFeature.SEARCH}
    provider.supported_media_types = {MediaType.TRACK}

    async def _stream_details(item_id: str, media_type: MediaType) -> StreamDetails:
        return StreamDetails(
            provider=instance,
            item_id=item_id,
            audio_format=AudioFormat(),
            media_type=media_type,
            stream_type=StreamType.HTTP,
            path="http://test.invalid/track",
            duration=30,
        )

    provider.get_stream_details = AsyncMock(side_effect=_stream_details)
    return provider


def _mass(providers: list[MagicMock]) -> MagicMock:
    """
    Build a mass double whose sources may all serve the playback, with upgrading turned off.

    The cache keeps what is stored in it, so a later selection reads what an earlier one wrote.

    :param providers: The loaded provider instances.
    """
    by_instance = {provider.instance_id: provider for provider in providers}
    mass = MagicMock()
    mass.providers = providers
    mass.get_provider.side_effect = lambda instance, **_kwargs: by_instance.get(instance)
    mass.metadata.musicbrainz = None
    mass.player_queues.queue_data_or_none.return_value = None
    mass.webserver.auth.get_user = AsyncMock(return_value=None)
    mass.streams.audio.queue_channel_count.return_value = 2
    mass.streams.get_config_value.side_effect = lambda key, *_args, **_kwargs: (
        "off" if key == CONF_UPGRADE_BELOW_QUALITY else -17
    )
    mass.music.providers = providers
    mass.music.tracks.match_provider = AsyncMock(return_value=[])
    mass.music.tracks.add_unclaimed_provider_mappings = AsyncMock()
    mass.music.tracks.store_found_copies = AsyncMock()
    stored: dict[tuple[str, int | None], Any] = {}

    async def _cache_get(key: str, **kwargs: Any) -> Any:
        return stored.get((key, kwargs.get("category")))

    async def _cache_set(key: str, value: Any, **kwargs: Any) -> None:
        stored[(key, kwargs.get("category"))] = value

    mass.cache.get = AsyncMock(side_effect=_cache_get)
    mass.cache.set = AsyncMock(side_effect=_cache_set)
    mass.cache.stored = stored

    def _schedule(coro: Any, *_args: Any, **_kwargs: Any) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        return task

    mass.create_task.side_effect = _schedule
    return mass


def _unplayable_mapping(*, available: bool = False) -> ProviderMapping:
    """
    Build the copy of the track its own service lists.

    :param available: Whether the service gives the copy as playable.
    """
    return ProviderMapping(
        item_id=IHEART_ID,
        provider_domain="iheartradio",
        provider_instance=IHEART,
        available=available,
    )


def _spotify_mapping() -> ProviderMapping:
    """Build the copy of the track found on Spotify."""
    return ProviderMapping(
        item_id=SPOTIFY_ID,
        provider_domain="spotify",
        provider_instance=SPOTIFY,
        audio_format=OGG,
    )


def _musicme_mapping(*, available: bool = True) -> ProviderMapping:
    """
    Build the copy of the track found on MusicMe.

    :param available: Whether the service gives the copy as playable.
    """
    return ProviderMapping(
        item_id=MUSICME_ID,
        provider_domain="musicme",
        provider_instance=MUSICME,
        available=available,
    )


def _matches(found: dict[str, list[ProviderMapping]]) -> AsyncMock:
    """
    Build a match search that finds the given copies.

    :param found: The copies found per provider instance, none for any other.
    """

    async def _match(_track: Track, provider: MagicMock, **_kwargs: Any) -> list[ProviderMapping]:
        return list(found.get(provider.instance_id, []))

    return AsyncMock(side_effect=_match)


def _searched(mass: MagicMock) -> list[str]:
    """Return the provider instances searched for a match, in order."""
    return [call.args[1].instance_id for call in mass.music.tracks.match_provider.await_args_list]


def _queue_item(*, provider: str = IHEART, available: bool = False) -> QueueItem:
    """
    Build a queue item of a track with a single copy on iHeartRadio.

    :param provider: The track's provider; the library or the service that lists it.
    :param available: Whether the service gives the copy as playable.
    """
    track = Track(
        item_id=LIBRARY_ID if provider == "library" else IHEART_ID,
        provider=provider,
        name="Song",
        provider_mappings={_unplayable_mapping(available=available)},
    )
    return QueueItem(
        queue_id=QUEUE_ID,
        queue_item_id="qi1",
        name="Song",
        duration=30,
        media_item=track,
    )


async def _background_tasks() -> None:
    """Let the background tasks the selection started run to completion."""
    for _ in range(5):
        await asyncio.sleep(0)


async def _hang(*_args: Any, **_kwargs: Any) -> None:
    """Never answer within a test's time budget."""
    await asyncio.sleep(30)


async def test_an_unplayable_track_plays_from_a_copy_the_strict_match_found() -> None:
    """A track its sources list as unplayable is searched for and plays from the copy found."""
    spotify = _provider(SPOTIFY)
    mass = _mass([_provider(IHEART), spotify])
    mass.music.tracks.match_provider = AsyncMock(return_value=[_spotify_mapping()])
    audio = StreamsAudio(mass)
    discover = AsyncMock(wraps=audio._source_selection.discover_alternative_provider_mappings)
    audio._source_selection.discover_alternative_provider_mappings = discover  # type: ignore[method-assign]

    streamdetails = await audio.get_stream_details(_queue_item())

    assert (streamdetails.provider, streamdetails.item_id) == (SPOTIFY, SPOTIFY_ID)
    discover.assert_awaited_once()
    assert discover.await_args is not None
    assert discover.await_args.args[2] == UNPLAYABLE_TRACK_MATCH_TIMEOUT
    assert discover.await_args.kwargs["no_playable_copy"] is True
    mass.music.tracks.match_provider.assert_awaited_once()
    search = mass.music.tracks.match_provider.await_args
    assert search.args[1] is spotify
    assert search.kwargs["strict"] is True
    # any copy will do, so the search stops at the first match
    assert search.kwargs["first_match_only"] is True


async def test_a_service_with_only_an_unplayable_match_leaves_the_search_to_the_next() -> None:
    """A match that can not be played does not end the search, and counts as a miss."""
    mass = _mass([_provider(IHEART), _provider(MUSICME), _provider(SPOTIFY)])
    mass.music.tracks.match_provider = _matches(
        {MUSICME: [_musicme_mapping(available=False)], SPOTIFY: [_spotify_mapping()]}
    )
    audio = StreamsAudio(mass)

    streamdetails = await audio.get_stream_details(_queue_item())
    await _background_tasks()

    assert (streamdetails.provider, streamdetails.item_id) == (SPOTIFY, SPOTIFY_ID)
    assert _searched(mass) == [MUSICME, SPOTIFY]
    assert mass.music.tracks.store_found_copies.await_args.args[1] == [_spotify_mapping()]
    track_uri = f"{IHEART}://track/{IHEART_ID}"
    assert mass.cache.stored == {(f"{track_uri}/{MUSICME}", CACHE_CATEGORY_NO_TRACK_MATCH): True}


async def test_a_playable_match_ends_the_search_at_the_first_service() -> None:
    """The next service is not asked once a service has a copy that plays."""
    mass = _mass([_provider(IHEART), _provider(MUSICME), _provider(SPOTIFY)])
    mass.music.tracks.match_provider = _matches(
        {MUSICME: [_musicme_mapping()], SPOTIFY: [_spotify_mapping()]}
    )
    audio = StreamsAudio(mass)

    streamdetails = await audio.get_stream_details(_queue_item())

    assert (streamdetails.provider, streamdetails.item_id) == (MUSICME, MUSICME_ID)
    assert _searched(mass) == [MUSICME]


async def test_a_track_no_service_can_play_fails_and_is_not_searched_again() -> None:
    """Without a playable match anywhere the track does not play, and a replay does not search."""
    mass = _mass([_provider(IHEART), _provider(MUSICME), _provider(SPOTIFY)])
    mass.music.tracks.match_provider = _matches({MUSICME: [_musicme_mapping(available=False)]})
    audio = StreamsAudio(mass)

    for _ in range(2):
        with pytest.raises(MediaNotFoundError):
            await audio.get_stream_details(_queue_item())
        await _background_tasks()

    assert _searched(mass) == [MUSICME, SPOTIFY]
    mass.music.tracks.store_found_copies.assert_not_awaited()


async def test_a_track_whose_source_is_unreachable_is_not_searched() -> None:
    """A copy its service gives as playable is not searched for while the service is down."""
    # iHeartRadio is not loaded, so its copy can not be streamed right now
    mass = _mass([_provider(SPOTIFY)])
    audio = StreamsAudio(mass)

    with pytest.raises(MediaNotFoundError):
        await audio.get_stream_details(_queue_item(available=True))

    mass.music.tracks.match_provider.assert_not_awaited()


async def test_a_reselection_around_a_stream_limit_does_not_search_an_unplayable_track() -> None:
    """A selection that leaves out sources at their stream limit follows one that searched."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY)])
    audio = StreamsAudio(mass)

    with pytest.raises(MediaNotFoundError):
        await audio.get_stream_details(_queue_item(), excluded_provider_instances={SPOTIFY})

    mass.music.tracks.match_provider.assert_not_awaited()


async def test_a_busy_service_is_searched_for_an_unplayable_track() -> None:
    """A service without a free stream slot is searched, as its copy waits for a slot."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY, has_slot=False)])
    mass.music.tracks.match_provider = AsyncMock(return_value=[_spotify_mapping()])
    audio = StreamsAudio(mass)

    streamdetails = await audio.get_stream_details(_queue_item())

    assert (streamdetails.provider, streamdetails.item_id) == (SPOTIFY, SPOTIFY_ID)
    mass.music.tracks.match_provider.assert_awaited_once()


async def test_a_busy_service_is_not_searched_to_rescue_a_stream_limit() -> None:
    """The stream-limit rescue only searches the services that can stream right now."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY, has_slot=False)])
    audio = StreamsAudio(mass)

    found = await audio._source_selection.discover_alternative_provider_mappings(
        _queue_item(available=True), set(), 5.0, None, [], "testing"
    )

    assert found == set()
    mass.music.tracks.match_provider.assert_not_awaited()


@pytest.mark.parametrize("busy_account", ["no-slot", "excluded"])
async def test_another_account_stands_in_for_a_busy_account_of_a_service(busy_account: str) -> None:
    """A rescue searches the service through an account that can stream when another can not."""
    own_spotify = "spotify--own"
    mass = _mass(
        [
            _provider(IHEART),
            _provider(SPOTIFY, has_slot=busy_account != "no-slot"),
            _provider(own_spotify),
        ]
    )
    audio = StreamsAudio(mass)
    excluded = {SPOTIFY} if busy_account == "excluded" else set()

    await audio._source_selection.discover_alternative_provider_mappings(
        _queue_item(available=True), excluded, 5.0, None, [], "testing"
    )

    mass.music.tracks.match_provider.assert_awaited_once()
    assert mass.music.tracks.match_provider.await_args.args[1].instance_id == own_spotify


@pytest.mark.usefixtures("virtual_clock")
async def test_an_unplayable_track_waits_for_the_slot_of_the_service_its_copy_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy found on a service whose only stream is in use plays once that stream ends."""
    monkeypatch.setattr(
        audio_mod, "playback_sources", AsyncMock(return_value=PlaybackSources(None, []))
    )
    rig = SlotRig(SingleStreamProvider)
    rig.provider._supported_features = {ProviderFeature.SEARCH, ProviderFeature.LIBRARY_TRACKS}
    rig.mass.providers = [rig.provider]
    rig.mass.music.providers = [rig.provider]
    rig.mass.cache.get = AsyncMock(return_value=None)
    rig.mass.cache.set = AsyncMock()
    rig.mass.music.tracks.store_found_copies = AsyncMock()
    found = ProviderMapping(
        item_id="track-found",
        provider_domain=rig.provider.domain,
        provider_instance=SLOT_INSTANCE,
        audio_format=PCM_FORMAT,
    )
    rig.mass.music.tracks.match_provider = AsyncMock(return_value=[found])
    rig.provider.get_stream_details = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda item_id, _media_type: (
            track_item(
                item_id.removeprefix("track-"), realtime=False, queue_id=OTHER_QUEUE_ID
            ).streamdetails
        )
    )
    rig.sources["found"] = partial(slot_source, 1)
    slots = rig.provider._stream_slots
    assert slots is not None
    try:
        # another queue's source that loads ahead holds the only stream until it is let go
        (holder,) = rig.play("track 0", realtime=False)
        let_go = asyncio.Event()
        rig.sources["track 0"] = partial(slot_source, 0, 1, let_go)
        holding = asyncio.create_task(rig.ask(holder))
        async with asyncio.timeout(SOON):
            while not rig.provider.stream_slot_holders:
                await asyncio.sleep(0)
        (unplayable,) = rig.play("song", queue_id=OTHER_QUEUE_ID, session_id="session-b")
        _list_as_unplayable(unplayable)

        asking = asyncio.create_task(rig.ask(unplayable, wait=LONG_WAIT))
        async with asyncio.timeout(SOON):
            while not asking.done() and not slots._waiters:
                await asyncio.sleep(0)

        # the request waits in line for the slot
        assert not asking.done()
        assert [queue_id for _, queue_id in slots._waiters] == [OTHER_QUEUE_ID]
        rig.mass.music.tracks.match_provider.assert_awaited_once()
        let_go.set()
        await holding
        buffer = await asyncio.wait_for(asking, SOON)

        assert buffer is not None
        assert unplayable.streamdetails is not None
        assert (unplayable.streamdetails.provider, unplayable.streamdetails.item_id) == (
            SLOT_INSTANCE,
            "track-found",
        )
        # the audio is that of the found copy's source, which delivers one second
        assert (await rig.delivered(unplayable)) is buffer
        assert buffer.seconds_available == 1
    finally:
        await rig.close()


async def test_a_copy_found_for_a_track_outside_the_library_is_stored_on_a_row() -> None:
    """The track is given a database row holding its own copy and the copy found."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY)])
    found = _spotify_mapping()
    mass.music.tracks.match_provider = AsyncMock(return_value=[found])
    audio = StreamsAudio(mass)
    queue_item = _queue_item()

    await audio.get_stream_details(queue_item)
    await _background_tasks()

    assert isinstance(queue_item.media_item, Track)
    assert found in queue_item.media_item.provider_mappings
    mass.music.tracks.store_found_copies.assert_awaited_once()
    row_track, copies = mass.music.tracks.store_found_copies.await_args.args
    # the row is made from the track as its own service lists it
    assert row_track.provider_mappings == {_unplayable_mapping()}
    assert copies == [found]
    mass.music.tracks.add_unclaimed_provider_mappings.assert_not_awaited()


async def test_a_copy_found_for_a_library_track_is_stored_as_an_unclaimed_mapping() -> None:
    """A library track takes the copy found as an unclaimed mapping, without another row."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY)])
    found = _spotify_mapping()
    mass.music.tracks.match_provider = AsyncMock(return_value=[found])
    audio = StreamsAudio(mass)

    streamdetails = await audio.get_stream_details(_queue_item(provider="library"))
    await _background_tasks()

    assert (streamdetails.provider, streamdetails.item_id) == (SPOTIFY, SPOTIFY_ID)
    mass.music.tracks.add_unclaimed_provider_mappings.assert_awaited_once_with(LIBRARY_ID, [found])
    mass.music.tracks.store_found_copies.assert_not_awaited()


async def test_a_copy_found_to_rescue_a_stream_limit_is_not_stored_on_a_row() -> None:
    """Only a track its own sources list as unplayable is given a row for the copy found."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY)])
    mass.music.tracks.match_provider = AsyncMock(return_value=[_spotify_mapping()])
    audio = StreamsAudio(mass)

    found = await audio._source_selection.discover_alternative_provider_mappings(
        _queue_item(available=True), set(), 5.0, None, [], "testing"
    )
    await _background_tasks()

    assert found == {SPOTIFY}
    mass.music.tracks.store_found_copies.assert_not_awaited()
    mass.music.tracks.add_unclaimed_provider_mappings.assert_not_awaited()


async def test_a_service_without_a_match_is_not_searched_again_for_the_track() -> None:
    """A miss is remembered for a track outside the library, so a replay does not search."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY)])
    audio = StreamsAudio(mass)

    with pytest.raises(MediaNotFoundError):
        await audio.get_stream_details(_queue_item())
    await _background_tasks()
    with pytest.raises(MediaNotFoundError):
        await audio.get_stream_details(_queue_item())

    mass.music.tracks.match_provider.assert_awaited_once()
    # remembered under the track's uri, as its item id is only unique within its provider
    track_uri = f"{IHEART}://track/{IHEART_ID}"
    assert mass.cache.stored == {(f"{track_uri}/{SPOTIFY}", CACHE_CATEGORY_NO_TRACK_MATCH): True}
    track = cast("Track", _queue_item().media_item)
    assert await audio.has_searchable_match_providers(track, None, []) is False


def _musicbrainz_links_to_spotify(
    mass: MagicMock, spotify: MagicMock, name: str = "Song"
) -> MagicMock:
    """
    Have MusicBrainz link the track's recording to a track on Spotify, from the aggregate.

    :param mass: The mass double.
    :param spotify: The loaded Spotify provider.
    :param name: The name of the linked Spotify track.
    :return: The MusicBrainz provider double.
    """
    musicbrainz = MagicMock()
    musicbrainz.resolve_recording = AsyncMock(
        return_value=MusicBrainzRecording(
            id="11111111-1111-1111-1111-111111111111",
            title="Song",
            relations=[
                MusicBrainzRelation(
                    type="streaming",
                    url=MusicBrainzUrl(resource=f"https://open.spotify.com/track/{LINKED_ID}"),
                )
            ],
        )
    )
    mass.metadata.musicbrainz = musicbrainz
    mass.music.get_provider_instances = MagicMock(return_value=[spotify])
    mass.music.tracks.get_provider_item = AsyncMock(
        return_value=Track(
            item_id=LINKED_ID,
            provider=SPOTIFY,
            name=name,
            duration=30,
            artists=UniqueList([_artist(SPOTIFY)]),
            provider_mappings={
                ProviderMapping(
                    item_id=LINKED_ID,
                    provider_domain="spotify",
                    provider_instance=SPOTIFY,
                    audio_format=OGG,
                )
            },
        )
    )
    return musicbrainz


def _artist(provider: str) -> ItemMapping:
    """Build the track's artist as the given provider lists it."""
    return ItemMapping(item_id="ar1", provider=provider, name="Artist", media_type=MediaType.ARTIST)


def _queue_item_by_artist() -> QueueItem:
    """Build a queue item of an unplayable track whose artist and duration are known."""
    item = _queue_item()
    track = cast("Track", item.media_item)
    track.artists.append(_artist(IHEART))
    track.duration = 30
    return item


async def test_a_copy_musicbrainz_links_plays_without_a_search() -> None:
    """The track the recording links on another service is taken once it is the track."""
    spotify = _provider(SPOTIFY)
    mass = _mass([_provider(IHEART), spotify])
    musicbrainz = _musicbrainz_links_to_spotify(mass, spotify)
    audio = StreamsAudio(mass)
    item = _queue_item_by_artist()

    streamdetails = await audio.get_stream_details(item)

    assert (streamdetails.provider, streamdetails.item_id) == (SPOTIFY, LINKED_ID)
    musicbrainz.resolve_recording.assert_awaited_once_with(item.media_item, aggregate_only=True)
    mass.music.tracks.get_provider_item.assert_awaited_once_with(
        LINKED_ID, SPOTIFY, allow_fallback=False, strict_provider_instance=True
    )
    mass.music.tracks.match_provider.assert_not_awaited()


async def test_a_linked_copy_that_is_not_the_track_leaves_the_search() -> None:
    """A linked track that is another song is passed over, and the service is searched."""
    spotify = _provider(SPOTIFY)
    mass = _mass([_provider(IHEART), spotify])
    _musicbrainz_links_to_spotify(mass, spotify, name="Another Song")
    mass.music.tracks.match_provider = AsyncMock(return_value=[_spotify_mapping()])
    audio = StreamsAudio(mass)

    streamdetails = await audio.get_stream_details(_queue_item_by_artist())

    assert (streamdetails.provider, streamdetails.item_id) == (SPOTIFY, SPOTIFY_ID)
    mass.music.tracks.match_provider.assert_awaited_once()


async def test_a_linked_copy_that_fails_is_no_miss_of_the_service() -> None:
    """A linked track that can not be fetched leaves the search, and is not remembered."""
    spotify = _provider(SPOTIFY)
    mass = _mass([_provider(IHEART), spotify])
    _musicbrainz_links_to_spotify(mass, spotify)
    mass.music.tracks.get_provider_item.side_effect = MediaNotFoundError("gone")
    mass.music.tracks.match_provider = AsyncMock(return_value=[_spotify_mapping()])
    audio = StreamsAudio(mass)

    streamdetails = await audio.get_stream_details(_queue_item_by_artist())
    await _background_tasks()

    assert (streamdetails.provider, streamdetails.item_id) == (SPOTIFY, SPOTIFY_ID)
    assert not [key for key in mass.cache.stored if key[1] == CACHE_CATEGORY_NO_TRACK_MATCH]


async def test_a_failed_musicbrainz_lookup_leaves_the_search() -> None:
    """A MusicBrainz lookup that fails costs only the shortcut: the services are searched."""
    spotify = _provider(SPOTIFY)
    mass = _mass([_provider(IHEART), spotify])
    musicbrainz = _musicbrainz_links_to_spotify(mass, spotify)
    musicbrainz.resolve_recording.side_effect = InvalidDataError("unreadable")
    mass.music.tracks.match_provider = AsyncMock(return_value=[_spotify_mapping()])
    audio = StreamsAudio(mass)

    streamdetails = await audio.get_stream_details(_queue_item_by_artist())

    assert (streamdetails.provider, streamdetails.item_id) == (SPOTIFY, SPOTIFY_ID)
    mass.music.tracks.get_provider_item.assert_not_awaited()


async def test_a_slow_musicbrainz_lookup_leaves_the_search_its_time() -> None:
    """A MusicBrainz lookup takes at most half the time budget: the rest is the search's."""
    spotify = _provider(SPOTIFY)
    mass = _mass([_provider(IHEART), spotify])
    musicbrainz = _musicbrainz_links_to_spotify(mass, spotify)
    musicbrainz.resolve_recording.side_effect = _hang
    mass.music.tracks.match_provider = AsyncMock(return_value=[_spotify_mapping()])
    audio = StreamsAudio(mass)

    found = await audio._source_selection.discover_alternative_provider_mappings(
        _queue_item_by_artist(), set(), 0.5, None, [], "testing", no_playable_copy=True
    )

    assert found
    mass.music.tracks.match_provider.assert_awaited_once()


@pytest.mark.parametrize("failing", ["resolve_recording", "get_provider_item"])
async def test_a_coding_error_in_the_musicbrainz_shortcut_is_not_hidden(failing: str) -> None:
    """A bug in the lookup of the recording or in the fetch of its linked track is raised."""
    spotify = _provider(SPOTIFY)
    mass = _mass([_provider(IHEART), spotify])
    musicbrainz = _musicbrainz_links_to_spotify(mass, spotify)
    failing_call = (
        musicbrainz.resolve_recording
        if failing == "resolve_recording"
        else mass.music.tracks.get_provider_item
    )
    failing_call.side_effect = TypeError("a bug")
    audio = StreamsAudio(mass)

    with pytest.raises(TypeError):
        await audio._source_selection.discover_alternative_provider_mappings(
            _queue_item_by_artist(), set(), 5.0, None, [], "testing", no_playable_copy=True
        )


async def test_a_stream_limit_rescue_does_not_look_the_recording_up() -> None:
    """A search for a track that has a playable copy keeps its short time for the search."""
    spotify = _provider(SPOTIFY)
    mass = _mass([_provider(IHEART), spotify])
    musicbrainz = _musicbrainz_links_to_spotify(mass, spotify)
    audio = StreamsAudio(mass)

    await audio._source_selection.discover_alternative_provider_mappings(
        _queue_item(available=True), set(), 5.0, None, [], "testing"
    )

    musicbrainz.resolve_recording.assert_not_awaited()
    mass.music.tracks.match_provider.assert_awaited_once()


async def test_with_the_proxy_off_the_recording_is_not_looked_up() -> None:
    """While the provider proxy is switched off, the services are searched as before."""
    spotify = _provider(SPOTIFY)
    mass = _mass([_provider(IHEART), spotify])
    mass.provider_proxy.active = False
    musicbrainz = _musicbrainz_links_to_spotify(mass, spotify)
    mass.music.tracks.match_provider = AsyncMock(return_value=[_spotify_mapping()])
    audio = StreamsAudio(mass)

    await audio.get_stream_details(_queue_item_by_artist())

    musicbrainz.resolve_recording.assert_not_awaited()
    mass.music.tracks.match_provider.assert_awaited_once()


async def test_a_replay_of_a_found_track_plays_without_a_search() -> None:
    """A later load of the same provider track plays the stored copy without a search."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY)])
    mass.music.tracks.match_provider = AsyncMock(return_value=[_spotify_mapping()])
    audio = StreamsAudio(mass)
    await audio.get_stream_details(_queue_item())
    await _background_tasks()
    # the row the first play stored, as the library test below shows it is stored
    row = Track(
        item_id=LIBRARY_ID,
        provider="library",
        name="Song",
        provider_mappings={_unplayable_mapping(), _spotify_mapping()},
    )
    mass.music.get_library_item_by_prov_id = AsyncMock(return_value=row)
    mass.streams.audio = audio
    # the queue has no player
    mass.player_queues.player_id_for.return_value = None
    replay = _queue_item()
    controller = _load_controller(mass, replay)

    await controller._load_item(replay)

    assert replay.streamdetails is not None
    assert (replay.streamdetails.provider, replay.streamdetails.item_id) == (SPOTIFY, SPOTIFY_ID)
    # found through the provider track's own mapping, as any later play finds its row
    mass.music.get_library_item_by_prov_id.assert_any_await(MediaType.TRACK, IHEART_ID, IHEART)
    mass.music.tracks.match_provider.assert_awaited_once()


def _list_as_unplayable(item: QueueItem) -> None:
    """
    Make a queue item one of a track its own service lists as unplayable, without a source yet.

    :param item: The queue item to change.
    """
    item.streamdetails = None
    item.media_item = Track(
        item_id=IHEART_ID,
        provider=IHEART,
        name=item.name,
        provider_mappings={_unplayable_mapping()},
    )


def _load_controller(mass: MagicMock, item: QueueItem) -> PlayerQueuesController:
    """
    Build a bare controller whose queue holds the item.

    :param mass: The mass double the controller works with.
    :param item: The item the queue holds.
    """
    controller = bare_queue_controller()
    controller.logger = MagicMock()
    controller._queue_data = {
        QUEUE_ID: PlayerQueueData(
            queue=PlayerQueue(
                queue_id=QUEUE_ID, active=True, display_name="Q1", available=True, items=1
            ),
            items=[item],
        )
    }
    controller.mass = mass
    return controller
