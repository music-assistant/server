"""Tests for the LoudnessAnalysisProvider._finalize return-value contract."""

from __future__ import annotations

import asyncio
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, VolumeNormalizationMode
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import (
    CONF_LOG_LEVEL,
    CONF_VALUE_DISABLED,
    CONF_VALUE_ENABLED,
    CONF_VOLUME_NORMALIZATION_RADIO,
    CONF_VOLUME_NORMALIZATION_TRACKS,
)
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_analysis import (
    PROVIDER_LOUDNESS_DOMAIN,
    AudioAnalysisController,
)
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.helpers.audio import parse_ebur128_metrics
from music_assistant.helpers.datetime import utc
from music_assistant.models.audio_analysis import AudioAnalysisData, AudioAnalysisError
from music_assistant.models.audio_analysis_provider import AnalysisSessionData
from music_assistant.providers.loudness_analysis.provider import (
    CONF_WRITE_REPLAYGAIN_TAGS,
    DECODE_FAILURE_RETRY_DELAY,
    MAX_DURATION_SECONDS,
    MIN_DURATION_SECONDS,
    LoudnessAnalysisProvider,
    LoudnessSessionData,
)

PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=8000, bit_depth=16, channels=1
)


def _make_provider() -> LoudnessAnalysisProvider:
    """Construct a LoudnessAnalysisProvider with mocked MA infrastructure."""
    mass = MagicMock()
    mass.streams.audio_analysis.get_audio_analysis_version = AsyncMock(return_value=None)
    mass.streams.audio_analysis.get_audio_analysis = AsyncMock(return_value=None)
    mass.streams.audio_analysis.set_audio_analysis = AsyncMock()
    manifest = MagicMock()
    manifest.domain = "loudness_analysis"
    config = MagicMock()
    config.instance_id = "loudness_analysis_test"
    config.get_value = MagicMock(return_value="GLOBAL")
    config.values = {}
    return LoudnessAnalysisProvider(mass, manifest, config, set())


def _make_session_data() -> tuple[LoudnessSessionData, MagicMock]:
    """Return (LoudnessSessionData with mocked ffmpeg, streamdetails mock)."""
    streamdetails = MagicMock()
    streamdetails.item_id = "track-1"
    streamdetails.provider = "test_provider"
    streamdetails.uri = "test://track-1"
    streamdetails.media_type = MediaType.TRACK

    ffmpeg = MagicMock()
    ffmpeg.wait = AsyncMock()
    ffmpeg.close = AsyncMock()
    ffmpeg.write = AsyncMock()
    ffmpeg.write_eof = AsyncMock()
    ffmpeg.closed = False
    ffmpeg.log_history = []

    session_data = LoudnessSessionData(ffmpeg=ffmpeg)
    return session_data, streamdetails


def test_offered_every_media_type_playback_analyses() -> None:
    """Loudness is measured for every media type the playback buffer hands to analysis."""
    assert LoudnessAnalysisProvider.media_types == frozenset(
        {MediaType.TRACK, MediaType.RADIO, MediaType.AUDIOBOOK, MediaType.PODCAST_EPISODE}
    )


@pytest.mark.asyncio
async def test_finalize_returns_analysis_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """_finalize must return AudioAnalysisData with the parsed metrics when analysis succeeds."""
    provider = _make_provider()
    session_id = "test-session-success"

    session_data, streamdetails = _make_session_data()
    session_data.chunks_received = MIN_DURATION_SECONDS + 1
    session_data.eof_sent = True  # already sent, _send_eof will be a no-op

    provider._data[session_id] = session_data
    provider._sessions[session_id] = AnalysisSessionData(
        streamdetails=streamdetails,
        audio_format=MagicMock(),
    )

    # Patch parse_ebur128_metrics to return a valid result above the threshold
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.parse_ebur128_metrics",
        lambda _log: (-14.5, 7.2, -1.2),
    )

    result = await provider._finalize(session_id)

    assert isinstance(result, AudioAnalysisData)
    assert result.loudness_integrated == -14.5


@pytest.mark.asyncio
async def test_finalize_sets_streamdetails_loudness_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_finalize must set the measurement on the streamdetails when no loudness is known yet."""
    provider = _make_provider()
    session_id = "test-session-unset-loudness"

    session_data, streamdetails = _make_session_data()
    session_data.chunks_received = MIN_DURATION_SECONDS + 1
    session_data.eof_sent = True
    streamdetails.loudness = None

    provider._data[session_id] = session_data
    provider._sessions[session_id] = AnalysisSessionData(
        streamdetails=streamdetails,
        audio_format=MagicMock(),
    )
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.parse_ebur128_metrics",
        lambda _log: (-14.5, 7.2, -1.2),
    )

    await provider._finalize(session_id)

    assert streamdetails.loudness == -14.5


@pytest.mark.asyncio
async def test_finalize_replaces_stale_analyzer_loudness(monkeypatch: pytest.MonkeyPatch) -> None:
    """_finalize must replace loudness hydrated from an old analyzer row with the new measurement."""
    provider = _make_provider()
    session_id = "test-session-stale-loudness"

    session_data, streamdetails = _make_session_data()
    session_data.chunks_received = MIN_DURATION_SECONDS + 1
    session_data.eof_sent = True
    streamdetails.loudness = -12.0

    provider._data[session_id] = session_data
    provider._sessions[session_id] = AnalysisSessionData(
        streamdetails=streamdetails,
        audio_format=MagicMock(),
    )
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.parse_ebur128_metrics",
        lambda _log: (-14.5, 7.2, -1.2),
    )

    await provider._finalize(session_id)

    assert streamdetails.loudness == -14.5


@pytest.mark.asyncio
async def test_finalize_raises_when_below_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    """_finalize must raise AudioAnalysisError when measured loudness is below the reliability floor."""
    provider = _make_provider()
    session_id = "test-session-quiet"

    session_data, streamdetails = _make_session_data()
    session_data.chunks_received = MIN_DURATION_SECONDS + 1
    session_data.eof_sent = True

    provider._data[session_id] = session_data
    provider._sessions[session_id] = AnalysisSessionData(
        streamdetails=streamdetails,
        audio_format=MagicMock(),
    )

    # ebur128 reports ~-70 LUFS on near-silent tracks, below the reliability floor.
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.parse_ebur128_metrics",
        lambda _log: (-70.0, 5.0, -1.0),
    )

    with pytest.raises(AudioAnalysisError, match="quiet"):
        await provider._finalize(session_id)


@pytest.mark.asyncio
async def test_finalize_raises_when_insufficient_duration() -> None:
    """_finalize must raise AudioAnalysisError when chunks_received is below the minimum."""
    provider = _make_provider()
    session_id = "test-session-short"

    session_data, streamdetails = _make_session_data()
    session_data.chunks_received = MIN_DURATION_SECONDS - 1
    session_data.eof_sent = True

    provider._data[session_id] = session_data
    provider._sessions[session_id] = AnalysisSessionData(
        streamdetails=streamdetails,
        audio_format=MagicMock(),
    )

    with pytest.raises(AudioAnalysisError, match="too short"):
        await provider._finalize(session_id)


@pytest.mark.asyncio
async def test_process_pcm_chunk_raises_once_the_decoder_stopped() -> None:
    """A chunk handed to a stopped decoder must fail the session rather than be dropped."""
    provider = _make_provider()
    session_data, _ = _make_session_data()
    ffmpeg = cast("MagicMock", session_data.ffmpeg)
    ffmpeg.closed = True
    provider._data["sess"] = session_data
    before = utc()

    with pytest.raises(AudioAnalysisError, match="decoding failed") as excinfo:
        await provider.process_pcm_chunk("sess", b"\x00" * 16)

    ffmpeg.write.assert_not_called()
    # a dead decoder is an infrastructure fault, so the failure must carry a retry window
    assert excinfo.value.retry_at is not None
    assert excinfo.value.retry_at >= before + DECODE_FAILURE_RETRY_DELAY


@pytest.mark.asyncio
async def test_process_pcm_chunk_raises_when_the_pipe_breaks_mid_write() -> None:
    """A decoder dying between the closed check and the write still fails retryably."""
    provider = _make_provider()
    session_data, _ = _make_session_data()
    ffmpeg = cast("MagicMock", session_data.ffmpeg)
    ffmpeg.write = AsyncMock(side_effect=BrokenPipeError)
    provider._data["sess"] = session_data
    before = utc()

    with pytest.raises(AudioAnalysisError, match="decoding failed") as excinfo:
        await provider.process_pcm_chunk("sess", b"\x00" * 16)

    assert excinfo.value.retry_at is not None
    assert excinfo.value.retry_at >= before + DECODE_FAILURE_RETRY_DELAY
    # only chunks the decoder actually received count towards the duration gates
    assert session_data.chunks_received == 0


@pytest.mark.asyncio
async def test_process_pcm_chunk_feeds_a_live_decoder() -> None:
    """While the decoder is alive the chunk is written and counted."""
    provider = _make_provider()
    session_data, _ = _make_session_data()
    provider._data["sess"] = session_data

    await provider.process_pcm_chunk("sess", b"\x00" * 16)

    cast("MagicMock", session_data.ffmpeg).write.assert_awaited_once()
    assert session_data.chunks_received == 1


@pytest.mark.asyncio
async def test_finalize_raises_when_no_metrics_were_produced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session that produced no loudness reading is reported rather than dropped."""
    provider = _make_provider()
    session_data, streamdetails = _make_session_data()
    session_data.chunks_received = MIN_DURATION_SECONDS + 1
    session_data.eof_sent = True
    provider._data["sess"] = session_data
    provider._sessions["sess"] = AnalysisSessionData(
        streamdetails=streamdetails,
        audio_format=MagicMock(),
    )

    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.parse_ebur128_metrics",
        lambda _log: (None, None, None),
    )

    before = utc()
    with pytest.raises(AudioAnalysisError, match="could not measure loudness") as excinfo:
        await provider._finalize("sess")

    assert excinfo.value.retry_at is not None
    assert excinfo.value.retry_at >= before + DECODE_FAILURE_RETRY_DELAY


@pytest.mark.asyncio
async def test_finalize_raises_when_the_decoder_failed() -> None:
    """A decoder that exited badly is reported rather than dropped."""
    provider = _make_provider()
    session_data, streamdetails = _make_session_data()
    session_data.chunks_received = MIN_DURATION_SECONDS + 1
    session_data.eof_sent = True
    cast("MagicMock", session_data.ffmpeg).wait = AsyncMock(side_effect=RuntimeError("ffmpeg died"))
    provider._data["sess"] = session_data
    provider._sessions["sess"] = AnalysisSessionData(
        streamdetails=streamdetails,
        audio_format=MagicMock(),
    )

    before = utc()
    with pytest.raises(AudioAnalysisError, match="decoding failed") as excinfo:
        await provider._finalize("sess")

    assert excinfo.value.retry_at is not None
    assert excinfo.value.retry_at >= before + DECODE_FAILURE_RETRY_DELAY


@pytest.mark.asyncio
async def test_abort_releases_the_sessions_decoder() -> None:
    """abort() must run this provider's cancel cleanup, closing and dropping the decoder."""
    provider = _make_provider()
    provider._record_failure = AsyncMock()  # type: ignore[method-assign]
    session_data, streamdetails = _make_session_data()
    provider._data["sess"] = session_data
    provider._sessions["sess"] = AnalysisSessionData(
        streamdetails=streamdetails,
        audio_format=MagicMock(),
    )

    await provider.abort("sess", "audio processing failed (boom)")

    assert "sess" not in provider._data
    cast("MagicMock", session_data.ffmpeg).close.assert_awaited()
    provider._record_failure.assert_awaited_once()


# ---------------------------------------------------------------------------
# post_analysis tests
# ---------------------------------------------------------------------------


def _make_loudness_provider(*, write_replaygain_tags: bool) -> LoudnessAnalysisProvider:
    """Construct a LoudnessAnalysisProvider with a config gated on write_replaygain_tags."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.domain = "loudness_analysis"
    config = MagicMock()
    config.instance_id = "loudness_analysis_test"
    config.values = {}
    config.get_value = MagicMock(
        side_effect=lambda key: {
            CONF_LOG_LEVEL: "GLOBAL",
            CONF_WRITE_REPLAYGAIN_TAGS: write_replaygain_tags,
        }.get(key, "GLOBAL")
    )
    return LoudnessAnalysisProvider(mass, manifest, config, supported_features=set())


@pytest.mark.asyncio
async def test_post_analysis_writes_tag_when_path_writable_and_config_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """post_analysis writes ReplayGain tag when path is filesystem-writable AND config is on."""
    provider = _make_loudness_provider(write_replaygain_tags=True)
    streamdetails = MagicMock()
    streamdetails.path = "/music/test.flac"
    streamdetails.decoded_audio_format = PCM_FORMAT
    analysis = AudioAnalysisData(loudness_integrated=-14.0)

    write_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.write_replaygain_track_gain",
        write_mock,
    )

    await provider.post_analysis(streamdetails, analysis)

    # ReplayGain 2.0: track_gain_db = -18 - loudness_lufs = -18 - (-14) = -4
    write_mock.assert_awaited_once_with("/music/test.flac", -4.0)


@pytest.mark.asyncio
async def test_post_analysis_skips_when_path_not_writable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """post_analysis is a no-op when streamdetails.path is None or non-string."""
    provider = _make_loudness_provider(write_replaygain_tags=True)
    streamdetails = MagicMock()
    streamdetails.path = None
    analysis = AudioAnalysisData(loudness_integrated=-14.0)

    write_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.write_replaygain_track_gain",
        write_mock,
    )

    await provider.post_analysis(streamdetails, analysis)

    write_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_analysis_skips_when_config_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """post_analysis is a no-op when write_replaygain_tags config is False."""
    provider = _make_loudness_provider(write_replaygain_tags=False)
    streamdetails = MagicMock()
    streamdetails.path = "/music/test.flac"
    analysis = AudioAnalysisData(loudness_integrated=-14.0)

    write_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.write_replaygain_track_gain",
        write_mock,
    )

    await provider.post_analysis(streamdetails, analysis)

    write_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_analysis_skips_when_loudness_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """post_analysis is a no-op when analysis.loudness_integrated is None."""
    provider = _make_loudness_provider(write_replaygain_tags=True)
    streamdetails = MagicMock()
    streamdetails.path = "/music/test.flac"
    analysis = AudioAnalysisData(loudness_integrated=None)

    write_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.write_replaygain_track_gain",
        write_mock,
    )

    await provider.post_analysis(streamdetails, analysis)

    write_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# true peak measurement tests
# ---------------------------------------------------------------------------

# verbatim ffmpeg output, do not hand-edit
_FFMPEG_SUMMARY_WITH_PEAK = [
    "[Parsed_ebur128_0 @ 0x8b8c05080] Summary:",
    "",
    "  Integrated loudness:",
    "    I:         -21.8 LUFS",
    "    Threshold: -31.8 LUFS",
    "",
    "  Loudness range:",
    "    LRA:         0.0 LU",
    "    Threshold: -41.8 LUFS",
    "    LRA low:   -21.8 LUFS",
    "    LRA high:  -21.8 LUFS",
    "",
    "  True peak:",
    "    Peak:      -18.1 dBFS",
]


def test_parse_metrics_extracts_true_peak_from_ffmpeg_summary() -> None:
    """All three metrics must be parsed from a real ebur128 summary."""
    integrated, lra, true_peak = parse_ebur128_metrics(_FFMPEG_SUMMARY_WITH_PEAK)

    assert integrated == -21.8
    assert lra == 0.0
    assert true_peak == -18.1


@pytest.mark.asyncio
async def test_start_analysis_requests_peak_measurement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ebur128 only reports true peak when explicitly asked, so the filter must request it."""
    provider = _make_provider()
    streamdetails = MagicMock()
    streamdetails.volume_normalization_mode = None

    fake_ffmpeg = MagicMock()
    fake_ffmpeg.start = AsyncMock()
    ffmpeg_cls = MagicMock(return_value=fake_ffmpeg)
    monkeypatch.setattr("music_assistant.providers.loudness_analysis.provider.FFMpeg", ffmpeg_cls)

    assert await provider._start_analysis("session-peak", streamdetails, MagicMock()) is True

    filter_params = ffmpeg_cls.call_args.kwargs["filter_params"]
    assert any("peak=true" in param for param in filter_params)


# ---------------------------------------------------------------------------
# start_analysis provider_loudness gate tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_analysis_declines_when_provider_loudness_exists() -> None:
    """_start_analysis must decline the session when a provider_loudness row exists."""
    provider = _make_provider()
    provider.mass.streams.audio_analysis.get_audio_analysis = AsyncMock(  # type: ignore[method-assign]
        return_value=AudioAnalysisData(loudness_integrated=-9.0)
    )
    _session_data, streamdetails = _make_session_data()
    streamdetails.volume_normalization_mode = VolumeNormalizationMode.FALLBACK_DYNAMIC

    result = await provider._start_analysis("session-gate-skip", streamdetails, MagicMock())

    assert result is False
    assert "session-gate-skip" not in provider._data
    provider.mass.streams.audio_analysis.get_audio_analysis.assert_awaited_once_with(
        streamdetails.item_id,
        streamdetails.provider,
        media_type=streamdetails.media_type,
        priority=(PROVIDER_LOUDNESS_DOMAIN,),
    )


@pytest.mark.asyncio
async def test_start_analysis_proceeds_when_no_provider_loudness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_start_analysis must accept the session when no provider_loudness row exists."""
    provider = _make_provider()
    _session_data, streamdetails = _make_session_data()
    streamdetails.volume_normalization_mode = VolumeNormalizationMode.FALLBACK_DYNAMIC

    fake_ffmpeg = MagicMock()
    fake_ffmpeg.start = AsyncMock()
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.FFMpeg",
        MagicMock(return_value=fake_ffmpeg),
    )

    result = await provider._start_analysis("session-gate-proceed", streamdetails, MagicMock())

    assert result is True
    assert "session-gate-proceed" in provider._data


# ---------------------------------------------------------------------------
# start_analysis volume normalization gate tests
# ---------------------------------------------------------------------------

QUEUE_ID = "queue-1"


def _wire_normalization(
    provider: LoudnessAnalysisProvider,
    preference: VolumeNormalizationMode,
    *,
    queue_enabled: bool = True,
    source_normalizes: bool = False,
) -> StreamsAudio:
    """Give the provider a StreamsAudio that resolves volume normalization with these settings."""
    mass = cast("MagicMock", provider.mass)
    mass.streams.get_config_value.side_effect = lambda key, **_kwargs: {
        CONF_VOLUME_NORMALIZATION_TRACKS: preference.value,
        CONF_VOLUME_NORMALIZATION_RADIO: preference.value,
    }[key]
    mass.config.get_effective_player_queue_config_value.return_value = (
        CONF_VALUE_ENABLED if queue_enabled else CONF_VALUE_DISABLED
    )
    mass.streams.source_normalizes_audio.return_value = source_normalizes
    audio = StreamsAudio(mass)
    mass.streams.audio = audio
    return audio


def _queue_stream_details(
    audio: StreamsAudio,
    media_type: MediaType = MediaType.TRACK,
    target_loudness: float | None = -14.0,
) -> StreamDetails:
    """Return stream details without a loudness value, resolved for a queue as playback does."""
    streamdetails = StreamDetails(
        provider="test_provider",
        item_id="item-1",
        audio_format=PCM_FORMAT,
        media_type=media_type,
    )
    streamdetails.queue_id = QUEUE_ID
    streamdetails.target_loudness = target_loudness
    streamdetails.volume_normalization_mode = audio._resolve_normalization_mode(
        streamdetails, QUEUE_ID
    )
    return streamdetails


def _patch_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Replace the provider's FFMpeg with a mock and return the mocked class."""
    fake_ffmpeg = MagicMock()
    fake_ffmpeg.start = AsyncMock()
    ffmpeg_cls = MagicMock(return_value=fake_ffmpeg)
    monkeypatch.setattr("music_assistant.providers.loudness_analysis.provider.FFMpeg", ffmpeg_cls)
    return ffmpeg_cls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "media_type", [MediaType.TRACK, MediaType.RADIO, MediaType.PODCAST_EPISODE]
)
async def test_measured_loudness_measures_an_item_without_a_value(
    monkeypatch: pytest.MonkeyPatch, media_type: MediaType
) -> None:
    """Measured loudness plays an item without a value unadjusted and measures it for next time."""
    provider = _make_provider()
    audio = _wire_normalization(provider, VolumeNormalizationMode.MEASUREMENT_ONLY)
    streamdetails = _queue_stream_details(audio, media_type)
    ffmpeg_cls = _patch_ffmpeg(monkeypatch)

    assert await provider._start_analysis("session-1", streamdetails, PCM_FORMAT) is True

    ffmpeg_cls.assert_called_once()
    # this play stays unadjusted
    assert streamdetails.volume_normalization_mode == VolumeNormalizationMode.DISABLED
    assert streamdetails.loudness is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preference", "queue_enabled", "source_normalizes"),
    [
        (VolumeNormalizationMode.MEASUREMENT_ONLY, False, False),
        (VolumeNormalizationMode.FALLBACK_DYNAMIC, False, False),
        (VolumeNormalizationMode.DISABLED, True, False),
        (VolumeNormalizationMode.MEASUREMENT_ONLY, True, True),
        (VolumeNormalizationMode.FALLBACK_DYNAMIC, True, True),
    ],
    ids=[
        "queue_off_measured",
        "queue_off_automatic",
        "method_disabled",
        "source_normalizes_measured",
        "source_normalizes_automatic",
    ],
)
async def test_a_stream_normalization_does_not_apply_to_is_not_measured(
    monkeypatch: pytest.MonkeyPatch,
    preference: VolumeNormalizationMode,
    queue_enabled: bool,
    source_normalizes: bool,
) -> None:
    """A stream is not measured when the queue, the method or its source rules normalization out."""
    provider = _make_provider()
    audio = _wire_normalization(
        provider, preference, queue_enabled=queue_enabled, source_normalizes=source_normalizes
    )
    streamdetails = _queue_stream_details(audio)
    ffmpeg_cls = _patch_ffmpeg(monkeypatch)

    assert await provider._start_analysis("session-1", streamdetails, PCM_FORMAT) is False

    ffmpeg_cls.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("media_type", "target_loudness"),
    [
        (MediaType.SOUND_EFFECT, -14.0),
        (MediaType.AUDIO_SOURCE, -14.0),
        (MediaType.TRACK, None),
    ],
)
async def test_what_is_never_normalized_is_not_measured_under_measured_loudness(
    monkeypatch: pytest.MonkeyPatch, media_type: MediaType, target_loudness: float | None
) -> None:
    """Sound effects, live sources and a stream without a target loudness are never measured."""
    provider = _make_provider()
    audio = _wire_normalization(provider, VolumeNormalizationMode.MEASUREMENT_ONLY)
    streamdetails = _queue_stream_details(audio, media_type, target_loudness)
    ffmpeg_cls = _patch_ffmpeg(monkeypatch)

    assert await provider._start_analysis("session-1", streamdetails, PCM_FORMAT) is False

    ffmpeg_cls.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preference",
    [
        VolumeNormalizationMode.FALLBACK_DYNAMIC,
        VolumeNormalizationMode.FIXED_GAIN,
        VolumeNormalizationMode.FALLBACK_FIXED_GAIN,
    ],
)
async def test_the_other_methods_measure_an_item_without_a_value(
    monkeypatch: pytest.MonkeyPatch, preference: VolumeNormalizationMode
) -> None:
    """Automatic, Fixed gain and Fallback fixed gain measure an item without a value."""
    provider = _make_provider()
    audio = _wire_normalization(provider, preference)
    streamdetails = _queue_stream_details(audio)
    _patch_ffmpeg(monkeypatch)

    assert await provider._start_analysis("session-1", streamdetails, PCM_FORMAT) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("loudness", [None, -12.0], ids=["without a value", "with a value"])
async def test_measured_loudness_measures_a_track_of_an_album_without_a_value(
    monkeypatch: pytest.MonkeyPatch, loudness: float | None
) -> None:
    """Measured loudness plays an album without a value unadjusted, and measures its tracks."""
    provider = _make_provider()
    audio = _wire_normalization(provider, VolumeNormalizationMode.MEASUREMENT_ONLY)
    streamdetails = _queue_stream_details(audio)
    streamdetails.loudness = loudness
    streamdetails.prefer_album_loudness = True
    streamdetails.volume_normalization_mode = audio._resolve_normalization_mode(
        streamdetails, QUEUE_ID
    )
    ffmpeg_cls = _patch_ffmpeg(monkeypatch)

    assert streamdetails.volume_normalization_mode == VolumeNormalizationMode.DISABLED
    assert await provider._start_analysis("session-1", streamdetails, PCM_FORMAT) is True

    ffmpeg_cls.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preference", "queue_enabled"),
    [
        (VolumeNormalizationMode.MEASUREMENT_ONLY, False),
        (VolumeNormalizationMode.DISABLED, True),
    ],
    ids=["queue_off", "method_disabled"],
)
async def test_a_track_of_an_album_normalization_does_not_apply_to_is_not_measured(
    monkeypatch: pytest.MonkeyPatch, preference: VolumeNormalizationMode, queue_enabled: bool
) -> None:
    """A track played as part of an album is not measured when the queue or method rules it out."""
    provider = _make_provider()
    audio = _wire_normalization(provider, preference, queue_enabled=queue_enabled)
    streamdetails = _queue_stream_details(audio)
    streamdetails.loudness = -12.0
    streamdetails.prefer_album_loudness = True
    ffmpeg_cls = _patch_ffmpeg(monkeypatch)

    assert await provider._start_analysis("session-1", streamdetails, PCM_FORMAT) is False

    ffmpeg_cls.assert_not_called()


@pytest.mark.asyncio
async def test_a_background_scan_is_measured_whatever_the_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stream details a background scan reads were never resolved for a queue."""
    provider = _make_provider()
    _wire_normalization(provider, VolumeNormalizationMode.DISABLED, queue_enabled=False)
    streamdetails = StreamDetails(
        provider="test_provider",
        item_id="item-1",
        audio_format=PCM_FORMAT,
        media_type=MediaType.TRACK,
    )
    _patch_ffmpeg(monkeypatch)

    assert await provider._start_analysis("session-1", streamdetails, PCM_FORMAT) is True


# ---------------------------------------------------------------------------
# storing at the cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_pcm_chunk_stores_the_measurement_at_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item longer than the cap is stored once the cap is reached, not at its end."""
    provider = _make_provider()
    provider.available = True
    session_data, streamdetails = _make_session_data()
    session_data.chunks_received = MAX_DURATION_SECONDS - 1
    provider._data["sess"] = session_data
    provider._sessions["sess"] = AnalysisSessionData(
        streamdetails=streamdetails, audio_format=MagicMock()
    )
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.parse_ebur128_metrics",
        lambda _log: (-14.5, 7.2, -1.2),
    )
    ffmpeg = cast("MagicMock", session_data.ffmpeg)

    await provider.process_pcm_chunk("sess", b"\x00" * 16)

    set_analysis = cast("AsyncMock", provider.mass.streams.audio_analysis.set_audio_analysis)
    set_analysis.assert_awaited_once()
    assert set_analysis.call_args.kwargs["analysis"].loudness_integrated == -14.5
    # the rest of the stream reaches no session any more
    await provider.process_pcm_chunk("sess", b"\x00" * 16)
    assert ffmpeg.write.await_count == 1
    await provider.finalize("sess")
    set_analysis.assert_awaited_once()


def _wire_playback_analysis(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[AudioAnalysisController, LoudnessAnalysisProvider, AsyncMock]:
    """Return a controller and a loudness provider that measure a playback buffer together."""
    provider = _make_provider()
    provider.available = True
    mass = cast("MagicMock", provider.mass)
    mass.create_task = MagicMock(side_effect=asyncio.ensure_future)
    mass.get_providers = MagicMock(return_value=[provider])
    mass.get_provider = MagicMock(return_value=provider)
    streams = MagicMock()
    streams.mass = mass
    controller = AudioAnalysisController(streams)
    controller._database_ready = True

    ffmpeg = MagicMock()
    for method in ("start", "write", "write_eof", "wait", "close"):
        setattr(ffmpeg, method, AsyncMock())
    ffmpeg.closed = False
    ffmpeg.log_history = []
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.FFMpeg",
        MagicMock(return_value=ffmpeg),
    )
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.parse_ebur128_metrics",
        lambda _log: (-19.0, 4.0, -3.0),
    )
    return controller, provider, mass.streams.audio_analysis.set_audio_analysis


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("media_type", "duration"),
    [
        (MediaType.PODCAST_EPISODE, 3600),
        (MediaType.AUDIOBOOK, 36000),
        (MediaType.RADIO, None),
    ],
)
async def test_measurement_is_stored_from_a_start_in_the_middle(
    monkeypatch: pytest.MonkeyPatch, media_type: MediaType, duration: int | None
) -> None:
    """Radio, episodes and audiobooks are stored after the cap from wherever playback starts."""
    controller, _provider, set_analysis = _wire_playback_analysis(monkeypatch)
    streamdetails = MagicMock()
    streamdetails.media_type = media_type
    streamdetails.uri = f"test://{media_type.value}/1"
    streamdetails.item_id = "1"
    streamdetails.provider = "test_provider"
    streamdetails.duration = duration
    streamdetails.queue_id = "queue-1"
    streamdetails.loudness = None
    streamdetails.volume_normalization_mode = VolumeNormalizationMode.DYNAMIC
    audio_buffer = AudioBuffer(PCM_FORMAT)
    audio_buffer.max_size_seconds = MAX_DURATION_SECONDS + 10
    # playback starts half an hour into the item (a station has no position of its own)
    audio_buffer._discarded_chunks = 0 if duration is None else 1800

    await controller.start_analysis(audio_buffer, streamdetails)
    # the stream never ends cleanly: the listener stops after the cap
    for _ in range(MAX_DURATION_SECONDS):
        await audio_buffer._put(b"\x00" * PCM_FORMAT.pcm_sample_size)
    for _ in range(100):
        if set_analysis.await_count:
            break
        await asyncio.sleep(0.01)
    await audio_buffer.clear()

    set_analysis.assert_awaited_once()
    assert set_analysis.call_args.kwargs["media_type"] == media_type
    assert set_analysis.call_args.kwargs["analysis"].loudness_integrated == -19.0


@pytest.mark.asyncio
async def test_stored_measurement_is_not_measured_again_from_the_middle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored measurement (from a clean end or the cap) is never replaced by a partial one."""
    controller, provider, set_analysis = _wire_playback_analysis(monkeypatch)
    cast(
        "AsyncMock", provider.mass.streams.audio_analysis.get_audio_analysis_version
    ).return_value = provider.analysis_version
    streamdetails = MagicMock()
    streamdetails.media_type = MediaType.PODCAST_EPISODE
    streamdetails.uri = "test://episode/1"
    streamdetails.duration = 3600
    streamdetails.volume_normalization_mode = VolumeNormalizationMode.DYNAMIC
    audio_buffer = AudioBuffer(PCM_FORMAT)
    audio_buffer._discarded_chunks = 1800

    await controller.start_analysis(audio_buffer, streamdetails)

    assert not controller._active_sessions
    assert not provider._data
    set_analysis.assert_not_called()


@pytest.mark.asyncio
async def test_a_station_with_a_stored_measurement_is_measured_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A station is measured on every play; the new value is stored and reaches the play."""
    controller, provider, set_analysis = _wire_playback_analysis(monkeypatch)
    cast(
        "AsyncMock", provider.mass.streams.audio_analysis.get_audio_analysis_version
    ).return_value = provider.analysis_version
    streamdetails = MagicMock()
    streamdetails.media_type = MediaType.RADIO
    streamdetails.uri = "test://radio/1"
    streamdetails.item_id = "1"
    streamdetails.provider = "test_provider"
    streamdetails.duration = None
    streamdetails.queue_id = "queue-1"
    streamdetails.loudness = None
    streamdetails.volume_normalization_mode = VolumeNormalizationMode.DYNAMIC
    audio_buffer = AudioBuffer(PCM_FORMAT)
    audio_buffer.max_size_seconds = MAX_DURATION_SECONDS + 10

    await controller.start_analysis(audio_buffer, streamdetails)
    for _ in range(MAX_DURATION_SECONDS):
        await audio_buffer._put(b"\x00" * PCM_FORMAT.pcm_sample_size)
    for _ in range(100):
        if set_analysis.await_count:
            break
        await asyncio.sleep(0.01)
    await audio_buffer.clear()

    set_analysis.assert_awaited_once()
    assert set_analysis.call_args.kwargs["media_type"] == MediaType.RADIO
    assert streamdetails.loudness == -19.0


@pytest.mark.asyncio
@pytest.mark.parametrize(("session_end", "tag_written"), [("finalize", True), ("cancel", False)])
async def test_replaygain_tag_waits_for_the_end_of_a_session_stored_at_the_cap(
    monkeypatch: pytest.MonkeyPatch, session_end: str, tag_written: bool
) -> None:
    """
    The tag of a session stored at the cap is written only once its file was read to the end.

    A cancelled session (stopped, or seeked away while another stream may read the same file)
    keeps its stored measurement but writes no tag.
    """
    provider = _make_loudness_provider(write_replaygain_tags=True)
    provider.available = True
    set_analysis = AsyncMock()
    cast("MagicMock", provider.mass).streams.audio_analysis.set_audio_analysis = set_analysis
    session_data, streamdetails = _make_session_data()
    streamdetails.path = "/books/long.m4b"
    streamdetails.decoded_audio_format = PCM_FORMAT
    session_data.chunks_received = MAX_DURATION_SECONDS - 1
    provider._data["sess"] = session_data
    provider._sessions["sess"] = AnalysisSessionData(
        streamdetails=streamdetails, audio_format=MagicMock()
    )
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.parse_ebur128_metrics",
        lambda _log: (-14.0, 7.2, -1.2),
    )
    write_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "music_assistant.providers.loudness_analysis.provider.write_replaygain_track_gain",
        write_mock,
    )

    await provider.process_pcm_chunk("sess", b"\x00" * 16)

    set_analysis.assert_awaited_once()
    write_mock.assert_not_awaited()

    await getattr(provider, session_end)("sess")

    if tag_written:
        write_mock.assert_awaited_once_with("/books/long.m4b", -4.0)
    else:
        write_mock.assert_not_awaited()
    assert not provider._held_tags
