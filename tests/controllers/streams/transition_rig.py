"""
The rigs for tests of the transitions between queue items: crossfades and voice-overs.

They build the real audio side of the streams controller over queue items whose audio the test
controls, for the flow stream and for the stream of a single item.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType
from music_assistant_models.media_items import (
    Album,
    AudioFormat,
    ItemMapping,
    ProviderMapping,
    Track,
)
from music_assistant_models.queue_item import QueueItem, QueueItemOrigin
from music_assistant_models.streamdetails import TailOverlap

from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.smart_fades.fades import VoiceOverFade
from music_assistant.controllers.streams.smart_fades.models import CrossfadeTimingInfo

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    import pytest

TEST_PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE,
    sample_rate=8000,
    bit_depth=16,
    channels=2,
)
# deliberately not a whole second and not frame-aligned, so any assumption about
# chunk boundaries in the transition path shows up as wrong audio
CHUNK_SIZE = TEST_PCM_FORMAT.pcm_sample_size // 3 + 2
STANDARD_CROSSFADE_DURATION = 8
SAMPLE_SIZE = TEST_PCM_FORMAT.pcm_sample_size
OVERLAP = 3.0
CLIP_SECONDS = 10
TRACK_SECONDS = 40
CLIP_MARKER = 0x10
TRACK_MARKER = 0x40
FRAME_SIZE = TEST_PCM_FORMAT.bit_depth // 8 * TEST_PCM_FORMAT.channels
PROVIDER_ALBUM = ItemMapping(
    media_type=MediaType.ALBUM,
    item_id="album-prov-1",
    provider="spotify--abc",
    name="Kind of Blue",
)
OTHER_PROVIDER_ALBUM = ItemMapping(
    media_type=MediaType.ALBUM,
    item_id="album-prov-2",
    provider="spotify--abc",
    name="Sketches of Spain",
)


def resident_buffer(*, duration_available: float = 45.0, eof: bool = True) -> AudioBuffer:
    """Build a valid, fully resident buffer."""
    audio_buffer = MagicMock(spec=AudioBuffer)
    audio_buffer.has_error = False
    audio_buffer.cancelled = False
    audio_buffer.eof = eof
    audio_buffer.max_size_seconds = 300
    audio_buffer.is_valid.return_value = True
    audio_buffer.duration_available = duration_available
    audio_buffer.ready = asyncio.Event()
    audio_buffer.ready.set()
    return audio_buffer


def flow_queue_item(item_id: str, name: str, duration: int = 300) -> SimpleNamespace:
    """Build a flow-streamable track with a prepared buffer."""
    streamdetails = SimpleNamespace(
        audio_format=TEST_PCM_FORMAT,
        buffer=resident_buffer(),
        fade_in=False,
        stream_error=False,
        tail_overlap=None,
        uri=f"test://{item_id}",
        seek_position=0,
        seconds_streamed=0,
        duration=duration,
        allow_seek=True,
        is_realtime=False,
        volume_normalization_mode=None,
    )
    return SimpleNamespace(
        queue_id="queue-1",
        queue_item_id=item_id,
        available=True,
        sort_index=0,
        name=name,
        media_type=MediaType.TRACK,
        media_item=None,
        streamdetails=streamdetails,
        duration=duration,
        extra_attributes={},
    )


@dataclass
class LosslessMixer:
    """The stand-in for the smart fades mixer that `install_lossless_mixer` puts in place."""

    build: AsyncMock
    # one entry for every mix that was started
    mixes: list[None]


def install_lossless_mixer(
    monkeypatch: pytest.MonkeyPatch,
    audio: StreamsAudio,
    timing: CrossfadeTimingInfo | None = None,
    while_building: Callable[[], Awaitable[None]] | None = None,
) -> LosslessMixer:
    """
    Replace the smart fades mixer with a stand-in whose mix loses no audio.

    Its mix plays the outgoing part and then the incoming one, so every byte of both items
    stays countable.

    :param monkeypatch: The test's monkeypatch.
    :param audio: The audio whose mixer is replaced.
    :param timing: The timing of every fade it builds; by default an overlap of the standard
        crossfade duration, with nothing before or after it.
    :param while_building: Runs while a stream builds its fade.
    """
    timing = timing or CrossfadeTimingInfo(crossfade_duration=STANDARD_CROSSFADE_DURATION)
    mixes: list[None] = []

    async def _build(**_kwargs: object) -> SimpleNamespace:
        if while_building is not None:
            await while_building()
        return SimpleNamespace(timing_info=timing)

    async def _concat_mix(
        _smart_fade: object,
        *,
        fade_in_part: bytes | AsyncGenerator[bytes],
        fade_out_part: bytes,
        **_kwargs: object,
    ) -> AsyncGenerator[bytes]:
        mixes.append(None)
        yield fade_out_part
        if isinstance(fade_in_part, bytes):
            yield fade_in_part
        else:
            async for fade_in_chunk in fade_in_part:
                yield fade_in_chunk

    build = AsyncMock(side_effect=_build)
    monkeypatch.setattr(audio.smart_fades_mixer, "build", build)
    monkeypatch.setattr(audio.smart_fades_mixer, "mix", _concat_mix)
    return LosslessMixer(build=build, mixes=mixes)


def two_track_flow_audio(
    monkeypatch: pytest.MonkeyPatch,
    *,
    next_item: SimpleNamespace | None,
    load_next: Any,
    crossfade_mode: CrossfadeMode = CrossfadeMode.STANDARD_CROSSFADE,
    crossfade_allowed: bool = True,
    build_result: object | None = None,
) -> tuple[StreamsAudio, SimpleNamespace, MagicMock]:
    """Build a StreamsAudio wired for a two-track flow stream."""
    queue = SimpleNamespace(
        queue_id="queue-1",
        display_name="Queue",
        flow_mode=False,
        overlay_enabled=False,
        overlay_source=None,
    )
    mass = MagicMock()
    mass.player_queues.queue_data.return_value = SimpleNamespace(
        session_id="session-1", flow_mode_stream_log=[]
    )
    mass.player_queues.load_next_queue_item = AsyncMock(side_effect=load_next)
    mass.player_queues.get.return_value = queue
    mass.player_queues.get_next_item.return_value = next_item
    mass.streams.get_crossfade_mode.return_value = crossfade_mode
    # these items are ours to mix, so no source claims their boundaries
    mass.streams.get_source_crossfade_mode.return_value = CrossfadeMode.DISABLED
    mass.config.get_raw_core_config_value.return_value = STANDARD_CROSSFADE_DURATION
    mass.streams.audio_processing.update_item_context = MagicMock()
    player = MagicMock()
    player.config.get_value.return_value = "fixed_48000"
    player.get_supported_sample_rates.return_value = []
    mass.players.get_player.return_value = player

    audio = StreamsAudio(cast("Any", mass))
    audio.setup()
    audio.crossfade_allowed = MagicMock(return_value=crossfade_allowed)  # type: ignore[method-assign]
    # a lossless mixer, so the emitted total stays checkable
    mixer = install_lossless_mixer(monkeypatch, audio)
    if build_result is not None:
        mixer.build.side_effect = None
        mixer.build.return_value = build_result
    return audio, queue, mass


def install_flow_item_streams(
    monkeypatch: pytest.MonkeyPatch,
    audio: StreamsAudio,
    seconds_per_item: dict[str, int],
) -> tuple[list[str], dict[str, int], dict[str, dict[str, int]]]:
    """
    Serve each queue item unaligned chunks.

    Returns the order in which streams were opened, how much of each item was read, and
    a snapshot of that reading taken the moment each item's stream ran out.
    """
    opened: list[str] = []
    consumed: dict[str, int] = dict.fromkeys(seconds_per_item, 0)
    exhausted_at: dict[str, dict[str, int]] = {}

    async def _item_stream(
        queue_item: SimpleNamespace, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        item_id = queue_item.queue_item_id
        opened.append(item_id)
        total = TEST_PCM_FORMAT.pcm_sample_size * seconds_per_item[item_id]
        sent = 0
        while sent < total:
            size = min(CHUNK_SIZE, total - sent)
            sent += size
            consumed[item_id] += size
            # audible PCM: the holdback reads zero-filled bytes as trailing silence
            yield (b"\x10\x20" * (size // 2 + 1))[:size]
            await asyncio.sleep(0)
        exhausted_at[item_id] = dict(consumed)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    return opened, consumed, exhausted_at


def reported_crossfade_modes(mass: MagicMock) -> list[tuple[str, CrossfadeMode]]:
    """Return the crossfade modes published for each queue item, in order."""
    return [
        (call.kwargs["queue_item_id"], call.kwargs["queue_processing"].crossfade_mode)
        for call in mass.streams.audio_processing.update_item_context.call_args_list
    ]


def voice_over_clip(next_queue_item_id: str = "item-2") -> SimpleNamespace:
    """Build a DJ clip that declares a voice over into the given queue item."""
    clip = flow_queue_item("item-1", "Clip", duration=CLIP_SECONDS)
    clip.media_type = MediaType.SOUND_EFFECT
    clip.streamdetails.tail_overlap = TailOverlap(
        duration=OVERLAP, next_queue_item_id=next_queue_item_id
    )
    return clip


def track_without_overlap(item_id: str, name: str) -> SimpleNamespace:
    """Build a track without a declared overlap."""
    track = flow_queue_item(item_id, name)
    track.streamdetails.tail_overlap = None
    return track


def voice_over_flow_audio(
    monkeypatch: pytest.MonkeyPatch,
    *,
    next_item: SimpleNamespace,
    load_next: Any,
    crossfade_mode: CrossfadeMode = CrossfadeMode.STANDARD_CROSSFADE,
) -> tuple[StreamsAudio, SimpleNamespace, MagicMock]:
    """Build a flow StreamsAudio that renders a voice over with a real VoiceOverFade timing."""
    audio, queue, mass = two_track_flow_audio(
        monkeypatch, next_item=next_item, load_next=load_next, crossfade_mode=crossfade_mode
    )
    # the real rule decides whether the declared overlap applies
    del audio.crossfade_allowed

    async def _build(**kwargs: Any) -> object:
        if kwargs["mode"] == CrossfadeMode.VOICE_OVER:
            fade = VoiceOverFade(logger=audio.logger)
            fade.build(len(kwargs["fade_out_data"]), kwargs["fade_in_bytes_len"], TEST_PCM_FORMAT)
            return fade
        return SimpleNamespace(
            timing_info=CrossfadeTimingInfo(crossfade_duration=STANDARD_CROSSFADE_DURATION)
        )

    build = cast("Any", audio.smart_fades_mixer.build)
    build.side_effect = _build

    async def _mix(
        smart_fade: Any,
        *,
        fade_in_part: AsyncGenerator[bytes],
        fade_out_part: bytes,
        **_kwargs: object,
    ) -> AsyncGenerator[bytes]:
        # a stand-in that keeps the real output length: the overlapped part of the
        # outgoing tail is summed into the incoming audio, everything else concatenates
        overlap = int(smart_fade.timing_info.crossfade_duration * SAMPLE_SIZE)
        yield fade_out_part[: len(fade_out_part) - overlap]
        async for fade_in_chunk in fade_in_part:
            yield fade_in_chunk

    monkeypatch.setattr(audio.smart_fades_mixer, "mix", _mix)
    return audio, queue, mass


async def drain_flow_stream(stream: AsyncGenerator[bytes]) -> bytes:
    """Collect a flow stream, giving the loop a turn after every chunk."""
    output = bytearray()
    async for chunk in stream:
        output.extend(chunk)
        await asyncio.sleep(0)
    return bytes(output)


def voice_over_item_audio(
    monkeypatch: pytest.MonkeyPatch, *, next_item: SimpleNamespace, load_next: Any
) -> tuple[StreamsAudio, MagicMock]:
    """Build a StreamsAudio that renders a voice over with a real VoiceOverFade timing."""
    audio, _queue, mass = voice_over_flow_audio(
        monkeypatch, next_item=next_item, load_next=load_next
    )
    # every item streams in the shared test format, whatever the player
    audio.select_pcm_format = AsyncMock(return_value=TEST_PCM_FORMAT)  # type: ignore[method-assign]
    mass.player_queues.index_by_id.return_value = 1
    return audio, mass


def install_item_streams(
    monkeypatch: pytest.MonkeyPatch, audio: StreamsAudio
) -> list[tuple[str, float]]:
    """
    Serve each item from the requested position to the end of its duration.

    Returns every stream opened, as the item and the position it was opened at.
    """
    opened: list[tuple[str, float]] = []

    async def _item_stream(
        queue_item: SimpleNamespace,
        *_args: object,
        seek_position: float = 0.0,
        **_kwargs: object,
    ) -> AsyncGenerator[bytes]:
        opened.append((queue_item.queue_item_id, seek_position))
        marker = CLIP_MARKER if queue_item.queue_item_id == "item-1" else TRACK_MARKER
        remaining = int((queue_item.streamdetails.duration - seek_position) * SAMPLE_SIZE)
        remaining = remaining // FRAME_SIZE * FRAME_SIZE
        while remaining > 0:
            size = min(SAMPLE_SIZE, remaining)
            remaining -= size
            yield bytes([marker]) * size
            await asyncio.sleep(0)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    return opened


def open_item_stream(
    audio: StreamsAudio,
    queue_item: SimpleNamespace,
    crossfade_mode: CrossfadeMode,
    session_id: str = "session-1",
    *,
    with_analysis: bool = True,
) -> AsyncGenerator[bytes]:
    """Open the item's own stream, as the player's request for its url does."""
    return audio.get_queue_item_stream_with_smartfade(
        cast("Any", SimpleNamespace(protocol_id="player-1", name="Player")),
        cast("Any", queue_item),
        TEST_PCM_FORMAT,
        crossfade_mode=crossfade_mode,
        standard_crossfade_duration=STANDARD_CROSSFADE_DURATION,
        session_id=session_id,
        with_analysis=with_analysis,
    )


def overlap_planned_track() -> SimpleNamespace:
    """Build the track the clip's overlap was planned against."""
    track = track_without_overlap("item-2", "Track")
    track.streamdetails.duration = TRACK_SECONDS
    return track


def album_queue_item(
    item_id: str, album: Album | ItemMapping | None, origin: QueueItemOrigin | None = None
) -> QueueItem:
    """Build a queue item holding a track on the given album, played from the given origin."""
    return QueueItem(
        queue_id="queue-1",
        queue_item_id=item_id,
        name=item_id,
        duration=300,
        media_item=Track(
            item_id=item_id,
            provider="spotify--abc",
            name=item_id,
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain="spotify",
                    provider_instance="spotify--abc",
                )
            },
            album=album,
        ),
        origin=origin,
    )
