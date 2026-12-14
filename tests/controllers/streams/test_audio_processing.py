"""Tests for effective audio processing plans and stream details."""

from __future__ import annotations

import asyncio
import cmath
import logging
import math
import time
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from music_assistant_models.audio_processing import (
    ActiveSourceAudioDetails,
    AudioDSPDetails,
    AudioFidelity,
    AudioNormalizationDetails,
    AudioOutputDetails,
    AudioProcessingChain,
    AudioQuality,
    AudioQueueProcessing,
)
from music_assistant_models.dsp import (
    AudioChannel,
    ConvolutionFilter,
    DSPConfig,
    DSPFilter,
    DSPState,
    GainFilter,
    SafetyLimiterFilter,
    ToneControlFilter,
)
from music_assistant_models.enums import (
    ChannelLayout,
    ContentType,
    CrossfadeMode,
    MediaType,
    ProtocolRole,
    SpeakerChannel,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import (
    MediaNotFoundError,
    MusicAssistantError,
    QueueEmpty,
    RetriesExhausted,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia
from music_assistant_models.player_queue import PlayLogEntry
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import (
    CACHE_ATTR_LIBSOXR_PRESENT,
    CONF_CROSSOVER_FREQUENCY,
    CONF_HIGH_PASS_MAIN_SPEAKERS,
    CONF_SUBWOOFER_LEVEL,
    CONF_SUBWOOFER_OWN_CROSSOVER,
)
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_processing import (
    AudioOutputPlan,
    AudioProcessingManager,
    get_audio_quality,
    get_normalization_details,
)
from music_assistant.controllers.streams.smart_fades.models import CrossfadeTimingInfo
from music_assistant.helpers import dsp
from music_assistant.helpers.dsp import (
    ComplexFilter,
    RoomCorrectionPreview,
    RoomCorrectionStage,
    VirtualBass,
    filter_to_ffmpeg_params,
    room_correction_params,
)
from music_assistant.models.music_provider import ProviderSubscriptionError
from music_assistant.models.player_protocol import PlayableFormat
from tests.common import (
    MockProtocol,
    MockProvider,
    attach_mock,
    mock_player_mass,
    use_queue_id_binding,
)
from tests.controllers.streams.route_rig import (
    OutputPlanRequested,
    codec_audio_format,
    hi_res_stream_details,
    native_handler_stopping_at_output_plan,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence


def _bare_buffer(**attributes: Any) -> SimpleNamespace:
    """
    Build a bare stand-in for the buffer of an item that a flow stream plays.

    :param attributes: What the test reads from or sets on the buffer.
    """
    return SimpleNamespace(release_if_unneeded=lambda: None, **attributes)


@pytest.mark.parametrize(
    ("audio_format", "expected"),
    [
        (codec_audio_format(ContentType.FLAC, 44100, 16), AudioQuality.LOSSLESS),
        (codec_audio_format(ContentType.FLAC, 96000, 24), AudioQuality.HI_RES),
        (codec_audio_format(ContentType.MP3, bit_rate=320), AudioQuality.STANDARD),
        (codec_audio_format(ContentType.AAC, bit_rate=128), AudioQuality.LOW),
        (codec_audio_format(ContentType.MP3, bit_rate=128000), AudioQuality.LOW),
        (codec_audio_format(ContentType.AAC), AudioQuality.UNKNOWN),
    ],
)
def test_get_audio_quality(audio_format: AudioFormat, expected: AudioQuality) -> None:
    """Quality classification uses codec, resolution and normalized bitrate."""
    assert get_audio_quality(audio_format) == expected


def test_get_normalization_details_uses_album_measurement() -> None:
    """Album normalization reports the selected measurement and applied gain."""
    streamdetails = hi_res_stream_details()
    streamdetails.volume_normalization_mode = VolumeNormalizationMode.MEASUREMENT_ONLY
    streamdetails.prefer_album_loudness = True
    streamdetails.loudness = -12.0
    streamdetails.loudness_album = -14.5
    streamdetails.target_loudness = -17.0

    details = get_normalization_details(streamdetails, applied_gain_db=-2.5)

    assert details is not None
    assert details.measurement_source.value == "album"
    assert details.measured_lufs == -14.5
    assert details.target_lufs == -17.0
    assert details.applied_gain_db == -2.5


def test_audio_processing_manager_attaches_grouped_chain() -> None:
    """A complete chain is attached to StreamDetails with grouped outputs."""
    manager, _mass, _queue_data, streamdetails, lossless_plan, lossy_plan = _manager_context()
    assert streamdetails.audio_processing is None

    assert manager.update_output(
        "player-2",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    assert manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    assert manager.update_output(
        "player-3",
        lossy_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    chain = cast("AudioProcessingChain", streamdetails.audio_processing)
    assert chain.input_fidelity.quality == AudioQuality.HI_RES
    assert chain.queue_processing is not None
    assert chain.outputs[0].player_ids == ["player-1", "player-2"]
    assert chain.outputs[0].fidelity == AudioFidelity(
        quality=AudioQuality.HI_RES,
        bit_perfect=True,
    )
    assert chain.outputs[1].player_ids == ["player-3"]
    assert chain.outputs[1].fidelity == AudioFidelity(
        quality=AudioQuality.LOW,
        bit_perfect=False,
    )


def test_lossy_source_can_have_bit_perfect_lossless_output() -> None:
    """Lossy source quality does not prevent preserving its decoded PCM samples."""
    manager, _mass, _queue_data, streamdetails, lossless_plan, lossy_plan = _manager_context()
    streamdetails.audio_format = AudioFormat(
        content_type=ContentType.OGG,
        codec_type=ContentType.VORBIS,
        sample_rate=44100,
        bit_depth=16,
        channels=2,
        bit_rate=320,
    )
    pcm_format = codec_audio_format(ContentType.PCM_S16LE)
    manager.update_item_runtime(
        "queue-1",
        "session-1",
        "item-1",
        input_format=pcm_format,
        pcm_format=pcm_format,
        normalization=None,
        playback_speed=1.0,
    )
    lossless_plan.input_format = pcm_format
    lossless_plan.output_details.output_format = codec_audio_format(ContentType.FLAC)
    lossy_plan.input_format = pcm_format
    lossy_plan.output_details.output_format = codec_audio_format(ContentType.MP3, bit_rate=320)

    manager.update_output(
        "lossless-player",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    manager.update_output(
        "lossy-player",
        lossy_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    chain = cast("AudioProcessingChain", streamdetails.audio_processing)
    outputs = {output.player_ids[0]: output for output in chain.outputs}
    assert chain.input_fidelity.quality == AudioQuality.STANDARD
    assert outputs["lossless-player"].fidelity == AudioFidelity(
        quality=AudioQuality.STANDARD,
        bit_perfect=True,
    )
    assert outputs["lossy-player"].fidelity == AudioFidelity(
        quality=AudioQuality.STANDARD,
        bit_perfect=False,
    )
    serialized = streamdetails.to_dict()
    serialized_outputs = {
        output["player_ids"][0]: output for output in serialized["audio_processing"]["outputs"]
    }
    assert serialized_outputs["lossless-player"]["fidelity"]["bit_perfect"] is True


def test_a_wider_provider_handoff_preserves_the_source_samples() -> None:
    """A provider that decodes upstream into wider PCM does not lose the source samples."""
    streamdetails = _source_handled_soloist_item(codec_audio_format(ContentType.FLAC, 44100, 24))

    chain = cast("AudioProcessingChain", streamdetails.audio_processing)
    assert chain.input_fidelity.quality == AudioQuality.HI_RES
    assert chain.outputs[0].fidelity.bit_perfect is True


def test_an_output_narrower_than_the_source_is_not_bit_perfect() -> None:
    """Dropping a 24-bit source to a 16-bit output loses bits, wide handoff or not."""
    streamdetails = _source_handled_soloist_item(codec_audio_format(ContentType.FLAC, 44100, 16))

    chain = cast("AudioProcessingChain", streamdetails.audio_processing)
    assert chain.outputs[0].fidelity.bit_perfect is False


def test_an_internal_stage_narrower_than_the_source_is_not_bit_perfect() -> None:
    """A narrowed internal stage loses bits the output cannot bring back."""
    manager, _mass, _queue_data, streamdetails, lossless_plan, _lossy_plan = _manager_context()
    streamdetails.audio_format = codec_audio_format(ContentType.FLAC, 44100, 24)
    narrowed = codec_audio_format(ContentType.PCM_S16LE, 44100, 16)
    manager.update_item_runtime(
        "queue-1",
        "session-1",
        "item-1",
        input_format=narrowed,
        pcm_format=narrowed,
        normalization=None,
        playback_speed=1.0,
    )
    lossless_plan.input_format = narrowed
    lossless_plan.output_details.output_format = codec_audio_format(ContentType.FLAC, 44100, 24)
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    chain = cast("AudioProcessingChain", streamdetails.audio_processing)
    assert chain.outputs[0].fidelity.bit_perfect is False


def test_float_headroom_alone_does_not_break_the_bit_perfect_claim() -> None:
    """DSP enabled with no filters gets F32 headroom but leaves the samples alone."""
    manager, _mass, _queue_data, streamdetails, lossless_plan, _lossy_plan = _manager_context()
    streamdetails.audio_format = codec_audio_format(ContentType.FLAC, 44100, 24)
    headroom = codec_audio_format(ContentType.PCM_F32LE, 44100, 32)
    manager.update_item_runtime(
        "queue-1",
        "session-1",
        "item-1",
        input_format=headroom,
        pcm_format=headroom,
        normalization=None,
        playback_speed=1.0,
    )
    lossless_plan.input_format = headroom
    lossless_plan.output_details.dsp = AudioDSPDetails(state=DSPState.ENABLED)
    lossless_plan.output_details.output_format = codec_audio_format(ContentType.FLAC, 44100, 24)
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    chain = cast("AudioProcessingChain", streamdetails.audio_processing)
    assert chain.outputs[0].fidelity.bit_perfect is True


@pytest.mark.parametrize("alters_audio", [False, True])
def test_an_output_with_a_hidden_transform_is_not_bit_perfect(alters_audio: bool) -> None:
    """An output whose plan alters the samples with a transform it does not list is not bit perfect."""
    manager, _mass, _queue_data, streamdetails, lossless_plan, _lossy_plan = _manager_context()
    streamdetails.audio_format = codec_audio_format(ContentType.FLAC, 44100, 24)
    headroom = codec_audio_format(ContentType.PCM_F32LE, 44100, 32)
    manager.update_item_runtime(
        "queue-1",
        "session-1",
        "item-1",
        input_format=headroom,
        pcm_format=headroom,
        normalization=None,
        playback_speed=1.0,
    )
    lossless_plan.input_format = headroom
    lossless_plan.output_details.output_format = codec_audio_format(ContentType.FLAC, 44100, 24)
    lossless_plan.alters_audio = alters_audio
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    chain = cast("AudioProcessingChain", streamdetails.audio_processing)
    assert chain.outputs[0].fidelity.bit_perfect is not alters_audio


@pytest.mark.parametrize(("loudness_bass_db", "bit_perfect"), [(None, True), (0.0, False)])
def test_an_output_that_plays_loudness_is_not_bit_perfect(
    loudness_bass_db: float | None, bit_perfect: bool
) -> None:
    """Loudness alters the samples also at no boost, though it is not one of the DSP filters."""
    manager, _mass, _queue_data, streamdetails, lossless_plan, _lossy_plan = _manager_context()
    streamdetails.audio_format = codec_audio_format(ContentType.FLAC, 44100, 24)
    headroom = codec_audio_format(ContentType.PCM_F32LE, 44100, 32)
    manager.update_item_runtime(
        "queue-1",
        "session-1",
        "item-1",
        input_format=headroom,
        pcm_format=headroom,
        normalization=None,
        playback_speed=1.0,
    )
    lossless_plan.input_format = headroom
    lossless_plan.output_details.output_format = codec_audio_format(ContentType.FLAC, 44100, 24)
    lossless_plan.output_details.dsp = AudioDSPDetails(
        state=DSPState.ENABLED, loudness_bass_db=loudness_bass_db
    )
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    chain = cast("AudioProcessingChain", streamdetails.audio_processing)
    assert chain.outputs[0].fidelity.bit_perfect is bit_perfect


@pytest.mark.parametrize(("speaker_delays_ms", "bit_perfect"), [({}, True), ({"BL": 4.38}, False)])
def test_an_output_with_speaker_delays_is_not_bit_perfect(
    speaker_delays_ms: dict[str, float], bit_perfect: bool
) -> None:
    """Speaker delays alter the samples, though they are not one of the DSP filters."""
    manager, _mass, _queue_data, streamdetails, lossless_plan, _lossy_plan = _manager_context()
    streamdetails.audio_format = codec_audio_format(ContentType.FLAC, 44100, 24)
    headroom = codec_audio_format(ContentType.PCM_F32LE, 44100, 32)
    manager.update_item_runtime(
        "queue-1",
        "session-1",
        "item-1",
        input_format=headroom,
        pcm_format=headroom,
        normalization=None,
        playback_speed=1.0,
    )
    lossless_plan.input_format = headroom
    lossless_plan.output_details.output_format = codec_audio_format(ContentType.FLAC, 44100, 24)
    lossless_plan.output_details.dsp = AudioDSPDetails(
        state=DSPState.ENABLED,
        speaker_delays_ms={AudioChannel(name): ms for name, ms in speaker_delays_ms.items()},
    )
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    chain = cast("AudioProcessingChain", streamdetails.audio_processing)
    assert chain.outputs[0].fidelity.bit_perfect is bit_perfect


def test_shared_output_destinations_are_registered_atomically() -> None:
    """One shared output publishes all destinations in a single queue update."""
    manager, mass, _queue_data, streamdetails, output_plan, _lossy_plan = _manager_context()
    mass.player_queues.signal_update.reset_mock()

    assert manager.update_output(
        "leader",
        output_plan,
        shared_player_ids={"leader", "sync-child"},
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    assert streamdetails.audio_processing is not None
    assert len(streamdetails.audio_processing.outputs) == 1
    assert streamdetails.audio_processing.outputs[0].player_ids == ["leader", "sync-child"]
    mass.player_queues.signal_update.assert_called_once_with("queue-1")

    mass.player_queues.signal_update.reset_mock()
    assert not manager.update_output(
        "leader",
        output_plan,
        shared_player_ids={"sync-child"},
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    mass.player_queues.signal_update.assert_not_called()


def test_live_source_context_publishes_input_and_source_processing() -> None:
    """A live source publishes its input and the processing it applies itself."""
    manager, mass, source_session, _lossless_plan = _source_manager_context()

    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=True,
        volume_normalization_enabled=True,
    )

    details = cast(
        "ActiveSourceAudioDetails | None",
        source_session.active_source_audio,
    )
    assert details is not None
    assert details.input_format == source_session.streamdetails.audio_format
    assert details.input_fidelity.quality == AudioQuality.HI_RES
    assert details.crossfade_mode is CrossfadeMode.SOURCE
    assert details.volume_normalization_mode is VolumeNormalizationMode.SOURCE
    assert details.outputs == []
    mass.players.trigger_player_update.assert_called_once_with("source-player")


def test_refreshed_live_source_publishes_its_changed_input() -> None:
    """A live source that switches codec during its stream shows the new one."""
    manager, mass, source_session, _lossless_plan = _source_manager_context()
    # nothing to publish before the stream is set up
    manager.refresh_source("source-player")
    assert source_session.active_source_audio is None
    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=True,
        volume_normalization_enabled=True,
    )
    mass.players.trigger_player_update.reset_mock()

    aac = codec_audio_format(ContentType.AAC, 48000, 24, bit_rate=256)
    source_session.streamdetails.audio_format = aac
    manager.refresh_source("source-player")

    details = cast("ActiveSourceAudioDetails", source_session.active_source_audio)
    assert details.input_format == aac
    assert details.input_fidelity.quality == AudioQuality.STANDARD
    assert details.crossfade_mode is CrossfadeMode.SOURCE
    mass.players.trigger_player_update.assert_called_once_with("source-player")


def test_live_source_output_registered_before_context_is_published() -> None:
    """An output prepared before source details arrive is retained and published."""
    manager, _mass, source_session, lossless_plan = _source_manager_context()

    assert manager.update_output(
        "player-1",
        lossless_plan,
        shared_player_ids={"player-2"},
        queue_id="source-player",
        session_id="source-session",
    )
    assert source_session.active_source_audio is None

    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=False,
        volume_normalization_enabled=None,
    )

    details = cast(
        "ActiveSourceAudioDetails | None",
        source_session.active_source_audio,
    )
    assert details is not None
    assert details.crossfade_mode is CrossfadeMode.DISABLED
    assert details.volume_normalization_mode is VolumeNormalizationMode.UNKNOWN
    assert len(details.outputs) == 1
    assert details.outputs[0].player_ids == ["player-1", "player-2"]
    assert details.outputs[0].output_format == lossless_plan.output_details.output_format
    assert details.outputs[0].fidelity.quality == AudioQuality.HI_RES
    assert details.outputs[0].fidelity.bit_perfect is True


def test_live_source_publishes_a_new_consumer_with_its_own_format() -> None:
    """A consumer joining a live source is published with the format it receives."""
    manager, mass, source_session, native_plan = _source_manager_context()
    manager.update_output(
        "player-1",
        _source_consumer_plan(48000),
        queue_id="source-player",
        session_id="source-session",
    )
    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=False,
        volume_normalization_enabled=False,
    )

    # a second player takes the same source at its native rate
    manager.update_output(
        "player-2",
        native_plan,
        queue_id="source-player",
        session_id="source-session",
    )

    assert _source_bit_perfect(source_session) == {"player-1": False, "player-2": True}
    assert mass.players.trigger_player_update.call_count == 2


def test_live_source_consumers_keep_their_own_bit_perfect_verdict() -> None:
    """A consumer that resamples the source does not cost another one its badge."""
    manager, _mass, source_session, native_plan = _source_manager_context()
    manager.update_output(
        "player-1",
        native_plan,
        queue_id="source-player",
        session_id="source-session",
    )
    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=False,
        volume_normalization_enabled=False,
    )

    manager.update_output(
        "player-2",
        _source_consumer_plan(48000),
        queue_id="source-player",
        session_id="source-session",
    )
    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=False,
        volume_normalization_enabled=False,
    )

    assert _source_bit_perfect(source_session) == {"player-1": True, "player-2": False}


def test_a_source_that_crossfades_itself_stays_bit_perfect() -> None:
    """A fade the source mixed itself reaches us already mixed, so nothing is lost."""
    manager, _mass, source_session, lossless_plan = _source_manager_context()
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="source-player",
        session_id="source-session",
    )

    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=True,
        volume_normalization_enabled=True,
    )

    details = cast(
        "ActiveSourceAudioDetails | None",
        source_session.active_source_audio,
    )
    assert details is not None
    assert details.crossfade_mode is CrossfadeMode.SOURCE
    assert details.outputs[0].fidelity.bit_perfect is True


def test_unreported_source_processing_does_not_cost_the_bit_perfect_badge() -> None:
    """A source that never says what it applies still hands us its samples untouched."""
    manager, _mass, source_session, lossless_plan = _source_manager_context()
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="source-player",
        session_id="source-session",
    )

    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=None,
        volume_normalization_enabled=None,
    )

    details = cast(
        "ActiveSourceAudioDetails | None",
        source_session.active_source_audio,
    )
    assert details is not None
    assert details.crossfade_mode is CrossfadeMode.UNKNOWN
    assert details.volume_normalization_mode is VolumeNormalizationMode.UNKNOWN
    assert details.outputs[0].fidelity.bit_perfect is True


def test_a_player_that_cannot_take_the_source_rate_is_not_bit_perfect() -> None:
    """A source rate the player cannot take is snapped down, which loses samples."""
    manager, _mass, source_session, lossless_plan = _source_manager_context()
    # the source arrives at 96 kHz but the player tops out at 48 kHz
    snapped = codec_audio_format(ContentType.PCM_S24LE, 48000, 24)
    lossless_plan.input_format = snapped
    lossless_plan.output_details.output_format = codec_audio_format(ContentType.FLAC, 48000, 24)
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="source-player",
        session_id="source-session",
    )

    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=False,
        volume_normalization_enabled=False,
    )

    details = cast(
        "ActiveSourceAudioDetails | None",
        source_session.active_source_audio,
    )
    assert details is not None
    assert details.outputs[0].fidelity.bit_perfect is False


def test_a_live_source_output_narrower_than_the_source_is_not_bit_perfect() -> None:
    """Dropping a 24-bit source to a 16-bit output loses bits for a live source too."""
    manager, _mass, source_session, lossless_plan = _source_manager_context()
    lossless_plan.output_details.output_format = codec_audio_format(ContentType.FLAC, 96000, 16)
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="source-player",
        session_id="source-session",
    )

    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=False,
        volume_normalization_enabled=False,
    )

    details = cast(
        "ActiveSourceAudioDetails | None",
        source_session.active_source_audio,
    )
    assert details is not None
    assert details.outputs[0].fidelity.bit_perfect is False


def test_stale_live_source_updates_are_rejected() -> None:
    """A superseded source session cannot publish context or outputs."""
    manager, _mass, source_session, lossless_plan = _source_manager_context()

    manager.update_source_context(
        "source-player",
        "stale-session",
        crossfade_enabled=True,
        volume_normalization_enabled=True,
    )

    assert not manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="source-player",
        session_id="stale-session",
    )
    assert source_session.active_source_audio is None


def test_clearing_live_source_processing_removes_the_snapshot() -> None:
    """Ending a source selection clears its published audio details."""
    manager, mass, source_session, _lossless_plan = _source_manager_context()
    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=False,
        volume_normalization_enabled=False,
    )
    mass.players.trigger_player_update.reset_mock()

    manager.clear_source("source-player", "source-session")

    assert source_session.active_source_audio is None
    mass.players.trigger_player_update.assert_called_once_with("source-player")


def test_live_source_outputs_follow_current_group_members() -> None:
    """A departed group member is removed from the live source output snapshot."""
    manager, mass, source_session, lossless_plan = _source_manager_context()
    manager.update_output(
        "player-1",
        lossless_plan,
        shared_player_ids={"player-2"},
        queue_id="source-player",
        session_id="source-session",
    )
    manager.update_source_context(
        "source-player",
        "source-session",
        crossfade_enabled=False,
        volume_normalization_enabled=False,
    )
    mass.players.trigger_player_update.reset_mock()

    manager.retain_outputs("source-player", {"player-1"})

    details = cast(
        "ActiveSourceAudioDetails | None",
        source_session.active_source_audio,
    )
    assert details is not None
    assert len(details.outputs) == 1
    assert details.outputs[0].player_ids == ["player-1"]
    mass.players.trigger_player_update.assert_called_once_with("source-player")


def test_shared_output_adds_member_without_stream_restart() -> None:
    """A late native-sync member inherits the active shared output path."""
    manager, mass, _queue_data, streamdetails, output_plan, _lossy_plan = _manager_context()
    manager.update_output(
        "leader",
        output_plan,
        shared_player_ids=(),
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    mass.player_queues.signal_update.reset_mock()

    assert manager.retain_outputs("queue-1", {"queue-1", "leader", "late-member"})

    assert streamdetails.audio_processing is not None
    assert streamdetails.audio_processing.outputs[0].player_ids == ["late-member", "leader"]
    mass.player_queues.signal_update.assert_called_once_with("queue-1")


def test_independent_output_does_not_add_group_member() -> None:
    """Membership changes do not expand an independently processed output."""
    manager, mass, _queue_data, streamdetails, output_plan, _lossy_plan = _manager_context()
    manager.update_output(
        "leader",
        output_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    mass.player_queues.signal_update.reset_mock()

    assert not manager.retain_outputs("queue-1", {"leader", "independent-member"})

    assert streamdetails.audio_processing is not None
    assert streamdetails.audio_processing.outputs[0].player_ids == ["leader"]
    mass.player_queues.signal_update.assert_not_called()


def test_preset_identity_update_republishes_current_chain() -> None:
    """Preset updates follow a changed config owner even when output details match."""
    manager, mass, _queue_data, streamdetails, output_plan, _lossy_plan = _manager_context()
    output_plan.dsp_config_id = "old-config-player"
    output_plan.output_details.dsp.preset_id = "night"
    manager.update_output(
        "player-1",
        output_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    replacement = deepcopy(output_plan)
    replacement.dsp_config_id = "configured-player"
    assert manager.update_output(
        "player-1",
        replacement,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    mass.player_queues.signal_update.reset_mock()

    manager.update_player_dsp_preset("configured-player", None)

    assert streamdetails.audio_processing is not None
    assert streamdetails.audio_processing.outputs[0].dsp.preset_id is None
    mass.player_queues.signal_update.assert_called_once_with("queue-1")


def test_a_renamed_room_correction_shows_its_new_name_where_it_plays() -> None:
    """A rename reaches the outputs that play the profile, an output without one keeps none."""
    manager, mass, _queue_data, streamdetails, output_plan, _lossy_plan = _manager_context()
    output_plan.dsp_config_id = "player-1"
    paused = deepcopy(output_plan)
    output_plan.output_details.dsp.room_correction_name = "Sofa"
    for player_id, plan in (("player-1", output_plan), ("player-2", paused)):
        manager.update_output(
            player_id, plan, queue_id="queue-1", session_id="session-1", queue_item_id="item-1"
        )
    mass.player_queues.signal_update.reset_mock()

    manager.update_player_room_correction_name("player-1", "Couch")

    assert streamdetails.audio_processing is not None
    assert {
        output.player_ids[0]: output.dsp.room_correction_name
        for output in streamdetails.audio_processing.outputs
    } == {"player-1": "Couch", "player-2": None}
    mass.player_queues.signal_update.assert_called_once_with("queue-1")


def test_retain_outputs_signals_current_chain_change() -> None:
    """Pruning a current output publishes the reduced chain."""
    manager, mass, _queue_data, streamdetails, output_plan, _lossy_plan = _manager_context()
    manager.update_output(
        "player-1",
        output_plan,
        shared_player_ids={"player-2"},
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    mass.player_queues.signal_update.reset_mock()

    assert manager.retain_outputs("queue-1", {"player-1"})

    assert streamdetails.audio_processing is not None
    assert streamdetails.audio_processing.outputs[0].player_ids == ["player-1"]
    mass.player_queues.signal_update.assert_called_once_with("queue-1")


def test_prefetched_output_does_not_replace_current_chain() -> None:
    """An output prepared for the next item does not change the current item."""
    manager, mass, queue_data, streamdetails, lossless_plan, lossy_plan = _manager_context()
    next_streamdetails = hi_res_stream_details(item_id="item-2")
    next_item = SimpleNamespace(queue_item_id="item-2", streamdetails=next_streamdetails)
    queue_data.items.append(next_item)
    mass.player_queues.get_item.side_effect = lambda _queue_id, item_id: (
        next_item if item_id == "item-2" else queue_data.items[0]
    )
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    current_chain = streamdetails.audio_processing

    manager.update_item_context(
        "queue-1",
        "session-1",
        "item-2",
        AudioQueueProcessing(pcm_format=lossless_plan.input_format),
    )
    manager.update_output(
        "player-1",
        lossy_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-2",
    )

    assert streamdetails.audio_processing == current_chain
    assert next_streamdetails.audio_processing is not None
    assert next_streamdetails.audio_processing.outputs[0].fidelity.quality == AudioQuality.LOW


def test_context_refresh_preserves_runtime_normalization() -> None:
    """A second consumer does not erase normalization resolved at stream time."""
    manager, _mass, _queue_data, streamdetails, lossless_plan, _lossy_plan = _manager_context()
    normalization = AudioNormalizationDetails(
        mode=VolumeNormalizationMode.DYNAMIC,
        target_lufs=-17.0,
    )
    manager.update_item_runtime(
        "queue-1",
        "session-1",
        "item-1",
        input_format=lossless_plan.input_format,
        pcm_format=lossless_plan.input_format,
        normalization=normalization,
        playback_speed=1.0,
    )
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    manager.update_item_context(
        "queue-1",
        "session-1",
        "item-1",
        AudioQueueProcessing(
            pcm_format=lossless_plan.input_format,
            crossfade_mode=CrossfadeMode.SMART_CROSSFADE,
        ),
    )

    chain = cast("AudioProcessingChain", streamdetails.audio_processing)
    assert chain.queue_processing is not None
    assert chain.queue_processing.normalization == normalization
    assert chain.outputs[0].fidelity.bit_perfect is False


def test_manager_rejects_superseded_and_cleared_sessions() -> None:
    """Late producers cannot update or recreate a replacement queue session."""
    manager, mass, queue_data, streamdetails, lossless_plan, _lossy_plan = _manager_context()
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    assert streamdetails.to_dict()["audio_processing"] is not None

    mass.player_queues.signal_update.reset_mock()
    manager.start_session("queue-1", "session-2")
    queue_data.session_id = "session-2"
    assert streamdetails.to_dict()["audio_processing"] is None
    mass.player_queues.signal_update.assert_called_once_with("queue-1")
    assert not manager.update_output(
        "stale-player",
        lossless_plan,
        shared_player_ids={"stale-child"},
        queue_id="queue-1",
        session_id="session-1",
    )
    assert streamdetails.audio_processing is None

    manager.update_item_context(
        "queue-1",
        "session-2",
        "item-1",
        AudioQueueProcessing(pcm_format=lossless_plan.input_format),
    )
    manager.update_output(
        "current-player",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-2",
        queue_item_id="item-1",
    )
    assert streamdetails.to_dict()["audio_processing"] is not None
    mass.player_queues.signal_update.reset_mock()
    manager.clear("queue-1", "session-2")
    assert streamdetails.to_dict()["audio_processing"] is None
    mass.player_queues.signal_update.assert_called_once_with("queue-1")
    assert not manager.update_output(
        "late-player",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-2",
    )


def test_manager_prunes_played_item_chains() -> None:
    """Advancing the queue drops processing state from completed items."""
    manager, mass, queue_data, streamdetails, lossless_plan, _lossy_plan = _manager_context()
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    assert streamdetails.audio_processing is not None
    next_streamdetails = hi_res_stream_details(item_id="item-2")
    next_item = SimpleNamespace(queue_item_id="item-2", streamdetails=next_streamdetails)
    queue_data.items.append(next_item)
    queue_data.queue.current_index = 1
    queue_data.queue.current_item = next_item
    mass.player_queues.get_item.side_effect = lambda _queue_id, item_id: (
        next_item if item_id == "item-2" else queue_data.items[0]
    )

    manager.update_item_context(
        "queue-1",
        "session-1",
        "item-2",
        AudioQueueProcessing(pcm_format=lossless_plan.input_format),
    )
    manager.update_item_runtime(
        "queue-1",
        "session-1",
        "item-1",
        input_format=lossless_plan.input_format,
        pcm_format=lossless_plan.input_format,
        normalization=None,
        playback_speed=1.0,
    )

    assert streamdetails.audio_processing is None


def test_hidden_and_intermediate_processing_prevents_bit_perfect_claim() -> None:
    """Hidden fades and lower-resolution handoffs prevent bit-perfect output."""
    manager, _mass, _queue_data, streamdetails, output_plan, _lossy_plan = _manager_context(
        alters_audio=True
    )
    output_plan.handoff_format = codec_audio_format(ContentType.PCM_S24LE, 48000, 24)

    manager.update_output(
        "player-1",
        output_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    assert streamdetails.audio_processing is not None
    assert streamdetails.audio_processing.outputs[0].fidelity.bit_perfect is False


def test_player_output_plan_matches_ffmpeg_filters() -> None:
    """Typed output details describe the FFmpeg filters returned to callers."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=True,
        filters=[
            GainFilter(enabled=True, gain=-1.0),
            ToneControlFilter(enabled=True, bass_level=2.0),
        ],
        preset_id="night",
    )
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.return_value = "left"
    audio = StreamsAudio(cast("Any", mass))
    input_format = codec_audio_format(ContentType.PCM_F32LE, 96000, 32)
    output_format = codec_audio_format(ContentType.FLAC, 48000, 16, channels=1)

    plan = audio.get_player_output_plan(
        "player-1",
        input_format,
        output_format,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    assert plan.filter_params[0] == "volume=-1.0dB"
    assert plan.filter_params[-1] == "pan=mono|c0=FL"
    assert plan.output_details.dsp == AudioDSPDetails(
        state=DSPState.ENABLED,
        filters=[
            GainFilter(enabled=True, gain=-1.0),
            ToneControlFilter(enabled=True, bass_level=2.0),
        ],
        preset_id="night",
    )
    assert plan.dsp_config_id == "player-1"
    assert plan.output_details.source_channel == AudioChannel.FL
    assert plan.output_details.output_format == output_format
    mass.streams.audio_processing.update_output.assert_called_once_with(
        "player-1",
        plan,
        shared_player_ids=None,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )


class _PlanReads:
    """Output plans of player-1, each read a second after the one before."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Initialize a streams audio controller on a clock that only a read moves."""
        self.mass = MagicMock()
        self.mass.players.get_output_protocol.return_value = None
        self.mass.config.get_player_dsp_config.return_value = DSPConfig(enabled=False)
        self.mass.room_correction.playing_profile.return_value = None
        self.mass.config.get_protocol_value.return_value = "stereo"
        self.audio = StreamsAudio(cast("Any", self.mass))
        self.now = 1.0
        monkeypatch.setattr(time, "monotonic", lambda: self.now)

    def read(self, session_id: str, queue_item_id: str | None, current_session_id: str) -> None:
        """
        Read an output plan for a queue item.

        :param session_id: The queue or live source session the plan is read for.
        :param queue_item_id: The queue item the plan is read for, None for a live source.
        :param current_session_id: The session the queue is in.
        """
        self.now += 1.0
        self.mass.player_queues.queue_data_or_none.return_value = SimpleNamespace(
            session_id=current_session_id
        )
        pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)
        self.audio.get_player_output_plan(
            "player-1",
            pcm_format,
            pcm_format,
            queue_id="queue-1",
            session_id=session_id,
            queue_item_id=queue_item_id,
        )


def test_only_the_first_output_plan_of_a_session_tells_what_its_stream_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plan read later in a session, as for its next item, is no sign of a restarted stream."""
    plans = _PlanReads(monkeypatch)
    plans.read("session-1", "item-1", current_session_id="session-1")
    changed_at = plans.now + 0.5

    plans.read("session-1", "item-2", current_session_id="session-1")
    assert not plans.audio.dsp_read_since("player-1", changed_at)
    plans.read("session-2", "item-1", current_session_id="session-2")
    assert plans.audio.dsp_read_since("player-1", changed_at)


def test_an_output_plan_of_a_session_the_queue_left_tells_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late request of an earlier session does not pass for the stream the queue plays now."""
    plans = _PlanReads(monkeypatch)
    plans.read("session-2", "item-1", current_session_id="session-2")
    changed_at = plans.now + 0.5

    plans.read("session-1", "item-9", current_session_id="session-2")
    plans.read("session-2", "item-2", current_session_id="session-2")

    assert not plans.audio.dsp_read_since("player-1", changed_at)


def test_the_first_output_plan_of_a_live_source_tells_what_its_stream_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live source streams in a session of its own, which no queue is in."""
    plans = _PlanReads(monkeypatch)
    sources = plans.mass.players.audio_sources
    sources.get.return_value = SimpleNamespace(playback_session_id="source-1")
    plans.read("source-1", None, current_session_id="session-1")
    changed_at = plans.now + 0.5

    plans.read("source-1", None, current_session_id="session-1")
    assert not plans.audio.dsp_read_since("player-1", changed_at)
    # the source selected again plays in a new session, a late plan of the one before tells nothing
    sources.get.return_value = SimpleNamespace(playback_session_id="source-2")
    plans.read("source-1", None, current_session_id="session-1")
    assert not plans.audio.dsp_read_since("player-1", changed_at)
    plans.read("source-2", None, current_session_id="session-1")
    assert plans.audio.dsp_read_since("player-1", changed_at)
    sources.get.assert_called_with("queue-1")


def test_player_output_plan_downmixes_to_mono() -> None:
    """The mono output mode folds both source channels into a single channel."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(enabled=False)
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.return_value = "mono"
    audio = StreamsAudio(cast("Any", mass))
    input_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)
    output_format = codec_audio_format(ContentType.FLAC, 48000, 16, channels=1)

    plan = audio.get_player_output_plan(
        "player-1",
        input_format,
        output_format,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    assert plan.filter_params == ["pan=mono|c0=0.5*FL+0.5*FR"]
    assert plan.output_details.source_channel == AudioChannel.ALL


def test_player_output_plan_feeds_every_output_channel() -> None:
    """A stereo output carries the downmix on both channels instead of being upmixed."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(enabled=False)
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.return_value = "mono"
    audio = StreamsAudio(cast("Any", mass))
    audio_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    plan = audio.get_player_output_plan(
        "player-1",
        audio_format,
        audio_format,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    assert plan.filter_params == ["pan=stereo|c0=0.5*FL+0.5*FR|c1=0.5*FL+0.5*FR"]
    assert plan.output_details.source_channel == AudioChannel.ALL


@pytest.mark.parametrize(
    ("channel", "pan"),
    [
        (SpeakerChannel.FRONT_LEFT, "pan=stereo|c0=FL|c1=FL"),
        (SpeakerChannel.FRONT_RIGHT, "pan=stereo|c0=FR|c1=FR"),
    ],
)
def test_player_output_plan_plays_the_channel_of_a_speaker(
    channel: SpeakerChannel, pan: str
) -> None:
    """
    A speaker of a multi-channel player plays its own channel, after the DSP of that player.

    The configured output channels do not apply, and the player as a whole plays every
    channel.
    """
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=True, filters=[GainFilter(enabled=True, gain=-2.0)]
    )
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.return_value = "mono"
    audio = StreamsAudio(cast("Any", mass))
    audio_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    plan = audio.get_player_output_plan("set-1", audio_format, audio_format, channels=(channel,))

    assert plan.filter_params == ["volume=-2.0dB", pan]
    assert plan.dsp_config_id == "set-1"
    assert plan.output_details.source_channel is None
    assert not plan.alters_audio


MONO_SUM = "pan=stereo|c0=0.5*FL+0.5*FR|c1=0.5*FL+0.5*FR"
LOW_PASS_80 = "low-pass 80 Hz Q 0.707"
HIGH_PASS_80 = "high-pass 80 Hz Q 0.707"


def _set_mass(values: dict[str, Any], *, gain: float = 0.0) -> MagicMock:
    """
    Return a mocked server whose multi-channel player stores these settings.

    :param values: The stored values of the protocol of the player, by key.
    :param gain: The gain of the Gain filter in the DSP of the player, which is off without one.
    """
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=bool(gain), filters=[GainFilter(enabled=True, gain=gain)] if gain else []
    )
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.side_effect = lambda _id, key, default=None: values.get(
        key, default
    )
    return mass


def _biquad(param: str | ComplexFilter) -> dict[str, float] | None:
    """Return the coefficients of a biquad filter, None for another filter."""
    if not isinstance(param, str) or not param.startswith("biquad="):
        return None
    pairs = (part.split("=") for part in param.removeprefix("biquad=").split(":"))
    return {name: float(value) for name, value in pairs}


def _describe(params: Sequence[str | ComplexFilter], sample_rate: int) -> list[str | ComplexFilter]:
    """
    Return the filters, with each biquad told by its kind, corner frequency and Q.

    :param params: The filter params of an output plan.
    :param sample_rate: The sample rate the filters run at.
    """
    described: list[str | ComplexFilter] = []
    for param in params:
        if (c := _biquad(param)) is None:
            described.append(param)
            continue
        w_0 = math.acos(-c["a1"] / 2)
        q = math.sin(w_0) / (2 * (c["a0"] - 1))
        kind = "high-pass" if c["b1"] < 0 else "low-pass"
        described.append(f"{kind} {w_0 * sample_rate / (2 * math.pi):.0f} Hz Q {q:.3f}")
    return described


def _response(params: Sequence[str | ComplexFilter], sample_rate: int, frequency: float) -> complex:
    """Return the complex response of the biquads among the filters at a frequency."""
    z_1 = cmath.exp(-2j * math.pi * frequency / sample_rate)
    response = complex(1)
    for param in params:
        if (c := _biquad(param)) is not None:
            response *= (c["b0"] + c["b1"] * z_1 + c["b2"] * z_1**2) / (
                c["a0"] + c["a1"] * z_1 + c["a2"] * z_1**2
            )
    return response


def _db(value: complex) -> float:
    """Return the level of a response in dB."""
    return 20 * math.log10(abs(value))


@pytest.mark.parametrize(
    ("channel", "with_subwoofer", "values", "filters"),
    [
        pytest.param(
            SpeakerChannel.LFE, True, {}, [MONO_SUM, LOW_PASS_80, LOW_PASS_80], id="subwoofer"
        ),
        pytest.param(
            SpeakerChannel.LFE,
            True,
            {CONF_SUBWOOFER_LEVEL: -3},
            [MONO_SUM, LOW_PASS_80, LOW_PASS_80, "volume=-3dB"],
            id="subwoofer at its own level",
        ),
        pytest.param(
            SpeakerChannel.LFE,
            True,
            {CONF_SUBWOOFER_LEVEL: 6},
            [MONO_SUM, LOW_PASS_80, LOW_PASS_80],
            id="subwoofer at a stored level above 0 dB",
        ),
        pytest.param(
            SpeakerChannel.LFE,
            True,
            {CONF_CROSSOVER_FREQUENCY: 120},
            [MONO_SUM, "low-pass 120 Hz Q 0.707", "low-pass 120 Hz Q 0.707"],
            id="subwoofer at another crossover",
        ),
        pytest.param(
            SpeakerChannel.LFE,
            True,
            {CONF_SUBWOOFER_OWN_CROSSOVER: True, CONF_SUBWOOFER_LEVEL: -4},
            [MONO_SUM, "volume=-4dB"],
            id="subwoofer with its own crossover",
        ),
        pytest.param(
            SpeakerChannel.LFE,
            True,
            {CONF_HIGH_PASS_MAIN_SPEAKERS: False},
            [MONO_SUM, LOW_PASS_80],
            id="subwoofer next to main speakers at full range",
        ),
        pytest.param(
            SpeakerChannel.FRONT_LEFT,
            True,
            {},
            ["pan=stereo|c0=FL|c1=FL", HIGH_PASS_80, HIGH_PASS_80],
            id="main speaker",
        ),
        pytest.param(
            SpeakerChannel.FRONT_LEFT,
            True,
            {CONF_SUBWOOFER_OWN_CROSSOVER: True, CONF_CROSSOVER_FREQUENCY: 150},
            ["pan=stereo|c0=FL|c1=FL", "high-pass 150 Hz Q 0.707", "high-pass 150 Hz Q 0.707"],
            id="main speaker next to a subwoofer with its own crossover",
        ),
        pytest.param(
            SpeakerChannel.FRONT_LEFT,
            True,
            {CONF_HIGH_PASS_MAIN_SPEAKERS: False},
            ["pan=stereo|c0=FL|c1=FL"],
            id="main speaker at full range",
        ),
        pytest.param(
            SpeakerChannel.FRONT_LEFT,
            True,
            {CONF_HIGH_PASS_MAIN_SPEAKERS: False, CONF_SUBWOOFER_OWN_CROSSOVER: True},
            ["pan=stereo|c0=FL|c1=FL"],
            id="main speaker at full range next to a subwoofer with its own crossover",
        ),
        pytest.param(
            SpeakerChannel.FRONT_LEFT,
            False,
            {},
            ["pan=stereo|c0=FL|c1=FL"],
            id="main speaker while the subwoofer is away",
        ),
        pytest.param(
            None,
            True,
            {},
            [HIGH_PASS_80, HIGH_PASS_80],
            id="main speaker that plays every channel",
        ),
        pytest.param(
            SpeakerChannel.FRONT_CENTER,
            True,
            {},
            [MONO_SUM, HIGH_PASS_80, HIGH_PASS_80],
            id="center speaker",
        ),
        pytest.param(
            SpeakerChannel.FRONT_CENTER,
            False,
            {},
            [MONO_SUM],
            id="center speaker while the subwoofer is away",
        ),
    ],
)
def test_player_output_plan_splits_the_bass_between_a_subwoofer_and_the_main_speakers(
    channel: SpeakerChannel | None,
    with_subwoofer: bool,
    values: dict[str, Any],
    filters: list[str],
) -> None:
    """
    The subwoofer of a multi-channel player plays the bass, and its main speakers the rest.

    The DSP of the player runs first. The subwoofer gets the mono sum, low-passed at the
    crossover unless it has a crossover of its own, at its own level. A main speaker is
    high-passed at the crossover while the subwoofer plays, unless the user lets it play the
    full range. The crossover is no filter the user set, so it is not reported as one, but it
    alters the audio of the player: every speaker reports that, also one it leaves as it is.
    The mono sum is reported as one.
    """
    audio = StreamsAudio(cast("Any", _set_mass(values, gain=-2.0)))
    audio_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    plan = audio.get_player_output_plan(
        "set-1",
        audio_format,
        audio_format,
        channels=None if channel is None else (channel,),
        with_subwoofer=with_subwoofer,
    )

    assert _describe(plan.filter_params, 48000) == ["volume=-2.0dB", *filters]
    assert plan.output_details.dsp.filters == [GainFilter(enabled=True, gain=-2.0)]
    assert plan.output_details.source_channel == (AudioChannel.ALL if MONO_SUM in filters else None)
    splits_bass = (channel == SpeakerChannel.LFE or with_subwoofer) and (
        values.get(CONF_HIGH_PASS_MAIN_SPEAKERS, True)
        or not values.get(CONF_SUBWOOFER_OWN_CROSSOVER, False)
        or values.get(CONF_SUBWOOFER_LEVEL, 0) < 0
    )
    assert plan.alters_audio == splits_bass


@pytest.mark.parametrize("sample_rate", [44100, 48000, 96000, 192000])
def test_the_crossover_of_a_subwoofer_and_its_main_speakers_sums_flat(sample_rate: int) -> None:
    """
    The low-pass of the subwoofer and the high-pass of the main speakers add up to a flat level.

    Each is 6 dB down at the crossover; an octave away from it, on its own side, each is more
    than 24 dB down.
    """
    audio = StreamsAudio(cast("Any", _set_mass({})))
    audio_format = codec_audio_format(ContentType.PCM_F32LE, sample_rate, 32)

    subwoofer = audio.get_player_output_plan(
        "set-1", audio_format, audio_format, channels=(SpeakerChannel.LFE,), with_subwoofer=True
    ).filter_params
    main = audio.get_player_output_plan(
        "set-1",
        audio_format,
        audio_format,
        channels=(SpeakerChannel.FRONT_LEFT,),
        with_subwoofer=True,
    ).filter_params

    for frequency in (20, 30, 40, 60, 80, 100, 120, 160, 200, 300, 440, 1000):
        summed = _response(subwoofer, sample_rate, frequency) + _response(
            main, sample_rate, frequency
        )
        assert _db(summed) == pytest.approx(0.0, abs=0.01), frequency
    assert _db(_response(subwoofer, sample_rate, 80)) == pytest.approx(-6.02, abs=0.05)
    assert _db(_response(main, sample_rate, 80)) == pytest.approx(-6.02, abs=0.05)
    assert _db(_response(subwoofer, sample_rate, 160)) < -24
    assert _db(_response(main, sample_rate, 40)) < -24
    assert _db(_response(subwoofer, sample_rate, 440)) < -55
    assert _db(_response(subwoofer, sample_rate, 20)) == pytest.approx(0.0, abs=0.05)
    assert _db(_response(main, sample_rate, 1000)) == pytest.approx(0.0, abs=0.05)


def test_a_subwoofer_next_to_main_speakers_at_full_range_leaves_no_dip_at_the_crossover() -> None:
    """
    With main speakers that play the full range, the subwoofer adds bass without a dip.

    Its gentler low-pass is 3 dB down at the crossover, and is still well down an octave
    above it.
    """
    audio = StreamsAudio(cast("Any", _set_mass({CONF_HIGH_PASS_MAIN_SPEAKERS: False})))
    audio_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    subwoofer = audio.get_player_output_plan(
        "set-1", audio_format, audio_format, channels=(SpeakerChannel.LFE,), with_subwoofer=True
    ).filter_params

    assert _db(_response(subwoofer, 48000, 80)) == pytest.approx(-3.01, abs=0.05)
    assert _db(_response(subwoofer, 48000, 440)) < -29
    assert _db(1 + _response(subwoofer, 48000, 80)) == pytest.approx(1.76, abs=0.05)
    assert min(_db(1 + _response(subwoofer, 48000, f)) for f in range(20, 1001, 5)) > -2


def test_player_output_plan_skips_channel_selection_for_mono_source() -> None:
    """A single channel source has no channels to select, so it is left untouched."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(enabled=False)
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.return_value = "mono"
    audio = StreamsAudio(cast("Any", mass))
    audio_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32, channels=1)

    plan = audio.get_player_output_plan(
        "player-1",
        audio_format,
        audio_format,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    assert plan.filter_params == []
    assert plan.output_details.source_channel is None


def test_player_output_plan_pans_for_the_handoff_format() -> None:
    """The pan follows the format FFmpeg emits, not a later provider side encode."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(enabled=False)
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.return_value = "mono"
    audio = StreamsAudio(cast("Any", mass))
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    plan = audio.get_player_output_plan(
        "player-1",
        pcm_format,
        codec_audio_format(ContentType.FLAC, 48000, 16, channels=1),
        handoff_format=pcm_format,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    assert plan.filter_params == ["pan=stereo|c0=0.5*FL+0.5*FR|c1=0.5*FL+0.5*FR"]


def test_mono_downmix_prevents_bit_perfect_claim() -> None:
    """A mono downmix alters the samples, even when every format stays stereo."""
    manager, _mass, _queue_data, streamdetails, output_plan, _lossy_plan = _manager_context()
    output_plan.output_details.source_channel = AudioChannel.ALL

    manager.update_output(
        "player-1",
        output_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    assert streamdetails.audio_processing is not None
    assert streamdetails.audio_processing.outputs[0].fidelity.bit_perfect is False


def test_player_output_plan_excludes_neutral_filters() -> None:
    """A filter that emits no FFmpeg params is left out of the reported chain."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=True,
        filters=[ToneControlFilter(enabled=True)],
    )
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.return_value = "stereo"
    audio = StreamsAudio(cast("Any", mass))
    audio_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    plan = audio.get_player_output_plan(
        "player-1",
        audio_format,
        audio_format,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    assert plan.output_details.dsp.filters == []
    assert not any(
        isinstance(param, str) and param.startswith("equalizer=") for param in plan.filter_params
    )


def _convolution_plan(
    known_ir_ids: list[str], ir_rate: int = 0, stream_rate: int = 48000
) -> AudioOutputPlan:
    """Build an output plan for a player convolving with impulse response "abc123"."""
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = None
    mass.storage_path = "/storage"
    mass.config.get_player_dsp_config.return_value = DSPConfig(
        enabled=True,
        filters=[ConvolutionFilter(enabled=True, ir_id="abc123")],
    )
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_dsp_irs.return_value = [
        {"ir_id": ir_id, "sample_rate": ir_rate} for ir_id in known_ir_ids
    ]
    mass.config.get_protocol_value.return_value = "stereo"
    audio = StreamsAudio(cast("Any", mass))
    audio_format = codec_audio_format(ContentType.PCM_F32LE, stream_rate, 32)
    return audio.get_player_output_plan(
        "player-1",
        audio_format,
        audio_format,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )


def test_player_output_plan_drops_convolution_with_unknown_ir() -> None:
    """An impulse response with no stored record is left out rather than failing ffmpeg."""
    plan = _convolution_plan(known_ir_ids=["other"])

    assert plan.output_details.dsp.filters == []
    assert not any(isinstance(param, ComplexFilter) for param in plan.filter_params)


def test_player_output_plan_keeps_convolution_with_known_ir() -> None:
    """An impulse response that is still stored convolves as configured."""
    plan = _convolution_plan(known_ir_ids=["abc123"])

    assert len(plan.output_details.dsp.filters) == 1
    complex_filters = [param for param in plan.filter_params if isinstance(param, ComplexFilter)]
    assert [f.inputs[0].path for f in complex_filters] == ["/storage/dsp_irs/abc123.wav"]


def test_player_output_plan_convolves_at_the_rate_of_the_stored_impulse_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream at another rate than its impulse response is convolved at the IR's rate."""
    # an ffmpeg with libsoxr, which the server then resamples every stream with
    monkeypatch.setattr(
        dsp, "get_global_cache_value", lambda key: key == CACHE_ATTR_LIBSOXR_PRESENT
    )
    plan = _convolution_plan(known_ir_ids=["abc123"], ir_rate=44100, stream_rate=96000)

    convolution = next(
        index for index, param in enumerate(plan.filter_params) if isinstance(param, ComplexFilter)
    )
    soxr = "aresample=resampler=soxr:precision=30"
    assert plan.filter_params[convolution - 1] == f"{soxr}:osr=44100"
    assert plan.filter_params[convolution + 1] == f"{soxr}:osr=96000"


def test_player_output_plan_prefers_rendering_player_channels() -> None:
    """Output channels stored on the rendering protocol win over its player's own value."""
    mass = mock_player_mass()
    player, _native = attach_mock(
        MockProvider("native", mass=mass), "native-1", player_id="parent-1"
    )
    attach_mock(MockProvider("audio", mass=mass), "child-1", role=ProtocolRole.AUDIO, player=player)
    mass.config.get_player_dsp_config.return_value = DSPConfig(enabled=False)
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.side_effect = lambda protocol_id, _key, default: {
        "child-1": "left",
        "native-1": "right",
    }.get(protocol_id, default)
    audio = StreamsAudio(cast("Any", mass))
    audio_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    plan = audio.get_player_output_plan(
        "child-1",
        audio_format,
        audio_format,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    assert plan.output_details.source_channel == AudioChannel.FL
    assert "pan=stereo|c0=FL|c1=FL" in plan.filter_params
    # processing attribution still points at the player the protocol renders for
    assert mass.streams.audio_processing.update_output.call_args.args[0] == "parent-1"


@pytest.mark.asyncio
async def test_output_format_prefers_rendering_player_channels() -> None:
    """The output format channel count follows the rendering protocol's own stored value."""
    mass = mock_player_mass()
    player, _native = attach_mock(
        MockProvider("native", mass=mass), "native-1", player_id="parent-1"
    )
    _player, protocol = attach_mock(
        MockProvider("audio", mass=mass), "child-1", role=ProtocolRole.AUDIO, player=player
    )
    protocol.declared_sample_rates = [(48000, 24)]
    mass.config.get_protocol_value.side_effect = lambda protocol_id, _key, default: {
        "child-1": "left",
        "native-1": "stereo",
    }.get(protocol_id, default)
    audio = StreamsAudio(cast("Any", mass))

    fmt = await audio.get_output_format("flac", protocol, 48000, 24, MediaType.TRACK)

    assert fmt.channels == 1


def _hires_capable_audio() -> tuple[StreamsAudio, MockProtocol]:
    """Return a StreamsAudio and the protocol of a player that can take 96 kHz / 24 bit."""
    mass = mock_player_mass()
    _player, protocol = attach_mock(MockProvider("test", mass=mass), "protocol-1")
    protocol.declared_sample_rates = [(96000, 16), (96000, 24)]
    return StreamsAudio(cast("Any", mass)), protocol


@pytest.mark.parametrize(("codec", "expected"), [("wav", 16), ("flac", 24)])
@pytest.mark.asyncio
async def test_output_format_takes_the_bit_depth_the_player_plays_the_codec_in(
    codec: str, expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 24 bit source goes out in the most bits the player takes in that codec."""
    mass = mock_player_mass()
    _player, protocol = attach_mock(MockProvider("test", mass=mass), "protocol-1")
    protocol.declared_sample_rates = [(48000, 16), (48000, 24)]
    monkeypatch.setattr(
        type(protocol),
        "playable_formats",
        property(
            lambda _self: [
                PlayableFormat(ContentType.WAV, (48000,), (16,)),
                PlayableFormat(ContentType.FLAC, (48000,), (16, 24)),
            ]
        ),
    )
    audio = StreamsAudio(cast("Any", mass))

    fmt = await audio.get_output_format(
        codec, protocol, 48000, 24, MediaType.TRACK, source_bit_depth=24
    )

    assert (fmt.sample_rate, fmt.bit_depth) == (48000, expected)


@pytest.mark.parametrize(
    ("source_bit_depth", "expected"), [(24, 24), (16, 16), (8, 16), (20, 24), (32, 24)]
)
@pytest.mark.asyncio
async def test_output_format_caps_non_track_media_at_source_depth(
    source_bit_depth: int, expected: int
) -> None:
    """Radio follows the source bit depth, rounded up to a container width."""
    audio, player = _hires_capable_audio()

    # 32 bit content depth: the internal PCM is float once normalization runs on radio
    fmt = await audio.get_output_format(
        "flac", player, 96000, 32, MediaType.RADIO, source_bit_depth=source_bit_depth
    )

    assert fmt.bit_depth == expected


@pytest.mark.asyncio
async def test_output_format_defaults_non_track_media_to_16_bit() -> None:
    """A caller that cannot state the source depth still gets the 16 bit cap."""
    audio, player = _hires_capable_audio()

    fmt = await audio.get_output_format("flac", player, 96000, 32, MediaType.RADIO)

    assert fmt.bit_depth == 16


@pytest.mark.parametrize(
    ("listed_bit_depths", "source_bit_depth", "expected"),
    [
        ((24,), 16, 24),
        ((16, 24), 16, 16),
        ((16,), 24, 16),
        ((16, 24), 24, 24),
    ],
)
@pytest.mark.parametrize("content_bit_depth", [None, 32])
@pytest.mark.parametrize("codec", ["flac", "wav"])
@pytest.mark.asyncio
async def test_output_format_stays_within_the_bit_depths_the_player_lists(
    codec: str,
    content_bit_depth: int | None,
    listed_bit_depths: tuple[int, ...],
    source_bit_depth: int,
    expected: int,
) -> None:
    """A track keeps the depth of its source, unless the player only lists other depths."""
    mass = mock_player_mass()
    _player, protocol = attach_mock(MockProvider("test", mass=mass), "protocol-1")
    # the 16 bit of another sample rate does not count for this one
    protocol.declared_sample_rates = [
        (44100, 16),
        *((48000, bit_depth) for bit_depth in listed_bit_depths),
    ]
    audio = StreamsAudio(cast("Any", mass))

    fmt = await audio.get_output_format(
        codec,
        protocol,
        48000,
        content_bit_depth or source_bit_depth,
        MediaType.TRACK,
        source_bit_depth=source_bit_depth,
    )

    assert (fmt.sample_rate, fmt.bit_depth) == (48000, expected)


@pytest.mark.parametrize(
    "media_type", [MediaType.RADIO, MediaType.AUDIO_SOURCE, MediaType.FLOW_STREAM]
)
@pytest.mark.asyncio
async def test_output_format_sends_other_media_in_a_listed_bit_depth(
    media_type: MediaType,
) -> None:
    """A player that only lists 24 bit gets 16 bit radio, live and flow audio as 24 bit."""
    mass = mock_player_mass()
    _player, protocol = attach_mock(MockProvider("test", mass=mass), "protocol-1")
    protocol.declared_sample_rates = [(48000, 24)]
    audio = StreamsAudio(cast("Any", mass))

    fmt = await audio.get_output_format("flac", protocol, 48000, 16, media_type)

    assert fmt.bit_depth == 24


@pytest.mark.asyncio
async def test_output_format_keeps_lossy_codecs_at_16_bit() -> None:
    """A lossy codec goes out as 16 bit, also to a player that only lists 24 bit."""
    mass = mock_player_mass()
    _player, protocol = attach_mock(MockProvider("test", mass=mass), "protocol-1")
    protocol.declared_sample_rates = [(48000, 24)]
    audio = StreamsAudio(cast("Any", mass))

    fmt = await audio.get_output_format(
        "mp3", protocol, 48000, 32, MediaType.TRACK, source_bit_depth=24
    )

    assert fmt.bit_depth == 16


@pytest.mark.parametrize("media_type", [MediaType.AUDIO_SOURCE, MediaType.FLOW_STREAM])
@pytest.mark.asyncio
async def test_output_format_ignores_source_depth_for_full_range_media(
    media_type: MediaType,
) -> None:
    """Live sources and flow streams keep the full player depth whatever the source says."""
    audio, player = _hires_capable_audio()

    fmt = await audio.get_output_format("flac", player, 96000, 32, media_type, source_bit_depth=16)

    assert fmt.bit_depth == 24


@pytest.mark.parametrize(
    ("reads_wav_header", "content_type", "output_format_str"),
    [
        (True, ContentType.WAV, "wav;rate=96000;bitrate=24;channels=2"),
        (False, ContentType.PCM_S24LE, "pcm;codec=pcm;rate=96000;bitrate=24;channels=2"),
    ],
)
@pytest.mark.asyncio
async def test_output_format_sends_wav_as_raw_pcm_to_a_player_that_does_not_read_its_header(
    reads_wav_header: bool,
    content_type: ContentType,
    output_format_str: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Such a player gets the PCM in the chosen format, which the Content-Type states."""
    audio, player = _hires_capable_audio()
    monkeypatch.setattr(type(player), "reads_wav_header", property(lambda _self: reads_wav_header))

    fmt = await audio.get_output_format("wav", player, 96000, 32, MediaType.FLOW_STREAM)

    assert fmt.content_type == content_type
    assert (fmt.sample_rate, fmt.bit_depth, fmt.channels) == (96000, 24, 2)
    assert fmt.output_format_str == output_format_str


@pytest.mark.asyncio
async def test_single_stream_handler_uses_declared_source_bit_depth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source depth comes from what the provider declares, not the PCM it hands over."""
    controller, request, _ = native_handler_stopping_at_output_plan(monkeypatch)
    queue_item = controller.mass.player_queues.get_item.return_value
    queue_item.media_type = MediaType.PODCAST_EPISODE
    queue_item.streamdetails.media_type = MediaType.PODCAST_EPISODE
    queue_item.streamdetails.audio_format = codec_audio_format(ContentType.OGG, 44100, 16)
    queue_item.streamdetails.decoded_audio_format = codec_audio_format(
        ContentType.PCM_S32LE, 44100, 32
    )

    with pytest.raises(OutputPlanRequested):
        await controller.serve_queue_item_stream(request)

    assert controller.audio.get_output_format.call_args.kwargs["source_bit_depth"] == 16


@pytest.mark.parametrize(
    ("audio_format", "decoded_audio_format", "content_bit_depth", "player_bit_depth", "expected"),
    [
        pytest.param(
            codec_audio_format(ContentType.FLAC, 44100, 16), None, 32, 24, 16, id="16-bit-processed"
        ),
        # a lossy source its provider hands over as 32 bit PCM, and processing on top
        pytest.param(
            codec_audio_format(ContentType.OGG, 44100, 16),
            codec_audio_format(ContentType.PCM_S32LE, 44100, 32),
            32,
            24,
            16,
            id="lossy-processed",
        ),
        pytest.param(
            codec_audio_format(ContentType.FLAC, 96000, 24), None, 32, 24, 24, id="24-bit-processed"
        ),
        pytest.param(
            codec_audio_format(ContentType.FLAC, 96000, 24), None, 32, 16, 16, id="16-bit-player"
        ),
        pytest.param(
            codec_audio_format(ContentType.FLAC, 44100, 16),
            None,
            16,
            24,
            16,
            id="16-bit-unprocessed",
        ),
        # DSD is probed as 8 bit and decodes to more
        pytest.param(codec_audio_format(ContentType.DSF, 88200, 8), None, 32, 24, 24, id="dsd"),
    ],
)
@pytest.mark.asyncio
async def test_single_stream_sends_no_more_bits_than_the_source_has(
    monkeypatch: pytest.MonkeyPatch,
    audio_format: AudioFormat,
    decoded_audio_format: AudioFormat | None,
    content_bit_depth: int,
    player_bit_depth: int,
    expected: int,
) -> None:
    """A player gets the bits of the source, also when processing works on it in float."""
    controller, request, _ = native_handler_stopping_at_output_plan(monkeypatch)
    streamdetails = controller.mass.player_queues.get_item.return_value.streamdetails
    streamdetails.audio_format = audio_format
    streamdetails.decoded_audio_format = decoded_audio_format
    controller.audio.select_pcm_format.return_value = codec_audio_format(
        ContentType.from_bit_depth(content_bit_depth), 48000, content_bit_depth
    )
    audio, protocol = _hires_capable_audio()
    protocol.declared_sample_rates = [(48000, 16), (48000, player_bit_depth)]
    picked: list[AudioFormat] = []

    async def _get_output_format(**kwargs: Any) -> AudioFormat:
        picked.append(await audio.get_output_format(**{**kwargs, "player": protocol}))
        return picked[-1]

    controller.audio.get_output_format = _get_output_format
    with pytest.raises(OutputPlanRequested):
        await controller.serve_queue_item_stream(request)

    assert picked[0].bit_depth == expected


class _FlowStreamRequested(Exception):
    """Signal that a flow stream handler asked for the audio of its flow."""


@pytest.mark.parametrize(("start_bit_depth", "output_bit_depth"), [(16, 16), (24, 24)])
@pytest.mark.asyncio
async def test_processed_flow_stream_carries_the_bits_of_its_first_item(
    monkeypatch: pytest.MonkeyPatch,
    start_bit_depth: int,
    output_bit_depth: int,
) -> None:
    """A processed flow carries the bits of its first item."""
    controller, request, _ = native_handler_stopping_at_output_plan(monkeypatch)
    streamdetails = controller.mass.player_queues.get_item.return_value.streamdetails
    streamdetails.audio_format = codec_audio_format(ContentType.FLAC, 48000, start_bit_depth)
    audio, protocol = _hires_capable_audio()
    protocol.declared_sample_rates = [(48000, 16), (48000, 24)]
    picked: list[AudioFormat] = []

    async def _get_output_format(**kwargs: Any) -> AudioFormat:
        picked.append(await audio.get_output_format(**{**kwargs, "player": protocol}))
        return picked[-1]

    controller.audio.get_output_format = _get_output_format
    controller.audio.get_player_output_plan.side_effect = None
    controller.audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=[])
    controller.audio.get_queue_flow_stream = MagicMock(side_effect=_FlowStreamRequested)
    with pytest.raises(_FlowStreamRequested):
        await controller.serve_queue_flow_stream(request)

    assert [output_format.bit_depth for output_format in picked] == [output_bit_depth]


@pytest.mark.asyncio
async def test_single_stream_handler_shares_native_group_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The regular single-item HTTP stream registers native group members."""
    controller, request, group_members = native_handler_stopping_at_output_plan(monkeypatch)

    with pytest.raises(OutputPlanRequested):
        await controller.serve_queue_item_stream(request)

    assert controller.audio.get_player_output_plan.call_args.kwargs["shared_player_ids"] is (
        group_members
    )


@pytest.mark.asyncio
async def test_flow_stream_handler_shares_native_group_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The regular flow HTTP stream registers native group members."""
    controller, request, group_members = native_handler_stopping_at_output_plan(monkeypatch)

    with pytest.raises(OutputPlanRequested):
        await controller.serve_queue_flow_stream(request)

    assert controller.audio.get_player_output_plan.call_args.kwargs["shared_player_ids"] is (
        group_members
    )


@pytest.mark.parametrize(
    ("flow_log", "current_item_id", "expected_item_id"),
    [
        ([], "item-2", "item-1"),
        ([PlayLogEntry("item-1")], "item-2", "item-2"),
        ([PlayLogEntry("item-1")], None, "item-1"),
    ],
    ids=["first_request", "repeat_request", "repeat_request_without_current_item"],
)
@pytest.mark.asyncio
async def test_flow_stream_handler_continues_a_repeat_request_at_the_current_item(
    monkeypatch: pytest.MonkeyPatch,
    flow_log: list[PlayLogEntry],
    current_item_id: str | None,
    expected_item_id: str,
) -> None:
    """A repeat flow request starts at the item that plays now instead of the url item."""
    controller, request, _ = native_handler_stopping_at_output_plan(monkeypatch)
    controller.mass.player_queues.get.return_value.current_item = (
        SimpleNamespace(queue_item_id=current_item_id) if current_item_id else None
    )
    controller.mass.player_queues.queue_data.return_value.flow_mode_stream_log = flow_log

    with pytest.raises(OutputPlanRequested):
        await controller.serve_queue_flow_stream(request)

    controller.mass.player_queues.get_item.assert_called_once_with("queue-1", expected_item_id)


@pytest.mark.parametrize(
    ("error", "available"),
    [
        (RetriesExhausted("Not retrying, asked to wait 3600 seconds"), True),
        (ProviderSubscriptionError("Subscription expired"), True),
        (MediaNotFoundError("gone"), False),
    ],
    ids=["provider_backs_off", "subscription_expired", "item_not_found"],
)
@pytest.mark.asyncio
async def test_item_stream_handler_preserves_availability_on_provider_errors(
    monkeypatch: pytest.MonkeyPatch, error: MusicAssistantError, available: bool
) -> None:
    """Provider access errors leave the item available; a missing track does not."""
    controller, request, _ = native_handler_stopping_at_output_plan(monkeypatch)
    queue_item = controller.mass.player_queues.get_item.return_value
    queue_item.streamdetails = None
    queue_item.available = True
    controller.audio.get_stream_details = AsyncMock(side_effect=error)

    with pytest.raises(web.HTTPNotFound):
        await controller.serve_queue_item_stream(request)

    assert queue_item.available is available


@pytest.mark.parametrize(
    ("method", "error", "level"),
    [
        ("HEAD", MediaNotFoundError("gone"), logging.DEBUG),
        ("GET", RetriesExhausted("Not retrying, asked to wait 3600 seconds"), logging.WARNING),
        ("GET", MediaNotFoundError("gone"), logging.ERROR),
    ],
    ids=["probe", "transient_on_get", "failure_on_get"],
)
@pytest.mark.asyncio
async def test_item_stream_handler_logs_an_error_only_for_a_real_failure_on_a_get(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    method: str,
    error: MusicAssistantError,
    level: int,
) -> None:
    """A failed streamdetails lookup on a probe or with a transient error logs no error."""
    controller, request, _ = native_handler_stopping_at_output_plan(monkeypatch)
    controller.logger = logging.getLogger("test.streams.item_stream_handler")
    request.method = method
    controller.mass.player_queues.get_item.return_value.streamdetails = None
    controller.audio.get_stream_details = AsyncMock(side_effect=error)

    with (
        caplog.at_level(logging.DEBUG, logger=controller.logger.name),
        pytest.raises(web.HTTPNotFound),
    ):
        await controller.serve_queue_item_stream(request)

    logged = [r for r in caplog.records if "Failed to get streamdetails" in r.message]
    assert [r.levelno for r in logged] == [level]


@pytest.mark.asyncio
async def test_flow_stream_handler_refuses_a_session_that_streamed_to_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flow request for a session whose stream already ended gets a 404 instead of audio."""
    controller, request, _ = native_handler_stopping_at_output_plan(monkeypatch)
    controller.mass.player_queues.flow_stream_finished.return_value = True

    with pytest.raises(web.HTTPNotFound):
        await controller.serve_queue_flow_stream(request)

    controller.mass.player_queues.flow_stream_finished.assert_called_once_with("queue-1")
    controller.audio.select_flow_pcm_format.assert_not_awaited()


@pytest.mark.asyncio
async def test_flow_stream_handler_ends_a_range_continuation_of_a_finished_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A player resuming a finished flow stream with a Range request is told the stream ends there.

    Cast receivers reconnect with a Range request when the stream closes short of its
    declared length; a 404 makes them drop their buffer, a 416 lets them play it out.
    """
    controller, request, _ = native_handler_stopping_at_output_plan(monkeypatch)
    controller.mass.player_queues.flow_stream_finished.return_value = True
    request.headers = {"Range": "bytes=2401175-"}
    request.http_range = slice(2401175, None)

    with pytest.raises(web.HTTPRequestRangeNotSatisfiable) as exc_info:
        await controller.serve_queue_flow_stream(request)

    assert exc_info.value.headers["Content-Range"] == "bytes */2401175"
    controller.audio.select_flow_pcm_format.assert_not_awaited()


def test_flow_get_stream_continues_a_repeat_call_at_the_current_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repeat raw flow stream of a session starts at the item that plays now."""
    controller, _, _ = native_handler_stopping_at_output_plan(monkeypatch)
    controller.mass.player_queues.get.return_value.current_item = SimpleNamespace(
        queue_item_id="item-2"
    )
    controller.mass.player_queues.queue_data.return_value.flow_mode_stream_log = [
        PlayLogEntry("item-1")
    ]
    controller.mass.players.get_output_protocol.return_value.flow_mode = True

    controller.get_stream(
        PlayerMedia(
            uri="library://track/1",
            media_type=MediaType.TRACK,
            source_id="queue-1",
            queue_item_id="item-1",
            queue_session_id="session-1",
        ),
        codec_audio_format(ContentType.PCM_F32LE, 48000, 32),
        player_id="protocol-1",
    )

    controller.mass.player_queues.get_item.assert_called_once_with("queue-1", "item-2")


def test_protocol_output_uses_player_settings() -> None:
    """Output details of an audio protocol use the configuration of its player."""
    mass = mock_player_mass()
    native = MockProvider("native", mass=mass)
    audio_provider = MockProvider("audio", mass=mass)
    player, _native = attach_mock(native, "native-1", player_id="player-1")
    attach_mock(audio_provider, "protocol-1", role=ProtocolRole.AUDIO, player=player)
    shared_player, _native_2 = attach_mock(native, "native-2", player_id="player-2")
    attach_mock(audio_provider, "protocol-2", role=ProtocolRole.AUDIO, player=shared_player)
    mass.config.get_player_dsp_config.side_effect = lambda player_id: DSPConfig(
        preset_id=f"{player_id}-preset"
    )
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.side_effect = lambda _protocol_id, _key, default: (
        False if isinstance(default, bool) else "right"
    )
    audio = StreamsAudio(cast("Any", mass))
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 44100, 16)

    plan = audio.get_player_output_plan(
        "protocol-1",
        pcm_format,
        pcm_format,
        shared_player_ids={"protocol-1", "protocol-2"},
        queue_id="queue-1",
        session_id="session-1",
    )

    assert plan.output_details.player_ids == ["player-1", "player-2"]
    assert plan.output_details.dsp.preset_id == "player-1-preset"
    assert plan.dsp_config_id == "player-1"
    assert plan.output_details.source_channel == AudioChannel.FR
    # the output channels are looked up on the rendering protocol first (no value
    # stored there in this scenario), then resolved from the own protocol of its player
    assert {call.args[0] for call in mass.config.get_protocol_value.call_args_list} == {
        "native-1",
        "protocol-1",
    }
    mass.streams.audio_processing.update_output.assert_called_once_with(
        "player-1",
        plan,
        shared_player_ids={"player-2"},
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id=None,
    )


def test_unsupported_group_preserves_configured_preset() -> None:
    """Runtime DSP suppression retains the selected preset identity."""
    mass = mock_player_mass()
    provider = MockProvider("test", mass=mass)
    _leader, leader_protocol = attach_mock(provider, "leader-protocol-1", player_id="leader-1")
    attach_mock(provider, "child-protocol-1", player_id="child-1")
    leader_protocol._attr_group_members = ["leader-protocol-1", "child-protocol-1"]
    leader_protocol._attr_supported_features = set()
    mass.config.get_player_dsp_config.side_effect = lambda _player_id: DSPConfig(
        enabled=True,
        preset_id="group-preset",
    )
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.return_value = "stereo"
    audio = StreamsAudio(cast("Any", mass))
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    plan = audio.get_player_output_plan("leader-1", pcm_format, pcm_format)

    assert plan.dsp_config_id == "leader-1"
    assert plan.output_details.dsp.state == DSPState.DISABLED_BY_UNSUPPORTED_GROUP
    assert plan.output_details.dsp.preset_id == "group-preset"


ROOM_CORRECTION_STAGE = RoomCorrectionStage("/rc/correction.wav", 48000, 2, delay=2880)
ROOM_CORRECTION_FILTERS: list[DSPFilter] = [
    ToneControlFilter(enabled=True, bass_level=2.0),
    GainFilter(enabled=True, gain=-3.0),
]


ROOM_CORRECTION_LIMITER = SafetyLimiterFilter(enabled=True)


def _room_correction_mass(
    *,
    playing: bool = True,
    dsp_enabled: bool = True,
    grouped: bool = False,
    filters: list[DSPFilter] = ROOM_CORRECTION_FILTERS,
) -> MagicMock:
    """
    Return a server double whose player has two filters and may play room correction.

    :param playing: Whether the player plays a room correction profile.
    :param dsp_enabled: Whether the player's DSP is switched on.
    :param grouped: Whether the player leads a group that keeps it from DSP.
    :param filters: The filters of the player's DSP config.
    """
    mass = mock_player_mass()
    provider = MockProvider("test", mass=mass)
    _player, protocol = attach_mock(provider, "protocol-1", player_id="player-1")
    if grouped:
        attach_mock(provider, "child-protocol-1", player_id="child-1")
        protocol._attr_group_members = ["protocol-1", "child-protocol-1"]
        protocol._attr_supported_features = set()
    mass.config.get_player_dsp_config.side_effect = lambda _player_id: DSPConfig(
        enabled=dsp_enabled, filters=deepcopy(filters)
    )
    mass.config.get_protocol_value.return_value = "stereo"
    profile = SimpleNamespace(profile_id="profile-1", name="Sofa")
    mass.room_correction.playing_profile.return_value = profile if playing else None
    mass.room_correction.correction_stage.return_value = ROOM_CORRECTION_STAGE
    return mass


def _dsp_params(filters: list[DSPFilter], pcm_format: AudioFormat) -> list[str | ComplexFilter]:
    """Return the filter params of DSP filters that play."""
    return [
        param
        for dsp_filter in filters
        if dsp_filter.enabled
        for param in filter_to_ffmpeg_params(dsp_filter, pcm_format, ir_dir="", irs={})
    ]


@pytest.mark.parametrize(
    "filters",
    [
        ROOM_CORRECTION_FILTERS,
        [ROOM_CORRECTION_FILTERS[0], SafetyLimiterFilter(enabled=False)],
        [*ROOM_CORRECTION_FILTERS, SafetyLimiterFilter(enabled=True, ceiling=-1.0)],
    ],
    ids=["no_safety_limiter", "safety_limiter_off", "safety_limiter_on"],
)
def test_room_correction_plays_first_and_leaves_the_limiting_to_a_dsp_that_is_on(
    filters: list[DSPFilter],
) -> None:
    """With the DSP on the chain after the correction is the user's own, with or without a limiter."""
    audio = StreamsAudio(cast("Any", _room_correction_mass(filters=filters)))
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)
    playing = [dsp_filter for dsp_filter in filters if dsp_filter.enabled]

    plan = audio.get_player_output_plan("player-1", pcm_format, pcm_format)

    assert plan.filter_params == [
        *room_correction_params(ROOM_CORRECTION_STAGE, pcm_format),
        *_dsp_params(playing, pcm_format),
    ]
    assert plan.dsp_param_count == len(plan.filter_params)
    # the correction is reported by its own field only
    assert plan.output_details.dsp == AudioDSPDetails(
        state=DSPState.ENABLED, filters=playing, room_correction_name="Sofa"
    )


def test_room_correction_plays_with_its_limiter_while_the_dsp_is_off() -> None:
    """With the DSP switched off the room correction still plays, followed by a limiter."""
    audio = StreamsAudio(cast("Any", _room_correction_mass(dsp_enabled=False)))
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    plan = audio.get_player_output_plan("player-1", pcm_format, pcm_format)

    assert plan.filter_params == [
        *room_correction_params(ROOM_CORRECTION_STAGE, pcm_format),
        *_dsp_params([ROOM_CORRECTION_LIMITER], pcm_format),
    ]
    assert plan.output_details.dsp == AudioDSPDetails(
        state=DSPState.DISABLED, filters=[ROOM_CORRECTION_LIMITER], room_correction_name="Sofa"
    )


@pytest.mark.parametrize("preview", [False, True], ids=["saved", "preview"])
@pytest.mark.parametrize(
    ("layout", "channel", "with_subwoofer", "virtual_bass"),
    [
        (None, None, False, True),
        (ChannelLayout.STEREO, SpeakerChannel.FRONT_LEFT, False, True),
        # the speakers of a set whose subwoofer plays, each with a stream of its own
        (None, SpeakerChannel.LFE, True, False),
        (None, SpeakerChannel.FRONT_LEFT, True, False),
        # a set that splits the bass of its one stream itself, or whose subwoofer is away
        (ChannelLayout.LAYOUT_2_1, None, False, False),
        (ChannelLayout.LAYOUT_5_1, None, False, False),
    ],
)
def test_a_set_with_a_subwoofer_plays_its_room_correction_without_virtual_bass(
    layout: ChannelLayout | None,
    channel: SpeakerChannel | None,
    with_subwoofer: bool,
    virtual_bass: bool,
    preview: bool,
) -> None:
    """No speaker of such a set plays virtual bass, since the subwoofer plays those notes itself."""
    mass = _room_correction_mass(filters=[])
    protocol = mass.players.get_output_protocol("protocol-1")
    protocol._attr_channel_layout = layout
    protocol.player.update_state()
    audio = StreamsAudio(cast("Any", mass))
    stage = replace(ROOM_CORRECTION_STAGE, virtual_bass=VirtualBass(120.0))
    mass.room_correction.correction_stage.return_value = stage
    if preview:
        audio.set_room_correction_preview("player-1", RoomCorrectionPreview(stage))
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    plan = audio.get_player_output_plan(
        "protocol-1",
        pcm_format,
        pcm_format,
        channels=None if channel is None else (channel,),
        with_subwoofer=with_subwoofer,
    )

    played = room_correction_params(stage if virtual_bass else ROOM_CORRECTION_STAGE, pcm_format)
    assert plan.filter_params[: plan.dsp_param_count] == played


def test_a_room_correction_switched_off_takes_its_limiter_along() -> None:
    """The limiter of a correction leaves the output with the correction."""
    mass = _room_correction_mass(dsp_enabled=False)
    audio = StreamsAudio(cast("Any", mass))
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)
    limiter = _dsp_params([ROOM_CORRECTION_LIMITER], pcm_format)
    corrected = audio.get_player_output_plan("player-1", pcm_format, pcm_format)
    mass.room_correction.playing_profile.return_value = None

    plan = audio.get_player_output_plan("player-1", pcm_format, pcm_format)

    assert corrected.filter_params[-1:] == limiter
    assert plan.filter_params == []
    assert plan.output_details.dsp == AudioDSPDetails(state=DSPState.DISABLED)


@pytest.mark.parametrize(
    ("grouped", "playing", "dsp_enabled", "state", "filters"),
    [
        (True, True, False, DSPState.DISABLED_BY_UNSUPPORTED_GROUP, []),
        (False, False, True, DSPState.ENABLED, ROOM_CORRECTION_FILTERS),
    ],
    ids=["grouped", "not_playing"],
)
def test_room_correction_stays_off_when_it_cannot_play(
    grouped: bool, playing: bool, dsp_enabled: bool, state: DSPState, filters: list[Any]
) -> None:
    """A group that prevents DSP, or a room correction without a profile, plays none."""
    mass = _room_correction_mass(playing=playing, dsp_enabled=dsp_enabled, grouped=grouped)
    audio = StreamsAudio(cast("Any", mass))
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    plan = audio.get_player_output_plan("player-1", pcm_format, pcm_format)

    assert not any(isinstance(param, ComplexFilter) for param in plan.filter_params)
    assert plan.output_details.dsp.state == state
    assert plan.output_details.dsp.filters == filters
    assert plan.output_details.dsp.room_correction_name is None


def test_a_room_correction_the_stream_cannot_carry_is_not_reported() -> None:
    """A stereo profile on a mono stream plays nothing, so the details name no profile."""
    audio = StreamsAudio(cast("Any", _room_correction_mass()))
    mono_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32, channels=1)

    plan = audio.get_player_output_plan("player-1", mono_format, mono_format)

    assert not any(isinstance(param, ComplexFilter) for param in plan.filter_params)
    assert plan.output_details.dsp.room_correction_name is None


def test_a_bypassed_player_streams_without_its_dsp_and_room_correction() -> None:
    """A bypass leaves the DSP filters and the room correction out until it is switched back."""
    audio = StreamsAudio(cast("Any", _room_correction_mass()))
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    audio.set_dsp_bypass("player-1", True)
    bypassed = audio.get_player_output_plan("player-1", pcm_format, pcm_format)
    audio.set_dsp_bypass("player-1", False)
    restored = audio.get_player_output_plan("player-1", pcm_format, pcm_format)

    assert bypassed.filter_params == []
    assert bypassed.output_details.dsp == AudioDSPDetails(state=DSPState.DISABLED)
    assert restored.output_details.dsp.room_correction_name == "Sofa"
    assert restored.output_details.dsp.filters == ROOM_CORRECTION_FILTERS


def test_a_preview_plays_in_place_of_the_stored_room_correction() -> None:
    """A preview replaces the stored profile ahead of the DSP filters, and names no profile."""
    audio = StreamsAudio(cast("Any", _room_correction_mass()))
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)
    preview_stage = RoomCorrectionStage("/rc/preview.wav", 48000, 2)

    audio.set_room_correction_preview("player-1", RoomCorrectionPreview(preview_stage, -1.5))
    previewing = audio.get_player_output_plan("player-1", pcm_format, pcm_format)
    audio.set_room_correction_preview("player-1", None)
    restored = audio.get_player_output_plan("player-1", pcm_format, pcm_format)

    assert previewing.filter_params == [
        *room_correction_params(preview_stage, pcm_format),
        "volume=-1.5dB",
        *_dsp_params(ROOM_CORRECTION_FILTERS, pcm_format),
    ]
    assert previewing.output_details.dsp.room_correction_name is None
    assert restored.output_details.dsp.room_correction_name == "Sofa"


def test_a_preview_without_correction_plays_at_its_gain_through_the_limiter() -> None:
    """The version without correction is level matched and limited as every other version is."""
    mass = _room_correction_mass(playing=False, dsp_enabled=False)
    audio = StreamsAudio(cast("Any", mass))
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    audio.set_room_correction_preview("player-1", RoomCorrectionPreview(None, -3.0))
    plan = audio.get_player_output_plan("player-1", pcm_format, pcm_format)

    assert plan.filter_params == [
        "volume=-3.0dB",
        *_dsp_params([ROOM_CORRECTION_LIMITER], pcm_format),
    ]
    assert plan.output_details.dsp == AudioDSPDetails(
        state=DSPState.DISABLED, filters=[ROOM_CORRECTION_LIMITER]
    )


@pytest.mark.parametrize(
    ("dsp_enabled", "playing", "preview", "bit_perfect"),
    [
        (True, False, None, True),
        (True, True, None, False),
        (True, False, RoomCorrectionPreview(ROOM_CORRECTION_STAGE), False),
        (True, False, RoomCorrectionPreview(None, -3.0), False),
        (True, False, RoomCorrectionPreview(None, 0.0), True),
        (False, False, None, True),
        (False, True, None, False),
        (False, False, RoomCorrectionPreview(None, 0.0), False),
    ],
    ids=[
        "none",
        "profile",
        "preview",
        "preview_gain_only",
        "preview_changes_nothing",
        "dsp_off_none",
        "dsp_off_profile",
        "dsp_off_preview_limiter_only",
    ],
)
def test_an_output_that_plays_room_correction_is_not_bit_perfect(
    dsp_enabled: bool, playing: bool, preview: RoomCorrectionPreview | None, bit_perfect: bool
) -> None:
    """With a DSP that changes nothing, only what a correction, preview or its limiter alters counts."""
    mass = _room_correction_mass(playing=playing, dsp_enabled=dsp_enabled, filters=[])
    audio = StreamsAudio(cast("Any", mass))
    source_format = codec_audio_format(ContentType.FLAC, 48000, 24)
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)
    audio.set_room_correction_preview("player-1", preview)
    manager, _mass, _queue_data, streamdetails, _lossless_plan, _lossy_plan = _manager_context()
    streamdetails.audio_format = source_format
    manager.update_item_runtime(
        "queue-1",
        "session-1",
        "item-1",
        input_format=pcm_format,
        pcm_format=pcm_format,
        normalization=None,
        playback_speed=1.0,
    )

    manager.update_output(
        "player-1",
        audio.get_player_output_plan("player-1", pcm_format, source_format),
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )

    chain = cast("AudioProcessingChain", streamdetails.audio_processing)
    assert chain.outputs[0].fidelity.bit_perfect is bit_perfect


def test_a_preview_without_correction_stays_out_where_the_corrections_cannot_play() -> None:
    """A mono stream plays the stereo versions unchanged, so the one without correction too."""
    mass = _room_correction_mass(playing=False, dsp_enabled=False)
    audio = StreamsAudio(cast("Any", mass))
    mono_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32, channels=1)

    audio.set_room_correction_preview(
        "player-1", RoomCorrectionPreview(None, -3.0, stereo_only=True)
    )
    plan = audio.get_player_output_plan("player-1", mono_format, mono_format)

    assert plan.filter_params == []
    assert plan.output_details.dsp == AudioDSPDetails(state=DSPState.DISABLED)


@pytest.mark.asyncio
async def test_stale_flow_generator_does_not_mutate_active_session() -> None:
    """A deferred flow generator exits before clearing newer session state."""
    mass = MagicMock()
    queue_data = SimpleNamespace(session_id="session-2", flow_mode_stream_log=["current"])
    mass.player_queues.queue_data.return_value = queue_data
    audio = StreamsAudio(cast("Any", mass))
    queue = SimpleNamespace(queue_id="queue-1", display_name="Queue", flow_mode=False)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue),
        MagicMock(),
        codec_audio_format(ContentType.PCM_F32LE, 48000, 32),
        session_id="session-1",
    )

    with pytest.raises(StopAsyncIteration):
        await anext(stream)

    assert not queue.flow_mode
    assert queue_data.flow_mode_stream_log == ["current"]


@pytest.mark.asyncio
async def test_duplicate_flow_producer_does_not_interleave_the_play_log() -> None:
    """A second flow request for one session keeps the play log of the first out of the queue."""

    def _flow_item(item_id: str) -> Any:
        return SimpleNamespace(
            queue_item_id=item_id,
            name=item_id,
            media_type=MediaType.TRACK,
            duration=300,
            extra_attributes={},
            streamdetails=SimpleNamespace(
                fade_in=False,
                stream_error=False,
                tail_overlap=None,
                uri=f"test://{item_id}",
                seek_position=0,
                duration=300,
                buffer=None,
                seconds_streamed=None,
                is_realtime=False,
                audio_format=codec_audio_format(ContentType.PCM_F32LE, 48000, 32),
            ),
        )

    items = {item_id: _flow_item(item_id) for item_id in ("item-1", "item-2")}

    async def _load_next(_queue_id: str, current_id: str) -> Any:
        if current_id == "item-1":
            return items["item-2"]
        raise QueueEmpty

    mass = MagicMock()
    queue_data = SimpleNamespace(session_id="session-1", flow_mode_stream_log=[])
    mass.player_queues.queue_data.return_value = queue_data
    mass.player_queues.load_next_queue_item = _load_next
    mass.streams.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
    mass.config.get_raw_core_config_value.return_value = 0
    mass.player_queues.get_active_queue.return_value = None
    audio = StreamsAudio(cast("Any", mass))

    async def _one_chunk(*_args: object, **_kwargs: object) -> AsyncGenerator[bytes]:
        yield b"\x00" * 16

    audio.get_queue_item_stream = _one_chunk  # type: ignore[method-assign]
    queue = cast(
        "Any",
        SimpleNamespace(
            queue_id="queue-1",
            display_name="Queue",
            flow_mode=False,
            overlay_enabled=False,
            overlay_source=None,
        ),
    )
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    # the probing connection opens the flow url and logs its first track
    first = audio.get_queue_flow_stream(queue, items["item-1"], pcm_format, session_id="session-1")
    await anext(first)
    assert [entry.queue_item_id for entry in queue_data.flow_mode_stream_log] == ["item-1"]

    # the connection that really plays opens the same url and publishes its own play log
    second = audio.get_queue_flow_stream(queue, items["item-1"], pcm_format, session_id="session-1")
    await anext(second)
    live_log = queue_data.flow_mode_stream_log

    # the first producer moves on to its next track; that entry must not reach the live log
    await anext(first)
    assert queue_data.flow_mode_stream_log is live_log
    assert [entry.queue_item_id for entry in live_log] == ["item-1"]

    await first.aclose()
    await second.aclose()


@pytest.mark.parametrize(
    ("second_finished_an_item", "first_still_runs", "hands_back"),
    [(False, True, True), (True, True, False), (False, False, False)],
    ids=["probe", "reconnect_that_played", "reconnect_after_first_ended"],
)
@pytest.mark.asyncio
async def test_dropped_second_flow_producer_hands_back_the_play_log(
    second_finished_an_item: bool, first_still_runs: bool, hands_back: bool
) -> None:
    """A second flow request that only probed the url hands the play log back when it drops."""
    audio, mass, queue, _ = _consumer_flow_context()
    items = {item_id: _flow_queue_item(item_id) for item_id in ("item-1", "item-2", "item-3")}

    async def _load_next(_queue_id: str, current_id: str) -> Any:
        if current_id == "item-1":
            return items["item-2"]
        if current_id == "item-2":
            return items["item-3"]
        raise QueueEmpty

    mass.player_queues.load_next_queue_item = _load_next
    queue_data = mass.player_queues.queue_data.return_value
    pcm_format = codec_audio_format(ContentType.PCM_F32LE, 48000, 32)

    first = audio.get_queue_flow_stream(queue, items["item-1"], pcm_format, session_id="session-1")
    await anext(first)
    first_log = queue_data.flow_mode_stream_log

    # a second connection opens the same url and drops again
    second = audio.get_queue_flow_stream(queue, items["item-1"], pcm_format, session_id="session-1")
    await anext(second)
    if second_finished_an_item:
        await anext(second)
    second_log = queue_data.flow_mode_stream_log
    if not first_still_runs:
        await first.aclose()
    await second.aclose()

    if hands_back:
        assert queue_data.flow_mode_stream_log is first_log
        await anext(first)
        assert [entry.queue_item_id for entry in first_log] == ["item-1", "item-2"]
    else:
        assert queue_data.flow_mode_stream_log is second_log

    await first.aclose()


@pytest.mark.parametrize("produces_audio", [True, False], ids=["audio", "no_audio"])
@pytest.mark.asyncio
async def test_flow_producer_ends_once_its_consumer_left(produces_audio: bool) -> None:
    """A producer whose consumer left ends before its next item instead of walking the queue."""
    items = [_flow_queue_item(f"item-{index}") for index in range(1, 9)]
    mass = MagicMock()
    mass.player_queues.queue_data.return_value = SimpleNamespace(
        session_id="session-1", flow_mode_stream_log=[]
    )
    mass.player_queues.load_next_queue_item = AsyncMock(side_effect=[*items[1:], QueueEmpty])
    mass.streams.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
    mass.config.get_raw_core_config_value.return_value = 0
    mass.player_queues.get_active_queue.return_value = None
    audio = StreamsAudio(cast("Any", mass))
    connected = True
    streamed_item_ids: list[str] = []

    async def _item_stream(
        queue_item: Any, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        nonlocal connected
        streamed_item_ids.append(queue_item.queue_item_id)
        if produces_audio:
            yield b"\x00" * 16
        # the player drops the connection while this item plays
        connected = False

    audio.get_queue_item_stream = _item_stream  # type: ignore[method-assign]
    queue = cast(
        "Any",
        SimpleNamespace(
            queue_id="queue-1",
            display_name="Queue",
            flow_mode=False,
            overlay_enabled=False,
            overlay_source=None,
        ),
    )
    stream = audio.get_queue_flow_stream(
        queue,
        items[0],
        codec_audio_format(ContentType.PCM_F32LE, 48000, 32),
        session_id="session-1",
        consumer_connected=lambda: connected,
    )

    chunks = [chunk async for chunk in stream]

    assert len(chunks) == (1 if produces_audio else 0)
    assert streamed_item_ids == ["item-1"]
    mass.player_queues.load_next_queue_item.assert_not_awaited()
    mass.player_queues.queue_buffer_completed.assert_not_called()


@pytest.mark.asyncio
async def test_flow_producer_without_a_consumer_leaves_the_play_log_alone() -> None:
    """A producer whose consumer is gone at its start keeps the session's published play log."""
    audio, mass, queue, streamed_item_ids = _consumer_flow_context()
    played_entry = PlayLogEntry("item-1")
    published_log = [played_entry]
    queue_data = mass.player_queues.queue_data.return_value
    queue_data.flow_mode_stream_log = published_log
    stream = audio.get_queue_flow_stream(
        queue,
        _flow_queue_item("item-1"),
        codec_audio_format(ContentType.PCM_F32LE, 48000, 32),
        session_id="session-1",
        consumer_connected=lambda: False,
    )

    chunks = [chunk async for chunk in stream]

    assert chunks == []
    assert streamed_item_ids == []
    assert queue_data.flow_mode_stream_log is published_log
    assert published_log == [played_entry]
    mass.player_queues.queue_buffer_completed.assert_not_called()


@pytest.mark.parametrize("next_item_loads", [True, False], ids=["next_item", "queue_empty"])
@pytest.mark.asyncio
async def test_flow_producer_ends_when_its_consumer_leaves_during_the_next_item_load(
    next_item_loads: bool,
) -> None:
    """A consumer that leaves while the next item loads gets no more items or queue completion."""
    audio, mass, queue, streamed_item_ids = _consumer_flow_context()
    connected = True

    async def _load_next(*_args: object) -> Any:
        nonlocal connected
        # the player drops the connection while the next item loads
        connected = False
        if next_item_loads:
            return _flow_queue_item("item-2")
        raise QueueEmpty

    mass.player_queues.load_next_queue_item = _load_next
    stream = audio.get_queue_flow_stream(
        queue,
        _flow_queue_item("item-1"),
        codec_audio_format(ContentType.PCM_F32LE, 48000, 32),
        session_id="session-1",
        consumer_connected=lambda: connected,
    )

    chunks = [chunk async for chunk in stream]

    assert len(chunks) == 1
    assert streamed_item_ids == ["item-1"]
    mass.player_queues.queue_buffer_completed.assert_not_called()


@pytest.mark.asyncio
async def test_flow_source_error_skips_item_without_completing_it() -> None:
    """An item-stream error skips to the next queue item; the flow itself continues."""
    mass = MagicMock()
    streamdetails = SimpleNamespace(
        buffer=None,
        fade_in=False,
        stream_error=False,
        tail_overlap=None,
        uri="audiobookshelf://book",
        # resumed so close to its end that a pass ending without an error measures its length
        seek_position=3599,
        duration=3600,
        is_realtime=False,
    )
    queue_item = SimpleNamespace(
        queue_item_id="item-1",
        name="book",
        media_type=MediaType.AUDIOBOOK,
        streamdetails=streamdetails,
        extra_attributes={},
    )
    queue_data = SimpleNamespace(session_id="session-1", flow_mode_stream_log=[])
    mass.player_queues.queue_data.return_value = queue_data
    mass.player_queues.load_next_queue_item.side_effect = QueueEmpty
    mass.streams.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
    mass.config.get_raw_core_config_value.return_value = 0
    mass.streams.audio_processing.update_item_context = MagicMock()
    mass.player_queues.queue_buffer_completed = MagicMock()
    mass.player_queues.get_active_queue.return_value = None
    audio = StreamsAudio(cast("Any", mass))

    async def _failed_stream(*_args: object, **_kwargs: object) -> AsyncGenerator[bytes]:
        yield b"buffered audio"
        streamdetails.stream_error = True

    audio.get_queue_item_stream = _failed_stream  # type: ignore[method-assign]
    stream = audio.get_queue_flow_stream(
        cast(
            "Any",
            SimpleNamespace(
                queue_id="queue-1",
                display_name="Queue",
                flow_mode=False,
                overlay_enabled=False,
                overlay_source=None,
            ),
        ),
        cast("Any", queue_item),
        codec_audio_format(ContentType.PCM_F32LE, 48000, 32),
        session_id="session-1",
    )

    chunks = [chunk async for chunk in stream]

    assert chunks == [b"buffered audio"]
    # the flow ran to natural completion (next item lookup raised QueueEmpty)
    mass.player_queues.queue_buffer_completed.assert_called_once()
    # the play log entry is kept, honest about the partial amount actually sent
    assert len(queue_data.flow_mode_stream_log) == 1
    entry = queue_data.flow_mode_stream_log[0]
    assert entry.queue_item_id == "item-1"
    assert entry.seconds_streamed is not None
    assert entry.seconds_streamed > 0
    # what an item streamed before its error is not taken as its length
    assert streamdetails.duration == 3600


@pytest.mark.asyncio
async def test_flow_zero_audio_skip_restores_seek_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A zero-audio item keeps its original seek position when its crossfade is skipped."""
    mass = MagicMock()
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 8000, 16)
    first_streamdetails = SimpleNamespace(
        audio_format=pcm_format,
        fade_in=False,
        stream_error=False,
        tail_overlap=None,
        uri="test://first",
        seek_position=0,
        seconds_streamed=0,
        duration=120,
        buffer=_bare_buffer(eof=True, cancelled=False, has_error=False, max_size_seconds=300),
        is_realtime=False,
    )
    first_item = SimpleNamespace(
        queue_id="queue-1",
        queue_item_id="item-1",
        name="first",
        media_type=MediaType.TRACK,
        media_item=None,
        streamdetails=first_streamdetails,
        extra_attributes={},
    )
    raw_seek_position = 12
    skipped_ready = asyncio.Event()
    skipped_ready.set()
    skipped_streamdetails = SimpleNamespace(
        audio_format=pcm_format,
        buffer=_bare_buffer(
            has_error=False,
            is_valid=lambda *_args: True,
            duration_available=16,
            eof=False,
            ready=skipped_ready,
        ),
        fade_in=False,
        stream_error=False,
        tail_overlap=None,
        uri="test://skipped",
        seek_position=raw_seek_position,
        seconds_streamed=0,
        duration=120,
        is_realtime=False,
    )
    skipped_item = SimpleNamespace(
        queue_id="queue-1",
        queue_item_id="item-2",
        name="skipped",
        media_type=MediaType.TRACK,
        media_item=None,
        streamdetails=skipped_streamdetails,
        extra_attributes={"playback_speed": 2.0},
    )
    queue = SimpleNamespace(
        queue_id="queue-1",
        display_name="Queue",
        flow_mode=False,
        overlay_enabled=False,
        overlay_source=None,
    )
    queue_data = SimpleNamespace(session_id="session-1", flow_mode_stream_log=[])
    mass.player_queues.queue_data.return_value = queue_data
    mass.player_queues.load_next_queue_item = AsyncMock(side_effect=[skipped_item, QueueEmpty])
    mass.player_queues.get.return_value = queue
    mass.player_queues.get_next_item.return_value = skipped_item
    mass.streams.get_crossfade_mode.return_value = CrossfadeMode.STANDARD_CROSSFADE
    mass.streams.get_source_crossfade_mode.return_value = CrossfadeMode.DISABLED
    mass.config.get_raw_core_config_value.return_value = 8
    mass.streams.audio_processing.update_item_context = MagicMock()
    mass.player_queues.queue_buffer_completed = MagicMock()
    protocol = MagicMock()
    protocol.config.get_value.return_value = "fixed_48000"
    protocol.get_supported_sample_rates.return_value = []
    mass.players.get_output_protocol.return_value = protocol
    audio = StreamsAudio(cast("Any", mass))
    audio.setup()
    build = AsyncMock(
        return_value=SimpleNamespace(
            timing_info=CrossfadeTimingInfo(fadein_trimmed_duration=2, crossfade_duration=8)
        )
    )
    monkeypatch.setattr(audio.smart_fades_mixer, "build", build)
    eager_seek_positions: list[float] = []

    async def _item_stream(
        queue_item: SimpleNamespace,
        *_args: object,
        **_kwargs: object,
    ) -> AsyncGenerator[bytes]:
        if queue_item is first_item:
            # warmup worth of audio, then a full crossfade tail (audible PCM: the
            # holdback reads zero-filled bytes as trailing silence)
            yield b"\x10\x20" * (pcm_format.pcm_sample_size * 4)
            yield b"\x10\x20" * (pcm_format.pcm_sample_size * 4)
        else:
            eager_seek_positions.append(queue_item.streamdetails.seek_position)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue),
        cast("Any", first_item),
        pcm_format,
        session_id="session-1",
    )

    async for _ in stream:
        pass

    build.assert_awaited_once()
    # the prefetcher's early open sees the raw position; the reopen after the failed
    # handover sees the eager (crossfade-adjusted) one
    assert len(eager_seek_positions) == 2
    assert eager_seek_positions[-1] == 32
    # ... and the zero-audio skip restores the raw position afterwards
    assert skipped_streamdetails.seek_position == raw_seek_position


@pytest.mark.parametrize(
    ("source_cancelled", "detached", "session_ended"),
    [(False, False, False), (True, False, False), (True, True, False), (True, True, True)],
    ids=["clean_source", "aborted_source", "source_detached", "source_released_by_a_stop"],
)
@pytest.mark.asyncio
async def test_flow_ends_unfinished_when_its_source_is_released(
    monkeypatch: pytest.MonkeyPatch, source_cancelled: bool, detached: bool, session_ended: bool
) -> None:
    """A released buffer ends in a clean EOF that must not book the item as finished."""
    mass = MagicMock()
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 8000, 16)
    streamdetails = SimpleNamespace(
        audio_format=pcm_format,
        buffer=_bare_buffer(cancelled=source_cancelled and not detached),
        fade_in=False,
        stream_error=False,
        tail_overlap=None,
        uri="test://track",
        seek_position=0,
        seconds_streamed=0,
        duration=4,
        is_realtime=False,
    )
    queue_track = SimpleNamespace(
        queue_id="queue-1",
        queue_item_id="item-1",
        name="track",
        media_type=MediaType.TRACK,
        media_item=None,
        streamdetails=streamdetails,
        duration=4,
        extra_attributes={},
    )
    queue = SimpleNamespace(
        queue_id="queue-1",
        display_name="Queue",
        flow_mode=False,
        overlay_enabled=False,
        overlay_source=None,
    )
    queue_data = SimpleNamespace(session_id="session-1", flow_mode_stream_log=[])
    mass.player_queues.queue_data.return_value = queue_data
    mass.player_queues.load_next_queue_item = AsyncMock(side_effect=QueueEmpty)
    mass.player_queues.get.return_value = queue
    mass.streams.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
    mass.config.get_raw_core_config_value.return_value = 8
    mass.streams.audio_processing.update_item_context = MagicMock()
    mass.player_queues.queue_buffer_completed = MagicMock()
    protocol = MagicMock()
    protocol.config.get_value.return_value = "fixed_48000"
    protocol.get_supported_sample_rates.return_value = []
    mass.players.get_output_protocol.return_value = protocol
    audio = StreamsAudio(cast("Any", mass))
    audio.setup()

    async def _item_stream(*_args: object, **_kwargs: object) -> AsyncGenerator[bytes]:
        # a cancelled buffer stops yielding without an error, exactly like a real EOF
        for _ in range(3):
            yield bytes(pcm_format.pcm_sample_size)
        if session_ended:
            queue_data.session_id = None
        if detached:
            # a stop detaches the buffer from the streamdetails before it releases it
            source_buffer = streamdetails.buffer
            streamdetails.buffer = None
            source_buffer.cancelled = True

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", queue_track), pcm_format, session_id="session-1"
    )

    chunks = [chunk async for chunk in stream]

    assert len(chunks) == 3
    entry = queue_data.flow_mode_stream_log[0]
    if session_ended:
        # the stopped item did not play out: no finished entry, so no end of queue
        assert entry.seconds_streamed is None
        mass.player_queues.queue_buffer_completed.assert_not_called()
    else:
        # the honest streamed amount is always recorded, only the duration is protected
        assert streamdetails.seconds_streamed == 3
        assert entry.seconds_streamed == 3
        mass.player_queues.queue_buffer_completed.assert_called_once()
    # a clean source delivered the 4 s item within tolerance, so its 3 s is the length;
    # a released one stopped short and the item keeps its declared length
    expected_duration = 4 if source_cancelled else 3
    assert streamdetails.duration == expected_duration
    assert queue_track.duration == expected_duration
    assert entry.duration == (None if source_cancelled else 3)


def _flow_track(
    pcm_format: AudioFormat,
    item_id: str,
    *,
    duration: int = 300,
    still_delivering: bool = False,
    aborted: bool = False,
) -> SimpleNamespace:
    """
    Return a queue item a flow stream plays.

    :param pcm_format: PCM format the flow stream is rendered in.
    :param item_id: Id the item streams under.
    :param duration: The item's declared length.
    :param still_delivering: Whether the source is still delivering instead of having ended.
    :param aborted: Whether a stop released the source mid-item instead.
    """
    item = SimpleNamespace(
        queue_id="queue-1",
        queue_item_id=item_id,
        name=item_id,
        media_type=MediaType.TRACK,
        media_item=None,
        origin=None,
        streamdetails=SimpleNamespace(
            audio_format=pcm_format,
            # the source has delivered all it ever will, so its tail may be held back
            buffer=_bare_buffer(cancelled=False, eof=True, has_error=False),
            fade_in=False,
            stream_error=False,
            tail_overlap=None,
            uri=f"test://{item_id}",
            seek_position=0,
            seconds_streamed=0,
            duration=duration,
            is_realtime=False,
        ),
        duration=duration,
        extra_attributes={},
    )
    if still_delivering:
        ready = asyncio.Event()
        ready.set()
        item.streamdetails.buffer = _bare_buffer(
            cancelled=False,
            has_error=False,
            is_valid=lambda *_args: True,
            duration_available=duration,
            eof=False,
            ready=ready,
        )
    elif aborted:
        # a stop released the buffer: it ends cleanly after what it delivered, and no
        # new fade may be planned against it
        ready = asyncio.Event()
        ready.set()
        item.streamdetails.buffer = _bare_buffer(
            cancelled=True,
            eof=True,
            has_error=False,
            is_valid=lambda *_args: False,
            duration_available=duration,
            ready=ready,
        )
    return item


def _flow_context(
    *,
    announced_item: SimpleNamespace,
    load_next: list[Any] | Exception | type[Exception],
) -> tuple[StreamsAudio, MagicMock, Any, Any]:
    """
    Return a crossfading flow stream and the play log it writes to.

    :param announced_item: The item the queue announces after the one that plays.
    :param load_next: What loading the next queue item returns, in order, or the error
        that ends the queue.
    """
    mass = MagicMock()
    queue = SimpleNamespace(
        queue_id="queue-1",
        display_name="Queue",
        flow_mode=False,
        overlay_enabled=False,
        overlay_source=None,
    )
    queue_data = SimpleNamespace(session_id="session-1", flow_mode_stream_log=[])
    mass.player_queues.queue_data.return_value = queue_data
    mass.player_queues.load_next_queue_item = AsyncMock(side_effect=load_next)
    mass.player_queues.get.return_value = queue
    mass.player_queues.get_next_item.return_value = announced_item
    mass.streams.get_crossfade_mode.return_value = CrossfadeMode.STANDARD_CROSSFADE
    mass.config.get_raw_core_config_value.return_value = 8
    protocol = MagicMock()
    protocol.config.get_value.return_value = "fixed_48000"
    protocol.get_supported_sample_rates.return_value = []
    mass.players.get_output_protocol.return_value = protocol
    audio = StreamsAudio(cast("Any", mass))
    audio.setup()
    return audio, mass, queue, queue_data


def _flow_smart_fade(
    monkeypatch: pytest.MonkeyPatch,
    audio: StreamsAudio,
    *,
    fadein_trimmed: float = 0.0,
    crossfade: float = 8.0,
    pre_crossfade: float = 0.0,
) -> AsyncMock:
    """
    Stub the smart fade the flow's boundary plans, trimmed and overlapping as asked.

    :param fadein_trimmed: Head of the incoming item the plan trims away.
    :param crossfade: Overlap the plan blends.
    :param pre_crossfade: Outgoing audio the blend plays before the overlap.
    """
    build = AsyncMock(
        return_value=SimpleNamespace(
            timing_info=CrossfadeTimingInfo(
                fadein_trimmed_duration=fadein_trimmed,
                crossfade_duration=crossfade,
                pre_crossfade_duration=pre_crossfade,
            )
        )
    )
    monkeypatch.setattr(audio.smart_fades_mixer, "build", build)
    return build


def _flow_mixer(
    monkeypatch: pytest.MonkeyPatch,
    audio: StreamsAudio,
    *,
    plays_the_incoming_audio: bool = True,
) -> list[int]:
    """
    Stub the boundary mix with a lossless stand-in, so the emitted total stays checkable.

    :param plays_the_incoming_audio: Whether the blend passes the incoming audio on; a mix
        that swallows it stands in for a head the plan trimmed away.
    :return: Length of the incoming audio each blend consumed, per mix call.
    """
    consumed: list[int] = []

    async def _mix(
        _smart_fade: object,
        *,
        fade_in_part: bytes | AsyncGenerator[bytes],
        fade_out_part: bytes,
        **_kwargs: object,
    ) -> AsyncGenerator[bytes]:
        # the outgoing side first, like a blend that starts before the incoming audio lands
        yield fade_out_part
        incoming = (
            [fade_in_part]
            if isinstance(fade_in_part, bytes)
            else [chunk async for chunk in fade_in_part]
        )
        consumed.append(sum(len(chunk) for chunk in incoming))
        if plays_the_incoming_audio:
            for chunk in incoming:
                yield chunk

    monkeypatch.setattr(audio.smart_fades_mixer, "mix", _mix)
    return consumed


def _flow_source(
    monkeypatch: pytest.MonkeyPatch,
    audio: StreamsAudio,
    pcm_format: AudioFormat,
    delivered_seconds: int | dict[str, int],
) -> None:
    """
    Serve the flow's item streams with audible PCM.

    :param delivered_seconds: Audio each item's source delivers, or one length per item id.
    """

    async def _item_stream(
        queue_item: Any, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        seconds = (
            delivered_seconds[queue_item.queue_item_id]
            if isinstance(delivered_seconds, dict)
            else delivered_seconds
        )
        # audible PCM: the holdback reads zero-filled bytes as trailing silence
        for _ in range(seconds):
            yield b"\x10\x20" * (pcm_format.pcm_sample_size // 2)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)


@pytest.mark.asyncio
async def test_flow_crossfade_keeps_the_length_of_an_item_whose_source_ends_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crossfaded item whose source ends mid-track keeps its own length in the play log."""
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 8000, 16)
    declared_duration = 300
    delivered_seconds = 40
    first_item = _flow_track(pcm_format, "item-1", duration=declared_duration)
    second_item = _flow_track(
        pcm_format, "item-2", duration=declared_duration, still_delivering=True
    )
    audio, mass, queue, queue_data = _flow_context(
        announced_item=second_item, load_next=[second_item, QueueEmpty]
    )
    build = _flow_smart_fade(monkeypatch, audio)
    mix_calls = _flow_mixer(monkeypatch, audio)
    _flow_source(monkeypatch, audio, pcm_format, delivered_seconds)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), pcm_format, session_id="session-1"
    )

    async for _ in stream:
        pass

    # the item really was blended into the next one, so this is the overlap path
    build.assert_awaited_once()
    assert len(mix_calls) == 1
    faded = {
        (call.kwargs["queue_item_id"], call.kwargs["queue_processing"].crossfade_mode)
        for call in mass.streams.audio_processing.update_item_context.call_args_list
    }
    assert faded >= {
        ("item-1", CrossfadeMode.STANDARD_CROSSFADE),
        ("item-2", CrossfadeMode.STANDARD_CROSSFADE),
    }
    # 40 s of a 300 s item is a source that stopped, not the item's end
    assert first_item.streamdetails.duration == first_item.duration == declared_duration
    entry = queue_data.flow_mode_stream_log[0]
    assert entry.queue_item_id == "item-1"
    assert entry.seconds_streamed == delivered_seconds
    assert entry.duration is None


@pytest.mark.asyncio
async def test_flow_end_does_not_hand_the_held_tail_a_duration_for_a_short_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tail held at the flow end is played out, but does not invent a length for it."""
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 8000, 16)
    declared_duration = 300
    delivered_seconds = 40
    first_item = _flow_track(pcm_format, "item-1", duration=declared_duration)
    # the queue still announces an item after this one, so its tail is held back for a fade
    queued_item = _flow_track(
        pcm_format, "item-2", duration=declared_duration, still_delivering=True
    )
    # the announced item turns out unplayable while loading, so the queue ends here, with a
    # tail of the last played item still in hand
    audio, mass, queue, queue_data = _flow_context(announced_item=queued_item, load_next=QueueEmpty)
    build = _flow_smart_fade(monkeypatch, audio)
    _flow_source(monkeypatch, audio, pcm_format, delivered_seconds)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), pcm_format, session_id="session-1"
    )

    total_bytes = 0
    async for chunk in stream:
        total_bytes += len(chunk)

    # no second item ever played, so nothing was blended
    build.assert_not_awaited()
    # the tail was held back (only 32 s of the 40 s source went out during the item) and
    # played out at the flow end instead of being dropped with the stream
    assert total_bytes == delivered_seconds * pcm_format.pcm_sample_size
    assert mass.player_queues.queue_buffer_completed.call_args.args == ("queue-1", True)
    entry = queue_data.flow_mode_stream_log[0]
    assert entry.queue_item_id == "item-1"
    assert entry.seconds_streamed == delivered_seconds
    # the source stopped mid-track, so the tail is not the item's length and may not
    # become its duration now that it has played out
    assert entry.duration is None
    assert first_item.streamdetails.duration == first_item.duration == declared_duration


@pytest.mark.asyncio
async def test_flow_keeps_the_declared_length_of_a_resumed_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resumed item's length is not rebuilt from a seek that the source did not take."""
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 8000, 16)
    declared_duration = 4
    first_item = _flow_track(pcm_format, "item-1", duration=declared_duration)
    # the source did not take the seek, so it serves the whole item from its start
    first_item.streamdetails.seek_position = 100
    queued_item = _flow_track(
        pcm_format, "item-2", duration=declared_duration, still_delivering=True
    )
    audio, _mass, queue, queue_data = _flow_context(
        announced_item=queued_item, load_next=QueueEmpty
    )
    _flow_smart_fade(monkeypatch, audio)
    _flow_source(monkeypatch, audio, pcm_format, declared_duration)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), pcm_format, session_id="session-1"
    )

    async for _ in stream:
        pass

    entry = queue_data.flow_mode_stream_log[0]
    assert entry.seek_position == 100
    assert entry.duration is None
    assert first_item.streamdetails.duration == first_item.duration == declared_duration


@pytest.mark.asyncio
async def test_flow_measures_an_item_that_is_longer_than_declared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item that was not resumed and plays on past a too short declared length is measured."""
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 8000, 16)
    delivered_seconds = 6
    first_item = _flow_track(pcm_format, "item-1", duration=1)
    queued_item = _flow_track(pcm_format, "item-2", duration=1, still_delivering=True)
    audio, _mass, queue, queue_data = _flow_context(
        announced_item=queued_item, load_next=QueueEmpty
    )
    _flow_smart_fade(monkeypatch, audio)
    _flow_source(monkeypatch, audio, pcm_format, delivered_seconds)
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), pcm_format, session_id="session-1"
    )

    async for _ in stream:
        pass

    assert queue_data.flow_mode_stream_log[0].duration == delivered_seconds
    assert first_item.streamdetails.duration == first_item.duration == delivered_seconds


@pytest.mark.asyncio
async def test_flow_end_hands_the_held_tail_to_the_item_it_belongs_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tail held for a fade is credited to its own item, not to a later one without audio."""
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 8000, 16)
    delivered_seconds = 40
    first_item = _flow_track(pcm_format, "item-1", duration=300)
    silent_item = _flow_track(pcm_format, "item-2", duration=300, still_delivering=True)
    queued_item = _flow_track(pcm_format, "item-3", duration=300, still_delivering=True)
    audio, _mass, queue, _queue_data = _flow_context(
        announced_item=queued_item, load_next=[silent_item, QueueEmpty]
    )
    _flow_smart_fade(monkeypatch, audio)
    _flow_source(monkeypatch, audio, pcm_format, {"item-1": delivered_seconds, "item-2": 0})
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), pcm_format, session_id="session-1"
    )

    async for _ in stream:
        pass

    assert first_item.streamdetails.seconds_streamed == delivered_seconds
    assert silent_item.streamdetails.seconds_streamed == 0


@pytest.mark.asyncio
async def test_flow_end_does_not_give_an_aborted_last_item_the_previous_items_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An aborted last item does not inherit the previous item's measured length."""
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 8000, 16)
    declared_duration = 300
    delivered_seconds = 40
    measured_item = _flow_track(pcm_format, "item-1", duration=declared_duration)
    # a stop released this item's source after 40 s, so it ends short of its own length
    aborted_item = _flow_track(pcm_format, "item-2", duration=declared_duration, aborted=True)
    # the queue still announces an item after it, so its tail is held back for a fade, but
    # loading that item ends the queue, leaving the held tail to the flow's end
    queued_item = _flow_track(
        pcm_format, "item-3", duration=declared_duration, still_delivering=True
    )
    audio, mass, queue, queue_data = _flow_context(
        announced_item=queued_item, load_next=[aborted_item, QueueEmpty]
    )
    build = _flow_smart_fade(monkeypatch, audio)
    _flow_source(
        monkeypatch,
        audio,
        pcm_format,
        {
            "item-1": declared_duration,
            "item-2": delivered_seconds,
            "item-3": delivered_seconds,
        },
    )
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", measured_item), pcm_format, session_id="session-1"
    )

    total_bytes = 0
    async for chunk in stream:
        total_bytes += len(chunk)

    # the aborted item's buffer refuses a fade, so neither the boundary into it nor the
    # one after it blended anything
    build.assert_not_awaited()
    entries = queue_data.flow_mode_stream_log
    assert [entry.queue_item_id for entry in entries] == ["item-1", "item-2"]
    # item-1 played out and was measured, so its entry carries its length
    assert entries[0].duration == declared_duration
    # the aborted item did not: the flow end plays its held tail out, but the length
    # measured for item-1 must not stand in for item-2's
    assert entries[1].duration is None
    assert aborted_item.streamdetails.duration == aborted_item.duration == declared_duration
    assert measured_item.streamdetails.duration == declared_duration
    # the aborted item's held tail was played out at the flow's end, not dropped: every
    # second either source delivered reached the player
    assert total_bytes == (declared_duration + delivered_seconds) * pcm_format.pcm_sample_size
    # the flow's end folded that tail into the aborted item's streamed time
    assert aborted_item.streamdetails.seconds_streamed == delivered_seconds
    assert mass.player_queues.queue_buffer_completed.call_args.args == ("queue-1", True)


@pytest.mark.asyncio
async def test_flow_keeps_the_declared_length_of_a_trimmed_but_fully_delivered_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track whose head the mixer trims keeps its own length, and the trim stays out of it."""
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 8000, 16)
    declared_duration = 180
    # the plan trims 5 s of the incoming head and blends 3 s: more than the guard's tolerance
    fadein_trimmed = 5
    crossfade = 3
    pre_crossfade = 5
    first_item = _flow_track(pcm_format, "item-1", duration=declared_duration)
    trimmed_item = _flow_track(
        pcm_format, "item-2", duration=declared_duration, still_delivering=True
    )
    audio, mass, queue, queue_data = _flow_context(
        announced_item=trimmed_item, load_next=[trimmed_item, QueueEmpty]
    )
    build = _flow_smart_fade(
        monkeypatch,
        audio,
        fadein_trimmed=fadein_trimmed,
        crossfade=crossfade,
        pre_crossfade=pre_crossfade,
    )
    mix_calls = _flow_mixer(monkeypatch, audio, plays_the_incoming_audio=False)
    # the item before the trim reaches its end a little short, as a full playthrough does,
    # and the trimmed item delivers its whole source despite the trimmed head
    _flow_source(
        monkeypatch,
        audio,
        pcm_format,
        {"item-1": declared_duration - 1, "item-2": declared_duration},
    )
    stream = audio.get_queue_flow_stream(
        cast("Any", queue), cast("Any", first_item), pcm_format, session_id="session-1"
    )

    async for _ in stream:
        pass

    # the boundary really happened, and the mixer took the trimmed head plus the blend
    # window out of the incoming item
    build.assert_awaited_once()
    assert mix_calls == [pcm_format.pcm_sample_size * (fadein_trimmed + crossfade)]
    entries = queue_data.flow_mode_stream_log
    assert [entry.queue_item_id for entry in entries] == ["item-1", "item-2"]
    # a delivery that ends a little short is still the item's end: the tolerance takes it,
    # so its measured length stands
    assert entries[0].duration == declared_duration - 1
    assert first_item.streamdetails.duration == declared_duration - 1
    # the trimmed head is gone from what listeners hear; the item's media-time still starts
    # where the trim put it, so the delivery reaches the item's own length
    trimmed_entry = entries[1]
    assert trimmed_entry.seek_position == fadein_trimmed + crossfade
    assert trimmed_entry.seconds_streamed == declared_duration - (fadein_trimmed + crossfade)
    assert trimmed_entry.duration == declared_duration
    assert trimmed_item.streamdetails.duration == trimmed_item.duration == declared_duration
    # the queue itself played out: the trim changed what was heard, not the arithmetic
    assert mass.player_queues.queue_buffer_completed.call_args.args == ("queue-1", True)


@pytest.mark.parametrize(
    ("released_by_stop", "declared_duration", "expected_duration", "seek_position", "delivered"),
    [
        (False, 4, 3, 0, 3),
        (True, 4, 4, 0, 3),
        (False, 10, 10, 0, 3),
        (False, 102, 103, 100, 3),
        (False, 4, 4, 100, 3),
        (False, 1, 5, 0, 5),
        (False, 1, 1, 100, 5),
    ],
    ids=[
        "clean_source",
        "source_released_by_a_stop",
        "clean_end_far_short_of_the_item",
        "resumed_item_played_to_its_end",
        "resumed_item_whose_seek_was_not_taken",
        "item_longer_than_declared_is_measured",
        "resumed_item_longer_than_declared_keeps_it",
    ],
)
@pytest.mark.asyncio
async def test_item_stream_does_not_write_back_a_duration_for_a_released_source(
    monkeypatch: pytest.MonkeyPatch,
    released_by_stop: bool,
    declared_duration: int,
    expected_duration: int,
    seek_position: int,
    delivered: int,
) -> None:
    """A single item whose buffer a stop released keeps its length, as in the flow."""
    mass = MagicMock()
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 8000, 16)
    streamdetails = SimpleNamespace(
        audio_format=pcm_format,
        buffer=SimpleNamespace(cancelled=False, eof=False),
        fade_in=False,
        stream_error=False,
        tail_overlap=None,
        uri="test://track",
        seek_position=seek_position,
        seconds_streamed=0,
        duration=declared_duration,
        is_realtime=False,
    )
    queue_item = SimpleNamespace(
        queue_id="queue-1",
        queue_item_id="item-1",
        name="track",
        media_type=MediaType.TRACK,
        media_item=None,
        streamdetails=streamdetails,
        duration=declared_duration,
        extra_attributes={},
    )
    mass.player_queues.get.return_value = SimpleNamespace(
        queue_id="queue-1", display_name="Queue", index_in_buffer=0
    )
    audio = StreamsAudio(cast("Any", mass))
    audio.setup()

    async def _item_stream(*_args: object, **_kwargs: object) -> AsyncGenerator[bytes]:
        for _ in range(delivered):
            yield bytes(pcm_format.pcm_sample_size)
        if released_by_stop:
            # a stop detaches the buffer from the details before it releases it
            source_buffer = streamdetails.buffer
            streamdetails.buffer = None
            source_buffer.cancelled = True

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    stream = audio.get_queue_item_stream_with_smartfade(
        MagicMock(),
        cast("Any", queue_item),
        pcm_format,
        crossfade_mode=CrossfadeMode.DISABLED,
    )

    chunks = [chunk async for chunk in stream]

    assert len(chunks) == delivered
    assert streamdetails.seconds_streamed == delivered
    # a source that delivered the item within tolerance measures its length, one that
    # stopped short of it, released or not, leaves the declared length
    assert streamdetails.duration == expected_duration
    assert queue_item.duration == expected_duration


@pytest.mark.asyncio
async def test_item_stream_keeps_its_duration_when_a_repeat_loads_the_item_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass started by a seek writes back the full length after its repeat was loaded."""
    mass = MagicMock()
    pcm_format = codec_audio_format(ContentType.PCM_S16LE, 8000, 16)

    def _details(seek_position: int) -> SimpleNamespace:
        return SimpleNamespace(
            audio_format=pcm_format,
            buffer=SimpleNamespace(cancelled=False, eof=False),
            fade_in=False,
            stream_error=False,
            tail_overlap=None,
            uri="test://track",
            seek_position=seek_position,
            seconds_streamed=0,
            # a second more than the audio holds
            duration=435,
            is_realtime=False,
        )

    queue_item = SimpleNamespace(
        queue_id="queue-1",
        queue_item_id="item-1",
        name="track",
        media_type=MediaType.TRACK,
        media_item=None,
        streamdetails=_details(431),
        duration=435,
        extra_attributes={},
    )
    mass.player_queues.get.return_value = SimpleNamespace(
        queue_id="queue-1", display_name="Queue", index_in_buffer=0
    )
    audio = StreamsAudio(cast("Any", mass))
    audio.setup()

    async def _item_stream(*_args: object, **_kwargs: object) -> AsyncGenerator[bytes]:
        for _ in range(3):
            yield bytes(pcm_format.pcm_sample_size)
        # the repeat of the item is loaded from its start while this pass still streams
        queue_item.streamdetails = _details(0)

    monkeypatch.setattr(audio, "get_queue_item_stream", _item_stream)
    stream = audio.get_queue_item_stream_with_smartfade(
        MagicMock(),
        cast("Any", queue_item),
        pcm_format,
        crossfade_mode=CrossfadeMode.DISABLED,
    )

    assert len([chunk async for chunk in stream]) == 3
    # measured from where this pass started: 431 s plus the 3 s it streamed
    assert queue_item.duration == 434


def _manager_context(
    *,
    alters_audio: bool = False,
) -> tuple[
    AudioProcessingManager,
    MagicMock,
    SimpleNamespace,
    StreamDetails,
    AudioOutputPlan,
    AudioOutputPlan,
]:
    """Return one prepared queue item and two output plan templates."""
    mass = MagicMock()
    use_queue_id_binding(mass.player_queues)
    streamdetails = hi_res_stream_details()
    queue_item = SimpleNamespace(queue_item_id="item-1", streamdetails=streamdetails)
    queue = SimpleNamespace(
        queue_id="queue-1",
        current_item=queue_item,
        next_item=None,
        current_index=0,
    )
    queue_data = SimpleNamespace(session_id="session-1", items=[queue_item], queue=queue)
    mass.player_queues.get.return_value = queue
    mass.player_queues.get_active_queue.return_value = queue
    mass.player_queues.get_item.return_value = queue_item
    mass.player_queues.queue_data_or_none.return_value = queue_data
    manager = AudioProcessingManager(mass)
    pcm_format = codec_audio_format(ContentType.PCM_S24LE, 96000, 24)
    manager.start_session("queue-1", "session-1")
    manager.update_item_context(
        "queue-1",
        "session-1",
        "item-1",
        AudioQueueProcessing(pcm_format=pcm_format),
        alters_audio=alters_audio,
    )
    lossless_plan = AudioOutputPlan(
        filter_params=[],
        output_details=AudioOutputDetails(
            dsp=AudioDSPDetails(state=DSPState.DISABLED),
            output_format=codec_audio_format(ContentType.FLAC, 96000, 24),
        ),
        input_format=pcm_format,
    )
    lossy_plan = AudioOutputPlan(
        filter_params=[],
        output_details=AudioOutputDetails(
            dsp=AudioDSPDetails(state=DSPState.DISABLED),
            output_format=codec_audio_format(ContentType.MP3, 48000, 16, bit_rate=128),
        ),
        input_format=pcm_format,
    )
    return manager, mass, queue_data, streamdetails, lossless_plan, lossy_plan


def _source_manager_context() -> tuple[
    AudioProcessingManager,
    MagicMock,
    Any,
    AudioOutputPlan,
]:
    """Return one active live source and a lossless output plan for it."""
    mass = MagicMock()
    use_queue_id_binding(mass.player_queues)
    streamdetails = StreamDetails(
        provider="source-provider",
        item_id="main",
        audio_format=codec_audio_format(ContentType.FLAC, 96000, 24, bit_rate=3200),
        media_type=MediaType.AUDIO_SOURCE,
    )
    source_session: Any = SimpleNamespace(
        playback_session_id="source-session",
        streamdetails=streamdetails,
        active_source_audio=None,
    )
    mass.players.audio_sources.get.side_effect = lambda player_id: (
        source_session if player_id == "source-player" else None
    )
    manager = AudioProcessingManager(mass)
    return manager, mass, source_session, _source_consumer_plan(96000)


def _source_consumer_plan(sample_rate: int) -> AudioOutputPlan:
    """Return a lossless output plan for a live source consumer at one sample rate."""
    return AudioOutputPlan(
        filter_params=[],
        output_details=AudioOutputDetails(
            dsp=AudioDSPDetails(state=DSPState.DISABLED),
            output_format=codec_audio_format(ContentType.FLAC, sample_rate, 24),
        ),
        input_format=codec_audio_format(ContentType.PCM_S24LE, sample_rate, 24),
    )


def _source_bit_perfect(source_session: Any) -> dict[str, bool | None]:
    """Return the published bit-perfect verdict of every live source consumer."""
    details = cast("ActiveSourceAudioDetails | None", source_session.active_source_audio)
    assert details is not None
    return {
        player_id: output.fidelity.bit_perfect
        for output in details.outputs
        for player_id in output.player_ids
    }


def _source_handled_soloist_item(
    output_format: AudioFormat,
) -> StreamDetails:
    """Prepare a Spotify-soloist-shaped item: a 24-bit tier delivered as 32-bit PCM."""
    manager, _mass, _queue_data, streamdetails, lossless_plan, _lossy_plan = _manager_context()
    streamdetails.audio_format = codec_audio_format(ContentType.FLAC, 44100, 24)
    streamdetails.decoded_audio_format = codec_audio_format(ContentType.PCM_S32LE, 44100, 32)
    pcm_format = codec_audio_format(ContentType.PCM_S32LE, 44100, 32)
    manager.update_item_runtime(
        "queue-1",
        "session-1",
        "item-1",
        input_format=pcm_format,
        pcm_format=pcm_format,
        normalization=AudioNormalizationDetails(mode=VolumeNormalizationMode.SOURCE),
        playback_speed=1.0,
    )
    manager.update_item_context(
        "queue-1",
        "session-1",
        "item-1",
        AudioQueueProcessing(pcm_format=pcm_format, crossfade_mode=CrossfadeMode.SOURCE),
    )
    lossless_plan.input_format = pcm_format
    lossless_plan.output_details.output_format = output_format
    manager.update_output(
        "player-1",
        lossless_plan,
        queue_id="queue-1",
        session_id="session-1",
        queue_item_id="item-1",
    )
    return streamdetails


def _flow_queue_item(item_id: str) -> Any:
    """Return a queue item a flow stream can play."""
    return SimpleNamespace(
        queue_item_id=item_id,
        name=item_id,
        media_type=MediaType.TRACK,
        duration=300,
        extra_attributes={},
        streamdetails=SimpleNamespace(
            fade_in=False,
            stream_error=False,
            tail_overlap=None,
            uri=f"test://{item_id}",
            seek_position=0,
            duration=300,
            buffer=None,
            seconds_streamed=None,
            is_realtime=False,
            audio_format=codec_audio_format(ContentType.PCM_F32LE, 48000, 32),
        ),
    )


def _consumer_flow_context() -> tuple[StreamsAudio, MagicMock, Any, list[str]]:
    """Return a flow stream setup whose item streams record the queue items they open."""
    mass = MagicMock()
    mass.player_queues.queue_data.return_value = SimpleNamespace(
        session_id="session-1", flow_mode_stream_log=[]
    )
    mass.streams.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
    mass.config.get_raw_core_config_value.return_value = 0
    mass.player_queues.get_active_queue.return_value = None
    audio = StreamsAudio(cast("Any", mass))
    streamed_item_ids: list[str] = []

    async def _item_stream(
        queue_item: Any, *_args: object, **_kwargs: object
    ) -> AsyncGenerator[bytes]:
        streamed_item_ids.append(queue_item.queue_item_id)
        yield b"\x00" * 16

    audio.get_queue_item_stream = _item_stream  # type: ignore[method-assign]
    queue = SimpleNamespace(
        queue_id="queue-1",
        display_name="Queue",
        flow_mode=False,
        overlay_enabled=False,
        overlay_source=None,
    )
    return audio, mass, queue, streamed_item_ids
