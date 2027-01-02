"""Tests for the gain an item plays at with Automatic volume normalization."""

from __future__ import annotations

import asyncio
import gc
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from dataclasses import replace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import numpy as np
import pytest
from music_assistant_models.enums import ContentType, MediaType, VolumeNormalizationMode
from music_assistant_models.media_items import AudioFormat, ItemMapping, ProviderMapping, Track
from music_assistant_models.queue_item import QueueItemOrigin
from music_assistant_models.streamdetails import StreamDetails

import music_assistant.controllers.streams.audio as audio_mod
from music_assistant.constants import (
    ATTR_MIXED_IN,
    CONF_VALUE_DISABLED,
    CONF_VALUE_ENABLED,
    CONF_VOLUME_NORMALIZATION_FIXED_GAIN_RADIO,
    CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS,
    CONF_VOLUME_NORMALIZATION_RADIO,
    CONF_VOLUME_NORMALIZATION_TRACKS,
)
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_analysis import (
    RelatedLoudness,
    RelatedLoudnessBasis,
)
from music_assistant.controllers.streams.constants import (
    LOUDNESS_ESTIMATE_WAIT_SECONDS,
    BufferMode,
)
from music_assistant.controllers.streams.controller import (
    _volume_normalization_preference_options as audio_controller_options,
)
from music_assistant.controllers.streams.item_gain import GainStage, ItemGains
from music_assistant.models.audio_analysis import AudioAnalysisData

PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_F32LE,
    codec_type=ContentType.PCM_F32LE,
    sample_rate=44100,
    bit_depth=32,
    channels=2,
)
LIMITER = "alimiter=limit=-2.0dB:level=false:asc=true:latency=true"
TARGET_LOUDNESS = -14.0
QUEUE_ID = "player_a"
FIXED_GAIN_TRACKS = -6.0
FIXED_GAIN_RADIO = -3.5
# the album of the item measures -10 LUFS: -14 - (-10) = -4 dB
RELATED = RelatedLoudness(-10.0, RelatedLoudnessBasis.ALBUM, 9)
ALBUM = ItemMapping(media_type=MediaType.ALBUM, item_id="album_a", provider="library", name="A")
OTHER_ALBUM = ItemMapping(
    media_type=MediaType.ALBUM, item_id="album_b", provider="library", name="B"
)
ALBUM_TRACKS = [
    Track(
        item_id="track_a",
        provider="library",
        name="A",
        provider_mappings={
            ProviderMapping(
                item_id="track_a",
                provider_domain="filesystem_local",
                provider_instance="filesystem_local--a",
            )
        },
    )
]
# the whole album, from the values of its tracks: -14 - (-12) = -2 dB
ALBUM_LOUDNESS = -12.0


class _Harness:
    """StreamsAudio with its buffer, config and analysis mocked out."""

    def __init__(self, controller: StreamsAudio) -> None:
        self.controller = controller
        self.mass = cast("MagicMock", controller.mass)
        self.filter_params: list[str] = []
        self.gain_stage: GainStage | None = None
        self.preference = VolumeNormalizationMode.FALLBACK_DYNAMIC
        # runs while the buffer gets ready, with the stream details of the item
        self.while_buffering: Callable[[StreamDetails], None] | None = None
        # runs when the stream starts reading its buffer
        self.while_streaming: Callable[[], Awaitable[None]] | None = None
        self.related = AsyncMock(return_value=RELATED)
        self.mass.streams.audio_analysis.get_related_loudness = self.related
        self.album_loudness = AsyncMock(return_value=ALBUM_LOUDNESS)
        self.mass.streams.audio_analysis.get_album_loudness = self.album_loudness
        self.mass.streams.audio_analysis.get_audio_analysis = AsyncMock(return_value=None)
        self.mass.streams.source_normalizes_audio.return_value = False
        self.mass.streams.get_config_value.side_effect = self._config_value
        self.mass.config.get_effective_player_queue_config_value.return_value = CONF_VALUE_ENABLED
        self.mass.player_queues.queue_data_or_none.return_value = None
        # the items of the queue, as index_by_id and get_item see them
        self.queue: list[MagicMock] = []
        self.mass.player_queues.index_by_id.side_effect = self._index_by_id
        self.mass.player_queues.get_item.side_effect = self._get_item
        # an unknown player has no DSP, so a positive gain gets the limiter
        self.mass.players.get_player.return_value = None

    def _config_value(self, key: str, **_kwargs: Any) -> Any:
        return {
            CONF_VOLUME_NORMALIZATION_TRACKS: self.preference.value,
            CONF_VOLUME_NORMALIZATION_RADIO: self.preference.value,
            CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS: FIXED_GAIN_TRACKS,
            CONF_VOLUME_NORMALIZATION_FIXED_GAIN_RADIO: FIXED_GAIN_RADIO,
        }[key]

    def _index_by_id(self, queue_id: str, queue_item_id: str) -> int | None:
        if queue_id != QUEUE_ID:
            return None
        return next(
            (i for i, item in enumerate(self.queue) if item.queue_item_id == queue_item_id), None
        )

    def _get_item(self, queue_id: str, index: int) -> MagicMock | None:
        # as the queue controller does: a negative index counts from the end
        if queue_id != QUEUE_ID or len(self.queue) <= index:
            return None
        return self.queue[index]

    def item(
        self, media_type: MediaType = MediaType.TRACK, loudness: float | None = None
    ) -> MagicMock:
        """Return a queue item with stream details resolved as get_stream_details does."""
        queue_item = MagicMock(userid=None)
        queue_item.media_type = media_type
        queue_item.streamdetails = self.stream_details(media_type, loudness)
        queue_item.name = "Item A"
        return queue_item

    def album_item(self, loudness: float | None = None) -> MagicMock:
        """Return the only item of the queue, played from an album, resolved for streaming."""
        queue_item = _played_from(self.item(loudness=loudness), ALBUM_TRACKS[0], ALBUM)
        self.queue = [queue_item]
        streamdetails = queue_item.streamdetails
        streamdetails.prefer_album_loudness = True
        streamdetails.volume_normalization_mode = self.controller._resolve_normalization_mode(
            streamdetails, QUEUE_ID
        )
        return queue_item

    def stream_details(
        self,
        media_type: MediaType = MediaType.TRACK,
        loudness: float | None = None,
        provider: str = "test_provider",
    ) -> StreamDetails:
        """Return stream details resolved as get_stream_details does."""
        streamdetails = StreamDetails(
            provider=provider,
            item_id="item_a",
            audio_format=PCM_FORMAT,
            media_type=media_type,
        )
        streamdetails.queue_id = QUEUE_ID
        streamdetails.target_loudness = TARGET_LOUDNESS
        streamdetails.loudness = loudness
        streamdetails.volume_normalization_mode = self.controller._resolve_normalization_mode(
            streamdetails, QUEUE_ID
        )
        return streamdetails

    def estimated_gain(self, queue_item: MagicMock) -> float:
        """Return the start gain of an item that plays on an estimate, through the gain stage."""
        assert self.gain_stage is not None
        item_gain = self.controller.item_gains.get(queue_item.streamdetails)
        assert item_gain is not None
        return item_gain.start_gain

    async def source_loudness(self, queue_item: MagicMock) -> float | None:
        """Return the loudness the audio of an item is taken to have."""
        return await self.controller.get_source_loudness(queue_item.streamdetails)

    async def stream_filters(self, queue_item: MagicMock) -> list[str]:
        """Stream a queue item and return the filter chain applied to its buffer."""
        async for _ in self.controller.get_queue_item_stream(queue_item, PCM_FORMAT):
            pass
        return self.filter_params


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> _Harness:
    """Build the harness around a StreamsAudio with a mocked mass."""
    test_harness = _Harness(StreamsAudio(MagicMock()))

    class _FakeBuffer:
        """AudioBuffer test double: records the filter_params, yields no audio."""

        has_error = False
        pcm_format = PCM_FORMAT
        mode = BufferMode.SEEKABLE

        @classmethod
        async def get_buffer(cls, **kwargs: Any) -> _FakeBuffer:
            if test_harness.while_buffering is not None:
                test_harness.while_buffering(kwargs["streamdetails"])
            return cls()

        async def get_stream(
            self,
            output_format: AudioFormat,
            seek_position_ms: int = 0,
            filter_params: list[str] | None = None,
            exact_seek: bool = False,
            gain_stage: GainStage | None = None,
            channel_conform: bool = True,
            lead_in: object = None,
            start_on_lead_in: bool = True,
            filter_gain: float = 0.0,
            playing: object = None,
        ) -> AsyncGenerator[bytes]:
            del output_format, seek_position_ms, exact_seek, channel_conform
            del lead_in, start_on_lead_in, filter_gain, playing
            test_harness.filter_params = filter_params or []
            test_harness.gain_stage = gain_stage
            if test_harness.while_streaming is not None:
                await test_harness.while_streaming()
            empty: tuple[bytes, ...] = ()
            for chunk in empty:
                yield chunk

    monkeypatch.setattr(audio_mod, "AudioBuffer", _FakeBuffer)
    return test_harness


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preference", "loudness", "expected"),
    [
        pytest.param(
            VolumeNormalizationMode.FALLBACK_DYNAMIC, -20.0, ["volume=6.0dB", LIMITER], id="quiet"
        ),
        pytest.param(VolumeNormalizationMode.FALLBACK_DYNAMIC, -9.0, ["volume=-5.0dB"], id="loud"),
        # a stored Dynamic is Automatic
        pytest.param(VolumeNormalizationMode.DYNAMIC, -9.0, ["volume=-5.0dB"], id="dynamic"),
    ],
)
async def test_an_item_with_its_own_loudness_plays_at_its_measured_gain(
    harness: _Harness,
    preference: VolumeNormalizationMode,
    loudness: float,
    expected: list[str],
) -> None:
    """An item with a loudness value of its own keeps the static measured gain path."""
    harness.preference = preference
    queue_item = harness.item(loudness=loudness)

    assert await harness.stream_filters(queue_item) == expected
    assert (
        queue_item.streamdetails.volume_normalization_mode
        == VolumeNormalizationMode.MEASUREMENT_ONLY
    )
    assert queue_item.streamdetails.volume_normalization_gain_correct == float(
        expected[0].removeprefix("volume=").removesuffix("dB")
    )
    harness.related.assert_not_awaited()
    assert harness.controller.item_gains.get(queue_item.streamdetails) is None
    assert harness.gain_stage is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("related", "dsp", "expected"),
    [
        pytest.param(-10.0, False, [LIMITER], id="lowered"),
        pytest.param(-21.0, False, [LIMITER], id="raised"),
        # a player's DSP owns the limiting
        pytest.param(-10.0, True, [], id="lowered, a dsp runs"),
    ],
)
async def test_an_item_on_an_estimate_always_plays_through_the_limiter(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    related: float,
    dsp: bool,
    expected: list[str],
) -> None:
    """Its gain can still be corrected upwards, so its streams carry the limiter from the start."""
    monkeypatch.setattr(harness.controller, "_is_dsp_active_for_queue", lambda _queue_id: dsp)
    harness.related.return_value = RelatedLoudness(related, RelatedLoudnessBasis.ALBUM, 3)

    assert await harness.stream_filters(harness.item()) == expected
    assert harness.gain_stage is not None


@pytest.mark.asyncio
async def test_an_item_that_starts_low_is_corrected_above_zero_through_the_limiter(
    harness: _Harness,
) -> None:
    """An item that starts at -6 dB and measures quiet is raised past 0 dB, always limited."""
    harness.related.return_value = RelatedLoudness(-8.0, RelatedLoudnessBasis.ALBUM, 3)
    harness.mass.streams.audio_analysis.get_running_loudness.return_value = None
    queue_item = harness.item()
    assert await harness.stream_filters(queue_item) == [LIMITER]
    assert harness.gain_stage is not None
    item_gain = harness.controller.item_gains.get(queue_item.streamdetails)
    assert item_gain is not None
    assert item_gain.start_gain == -6.0

    # the whole item measures -20 LUFS: -14 - (-20) = +6 dB
    queue_item.streamdetails.loudness = -20.0
    harness.gain_stage.apply(0, bytes(PCM_FORMAT.pcm_sample_size))

    assert item_gain.gain_at(200) == 6.0
    # a later stream of the item, a seek for instance, plays through the limiter as well
    assert await harness.stream_filters(queue_item) == [LIMITER]


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_the_item_is_corrected_once_it_is_measured(harness: _Harness) -> None:
    """The gain stage moves the gain to the measured one once the whole item is measured."""
    queue_item = harness.item()
    await harness.stream_filters(queue_item)
    assert harness.gain_stage is not None
    item_gain = harness.controller.item_gains.get(queue_item.streamdetails)
    assert item_gain is not None
    harness.mass.streams.audio_analysis.get_running_loudness.return_value = None
    chunk = bytes(PCM_FORMAT.pcm_sample_size)

    harness.gain_stage.apply(0, chunk)
    assert not item_gain.corrected
    # the measurement of the whole item lands: -14 - (-8) = -6 dB
    queue_item.streamdetails.loudness = -8.0
    harness.gain_stage.apply(1, chunk)

    assert item_gain.correction is not None
    assert (item_gain.correction.start, item_gain.correction.gain) == (1.0, -6.0)
    assert item_gain.gain_at(1) == -4.0


@pytest.mark.asyncio
async def test_a_measured_item_is_never_corrected(harness: _Harness) -> None:
    """An item with a loudness value of its own has no gain stage that could correct it."""
    queue_item = harness.item(loudness=-8.0)

    assert await harness.stream_filters(queue_item) == ["volume=-6.0dB"]
    assert harness.gain_stage is None


@pytest.mark.asyncio
async def test_an_item_that_prefers_its_album_loudness_plays_at_the_album_gain(
    harness: _Harness,
) -> None:
    """An item that prefers its album loudness plays at the gain of its album, not its own."""
    queue_item = harness.item(loudness=-20.0)
    queue_item.streamdetails.loudness_album = -10.0
    queue_item.streamdetails.prefer_album_loudness = True

    # -14 - (-10) = -4 dB, where the item's own -20 LUFS would give +6 dB
    assert await harness.stream_filters(queue_item) == ["volume=-4.0dB"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_a_buffer_the_gain_stage_can_not_read_plays_the_estimate_as_a_volume_filter(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a gain stage, an item on an estimate plays at its start gain through ffmpeg."""
    f64_format = AudioFormat(
        content_type=ContentType.PCM_F64LE,
        codec_type=ContentType.PCM_F64LE,
        sample_rate=44100,
        bit_depth=64,
        channels=2,
    )
    monkeypatch.setattr(f"{audio_mod.__name__}.AudioBuffer.pcm_format", f64_format)

    assert await harness.stream_filters(harness.item()) == ["volume=-4.0dB"]
    assert harness.gain_stage is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_a_stream_that_starts_during_a_correction_starts_at_the_gain_there(
    harness: _Harness,
) -> None:
    """A seek into a correction that is under way plays from the gain at the seek position."""
    queue_item = harness.item()
    await harness.stream_filters(queue_item)
    item_gain = harness.controller.item_gains.get(queue_item.streamdetails)
    assert item_gain is not None
    # from -4 dB to +2 dB from the start, at 0.2 dB per second
    assert item_gain.correct(2.0)

    async for _ in harness.controller.get_queue_item_stream(
        queue_item, PCM_FORMAT, seek_position=10
    ):
        pass

    assert queue_item.streamdetails.volume_normalization_gain_correct == -2.0


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_a_new_rolling_buffer_plays_on_at_the_gain_the_item_reached(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rolling buffer counts from its own start, so a new one starts at the gain reached."""
    monkeypatch.setattr(f"{audio_mod.__name__}.AudioBuffer.mode", BufferMode.ROLLING)
    queue_item = harness.item()
    await harness.stream_filters(queue_item)
    item_gain = harness.controller.item_gains.get(queue_item.streamdetails)
    assert item_gain is not None
    # from -4 dB to +2 dB from the start, at 0.2 dB per second, and read up to 10 s
    assert item_gain.correct(2.0)
    item_gain.mark_served(9)

    await harness.stream_filters(queue_item)

    assert queue_item.streamdetails.volume_normalization_gain_correct == -2.0
    assert item_gain.start_gain == -2.0


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_an_item_without_loudness_starts_at_the_estimate_of_related_audio(
    harness: _Harness,
) -> None:
    """Without a value of its own an item plays at one gain from the loudness of related audio."""
    queue_item = harness.item()

    assert await harness.stream_filters(queue_item) == [LIMITER]
    assert queue_item.streamdetails.volume_normalization_mode == VolumeNormalizationMode.DYNAMIC
    assert queue_item.streamdetails.volume_normalization_gain_correct == -4.0
    assert harness.estimated_gain(queue_item) == -4.0
    harness.related.assert_awaited_once_with(queue_item.streamdetails, queue_item.media_item)


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_a_positive_estimated_gain_is_limited(harness: _Harness) -> None:
    """A gain from an estimate that raises the level gets the limiter after it."""
    harness.related.return_value = RelatedLoudness(-21.0, RelatedLoudnessBasis.ARTIST, 30)

    queue_item = harness.item()

    assert await harness.stream_filters(queue_item) == [LIMITER]
    assert harness.estimated_gain(queue_item) == 7.0
    assert await harness.source_loudness(queue_item) == -21.0
    # a value of its own takes the place of the estimate
    queue_item.streamdetails.loudness = -20.0
    assert await harness.source_loudness(queue_item) == -20.0
    # and says nothing of audio that its source brought to another level
    harness.mass.streams.source_normalizes_audio.return_value = True
    assert await harness.source_loudness(queue_item) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("media_type", "expected_gain"),
    [
        pytest.param(MediaType.TRACK, FIXED_GAIN_TRACKS, id="track"),
        pytest.param(MediaType.PODCAST_EPISODE, FIXED_GAIN_TRACKS, id="episode"),
        pytest.param(MediaType.AUDIOBOOK, FIXED_GAIN_TRACKS, id="audiobook"),
        pytest.param(MediaType.RADIO, FIXED_GAIN_RADIO, id="radio"),
    ],
)
@pytest.mark.parametrize("lookup", ["nothing related", "lookup fails"])
async def test_an_item_without_any_estimate_plays_at_the_fixed_gain(
    harness: _Harness, media_type: MediaType, expected_gain: float, lookup: str
) -> None:
    """With nothing to estimate from, an item plays at the fixed gain of its media type."""
    if lookup == "nothing related":
        harness.related.return_value = None
    else:
        harness.related.side_effect = RuntimeError("database gone")

    queue_item = harness.item(media_type)

    assert await harness.stream_filters(queue_item) == [LIMITER]
    assert harness.estimated_gain(queue_item) == expected_gain
    assert await harness.source_loudness(queue_item) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("media_type", "expected_gain"),
    [
        pytest.param(MediaType.TRACK, FIXED_GAIN_TRACKS, id="track"),
        pytest.param(MediaType.PODCAST_EPISODE, FIXED_GAIN_TRACKS, id="episode"),
        pytest.param(MediaType.AUDIOBOOK, FIXED_GAIN_TRACKS, id="audiobook"),
        pytest.param(MediaType.RADIO, FIXED_GAIN_RADIO, id="radio"),
    ],
)
async def test_fixed_gain_is_the_tracks_gain_for_everything_but_radio(
    harness: _Harness, media_type: MediaType, expected_gain: float
) -> None:
    """The Fixed gain method reads the radio gain for radio and the tracks gain otherwise."""
    harness.preference = VolumeNormalizationMode.FIXED_GAIN

    assert await harness.stream_filters(harness.item(media_type)) == [f"volume={expected_gain}dB"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_an_item_keeps_its_gain_when_it_is_measured_while_it_plays(
    harness: _Harness,
) -> None:
    """A seek, a resume or the body after a fade plays at the gain the item started at."""
    queue_item = harness.item()
    await harness.stream_filters(queue_item)
    assert harness.estimated_gain(queue_item) == -4.0

    # the measurement of the whole item finishes, and the item is resolved and streamed again
    streamdetails = queue_item.streamdetails
    streamdetails.loudness = -20.0
    streamdetails.volume_normalization_mode = harness.controller._resolve_normalization_mode(
        streamdetails, QUEUE_ID
    )

    assert streamdetails.volume_normalization_mode == VolumeNormalizationMode.DYNAMIC
    assert await harness.stream_filters(queue_item) == [LIMITER]
    assert harness.gain_stage is not None
    assert harness.estimated_gain(queue_item) == -4.0
    harness.related.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_a_kept_gain_gives_way_to_another_method(harness: _Harness) -> None:
    """A method picked while the item plays is applied to its next stream."""
    queue_item = harness.item()
    await harness.stream_filters(queue_item)
    assert harness.estimated_gain(queue_item) == -4.0

    harness.preference = VolumeNormalizationMode.FIXED_GAIN

    assert await harness.stream_filters(queue_item) == [f"volume={FIXED_GAIN_TRACKS}dB"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
@pytest.mark.parametrize(
    ("running", "expected_gain"),
    [
        # -14 - (-20) = +6 dB
        pytest.param((-20.0, 45.0), 6.0, id="quieter today"),
        # -14 - (-6) = -8 dB
        pytest.param((-6.0, 45.0), -8.0, id="louder today"),
    ],
)
async def test_a_station_under_automatic_starts_at_its_last_measurement_and_is_corrected(
    harness: _Harness, running: tuple[float, float], expected_gain: float
) -> None:
    """A station's stored loudness is only where its gain starts, so this play can correct it."""
    harness.mass.streams.audio_analysis.get_audio_analysis.return_value = AudioAnalysisData(
        loudness_integrated=-10.0
    )
    harness.related.return_value = RelatedLoudness(-10.0, RelatedLoudnessBasis.STATION, 1)
    queue_item = harness.item(MediaType.RADIO)

    assert await harness.stream_filters(queue_item) == [LIMITER]
    streamdetails = queue_item.streamdetails
    assert streamdetails.volume_normalization_mode == VolumeNormalizationMode.DYNAMIC
    assert streamdetails.loudness is None
    assert harness.estimated_gain(queue_item) == -4.0

    harness.mass.streams.audio_analysis.get_running_loudness.return_value = running
    assert harness.gain_stage is not None
    harness.gain_stage.apply(0, bytes(PCM_FORMAT.pcm_sample_size))

    item_gain = harness.controller.item_gains.get(streamdetails)
    assert item_gain is not None
    assert item_gain.correction is not None
    assert item_gain.correction.gain == expected_gain


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("media_type", "preference"),
    [
        pytest.param(
            MediaType.RADIO, VolumeNormalizationMode.MEASUREMENT_ONLY, id="station, measured"
        ),
        pytest.param(
            MediaType.RADIO, VolumeNormalizationMode.FALLBACK_FIXED_GAIN, id="station, fallback"
        ),
        pytest.param(MediaType.TRACK, VolumeNormalizationMode.FALLBACK_DYNAMIC, id="track"),
    ],
)
async def test_a_stored_loudness_is_the_value_of_the_item_itself(
    harness: _Harness, media_type: MediaType, preference: VolumeNormalizationMode
) -> None:
    """Apart from a station under Automatic, a stored loudness is applied as the item's own."""
    harness.preference = preference
    harness.mass.streams.audio_analysis.get_audio_analysis.return_value = AudioAnalysisData(
        loudness_integrated=-10.0
    )
    queue_item = harness.item(media_type)

    assert await harness.stream_filters(queue_item) == ["volume=-4.0dB"]
    assert (
        queue_item.streamdetails.volume_normalization_mode
        == VolumeNormalizationMode.MEASUREMENT_ONLY
    )
    assert queue_item.streamdetails.loudness == -10.0
    harness.related.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_measurement_that_finishes_while_the_buffer_gets_ready_is_used(
    harness: _Harness,
) -> None:
    """A measurement that finished ahead in the buffer wins over the estimate."""

    def _measured(streamdetails: StreamDetails) -> None:
        streamdetails.loudness = -20.0

    harness.while_buffering = _measured
    queue_item = harness.item()

    assert await harness.stream_filters(queue_item) == ["volume=6.0dB", LIMITER]
    assert (
        queue_item.streamdetails.volume_normalization_mode
        == VolumeNormalizationMode.MEASUREMENT_ONLY
    )
    assert harness.controller.item_gains.get(queue_item.streamdetails) is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_a_lookup_that_does_not_answer_does_not_hold_up_the_first_audio(
    harness: _Harness,
) -> None:
    """Without an estimate within the bound, the item starts at the fixed gain."""
    never = asyncio.Event()

    async def _hangs(*_args: Any) -> RelatedLoudness:
        await never.wait()
        return RELATED

    harness.related.side_effect = _hangs
    # measured on the loop's clock, which only the waits of the code move
    loop = asyncio.get_running_loop()
    started = loop.time()
    queue_item = harness.item()

    await harness.stream_filters(queue_item)
    assert harness.estimated_gain(queue_item) == FIXED_GAIN_TRACKS
    assert loop.time() - started < LOUDNESS_ESTIMATE_WAIT_SECONDS + 0.2


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_a_lookup_that_answers_within_the_bound_after_the_buffer_is_ready_is_used(
    harness: _Harness,
) -> None:
    """An estimate that lands shortly after the buffer got ready still sets the gain."""

    async def _slow(*_args: Any) -> RelatedLoudness:
        await asyncio.sleep(LOUDNESS_ESTIMATE_WAIT_SECONDS / 2)
        return RELATED

    harness.related.side_effect = _slow
    queue_item = harness.item()

    await harness.stream_filters(queue_item)
    assert harness.estimated_gain(queue_item) == -4.0


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_the_estimate_is_for_the_copy_that_supplies_the_audio(harness: _Harness) -> None:
    """A copy of the item chosen while the buffer gets ready gets an estimate of its own."""
    queue_item = harness.item()
    original = queue_item.streamdetails
    other = harness.stream_details(provider="other_provider")

    async def _by_copy(streamdetails: StreamDetails, *_args: Any) -> RelatedLoudness:
        # the other copy is louder: -14 - (-12) = -2 dB
        if streamdetails is other:
            return RelatedLoudness(-12.0, RelatedLoudnessBasis.PROVIDER, 40)
        return RELATED

    harness.related.side_effect = _by_copy

    def _reselect(_streamdetails: StreamDetails) -> None:
        queue_item.streamdetails = other

    harness.while_buffering = _reselect

    await harness.stream_filters(queue_item)
    assert harness.estimated_gain(queue_item) == -2.0
    assert harness.controller.item_gains.get(other) is not None
    assert harness.controller.item_gains.get(original) is None


def _never_answers(cancelled: asyncio.Event) -> Callable[..., Coroutine[Any, Any, None]]:
    """Return a lookup that never answers and sets the given event when it is cancelled."""

    async def _lookup(*_args: Any) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    return _lookup


def _running_tasks() -> list[asyncio.Task[Any]]:
    """Return the tasks, other than the current one, that have not finished."""
    current = asyncio.current_task()
    return [task for task in asyncio.all_tasks() if task is not current and not task.done()]


def _track(item_id: str) -> Track:
    """Return a library track."""
    return Track(item_id=item_id, provider="library", name=item_id, provider_mappings=set())


def _played_from(
    queue_item: MagicMock, track: Track, album: ItemMapping, mixed_in: bool = False
) -> MagicMock:
    """Make a queue item one of the track, played from the album or mixed in from it."""
    queue_item.queue_id = QUEUE_ID
    queue_item.queue_item_id = uuid4().hex
    queue_item.media_item = track
    queue_item.origin = QueueItemOrigin(container=album)
    queue_item.extra_attributes = {ATTR_MIXED_IN: True} if mixed_in else {}
    return queue_item


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preference", "loudness"),
    [
        pytest.param(VolumeNormalizationMode.FALLBACK_DYNAMIC, None, id="automatic"),
        pytest.param(VolumeNormalizationMode.FALLBACK_DYNAMIC, -20.0, id="automatic, measured"),
        pytest.param(VolumeNormalizationMode.MEASUREMENT_ONLY, None, id="measured loudness"),
        pytest.param(
            VolumeNormalizationMode.MEASUREMENT_ONLY, -20.0, id="measured loudness, measured"
        ),
        pytest.param(VolumeNormalizationMode.FALLBACK_FIXED_GAIN, None, id="fallback fixed gain"),
    ],
)
async def test_a_track_of_an_album_plays_at_the_loudness_of_the_album(
    harness: _Harness, preference: VolumeNormalizationMode, loudness: float | None
) -> None:
    """The album's loudness from the values of its tracks sets the gain of each of them."""
    harness.preference = preference
    queue_item = harness.album_item(loudness)

    assert await harness.stream_filters(queue_item) == ["volume=-2.0dB"]
    streamdetails = queue_item.streamdetails
    assert streamdetails.volume_normalization_mode == VolumeNormalizationMode.MEASUREMENT_ONLY
    assert streamdetails.loudness_album == ALBUM_LOUDNESS
    assert streamdetails.volume_normalization_gain_correct == -2.0
    assert harness.controller.item_gains.get(streamdetails) is None
    harness.album_loudness.assert_awaited_once_with(ALBUM_TRACKS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queue", "expected"),
    [
        # * marks the item that plays, b an item of another album, ~ an item a mix picked
        pytest.param(["a1", "*a2", "a3"], ["a1", "a2", "a3"], id="on both sides"),
        pytest.param(
            ["a4", "b1", "a1", "*a2", "a3", "b2", "a4"],
            ["a1", "a2", "a3"],
            id="another album ends it",
        ),
        pytest.param(
            ["a3", "~a4", "a1", "*a2", "~a3", "a4"], ["a1", "a2"], id="a mixed-in item ends it"
        ),
        pytest.param(["*a1", "a2", "b1", "a3"], ["a1", "a2"], id="the start of the queue ends it"),
        pytest.param(["a1", "a2", "a1", "*a2"], ["a1", "a2"], id="an album enqueued twice"),
    ],
)
async def test_the_loudness_of_an_album_is_worked_out_from_what_the_queue_plays_of_it(
    harness: _Harness, queue: list[str], expected: list[str]
) -> None:
    """The album's value comes from the run of queue items around the track played from it."""
    queue_item = harness.album_item()

    def _entry(name: str) -> MagicMock:
        if name.startswith("*"):
            return _played_from(queue_item, _track(name[1:]), ALBUM)
        album = OTHER_ALBUM if name.startswith("b") else ALBUM
        entry = _played_from(MagicMock(), _track(name.lstrip("~")), album, name.startswith("~"))
        entry.streamdetails = None
        return entry

    harness.queue = [_entry(name) for name in queue]

    assert await harness.stream_filters(queue_item) == ["volume=-2.0dB"]
    harness.album_loudness.assert_awaited_once()
    tracks = harness.album_loudness.await_args_list[0].args[0]
    assert sorted(track.item_id for track in tracks) == expected
    # the queue alone tells what plays of the album
    assert harness.mass.music.albums.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preference",
    [
        pytest.param(VolumeNormalizationMode.FALLBACK_DYNAMIC, id="automatic"),
        pytest.param(VolumeNormalizationMode.MEASUREMENT_ONLY, id="measured loudness"),
        pytest.param(VolumeNormalizationMode.FALLBACK_FIXED_GAIN, id="fallback fixed gain"),
    ],
)
async def test_an_album_run_that_started_without_its_loudness_plays_on_without_it(
    harness: _Harness, preference: VolumeNormalizationMode
) -> None:
    """The album's value, known once its earlier tracks are measured, waits for the next play."""
    harness.preference = preference
    previous = harness.album_item()
    queue_item = harness.album_item()
    harness.queue = [previous, queue_item]
    harness.album_loudness.return_value = None
    started_with = await harness.stream_filters(previous)
    harness.album_loudness.return_value = ALBUM_LOUDNESS

    assert await harness.stream_filters(queue_item) == started_with
    assert queue_item.streamdetails.loudness_album is None
    harness.album_loudness.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("album", "previous_plays", "previous_loudness_album"),
    [
        pytest.param(ALBUM, True, ALBUM_LOUDNESS, id="it started with the album's value"),
        pytest.param(ALBUM, False, None, id="it was skipped before it started"),
        pytest.param(OTHER_ALBUM, True, None, id="it is of another album"),
    ],
)
async def test_a_track_plays_at_the_loudness_of_its_album_after_an_item_that_did_not_hold_it_back(
    harness: _Harness,
    album: ItemMapping,
    previous_plays: bool,
    previous_loudness_album: float | None,
) -> None:
    """Only an item of the run before it that started without the album's value holds it back."""
    harness.preference = VolumeNormalizationMode.MEASUREMENT_ONLY
    previous = _played_from(harness.album_item(), _track("a0"), album)
    queue_item = harness.album_item()
    harness.queue = [previous, queue_item]
    harness.album_loudness.return_value = previous_loudness_album
    if previous_plays:
        await harness.stream_filters(previous)
    harness.album_loudness.return_value = ALBUM_LOUDNESS

    assert await harness.stream_filters(queue_item) == ["volume=-2.0dB"]
    assert queue_item.streamdetails.loudness_album == ALBUM_LOUDNESS


@pytest.mark.asyncio
async def test_a_track_its_queue_no_longer_holds_gets_no_loudness_of_its_album(
    harness: _Harness,
) -> None:
    """Without the track in its queue there is no run of the album to take a value from."""
    harness.preference = VolumeNormalizationMode.MEASUREMENT_ONLY
    queue_item = harness.album_item()
    harness.queue = [_played_from(MagicMock(), _track("a1"), ALBUM)]

    assert await harness.stream_filters(queue_item) == []
    assert queue_item.streamdetails.loudness_album is None
    harness.album_loudness.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
@pytest.mark.parametrize(
    ("preference", "loudness", "expected", "expected_mode"),
    [
        # the whole album alike, also a track with a value of its own
        pytest.param(
            VolumeNormalizationMode.FALLBACK_DYNAMIC,
            None,
            ["volume=-4.0dB"],
            VolumeNormalizationMode.DYNAMIC,
            id="automatic",
        ),
        pytest.param(
            VolumeNormalizationMode.FALLBACK_DYNAMIC,
            -20.0,
            ["volume=-4.0dB"],
            VolumeNormalizationMode.DYNAMIC,
            id="automatic, measured",
        ),
        pytest.param(
            VolumeNormalizationMode.MEASUREMENT_ONLY,
            -20.0,
            [],
            VolumeNormalizationMode.DISABLED,
            id="measured loudness",
        ),
        pytest.param(
            VolumeNormalizationMode.FALLBACK_FIXED_GAIN,
            -20.0,
            [f"volume={FIXED_GAIN_TRACKS}dB"],
            VolumeNormalizationMode.FIXED_GAIN,
            id="fallback fixed gain",
        ),
    ],
)
@pytest.mark.parametrize("lookup", ["no value", "lookup fails", "late"])
async def test_a_track_of_an_album_without_its_loudness_follows_the_method(
    harness: _Harness,
    preference: VolumeNormalizationMode,
    loudness: float | None,
    expected: list[str],
    expected_mode: VolumeNormalizationMode,
    lookup: str,
) -> None:
    """Without the album's loudness in time, a track plays as the method plays an album without."""
    cancelled = asyncio.Event()
    if lookup == "no value":
        harness.album_loudness.return_value = None
    elif lookup == "lookup fails":
        harness.album_loudness.side_effect = RuntimeError("database gone")
    else:
        harness.album_loudness.side_effect = _never_answers(cancelled)
    harness.preference = preference
    queue_item = harness.album_item(loudness)
    # measured on the loop's clock, which only the waits of the code move
    loop = asyncio.get_running_loop()
    started = loop.time()

    assert await harness.stream_filters(queue_item) == expected
    assert queue_item.streamdetails.volume_normalization_mode == expected_mode
    assert queue_item.streamdetails.loudness_album is None
    assert loop.time() - started < LOUDNESS_ESTIMATE_WAIT_SECONDS + 0.2
    if lookup == "late":
        assert cancelled.is_set()


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_the_loudness_of_the_album_within_the_bound_after_the_buffer_is_ready_is_used(
    harness: _Harness,
) -> None:
    """A lookup that lands shortly after the buffer got ready still sets the gain."""

    async def _slow(_tracks: list[Track]) -> float:
        await asyncio.sleep(LOUDNESS_ESTIMATE_WAIT_SECONDS / 2)
        return ALBUM_LOUDNESS

    harness.album_loudness.side_effect = _slow

    assert await harness.stream_filters(harness.album_item()) == ["volume=-2.0dB"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_the_loudness_of_the_album_and_the_estimate_share_one_wait(
    harness: _Harness,
) -> None:
    """With neither lookup in time, the first audio waits no longer than for one of them."""
    album_cancelled = asyncio.Event()
    estimate_cancelled = asyncio.Event()
    harness.album_loudness.side_effect = _never_answers(album_cancelled)
    harness.related.side_effect = _never_answers(estimate_cancelled)
    queue_item = harness.album_item()
    # measured on the loop's clock, which only the waits of the code move
    loop = asyncio.get_running_loop()
    started = loop.time()

    assert await harness.stream_filters(queue_item) == [f"volume={FIXED_GAIN_TRACKS}dB"]
    assert loop.time() - started <= LOUDNESS_ESTIMATE_WAIT_SECONDS + 0.01
    assert album_cancelled.is_set()
    assert estimate_cancelled.is_set()


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_the_estimate_a_track_of_an_album_does_not_start_on_is_cancelled(
    harness: _Harness,
) -> None:
    """Once the album's loudness sets the gain, the estimate of related audio is not waited for."""
    cancelled = asyncio.Event()
    harness.related.side_effect = _never_answers(cancelled)
    left_while_streaming: list[list[asyncio.Task[Any]]] = []

    async def _streaming() -> None:
        # let a cancellation reach its task
        await asyncio.sleep(0)
        left_while_streaming.append(_running_tasks())

    harness.while_streaming = _streaming
    loop = asyncio.get_running_loop()
    started = loop.time()

    assert await harness.stream_filters(harness.album_item()) == ["volume=-2.0dB"]
    assert left_while_streaming == [[]]
    assert cancelled.is_set()
    assert loop.time() - started < LOUDNESS_ESTIMATE_WAIT_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["disabled", "fixed gain", "queue off", "album value from tags", "on its own"]
)
async def test_the_loudness_of_the_album_is_only_looked_up_when_it_would_set_the_gain(
    harness: _Harness, case: str
) -> None:
    """A method, queue or item the album's value could not change makes no lookup."""
    if case == "disabled":
        harness.preference = VolumeNormalizationMode.DISABLED
    elif case == "fixed gain":
        harness.preference = VolumeNormalizationMode.FIXED_GAIN
    elif case == "queue off":
        harness.mass.config.get_effective_player_queue_config_value.return_value = (
            CONF_VALUE_DISABLED
        )
    queue_item = harness.album_item()
    if case == "album value from tags":
        queue_item.streamdetails.loudness_album = -10.0
    elif case == "on its own":
        queue_item.streamdetails.prefer_album_loudness = False

    await harness.stream_filters(queue_item)

    harness.album_loudness.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("virtual_clock")
async def test_a_track_of_an_album_keeps_the_gain_it_started_with(harness: _Harness) -> None:
    """A track that started on an estimate keeps it when the album's loudness turns up later."""
    harness.album_loudness.return_value = None
    queue_item = harness.album_item()
    assert await harness.stream_filters(queue_item) == ["volume=-4.0dB"]

    # the album gets its value, and the track is streamed again: a seek, for instance
    harness.album_loudness.return_value = ALBUM_LOUDNESS

    assert await harness.stream_filters(queue_item) == ["volume=-4.0dB"]
    assert queue_item.streamdetails.volume_normalization_mode == VolumeNormalizationMode.DYNAMIC
    harness.album_loudness.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order",
    [
        pytest.param([0, 1, 2], id="in order"),
        pytest.param([1, 0, 2], id="back to the track before the first one"),
        pytest.param([0, 2, 1], id="a track skipped and played later"),
    ],
)
async def test_the_tracks_of_an_album_share_the_gain_it_started_at(
    harness: _Harness, order: list[int]
) -> None:
    """Until its loudness is known, an album plays at one gain, whatever is known of its tracks."""
    harness.album_loudness.return_value = None
    # the intro is quiet and the track after it is loud
    harness.queue = [harness.album_item(loudness) for loudness in (-30.0, -7.0, None)]

    applied = []
    for index in order:
        applied.append(await harness.stream_filters(harness.queue[index]))
        # what is known of related audio changes while the album plays
        harness.related.return_value = RelatedLoudness(-7.0, RelatedLoudnessBasis.ALBUM, 1)

    # neither a correction nor a limiter that could change the level within the album
    assert applied == [["volume=-4.0dB"]] * 3
    assert harness.gain_stage is None
    harness.related.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_track_of_an_album_resolved_again_keeps_the_gain_of_the_album(
    harness: _Harness,
) -> None:
    """A track whose stream details were replaced goes on at the gain the album plays at."""
    harness.album_loudness.return_value = None
    harness.queue = [harness.album_item(), harness.album_item()]
    for queue_item in harness.queue:
        await harness.stream_filters(queue_item)
    harness.related.return_value = RelatedLoudness(-7.0, RelatedLoudnessBasis.ALBUM, 1)

    # resumed after its stream details expired
    paused = harness.queue[1]
    paused.streamdetails = harness.stream_details(loudness=-7.0)
    paused.streamdetails.prefer_album_loudness = True

    assert await harness.stream_filters(paused) == ["volume=-4.0dB"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_play",
    [pytest.param([0, 1, 2], id="repeat"), pytest.param([1, 2], id="back to a skipped intro")],
)
async def test_an_album_that_starts_over_plays_at_its_loudness_once_that_is_known(
    harness: _Harness, first_play: list[int]
) -> None:
    """The estimate holds for one play of the album, not for as long as the queue repeats it."""
    harness.album_loudness.return_value = None
    harness.queue = [harness.album_item() for _ in range(3)]
    for index in first_play:
        assert await harness.stream_filters(harness.queue[index]) == ["volume=-4.0dB"]
    harness.album_loudness.return_value = ALBUM_LOUDNESS

    applied = []
    for queue_item in harness.queue:
        # the stream details of the first play have expired
        queue_item.streamdetails = harness.stream_details()
        queue_item.streamdetails.prefer_album_loudness = True
        applied.append(await harness.stream_filters(queue_item))

    assert applied == [["volume=-2.0dB"]] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True], ids=["at the next track", "resumed first"])
async def test_a_changed_target_loudness_applies_from_the_next_track_of_an_album(
    harness: _Harness, resumed: bool
) -> None:
    """The tracks after a change of the target share a gain that is chosen for the new one."""
    harness.album_loudness.return_value = None
    harness.queue = [harness.album_item() for _ in range(3)]
    applied = [await harness.stream_filters(harness.queue[0])]
    if resumed:
        # its stream details are used again, with the target as it is now
        harness.queue[0].streamdetails.target_loudness = TARGET_LOUDNESS - 6
        assert await harness.stream_filters(harness.queue[0]) == applied[0]
    for queue_item in harness.queue[1:]:
        queue_item.streamdetails.target_loudness = TARGET_LOUDNESS - 6
        applied.append(await harness.stream_filters(queue_item))
        harness.related.return_value = RelatedLoudness(-7.0, RelatedLoudnessBasis.ALBUM, 1)

    assert applied == [["volume=-4.0dB"], ["volume=-10.0dB"], ["volume=-10.0dB"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["another album", "mixed in", "repeated on its own"])
async def test_an_item_outside_the_album_run_does_not_set_its_gain(
    harness: _Harness, case: str
) -> None:
    """Only a track that plays as part of the same album hands its gain on."""
    harness.album_loudness.return_value = None
    previous = harness.album_item()
    if case == "another album":
        previous.origin = QueueItemOrigin(container=OTHER_ALBUM)
    else:
        previous.streamdetails.prefer_album_loudness = False
        previous.extra_attributes = {ATTR_MIXED_IN: True} if case == "mixed in" else {}
    queue_item = harness.album_item()
    harness.queue = [previous, queue_item]
    await harness.stream_filters(previous)
    harness.related.return_value = RelatedLoudness(-7.0, RelatedLoudnessBasis.ALBUM, 1)

    # -14 - (-7) = -7 dB
    assert await harness.stream_filters(queue_item) == ["volume=-7.0dB"]


@pytest.mark.asyncio
async def test_a_track_repeated_on_its_own_does_not_take_over_the_gain_of_its_album(
    harness: _Harness,
) -> None:
    """A track that plays on its own gets an estimate and a correction of its own."""
    harness.album_loudness.return_value = None
    previous = harness.album_item()
    queue_item = harness.album_item()
    harness.queue = [previous, queue_item]
    await harness.stream_filters(previous)
    harness.related.return_value = RelatedLoudness(-7.0, RelatedLoudnessBasis.ALBUM, 1)
    queue_item.streamdetails.prefer_album_loudness = False

    assert await harness.stream_filters(queue_item) == [LIMITER]
    assert harness.estimated_gain(queue_item) == -7.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("related", "expected_gain"),
    [
        pytest.param(RELATED, -4.0, id="the rest of the album wins"),
        # the track's own -9 LUFS: -14 - (-9) = -5 dB
        pytest.param(
            RelatedLoudness(-10.0, RelatedLoudnessBasis.ARTIST, 9), -5.0, id="over the artist"
        ),
        pytest.param(None, -5.0, id="over the fixed gain"),
    ],
)
async def test_the_own_loudness_of_a_track_stands_in_for_that_of_its_album(
    harness: _Harness, related: RelatedLoudness | None, expected_gain: float
) -> None:
    """With nothing else known of the album, its gain comes from the track it starts with."""
    harness.album_loudness.return_value = None
    harness.related.return_value = related

    assert await harness.stream_filters(harness.album_item(-9.0)) == [f"volume={expected_gain}dB"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("channels", "loudness", "expected"),
    [
        pytest.param(1, -29.2, ["volume=0.0dB"], id="mono"),
        pytest.param(2, -29.2, ["volume=0.0dB"], id="stereo"),
        pytest.param(6, -29.2, ["volume=7.66dB", LIMITER], id="5.1"),
        pytest.param(8, -29.2, ["volume=9.89dB", LIMITER], id="7.1"),
        # -14 - (-19) = 5 dB
        pytest.param(6, -19.0, ["volume=5.0dB", LIMITER], id="5.1 under the limit"),
        pytest.param(6, -10.0, ["volume=-4.0dB"], id="5.1 turned down"),
    ],
)
async def test_an_album_never_plays_louder_than_mastered_on_an_estimate(
    harness: _Harness, channels: int, loudness: float, expected: list[str]
) -> None:
    """A quiet album is turned up by no more than the fold to its stereo mix turned it down."""
    harness.album_loudness.return_value = None
    harness.related.return_value = RelatedLoudness(loudness, RelatedLoudnessBasis.ALBUM, 1)
    queue_item = harness.album_item()
    queue_item.streamdetails.audio_format = replace(PCM_FORMAT, channels=channels)

    assert await harness.stream_filters(queue_item) == expected
    assert await harness.source_loudness(queue_item) == loudness


@pytest.mark.asyncio
@pytest.mark.parametrize("channels", [(6, 2), (2, 6), (6, 2, 6), (2, 6, 2, 8)])
async def test_each_track_of_an_album_keeps_its_own_limit(
    harness: _Harness, channels: tuple[int, ...]
) -> None:
    """Stereo and multi-channel tracks of one album each get their own limit, in any order."""
    harness.album_loudness.return_value = None
    harness.related.return_value = RelatedLoudness(-29.2, RelatedLoudnessBasis.ALBUM, 1)
    harness.queue = [harness.album_item() for _ in channels]
    for queue_item, count in zip(harness.queue, channels, strict=True):
        queue_item.streamdetails.audio_format = replace(PCM_FORMAT, channels=count)

    applied = [await harness.stream_filters(queue_item) for queue_item in harness.queue]

    limited = {
        2: ["volume=0.0dB"],
        6: ["volume=7.66dB", LIMITER],
        8: ["volume=9.89dB", LIMITER],
    }
    assert applied == [limited[count] for count in channels]
    harness.related.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_album_on_the_fixed_gain_plays_all_of_its_tracks_at_it(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an estimate every track of an album plays at the fixed gain, which has no limit."""
    monkeypatch.setitem(globals(), "FIXED_GAIN_TRACKS", 3.0)
    harness.album_loudness.return_value = None
    harness.related.return_value = None
    harness.queue = [harness.album_item(), harness.album_item()]
    harness.queue[0].streamdetails.audio_format = replace(PCM_FORMAT, channels=6)

    applied = [await harness.stream_filters(queue_item) for queue_item in harness.queue]

    assert applied == [["volume=3.0dB", LIMITER]] * 2
    harness.related.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_lookup_of_the_album_ends_with_a_stream_that_never_starts(
    harness: _Harness,
) -> None:
    """A stream whose consumer left before its buffer got ready leaves no lookup running."""
    harness.album_loudness.side_effect = _never_answers(asyncio.Event())
    queue_item = harness.album_item()

    async for _ in harness.controller.get_queue_item_stream(
        queue_item, PCM_FORMAT, consumer_connected=lambda: False
    ):
        pass
    # let a cancellation reach its task
    await asyncio.sleep(0)

    assert _running_tasks() == []


def test_a_gain_leaves_with_the_stream_details_of_its_item() -> None:
    """The registry keeps a gain only as long as the stream details of its item live."""
    gains = ItemGains()
    streamdetails = StreamDetails(
        provider="test_provider",
        item_id="item_a",
        audio_format=PCM_FORMAT,
        media_type=MediaType.TRACK,
    )
    gain = gains.get_or_create(streamdetails, -4.0)

    assert gains.get_or_create(streamdetails, 3.0) is gain
    assert gains.get(streamdetails) is gain

    del streamdetails
    gc.collect()

    assert gains._gains == {}


def test_the_methods_on_offer() -> None:
    """Dynamic is no longer offered: Automatic (fallback_dynamic) took its place."""
    offered = {option.value for option in audio_controller_options()}

    assert offered == {
        VolumeNormalizationMode.DISABLED,
        VolumeNormalizationMode.MEASUREMENT_ONLY,
        VolumeNormalizationMode.FALLBACK_FIXED_GAIN,
        VolumeNormalizationMode.FIXED_GAIN,
        VolumeNormalizationMode.FALLBACK_DYNAMIC,
    }


@pytest.mark.asyncio
async def test_the_limiter_leaves_audio_under_its_ceiling_untouched() -> None:
    """An item on an estimate always plays through the limiter, which changes no sample there."""
    rng = np.random.default_rng(3)
    # full-scale noise at -6 dB: peaks at -6 dBFS, under the -2 dBFS ceiling
    audio = (rng.uniform(-1, 1, 44100 * 5 * 2) * 10 ** (-6 / 20)).astype("<f4")
    proc = await asyncio.create_subprocess_exec(
        *("ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "f32le", "-ar", "44100"),
        *("-ac", "2", "-i", "-", "-af", LIMITER, "-f", "f32le", "-"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    limited, _ = await proc.communicate(audio.tobytes())

    assert limited == audio.tobytes()
