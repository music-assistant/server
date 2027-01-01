"""Tests for the capacity-aware source selection behind ``get_audio_buffer``."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator
from functools import partial
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    ProviderSharing,
    ProviderType,
    SharedPlayback,
    StreamType,
)
from music_assistant_models.errors import (
    AudioError,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    RateLimited,
    RetriesExhausted,
)
from music_assistant_models.media_items import AudioFormat, ProviderMapping, SoundEffect
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.helpers.throttle_retry import (
    RequestPriority,
    current_priority,
    request_priority,
)
from music_assistant.models.music_provider import (
    MusicProvider,
    ProviderPlayingElsewhereError,
    ProviderStreamHeldError,
    ProviderStreamLimitError,
)
from tests.common import set_music_source_access

BUSY_INSTANCE = "service--busy"
FALLBACK_INSTANCE = "service--fallback"
ITEM_ID = "item-1"
USER_ID = "listener"
OTHER_USER_ID = "housemate"
# a capacity budget no test outlasts, however slow the machine: what a test sees is
# decided by its mocks, and nothing in it waits for a source for real
AMPLE_BUDGET = 60.0


def _mapping(instance: str, quality: ContentType = ContentType.MP3) -> ProviderMapping:
    """Build a streamable provider mapping."""
    return ProviderMapping(
        item_id=ITEM_ID,
        provider_domain=instance.split("--", maxsplit=1)[0],
        provider_instance=instance,
        audio_format=AudioFormat(content_type=quality),
    )


def _streamdetails(instance: str) -> StreamDetails:
    """Build HTTP stream details for one provider instance."""
    return StreamDetails(
        provider=instance,
        item_id=ITEM_ID,
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.SOUND_EFFECT,
        stream_type=StreamType.HTTP,
        path="http://test.invalid/item.mp3",
        duration=30,
    )


def _queue_item(*mappings: ProviderMapping) -> QueueItem:
    """Build a queue item with the given provider mappings."""
    media_item = SoundEffect(
        item_id=ITEM_ID,
        provider=mappings[0].provider_instance,
        name="Effect",
        provider_mappings=set(mappings),
    )
    return QueueItem(
        userid=USER_ID,
        queue_id="queue-1",
        queue_item_id="queue-item-1",
        name="Effect",
        duration=30,
        media_item=media_item,
    )


def _limit_error(instance: str) -> ProviderStreamLimitError:
    """Build a typed source-capacity error for a provider instance."""
    provider = MagicMock(spec=MusicProvider)
    provider.max_concurrent_streams = 1
    provider.name = "Limited"
    provider.instance_id = instance
    return ProviderStreamLimitError(provider, 0)


def _held_error(instance: str) -> ProviderStreamHeldError:
    """Build the refusal for a provider instance whose only slot a realtime playback holds."""
    provider = MagicMock(spec=MusicProvider)
    provider.max_concurrent_streams = 1
    provider.name = "Limited"
    provider.instance_id = instance
    holder = MagicMock(queue_id="living_room")
    holder.display_name = "Living Room"
    return ProviderStreamHeldError(provider, holder, "living_room")


def _refuse_busy(instance: str, _queue_id: str) -> None:
    """Stand in for the queues controller refusing the busy instance's held slot."""
    if instance == BUSY_INSTANCE:
        raise _held_error(instance)


def _music_provider(instance: str, has_slot: bool) -> MagicMock:
    """Build a loaded streaming provider instance that resolves its own stream details."""
    provider = MagicMock(spec=MusicProvider)
    provider.instance_id = instance
    provider.domain = instance.split("--", maxsplit=1)[0]
    provider.type = ProviderType.MUSIC
    provider.available = True
    provider.is_streaming_provider = True
    provider.has_available_stream_slot = has_slot
    provider.get_stream_details = AsyncMock(return_value=_streamdetails(instance))
    provider.playing_elsewhere = AsyncMock(return_value=None)
    return provider


def _mass(
    providers: dict[str, MagicMock] | None = None,
    access: dict[str, ProviderAccess | None] | None = None,
) -> MagicMock:
    """
    Build a mass double that resolves the given provider instances.

    :param providers: The loaded provider instances, by instance id.
    :param access: Access records to configure the music sources with, which also gives the
        queue a playback user. Omit for a queue that has none.
    """
    mass = MagicMock()
    if providers is None:
        mass.get_provider.return_value = MagicMock()
    else:
        mass.providers = list(providers.values())
        mass.get_provider.side_effect = lambda instance, **_kwargs: providers.get(instance)
    mass.player_queues.queue_data_or_none.return_value = None
    mass.player_queues.has_stream_slot_to_take_over.return_value = False
    mass.player_queues.refuse_held_stream_slot.return_value = None
    mass.webserver.auth.get_user = AsyncMock(return_value=None)
    if access is not None:
        mass.webserver.auth.get_user = AsyncMock(
            return_value=User(user_id=USER_ID, username=USER_ID, role=UserRole.USER)
        )
        set_music_source_access(mass, access)
    mass.streams.get_config_value.return_value = -17
    mass.streams.audio.queue_channel_count.return_value = 2
    return mass


async def test_reselects_another_mapping_after_a_capacity_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source that has no free slot is replaced with another compatible mapping."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    queue_item.streamdetails = _streamdetails(BUSY_INSTANCE)
    audio = StreamsAudio(_mass())
    fallback_details = _streamdetails(FALLBACK_INSTANCE)
    audio.get_stream_details = AsyncMock(return_value=fallback_details)  # type: ignore[method-assign]
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), expected_buffer])
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    assert queue_item.streamdetails is fallback_details
    assert audio.get_stream_details.await_args is not None
    assert audio.get_stream_details.await_args.kwargs["excluded_provider_instances"] == {
        BUSY_INSTANCE
    }


@pytest.mark.parametrize(
    ("expired", "buffer_valid"), [(False, None), (True, None), (True, False), (True, True)]
)
async def test_buffering_rechecks_expired_preloaded_stream_details(
    monkeypatch: pytest.MonkeyPatch, expired: bool, buffer_valid: bool | None
) -> None:
    """Start the next track with a live source URL or audio that was already buffered."""
    provider = _music_provider(BUSY_INSTANCE, has_slot=True)
    audio = StreamsAudio(_mass({BUSY_INSTANCE: provider}, {BUSY_INSTANCE: None}))
    queue_item = _queue_item(_mapping(BUSY_INSTANCE))
    cached = _streamdetails(BUSY_INSTANCE)
    cached.path = "http://test.invalid/preloaded.mp3"
    if expired:
        cached.created_at = time.time() - cached.expiration - 1
    queue_item.streamdetails = cached
    expected_buffer = MagicMock(spec=AudioBuffer)
    existing_buffer = MagicMock(spec=AudioBuffer) if buffer_valid is not None else None
    if existing_buffer is not None:
        existing_buffer.has_error = False
        existing_buffer.is_valid.return_value = buffer_valid
        cached.buffer = existing_buffer
        if buffer_valid:
            expected_buffer = existing_buffer

    async def open_source(*, streamdetails: StreamDetails, **_kwargs: object) -> AudioBuffer:
        if expired and not buffer_valid and streamdetails.path == cached.path:
            raise AudioError("HTTP error 404 Not Found")
        return expected_buffer

    monkeypatch.setattr(AudioBuffer, "get_buffer", open_source)

    assert await audio.get_audio_buffer(queue_item, reason="prepare_next") is expected_buffer
    if expired and not buffer_valid:
        provider.get_stream_details.assert_awaited_once()
        assert queue_item.streamdetails is not cached
        if existing_buffer is not None:
            existing_buffer.release_if_unneeded.assert_called_once_with()
    else:
        provider.get_stream_details.assert_not_awaited()
        assert queue_item.streamdetails is cached


async def test_seek_past_buffered_audio_refreshes_expired_stream_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read position determines reuse while the playback start is preserved."""
    provider = _music_provider(BUSY_INSTANCE, has_slot=True)
    refreshed = _streamdetails(BUSY_INSTANCE)
    refreshed.allow_seek = True
    provider.get_stream_details.return_value = refreshed
    audio = StreamsAudio(_mass({BUSY_INSTANCE: provider}, {BUSY_INSTANCE: None}))
    queue_item = _queue_item(_mapping(BUSY_INSTANCE))
    cached = _streamdetails(BUSY_INSTANCE)
    cached.allow_seek = True
    cached.seek_position = 12.25
    cached.created_at = time.time() - cached.expiration - 1
    cached.buffer = MagicMock(spec=AudioBuffer)
    cached.buffer.has_error = False
    cached.buffer.is_valid.side_effect = lambda position_ms: 10_000 <= position_ms < 20_000
    queue_item.streamdetails = cached
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(return_value=expected_buffer)
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    assert await audio.get_audio_buffer(queue_item, seek_position_ms=25_500) is expected_buffer

    provider.get_stream_details.assert_awaited_once_with(ITEM_ID, MediaType.SOUND_EFFECT)
    assert queue_item.streamdetails is refreshed
    assert refreshed.seek_position == 12.25
    assert get_buffer.await_args is not None
    assert get_buffer.await_args.kwargs["streamdetails"] is refreshed
    assert get_buffer.await_args.kwargs["seek_position_ms"] == 25_500


@pytest.mark.parametrize(
    "refresh_error",
    [
        MediaNotFoundError("not here"),
        RateLimited("slow down", backoff_time=3600),
        RetriesExhausted("Not retrying, asked to wait 3600 seconds"),
    ],
    ids=["not_found", "rate_limited", "retries_exhausted"],
)
async def test_failed_expired_stream_refresh_is_reported_as_a_source_failure(
    monkeypatch: pytest.MonkeyPatch, refresh_error: MusicAssistantError
) -> None:
    """A failed refresh ends the item stream and counts against its queue session."""
    provider = _music_provider(BUSY_INSTANCE, has_slot=True)
    provider.get_stream_details.side_effect = refresh_error
    mass = _mass({BUSY_INSTANCE: provider}, {BUSY_INSTANCE: None})
    audio = StreamsAudio(mass)
    queue_item = _queue_item(_mapping(BUSY_INSTANCE))
    cached = _streamdetails(BUSY_INSTANCE)
    cached.created_at = time.time() - cached.expiration - 1
    cached.loudness = -10.0
    queue_item.streamdetails = cached
    get_buffer = AsyncMock()
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)
    pcm_format = AudioFormat(content_type=ContentType.PCM_S16LE)
    session_id = "session-1"

    chunks = [
        chunk
        async for chunk in audio.get_queue_item_stream(
            queue_item, pcm_format, raise_on_error=False, session_id=session_id
        )
    ]

    assert chunks == []
    assert cached.stream_error is True
    mass.player_queues.report_source_failure.assert_called_once_with(queue_item, session_id)
    provider.get_stream_details.assert_awaited_once_with(ITEM_ID, MediaType.SOUND_EFFECT)
    get_buffer.assert_not_awaited()


async def test_falls_back_to_a_compatible_instance_of_the_same_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One mapping is retried on another loaded instance of its streaming catalog."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    primary = _music_provider(BUSY_INSTANCE, has_slot=False)
    fallback = _music_provider(FALLBACK_INSTANCE, has_slot=True)
    audio = StreamsAudio(_mass({BUSY_INSTANCE: primary, FALLBACK_INSTANCE: fallback}))
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), expected_buffer])
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    assert queue_item.streamdetails is not None
    assert queue_item.streamdetails.provider == FALLBACK_INSTANCE
    # every candidate is probed (0s) while a reselection can still follow; a slot
    # snapshot is never trusted, so a free fallback still acquires instantly
    assert get_buffer.await_args_list[0].kwargs["source_wait_timeout"] == 0
    assert get_buffer.await_args_list[1].kwargs["source_wait_timeout"] == 0
    fallback.get_stream_details.assert_awaited_once_with(ITEM_ID, MediaType.SOUND_EFFECT)


async def test_a_free_slot_on_a_blocked_source_is_never_borrowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another member's account is not a stand-in for a saturated source of the listener."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    saturated = _music_provider(BUSY_INSTANCE, has_slot=False)
    blocked = _music_provider(FALLBACK_INSTANCE, has_slot=True)
    audio = StreamsAudio(
        _mass(
            {BUSY_INSTANCE: saturated, FALLBACK_INSTANCE: blocked},
            access={
                BUSY_INSTANCE: ProviderAccess(owner=USER_ID, sharing=ProviderSharing.PRIVATE),
                FALLBACK_INSTANCE: ProviderAccess(
                    owner=OTHER_USER_ID, sharing=ProviderSharing.PRIVATE
                ),
            },
        )
    )
    monkeypatch.setattr(
        AudioBuffer, "get_buffer", AsyncMock(side_effect=_limit_error(BUSY_INSTANCE))
    )

    with pytest.raises(ProviderStreamLimitError):
        await audio.get_audio_buffer(queue_item, reason="streaming", capacity_wait_timeout=0.2)

    blocked.get_stream_details.assert_not_awaited()


async def test_a_shared_account_of_an_own_service_is_never_borrowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saturated account of the listener does not hand the play to a shared one beside it."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    saturated = _music_provider(BUSY_INSTANCE, has_slot=False)
    shared = _music_provider(FALLBACK_INSTANCE, has_slot=True)
    audio = StreamsAudio(
        _mass(
            {BUSY_INSTANCE: saturated, FALLBACK_INSTANCE: shared},
            access={
                BUSY_INSTANCE: ProviderAccess(owner=USER_ID, sharing=ProviderSharing.PRIVATE),
                FALLBACK_INSTANCE: ProviderAccess(
                    owner=OTHER_USER_ID, sharing=ProviderSharing.EVERYONE
                ),
            },
        )
    )
    monkeypatch.setattr(
        AudioBuffer, "get_buffer", AsyncMock(side_effect=_limit_error(BUSY_INSTANCE))
    )

    with pytest.raises(ProviderStreamLimitError):
        await audio.get_audio_buffer(queue_item, reason="streaming", capacity_wait_timeout=0.2)

    shared.get_stream_details.assert_not_awaited()


async def test_a_shared_account_stands_in_without_an_own_account_of_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an account of the service, the listener plays through the shared one."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    saturated = _music_provider(BUSY_INSTANCE, has_slot=False)
    shared = _music_provider(FALLBACK_INSTANCE, has_slot=True)
    audio = StreamsAudio(
        _mass(
            {BUSY_INSTANCE: saturated, FALLBACK_INSTANCE: shared},
            access={
                BUSY_INSTANCE: ProviderAccess(
                    owner=OTHER_USER_ID, sharing=ProviderSharing.EVERYONE
                ),
                FALLBACK_INSTANCE: ProviderAccess(
                    owner=OTHER_USER_ID, sharing=ProviderSharing.EVERYONE
                ),
            },
        )
    )
    expected_buffer = MagicMock(spec=AudioBuffer)
    monkeypatch.setattr(
        AudioBuffer,
        "get_buffer",
        AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), expected_buffer]),
    )

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    assert queue_item.streamdetails is not None
    assert queue_item.streamdetails.provider == FALLBACK_INSTANCE
    shared.get_stream_details.assert_awaited_once_with(ITEM_ID, MediaType.SOUND_EFFECT)


async def test_an_account_set_to_step_in_serves_once_the_own_one_is_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A busy own account hands the play to an account shared to step in for it."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    own = _music_provider(BUSY_INSTANCE, has_slot=False)
    stand_in = _music_provider(FALLBACK_INSTANCE, has_slot=True)
    audio = StreamsAudio(
        _mass(
            {BUSY_INSTANCE: own, FALLBACK_INSTANCE: stand_in},
            access={
                BUSY_INSTANCE: ProviderAccess(owner=USER_ID, sharing=ProviderSharing.PRIVATE),
                FALLBACK_INSTANCE: ProviderAccess(
                    owner=OTHER_USER_ID,
                    sharing=ProviderSharing.EVERYONE,
                    shared_playback=SharedPlayback.WHEN_BUSY,
                ),
            },
        )
    )
    expected_buffer = MagicMock(spec=AudioBuffer)
    monkeypatch.setattr(
        AudioBuffer,
        "get_buffer",
        AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), expected_buffer]),
    )

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    assert queue_item.streamdetails is not None
    assert queue_item.streamdetails.provider == FALLBACK_INSTANCE
    # the own account was tried first, while it still looked free
    own.get_stream_details.assert_awaited_once()


async def test_an_account_set_to_step_in_never_goes_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither the copy the listing pinned nor a better copy puts it ahead of the own one."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.MP3), _mapping(FALLBACK_INSTANCE, ContentType.FLAC)
    )
    queue_item.origin = MagicMock(provider_instance=FALLBACK_INSTANCE, item_id=ITEM_ID)
    own = _music_provider(BUSY_INSTANCE, has_slot=True)
    stand_in = _music_provider(FALLBACK_INSTANCE, has_slot=True)
    audio = StreamsAudio(
        _mass(
            {BUSY_INSTANCE: own, FALLBACK_INSTANCE: stand_in},
            access={
                BUSY_INSTANCE: ProviderAccess(owner=USER_ID, sharing=ProviderSharing.PRIVATE),
                FALLBACK_INSTANCE: ProviderAccess(
                    owner=OTHER_USER_ID,
                    sharing=ProviderSharing.EVERYONE,
                    shared_playback=SharedPlayback.WHEN_BUSY,
                ),
            },
        )
    )
    monkeypatch.setattr(AudioBuffer, "get_buffer", AsyncMock(return_value=MagicMock()))

    await audio.get_audio_buffer(queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET)

    assert queue_item.streamdetails is not None
    assert queue_item.streamdetails.provider == BUSY_INSTANCE
    stand_in.get_stream_details.assert_not_awaited()


async def test_the_owner_takes_the_account_back_rather_than_play_from_a_stand_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queue that borrows the owner's account gives it up, though an account to step in is free."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    own = _music_provider(BUSY_INSTANCE, has_slot=False)
    stand_in = _music_provider(FALLBACK_INSTANCE, has_slot=True)
    mass = _mass(
        {BUSY_INSTANCE: own, FALLBACK_INSTANCE: stand_in},
        access={
            BUSY_INSTANCE: ProviderAccess(owner=USER_ID, sharing=ProviderSharing.EVERYONE),
            FALLBACK_INSTANCE: ProviderAccess(
                owner=OTHER_USER_ID,
                sharing=ProviderSharing.EVERYONE,
                shared_playback=SharedPlayback.WHEN_BUSY,
            ),
        },
    )
    mass.player_queues.has_stream_slot_to_take_over.return_value = True
    mass.player_queues.take_over_stream_slot = AsyncMock(return_value=True)
    audio = StreamsAudio(mass)
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), expected_buffer])
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    assert queue_item.streamdetails is not None
    assert queue_item.streamdetails.provider == BUSY_INSTANCE
    mass.player_queues.take_over_stream_slot.assert_awaited_once_with(
        BUSY_INSTANCE, queue_item.queue_id, False
    )
    # the attempt that found the slot taken was a probe, the wait went to the freed slot
    waits = [call.kwargs["source_wait_timeout"] for call in get_buffer.await_args_list]
    assert waits[0] == 0
    assert waits[1] > 0
    stand_in.get_stream_details.assert_not_awaited()


def _stand_in_audio(own: MagicMock, stand_in: MagicMock) -> StreamsAudio:
    """Build a playback of an item on the listener's own account, with an account to step in."""
    return StreamsAudio(
        _mass(
            {BUSY_INSTANCE: own, FALLBACK_INSTANCE: stand_in},
            access={
                BUSY_INSTANCE: ProviderAccess(owner=USER_ID, sharing=ProviderSharing.PRIVATE),
                FALLBACK_INSTANCE: ProviderAccess(
                    owner=OTHER_USER_ID,
                    sharing=ProviderSharing.EVERYONE,
                    shared_playback=SharedPlayback.WHEN_BUSY,
                ),
            },
        )
    )


def _plays_on(device_name: str, *, taken_over: bool = False) -> AsyncMock:
    """
    Build the playing_elsewhere answer of an account that plays on a device outside MA.

    :param device_name: The device the account plays on.
    :param taken_over: Whether the provider lets a stream take the account over once no
        other source can play the item.
    """
    return AsyncMock(
        side_effect=lambda alternative_available: (
            device_name if alternative_available or not taken_over else None
        )
    )


async def test_an_account_playing_elsewhere_hands_the_play_to_an_account_set_to_step_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The own account is left to the phone it plays on while an account to step in is free."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    own = _music_provider(BUSY_INSTANCE, has_slot=True)
    priorities: list[RequestPriority] = []

    def _on_phone(_alternative_available: bool) -> str:
        priorities.append(current_priority())
        return "Phone"

    own.playing_elsewhere = AsyncMock(side_effect=_on_phone)
    stand_in = _music_provider(FALLBACK_INSTANCE, has_slot=True)
    audio = _stand_in_audio(own, stand_in)
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(return_value=expected_buffer)
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    with request_priority(RequestPriority.HIGH):
        result = await audio.get_audio_buffer(
            queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
        )

    assert result is expected_buffer
    assert queue_item.streamdetails is not None
    assert queue_item.streamdetails.provider == FALLBACK_INSTANCE
    # asked below playback priority, so a Spotify cooldown is waited out rather than sent
    # into, and told that the account to step in can play the item
    own.playing_elsewhere.assert_awaited_once_with(True)
    assert priorities == [RequestPriority.NORMAL]
    # the own account opened no source
    probed = [call.kwargs["streamdetails"].provider for call in get_buffer.await_args_list]
    assert probed == [FALLBACK_INSTANCE]


async def test_an_account_playing_elsewhere_is_taken_over_when_no_other_source_can_play(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the account to step in busy as well, the own account takes the phone over."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    own = _music_provider(BUSY_INSTANCE, has_slot=True)
    own.playing_elsewhere = _plays_on("Phone", taken_over=True)
    stand_in = _music_provider(FALLBACK_INSTANCE, has_slot=False)
    audio = _stand_in_audio(own, stand_in)
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(side_effect=[_limit_error(FALLBACK_INSTANCE), expected_buffer])
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    assert queue_item.streamdetails is not None
    assert queue_item.streamdetails.provider == BUSY_INSTANCE
    assert [call.args for call in own.playing_elsewhere.await_args_list] == [(True,), (False,)]
    probed = [
        (call.kwargs["streamdetails"].provider, call.kwargs["source_wait_timeout"] > 0)
        for call in get_buffer.await_args_list
    ]
    assert probed == [(FALLBACK_INSTANCE, False), (BUSY_INSTANCE, True)]


async def test_the_last_try_goes_to_an_account_playing_elsewhere_before_a_busy_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An account on a phone can start at once, where the busy own account only waits."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    own = _music_provider(BUSY_INSTANCE, has_slot=False)
    stand_in = _music_provider(FALLBACK_INSTANCE, has_slot=True)
    stand_in.playing_elsewhere = _plays_on("Phone", taken_over=True)
    audio = _stand_in_audio(own, stand_in)
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), expected_buffer])
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    assert queue_item.streamdetails is not None
    assert queue_item.streamdetails.provider == FALLBACK_INSTANCE
    assert [call.args for call in stand_in.playing_elsewhere.await_args_list] == [
        (True,),
        (False,),
    ]
    probed = [call.kwargs["streamdetails"].provider for call in get_buffer.await_args_list]
    assert probed == [BUSY_INSTANCE, FALLBACK_INSTANCE]


async def test_an_account_left_playing_elsewhere_is_refused_naming_the_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no other source for the item, the refusal names the device the account plays on."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    own = _music_provider(BUSY_INSTANCE, has_slot=True)
    own.name = "Spotify"
    own.playing_elsewhere = _plays_on("Phone")
    audio = StreamsAudio(_mass({BUSY_INSTANCE: own}))
    get_buffer = AsyncMock()
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    with pytest.raises(ProviderPlayingElsewhereError) as exc_info:
        await audio.get_audio_buffer(
            queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
        )

    assert str(exc_info.value) == "Spotify is already playing on Phone"
    assert exc_info.value.provider_instance == BUSY_INSTANCE
    # told at once that nothing else can play the item, so it is asked only once
    own.playing_elsewhere.assert_awaited_once_with(False)
    get_buffer.assert_not_awaited()
    assert queue_item.available


async def test_a_resumed_buffer_never_asks_where_the_account_plays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item that goes on from its own audio opens no source, so it takes no account over."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    queue_item.streamdetails = _streamdetails(BUSY_INSTANCE)
    own_buffer = MagicMock(spec=AudioBuffer)
    own_buffer.has_error = False
    own_buffer.is_valid.return_value = True
    queue_item.streamdetails.buffer = own_buffer
    own = _music_provider(BUSY_INSTANCE, has_slot=True)
    own.playing_elsewhere = _plays_on("Phone")
    audio = StreamsAudio(_mass({BUSY_INSTANCE: own}))
    monkeypatch.setattr(AudioBuffer, "get_buffer", AsyncMock(return_value=own_buffer))

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is own_buffer
    own.playing_elsewhere.assert_not_awaited()


def _single_source_audio() -> tuple[StreamsAudio, MagicMock, QueueItem]:
    """Build a playback of an item one saturated provider serves, next to a paused queue."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    queue_item.streamdetails = _streamdetails(BUSY_INSTANCE)
    mass = _mass({BUSY_INSTANCE: _music_provider(BUSY_INSTANCE, has_slot=False)})
    mass.player_queues.has_stream_slot_to_take_over.return_value = True
    mass.player_queues.take_over_stream_slot = AsyncMock(return_value=True)
    return StreamsAudio(mass), mass, queue_item


async def test_a_paused_queue_hands_over_the_slot_an_attempt_found_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paused holder turns the first attempt into a probe, then its freed slot is waited for."""
    audio, mass, queue_item = _single_source_audio()
    audio.get_stream_details = AsyncMock()  # type: ignore[method-assign]
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), expected_buffer])
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    mass.player_queues.take_over_stream_slot.assert_awaited_once_with(
        BUSY_INSTANCE, queue_item.queue_id, False
    )
    waits = [call.kwargs["source_wait_timeout"] for call in get_buffer.await_args_list]
    assert waits[0] == 0
    assert waits[1] > 0
    probed = [call.kwargs["streamdetails"].provider for call in get_buffer.await_args_list]
    assert probed == [BUSY_INSTANCE, BUSY_INSTANCE]
    audio.get_stream_details.assert_not_awaited()


async def test_an_attempt_that_needs_no_new_slot_leaves_a_paused_queue_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audio the item already has is reused without taking the paused queue's slot."""
    audio, mass, queue_item = _single_source_audio()
    reused_buffer = MagicMock(spec=AudioBuffer)
    monkeypatch.setattr(AudioBuffer, "get_buffer", AsyncMock(return_value=reused_buffer))

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is reused_buffer
    mass.player_queues.take_over_stream_slot.assert_not_awaited()


async def test_a_paused_queue_that_resumed_leaves_the_budget_to_other_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paused holder that is not stopped after all does not cost the fallback mapping."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    queue_item.streamdetails = _streamdetails(BUSY_INSTANCE)
    mass = _mass()
    mass.player_queues.has_stream_slot_to_take_over.return_value = True
    mass.player_queues.take_over_stream_slot = AsyncMock(return_value=False)
    audio = StreamsAudio(mass)
    fallback_details = _streamdetails(FALLBACK_INSTANCE)
    audio.get_stream_details = AsyncMock(return_value=fallback_details)  # type: ignore[method-assign]
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), expected_buffer])
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    assert queue_item.streamdetails is fallback_details


async def test_a_handover_that_hangs_ends_within_the_capacity_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paused player that never answers its stop can not hold the playback past its budget."""
    audio, mass, queue_item = _single_source_audio()

    async def _never_stops(*_args: object) -> bool:
        await asyncio.Event().wait()
        return True

    mass.player_queues.take_over_stream_slot = AsyncMock(side_effect=_never_stops)
    monkeypatch.setattr(
        AudioBuffer, "get_buffer", AsyncMock(side_effect=_limit_error(BUSY_INSTANCE))
    )

    with pytest.raises(ProviderStreamLimitError):
        await asyncio.wait_for(
            audio.get_audio_buffer(queue_item, reason="streaming", capacity_wait_timeout=0.2),
            timeout=5,
        )


async def test_a_speculative_preparation_never_stops_a_paused_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preparing ahead of playback waits for capacity as before, whoever holds the slot."""
    audio, mass, queue_item = _single_source_audio()
    get_buffer = AsyncMock(side_effect=_limit_error(BUSY_INSTANCE))
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    with pytest.raises(ProviderStreamLimitError):
        await audio.get_audio_buffer(
            queue_item,
            reason="prepare_next",
            capacity_wait_timeout=AMPLE_BUDGET,
            take_over_slots=False,
        )

    mass.player_queues.has_stream_slot_to_take_over.assert_not_called()
    mass.player_queues.take_over_stream_slot.assert_not_awaited()
    assert get_buffer.await_args is not None
    assert get_buffer.await_args.kwargs["source_wait_timeout"] > 0


async def test_all_candidates_busy_ends_in_one_blocking_pass_on_the_best_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With every candidate saturated, the budget is spent waiting on the preferred mapping."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    queue_item.streamdetails = _streamdetails(BUSY_INSTANCE)
    providers = {
        BUSY_INSTANCE: _music_provider(BUSY_INSTANCE, has_slot=False),
        FALLBACK_INSTANCE: _music_provider(FALLBACK_INSTANCE, has_slot=False),
    }
    audio = StreamsAudio(_mass(providers))
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(
        side_effect=[
            _limit_error(BUSY_INSTANCE),
            _limit_error(FALLBACK_INSTANCE),
            expected_buffer,
        ]
    )
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    assert get_buffer.await_count == 3
    # every saturated candidate is only probed, so the budget survives for the final pass
    waits = [call.kwargs["source_wait_timeout"] for call in get_buffer.await_args_list]
    assert waits[0] == 0
    assert waits[1] == 0
    assert waits[2] > 0
    # the single blocking wait is spent on the highest quality mapping, not the last tried
    probed = [call.kwargs["streamdetails"].provider for call in get_buffer.await_args_list]
    assert probed == [BUSY_INSTANCE, FALLBACK_INSTANCE, BUSY_INSTANCE]


async def test_a_held_account_still_lets_another_account_play_the_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A realtime holder on one account refuses nothing while another account can serve."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    queue_item.streamdetails = _streamdetails(BUSY_INSTANCE)
    providers = {
        BUSY_INSTANCE: _music_provider(BUSY_INSTANCE, has_slot=False),
        FALLBACK_INSTANCE: _music_provider(FALLBACK_INSTANCE, has_slot=True),
    }
    mass = _mass(providers)
    mass.player_queues.refuse_held_stream_slot.side_effect = _refuse_busy
    audio = StreamsAudio(mass)
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), expected_buffer])
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    assert queue_item.streamdetails is not None
    assert queue_item.streamdetails.provider == FALLBACK_INSTANCE


async def test_every_account_held_is_refused_instead_of_the_blocking_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a realtime holder on every account, the final pass refuses rather than waits."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    queue_item.streamdetails = _streamdetails(BUSY_INSTANCE)
    providers = {
        BUSY_INSTANCE: _music_provider(BUSY_INSTANCE, has_slot=False),
        FALLBACK_INSTANCE: _music_provider(FALLBACK_INSTANCE, has_slot=False),
    }
    mass = _mass(providers)
    mass.player_queues.refuse_held_stream_slot.side_effect = _refuse_busy
    audio = StreamsAudio(mass)
    get_buffer = AsyncMock(
        side_effect=[_limit_error(BUSY_INSTANCE), _limit_error(FALLBACK_INSTANCE)]
    )
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    with pytest.raises(ProviderStreamHeldError) as exc_info:
        await audio.get_audio_buffer(
            queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
        )

    # both candidates were probed; the blocking wait on the best one was never spent
    waits = [call.kwargs["source_wait_timeout"] for call in get_buffer.await_args_list]
    assert waits == [0, 0]
    assert exc_info.value.provider_instance == BUSY_INSTANCE
    assert exc_info.value.data is not None
    assert exc_info.value.data["queue_id"] == "living_room"


async def test_exhausted_budget_raises_typed_error_and_keeps_the_item_playable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spent capacity budget surfaces the typed error without revoking availability."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    original_details = _streamdetails(BUSY_INSTANCE)
    queue_item.streamdetails = original_details
    audio = StreamsAudio(_mass())
    get_buffer = AsyncMock(side_effect=_limit_error(BUSY_INSTANCE))
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    with pytest.raises(ProviderStreamLimitError):
        await audio.get_audio_buffer(queue_item, reason="streaming", capacity_wait_timeout=0)

    assert queue_item.available
    assert queue_item.streamdetails is original_details
    assert get_buffer.await_count == 1


async def test_capacity_reselection_is_shared_by_concurrent_waiters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Speculative and playback waiters on one item share the single replacement source."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    busy_details = _streamdetails(BUSY_INSTANCE)
    queue_item.streamdetails = busy_details
    audio = StreamsAudio(_mass())
    fallback_details = _streamdetails(FALLBACK_INSTANCE)
    audio.get_stream_details = AsyncMock(return_value=fallback_details)  # type: ignore[method-assign]
    fallback_buffer = MagicMock(spec=AudioBuffer)

    async def _get_buffer(**kwargs: object) -> MagicMock:
        # yield control so both waiters would race without the per-item lock
        await asyncio.sleep(0)
        if kwargs["streamdetails"] is busy_details:
            raise _limit_error(BUSY_INSTANCE)
        return fallback_buffer

    monkeypatch.setattr(AudioBuffer, "get_buffer", _get_buffer)

    results = await asyncio.gather(
        audio.get_audio_buffer(
            queue_item, reason="prepare_next", capacity_wait_timeout=AMPLE_BUDGET
        ),
        audio.get_audio_buffer(queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET),
    )

    assert results[0] is fallback_buffer
    assert results[1] is fallback_buffer
    assert queue_item.streamdetails is fallback_details
    assert audio.get_stream_details.await_count == 1


@pytest.mark.parametrize(
    "reselection_error",
    [
        MediaNotFoundError("not here"),
        RateLimited("slow down", backoff_time=3600),
        RetriesExhausted("Not retrying, asked to wait 3600 seconds"),
    ],
    ids=["not_found", "rate_limited", "retries_exhausted"],
)
async def test_a_failed_reselection_spends_the_budget_on_the_blocked_provider(
    monkeypatch: pytest.MonkeyPatch,
    reselection_error: MusicAssistantError,
) -> None:
    """An unplayable alternative falls back to waiting out the budget on the busy source."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    busy_details = _streamdetails(BUSY_INSTANCE)
    queue_item.streamdetails = busy_details
    providers = {
        BUSY_INSTANCE: _music_provider(BUSY_INSTANCE, has_slot=False),
        FALLBACK_INSTANCE: _music_provider(FALLBACK_INSTANCE, has_slot=True),
    }
    audio = StreamsAudio(_mass(providers))
    # the alternative mapping exists but can not be resolved (e.g. region locked or rate limited)
    audio.get_stream_details = AsyncMock(side_effect=reselection_error)  # type: ignore[method-assign]
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), expected_buffer])
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    # the capacity budget is spent on the blocked provider instead of being abandoned
    assert result is expected_buffer
    assert get_buffer.await_count == 2
    assert get_buffer.await_args_list[0].kwargs["source_wait_timeout"] == 0
    assert get_buffer.await_args_list[1].kwargs["source_wait_timeout"] > 0
    assert get_buffer.await_args_list[1].kwargs["streamdetails"] is busy_details
    assert queue_item.streamdetails is busy_details


async def test_a_broken_alternate_falls_back_to_the_capacity_blocked_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing alternate source must not turn a transient capacity miss into a hard failure."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    busy_details = _streamdetails(BUSY_INSTANCE)
    queue_item.streamdetails = busy_details
    providers = {
        BUSY_INSTANCE: _music_provider(BUSY_INSTANCE, has_slot=False),
        FALLBACK_INSTANCE: _music_provider(FALLBACK_INSTANCE, has_slot=True),
    }
    audio = StreamsAudio(_mass(providers))
    audio.get_stream_details = AsyncMock(return_value=_streamdetails(FALLBACK_INSTANCE))  # type: ignore[method-assign]
    expected_buffer = MagicMock(spec=AudioBuffer)
    get_buffer = AsyncMock(
        side_effect=[
            _limit_error(BUSY_INSTANCE),
            AudioError("alternate source is broken"),
            expected_buffer,
        ]
    )
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
    )

    assert result is expected_buffer
    assert get_buffer.await_count == 3
    # the budget is returned to the blocked source instead of surfacing the alternate's error
    assert get_buffer.await_args_list[2].kwargs["streamdetails"] is busy_details
    assert get_buffer.await_args_list[2].kwargs["source_wait_timeout"] > 0
    assert queue_item.streamdetails is busy_details


async def test_the_final_pass_surfaces_the_blocked_sources_own_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the budget is spent on the preferred source, its real failure is the answer."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    busy_details = _streamdetails(BUSY_INSTANCE)
    queue_item.streamdetails = busy_details
    providers = {
        BUSY_INSTANCE: _music_provider(BUSY_INSTANCE, has_slot=False),
        FALLBACK_INSTANCE: _music_provider(FALLBACK_INSTANCE, has_slot=True),
    }
    audio = StreamsAudio(_mass(providers))
    audio.get_stream_details = AsyncMock(return_value=_streamdetails(FALLBACK_INSTANCE))  # type: ignore[method-assign]
    monkeypatch.setattr(
        AudioBuffer,
        "get_buffer",
        AsyncMock(
            side_effect=[
                _limit_error(BUSY_INSTANCE),
                AudioError("alternate source is broken"),
                AudioError("preferred source is broken"),
            ]
        ),
    )

    with pytest.raises(AudioError, match="preferred source is broken"):
        await audio.get_audio_buffer(
            queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
        )

    assert queue_item.streamdetails is busy_details


async def test_a_provider_backing_off_in_the_final_pass_surfaces_its_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A final pass that resolves no source while a provider backs off reports the back-off."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    queue_item.streamdetails = _streamdetails(BUSY_INSTANCE)
    providers = {
        BUSY_INSTANCE: _music_provider(BUSY_INSTANCE, has_slot=False),
        FALLBACK_INSTANCE: _music_provider(FALLBACK_INSTANCE, has_slot=False),
    }
    audio = StreamsAudio(_mass(providers))
    fallback_details = _streamdetails(FALLBACK_INSTANCE)
    back_off = RetriesExhausted("Not retrying, asked to wait 3600 seconds")
    audio.get_stream_details = AsyncMock(side_effect=[fallback_details, back_off])  # type: ignore[method-assign]
    monkeypatch.setattr(
        AudioBuffer,
        "get_buffer",
        AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), _limit_error(FALLBACK_INSTANCE)]),
    )

    with pytest.raises(RetriesExhausted) as exc_info:
        await audio.get_audio_buffer(
            queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
        )

    assert exc_info.value is back_off
    assert queue_item.streamdetails is fallback_details


@pytest.mark.parametrize(
    "reselection_error",
    [ProviderUnavailableError("gone"), asyncio.CancelledError()],
    ids=["provider_unavailable", "cancelled"],
)
async def test_streamdetails_survive_an_unexpected_reselection_failure(
    monkeypatch: pytest.MonkeyPatch,
    reselection_error: BaseException,
) -> None:
    """No exit path may leave the queue item without stream details."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    busy_details = _streamdetails(BUSY_INSTANCE)
    queue_item.streamdetails = busy_details
    providers = {
        BUSY_INSTANCE: _music_provider(BUSY_INSTANCE, has_slot=False),
        FALLBACK_INSTANCE: _music_provider(FALLBACK_INSTANCE, has_slot=True),
    }
    audio = StreamsAudio(_mass(providers))
    audio.get_stream_details = AsyncMock(side_effect=reselection_error)  # type: ignore[method-assign]
    monkeypatch.setattr(
        AudioBuffer, "get_buffer", AsyncMock(side_effect=_limit_error(BUSY_INSTANCE))
    )

    with pytest.raises(type(reselection_error)):
        await audio.get_audio_buffer(
            queue_item, reason="streaming", capacity_wait_timeout=AMPLE_BUDGET
        )

    # a None here crashes the flow stream's end-of-track bookkeeping
    assert queue_item.streamdetails is busy_details


async def test_flow_mode_skips_the_item_on_capacity_exhaustion() -> None:
    """Flow mode drops an item it can not open a source for, leaving it playable."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    streamdetails = _streamdetails(BUSY_INSTANCE)
    streamdetails.loudness = -10.0  # skip the audio-analysis hydration call
    queue_item.streamdetails = streamdetails
    audio = StreamsAudio(_mass())
    audio.get_audio_buffer = AsyncMock(  # type: ignore[method-assign]
        side_effect=_limit_error(BUSY_INSTANCE)
    )
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_S16LE,
        sample_rate=8000,
        bit_depth=16,
        channels=2,
    )

    chunks = [
        chunk
        async for chunk in audio.get_queue_item_stream(queue_item, pcm_format, raise_on_error=False)
    ]

    assert chunks == []
    assert queue_item.available
    assert streamdetails.stream_error is True


async def test_item_stays_playable_when_its_filtered_buffer_read_hits_the_limit() -> None:
    """A capacity error raised through the buffer's FFmpeg stage keeps the item playable."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE, ContentType.FLAC))
    streamdetails = _streamdetails(BUSY_INSTANCE)
    streamdetails.loudness = -10.0  # skip the audio-analysis hydration call
    queue_item.streamdetails = streamdetails
    audio = StreamsAudio(_mass())
    buffer = MagicMock(spec=AudioBuffer)
    # a buffer format other than the requested one routes the read through FFmpeg
    buffer.pcm_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=16000, bit_depth=16, channels=2
    )

    async def _busy_raw_stream(**_kwargs: object) -> AsyncGenerator[bytes]:
        raise _limit_error(BUSY_INSTANCE)
        yield b""  # type: ignore[unreachable]  # pragma: no cover

    buffer.get_raw_stream = _busy_raw_stream
    buffer.get_stream = partial(AudioBuffer.get_stream, buffer)
    audio.get_audio_buffer = AsyncMock(return_value=buffer)  # type: ignore[method-assign]
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_S16LE,
        sample_rate=8000,
        bit_depth=16,
        channels=2,
    )

    chunks = [
        chunk
        async for chunk in audio.get_queue_item_stream(queue_item, pcm_format, raise_on_error=False)
    ]

    assert chunks == []
    assert queue_item.available
    assert streamdetails.stream_error is True


async def test_a_consumer_that_left_gets_no_source_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audio prepared for a consumer that disconnected meanwhile is never started."""
    queue_item = _queue_item(_mapping(BUSY_INSTANCE))
    details = _streamdetails(BUSY_INSTANCE)
    queue_item.streamdetails = details
    mass = _mass()
    audio = StreamsAudio(mass)
    get_buffer = AsyncMock()
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)

    result = await audio.get_audio_buffer(
        queue_item, reason="streaming", consumer_connected=lambda: False
    )

    assert result is None
    get_buffer.assert_not_awaited()
    # the item keeps its details, and no paused queue is stopped on its behalf
    assert queue_item.streamdetails is details
    mass.player_queues.has_stream_slot_to_take_over.assert_not_called()


async def test_a_consumer_leaving_between_attempts_ends_the_reselection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fallback source is not opened for a consumer that left during the capacity miss."""
    queue_item = _queue_item(
        _mapping(BUSY_INSTANCE, ContentType.FLAC),
        _mapping(FALLBACK_INSTANCE),
    )
    queue_item.streamdetails = _streamdetails(BUSY_INSTANCE)
    audio = StreamsAudio(_mass())
    fallback_details = _streamdetails(FALLBACK_INSTANCE)
    audio.get_stream_details = AsyncMock(return_value=fallback_details)  # type: ignore[method-assign]
    get_buffer = AsyncMock(side_effect=[_limit_error(BUSY_INSTANCE), MagicMock(spec=AudioBuffer)])
    monkeypatch.setattr(AudioBuffer, "get_buffer", get_buffer)
    connected = iter([True, False])

    result = await audio.get_audio_buffer(
        queue_item,
        reason="streaming",
        capacity_wait_timeout=AMPLE_BUDGET,
        consumer_connected=lambda: next(connected),
    )

    assert result is None
    assert get_buffer.await_count == 1
