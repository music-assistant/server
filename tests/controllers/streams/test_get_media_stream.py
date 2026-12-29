"""
Tests for StreamsAudio.get_media_stream.

The ffmpeg input arguments and process, the length it measures, the stream slots of music
providers and the restarts of a radio station.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from collections.abc import AsyncGenerator, Callable
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, ProviderType, StreamType
from music_assistant_models.errors import AudioError, ProviderUnavailableError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import MultiPartPath, StreamDetails

import music_assistant.controllers.streams.audio as audio_mod
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.constants import (
    HLS_RADIO_INPUT_BURST,
    HLS_RADIO_INPUT_CATCHUP,
    HLS_RADIO_SEGMENT_RETRIES,
    LIVE_SOURCE_INPUT_BURST,
    LIVE_SOURCE_NO_INPUT_BURST,
    RADIO_BUFFER_SIZE,
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
    STREAMDETAILS_INBAND_TITLE_KEY,
)
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.errors import RadioStreamRefusedError
from music_assistant.controllers.streams.file_stream import declared_frames
from music_assistant.controllers.streams.inband_titles import (
    apply_heard_inband_title,
    record_inband_title,
)
from music_assistant.controllers.streams.source_length import (
    apply_measured_duration,
    delivered_media_covers_item,
    take_source_length,
)
from music_assistant.helpers.audio import (
    HTTP_HEADERS,
    get_measured_duration,
    store_measured_duration,
)
from music_assistant.helpers.mp3 import NO_SEEK_HINTS, Mp3SeekHints
from music_assistant.models.music_provider import MusicProvider, ProviderStreamLimitError
from tests.common import use_real_create_task

# input args a provider may attach to its StreamDetails (podcastfeed does exactly this).
# Kept as a tuple so the tests below can never assert against a mutated expectation.
_PROVIDER_INPUT_ARGS = ("-user_agent", "Test/1.0")


class _FakeFFMpeg:
    """FFMpeg test double that records the arguments it was constructed with."""

    last_instance: _FakeFFMpeg | None = None
    # exit code the process is reaped with; None while it is still running
    exit_code: int = 0

    def __init__(
        self,
        *,
        audio_input: object,
        input_format: AudioFormat,
        extra_input_args: list[str] | None = None,
        **_kwargs: Any,
    ) -> None:
        self.audio_input = audio_input
        self.extra_input_args = extra_input_args
        # Tests inspect the original `input_format` AudioFormat passed in to confirm
        # which one the controller picked.
        self.input_format = input_format
        self.parsed_duration: float | None = None
        self.duration_estimated = False
        # mirrors the real FFMpeg: unset while the process runs, filled in on reap
        self.returncode: int | None = None
        self.log_history: list[str] = []
        self.proc = MagicMock(pid=1234)
        self.stdin_feeder_exception: Exception | None = None
        # records which teardown the stream picked: a clean end drains, anything
        # else kills outright
        self.torn_down_via: str | None = None
        type(self).last_instance = self

    async def start(self) -> None:
        """Start nothing: the audio comes from `iter_chunked`."""

    async def iter_chunked(self, _chunk_size: int) -> AsyncGenerator[bytes]:
        yield b"\x00\x01" * 256

    async def wait_with_timeout(self, _timeout: float) -> None:
        self.returncode = self.exit_code

    async def close(self) -> None:
        self.torn_down_via = "close"
        self.returncode = self.exit_code

    async def kill(self) -> None:
        self.torn_down_via = "kill"
        self.returncode = -9


class _FakeCache:
    """Cache double that keeps what is stored in it and counts the writes."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, int, str], Any] = {}
        self.writes = 0

    async def get(self, key: str, provider: str = "default", category: int = 0) -> Any:
        return self.entries.get((provider, category, key))

    async def set(
        self, key: str, data: Any, provider: str = "default", category: int = 0, **_kwargs: Any
    ) -> None:
        self.entries[(provider, category, key)] = data
        self.writes += 1


class _FakeProbe:
    """Stand-in for the remote MP3 probe that records the URLs and headers it is asked for."""

    def __init__(self) -> None:
        self.result: Mp3SeekHints | None = NO_SEEK_HINTS
        self.calls: list[tuple[str, dict[str, str]]] = []

    async def __call__(
        self, _http_session: object, url: str, headers: dict[str, str]
    ) -> Mp3SeekHints | None:
        self.calls.append((url, headers))
        return self.result


@pytest.fixture(autouse=True)
def mp3_probe(monkeypatch: pytest.MonkeyPatch) -> _FakeProbe:
    """Keep every test off the network: the probe finds nothing unless a test says so."""
    probe = _FakeProbe()
    monkeypatch.setattr(audio_mod, "probe_mp3_seek_hints", probe)
    return probe


@pytest.fixture
def patch_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> type[_FakeFFMpeg]:
    """Swap the real FFMpeg in the streams.audio module for the fake."""
    _FakeFFMpeg.last_instance = None
    monkeypatch.setattr(audio_mod, "FFMpeg", _FakeFFMpeg)
    return _FakeFFMpeg


@pytest.fixture
def patch_two_minute_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> type[_TwoMinuteFFMpeg]:
    """Swap the real FFMpeg for the fake that emits a fixed amount of audio."""
    _TwoMinuteFFMpeg.last_instance = None
    monkeypatch.setattr(audio_mod, "FFMpeg", _TwoMinuteFFMpeg)
    return _TwoMinuteFFMpeg


def _make_audio_controller() -> StreamsAudio:
    """Build a StreamsAudio with just enough mass scaffolding to run get_media_stream."""
    audio = StreamsAudio(MagicMock())
    audio.mass.cache = cast("Any", _FakeCache())
    use_real_create_task(audio.mass)
    return audio


def _cache_of(audio: StreamsAudio) -> _FakeCache:
    """Return the cache double of an audio controller from `_make_audio_controller`."""
    return cast("_FakeCache", audio.mass.cache)


def _make_pcm_format() -> AudioFormat:
    return AudioFormat(
        content_type=ContentType.PCM_S16LE,
        codec_type=ContentType.PCM_S16LE,
        sample_rate=44100,
        bit_depth=16,
        channels=2,
    )


_PCM_SAMPLE_SIZE = _make_pcm_format().pcm_sample_size


def _make_streamdetails(
    *,
    audio_format: AudioFormat,
    decoded_audio_format: AudioFormat | None = None,
    extra_input_args: list[str] | None = None,
) -> StreamDetails:
    return StreamDetails(
        provider="test_provider",
        item_id="main",
        audio_format=audio_format,
        decoded_audio_format=decoded_audio_format,
        media_type=MediaType.AUDIO_SOURCE,
        stream_type=StreamType.NAMED_PIPE,
        path="/tmp/fake-fifo",  # noqa: S108
        extra_input_args=extra_input_args or [],
    )


def _seekable_streamdetails() -> StreamDetails:
    """Build seekable StreamDetails carrying provider-supplied ffmpeg input args."""
    return StreamDetails(
        provider="test_provider",
        item_id="episode-1",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.PODCAST_EPISODE,
        stream_type=StreamType.HTTP,
        path="http://test.invalid/episode-1.mp3",
        duration=3600,
        can_seek=True,
        allow_seek=True,
        extra_input_args=[*_PROVIDER_INPUT_ARGS],
    )


async def _drain(gen: AsyncGenerator[bytes]) -> None:
    async for _ in gen:
        pass


def _recording_multi_file_stream() -> tuple[Any, list[int]]:
    """
    Build a stand-in for the concat stream plus the list of seek positions it received.

    Avoids a real ffmpeg process and temp file while still proving the seek was
    handed off to the source rather than applied through the -ss argument.
    """
    received_seeks: list[int] = []

    async def _empty_stream() -> AsyncGenerator[bytes]:
        yield b""

    # record on call rather than on first iteration: the FFMpeg double never
    # consumes the generator it is handed, so its body would never run
    def _fake_stream(
        _streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        received_seeks.append(seek_position)
        return _empty_stream()

    return _fake_stream, received_seeks


class _StallingFFMpeg(_FakeFFMpeg):
    """FFMpeg double whose read never produces a chunk (frozen source)."""

    async def iter_chunked(self, _chunk_size: int) -> AsyncGenerator[bytes]:
        await asyncio.Event().wait()  # blocks until the watchdog cancels the read
        yield b""  # unreachable


class _StallingFeederErrorFFMpeg(_StallingFFMpeg):
    """FFMpeg double that stalls after its input feeder fails."""

    error: Exception

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.stdin_feeder_exception = self.error


class _SlowConsumerFFMpeg(_FakeFFMpeg):
    """FFMpeg double that hands over chunks instantly when asked."""

    async def iter_chunked(self, _chunk_size: int) -> AsyncGenerator[bytes]:
        for _ in range(3):
            yield b"\x00\x01" * 256


class _TwoMinuteFFMpeg(_FakeFFMpeg):
    """FFMpeg double that emits exactly two minutes of PCM at the format below."""

    seconds_emitted = 120
    reported_duration: float | None = None
    reported_duration_estimated = False

    async def iter_chunked(self, _chunk_size: int) -> AsyncGenerator[bytes]:
        self.parsed_duration = self.reported_duration
        self.duration_estimated = self.reported_duration_estimated
        for _ in range(self.seconds_emitted):
            yield b"\x00" * _PCM_SAMPLE_SIZE


class _TrackFFMpeg(_TwoMinuteFFMpeg):
    """FFMpeg double that emits a track of 215.487 seconds."""

    seconds_emitted = 215

    async def iter_chunked(self, _chunk_size: int) -> AsyncGenerator[bytes]:
        async for chunk in super().iter_chunked(_chunk_size):
            yield chunk
        yield b"\x00" * (round(0.487 * 44100) * _PCM_SAMPLE_SIZE // 44100)


class _AlreadyExitedFFMpeg(_FakeFFMpeg):
    """FFMpeg double whose process exited with an error code before teardown."""

    exit_code = 1


class _FailingStartFFMpeg(_FakeFFMpeg):
    """FFMpeg double that fails while opening its source."""

    async def start(self) -> None:
        """Fail source startup."""
        raise RuntimeError("source failed")


class _FeederErrorFFMpeg(_FakeFFMpeg):
    """FFMpeg double whose input feeder failed before producing PCM."""

    error: Exception

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.stdin_feeder_exception = self.error

    async def iter_chunked(self, _chunk_size: int) -> AsyncGenerator[bytes]:
        """Yield no PCM after the feeder failure."""
        if _chunk_size < 0:
            yield b""


class _SourceConsumingFFMpeg(_FakeFFMpeg):
    """FFMpeg double that consumes its generator input before ending stdout."""

    async def iter_chunked(self, _chunk_size: int) -> AsyncGenerator[bytes]:
        """Yield source bytes and record a source failure like the real feeder."""
        assert isinstance(self.audio_input, AsyncGenerator)
        try:
            async for chunk in self.audio_input:
                yield chunk
        except Exception as err:  # noqa: BLE001 - records any source failure like the real feeder
            self.stdin_feeder_exception = err


class _LimitedProvider(MusicProvider):
    """Music provider with one source-stream slot."""

    @property
    def max_concurrent_streams(self) -> int:
        """Return one source-stream slot."""
        return 1

    def get_audio_stream(
        self, _streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """Yield a custom source chunk."""
        del seek_position

        async def _source() -> AsyncGenerator[bytes]:
            yield b"source"

        return _source()


def _limited_provider() -> _LimitedProvider:
    """Build a one-slot music provider."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.type = ProviderType.MUSIC
    manifest.domain = "limited"
    manifest.name = "Limited"
    config = MagicMock()
    config.name = "Limited"
    config.instance_id = "limited--1"
    config.get_value.return_value = "GLOBAL"
    provider = _LimitedProvider(mass, manifest, config)
    # a provider that can serve a stream is a loaded one
    provider.available = True
    return provider


def _provider_http_streamdetails(provider: MusicProvider) -> StreamDetails:
    """Build HTTP stream details owned by the given provider."""
    return StreamDetails(
        provider=provider.instance_id,
        item_id="track-1",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.TRACK,
        stream_type=StreamType.HTTP,
        path="http://test.invalid/track.mp3",
    )


def _multi_part_streamdetails(duration: int = 3600) -> StreamDetails:
    """Build StreamDetails for a multi-file audiobook of two 30 minute parts."""
    return StreamDetails(
        provider="test_provider",
        item_id="audiobook-1",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.AUDIOBOOK,
        stream_type=StreamType.HTTP,
        path=[
            MultiPartPath(path="http://test.invalid/part-1.mp3", duration=1800),
            MultiPartPath(path="http://test.invalid/part-2.mp3", duration=1800),
        ],
        duration=duration,
        can_seek=True,
        allow_seek=True,
    )


def _flac_streamdetails(extra_input_args: list[str] | None = None) -> StreamDetails:
    return _make_streamdetails(
        audio_format=AudioFormat(
            content_type=ContentType.FLAC,
            codec_type=ContentType.FLAC,
            sample_rate=44100,
            bit_depth=16,
            channels=2,
        ),
        extra_input_args=extra_input_args,
    )


@pytest.mark.asyncio
async def test_get_media_stream_kills_ffmpeg_when_source_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled source kills ffmpeg outright instead of waiting out the pipe drains."""
    monkeypatch.setattr(audio_mod, "FFMpeg", _StallingFFMpeg)
    monkeypatch.setattr(audio_mod, "STREAM_START_TIMEOUT", 0.1)
    monkeypatch.setattr(audio_mod, "STREAM_STALL_TIMEOUT", 0.1)
    monkeypatch.setattr(_StallingFFMpeg, "last_instance", None)

    audio = _make_audio_controller()
    with pytest.raises(AudioError):
        await _drain(audio.get_media_stream(_flac_streamdetails(), _make_pcm_format()))

    assert _StallingFFMpeg.last_instance is not None
    assert _StallingFFMpeg.last_instance.torn_down_via == "kill"


@pytest.mark.asyncio
async def test_get_media_stream_kills_ffmpeg_when_cancelled(
    patch_ffmpeg: type[_FakeFFMpeg],
) -> None:
    """A consumer that walks away mid-stream kills ffmpeg rather than draining it."""
    audio = _make_audio_controller()
    stream = audio.get_media_stream(_flac_streamdetails(), _make_pcm_format())
    await anext(stream)
    await stream.aclose()

    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.torn_down_via == "kill"


@pytest.mark.asyncio
async def test_get_media_stream_closes_ffmpeg_that_already_exited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ffmpeg that already exited is closed, so its stdin feeder is still cancelled."""
    monkeypatch.setattr(audio_mod, "FFMpeg", _AlreadyExitedFFMpeg)
    monkeypatch.setattr(_AlreadyExitedFFMpeg, "last_instance", None)

    audio = _make_audio_controller()
    with pytest.raises(AudioError):
        await _drain(audio.get_media_stream(_flac_streamdetails(), _make_pcm_format()))

    assert _AlreadyExitedFFMpeg.last_instance is not None
    assert _AlreadyExitedFFMpeg.last_instance.torn_down_via == "close"


@pytest.mark.asyncio
async def test_get_media_stream_masks_the_source_in_the_log_tail_of_a_failed_ffmpeg(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The ffmpeg log tail of a failed stream is logged and raised with its source masked."""

    class _FailedWithLogFFMpeg(_AlreadyExitedFFMpeg):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.log_history = [
                "[in#0 @ 0x1] Opening 'https://test.invalid/track.mp3?token=abc' for reading",
                "Error opening input file https://test.invalid/track.mp3?token=abc.",
            ]

    monkeypatch.setattr(audio_mod, "FFMpeg", _FailedWithLogFFMpeg)
    audio = _make_audio_controller()

    with caplog.at_level(logging.WARNING), pytest.raises(AudioError) as err:
        await _drain(audio.get_media_stream(_flac_streamdetails(), _make_pcm_format()))

    assert "<URL>" in str(err.value)
    assert "token=abc" not in str(err.value)
    assert "<URL>" in caplog.text
    assert "token=abc" not in caplog.text


@pytest.mark.asyncio
async def test_get_media_stream_closes_ffmpeg_on_clean_end(
    patch_ffmpeg: type[_FakeFFMpeg],
) -> None:
    """A stream that reaches its end still drains ffmpeg, so no trailing audio is lost."""
    audio = _make_audio_controller()
    await _drain(audio.get_media_stream(_flac_streamdetails(), _make_pcm_format()))

    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.torn_down_via == "close"


@pytest.mark.asyncio
async def test_get_media_stream_does_not_stall_on_slow_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A consumer slower than the stall timeout must not trip the watchdog."""
    monkeypatch.setattr(audio_mod, "FFMpeg", _SlowConsumerFFMpeg)
    monkeypatch.setattr(audio_mod, "STREAM_START_TIMEOUT", 0.1)
    monkeypatch.setattr(audio_mod, "STREAM_STALL_TIMEOUT", 0.1)

    audio = _make_audio_controller()
    chunks = 0
    async for _ in audio.get_media_stream(_flac_streamdetails(), _make_pcm_format()):
        chunks += 1
        await asyncio.sleep(0.3)  # downstream waits far longer than the stall timeout
    assert chunks == 3


@pytest.mark.asyncio
async def test_get_media_stream_prefers_decoded_audio_format(
    patch_ffmpeg: type[_FakeFFMpeg],
) -> None:
    """When decoded_audio_format is set, ffmpeg receives that as input_format."""
    source_format = AudioFormat(
        content_type=ContentType.OGG,
        codec_type=ContentType.VORBIS,
        sample_rate=44100,
        bit_depth=16,
        channels=2,
        bit_rate=320,
    )
    decoded_format = AudioFormat(
        content_type=ContentType.PCM_S16LE,
        codec_type=ContentType.PCM_S16LE,
        sample_rate=44100,
        bit_depth=16,
        channels=2,
    )
    streamdetails = _make_streamdetails(
        audio_format=source_format, decoded_audio_format=decoded_format
    )

    audio = _make_audio_controller()
    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.input_format is decoded_format


@pytest.mark.asyncio
async def test_get_media_stream_falls_back_to_audio_format(
    patch_ffmpeg: type[_FakeFFMpeg],
) -> None:
    """When decoded_audio_format is not set, ffmpeg receives audio_format as input_format."""
    source_format = AudioFormat(
        content_type=ContentType.FLAC,
        codec_type=ContentType.FLAC,
        sample_rate=44100,
        bit_depth=16,
        channels=2,
    )
    streamdetails = _make_streamdetails(audio_format=source_format)

    audio = _make_audio_controller()
    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.input_format is source_format


def _write_tone(path: Path, *encode_args: str) -> Path:
    """
    Write a second of a 48 kHz stereo tone with ffmpeg.

    :param path: Where to write the tone.
    :param encode_args: The ffmpeg output arguments that set its format.
    """
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:duration=1:sample_rate=48000",
            "-ac",
            "2",
            *encode_args,
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def _local_file_streamdetails(
    path: Path, audio_format: AudioFormat, decoded_audio_format: AudioFormat | None = None
) -> StreamDetails:
    """Build the StreamDetails of a track in a local file."""
    return StreamDetails(
        provider="test_provider",
        item_id="tone",
        audio_format=audio_format,
        decoded_audio_format=decoded_audio_format,
        media_type=MediaType.TRACK,
        stream_type=StreamType.LOCAL_FILE,
        path=str(path),
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("ffmpeg_version_checked")
async def test_get_media_stream_puts_the_format_ffmpeg_detects_on_the_stream_details(
    tmp_path: Path,
) -> None:
    """The codec and sample rate ffmpeg reads from the source land on the stream details."""
    streamdetails = _local_file_streamdetails(
        _write_tone(tmp_path / "tone.flac", "-c:a", "flac"),
        AudioFormat(content_type=ContentType.FLAC),
    )

    await _drain(_make_audio_controller().get_media_stream(streamdetails, _make_pcm_format()))

    assert streamdetails.audio_format.codec_type == ContentType.FLAC
    assert streamdetails.audio_format.sample_rate == 48000


@pytest.mark.asyncio
@pytest.mark.usefixtures("ffmpeg_version_checked")
async def test_get_media_stream_keeps_the_source_codec_of_audio_a_provider_decoded(
    tmp_path: Path,
) -> None:
    """What ffmpeg detects in audio a provider decoded lands on the decoded format only."""
    source_format = AudioFormat(content_type=ContentType.OGG, codec_type=ContentType.VORBIS)
    decoded_format = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=48000)
    streamdetails = _local_file_streamdetails(
        _write_tone(tmp_path / "tone.pcm", "-f", "s16le"), source_format, decoded_format
    )

    await _drain(_make_audio_controller().get_media_stream(streamdetails, _make_pcm_format()))

    assert source_format.codec_type == ContentType.VORBIS
    assert decoded_format.codec_type == ContentType.PCM_S16LE


@pytest.mark.asyncio
async def test_get_media_stream_stores_measured_duration_for_full_playthrough(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """A multi-file item of unknown length gets its measured duration stored."""
    streamdetails = _multi_part_streamdetails(duration=0)
    audio = _make_audio_controller()
    fake_stream, _ = _recording_multi_file_stream()
    monkeypatch.setattr(audio, "get_multi_file_stream", fake_stream)

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert streamdetails.duration == patch_two_minute_ffmpeg.seconds_emitted


@pytest.mark.asyncio
async def test_get_media_stream_keeps_duration_when_the_source_stops_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source that ends mid-item must not shrink the item's own length to it."""
    streamdetails = _multi_part_streamdetails()
    audio = _make_audio_controller()
    fake_stream, _ = _recording_multi_file_stream()
    monkeypatch.setattr(audio, "get_multi_file_stream", fake_stream)
    monkeypatch.setattr(audio_mod, "FFMpeg", _TwoMinuteFFMpeg)

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    # the fake source delivered two minutes of a one hour book
    assert streamdetails.duration == 3600


@pytest.mark.asyncio
async def test_get_media_stream_keeps_duration_when_the_source_reports_more_than_it_served(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """A source announcing the whole item but ending after two minutes did not finish."""
    streamdetails = _seekable_streamdetails()
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 3600)
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert streamdetails.duration == 3600


@pytest.mark.asyncio
async def test_get_media_stream_corrects_a_declared_length_the_source_never_had(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """A source that served everything it reports corrects a declared length that was too long."""
    streamdetails = _seekable_streamdetails()
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 120)
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert streamdetails.duration == 120


@pytest.mark.asyncio
async def test_get_media_stream_corrects_a_declared_length_after_ffmpeg_seeked(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """Resuming an item that is shorter than declared still corrects its length."""
    streamdetails = _seekable_streamdetails()
    # unlike an MP3, a FLAC file is sought exactly
    streamdetails.audio_format = AudioFormat(content_type=ContentType.FLAC)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 180)
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=60))

    assert patch_two_minute_ffmpeg.last_instance is not None
    assert "-ss" in (patch_two_minute_ffmpeg.last_instance.extra_input_args or [])
    # 60 s skipped plus the two minutes ffmpeg delivered is all the 180 s source has
    assert streamdetails.duration == 180


@pytest.mark.asyncio
async def test_get_media_stream_keeps_duration_when_ffmpeg_seeked_into_a_source_that_stopped(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """A resumed source that stops before the end it announced keeps the declared length."""
    streamdetails = _seekable_streamdetails()
    # unlike an MP3, a FLAC file is sought exactly
    streamdetails.audio_format = AudioFormat(content_type=ContentType.FLAC)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 3600)
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=60))

    assert patch_two_minute_ffmpeg.last_instance is not None
    extra_input_args = patch_two_minute_ffmpeg.last_instance.extra_input_args or []
    assert "-ss" in extra_input_args
    assert "+fastseek" not in extra_input_args
    assert streamdetails.duration == 3600


@pytest.mark.asyncio
async def test_get_media_stream_keeps_duration_when_ffmpeg_fast_seeks_an_mp3_by_itself(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """Ffmpeg fast-seeks a remote MP3 whether or not the probe found hints for it."""
    streamdetails = _seekable_streamdetails()
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 3600)
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=3500))

    assert streamdetails.duration == 3600


@pytest.mark.asyncio
async def test_get_media_stream_keeps_duration_when_the_seek_only_lands_approximately(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
    mp3_probe: _FakeProbe,
) -> None:
    """A fast seek may land anywhere, so what follows it says nothing about the length."""
    streamdetails = _seekable_streamdetails()
    mp3_probe.result = Mp3SeekHints(True, 0)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 3600)
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=3500))

    assert patch_two_minute_ffmpeg.last_instance is not None
    assert "+fastseek" in (patch_two_minute_ffmpeg.last_instance.extra_input_args or [])
    assert streamdetails.duration == 3600


@pytest.mark.asyncio
async def test_get_media_stream_stores_measured_duration_that_ends_a_little_short(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """A declared length a second too long is still corrected to what the source served."""
    streamdetails = _multi_part_streamdetails(duration=120)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "seconds_emitted", 119)
    audio = _make_audio_controller()
    fake_stream, _ = _recording_multi_file_stream()
    monkeypatch.setattr(audio, "get_multi_file_stream", fake_stream)

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    # inside the tolerance, so the delivery stands in for the item's length
    assert streamdetails.duration == 119


@pytest.mark.asyncio
async def test_get_media_stream_keeps_duration_when_multi_file_seek_is_delegated(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """Resuming a multi-file audiobook must not shrink its duration to the remainder."""
    streamdetails = _multi_part_streamdetails()
    audio = _make_audio_controller()
    fake_stream, received_seeks = _recording_multi_file_stream()
    monkeypatch.setattr(audio, "get_multi_file_stream", fake_stream)

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=1800))

    # the concat stream consumes the seek itself, which clears the local seek
    # position before the duration writeback runs at the end of the stream
    assert received_seeks == [1800]
    assert patch_two_minute_ffmpeg.last_instance is not None
    assert "-ss" not in (patch_two_minute_ffmpeg.last_instance.extra_input_args or [])
    assert streamdetails.duration == 3600


@pytest.mark.asyncio
async def test_get_multi_file_stream_starts_in_the_part_that_holds_the_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A book of several parts is read from the part that holds the position, at its offset."""
    concat_inputs: list[tuple[str, list[str]]] = []

    async def _ffmpeg_stream(
        *, audio_input: str, extra_input_args: list[str], **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        # the list of the parts to read is removed once the stream ends
        concat_inputs.append((Path(audio_input).read_text(), extra_input_args))
        yield b""

    monkeypatch.setattr(audio_mod, "get_ffmpeg_stream", _ffmpeg_stream)

    await _drain(_make_audio_controller().get_multi_file_stream(_multi_part_streamdetails(), 2000))

    # 2000 s into a book of two parts of 1800 s is 200 s into the second part, which ffmpeg
    # opens at that point
    [(parts, input_args)] = concat_inputs
    assert parts == (
        "file 'http://test.invalid/part-2.mp3'\ninpoint 200\noption ignore_chapters 1\n"
    )
    assert "-ss" not in input_args


@pytest.mark.asyncio
async def test_get_multi_file_stream_reads_up_to_a_position_its_parts_cannot_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without part durations, ffmpeg reads the book up to the position instead."""
    concat_inputs: list[tuple[str, list[str]]] = []

    async def _ffmpeg_stream(
        *, audio_input: str, extra_input_args: list[str], **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        concat_inputs.append((Path(audio_input).read_text(), extra_input_args))
        yield b""

    monkeypatch.setattr(audio_mod, "get_ffmpeg_stream", _ffmpeg_stream)
    streamdetails = _multi_part_streamdetails()
    assert isinstance(streamdetails.path, list)
    for part in streamdetails.path:
        part.duration = None

    await _drain(_make_audio_controller().get_multi_file_stream(streamdetails, 2000))

    # the position may lie past the first part, which an in point can't reach
    [(parts, input_args)] = concat_inputs
    assert "inpoint" not in parts
    assert input_args[-2:] == ["-ss", "2000"]


@pytest.mark.asyncio
async def test_get_media_stream_keeps_duration_when_provider_seek_is_delegated(
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """A seekable provider stream must not shrink its duration to the remainder either."""
    streamdetails = StreamDetails(
        provider="test_provider",
        item_id="track-1",
        audio_format=AudioFormat(content_type=ContentType.OGG),
        media_type=MediaType.TRACK,
        stream_type=StreamType.CUSTOM,
        duration=240,
        can_seek=True,
        allow_seek=True,
    )
    audio = _make_audio_controller()
    provider = cast("MagicMock", audio.mass).get_provider.return_value

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=90))

    # a provider that can seek receives the position and the local one is cleared,
    # so only the remaining audio reaches ffmpeg
    provider.get_audio_stream.assert_called_once_with(streamdetails, seek_position=90)
    assert patch_two_minute_ffmpeg.last_instance is not None
    assert "-ss" not in (patch_two_minute_ffmpeg.last_instance.extra_input_args or [])
    assert streamdetails.duration == 240


@pytest.mark.asyncio
async def test_get_media_stream_keeps_duration_when_a_seeked_source_serves_the_whole_item(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """A seeked item that fades in keeps its length even when the source serves all of it."""
    declared_duration = 120
    # the source hands over a second more than the item declares: enough to look like a
    # playthrough from the start, which this stream explicitly is not
    monkeypatch.setattr(patch_two_minute_ffmpeg, "seconds_emitted", declared_duration + 1)
    streamdetails = StreamDetails(
        provider="test_provider",
        item_id="track-1",
        audio_format=AudioFormat(content_type=ContentType.OGG),
        media_type=MediaType.TRACK,
        stream_type=StreamType.CUSTOM,
        duration=declared_duration,
        can_seek=True,
        allow_seek=True,
        # resuming a track mid-item is exactly the case that fades in
        fade_in=True,
    )
    audio = _make_audio_controller()
    provider = cast("MagicMock", cast("MagicMock", audio.mass.get_provider).return_value)

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=90))

    # the provider took the resume point and ignored it, so the whole item came through
    provider.get_audio_stream.assert_called_once_with(streamdetails, seek_position=90)
    assert patch_two_minute_ffmpeg.last_instance is not None
    # the delegated seek leaves nothing for ffmpeg to apply itself, so the position is
    # only still known from before the resolver ran
    assert "-ss" not in (patch_two_minute_ffmpeg.last_instance.extra_input_args or [])
    # whatever a stream asked to resume mid-item hands over is not evidence of the
    # item's own length, so the declared length stays
    assert streamdetails.duration == declared_duration


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported", "estimated", "length_read"),
    [(387.67, False, True), (387.67, True, True), (None, False, False), (None, True, False)],
    ids=["reported", "estimated", "not-reported", "no-size-to-estimate-from"],
)
async def test_get_media_stream_tells_its_buffer_whether_the_source_told_a_length(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
    reported: float | None,
    estimated: bool,
    length_read: bool,
) -> None:
    """A buffer knows whether ffmpeg read a length from its source, an estimate included."""
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", reported)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration_estimated", estimated)
    audio_buffer = AudioBuffer(_make_pcm_format())
    stream = _make_audio_controller().get_media_stream(
        _seekable_streamdetails(), _make_pcm_format(), slot_holder=audio_buffer
    )

    assert audio_buffer.source_length_read is False
    await anext(stream)
    await stream.aclose()

    assert audio_buffer.source_length_read is length_read


async def _source_duration_at_first_audio(
    audio: StreamsAudio, streamdetails: StreamDetails, seek_position: int = 0
) -> float | None:
    """
    Return what the buffer a media stream fills knows of its source once the first audio is in.

    :param audio: The audio controller that opens the stream.
    :param streamdetails: Details of the stream to open.
    :param seek_position: The position the stream starts at.
    """
    audio_buffer = AudioBuffer(_make_pcm_format())
    stream = audio.get_media_stream(
        streamdetails, _make_pcm_format(), seek_position=seek_position, slot_holder=audio_buffer
    )
    await anext(stream)
    source_duration = audio_buffer.source_duration
    await stream.aclose()
    return source_duration


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported", "estimated", "expected"),
    [(387, False, 387), (387.67, False, 387.67), (387.67, True, None), (None, False, None)],
    ids=["reported", "reported-with-a-fraction", "estimated", "not-reported"],
)
async def test_get_media_stream_tells_its_buffer_the_length_the_source_reports(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
    reported: float | None,
    estimated: bool,
    expected: float | None,
) -> None:
    """A buffer knows the length of its source from the first audio, unless ffmpeg guessed it."""
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", reported)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration_estimated", estimated)
    # the track lists a shorter duration than its source has
    streamdetails = _seekable_streamdetails()
    streamdetails.media_type = MediaType.TRACK
    streamdetails.duration = 266

    assert (
        await _source_duration_at_first_audio(_make_audio_controller(), streamdetails) == expected
    )
    assert streamdetails.duration == 266


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_streamdetails", "expected"),
    [(lambda: _file_track_streamdetails(), 387), (lambda: _seekable_streamdetails(), None)],
    ids=["to-the-position", "by-byte-offset"],
)
async def test_get_media_stream_tells_its_buffer_the_whole_length_after_ffmpeg_seeked(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
    make_streamdetails: Callable[[], StreamDetails],
    expected: float | None,
) -> None:
    """A source that ffmpeg seeks in reports the length of the whole item, where the seek is exact."""
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 387)

    source_duration = await _source_duration_at_first_audio(
        _make_audio_controller(), make_streamdetails(), seek_position=60
    )

    assert patch_two_minute_ffmpeg.last_instance is not None
    assert "-ss" in (patch_two_minute_ffmpeg.last_instance.extra_input_args or [])
    # a seek by byte offset may land before the position, with more audio to come than
    # the length of the whole item leaves
    assert source_duration == expected


@pytest.mark.asyncio
async def test_get_media_stream_keeps_a_length_from_its_buffer_when_the_seek_is_delegated(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """A source that took the seek itself may report only the audio it has left."""
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 150)
    streamdetails = StreamDetails(
        provider="test_provider",
        item_id="track-1",
        audio_format=AudioFormat(content_type=ContentType.OGG),
        media_type=MediaType.TRACK,
        stream_type=StreamType.CUSTOM,
        duration=240,
        can_seek=True,
        allow_seek=True,
    )
    audio = _make_audio_controller()

    assert await _source_duration_at_first_audio(audio, streamdetails, seek_position=90) is None
    # the same source from its start reports the whole item
    assert await _source_duration_at_first_audio(audio, streamdetails) == 150


@pytest.mark.asyncio
@pytest.mark.parametrize("seek_position", [0, 90], ids=["from-its-start", "from-a-position"])
@pytest.mark.parametrize("reported", [None, 150], ids=["no-header", "a-header"])
async def test_get_media_stream_keeps_the_length_a_provider_reported_for_its_stream(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
    seek_position: int,
    reported: float | None,
) -> None:
    """A provider that is the source of its audio itself knows its length better than ffmpeg."""
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", reported)
    streamdetails = StreamDetails(
        provider="test_provider",
        item_id="track-1",
        audio_format=AudioFormat(content_type=ContentType.OGG),
        media_type=MediaType.TRACK,
        stream_type=StreamType.CUSTOM,
        duration=215,
        can_seek=True,
        allow_seek=True,
    )
    streamdetails.buffer = audio_buffer = AudioBuffer(_make_pcm_format())
    StreamsController.report_source_length(MagicMock(), streamdetails, 215.487)
    stream = _make_audio_controller().get_media_stream(
        streamdetails, _make_pcm_format(), seek_position=seek_position, slot_holder=audio_buffer
    )

    await anext(stream)
    await stream.aclose()
    assert audio_buffer.source_duration == 215.487


_TRACK_URI = "test_provider://track/track-1"


@pytest.fixture
def patch_track_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> type[_TrackFFMpeg]:
    """Swap the real FFMpeg for the fake that emits a track of 215.487 seconds."""
    _TrackFFMpeg.last_instance = None
    monkeypatch.setattr(audio_mod, "FFMpeg", _TrackFFMpeg)
    return _TrackFFMpeg


def _custom_streamdetails(
    duration: float | None = 215, media_type: MediaType = MediaType.TRACK
) -> StreamDetails:
    """
    Build stream details of an item that its provider hands over as a stream of its own.

    :param duration: The duration the provider lists for the item.
    :param media_type: The media type of the item.
    """
    return StreamDetails(
        provider="test_provider",
        item_id="track-1",
        audio_format=AudioFormat(content_type=ContentType.OGG),
        media_type=media_type,
        stream_type=StreamType.CUSTOM,
        duration=duration,
        can_seek=True,
        allow_seek=True,
    )


def _file_track_streamdetails() -> StreamDetails:
    """Build stream details of a track in a file that ffmpeg seeks in exactly."""
    streamdetails = _seekable_streamdetails()
    streamdetails.media_type = MediaType.TRACK
    streamdetails.audio_format = AudioFormat(content_type=ContentType.FLAC)
    streamdetails.duration = 335
    return streamdetails


async def _decode_to_the_end(
    audio: StreamsAudio,
    streamdetails: StreamDetails,
    seek_position: int = 0,
    *,
    fills_buffer: bool = True,
) -> None:
    """
    Run a media stream until its source ends.

    :param audio: The audio controller that opens the stream.
    :param streamdetails: Details of the stream to open.
    :param seek_position: The position the stream starts at.
    :param fills_buffer: Whether the stream fills an audio buffer.
    """
    audio_buffer = AudioBuffer(_make_pcm_format()) if fills_buffer else None
    await _drain(
        audio.get_media_stream(
            streamdetails,
            _make_pcm_format(),
            seek_position=seek_position,
            slot_holder=audio_buffer,
        )
    )
    # the measured length is stored beside the stream
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.usefixtures("patch_track_ffmpeg")
async def test_get_media_stream_remembers_the_measured_length_of_a_track() -> None:
    """A track that was decoded from its start to its end has its exact length kept."""
    audio = _make_audio_controller()

    await _decode_to_the_end(audio, _custom_streamdetails())

    assert await get_measured_duration(audio.mass, _TRACK_URI) == 215.487
    assert _cache_of(audio).writes == 1
    # a track that plays again is not written again
    await _decode_to_the_end(audio, _custom_streamdetails())
    assert _cache_of(audio).writes == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_streamdetails", "seek_position", "remembered"),
    [
        (_custom_streamdetails, 0, True),
        (_file_track_streamdetails, 120, True),
        (_custom_streamdetails, 90, False),
    ],
    ids=[
        "from-its-start",
        "from-a-position-ffmpeg-seeks-to",
        "from-a-position-the-source-seeks-to",
    ],
)
@pytest.mark.parametrize("reported", [None, 215], ids=["no-header", "a-header-in-whole-seconds"])
async def test_get_media_stream_gives_its_buffer_the_length_an_earlier_stream_measured(
    monkeypatch: pytest.MonkeyPatch,
    patch_track_ffmpeg: type[_TrackFFMpeg],
    make_streamdetails: Callable[[], StreamDetails],
    seek_position: int,
    remembered: bool,
    reported: float | None,
) -> None:
    """A track is declared with the length it was measured at, whatever its header rounds to."""
    monkeypatch.setattr(patch_track_ffmpeg, "reported_duration", reported)
    audio = _make_audio_controller()
    queue_item = QueueItem(queue_id="q1", queue_item_id="item1", name="item1", duration=215)
    queue_item.streamdetails = streamdetails = make_streamdetails()
    streamdetails.duration = 215
    await store_measured_duration(audio.mass, streamdetails.uri, 215.487)
    streamdetails.seek_position = seek_position
    streamdetails.buffer = audio_buffer = AudioBuffer(_make_pcm_format())

    stream = audio.get_media_stream(
        streamdetails, _make_pcm_format(), seek_position=seek_position, slot_holder=audio_buffer
    )
    await anext(stream)
    await stream.aclose()

    # a source that seeks by itself may start before the position, with more audio to come
    # than the measured length leaves, so its file keeps the second of room
    assert audio_buffer.source_duration == (215.487 if remembered else None)
    assert audio_buffer.source_duration_exact is remembered
    seconds = 215.487 if remembered else 215 + 1
    assert declared_frames(queue_item, 44100) == round((seconds - seek_position) * 44100)


@pytest.mark.asyncio
@pytest.mark.usefixtures("patch_track_ffmpeg", "virtual_clock")
async def test_get_media_stream_does_not_wait_for_the_length_an_earlier_stream_measured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cache that is slow to answer costs a stream the measured length, never its start."""
    audio = _make_audio_controller()
    await store_measured_duration(audio.mass, _TRACK_URI, 215.487)
    answered = asyncio.Event()

    async def _slow_get(*_args: Any, **_kwargs: Any) -> Any:
        await answered.wait()

    monkeypatch.setattr(_cache_of(audio), "get", _slow_get)

    async with asyncio.timeout(1):
        assert await _source_duration_at_first_audio(audio, _custom_streamdetails()) is None
    answered.set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reported", "expected", "exact"),
    [
        (215, 215.487, True),
        (215.52, 215.487, True),
        (216.4, 215.487, True),
        (216.6, 216.6, False),
        (214.4, 214.4, False),
    ],
    ids=[
        "in-whole-seconds",
        "with-a-fraction",
        "within-a-second",
        "over-a-second-longer",
        "over-a-second-shorter",
    ],
)
async def test_get_media_stream_keeps_a_measured_length_over_the_one_ffmpeg_reads(
    monkeypatch: pytest.MonkeyPatch,
    patch_track_ffmpeg: type[_TrackFFMpeg],
    reported: float,
    expected: float,
    exact: bool,
) -> None:
    """A measured length stands, and is exact, unless the source reports the length of other audio."""
    monkeypatch.setattr(patch_track_ffmpeg, "reported_duration", reported)
    audio = _make_audio_controller()
    await store_measured_duration(audio.mass, _TRACK_URI, 215.487)
    audio_buffer = AudioBuffer(_make_pcm_format())

    stream = audio.get_media_stream(
        _custom_streamdetails(), _make_pcm_format(), slot_holder=audio_buffer
    )
    await anext(stream)
    await stream.aclose()

    assert audio_buffer.source_duration == expected
    assert audio_buffer.source_duration_exact is exact


@pytest.mark.asyncio
async def test_get_media_stream_measures_a_track_again_whose_audio_became_another(
    monkeypatch: pytest.MonkeyPatch,
    patch_track_ffmpeg: type[_TrackFFMpeg],
) -> None:
    """A length that was measured of other audio makes way for the one of the audio that plays."""
    monkeypatch.setattr(patch_track_ffmpeg, "reported_duration", 215)
    audio = _make_audio_controller()
    await store_measured_duration(audio.mass, _TRACK_URI, 187.2)
    audio_buffer = AudioBuffer(_make_pcm_format())

    stream = audio.get_media_stream(
        _custom_streamdetails(), _make_pcm_format(), slot_holder=audio_buffer
    )
    await anext(stream)
    assert audio_buffer.source_duration == 215
    await _drain(stream)
    # the measured length is stored beside the stream
    await asyncio.sleep(0)

    assert await get_measured_duration(audio.mass, _TRACK_URI) == 215.487
    assert await _source_duration_at_first_audio(audio, _custom_streamdetails()) == 215.487


@pytest.mark.asyncio
@pytest.mark.usefixtures("patch_track_ffmpeg")
@pytest.mark.parametrize(
    "reports_first", [True, False], ids=["before-the-first-audio", "after-the-first-audio"]
)
async def test_get_media_stream_keeps_the_length_a_provider_reports_over_a_measured_one(
    reports_first: bool,
) -> None:
    """A provider's own length stands, whether it comes before the measured one or after it."""
    audio = _make_audio_controller()
    await store_measured_duration(audio.mass, _TRACK_URI, 215.487)
    streamdetails = _custom_streamdetails()
    streamdetails.buffer = audio_buffer = AudioBuffer(_make_pcm_format())
    if reports_first:
        StreamsController.report_source_length(MagicMock(), streamdetails, 215.6)

    stream = audio.get_media_stream(streamdetails, _make_pcm_format(), slot_holder=audio_buffer)
    await anext(stream)
    if not reports_first:
        assert audio_buffer.source_duration == 215.487
        StreamsController.report_source_length(MagicMock(), streamdetails, 215.6)
    await stream.aclose()

    assert audio_buffer.source_duration == 215.6
    assert audio_buffer.source_duration_exact


@pytest.mark.asyncio
@pytest.mark.usefixtures("patch_track_ffmpeg")
@pytest.mark.parametrize(
    ("make_streamdetails", "seek_position", "fills_buffer", "duration"),
    [
        (_file_track_streamdetails, 120, True, 335.487),
        (_custom_streamdetails, 90, True, 215),
        (lambda: _custom_streamdetails(duration=300), 0, True, 300),
        (lambda: _custom_streamdetails(None, MediaType.AUDIO_SOURCE), 0, True, 215.487),
        (_custom_streamdetails, 0, False, 215.487),
    ],
    ids=[
        "from-a-position-ffmpeg-seeks-to",
        "from-a-position-the-source-seeks-to",
        "a-preview-of-a-longer-track",
        "a-live-source",
        "a-stream-that-fills-no-buffer",
    ],
)
async def test_get_media_stream_remembers_no_length_it_can_not_vouch_for(
    make_streamdetails: Callable[[], StreamDetails],
    seek_position: int,
    fills_buffer: bool,
    duration: float,
) -> None:
    """Only a track that fills a buffer from its start has a length worth keeping."""
    audio = _make_audio_controller()
    streamdetails = make_streamdetails()

    await _decode_to_the_end(audio, streamdetails, seek_position, fills_buffer=fills_buffer)

    # what the stream itself made of the length it measured
    assert streamdetails.duration == duration
    assert not _cache_of(audio).entries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "told_by", ["the-source", "its-provider", "its-provider-after-the-first-audio"]
)
async def test_get_media_stream_remembers_the_measured_length_of_a_track_whose_length_is_told(
    monkeypatch: pytest.MonkeyPatch,
    patch_track_ffmpeg: type[_TrackFFMpeg],
    told_by: str,
) -> None:
    """A track has its measured length kept, also when its source or provider tells one."""
    audio = _make_audio_controller()
    streamdetails = _custom_streamdetails()
    streamdetails.buffer = audio_buffer = AudioBuffer(_make_pcm_format())
    if told_by == "the-source":
        monkeypatch.setattr(patch_track_ffmpeg, "reported_duration", 215.49)
    elif told_by == "its-provider":
        StreamsController.report_source_length(MagicMock(), streamdetails, 215.49)

    stream = audio.get_media_stream(streamdetails, _make_pcm_format(), slot_holder=audio_buffer)
    await anext(stream)
    if told_by == "its-provider-after-the-first-audio":
        StreamsController.report_source_length(MagicMock(), streamdetails, 215.49)
    await _drain(stream)
    # the measured length is stored beside the stream
    await asyncio.sleep(0)

    assert streamdetails.duration == 215.487
    assert await get_measured_duration(audio.mass, _TRACK_URI) == 215.487


@pytest.mark.asyncio
@pytest.mark.usefixtures("patch_track_ffmpeg")
async def test_get_media_stream_starts_without_a_measured_length_that_can_not_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cache that fails costs a stream the measured length, never its audio."""
    audio = _make_audio_controller()

    async def _failing_get(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(_cache_of(audio), "get", _failing_get)

    assert await _source_duration_at_first_audio(audio, _custom_streamdetails()) is None


@pytest.mark.asyncio
async def test_get_media_stream_keeps_caller_extra_input_args_intact(
    patch_ffmpeg: type[_FakeFFMpeg],
) -> None:
    """Per-call input args must not leak back onto the caller's StreamDetails."""
    streamdetails = _seekable_streamdetails()
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=30))

    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.extra_input_args == [*_PROVIDER_INPUT_ARGS, "-ss", "30"]
    assert streamdetails.extra_input_args == [*_PROVIDER_INPUT_ARGS]

    # StreamDetails are cached on the queue item and reach this method again on a
    # retry, another seek or from the background analyzer: every call must build its
    # args from the provider's list alone instead of stacking onto the previous call's.
    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=600))

    assert patch_ffmpeg.last_instance.extra_input_args == [*_PROVIDER_INPUT_ARGS, "-ss", "600"]
    assert streamdetails.extra_input_args == [*_PROVIDER_INPUT_ARGS]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_type", [StreamType.HTTP, StreamType.CUSTOM])
@pytest.mark.usefixtures("patch_ffmpeg")
async def test_music_provider_slot_covers_http_and_custom_until_eof(
    stream_type: StreamType,
) -> None:
    """HTTP and CUSTOM sources hold one provider slot until their source reaches EOF."""
    provider = _limited_provider()
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider.return_value = provider
    streamdetails = StreamDetails(
        provider=provider.instance_id,
        item_id="track-1",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.TRACK,
        stream_type=stream_type,
        path="http://test.invalid/track.mp3" if stream_type == StreamType.HTTP else None,
    )
    stream = audio.get_media_stream(streamdetails, _make_pcm_format())

    await anext(stream)
    assert not provider.has_available_stream_slot
    await _drain(stream)

    cast("MagicMock", audio.mass).get_provider.assert_any_call(
        provider.instance_id, return_unavailable=True
    )
    assert provider.has_available_stream_slot


@pytest.mark.asyncio
@pytest.mark.usefixtures("patch_ffmpeg")
async def test_music_provider_slot_is_acquired_before_hls_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HLS playlist resolution runs inside the provider source lease."""
    provider = _limited_provider()
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider.return_value = provider

    async def _get_hls_substream(_url: str) -> SimpleNamespace:
        assert not provider.has_available_stream_slot
        return SimpleNamespace(path="http://test.invalid/media.m3u8")

    monkeypatch.setattr(audio._radio, "get_hls_substream", _get_hls_substream)
    streamdetails = StreamDetails(
        provider=provider.instance_id,
        item_id="track-1",
        audio_format=AudioFormat(content_type=ContentType.AAC),
        media_type=MediaType.TRACK,
        stream_type=StreamType.HLS,
        path="http://test.invalid/master.m3u8",
    )

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert provider.has_available_stream_slot


@pytest.mark.asyncio
@pytest.mark.usefixtures("patch_ffmpeg")
async def test_music_provider_without_free_slot_reports_stream_limit() -> None:
    """A second source on a one-slot provider fails with a typed capacity error."""
    provider = _limited_provider()
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider.return_value = provider
    streamdetails = _provider_http_streamdetails(provider)
    active_stream = audio.get_media_stream(streamdetails, _make_pcm_format())
    await anext(active_stream)

    with pytest.raises(ProviderStreamLimitError):
        await _drain(
            audio.get_media_stream(streamdetails, _make_pcm_format(), source_wait_timeout=0)
        )

    await active_stream.aclose()
    assert provider.has_available_stream_slot


def _unavailable_owner_with_sibling() -> tuple[_LimitedProvider, MagicMock, MagicMock]:
    """Return an unavailable owner, a same-domain sibling, and a real get_provider double."""
    owner = _limited_provider()
    owner.available = False
    sibling = MagicMock()
    sibling.instance_id = "limited--2"

    def _get_provider(_instance: str, return_unavailable: bool = False, **_kwargs: Any) -> Any:
        # mirrors mass.get_provider: an unavailable streaming instance falls back to its domain
        return owner if return_unavailable else sibling

    lookup = MagicMock(side_effect=_get_provider)
    return owner, sibling, lookup


@pytest.mark.asyncio
@pytest.mark.usefixtures("patch_ffmpeg")
async def test_custom_source_never_streams_from_a_sibling_of_the_charged_instance() -> None:
    """The slot is charged to the instance that issued the details, so it must serve them too."""
    owner, sibling, lookup = _unavailable_owner_with_sibling()
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider = lookup
    streamdetails = StreamDetails(
        provider=owner.instance_id,
        item_id="track-1",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.TRACK,
        stream_type=StreamType.CUSTOM,
    )

    with pytest.raises(ProviderUnavailableError):
        await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    sibling.get_audio_stream.assert_not_called()
    assert owner.has_available_stream_slot


def test_audio_source_generator_never_opens_a_sibling_of_the_charged_instance() -> None:
    """The AudioSource entry point pins the same instance as the regular source path."""
    owner, sibling, lookup = _unavailable_owner_with_sibling()
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider = lookup
    streamdetails = StreamDetails(
        provider=owner.instance_id,
        item_id="source-1",
        audio_format=AudioFormat(content_type=ContentType.MP3),
        media_type=MediaType.AUDIO_SOURCE,
        stream_type=StreamType.CUSTOM,
    )

    with pytest.raises(ProviderUnavailableError):
        audio._open_audio_source_generator(streamdetails)

    sibling.get_audio_stream.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("patch_ffmpeg")
async def test_non_music_provider_source_takes_no_slot() -> None:
    """Sources owned by a plugin provider stream without any capacity handling."""
    plugin_provider = MagicMock()
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider.return_value = plugin_provider

    await _drain(
        audio.get_media_stream(
            _provider_http_streamdetails(_limited_provider()), _make_pcm_format()
        )
    )

    plugin_provider.acquire_stream_slot.assert_not_called()


@pytest.mark.asyncio
async def test_music_provider_slot_releases_on_source_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source startup error releases the provider slot."""
    monkeypatch.setattr(audio_mod, "FFMpeg", _FailingStartFFMpeg)
    provider = _limited_provider()
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider.return_value = provider

    with pytest.raises(AudioError):
        await _drain(
            audio.get_media_stream(_provider_http_streamdetails(provider), _make_pcm_format())
        )

    assert provider.has_available_stream_slot


@pytest.mark.asyncio
async def test_music_provider_slot_releases_on_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling a stalled source closes the provider lease."""
    monkeypatch.setattr(audio_mod, "FFMpeg", _StallingFFMpeg)
    provider = _limited_provider()
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider.return_value = provider
    stream = audio.get_media_stream(_provider_http_streamdetails(provider), _make_pcm_format())
    read_task = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    assert not provider.has_available_stream_slot

    read_task.cancel()
    with suppress(asyncio.CancelledError):
        await read_task

    assert provider.has_available_stream_slot


@pytest.mark.asyncio
async def test_audio_buffer_clear_closes_provider_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AudioBuffer cancellation closes the source generator and releases its provider slot."""
    monkeypatch.setattr(audio_mod, "FFMpeg", _StallingFFMpeg)
    provider = _limited_provider()
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider.return_value = provider
    audio_buffer = AudioBuffer(_make_pcm_format())
    audio_buffer.fill(
        audio.get_media_stream(_provider_http_streamdetails(provider), _make_pcm_format()),
        source_name="limited",
    )
    await asyncio.sleep(0)
    assert not provider.has_available_stream_slot

    await audio_buffer.clear()

    assert provider.has_available_stream_slot


@pytest.mark.asyncio
async def test_provider_capacity_error_from_ffmpeg_feeder_remains_typed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A capacity error raised by a nested source survives the ffmpeg stage."""
    provider = _limited_provider()
    _FeederErrorFFMpeg.error = ProviderStreamLimitError(provider, 5)
    monkeypatch.setattr(audio_mod, "FFMpeg", _FeederErrorFFMpeg)
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider.return_value = MagicMock()

    with pytest.raises(ProviderStreamLimitError):
        await _drain(
            audio.get_media_stream(
                _provider_http_streamdetails(provider),
                _make_pcm_format(),
            )
        )


@pytest.mark.asyncio
async def test_custom_audio_source_failure_survives_ffmpeg_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CUSTOM AudioSource failure after PCM output reaches the consumer."""
    monkeypatch.setattr(audio_mod, "FFMpeg", _SourceConsumingFFMpeg)
    audio = _make_audio_controller()

    async def _source() -> AsyncGenerator[bytes]:
        yield b"\x00\x01" * 256
        raise RuntimeError("source failed")

    provider = MagicMock(available=True)
    provider.get_audio_stream.return_value = _source()
    cast("MagicMock", audio.mass).get_provider.return_value = provider
    streamdetails = _flac_streamdetails()
    streamdetails.stream_type = StreamType.CUSTOM
    streamdetails.decoded_audio_format = _make_pcm_format()

    with pytest.raises(AudioError, match="source failed") as err:
        await _drain(audio.get_audio_source_stream(streamdetails, _make_pcm_format()))

    assert isinstance(err.value.__cause__, RuntimeError)


@pytest.mark.asyncio
async def test_ffmpeg_error_path_prefers_source_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A feeder failure remains the cause when ffmpeg also stalls."""
    _StallingFeederErrorFFMpeg.error = RuntimeError("source failed")
    monkeypatch.setattr(audio_mod, "FFMpeg", _StallingFeederErrorFFMpeg)
    monkeypatch.setattr(audio_mod, "STREAM_START_TIMEOUT", 0.1)
    audio = _make_audio_controller()

    with pytest.raises(AudioError, match="source failed") as err:
        await _drain(audio.get_media_stream(_flac_streamdetails(), _make_pcm_format()))

    assert isinstance(err.value.__cause__, RuntimeError)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "burst"),
    [
        ({}, LIVE_SOURCE_INPUT_BURST),
        ({"input_burst": LIVE_SOURCE_NO_INPUT_BURST}, LIVE_SOURCE_NO_INPUT_BURST),
    ],
)
async def test_get_media_stream_adds_realtime_pacing_for_audio_source(
    patch_ffmpeg: type[_FakeFFMpeg], kwargs: dict[str, Any], burst: float
) -> None:
    """A live AudioSource that needs pacing gets realtime pacing with a small initial burst."""
    streamdetails = _flac_streamdetails()
    streamdetails.needs_pacing = True
    audio = _make_audio_controller()
    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), **kwargs))

    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.extra_input_args == [
        "-readrate",
        "1",
        "-readrate_initial_burst",
        str(burst),
    ]


@pytest.mark.asyncio
async def test_an_audio_source_stream_passes_its_burst_on_to_ffmpeg(
    patch_ffmpeg: type[_FakeFFMpeg],
) -> None:
    """The source of a player that keeps a reserve of its own gets no head start."""
    streamdetails = _flac_streamdetails()
    streamdetails.needs_pacing = True
    audio = _make_audio_controller()
    await _drain(
        audio.get_audio_source_stream(
            streamdetails, _make_pcm_format(), input_burst=LIVE_SOURCE_NO_INPUT_BURST
        )
    )

    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.extra_input_args == [
        "-readrate",
        "1",
        "-readrate_initial_burst",
        str(LIVE_SOURCE_NO_INPUT_BURST),
    ]


@pytest.mark.asyncio
async def test_get_media_stream_does_not_pace_audio_source_without_needs_pacing(
    patch_ffmpeg: type[_FakeFFMpeg],
) -> None:
    """A live AudioSource a sender pushes at playback pace is read as it arrives."""
    streamdetails = _flac_streamdetails(extra_input_args=["-fflags", "nobuffer"])
    audio = _make_audio_controller()
    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.extra_input_args == ["-fflags", "nobuffer"]


_SKIP_ARGS = ["-skip_initial_bytes", "31911863"]
_FASTSEEK_ARGS = ["-fflags", "+fastseek"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hints", "expected_args"),
    [
        (Mp3SeekHints(True, 31911863), [*_SKIP_ARGS, *_FASTSEEK_ARGS, "-ss", "5400"]),
        (Mp3SeekHints(True, 0), [*_FASTSEEK_ARGS, "-ss", "5400"]),
        (NO_SEEK_HINTS, ["-ss", "5400"]),
        (None, ["-ss", "5400"]),
    ],
    ids=["tag", "no-tag", "not-mp3", "probe-failed"],
)
async def test_get_media_stream_speeds_up_remote_mp3_seek(
    patch_ffmpeg: type[_FakeFFMpeg],
    mp3_probe: _FakeProbe,
    hints: Mp3SeekHints | None,
    expected_args: list[str],
) -> None:
    """A remote MP3 seek skips the ID3 tag and seeks without decoding up to the position."""
    mp3_probe.result = hints
    streamdetails = _seekable_streamdetails()
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=5400))

    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.extra_input_args == [*_PROVIDER_INPUT_ARGS, *expected_args]
    assert mp3_probe.calls == [
        ("http://test.invalid/episode-1.mp3", {"User-Agent": _PROVIDER_INPUT_ARGS[1]})
    ]


@pytest.mark.asyncio
async def test_get_media_stream_probes_with_default_headers(
    patch_ffmpeg: type[_FakeFFMpeg],
    mp3_probe: _FakeProbe,
) -> None:
    """Without a provider User-Agent the probe uses MA's headers and ffmpeg keeps its own."""
    mp3_probe.result = Mp3SeekHints(True, 31911863)
    streamdetails = _seekable_streamdetails()
    streamdetails.extra_input_args = []
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=5400))

    assert mp3_probe.calls == [("http://test.invalid/episode-1.mp3", HTTP_HEADERS)]
    assert patch_ffmpeg.last_instance is not None
    assert "-user_agent" not in (patch_ffmpeg.last_instance.extra_input_args or [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hints", "expected_args"),
    [
        (Mp3SeekHints(True, 31911863), _SKIP_ARGS),
        (Mp3SeekHints(True, 0), []),
    ],
    ids=["tag", "no-tag"],
)
async def test_get_media_stream_skips_id3_tag_on_remote_mp3_start(
    patch_ffmpeg: type[_FakeFFMpeg],
    mp3_probe: _FakeProbe,
    hints: Mp3SeekHints,
    expected_args: list[str],
) -> None:
    """A remote MP3 that starts from the beginning skips its ID3 tag, without fastseek."""
    mp3_probe.result = hints
    streamdetails = _seekable_streamdetails()
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert len(mp3_probe.calls) == 1
    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.extra_input_args == [*_PROVIDER_INPUT_ARGS, *expected_args]


@pytest.mark.asyncio
async def test_get_media_stream_merges_fastseek_into_provider_fflags(
    patch_ffmpeg: type[_FakeFFMpeg],
    mp3_probe: _FakeProbe,
) -> None:
    """Fastseek joins the provider's own -fflags, since ffmpeg only honours the last one."""
    mp3_probe.result = Mp3SeekHints(True, 0)
    streamdetails = _seekable_streamdetails()
    streamdetails.extra_input_args = [*_PROVIDER_INPUT_ARGS, "-fflags", "nobuffer"]
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=5400))

    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.extra_input_args == [
        *_PROVIDER_INPUT_ARGS,
        "-fflags",
        "nobuffer+fastseek",
        "-ss",
        "5400",
    ]


@pytest.mark.asyncio
async def test_get_media_stream_probes_remote_mp3_once_per_url(
    monkeypatch: pytest.MonkeyPatch,
    patch_ffmpeg: type[_FakeFFMpeg],
    mp3_probe: _FakeProbe,
) -> None:
    """Further seeks in the same episode reuse the probe, also when it found no shortcut."""
    audio = _make_audio_controller()

    for hints in (Mp3SeekHints(True, 100), NO_SEEK_HINTS):
        mp3_probe.result = hints
        mp3_probe.calls.clear()
        streamdetails = _seekable_streamdetails()
        streamdetails.path = f"http://test.invalid/{hints.skip_bytes}.mp3"
        for seek_position in (600, 1200):
            await _drain(
                audio.get_media_stream(
                    streamdetails, _make_pcm_format(), seek_position=seek_position
                )
            )
        assert len(mp3_probe.calls) == 1

    assert patch_ffmpeg.last_instance is not None
    assert patch_ffmpeg.last_instance.extra_input_args == [*_PROVIDER_INPUT_ARGS, "-ss", "1200"]

    # a probe that could not reach the server is not repeated until its retry time
    mp3_probe.result = None
    streamdetails = _seekable_streamdetails()
    for retry_seconds, expected_calls in ((60, 1), (-1, 2)):
        monkeypatch.setattr(audio_mod, "MP3_SEEK_PROBE_RETRY_SECONDS", retry_seconds)
        mp3_probe.calls.clear()
        streamdetails.path = f"http://test.invalid/unreachable{retry_seconds}.mp3"
        for seek_position in (600, 1200):
            await _drain(
                audio.get_media_stream(
                    streamdetails, _make_pcm_format(), seek_position=seek_position
                )
            )
        assert len(mp3_probe.calls) == expected_calls

    # another user agent may get another answer from the server
    streamdetails = _seekable_streamdetails()
    streamdetails.path = "http://test.invalid/100.mp3"
    streamdetails.extra_input_args = ["-user_agent", "Other/2.0"]
    mp3_probe.calls.clear()
    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=600))
    assert len(mp3_probe.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", [ContentType.UNKNOWN, ContentType.MPEG])
async def test_get_media_stream_probes_other_remote_mp3_types(
    patch_ffmpeg: type[_FakeFFMpeg],
    mp3_probe: _FakeProbe,
    content_type: ContentType,
) -> None:
    """A feed URL without a known extension and the MPEG alias are probed too."""
    mp3_probe.result = Mp3SeekHints(True, 100)
    streamdetails = _seekable_streamdetails()
    streamdetails.audio_format = AudioFormat(content_type=content_type)
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=90))

    assert len(mp3_probe.calls) == 1
    assert patch_ffmpeg.last_instance is not None
    assert "-skip_initial_bytes" in (patch_ffmpeg.last_instance.extra_input_args or [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant",
    [
        "no-duration",
        "flac",
        "unknown-probed-as-aac",
        "local-file",
        "encrypted",
        "hls",
        "multi-part",
        "custom",
        "post-data",
        "provider-input-format",
    ],
)
async def test_get_media_stream_leaves_other_streams_alone(
    monkeypatch: pytest.MonkeyPatch,
    patch_ffmpeg: type[_FakeFFMpeg],
    mp3_probe: _FakeProbe,
    variant: str,
) -> None:
    """Only a plain remote MP3 with a known duration is probed; everything else keeps its args."""
    mp3_probe.result = Mp3SeekHints(True, 100)
    audio = _make_audio_controller()
    streamdetails = _seekable_streamdetails()
    seek_position = 600
    match variant:
        case "no-duration":
            streamdetails.duration = None
        case "flac":
            streamdetails.audio_format = AudioFormat(content_type=ContentType.FLAC)
        case "unknown-probed-as-aac":
            streamdetails.audio_format = AudioFormat(
                content_type=ContentType.UNKNOWN, codec_type=ContentType.AAC
            )
        case "local-file":
            streamdetails.stream_type = StreamType.LOCAL_FILE
            streamdetails.path = "/media/episode-1.mp3"
        case "encrypted":
            streamdetails.stream_type = StreamType.ENCRYPTED_HTTP
            streamdetails.decryption_key = "00"
        case "hls":
            streamdetails.stream_type = StreamType.HLS

            async def _get_hls_substream(_url: str) -> SimpleNamespace:
                return SimpleNamespace(path="http://test.invalid/media.mp3")

            monkeypatch.setattr(audio._radio, "get_hls_substream", _get_hls_substream)
        case "multi-part":
            streamdetails = _multi_part_streamdetails()
            fake_stream, _ = _recording_multi_file_stream()
            monkeypatch.setattr(audio, "get_multi_file_stream", fake_stream)
        case "custom":
            streamdetails.stream_type = StreamType.CUSTOM
            streamdetails.can_seek = False
            provider = MagicMock(spec=MusicProvider)
            provider.available = True
            cast("MagicMock", audio.mass).get_provider.return_value = provider
        case "post-data":
            streamdetails.extra_input_args = ["-post_data", "x"]
        case "provider-input-format":
            streamdetails.extra_input_args = ["-f", "mp3", "-i", "http://test.invalid/a.mp3"]
    input_args = list(streamdetails.extra_input_args or [])

    with suppress(ProviderUnavailableError):
        await _drain(
            audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=seek_position)
        )

    assert mp3_probe.calls == []
    assert patch_ffmpeg.last_instance is not None
    args = patch_ffmpeg.last_instance.extra_input_args or []
    assert "-skip_initial_bytes" not in args
    assert "-fflags" not in args
    assert args[: len(input_args)] == input_args


def _radio_runs(
    *runs: tuple[bytes, ...],
) -> tuple[Any, list[str]]:
    """Build a _get_media_stream stand-in whose runs each yield their chunks, then fail."""
    opened_paths: list[str] = []

    async def _fake_media_stream(
        streamdetails: StreamDetails, *_args: Any, **_kwargs: Any
    ) -> AsyncGenerator[bytes]:
        run_index = len(opened_paths)
        opened_paths.append(cast("str", streamdetails.path))
        for chunk in runs[run_index] if run_index < len(runs) else ():
            yield chunk
        raise AudioError("Server returned 4XX Client Error (433)")

    return _fake_media_stream, opened_paths


def _radio_refresh_setup(
    monkeypatch: pytest.MonkeyPatch, *runs: tuple[bytes, ...]
) -> tuple[StreamsAudio, StreamDetails, AsyncMock, list[str]]:
    """Wire a controller whose radio provider hands out a fresh url on every request."""
    monkeypatch.setattr(audio_mod, "RADIO_RESTART_DELAY", 0)
    provider = _limited_provider()
    fresh = StreamDetails(
        provider=provider.instance_id,
        item_id="s12345",
        audio_format=AudioFormat(content_type=ContentType.UNKNOWN),
        media_type=MediaType.RADIO,
        stream_type=StreamType.HTTP,
        path="http://test.invalid/fresh.m3u8",
    )
    get_stream_details = AsyncMock(return_value=fresh)
    monkeypatch.setattr(provider, "get_stream_details", get_stream_details)
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider.return_value = provider

    async def _resolve_radio_stream(url: str) -> tuple[str, StreamType]:
        return url.replace("fresh", "fresh-resolved"), StreamType.HLS

    monkeypatch.setattr(audio._radio, "resolve_radio_stream", _resolve_radio_stream)
    fake_media_stream, opened_paths = _radio_runs(*runs)
    monkeypatch.setattr(audio, "_get_media_stream", fake_media_stream)
    streamdetails = StreamDetails(
        provider=provider.instance_id,
        item_id="s12345",
        audio_format=AudioFormat(content_type=ContentType.UNKNOWN),
        media_type=MediaType.RADIO,
        stream_type=StreamType.HLS,
        path="http://test.invalid/expired.m3u8",
    )
    return audio, streamdetails, get_stream_details, opened_paths


@pytest.mark.asyncio
async def test_radio_stream_continues_on_fresh_stream_details_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A radio stream that fails mid-play asks its provider for a fresh url and plays on."""
    audio, streamdetails, get_stream_details, opened_paths = _radio_refresh_setup(
        monkeypatch, (b"first",), (b"second",)
    )
    stream = audio.get_media_stream(streamdetails, _make_pcm_format())

    chunks = [await anext(stream), await anext(stream)]
    await stream.aclose()

    assert chunks == [b"first", b"second"]
    get_stream_details.assert_awaited_once_with("s12345", MediaType.RADIO)
    assert opened_paths == [
        "http://test.invalid/expired.m3u8",
        "http://test.invalid/fresh-resolved.m3u8",
    ]
    assert streamdetails.path == "http://test.invalid/fresh-resolved.m3u8"
    assert streamdetails.stream_type == StreamType.HLS


@pytest.mark.asyncio
async def test_radio_stream_failing_before_audio_raises_without_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A radio stream that never played surfaces its error without asking the provider again."""
    audio, streamdetails, get_stream_details, opened_paths = _radio_refresh_setup(monkeypatch)

    with pytest.raises(AudioError):
        await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    get_stream_details.assert_not_awaited()
    assert opened_paths == ["http://test.invalid/expired.m3u8"]


@pytest.mark.asyncio
async def test_radio_stream_gives_up_once_refreshed_streams_keep_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A radio stream that keeps failing soon after starting raises once the budget is spent."""
    audio, streamdetails, get_stream_details, opened_paths = _radio_refresh_setup(
        monkeypatch, (b"first",)
    )

    with pytest.raises(AudioError):
        await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert get_stream_details.await_count == audio_mod.RADIO_MAX_FAILED_RESTARTS
    assert len(opened_paths) == audio_mod.RADIO_MAX_FAILED_RESTARTS + 1


@pytest.mark.asyncio
async def test_radio_stream_keeps_restarting_after_long_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A radio stream that fails only after long runs restarts beyond the budget."""
    pcm_format = _make_pcm_format()
    long_run = b"\0" * (audio_mod.RADIO_RESTART_MIN_PLAYTIME * pcm_format.pcm_sample_size)
    runs = [(long_run,)] * (audio_mod.RADIO_MAX_FAILED_RESTARTS + 2)
    audio, streamdetails, get_stream_details, _ = _radio_refresh_setup(monkeypatch, *runs)
    stream = audio.get_media_stream(streamdetails, pcm_format)

    chunks = [await anext(stream) for _ in runs]
    await stream.aclose()

    assert chunks == [long_run] * len(runs)
    assert get_stream_details.await_count == len(runs) - 1


@pytest.mark.asyncio
async def test_radio_stream_keeps_its_inband_titles_over_a_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A station restarted on fresh stream details keeps the titles of the buffer it fills."""
    audio, streamdetails, get_stream_details, _ = _radio_refresh_setup(
        monkeypatch, (b"first",), (b"second",)
    )
    # the provider takes the in-band title, also in its fresh stream details
    streamdetails.data = {STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY: True}
    get_stream_details.return_value.data = {STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY: True}
    buffer = MagicMock(spec=AudioBuffer, first_buffered_chunk=0, seconds_available=20)
    streamdetails.buffer = buffer
    record_inband_title(streamdetails, "Artist - Now")
    apply_heard_inband_title(streamdetails, 20)
    # the next title, read ahead of the listener
    buffer.seconds_available = 50
    record_inband_title(streamdetails, "Artist - Next")
    stream = audio.get_media_stream(streamdetails, _make_pcm_format())

    chunks = [await anext(stream), await anext(stream)]
    await stream.aclose()

    assert chunks == [b"first", b"second"]
    assert streamdetails.data.get(STREAMDETAILS_INBAND_TITLE_KEY) == "Artist - Now"
    assert not apply_heard_inband_title(streamdetails, 45)
    assert apply_heard_inband_title(streamdetails, 50)
    assert streamdetails.data.get(STREAMDETAILS_INBAND_TITLE_KEY) == "Artist - Next"


@pytest.mark.asyncio
async def test_radio_stream_keeps_its_station_title_over_a_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A title a station sends again after a restart on fresh stream details is not new."""
    audio, streamdetails, _, _ = _radio_refresh_setup(monkeypatch, (b"first",), (b"second",))
    mass = cast("MagicMock", audio.mass)
    streamdetails.queue_id = "queue1"
    metadata_block = b"StreamTitle='Artist - Now';"
    audio._radio._parse_icy_metadata(metadata_block, streamdetails)
    stream = audio.get_media_stream(streamdetails, _make_pcm_format())

    chunks = [await anext(stream), await anext(stream)]
    await stream.aclose()
    audio._radio._parse_icy_metadata(metadata_block, streamdetails)

    assert chunks == [b"first", b"second"]
    assert mass.player_queues.signal_update.call_count == 1


@pytest.mark.asyncio
async def test_hls_radio_input_reads_ahead_of_realtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """HLS radio is read at playback pace with a head start, and makes up a slow segment reload."""
    audio = _make_audio_controller()

    async def _get_source(_details: StreamDetails) -> tuple[str, int, float]:
        return "http://test.invalid/media.m3u8", 4, 20.0

    monkeypatch.setattr(audio._radio, "get_hls_radio_source", _get_source)
    streamdetails = StreamDetails(
        data={},
        provider="test_provider",
        item_id="station-1",
        audio_format=AudioFormat(content_type=ContentType.AAC),
        media_type=MediaType.RADIO,
        stream_type=StreamType.HLS,
        path="http://test.invalid/master.m3u8",
    )

    _, _, extra_input_args = await audio._resolve_media_stream_source(streamdetails, 0, [])

    assert streamdetails.data["hls_start_seconds"] == 20.0
    assert extra_input_args == [
        "-stream_loop",
        "-1",
        "-live_start_index",
        "-4",
        "-seg_max_retry",
        str(HLS_RADIO_SEGMENT_RETRIES),
        "-readrate",
        "1",
        "-readrate_initial_burst",
        str(HLS_RADIO_INPUT_BURST),
        "-readrate_catchup",
        str(HLS_RADIO_INPUT_CATCHUP),
    ]
    assert HLS_RADIO_INPUT_BURST < RADIO_BUFFER_SIZE


@pytest.mark.parametrize(
    ("declared", "delivered", "covers"),
    [
        (300, 300.0, True),
        (300, 299.0, True),  # a full playthrough that ends a little short
        (300, 296.9, False),  # a source that stopped well short
        (3600, 3590.0, True),  # the tolerance grows with a long item, up to its cap
        (3600, 3500.0, False),
        (36000, 35995.0, True),  # ten hours: the cap keeps the tolerance at ten seconds
        (36000, 35985.0, False),
        (60, 58.0, True),  # the two second floor
        (60, 57.5, False),
        (0, 10.0, True),  # no declared length: any delivery measures it
    ],
)
def test_delivered_media_covers_item(declared: int, delivered: float, covers: bool) -> None:
    """A delivered length stands in for the item's own within a small tolerance."""
    streamdetails = SimpleNamespace(duration=declared)

    assert delivered_media_covers_item(streamdetails, delivered) is covers  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("declared", "reported", "delivered", "covers"),
    [
        (3600, 3540, 3540.0, True),  # the source served all it reports
        (3600, 3540, 3530.0, True),  # ... within the tolerance of what it reports
        (3600, 3540, 3400.0, False),  # short of both the declared and the reported length
        (3600, 3600, 120.0, False),  # a source announcing everything, serving two minutes
        (3600, 4000, 3595.0, True),  # a reported length that is too high does not hide a full item
        (0, 3540, 10.0, False),  # no declared length: the source's own one counts
        (0, 3540, 3540.0, True),
    ],
)
def test_delivered_media_covers_item_the_source_reports(
    declared: int, reported: int, delivered: float, covers: bool
) -> None:
    """The length a source reports counts next to the declared one."""
    streamdetails = SimpleNamespace(duration=declared)

    assert (
        delivered_media_covers_item(streamdetails, delivered, reported)  # type: ignore[arg-type]
        is covers
    )


@pytest.mark.parametrize(
    ("declared", "delivered", "covers"),
    [
        (120, 120.0, True),
        (120, 121.0, True),  # a full playthrough that ends a little long
        (120, 211.0, False),  # a seek that was ignored: the resume position counted twice
        (3600, 3700.0, False),  # a seek that landed early delivers more than the item holds
    ],
)
def test_delivered_media_covers_a_resumed_item_only_up_to_its_length(
    declared: int, delivered: float, covers: bool
) -> None:
    """A resumed item's delivery that overshoots its length is not a measurement of it."""
    streamdetails = SimpleNamespace(duration=declared)

    assert (
        delivered_media_covers_item(streamdetails, delivered, resumed=True)  # type: ignore[arg-type]
        is covers
    )
    assert delivered_media_covers_item(streamdetails, delivered) is True  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("estimated", "delivered", "covers"),
    [
        (3540, 3000.0, True),  # an estimate off by an unknown header, played to its clean end
        (3540, 3100.0, True),
        (3540, 2000.0, False),  # far short of even an estimate: a source that stopped
        (3540, 10.0, False),
    ],
)
def test_delivered_media_covers_an_estimated_length_loosely(
    estimated: int, delivered: float, covers: bool
) -> None:
    """A length that ffmpeg only estimated is corrected by a playthrough that is near it."""
    streamdetails = SimpleNamespace(duration=estimated)

    assert (
        delivered_media_covers_item(
            streamdetails,  # type: ignore[arg-type]
            delivered,
            estimated,
            duration_estimated=True,
        )
        is covers
    )
    assert (
        delivered_media_covers_item(streamdetails, delivered, estimated)  # type: ignore[arg-type]
        is False
    )


@pytest.mark.parametrize(("estimated", "expected"), [(False, 215.48), (True, 215)])
def test_a_source_length_that_ffmpeg_estimated_is_taken_in_whole_seconds(
    estimated: bool, expected: float
) -> None:
    """An estimate is no precise length, so only a length ffmpeg read keeps its fraction."""
    streamdetails = SimpleNamespace(duration=0)
    ffmpeg_proc = SimpleNamespace(parsed_duration=215.48, duration_estimated=estimated)

    assert (
        take_source_length(streamdetails, ffmpeg_proc, approximate_seek=False)  # type: ignore[arg-type]
        is estimated
    )
    assert streamdetails.duration == expected
    assert float(streamdetails.duration).is_integer() is estimated


@pytest.mark.parametrize(
    ("media_type", "probed", "estimated", "expected"),
    [
        # the ads a host adds make the audio longer than the feed lists
        (MediaType.PODCAST_EPISODE, 834.5076, True, 834),
        (MediaType.PODCAST_EPISODE, 4058.1747, False, 4058.1747),
        # a source that reports less leaves the listed duration
        (MediaType.PODCAST_EPISODE, 763.82, False, 765),
        (MediaType.PODCAST_EPISODE, 765.4, True, 765),
        (MediaType.AUDIOBOOK, 834.5076, True, 765),
        (MediaType.TRACK, 834.5076, False, 765),
    ],
)
def test_an_episode_takes_the_length_of_its_source_when_that_is_longer(
    media_type: MediaType, probed: float, estimated: bool, expected: float
) -> None:
    """A podcast episode is as long as its audio, not as long as its feed lists."""
    streamdetails = SimpleNamespace(duration=765, media_type=media_type)
    ffmpeg_proc = SimpleNamespace(parsed_duration=probed, duration_estimated=estimated)

    taken_is_estimate = take_source_length(
        streamdetails,  # type: ignore[arg-type]
        ffmpeg_proc,  # type: ignore[arg-type]
        approximate_seek=False,
    )

    assert streamdetails.duration == expected
    assert taken_is_estimate is (estimated and expected != 765)


def test_a_measured_length_keeps_its_fraction() -> None:
    """The length of a full playthrough is stored in milliseconds."""
    streamdetails = SimpleNamespace(duration=215)
    queue_item = SimpleNamespace(duration=215)
    play_log_entry = SimpleNamespace(duration=215)

    apply_measured_duration(
        streamdetails,  # type: ignore[arg-type]
        215.48657,
        queue_item=queue_item,  # type: ignore[arg-type]
        play_log_entry=play_log_entry,  # type: ignore[arg-type]
    )

    assert streamdetails.duration == queue_item.duration == play_log_entry.duration == 215.487


@pytest.mark.parametrize(("estimated", "expected"), [(True, 120), (False, 150)])
@pytest.mark.asyncio
async def test_get_media_stream_corrects_a_length_only_that_ffmpeg_estimated(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
    estimated: bool,
    expected: int,
) -> None:
    """A playthrough near an estimated length measures it, one near an exact length does not."""
    streamdetails = _multi_part_streamdetails(duration=0)
    audio = _make_audio_controller()
    fake_stream, _ = _recording_multi_file_stream()
    monkeypatch.setattr(audio, "get_multi_file_stream", fake_stream)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 150)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration_estimated", estimated)

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert streamdetails.duration == expected


@pytest.mark.parametrize(("estimated", "expected"), [(True, 3600), (False, 120)])
@pytest.mark.asyncio
async def test_get_media_stream_does_not_take_an_estimated_source_length_as_the_items(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
    estimated: bool,
    expected: int,
) -> None:
    """A length that ffmpeg only guessed does not make a source that stops past it complete."""
    streamdetails = _multi_part_streamdetails()
    audio = _make_audio_controller()
    fake_stream, _ = _recording_multi_file_stream()
    monkeypatch.setattr(audio, "get_multi_file_stream", fake_stream)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 100)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration_estimated", estimated)

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert streamdetails.duration == expected


@pytest.mark.asyncio
async def test_get_media_stream_takes_an_estimated_source_length_the_playthrough_ends_on(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
) -> None:
    """A file that ends on the length ffmpeg estimated for it is shorter than declared."""
    streamdetails = _multi_part_streamdetails()
    audio = _make_audio_controller()
    fake_stream, _ = _recording_multi_file_stream()
    monkeypatch.setattr(audio, "get_multi_file_stream", fake_stream)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 120)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration_estimated", True)

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format()))

    assert streamdetails.duration == 120


@pytest.mark.parametrize(("estimated", "expected"), [(False, 3500), (True, 3600)])
@pytest.mark.asyncio
async def test_get_media_stream_takes_the_length_ffmpeg_reads_after_a_fast_seek(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
    estimated: bool,
    expected: int,
) -> None:
    """A resumed remote MP3 gets the file's own length where nothing measured can be trusted."""
    streamdetails = _seekable_streamdetails()
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 3500)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration_estimated", estimated)
    audio = _make_audio_controller()

    await _drain(audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=1800))

    assert streamdetails.duration == expected


@pytest.mark.parametrize(
    ("seek_position", "content_type"),
    [(0, ContentType.MP3), (60, ContentType.FLAC)],
    ids=["played_from_the_start", "seek_that_lands_exactly"],
)
@pytest.mark.asyncio
async def test_get_media_stream_keeps_the_declared_length_unless_the_seek_is_by_byte_offset(
    monkeypatch: pytest.MonkeyPatch,
    patch_two_minute_ffmpeg: type[_TwoMinuteFFMpeg],
    seek_position: int,
    content_type: ContentType,
) -> None:
    """The header length only stands in where a seek by byte offset leaves nothing to measure."""
    streamdetails = _seekable_streamdetails()
    streamdetails.audio_format = AudioFormat(content_type=content_type)
    monkeypatch.setattr(patch_two_minute_ffmpeg, "reported_duration", 3500)
    audio = _make_audio_controller()

    await _drain(
        audio.get_media_stream(streamdetails, _make_pcm_format(), seek_position=seek_position)
    )

    assert streamdetails.duration == 3600


@pytest.mark.asyncio
async def test_full_radio_station_error_from_ffmpeg_feeder_remains_typed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full radio station reported by the source survives the ffmpeg stage."""
    provider = _limited_provider()
    _FeederErrorFFMpeg.error = RadioStreamRefusedError(
        "http://radio.example.com/stream", "403 Too many clients connected"
    )
    monkeypatch.setattr(audio_mod, "FFMpeg", _FeederErrorFFMpeg)
    audio = _make_audio_controller()
    cast("MagicMock", audio.mass).get_provider.return_value = MagicMock()

    with pytest.raises(RadioStreamRefusedError):
        await _drain(
            audio.get_media_stream(
                _provider_http_streamdetails(provider),
                _make_pcm_format(),
            )
        )


@pytest.mark.asyncio
async def test_redundant_hls_radio_keeps_its_variant_on_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clean end of a redundant live stream reopens it with the same preference."""
    audio, details, refresh, _ = _radio_refresh_setup(monkeypatch)
    variant = "https://radio.example.com/b.m3u8"

    async def _run(current: StreamDetails, *_args: Any) -> AsyncGenerator[bytes]:
        if not refresh.await_count:
            current.data = {"hls_radio_variant": variant}
            yield b"first"
        else:
            assert current.data is not None
            assert current.data["hls_radio_variant"] == variant
            yield b"second"

    monkeypatch.setattr(audio, "_get_media_stream", _run)
    stream = audio.get_media_stream(details, _make_pcm_format())
    assert await anext(stream) == b"first"
    assert await anext(stream) == b"second"
    await stream.aclose()
    refresh.assert_awaited_once()
