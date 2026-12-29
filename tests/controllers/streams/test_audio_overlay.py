"""Tests for the audio overlay mixing in StreamsAudio."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat, ItemMapping
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.audio import (
    StreamsAudio,
    overlay_active,
    overlay_mixed_in,
)
from music_assistant.helpers.ffmpeg import LiveOverlay
from music_assistant.models.music_provider import MusicProvider, ProviderStreamLimitError

_PCM_FORMAT = AudioFormat(sample_rate=44100, bit_depth=16, channels=2)
_LIVE_FORMAT = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=48000, channels=1)
_MUSIC_CHUNKS = [b"chunk1", b"chunk2"]
_OVERLAY_URL = "http://ambient.example/rain.mp3"


def _make_streams_audio(provider: MagicMock | MusicProvider | None = None) -> StreamsAudio:
    """Build a StreamsAudio whose mass resolves the overlay provider to the given one."""
    mass = MagicMock()
    mass.get_provider = MagicMock(return_value=provider)
    return StreamsAudio(mass)


def _make_queue(
    *, enabled: bool = True, source: ItemMapping | None = None, volume: int = 100
) -> MagicMock:
    """Build a PlayerQueue double carrying just the overlay fields."""
    queue = MagicMock()
    queue.overlay_enabled = enabled
    queue.overlay_source = source
    queue.overlay_volume = volume
    return queue


def _make_queue_item(media_type: MediaType) -> MagicMock:
    """Build a QueueItem double carrying just the media type."""
    queue_item = MagicMock()
    queue_item.media_type = media_type
    return queue_item


class _OneStreamProvider(MusicProvider):
    """Provider of a live overlay that allows one stream at a time."""

    @property
    def max_concurrent_streams(self) -> int:
        """Return one stream."""
        return 1

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return the stream details of the overlay."""
        return _live_streamdetails(_LIVE_FORMAT)

    def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """Return the audio of the overlay."""
        return _music_stream()


def _make_source_mapping() -> ItemMapping:
    return ItemMapping(
        media_type=MediaType.SOUND_EFFECT,
        item_id="rain",
        provider="ambient",
        name="Rain",
    )


async def _music_stream() -> AsyncGenerator[bytes]:
    for chunk in _MUSIC_CHUNKS:
        yield chunk


# --- overlay_active ---


def test_overlay_active() -> None:
    """The overlay is only active when enabled AND a source is selected."""
    assert overlay_active(_make_queue(enabled=True, source=_make_source_mapping()))
    assert not overlay_active(_make_queue(enabled=True, source=None))
    assert not overlay_active(_make_queue(enabled=False, source=_make_source_mapping()))


# --- overlay_mixed_in ---


def test_overlay_mixed_in() -> None:
    """The flow stream always carries an active overlay, a per-item stream only for radio."""
    active = _make_queue(enabled=True, source=_make_source_mapping())
    radio = _make_queue_item(MediaType.RADIO)
    track = _make_queue_item(MediaType.TRACK)
    live_source = _make_queue_item(MediaType.AUDIO_SOURCE)
    assert overlay_mixed_in(active, track, flow_mode=True)
    assert overlay_mixed_in(active, radio, flow_mode=True)
    assert overlay_mixed_in(active, radio, flow_mode=False)
    assert not overlay_mixed_in(active, track, flow_mode=False)
    assert not overlay_mixed_in(active, live_source, flow_mode=False)
    inactive = _make_queue(enabled=False, source=_make_source_mapping())
    assert not overlay_mixed_in(inactive, track, flow_mode=True)
    assert not overlay_mixed_in(inactive, radio, flow_mode=False)


# --- get_overlay_mixed_stream ---


async def test_passthrough_when_provider_unavailable() -> None:
    """An unavailable overlay provider degrades to unmodified music playback."""
    audio = _make_streams_audio(provider=None)
    queue = _make_queue(source=_make_source_mapping())
    result = [
        chunk async for chunk in audio.get_overlay_mixed_stream(queue, _music_stream(), _PCM_FORMAT)
    ]
    assert result == _MUSIC_CHUNKS


async def test_passthrough_when_streamdetails_fail() -> None:
    """An error resolving the overlay source degrades to unmodified music playback."""
    provider = MagicMock()
    provider.get_stream_details = AsyncMock(side_effect=RuntimeError("boom"))
    audio = _make_streams_audio(provider=provider)
    queue = _make_queue(source=_make_source_mapping())
    result = [
        chunk async for chunk in audio.get_overlay_mixed_stream(queue, _music_stream(), _PCM_FORMAT)
    ]
    assert result == _MUSIC_CHUNKS


async def test_passthrough_when_stream_type_unsupported() -> None:
    """An overlay source with a non file/url stream type degrades to unmodified playback."""
    provider = MagicMock()
    provider.get_stream_details = AsyncMock(
        return_value=MagicMock(stream_type=StreamType.HLS, path=_OVERLAY_URL)
    )
    audio = _make_streams_audio(provider=provider)
    queue = _make_queue(source=_make_source_mapping())
    result = [
        chunk async for chunk in audio.get_overlay_mixed_stream(queue, _music_stream(), _PCM_FORMAT)
    ]
    assert result == _MUSIC_CHUNKS


async def test_passthrough_when_local_file_missing() -> None:
    """An overlay source pointing at a non-existing file degrades to unmodified playback."""
    provider = MagicMock()
    provider.get_stream_details = AsyncMock(
        return_value=MagicMock(stream_type=StreamType.LOCAL_FILE, path="/does/not/exist.wav")
    )
    audio = _make_streams_audio(provider=provider)
    queue = _make_queue(source=_make_source_mapping())
    result = [
        chunk async for chunk in audio.get_overlay_mixed_stream(queue, _music_stream(), _PCM_FORMAT)
    ]
    assert result == _MUSIC_CHUNKS


async def test_mixes_when_source_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    """A resolvable overlay source is handed to the ffmpeg mixer with the queue's volume."""
    provider = MagicMock()
    provider.get_stream_details = AsyncMock(
        return_value=MagicMock(stream_type=StreamType.HTTP, path=_OVERLAY_URL, verify_ssl=False)
    )
    audio = _make_streams_audio(provider=provider)
    queue = _make_queue(source=_make_source_mapping(), volume=55)

    mixer_kwargs: dict[str, Any] = {}

    async def _fake_mixer(**kwargs: Any) -> AsyncGenerator[bytes]:
        mixer_kwargs.update(kwargs)
        async for chunk in kwargs["audio_input"]:
            yield b"mixed:" + chunk

    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio.get_ffmpeg_overlay_stream", _fake_mixer
    )
    result = [
        chunk async for chunk in audio.get_overlay_mixed_stream(queue, _music_stream(), _PCM_FORMAT)
    ]
    assert result == [b"mixed:" + chunk for chunk in _MUSIC_CHUNKS]
    assert mixer_kwargs["overlay_input"] == _OVERLAY_URL
    assert mixer_kwargs["overlay_volume"] == 55
    assert mixer_kwargs["pcm_format"] is _PCM_FORMAT
    assert mixer_kwargs["verify_ssl"] is False


def _live_streamdetails(
    audio_format: AudioFormat, decoded_audio_format: AudioFormat | None = None
) -> StreamDetails:
    """Build the stream details of an overlay that the provider streams itself."""
    return StreamDetails(
        provider="ambient",
        item_id="rain",
        audio_format=audio_format,
        decoded_audio_format=decoded_audio_format,
        media_type=MediaType.SOUND_EFFECT,
        stream_type=StreamType.CUSTOM,
    )


async def test_mixes_a_live_overlay(monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider streams a live overlay itself, and knows for which queue it does so."""
    asked_for_queues: list[str | None] = []

    def _get_audio_stream(streamdetails: StreamDetails) -> AsyncGenerator[bytes]:
        asked_for_queues.append(streamdetails.queue_id)
        return _music_stream()

    provider = MagicMock(get_audio_stream=_get_audio_stream)
    provider.get_stream_details = AsyncMock(
        return_value=_live_streamdetails(
            AudioFormat(content_type=ContentType.MP3), decoded_audio_format=_LIVE_FORMAT
        )
    )
    audio = _make_streams_audio(provider=provider)
    queue = _make_queue(source=_make_source_mapping(), volume=55)
    queue.queue_id = "queue_1"

    mixer_kwargs: dict[str, Any] = {}

    async def _fake_mixer(**kwargs: Any) -> AsyncGenerator[bytes]:
        mixer_kwargs.update(kwargs)
        async for chunk in kwargs["audio_input"]:
            yield b"mixed:" + chunk

    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio.get_ffmpeg_overlay_stream", _fake_mixer
    )
    result = [
        chunk async for chunk in audio.get_overlay_mixed_stream(queue, _music_stream(), _PCM_FORMAT)
    ]
    assert result == [b"mixed:" + chunk for chunk in _MUSIC_CHUNKS]
    assert asked_for_queues == ["queue_1"]
    assert [chunk async for chunk in mixer_kwargs["overlay_input"].audio] == _MUSIC_CHUNKS
    assert mixer_kwargs["overlay_input"].audio_format is _LIVE_FORMAT
    assert mixer_kwargs["overlay_volume"] == 55


@pytest.mark.parametrize("content_type", [ContentType.MP3, ContentType.PCM])
async def test_passthrough_when_live_overlay_is_not_raw_pcm(
    content_type: ContentType, caplog: pytest.LogCaptureFixture
) -> None:
    """A live overlay that ffmpeg can not read as raw PCM degrades to unmodified playback."""
    provider = MagicMock()
    provider.get_stream_details = AsyncMock(
        return_value=_live_streamdetails(AudioFormat(content_type=content_type))
    )
    audio = _make_streams_audio(provider=provider)
    queue = _make_queue(source=_make_source_mapping())
    result = [
        chunk async for chunk in audio.get_overlay_mixed_stream(queue, _music_stream(), _PCM_FORMAT)
    ]
    assert result == _MUSIC_CHUNKS
    provider.get_audio_stream.assert_not_called()
    assert f"audio in {content_type} instead of raw PCM" in caplog.text


async def test_passthrough_when_live_overlay_fails_to_open() -> None:
    """A provider that refuses to stream its live overlay degrades to unmodified playback."""
    provider = MagicMock()
    provider.get_stream_details = AsyncMock(return_value=_live_streamdetails(_LIVE_FORMAT))
    provider.get_audio_stream.side_effect = RuntimeError("boom")
    audio = _make_streams_audio(provider=provider)
    queue = _make_queue(source=_make_source_mapping())
    result = [
        chunk async for chunk in audio.get_overlay_mixed_stream(queue, _music_stream(), _PCM_FORMAT)
    ]
    assert result == _MUSIC_CHUNKS


async def test_a_live_overlay_holds_a_stream_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """A live overlay counts as a stream of its provider for as long as it plays."""
    config = MagicMock(instance_id="ambient", get_value=lambda _key: "GLOBAL")
    provider = _OneStreamProvider(MagicMock(), MagicMock(domain="ambient"), config)
    audio = _make_streams_audio(provider=provider)
    overlays: list[LiveOverlay] = []

    async def _fake_mixer(**kwargs: Any) -> AsyncGenerator[bytes]:
        overlays.append(kwargs["overlay_input"])
        async for chunk in kwargs["audio_input"]:
            yield chunk

    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio.get_ffmpeg_overlay_stream", _fake_mixer
    )
    queue = _make_queue(source=_make_source_mapping())
    for _ in range(2):
        async for _chunk in audio.get_overlay_mixed_stream(queue, _music_stream(), _PCM_FORMAT):
            pass
    first, second = overlays

    assert await anext(first.audio) == _MUSIC_CHUNKS[0]
    with pytest.raises(ProviderStreamLimitError):
        await anext(second.audio)
    await first.audio.aclose()
    assert provider.has_available_stream_slot


async def test_closes_the_mixer_with_the_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mixer is closed, not left to the garbage collector, when the consumer stops."""
    provider = MagicMock()
    provider.get_stream_details = AsyncMock(
        return_value=MagicMock(stream_type=StreamType.HTTP, path=_OVERLAY_URL)
    )
    audio = _make_streams_audio(provider=provider)
    closed = False

    async def _fake_mixer(**_kwargs: Any) -> AsyncGenerator[bytes]:
        nonlocal closed
        try:
            yield b"mixed"
        finally:
            closed = True

    monkeypatch.setattr(
        "music_assistant.controllers.streams.audio.get_ffmpeg_overlay_stream", _fake_mixer
    )
    queue = _make_queue(source=_make_source_mapping())
    stream = audio.get_overlay_mixed_stream(queue, _music_stream(), _PCM_FORMAT)
    await anext(stream)
    await stream.aclose()
    assert closed
