"""The level volume normalization gives a 5.1 or 7.1 item, in its own layout and in stereo."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import (
    ChannelLayout,
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerFeature,
    VolumeNormalizationMode,
)
from music_assistant_models.media_items import AudioFormat, ItemMapping, ProviderMapping, Track
from music_assistant_models.player import PlayerMedia
from music_assistant_models.queue_item import QueueItemOrigin

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_CROSSFADE_MODE,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYER_QUEUES,
    CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS,
    CONF_VOLUME_NORMALIZATION_TRACKS,
    PlaybackMethod,
)
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_analysis import (
    LOUDNESS_ANALYSIS_DOMAIN,
    RelatedLoudness,
    RelatedLoudnessBasis,
)
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.helpers.audio import fold_pcm_to_stereo
from music_assistant.helpers.ffmpeg import FlowLayout, get_stereo_mix_offset
from music_assistant.helpers.tags import async_parse_tags
from music_assistant.models.audio_analysis import AudioAnalysisData
from music_assistant.providers.loudness_analysis.provider import LoudnessAnalysisProvider
from tests.controllers.streams.multi_channel_rig import (
    LEVEL,
    RATE,
    SESSION_ID,
    TONES,
    channel_tones,
    fetch_stream,
    file_details,
    load_files,
    write_tones,
)
from tests.controllers.streams.test_flow_layout_routes import _pull as _pull_stream
from tests.controllers.streams.test_flow_layout_routes import _pulls_in, pulling_player
from tests.controllers.streams.test_multi_channel_routes import PLAYER_ID, _play_in, wide_player

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol

__all__ = ["pulling_player", "wide_player"]

TARGET_LOUDNESS = -14
# what volume normalization turns an item without a loudness of any kind down by
FIXED_GAIN = -9.0
# the gain in dB that brings 5.1 and 7.1 to the level of their stereo mix, and that of 7.1
# that FFmpeg folded to 5.1
OFFSET_5_1, OFFSET_7_1, OFFSET_7_1_IN_5_1 = -7.66, -9.89, -5.24


class _Read(NamedTuple):
    """A read of the buffer of an item."""

    channels: int
    filter_params: list[Any]
    has_gain_stage: bool


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[_Read]:
    """Return the reads of the buffers of the items that play, in the order they start."""
    started: list[_Read] = []
    get_stream = AudioBuffer.get_stream

    def _get_stream(self: AudioBuffer, *args: Any, **kwargs: Any) -> Any:
        started.append(
            _Read(
                self.pcm_format.channels,
                list(kwargs.get("filter_params") or []),
                kwargs.get("gain_stage") is not None,
            )
        )
        return get_stream(self, *args, **kwargs)

    monkeypatch.setattr(AudioBuffer, "get_stream", _get_stream)
    return started


async def _load(
    mass: MusicAssistant,
    player: PlayerProtocol,
    tmp_path: Path,
    channels: int,
    *,
    method: VolumeNormalizationMode = VolumeNormalizationMode.FALLBACK_DYNAMIC,
    loudness: float | None = None,
    album: bool = False,
) -> QueueItem:
    """
    Put a file with a tone per channel on the queue of a player that normalizes the volume.

    :param mass: The booted server.
    :param player: The player.
    :param tmp_path: The folder the file is written in.
    :param channels: The channel count of the file.
    :param method: The volume normalization method.
    :param loudness: The loudness value of the item, or of its album.
    :param album: Whether the item plays as part of an album.
    """
    mass.config.set_raw_core_config_value("streams", CONF_VOLUME_NORMALIZATION_TRACKS, method)
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS, FIXED_GAIN
    )
    path = tmp_path / f"{channels}.flac"
    (item,) = await load_files(mass, player, [(path, write_tones(path, channels, 2), 2)])
    _normalize(item, loudness, album)
    return item


def _normalize(item: QueueItem, loudness: float | None, album: bool = False) -> None:
    """Give an item a target loudness, and a loudness value of its own or of its album."""
    assert item.streamdetails is not None
    item.streamdetails.target_loudness = TARGET_LOUDNESS
    item.streamdetails.prefer_album_loudness = album
    if album:
        item.streamdetails.loudness_album = loudness
    else:
        item.streamdetails.loudness = loudness


def _give_files_a_key(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the files of the rig have a loudness in the store, as those of a music provider do."""
    monkeypatch.setattr(
        mass.streams.audio_analysis, "_analysis_provider_key", lambda provider: provider
    )


async def _supply(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    item: QueueItem,
    loudness: float,
    loudness_album: float | None = None,
) -> None:
    """Store a loudness of an item as its music provider supplies it."""
    _give_files_a_key(mass, monkeypatch)
    assert item.streamdetails is not None
    await mass.streams.audio_analysis.set_track_loudness(
        item.streamdetails.item_id, item.streamdetails.provider, loudness, loudness_album
    )


async def _measure(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, item: QueueItem, loudness: float
) -> None:
    """Store a loudness of an item as measured of its stereo mix, so no play measures it again."""
    _give_files_a_key(mass, monkeypatch)
    assert item.streamdetails is not None
    await mass.streams.audio_analysis.set_audio_analysis(
        item.streamdetails.item_id,
        item.streamdetails.provider,
        LOUDNESS_ANALYSIS_DOMAIN,
        AudioAnalysisData(loudness_integrated=loudness),
        LoudnessAnalysisProvider.analysis_version,
    )


def _play_from(item: QueueItem, album: ItemMapping) -> None:
    """Make an item a library track that plays from an album."""
    details = item.streamdetails
    assert details is not None
    item.media_item = Track(
        item_id=item.name,
        provider="library",
        name=item.name,
        duration=2,
        provider_mappings={
            ProviderMapping(
                item_id=details.item_id,
                provider_domain=details.provider,
                provider_instance=details.provider,
                audio_format=details.audio_format,
            )
        },
    )
    item.origin = QueueItemOrigin(container=album)


def _pulls_item_by_item(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch, player: PlayerProtocol, channels: int
) -> None:
    """Let the protocol of a player pull each item of its queue by itself in a channel count."""
    _pulls_in(monkeypatch, player, channels)
    player.supported_features.update({PlayerFeature.ENQUEUE, PlayerFeature.GAPLESS_PLAYBACK})
    mass.config.set_protocol_value(PLAYER_ID, CONF_PLAYBACK_METHOD, PlaybackMethod.PLAYER_QUEUE)
    assert not player.flow_mode


async def _pull(mass: MusicAssistant, item: QueueItem) -> tuple[bytes, AudioFormat]:
    """Return the stereo mix a protocol makes of the 5.1 stream it pulls of an item."""
    wide, stereo = (
        AudioFormat(
            content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=channels
        )
        for channels in (6, 2)
    )
    media = PlayerMedia(
        uri=item.uri,
        media_type=MediaType.TRACK,
        source_id=item.queue_id,
        queue_item_id=item.queue_item_id,
        queue_session_id=SESSION_ID,
    )
    pulled = b"".join([chunk async for chunk in mass.streams.get_stream(media, wide, PLAYER_ID)])
    return fold_pcm_to_stereo(pulled, wide), stereo


def _front_gain(pcm: bytes, pcm_format: AudioFormat) -> float:
    """Return the gain in dB the front left channel of a tone file played at."""
    return 20 * math.log10(channel_tones(pcm, pcm_format)[0][TONES[0]] / LEVEL)


@pytest.mark.parametrize(
    ("source_channels", "stream_channels", "offset", "loudness", "album", "route"),
    [
        pytest.param(6, 6, OFFSET_5_1, None, False, "single", id="estimate"),
        pytest.param(6, 6, OFFSET_5_1, None, False, "flow", id="estimate, flow"),
        pytest.param(6, 6, OFFSET_5_1, None, True, "single", id="album estimate"),
        pytest.param(6, 6, OFFSET_5_1, -8.0, False, "single", id="own value"),
        pytest.param(6, 6, OFFSET_5_1, -8.0, False, "flow", id="own value, flow"),
        pytest.param(6, 6, OFFSET_5_1, -8.0, True, "single", id="album value"),
        pytest.param(8, 8, OFFSET_7_1, None, False, "single", id="7.1"),
        pytest.param(6, 8, OFFSET_5_1, -8.0, False, "single", id="5.1 in 7.1"),
        pytest.param(8, 6, OFFSET_7_1_IN_5_1, -8.0, False, "single", id="7.1 in 5.1"),
        # the fold of four channels turns them down by less
        pytest.param(4, 6, -4.65, -8.0, False, "single", id="quad in 5.1"),
    ],
)
async def test_surround_plays_as_loud_as_its_stereo_mix(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    reads: list[_Read],
    tmp_path: Path,
    source_channels: int,
    stream_channels: int,
    offset: float,
    loudness: float | None,
    album: bool,
    route: str,
) -> None:
    """The front channels of an item play at one level in 5.1 or 7.1 and in its stereo mix."""
    item = await _load(mass, wide_player, tmp_path, source_channels, loudness=loudness, album=album)
    assert item.streamdetails is not None
    gain = FIXED_GAIN if loudness is None else TARGET_LOUDNESS - loudness

    _play_in(mass, wide_player, stream_channels)
    surround = await fetch_stream(mass, route, item, wide_player, stream_channels)
    reported = item.streamdetails.volume_normalization_gain_correct
    _play_in(mass, wide_player, 2)
    stereo = await fetch_stream(mass, "single", item, wide_player, 2)

    assert _front_gain(*surround) == pytest.approx(_front_gain(*stereo), abs=0.1)
    assert reported == pytest.approx(gain + offset, abs=0.01)
    assert item.streamdetails.volume_normalization_gain_correct == gain
    assert all(read.has_gain_stage == (loudness is None and not album) for read in reads)


@pytest.mark.parametrize(
    ("source_channels", "stream_channels", "method", "loudness", "gain"),
    [
        pytest.param(
            *(2, 6, VolumeNormalizationMode.MEASUREMENT_ONLY, -8.0, -6.0), id="stereo source"
        ),
        pytest.param(
            *(1, 6, VolumeNormalizationMode.MEASUREMENT_ONLY, -8.0, -6.0), id="mono source"
        ),
        pytest.param(
            *(6, 2, VolumeNormalizationMode.MEASUREMENT_ONLY, -8.0, -6.0 + OFFSET_5_1),
            id="folded to stereo",
        ),
        pytest.param(
            *(6, 6, VolumeNormalizationMode.FIXED_GAIN, -8.0, FIXED_GAIN), id="fixed gain"
        ),
        pytest.param(
            *(6, 6, VolumeNormalizationMode.MEASUREMENT_ONLY, None, 0.0), id="not measured"
        ),
        pytest.param(*(6, 6, VolumeNormalizationMode.DISABLED, -8.0, 0.0), id="off"),
    ],
)
async def test_other_streams_play_at_their_own_gain(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    source_channels: int,
    stream_channels: int,
    method: VolumeNormalizationMode,
    loudness: float | None,
    gain: float,
) -> None:
    """Only a gain from a loudness changes, of surround that plays in 5.1 or 7.1."""
    _play_in(mass, wide_player, stream_channels)
    item = await _load(
        mass, wide_player, tmp_path, source_channels, method=method, loudness=loudness
    )

    audio = await fetch_stream(mass, "single", item, wide_player, stream_channels)

    assert _front_gain(*audio) == pytest.approx(gain, abs=0.1)


@pytest.mark.parametrize(("loudness", "limited"), [(-20.0, False), (-23.0, True)])
async def test_the_gain_a_stream_plays_at_decides_on_its_limiter(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    reads: list[_Read],
    tmp_path: Path,
    loudness: float,
    limited: bool,
) -> None:
    """An item that is raised in stereo gets no limiter where its 5.1 stream is turned down."""
    _play_in(mass, wide_player, 6)
    item = await _load(
        mass,
        wide_player,
        tmp_path,
        6,
        method=VolumeNormalizationMode.MEASUREMENT_ONLY,
        loudness=loudness,
    )

    await fetch_stream(mass, "single", item, wide_player, 6)

    volume, *rest = reads[0].filter_params
    assert volume == f"volume={round(TARGET_LOUDNESS - loudness + OFFSET_5_1, 2)}dB"
    assert [param.startswith("alimiter=") for param in rest] == [True] * limited


@pytest.mark.parametrize("route", ["single", "flow"])
async def test_a_crossfade_reads_each_item_at_its_own_level(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    reads: list[_Read],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    route: str,
) -> None:
    """A stereo and a 5.1 item keep their gain through the fade between them, in 5.1."""
    _play_in(mass, wide_player, 6)
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_TRACKS, VolumeNormalizationMode.MEASUREMENT_ONLY
    )
    mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 3)
    mass.config.set_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, CrossfadeMode.STANDARD_CROSSFADE
    )
    files = [(tmp_path / f"{channels}.flac", channels) for channels in (2, 6)]
    items = await load_files(
        mass, wide_player, [(path, write_tones(path, channels, 10), 10) for path, channels in files]
    )
    for item, loudness in zip(items, (-8.0, -10.0), strict=True):
        await _measure(mass, monkeypatch, item, loudness)
        _normalize(item, loudness)
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation

    # the fade into the second item, and the audio of that item after it
    await fetch_stream(mass, route, items[0], wide_player, 6)
    if route == "single":
        await fetch_stream(mass, route, items[1], wide_player, 6)

    volumes = {(read.channels, read.filter_params[0]) for read in reads}
    assert volumes == {(2, "volume=-6.0dB"), (6, f"volume={-4.0 + OFFSET_5_1:.2f}dB")}
    assert [read.channels for read in reads].count(6) == (2 if route == "single" else 1)


async def test_a_pulled_stream_folds_to_the_level_of_the_stereo_mix(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The stereo mix a protocol makes of the 5.1 it pulls plays as loud as a stereo stream."""
    _play_in(mass, wide_player, 6)
    item = await _load(
        mass,
        wide_player,
        tmp_path,
        6,
        method=VolumeNormalizationMode.MEASUREMENT_ONLY,
        loudness=-8.0,
    )
    _pulls_item_by_item(mass, monkeypatch, wide_player, 6)

    assert _front_gain(*await _pull(mass, item)) == pytest.approx(-6.0 + OFFSET_5_1, abs=0.1)


@pytest.mark.parametrize(
    ("source_channels", "stream_channels", "gain"),
    [
        pytest.param(6, 6, -6.0, id="5.1"),
        pytest.param(6, 2, -6.0 - OFFSET_5_1, id="5.1 in stereo"),
        pytest.param(8, 8, -6.0, id="7.1"),
        pytest.param(8, 6, -6.0 - OFFSET_7_1 + OFFSET_7_1_IN_5_1, id="7.1 in 5.1"),
        pytest.param(8, 2, -6.0 - OFFSET_7_1, id="7.1 in stereo"),
        pytest.param(2, 6, -6.0, id="stereo in 5.1"),
    ],
)
async def test_a_loudness_of_the_provider_is_that_of_the_layout(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source_channels: int,
    stream_channels: int,
    gain: float,
) -> None:
    """A fold on the way does not change the level of an item its provider gives a loudness."""
    _play_in(mass, wide_player, stream_channels)
    item = await _load(mass, wide_player, tmp_path, source_channels)
    await _supply(mass, monkeypatch, item, -8.0)

    audio = await fetch_stream(mass, "single", item, wide_player, stream_channels)

    assert _front_gain(*audio) == pytest.approx(TARGET_LOUDNESS + 8.0, abs=0.1)
    assert item.streamdetails is not None
    assert item.streamdetails.volume_normalization_gain_correct == pytest.approx(gain, abs=0.01)


@pytest.mark.parametrize(
    ("source_channels", "stream_channels", "layout"),
    [
        pytest.param(6, 6, None, id="5.1"),
        pytest.param(8, 8, None, id="7.1"),
        pytest.param(6, 6, ChannelLayout.LAYOUT_5_1, id="5.1 on a 5.1 set"),
        pytest.param(6, 6, ChannelLayout.LAYOUT_3_0, id="5.1 on a 3.0 set"),
        pytest.param(6, 6, ChannelLayout.LAYOUT_4_0, id="5.1 on a 4.0 set"),
        pytest.param(8, 6, ChannelLayout.LAYOUT_3_0, id="7.1 on a 3.0 set"),
        pytest.param(8, 6, ChannelLayout.LAYOUT_4_0, id="7.1 on a 4.0 set"),
    ],
)
async def test_a_pulled_continuous_stream_plays_as_loud_as_the_stereo_mix(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source_channels: int,
    stream_channels: int,
    layout: ChannelLayout | None,
) -> None:
    """A continuous stream pulled in 5.1 or 7.1 is at the level of the stereo mix itself."""
    _pulls_in(monkeypatch, pulling_player, stream_channels)
    item = await _load(
        mass,
        pulling_player,
        tmp_path,
        source_channels,
        method=VolumeNormalizationMode.MEASUREMENT_ONLY,
        loudness=-8.0,
    )

    audio = await _pull_stream(
        mass, item, stream_channels, FlowLayout(layout) if layout is not None else None
    )

    level = -6.0 + get_stereo_mix_offset(source_channels)
    assert _front_gain(*audio) == pytest.approx(level, abs=0.1)


async def test_a_crossfade_in_a_pulled_continuous_stream_reads_each_item_at_its_own_level(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    reads: list[_Read],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A stereo and a 5.1 item keep their own gain where a protocol pulls them as one stream."""
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_TRACKS, VolumeNormalizationMode.MEASUREMENT_ONLY
    )
    mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 3)
    mass.config.set_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, CrossfadeMode.STANDARD_CROSSFADE
    )
    files = [(tmp_path / f"{channels}.flac", channels) for channels in (2, 6)]
    items = await load_files(
        mass,
        pulling_player,
        [(path, write_tones(path, channels, 10), 10) for path, channels in files],
    )
    for item, loudness in zip(items, (-8.0, -10.0), strict=True):
        await _measure(mass, monkeypatch, item, loudness)
        _normalize(item, loudness)
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation

    pcm, pcm_format = await _pull_stream(mass, items[0], 6)

    # the two overlap, so the stream is shorter than both
    assert len(pcm) < 19 * pcm_format.pcm_sample_size
    volumes = [(read.channels, read.filter_params[0]) for read in reads]
    assert volumes == [(2, "volume=-6.0dB"), (6, f"volume={-4.0 + OFFSET_5_1:.2f}dB")]


async def test_a_crossfade_between_items_pulled_one_by_one_keeps_the_gain_of_the_mix(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    reads: list[_Read],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The fade into a 5.1 item and its own audio after it both play at the gain of its mix."""
    _play_in(mass, wide_player, 6)
    _pulls_item_by_item(mass, monkeypatch, wide_player, 6)
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_TRACKS, VolumeNormalizationMode.MEASUREMENT_ONLY
    )
    mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 3)
    mass.config.set_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, CrossfadeMode.STANDARD_CROSSFADE
    )
    paths = [tmp_path / name for name in ("first.flac", "second.flac")]
    items = await load_files(
        mass, wide_player, [(path, write_tones(path, 6, 10), 10) for path in paths]
    )
    for item, loudness in zip(items, (-8.0, -10.0), strict=True):
        await _measure(mass, monkeypatch, item, loudness)
        _normalize(item, loudness)
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation

    for item in items:
        await _pull_stream(mass, item, 6)

    # the first item, the fade into the second one, and the second one after the fade
    volumes = [read.filter_params[0] for read in reads]
    assert volumes == ["volume=-6.0dB", "volume=-4.0dB", "volume=-4.0dB"]


@pytest.mark.parametrize(
    ("source_channels", "stream_channels", "method", "loudness", "offset"),
    [
        pytest.param(
            *(6, 6, VolumeNormalizationMode.MEASUREMENT_ONLY, -8.0, OFFSET_5_1), id="measured"
        ),
        pytest.param(
            *(6, 6, VolumeNormalizationMode.FALLBACK_DYNAMIC, None, OFFSET_5_1), id="estimate"
        ),
        pytest.param(
            *(6, 6, VolumeNormalizationMode.FALLBACK_FIXED_GAIN, -8.0, OFFSET_5_1),
            id="fixed gain not needed",
        ),
        pytest.param(*(8, 8, VolumeNormalizationMode.FALLBACK_DYNAMIC, -8.0, OFFSET_7_1), id="7.1"),
        pytest.param(
            *(8, 6, VolumeNormalizationMode.FALLBACK_DYNAMIC, -8.0, OFFSET_7_1_IN_5_1),
            id="7.1 in 5.1",
        ),
        pytest.param(
            *(6, 6, VolumeNormalizationMode.FALLBACK_FIXED_GAIN, None, None),
            id="fallback fixed gain",
        ),
        pytest.param(*(6, 6, VolumeNormalizationMode.FIXED_GAIN, -8.0, None), id="fixed gain"),
        pytest.param(
            *(6, 6, VolumeNormalizationMode.MEASUREMENT_ONLY, None, None), id="not measured"
        ),
        pytest.param(*(6, 6, VolumeNormalizationMode.DISABLED, -8.0, None), id="off"),
    ],
)
async def test_the_offset_a_protocol_asks_brings_a_pulled_item_to_its_stereo_mix(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source_channels: int,
    stream_channels: int,
    method: VolumeNormalizationMode,
    loudness: float | None,
    offset: float | None,
) -> None:
    """An item that is pulled by itself keeps the gain of its mix, and has an offset to it."""
    _play_in(mass, wide_player, stream_channels)
    _pulls_item_by_item(mass, monkeypatch, wide_player, stream_channels)
    item = await _load(
        mass, wide_player, tmp_path, source_channels, method=method, loudness=loudness
    )
    details = item.streamdetails
    assert details is not None

    pulled = await _pull_stream(mass, item, stream_channels)

    assert mass.streams.audio.pulled_level_offset(details, stream_channels) == offset
    if offset is not None:
        gain = FIXED_GAIN if loudness is None else TARGET_LOUDNESS - loudness
        assert _front_gain(*pulled) + offset == pytest.approx(
            gain + get_stereo_mix_offset(source_channels), abs=0.1
        )


def test_an_item_pulled_wide_from_a_stereo_buffer_is_at_the_level_of_its_mix_already(
    tmp_path: Path,
) -> None:
    """What the buffer folded to stereo is not turned down again."""
    path = tmp_path / "item.flac"
    details = file_details(path, write_tones(path, 6))
    details.volume_normalization_mode = VolumeNormalizationMode.MEASUREMENT_ONLY
    details.buffer = MagicMock(pcm_format=MagicMock(channels=2))

    assert StreamsAudio(MagicMock()).pulled_level_offset(details, 6) == 0.0


async def test_a_pulled_stream_folds_to_the_loudness_of_the_provider(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The stereo mix of a pulled 5.1 stream is at target with a value of the provider too."""
    _play_in(mass, wide_player, 6)
    item = await _load(mass, wide_player, tmp_path, 6)
    await _supply(mass, monkeypatch, item, -8.0)
    _pulls_item_by_item(mass, monkeypatch, wide_player, 6)

    assert _front_gain(*await _pull(mass, item)) == pytest.approx(-6.0, abs=0.1)
    assert item.streamdetails is not None
    mix_loudness = await mass.streams.audio.get_source_loudness(item.streamdetails)
    assert mix_loudness == pytest.approx(-8.0 + OFFSET_5_1)


@pytest.mark.parametrize("loudness_album", [-2.0, None], ids=["album value", "own value"])
async def test_an_album_track_plays_at_the_loudness_of_the_provider(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    loudness_album: float | None,
) -> None:
    """The album value of a provider is that of the layout, as is a track value that stands in."""
    _play_in(mass, wide_player, 6)
    item = await _load(mass, wide_player, tmp_path, 6, album=True)
    await _supply(mass, monkeypatch, item, -4.0 if loudness_album else -2.0, loudness_album)

    audio = await fetch_stream(mass, "single", item, wide_player, 6)

    assert _front_gain(*audio) == pytest.approx(TARGET_LOUDNESS + 2.0, abs=0.1)


@pytest.mark.parametrize(("stream_channels", "gain"), [(6, 0.0), (2, -OFFSET_5_1)])
async def test_a_quiet_album_plays_at_the_level_of_its_layout_on_an_estimate(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stream_channels: int,
    gain: float,
) -> None:
    """A 5.1 track of an album without a loudness plays as mastered, in 5.1 and in stereo."""
    _play_in(mass, wide_player, stream_channels)
    monkeypatch.setattr(
        mass.streams.audio_analysis,
        "get_related_loudness",
        AsyncMock(return_value=RelatedLoudness(-29.2, RelatedLoudnessBasis.ALBUM, 1)),
    )
    item = await _load(mass, wide_player, tmp_path, 6, album=True)
    assert item.streamdetails is not None

    audio = await fetch_stream(mass, "single", item, wide_player, stream_channels)

    assert item.streamdetails.volume_normalization_gain_correct == gain
    assert _front_gain(*audio) == pytest.approx(0.0, abs=0.1)


@pytest.mark.parametrize("stream_channels", [6, 2])
@pytest.mark.parametrize("channels", [6, 8])
async def test_an_album_of_mixed_values_keeps_its_balance(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    channels: int,
    stream_channels: int,
) -> None:
    """Tracks with a value of the provider and measured ones of an album play at one gain."""
    _play_in(mass, wide_player, stream_channels)
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_TRACKS, VolumeNormalizationMode.FALLBACK_DYNAMIC
    )
    paths = [tmp_path / name for name in ("tagged.flac", "measured.flac")]
    items = await load_files(
        mass, wide_player, [(path, write_tones(path, channels, 2), 2) for path in paths]
    )
    album = ItemMapping(
        media_type=MediaType.ALBUM, item_id="album", provider="library", name="Album"
    )
    for item in items:
        _play_from(item, album)
    await _supply(mass, monkeypatch, items[0], -8.0 - get_stereo_mix_offset(channels))
    await _measure(mass, monkeypatch, items[1], -8.0)

    gains = []
    for item in items:
        _normalize(item, None, album=True)
        gains.append(
            _front_gain(*await fetch_stream(mass, "single", item, wide_player, stream_channels))
        )

    folded = get_stereo_mix_offset(channels)
    assert gains == pytest.approx([TARGET_LOUDNESS + 8.0 + folded] * 2, abs=0.1)


@pytest.mark.parametrize("stream_channels", [6, 2])
async def test_a_value_of_the_provider_equal_to_the_measurement_is_of_the_stereo_mix(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stream_channels: int,
) -> None:
    """A tag that holds the measured loudness itself plays as the measurement does."""
    _play_in(mass, wide_player, stream_channels)
    item = await _load(mass, wide_player, tmp_path, 6)
    # the value as it is read back from a tag of "-9.66 dB"
    await _supply(mass, monkeypatch, item, -18 - -9.66)
    await _measure(mass, monkeypatch, item, -8.34)

    audio = await fetch_stream(mass, "single", item, wide_player, stream_channels)

    assert _front_gain(*audio) == pytest.approx(TARGET_LOUDNESS + 8.34 + OFFSET_5_1, abs=0.1)


async def test_a_measurement_stays_one_after_the_provider_supplied_a_value(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An item that plays again on its measured loudness keeps its level."""
    _play_in(mass, wide_player, 6)
    item = await _load(mass, wide_player, tmp_path, 6, loudness=-8.0)
    await _supply(mass, monkeypatch, item, -8.0 - OFFSET_5_1)

    audio = await fetch_stream(mass, "single", item, wide_player, 6)

    assert _front_gain(*audio) == pytest.approx(-6.0 + OFFSET_5_1, abs=0.1)


@pytest.mark.parametrize(
    ("channels", "tagged"), [(2, -20.0), (6, -20.0 - OFFSET_5_1), (8, -20.0 - OFFSET_7_1)]
)
async def test_a_written_tag_holds_the_loudness_of_the_layout(
    tmp_path: Path, channels: int, tagged: float
) -> None:
    """The loudness of a written ReplayGain tag reads back as the measurement it came from."""
    path = tmp_path / "item.flac"
    details = file_details(path, write_tones(path, channels))
    config = MagicMock(instance_id="loudness_analysis_test", values={})
    # the log level is read as a string, the setting that writes tags as a truth value
    config.get_value.return_value = "GLOBAL"
    provider = LoudnessAnalysisProvider(
        MagicMock(), MagicMock(domain="loudness_analysis"), config, set()
    )

    await provider.post_analysis(details, AudioAnalysisData(loudness_integrated=-20.0))

    loudness = (await async_parse_tags(str(path))).track_loudness
    assert loudness is not None
    assert loudness == pytest.approx(tagged, abs=0.001)
    assert loudness + get_stereo_mix_offset(channels) == pytest.approx(-20.0, abs=0.001)
