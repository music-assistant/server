"""
Tests that resolving streamdetails asks each provider mapping at most once.

``get_stream_details`` builds its candidates once: mappings in quality order, the instances
that can serve each mapping within it, and the music sources the playback user owns ahead of
the rest. Every (instance, item id) pair appears at most once, so a mapping that failed is not
asked again -- which for a just-in-time renderer like AI Radio would mean a second full
text-to-speech render.

The mappings below are given distinct qualities wherever order matters, so the order the
candidates are reached in is fixed rather than left to the iteration order of a set.
"""

from __future__ import annotations

import asyncio
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import ContentType, MediaType, ProviderSharing, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Audiobook,
    AudioFormat,
    ItemMapping,
    PodcastEpisode,
    ProviderMapping,
    SoundEffect,
    Track,
)
from music_assistant_models.queue_item import QueueItem, QueueItemOrigin
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.constants import CONF_STREAM_SOURCE_MODE
from music_assistant.controllers.streams.stream_sources import StreamSourceMode
from music_assistant.models.music_provider import MusicProvider
from tests.common import set_music_source_access

INSTANCE = "ai_radio--abc"
OTHER_INSTANCE = "tidal--xyz"
ITEM_ID = "session123_0"
USER_ID = "user1"


def _mapping(
    instance: str, item_id: str = ITEM_ID, content_type: ContentType = ContentType.MP3
) -> ProviderMapping:
    """
    Build a provider mapping.

    :param instance: The provider instance the mapping points at.
    :param item_id: The item id on that provider.
    :param content_type: Drives the mapping's quality score, which decides the order the
        mappings are tried in. Pass a lossless type to have a mapping tried first.
    """
    return ProviderMapping(
        item_id=item_id,
        provider_domain=instance.split("--", maxsplit=1)[0],
        provider_instance=instance,
        audio_format=AudioFormat(content_type=content_type),
    )


def _queue_item(
    *mappings: ProviderMapping, item_type: type[SoundEffect | Track] = SoundEffect
) -> QueueItem:
    """
    Build a queue item whose media item carries the given provider mappings.

    :param mappings: The provider mappings of the media item.
    :param item_type: The kind of media item, a sound effect by default.
    """
    media_item = item_type(
        item_id=ITEM_ID,
        provider=mappings[0].provider_instance,
        name="Intro",
        provider_mappings=set(mappings),
    )
    return QueueItem(
        userid=USER_ID,
        queue_id="q1",
        queue_item_id="qi1",
        name="Intro",
        duration=None,
        media_item=media_item,
    )


def _pinned_to(queue_item: QueueItem, instance: str) -> QueueItem:
    """Pin the queue item to its copy on the given instance, as a container's listing would."""
    queue_item.origin = QueueItemOrigin(
        container=ItemMapping(
            media_type=MediaType.PLAYLIST, item_id="pl1", provider=instance, name="Playlist"
        ),
        provider_instance=instance,
        item_id=ITEM_ID,
    )
    return queue_item


def _streamdetails(item_id: str, media_type: MediaType, provider: str) -> StreamDetails:
    """Build the streamdetails a healthy provider would hand back."""
    return StreamDetails(
        provider=provider,
        item_id=item_id,
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=media_type,
        stream_type=StreamType.HTTP,
        path="http://localhost/clip.mp3",
        duration=45,
    )


def _audio(
    providers: dict[str, MagicMock],
    owned: list[str] | None = None,
    mode: StreamSourceMode = StreamSourceMode.BEST_QUALITY,
    channels: int = 2,
) -> StreamsAudio:
    """
    Build a StreamsAudio whose mass resolves the given provider instances.

    :param providers: The provider instances the mass should hand back, by instance id.
    :param owned: The music sources the playback user owns, which are steered to first. The
        other instances stay household sources, so they are usable but not preferred. Omit
        for no playback user at all.
    :param mode: The source selection mode of the streams settings.
    :param channels: The most channels the player of the queue plays a track in.
    """
    mass = MagicMock()
    mass.streams.audio.queue_channel_count.side_effect = {"q1": channels}.__getitem__
    for instance_id, provider in providers.items():
        if isinstance(provider, MusicProvider):
            provider.instance_id = instance_id
            provider.domain = instance_id.split("--", maxsplit=1)[0]
            provider.available = True
            provider.is_streaming_provider = True
    mass.get_provider.side_effect = lambda instance, **_kwargs: providers.get(instance)
    # no other loaded instances to widen a mapping to
    mass.providers = []
    mass.webserver.auth.get_user = AsyncMock(
        return_value=User(user_id=USER_ID, username=USER_ID, role=UserRole.USER) if owned else None
    )
    set_music_source_access(
        mass,
        {
            instance_id: ProviderAccess(owner=USER_ID, sharing=ProviderSharing.PRIVATE)
            if instance_id in (owned or ())
            else None
            for instance_id in providers
        },
    )
    mass.streams.get_config_value.side_effect = lambda key, *_args, **_kwargs: (
        mode if key == CONF_STREAM_SOURCE_MODE else -17
    )
    return StreamsAudio(mass)


async def test_a_failing_provider_is_asked_only_once() -> None:
    """A mapping that fails is not asked again by the widening pass."""
    calls: list[str] = []

    async def _fail(item_id: str, _media_type: MediaType) -> StreamDetails:
        calls.append(item_id)
        raise MediaNotFoundError(f"clip {item_id} failed TTS")

    provider = MagicMock()
    provider.get_stream_details = _fail
    audio = _audio({INSTANCE: provider})

    with pytest.raises(MediaNotFoundError):
        await audio.get_stream_details(queue_item=_queue_item(_mapping(INSTANCE)))

    assert calls == [ITEM_ID]


async def test_the_widening_pass_still_reaches_a_provider_the_steering_held_back() -> None:
    """A mapping the steering skipped in the first pass is tried by the second."""
    calls: list[str] = []

    async def _fail(item_id: str, _media_type: MediaType) -> StreamDetails:
        calls.append(INSTANCE)
        raise MediaNotFoundError(f"clip {item_id} failed TTS")

    async def _succeed(item_id: str, media_type: MediaType) -> StreamDetails:
        calls.append(OTHER_INSTANCE)
        return _streamdetails(item_id, media_type, OTHER_INSTANCE)

    failing = MagicMock()
    failing.get_stream_details = _fail
    working = MagicMock()
    working.get_stream_details = _succeed
    # steer to the failing instance so the working one is only reachable via the second pass
    audio = _audio({INSTANCE: failing, OTHER_INSTANCE: working}, owned=[INSTANCE])

    streamdetails = await audio.get_stream_details(
        # the steered mapping also sorts first, so a repeat of it would land before the
        # widened one rather than depending on how the mapping set happens to iterate
        queue_item=_queue_item(
            _mapping(INSTANCE, content_type=ContentType.FLAC), _mapping(OTHER_INSTANCE)
        )
    )

    assert streamdetails.provider == OTHER_INSTANCE
    assert calls == [INSTANCE, OTHER_INSTANCE]


async def test_two_mappings_on_one_provider_are_both_attempted() -> None:
    """One provider carrying two items for the media item still gets asked for each."""
    calls: list[str] = []

    async def _by_item_id(item_id: str, media_type: MediaType) -> StreamDetails:
        calls.append(item_id)
        if item_id == "bad":
            raise MediaNotFoundError(f"clip {item_id} failed TTS")
        return _streamdetails(item_id, media_type, INSTANCE)

    provider = MagicMock()
    provider.get_stream_details = _by_item_id
    audio = _audio({INSTANCE: provider})

    streamdetails = await audio.get_stream_details(
        # the failing mapping sorts first, so the good one is only reached by carrying on
        # through the mappings rather than by a repeat attempt
        queue_item=_queue_item(
            _mapping(INSTANCE, item_id="bad", content_type=ContentType.FLAC),
            _mapping(INSTANCE, item_id="good"),
        )
    )

    assert streamdetails.item_id == "good"
    assert calls == ["bad", "good"]


def _music_provider(instance: str, has_slot: bool = True) -> MagicMock:
    """
    Build a streaming music provider test double.

    :param instance: The instance id the provider is registered under.
    :param has_slot: Whether the provider has a free source-stream slot.
    """
    provider = MagicMock(spec=MusicProvider)
    provider.has_available_stream_slot = has_slot
    provider.get_stream_details = AsyncMock(
        return_value=_streamdetails(ITEM_ID, MediaType.SOUND_EFFECT, instance)
    )
    return provider


async def test_mapping_quality_order_is_preserved_when_first_provider_is_busy() -> None:
    """Capacity does not reorder a higher-quality mapping behind a lower-quality one."""
    busy_instance = "tidal--busy"
    available_instance = "tidal--available"
    busy = _music_provider(busy_instance, has_slot=False)
    available = _music_provider(available_instance)
    audio = _audio({busy_instance: busy, available_instance: available})

    streamdetails = await audio.get_stream_details(
        queue_item=_queue_item(
            _mapping(busy_instance, content_type=ContentType.FLAC),
            _mapping(available_instance),
        )
    )

    assert streamdetails.provider == busy_instance
    busy.get_stream_details.assert_awaited_once()
    available.get_stream_details.assert_not_awaited()


async def test_busy_instance_preserves_playback_user_steering_order() -> None:
    """A busy steered instance stays first; capacity is handled while acquiring the source."""
    busy_instance = "tidal--preferred"
    available_instance = "tidal--fallback"
    busy = _music_provider(busy_instance, has_slot=False)
    available = _music_provider(available_instance)
    audio = _audio({busy_instance: busy, available_instance: available}, owned=[busy_instance])

    streamdetails = await audio.get_stream_details(
        queue_item=_queue_item(
            _mapping(busy_instance, content_type=ContentType.FLAC),
            _mapping(available_instance),
        )
    )

    assert streamdetails.provider == busy_instance
    busy.get_stream_details.assert_awaited_once()
    available.get_stream_details.assert_not_awaited()


async def test_excluded_instance_is_skipped_including_its_cached_details() -> None:
    """An excluded instance is passed over, and its unexpired details are not reused."""
    excluded_instance = "tidal--busy"
    available_instance = "tidal--available"
    excluded = _music_provider(excluded_instance)
    available = _music_provider(available_instance)
    queue_item = _queue_item(
        _mapping(excluded_instance, content_type=ContentType.FLAC),
        _mapping(available_instance),
    )
    queue_item.streamdetails = _streamdetails(ITEM_ID, MediaType.SOUND_EFFECT, excluded_instance)
    audio = _audio({excluded_instance: excluded, available_instance: available})

    streamdetails = await audio.get_stream_details(
        queue_item=queue_item,
        excluded_provider_instances={excluded_instance},
    )

    assert streamdetails.provider == available_instance
    excluded.get_stream_details.assert_not_awaited()


async def test_the_pinned_copy_is_tried_before_a_better_one() -> None:
    """The copy a container listed plays first, ahead of a better and an own-account copy."""
    pinned_instance = "tidal--lofi"
    other_instance = "qobuz--hifi"
    pinned = _music_provider(pinned_instance)
    other = _music_provider(other_instance)
    audio = _audio({pinned_instance: pinned, other_instance: other}, owned=[other_instance])
    queue_item = _pinned_to(
        _queue_item(
            _mapping(pinned_instance),
            _mapping(other_instance, content_type=ContentType.FLAC),
        ),
        pinned_instance,
    )

    streamdetails = await audio.get_stream_details(queue_item=queue_item)

    assert streamdetails.provider == pinned_instance
    other.get_stream_details.assert_not_awaited()


@pytest.mark.parametrize(
    ("channels", "surround_type", "stereo_type", "plays"),
    [
        (6, ContentType.EAC3, ContentType.FLAC, "surround"),
        (2, ContentType.FLAC, ContentType.MP3, "stereo"),
    ],
    ids=["a surround player", "a stereo player"],
)
async def test_the_copy_whose_channels_fit_the_player_plays(
    channels: int, surround_type: ContentType, stereo_type: ContentType, plays: str
) -> None:
    """A track plays from the copy that fits the player of its queue, over a better copy."""
    providers = {name: _music_provider(name) for name in ("tidal--surround", "qobuz--stereo")}
    surround = _mapping("tidal--surround", content_type=surround_type)
    surround.audio_format.channels = 6
    audio = _audio(providers, channels=channels)

    streamdetails = await audio.get_stream_details(
        queue_item=_queue_item(surround, _mapping("qobuz--stereo", content_type=stereo_type))
    )

    assert streamdetails.provider.endswith(plays)


async def test_an_excluded_pinned_instance_is_passed_over() -> None:
    """The pin does not revive an excluded instance; the next copy in line plays instead."""
    pinned_instance = "tidal--lofi"
    other_instance = "qobuz--hifi"
    pinned = _music_provider(pinned_instance)
    other = _music_provider(other_instance)
    audio = _audio({pinned_instance: pinned, other_instance: other})
    queue_item = _pinned_to(
        _queue_item(
            _mapping(pinned_instance),
            _mapping(other_instance, content_type=ContentType.FLAC),
        ),
        pinned_instance,
    )

    streamdetails = await audio.get_stream_details(
        queue_item=queue_item, excluded_provider_instances={pinned_instance}
    )

    assert streamdetails.provider == other_instance
    pinned.get_stream_details.assert_not_awaited()


async def test_the_pinned_copy_is_passed_over_when_every_track_is_ranked_on_its_own() -> None:
    """With best quality for every track, a better copy plays instead of the listed one."""
    pinned_instance = "tidal--lofi"
    other_instance = "qobuz--hifi"
    pinned = _music_provider(pinned_instance)
    other = _music_provider(other_instance)
    audio = _audio(
        {pinned_instance: pinned, other_instance: other},
        mode=StreamSourceMode.BEST_QUALITY_PER_TRACK,
    )
    queue_item = _pinned_to(
        _queue_item(
            _mapping(pinned_instance),
            _mapping(other_instance, content_type=ContentType.FLAC),
            item_type=Track,
        ),
        pinned_instance,
    )

    streamdetails = await audio.get_stream_details(queue_item=queue_item)

    assert streamdetails.provider == other_instance
    pinned.get_stream_details.assert_not_awaited()


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (StreamSourceMode.PREFER_LOCAL, "filesystem_local--files"),
        (StreamSourceMode.BEST_QUALITY, "tidal--hifi"),
    ],
    ids=["prefer local", "best quality"],
)
async def test_a_local_copy_plays_before_a_better_streaming_one_when_preferring_local(
    mode: StreamSourceMode, expected: str
) -> None:
    """Preferring local plays a local MP3 ahead of a streaming FLAC, which wins by default."""
    local_instance = "filesystem_local--files"
    streaming_instance = "tidal--hifi"
    local = _music_provider(local_instance)
    streaming = _music_provider(streaming_instance)
    audio = _audio({local_instance: local, streaming_instance: streaming}, mode=mode)
    local.is_streaming_provider = False

    streamdetails = await audio.get_stream_details(
        queue_item=_queue_item(
            _mapping(local_instance),
            _mapping(streaming_instance, content_type=ContentType.FLAC),
            item_type=Track,
        )
    )

    assert streamdetails.provider == expected


@pytest.mark.parametrize("mode", list(StreamSourceMode))
async def test_an_audiobook_plays_from_the_account_it_was_started_from(
    mode: StreamSourceMode,
) -> None:
    """Of two equal accounts of one service, the one the audiobook was started from plays."""
    first_instance = "spotify--first"
    second_instance = "spotify--second"
    first = _music_provider(first_instance)
    second = _music_provider(second_instance)
    audio = _audio({first_instance: first, second_instance: second}, mode=mode)
    audiobook = Audiobook(
        item_id="7",
        provider="library",
        name="Dune",
        provider_mappings={_mapping(first_instance), _mapping(second_instance)},
    )
    queue_item = QueueItem(
        userid=USER_ID,
        queue_id="q1",
        queue_item_id="qi1",
        name="Dune",
        duration=None,
        media_item=audiobook,
        origin=QueueItemOrigin(provider_instance=second_instance, item_id=ITEM_ID),
    )

    streamdetails = await audio.get_stream_details(queue_item=queue_item)

    # without the pin the first account would win the tie-break on its instance id
    assert streamdetails.provider == second_instance
    first.get_stream_details.assert_not_awaited()


@pytest.mark.parametrize("mode", list(StreamSourceMode))
async def test_an_episode_plays_from_the_service_it_was_started_from(
    mode: StreamSourceMode,
) -> None:
    """Of an episode on gPodder and on Spotify, the copy it was started from plays."""
    gpodder_instance = "gpodder--feeds"
    spotify_instance = "spotify--podcasts"
    gpodder = _music_provider(gpodder_instance)
    spotify = _music_provider(spotify_instance)
    audio = _audio({gpodder_instance: gpodder, spotify_instance: spotify}, mode=mode)
    episode = PodcastEpisode(
        item_id=ITEM_ID,
        provider=spotify_instance,
        name="Episode 1",
        provider_mappings={_mapping(gpodder_instance), _mapping(spotify_instance)},
        position=1,
        podcast=ItemMapping(
            media_type=MediaType.PODCAST, item_id="show", provider=spotify_instance, name="Show"
        ),
    )
    queue_item = QueueItem(
        userid=USER_ID,
        queue_id="q1",
        queue_item_id="qi1",
        name="Episode 1",
        duration=None,
        media_item=episode,
        origin=QueueItemOrigin(provider_instance=spotify_instance, item_id=ITEM_ID),
    )

    streamdetails = await audio.get_stream_details(queue_item=queue_item)

    # without the pin gPodder would win the tie-break on its instance id
    assert streamdetails.provider == spotify_instance
    gpodder.get_stream_details.assert_not_awaited()


async def test_mapping_falls_back_to_compatible_streaming_provider_instance() -> None:
    """The same mapping item ID is retried on another loaded instance of its streaming domain."""
    primary_instance = "tidal--primary"
    fallback_instance = "tidal--fallback"
    primary = _music_provider(primary_instance)
    fallback = _music_provider(fallback_instance)
    audio = _audio({primary_instance: primary, fallback_instance: fallback})
    cast("MagicMock", audio.mass).providers = [primary, fallback]

    streamdetails = await audio.get_stream_details(
        queue_item=_queue_item(_mapping(primary_instance)),
        excluded_provider_instances={primary_instance},
    )

    assert streamdetails.provider == fallback_instance
    primary.get_stream_details.assert_not_awaited()
    fallback.get_stream_details.assert_awaited_once_with(ITEM_ID, MediaType.SOUND_EFFECT)


async def test_playback_user_steers_compatible_instance_within_mapping() -> None:
    """Playback-user steering picks its compatible instance without changing mapping order."""
    primary_instance = "tidal--primary"
    preferred_instance = "tidal--preferred"
    primary = _music_provider(primary_instance)
    preferred = _music_provider(preferred_instance)
    audio = _audio(
        {primary_instance: primary, preferred_instance: preferred}, owned=[preferred_instance]
    )
    cast("MagicMock", audio.mass).providers = [primary, preferred]

    streamdetails = await audio.get_stream_details(
        queue_item=_queue_item(_mapping(primary_instance))
    )

    assert streamdetails.provider == preferred_instance
    preferred.get_stream_details.assert_awaited_once_with(ITEM_ID, MediaType.SOUND_EFFECT)
    primary.get_stream_details.assert_not_awaited()


async def test_a_sibling_account_with_a_mapping_of_its_own_is_ranked_on_that_mapping() -> None:
    """
    An account that maps the item itself is ranked on its own mapping, not on its sibling's.

    Every account of a streaming catalog resolves the same item id, so such an account turns
    up both as the mapped instance of its own mapping and as a stand-in for the sibling's;
    the own mapping backs the candidate, so the account's own quality decides its place.
    """
    hifi_instance = "tidal--hifi"
    lofi_instance = "tidal--lofi"
    other_instance = "spotify--other"
    hifi = _music_provider(hifi_instance)
    hifi.get_stream_details = AsyncMock(side_effect=MediaNotFoundError("gone"))
    lofi = _music_provider(lofi_instance)
    other = _music_provider(other_instance)
    audio = _audio({hifi_instance: hifi, lofi_instance: lofi, other_instance: other})
    cast("MagicMock", audio.mass).providers = [hifi, lofi, other]

    streamdetails = await audio.get_stream_details(
        queue_item=_queue_item(
            _mapping(hifi_instance, content_type=ContentType.FLAC),
            _mapping(lofi_instance),
            _mapping(other_instance, content_type=ContentType.OGG),
        )
    )

    # the lossy account is ranked on its own mapping, behind the other service's better copy
    assert streamdetails.provider == other_instance
    lofi.get_stream_details.assert_not_awaited()


async def test_an_account_without_a_mapping_stands_in_on_the_siblings_best_mapping() -> None:
    """An account that lacks a mapping of its own is credited with its siblings' best copy."""
    lofi_instance = "tidal--a"
    hifi_instance = "tidal--b"
    standin_instance = "tidal--c"
    other_instance = "spotify--other"
    lofi = _music_provider(lofi_instance)
    hifi = _music_provider(hifi_instance)
    standin = _music_provider(standin_instance)
    other = _music_provider(other_instance)
    audio = _audio(
        {
            lofi_instance: lofi,
            hifi_instance: hifi,
            standin_instance: standin,
            other_instance: other,
        }
    )
    cast("MagicMock", audio.mass).providers = [lofi, hifi, standin, other]

    streamdetails = await audio.get_stream_details(
        queue_item=_queue_item(
            _mapping(lofi_instance),
            _mapping(hifi_instance, content_type=ContentType.FLAC),
            _mapping(other_instance, content_type=ContentType.OGG),
        ),
        excluded_provider_instances={lofi_instance, hifi_instance},
    )

    # backed by the lossless sibling mapping, the stand-in ranks ahead of the other
    # service's lossy copy
    assert streamdetails.provider == standin_instance
    other.get_stream_details.assert_not_awaited()


async def test_an_account_that_no_longer_finds_the_item_is_no_stand_in_for_it() -> None:
    """An account whose own mapping of the item is unavailable is not retried as a stand-in."""
    hifi_instance = "tidal--hifi"
    gone_instance = "tidal--gone"
    other_instance = "spotify--other"
    hifi = _music_provider(hifi_instance)
    gone = _music_provider(gone_instance)
    other = _music_provider(other_instance)
    audio = _audio({hifi_instance: hifi, gone_instance: gone, other_instance: other})
    cast("MagicMock", audio.mass).providers = [hifi, gone, other]
    gone_mapping = _mapping(gone_instance, content_type=ContentType.FLAC)
    gone_mapping.available = False

    streamdetails = await audio.get_stream_details(
        queue_item=_queue_item(
            _mapping(hifi_instance, content_type=ContentType.FLAC),
            gone_mapping,
            _mapping(other_instance),
        ),
        excluded_provider_instances={hifi_instance},
    )

    assert streamdetails.provider == other_instance
    gone.get_stream_details.assert_not_awaited()


async def test_a_sibling_account_with_a_mapping_of_its_own_is_marked_on_that_mapping() -> None:
    """An account that maps the item itself marks its own mapping when it no longer finds it."""
    hifi_instance = "tidal--hifi"
    lofi_instance = "tidal--lofi"
    hifi = _music_provider(hifi_instance)
    lofi = _music_provider(lofi_instance)
    lofi.get_stream_details = AsyncMock(side_effect=MediaNotFoundError("gone"))
    audio = _audio({hifi_instance: hifi, lofi_instance: lofi})
    cast("MagicMock", audio.mass).providers = [hifi, lofi]
    lofi_mapping = _mapping(lofi_instance)
    queue_item = _queue_item(_mapping(hifi_instance, content_type=ContentType.FLAC), lofi_mapping)

    with pytest.raises(MediaNotFoundError):
        await audio.get_stream_details(
            queue_item=queue_item, excluded_provider_instances={hifi_instance}
        )

    mark = cast("MagicMock", audio.mass).music.mark_provider_mapping_unavailable
    mark.assert_called_once_with(queue_item.media_item, lofi_mapping)


async def test_playback_user_steering_precedes_cross_domain_quality() -> None:
    """A lower-quality steered mapping is tried before widening to a higher-quality one."""
    high_quality_instance = "tidal--high"
    preferred_instance = "spotify--preferred"
    high_quality = _music_provider(high_quality_instance)
    preferred = _music_provider(preferred_instance)
    audio = _audio(
        {high_quality_instance: high_quality, preferred_instance: preferred},
        owned=[preferred_instance],
    )

    streamdetails = await audio.get_stream_details(
        queue_item=_queue_item(
            _mapping(high_quality_instance, content_type=ContentType.FLAC),
            _mapping(preferred_instance),
        )
    )

    assert streamdetails.provider == preferred_instance
    preferred.get_stream_details.assert_awaited_once()
    high_quality.get_stream_details.assert_not_awaited()


async def test_concurrent_callers_for_one_queue_item_share_one_resolution() -> None:
    """Two callers resolving the same queue item at once ask the provider only once."""
    calls: list[str] = []
    release = asyncio.Event()

    async def _slow(item_id: str, media_type: MediaType) -> StreamDetails:
        calls.append(item_id)
        await release.wait()
        return _streamdetails(item_id, media_type, INSTANCE)

    provider = MagicMock()
    provider.get_stream_details = _slow
    audio = _audio({INSTANCE: provider})
    queue_item = _queue_item(_mapping(INSTANCE))

    first = asyncio.create_task(audio.get_stream_details(queue_item=queue_item))
    second = asyncio.create_task(audio.get_stream_details(queue_item=queue_item))
    await asyncio.sleep(0)
    release.set()
    first_details, second_details = await asyncio.gather(first, second)

    assert calls == [ITEM_ID]
    assert first_details is second_details
    assert queue_item.streamdetails is first_details
