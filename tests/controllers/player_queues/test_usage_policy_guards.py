"""
Tests that pin queue guards which exist for the usage policy.

A play command never walks a service's catalogue, a genre plays a capped sample, and a start
hands the stream slots of its own queue over instead of opening another stream next to them
(see the usage policy in AGENTS.md). Do not loosen these tests to make a change pass.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    Genre,
    ProviderMapping,
    Track,
)
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.constants import (
    CONF_DEFAULT_ENQUEUE_SELECT_ARTIST,
)
from music_assistant.controllers.player_queues.media_resolver import MediaResolver
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.models.music_provider import MusicProvider
from tests.common import bare_queue_controller

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

QUEUE_ID = "queue-1"
LIMITED = "limited--1"


# --- a genre plays a capped sample of what it maps to


async def test_a_genre_asks_for_a_capped_sample_of_its_media() -> None:
    """A genre asks the library for at most 25 tracks, 5 albums and 5 artists."""
    fake = _fake_genre_resolver()

    await MediaResolver.get_genre_tracks(cast("MediaResolver", fake), _genre(), None)

    kwargs = fake.mass.music.genres.mapped_media.await_args.kwargs
    limits = {name: kwargs.get(name) for name in ("track_limit", "album_limit", "artist_limit")}
    assert limits == {"track_limit": 25, "album_limit": 5, "artist_limit": 5}, (
        "the genre sample limits are a usage policy guard: do not raise or drop them"
    )


async def test_a_genre_takes_five_tracks_of_each_album_and_artist() -> None:
    """An album or artist of the genre with more tracks contributes 5 of them."""
    fake = _fake_genre_resolver(albums=[_album("Album")], artists=[_artist("Artist")])
    fake.get_album_tracks = AsyncMock(return_value=[_track(f"album {n}") for n in range(8)])
    fake.mass.music.artists.top_tracks = AsyncMock(
        return_value=[_track(f"artist {n}") for n in range(8)]
    )

    result = await MediaResolver.get_genre_tracks(cast("MediaResolver", fake), _genre(), None)

    names = [track.name for track in result]
    assert names[:5] == [f"album {n}" for n in range(5)]
    assert len([name for name in names if name.startswith("album")]) == 5, (
        "the 5 tracks per album of a genre are a usage policy guard: do not take more"
    )
    assert len([name for name in names if name.startswith("artist")]) == 5, (
        "the 5 tracks per artist of a genre are a usage policy guard: do not take more"
    )


# --- an artist plays its library albums, never the albums a service lists


async def test_library_album_tracks_never_lists_the_albums_a_provider_has(
    mass: MusicAssistant,
) -> None:
    """An artist played from a service with library_album_tracks plays its library albums."""
    await set_global_cache_values({"available_providers": {"library", "streaming"}})
    streaming_mapping = ProviderMapping(
        item_id="abba", provider_domain="streaming", provider_instance="streaming", in_library=True
    )
    library_artist = await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name="ABBA",
            provider_mappings={*_library_mapping(), streaming_mapping},
        )
    )
    album = await mass.music.albums.add_item_to_library(
        Album(
            item_id="0",
            provider="library",
            name="Waterloo",
            provider_mappings=_library_mapping(),
            artists=UniqueList([library_artist]),
        )
    )
    await mass.music.tracks.add_item_to_library(
        Track(
            item_id="0",
            provider="library",
            name="Waterloo",
            provider_mappings=_library_mapping(),
            artists=UniqueList([library_artist]),
            album=album,
        )
    )
    service_albums = [
        Album(item_id="x", provider="streaming", name="Elsewhere", provider_mappings=set())
    ]
    listed: list[str] = []
    listing = mass.music.artists.albums

    async def _albums(item_id: str, provider_instance_id_or_domain: str, **kwargs: Any) -> Any:
        listed.append(provider_instance_id_or_domain)
        if provider_instance_id_or_domain != "library":
            return service_albums
        return await listing(item_id, provider_instance_id_or_domain, **kwargs)

    mass.music.artists.albums = AsyncMock(side_effect=_albums)  # type: ignore[method-assign]
    provider_albums = AsyncMock(return_value=service_albums)
    mass.music.artists.get_provider_artist_albums = provider_albums  # type: ignore[method-assign]
    mass.config.set_raw_core_config_value(
        "player_queues", CONF_DEFAULT_ENQUEUE_SELECT_ARTIST, "library_album_tracks"
    )
    played = Artist(
        item_id="abba", provider="streaming", name="ABBA", provider_mappings={streaming_mapping}
    )

    result = await mass.player_queues._media_resolver.get_artist_tracks(played)

    guard = (
        "library_album_tracks reads the library albums only, never a provider's listing of "
        "the artist (usage policy: no request per release)"
    )
    assert listed == ["library"], guard
    assert provider_albums.await_count == 0, guard
    assert [track.name for track in result] == ["Waterloo"]


# --- a start hands the stream slots of its own queue over


async def test_a_start_aborts_the_filling_sources_of_its_queue_before_it_opens_its_own() -> None:
    """Starting an item ends the still-filling sources of its queue before it asks for audio."""
    steps: list[str] = []
    filling = _filling_item("filling", steps)
    started = QueueItem(queue_id=QUEUE_ID, queue_item_id="started", name="started", duration=180)
    ctrl = _bare_controller([filling, started])

    async def _stream_details(**_kwargs: Any) -> MagicMock:
        steps.append("stream details")
        return MagicMock(duration=None)

    async def _audio_buffer(*_args: Any, **_kwargs: Any) -> None:
        steps.append("audio buffer")

    audio = cast("MagicMock", ctrl.mass.streams.audio)
    audio.get_stream_details = AsyncMock(side_effect=_stream_details)
    audio.get_audio_buffer = AsyncMock(side_effect=_audio_buffer)

    await ctrl._load_item(started, is_start=True)

    assert steps == ["aborted filling", "stream details", "audio buffer"], (
        "a start hands its queue's stream slots over before it opens a source (usage policy: "
        "max_concurrent_streams)"
    )


def _library_mapping() -> set[ProviderMapping]:
    """Create a single library provider mapping with a unique provider item id."""
    return {
        ProviderMapping(
            item_id=uuid4().hex,
            provider_domain="library",
            provider_instance="library",
            in_library=True,
        )
    }


def _track(name: str) -> Track:
    """Create an available provider track."""
    mapping = ProviderMapping(item_id=name, provider_domain="test", provider_instance="test")
    return Track(item_id=name, provider="test", name=name, provider_mappings={mapping})


def _artist(name: str) -> Artist:
    """Create a provider artist."""
    return Artist(item_id=name, provider="test", name=name, provider_mappings=set())


def _album(name: str) -> Album:
    """Create a provider album."""
    return Album(item_id=name, provider="test", name=name, provider_mappings=set())


def _genre() -> Genre:
    """Create a library genre."""
    return Genre(item_id="1", provider="library", name="Jazz", provider_mappings=set())


def _fake_genre_resolver(
    albums: list[Album] | None = None, artists: list[Artist] | None = None
) -> MagicMock:
    """Create a mock resolver whose genre maps to the given albums and artists only."""
    fake = MagicMock()
    fake.mass.music.genres.mapped_media = AsyncMock(return_value=([], albums or [], artists or []))
    return fake


def _filling_item(name: str, steps: list[str]) -> QueueItem:
    """Create a queue item whose source on the slot-limited provider is still filling."""
    queue_item = QueueItem(queue_id=QUEUE_ID, queue_item_id=name, name=name, duration=180)
    audio_buffer = MagicMock(spec=AudioBuffer)
    audio_buffer.is_buffering = True
    audio_buffer.clear = AsyncMock(side_effect=lambda: steps.append(f"aborted {name}"))
    queue_item.streamdetails = StreamDetails(
        provider=LIMITED,
        item_id=name,
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.TRACK,
        stream_type=StreamType.HTTP,
        path=f"http://test.invalid/{name}.mp3",
    )
    queue_item.streamdetails.buffer = audio_buffer
    return queue_item


def _bare_controller(items: list[QueueItem]) -> PlayerQueuesController:
    """Create a bare controller whose queue holds the items, on a provider with one stream."""
    ctrl = bare_queue_controller()
    ctrl.logger = MagicMock()
    ctrl._queue_data = {
        QUEUE_ID: PlayerQueueData(
            queue=PlayerQueue(
                queue_id=QUEUE_ID, active=True, display_name="Queue", available=True, items=2
            ),
            items=items,
        )
    }
    provider = MagicMock(spec=MusicProvider)
    provider.name = "Limited"
    provider.max_concurrent_streams = 1
    ctrl.mass = MagicMock()
    ctrl.mass.get_provider.side_effect = lambda instance, **_kwargs: (
        provider if instance == LIMITED else None
    )
    return ctrl
