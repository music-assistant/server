"""
Tests for playing a track none of whose own copies can be played.

Such a track, like a playlist entry its service only lists, is searched for on the other
streaming services when its stream is selected. Any release of the same recording will do, so
a looser match than the library links tracks with is accepted, and is not stored in the library.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    ProviderFeature,
    ProviderType,
    StreamType,
)
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import AudioFormat, ProviderMapping, Track
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.music.media.tracks import (
    TrackProviderMatch,
    TrackProviderMatchResult,
)
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.constants import (
    CONF_UPGRADE_BELOW_QUALITY,
    UNPLAYABLE_TRACK_MATCH_TIMEOUT,
)
from music_assistant.helpers.compare import TrackMatchConfidence
from music_assistant.models.music_provider import MusicProvider

IHEART = "iheartradio--free"
SPOTIFY = "spotify--ogg"
LIBRARY_ID = "42"
IHEART_ID = "catalog-1"
SPOTIFY_ID = "spotify-1"

OGG = AudioFormat(content_type=ContentType.OGG, bit_rate=320)


def _provider(instance: str) -> MagicMock:
    """Build a loaded streaming provider that streams whatever it is asked for."""
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = instance
    provider.domain = instance.split("--", maxsplit=1)[0]
    provider.name = provider.domain
    provider.type = ProviderType.MUSIC
    provider.available = True
    provider.is_streaming_provider = True
    provider.has_available_stream_slot = True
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

    :param providers: The loaded provider instances.
    """
    by_instance = {provider.instance_id: provider for provider in providers}
    mass = MagicMock()
    mass.providers = providers
    mass.get_provider.side_effect = lambda instance, **_kwargs: by_instance.get(instance)
    mass.player_queues.queue_data_or_none.return_value = None
    mass.webserver.auth.get_user = AsyncMock(return_value=None)
    mass.streams.get_config_value.side_effect = lambda key, *_args, **_kwargs: (
        "off" if key == CONF_UPGRADE_BELOW_QUALITY else -17
    )
    mass.music.providers = providers
    mass.music.tracks.match_provider = AsyncMock(return_value=[])
    mass.music.tracks.find_provider_match = AsyncMock(return_value=TrackProviderMatchResult())
    mass.music.tracks.add_unclaimed_provider_mappings = AsyncMock()
    mass.cache.get = AsyncMock(return_value=None)
    mass.cache.set = AsyncMock()

    def _schedule(coro: Any, *_args: Any, **_kwargs: Any) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        return task

    mass.create_task.side_effect = _schedule
    return mass


def _unplayable_mapping() -> ProviderMapping:
    """Build the copy of a track its own service lists but can not play."""
    return ProviderMapping(
        item_id=IHEART_ID,
        provider_domain="iheartradio",
        provider_instance=IHEART,
        available=False,
    )


def _spotify_mapping() -> ProviderMapping:
    """Build the copy of the track found on Spotify."""
    return ProviderMapping(
        item_id=SPOTIFY_ID,
        provider_domain="spotify",
        provider_instance=SPOTIFY,
        audio_format=OGG,
    )


def _found(mapping: ProviderMapping) -> TrackProviderMatchResult:
    """Return the match result of a likely match on the given copy."""
    track = Track(
        item_id=mapping.item_id,
        provider=mapping.provider_instance,
        name="Song",
        provider_mappings={mapping},
    )
    return TrackProviderMatchResult(
        match=TrackProviderMatch(
            track=track, mapping=mapping, confidence=TrackMatchConfidence.LIKELY
        )
    )


def _queue_item(*, provider: str = IHEART) -> QueueItem:
    """
    Build a queue item of a track whose only copy can not be played.

    :param provider: The track's provider; the library or the service that lists it.
    """
    track = Track(
        item_id=LIBRARY_ID if provider == "library" else IHEART_ID,
        provider=provider,
        name="Song",
        provider_mappings={_unplayable_mapping()},
    )
    return QueueItem(
        userid="listener",
        queue_id="q1",
        queue_item_id="qi1",
        name="Song",
        duration=30,
        media_item=track,
    )


async def test_a_track_without_a_playable_copy_plays_from_a_found_copy() -> None:
    """A track none of its own copies can play is searched for and plays from the copy found."""
    spotify = _provider(SPOTIFY)
    mass = _mass([_provider(IHEART), spotify])
    mass.music.tracks.find_provider_match = AsyncMock(return_value=_found(_spotify_mapping()))
    audio = StreamsAudio(mass)
    discover = AsyncMock(wraps=audio._discover_alternative_provider_mappings)
    audio._discover_alternative_provider_mappings = discover  # type: ignore[method-assign]
    queue_item = _queue_item()

    streamdetails = await audio.get_stream_details(queue_item)

    assert (streamdetails.provider, streamdetails.item_id) == (SPOTIFY, SPOTIFY_ID)
    discover.assert_awaited_once()
    assert discover.await_args is not None
    assert discover.await_args.args[2] == UNPLAYABLE_TRACK_MATCH_TIMEOUT
    assert discover.await_args.kwargs["minimum_confidence"] == TrackMatchConfidence.LIKELY
    # any release of the recording will do, so the looser match is searched
    assert mass.music.tracks.find_provider_match.await_args.args[1] is spotify
    assert (
        mass.music.tracks.find_provider_match.await_args.kwargs["minimum_confidence"]
        == TrackMatchConfidence.LIKELY
    )
    mass.music.tracks.match_provider.assert_not_awaited()


async def test_a_reselection_around_a_stream_limit_does_not_search_an_unplayable_track() -> None:
    """A selection that leaves out sources at their stream limit has searched already."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY)])
    audio = StreamsAudio(mass)

    with pytest.raises(MediaNotFoundError):
        await audio.get_stream_details(_queue_item(), excluded_provider_instances={SPOTIFY})

    mass.music.tracks.find_provider_match.assert_not_awaited()
    mass.music.tracks.match_provider.assert_not_awaited()


async def test_a_track_without_a_playable_copy_and_no_match_is_not_found() -> None:
    """A track no other service has still fails to play."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY)])
    audio = StreamsAudio(mass)

    with pytest.raises(MediaNotFoundError):
        await audio.get_stream_details(_queue_item())

    mass.music.tracks.find_provider_match.assert_awaited_once()


async def test_a_looser_match_for_a_library_track_is_not_stored() -> None:
    """A copy found by the looser match serves the play but is not linked in the library."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY)])
    mass.music.tracks.find_provider_match = AsyncMock(return_value=_found(_spotify_mapping()))
    audio = StreamsAudio(mass)

    streamdetails = await audio.get_stream_details(_queue_item(provider="library"))

    assert (streamdetails.provider, streamdetails.item_id) == (SPOTIFY, SPOTIFY_ID)
    await asyncio.sleep(0)
    mass.music.tracks.add_unclaimed_provider_mappings.assert_not_awaited()


@pytest.mark.parametrize(
    ("minimum_confidence", "stored"),
    [(None, True), (TrackMatchConfidence.LIKELY, False)],
    ids=["strict match", "likely match"],
)
async def test_only_a_strict_match_for_a_library_track_is_stored(
    minimum_confidence: TrackMatchConfidence | None, stored: bool
) -> None:
    """The library only links the copy a strict match found."""
    spotify = _provider(SPOTIFY)
    mass = _mass([_provider(IHEART), spotify])
    found = _spotify_mapping()
    mass.music.tracks.match_provider = AsyncMock(return_value=[found])
    mass.music.tracks.find_provider_match = AsyncMock(return_value=_found(found))
    audio = StreamsAudio(mass)
    queue_item = _queue_item(provider="library")

    instances = await audio._discover_alternative_provider_mappings(
        queue_item,
        set(),
        UNPLAYABLE_TRACK_MATCH_TIMEOUT,
        None,
        [],
        "testing",
        minimum_confidence=minimum_confidence,
    )

    assert instances == {SPOTIFY}
    assert isinstance(queue_item.media_item, Track)
    assert found in queue_item.media_item.provider_mappings
    if minimum_confidence is None:
        assert mass.music.tracks.match_provider.await_args.kwargs["strict"] is True
        mass.music.tracks.find_provider_match.assert_not_awaited()
    else:
        mass.music.tracks.match_provider.assert_not_awaited()
        mass.music.tracks.find_provider_match.assert_awaited_once()
    await asyncio.sleep(0)
    if stored:
        mass.music.tracks.add_unclaimed_provider_mappings.assert_awaited_once_with(
            LIBRARY_ID, [found]
        )
    else:
        mass.music.tracks.add_unclaimed_provider_mappings.assert_not_awaited()


@pytest.mark.parametrize(
    ("allowed", "album_sources"),
    [(None, None), ([IHEART, SPOTIFY], {IHEART, SPOTIFY})],
    ids=["every source", "some sources"],
)
async def test_a_looser_match_only_reads_albums_from_the_sources_the_user_may_use(
    allowed: list[str] | None, album_sources: set[str] | None
) -> None:
    """The albums a looser match compares come from the playback user's music sources only."""
    mass = _mass([_provider(IHEART), _provider(SPOTIFY)])
    mass.music.tracks.find_provider_match = AsyncMock(return_value=_found(_spotify_mapping()))
    audio = StreamsAudio(mass)

    await audio._discover_alternative_provider_mappings(
        _queue_item(),
        set(),
        UNPLAYABLE_TRACK_MATCH_TIMEOUT,
        allowed,
        [],
        "testing",
        minimum_confidence=TrackMatchConfidence.LIKELY,
    )

    search = mass.music.tracks.find_provider_match.await_args
    assert search.kwargs["allowed_provider_instances"] == album_sources
