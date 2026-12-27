"""The level volume normalization gives a 5.1 or 7.1 item, in its own layout and in stereo."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    VolumeNormalizationMode,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_CROSSFADE_MODE,
    CONF_PLAYER_QUEUES,
    CONF_VOLUME_NORMALIZATION_FIXED_GAIN_TRACKS,
    CONF_VOLUME_NORMALIZATION_TRACKS,
)
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.helpers.audio import fold_pcm_to_stereo
from tests.controllers.streams.multi_channel_rig import (
    LEVEL,
    RATE,
    SESSION_ID,
    TONES,
    channel_tones,
    fetch_stream,
    load_files,
    write_tones,
)
from tests.controllers.streams.test_multi_channel_routes import PLAYER_ID, _play_in, wide_player

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol

__all__ = ["wide_player"]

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
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation
    for item in items:
        _normalize(item, -8.0)

    # the fade into the second item, and the audio of that item after it
    await fetch_stream(mass, route, items[0], wide_player, 6)
    if route == "single":
        await fetch_stream(mass, route, items[1], wide_player, 6)

    # the queue resolves its next item again, with the loudness that was measured by then
    details = items[1].streamdetails
    assert details is not None
    assert details.target_loudness is not None
    assert details.loudness is not None
    wide_gain = round(details.target_loudness - details.loudness + OFFSET_5_1, 2)
    volumes = {(read.channels, read.filter_params[0]) for read in reads}
    assert volumes == {(2, "volume=-6.0dB"), (6, f"volume={wide_gain}dB")}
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
    monkeypatch.setattr(type(wide_player), "pull_channel_count", lambda _self, _source: 6)
    wide = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=6
    )
    stereo = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=2
    )
    media = PlayerMedia(
        uri=item.uri,
        media_type=MediaType.TRACK,
        source_id=item.queue_id,
        queue_item_id=item.queue_item_id,
        queue_session_id=SESSION_ID,
    )

    pulled = b"".join([chunk async for chunk in mass.streams.get_stream(media, wide, PLAYER_ID)])

    assert _front_gain(fold_pcm_to_stereo(pulled, wide), stereo) == pytest.approx(
        -6.0 + OFFSET_5_1, abs=0.1
    )
