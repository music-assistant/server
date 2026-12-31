"""A continuous stream that is built in the layout of a multi-channel player, on a booted server."""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np
import pytest
from music_assistant_models.enums import (
    ChannelLayout,
    ContentType,
    MediaType,
    PlayerFeature,
    VolumeNormalizationMode,
)
from music_assistant_models.media_items import Album, AudioFormat, ItemMapping
from music_assistant_models.player import PlayerMedia
from music_assistant_models.queue_item import QueueItemOrigin

from music_assistant.constants import (
    CONF_PLAYBACK_METHOD,
    CONF_STEREO_SOURCES,
    CONF_VOLUME_NORMALIZATION_TRACKS,
    PlaybackMethod,
)
from music_assistant.helpers.ffmpeg import FlowLayout, get_layout_stream_channels
from tests.controllers.streams.multi_channel_rig import (
    LEVEL,
    OTHER_TONES,
    RATE,
    SESSION_ID,
    TONES,
    add_demo_players,
    assert_tones,
    channel_tones,
    folded_to_stereo,
    in_place,
    load_files,
    played_in,
    wait_for_queue,
    write_tones,
)
from tests.controllers.streams.test_stereo_sources_routes import (
    JOINED,
    _assert_joined,
    _bass,
    _crossfade,
    _frames,
    _load_cut,
    _opened_files,
    _write_flac,
    built_args,
    stream_log,
)
from tests.helpers.test_layout_filter import FOLDS, NAMES, _into_layout, _right

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol

__all__ = ["built_args", "stream_log"]

PLAYER_ID = "demo_0"
L = ChannelLayout
# the files of a queue, by their channel count, and the seconds each one plays
FILES = (1, 2, 4, 6, 8)
SECONDS = 2
# FFmpeg's own widening of a mono and of a stereo item onto the front pair of a 5.1 stream
MONO_IN_5_1 = "pan=stereo|c0=c0|c1=c0,aresample=ochl=5.1:rematrix_maxval=1"
STEREO_IN_5_1 = "aresample=ochl=5.1:rematrix_maxval=1"
# the fold of 5.1 audio into the speakers of a layout
FOLD_INTO_3_1 = "aresample=ochl=3.1:rematrix_maxval=1,aresample=ochl=5.1:rematrix_maxval=1"
FOLD_INTO_4_0 = "aresample=ochl=quad(side):rematrix_maxval=1,aresample=ochl=5.1:rematrix_maxval=1"


@pytest.fixture
async def pulling_player(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> PlayerProtocol:
    """
    Return a player whose protocol pulls its queue as one continuous stream of six channels.

    :param mass: The booted server the player is of.
    :param monkeypatch: Gives the protocol of the player the channel count it pulls.
    """
    await add_demo_players(mass, 1)
    # the level of a file is the level of its stream
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_TRACKS, VolumeNormalizationMode.DISABLED
    )
    player = await wait_for_queue(mass, PLAYER_ID)
    _pulls_in(monkeypatch, player, 6)
    player.supported_features.update({PlayerFeature.ENQUEUE, PlayerFeature.GAPLESS_PLAYBACK})
    mass.config.set_protocol_value(PLAYER_ID, CONF_PLAYBACK_METHOD, PlaybackMethod.CONTINUOUS)
    return player


def _pulls_in(monkeypatch: pytest.MonkeyPatch, player: PlayerProtocol, channels: int) -> None:
    """Let the protocol of a player pull every source in a channel count."""
    monkeypatch.setattr(type(player), "pull_channel_count", lambda _self, _source: channels)


def _open(
    mass: MusicAssistant,
    item: QueueItem,
    channels: int,
    flow_layout: FlowLayout | None = None,
    media_type: MediaType = MediaType.TRACK,
) -> tuple[AsyncGenerator[bytes], AudioFormat]:
    """
    Open the stream of a queue as its protocol pulls it, and return it with its format.

    :param mass: The booted server.
    :param item: The queue item the stream is of, or starts at.
    :param channels: The channel count the protocol pulls.
    :param flow_layout: The layout the protocol names for a continuous stream.
    :param media_type: The media type the protocol was asked to play.
    """
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=channels
    )
    media = PlayerMedia(
        uri=item.uri,
        media_type=media_type,
        source_id=item.queue_id,
        queue_item_id=item.queue_item_id,
        queue_session_id=SESSION_ID,
    )
    stream = mass.streams.get_stream(media, pcm_format, PLAYER_ID, flow_layout=flow_layout)
    return stream, pcm_format


async def _pull(
    mass: MusicAssistant,
    item: QueueItem,
    channels: int,
    flow_layout: FlowLayout | None = None,
    media_type: MediaType = MediaType.TRACK,
) -> tuple[bytes, AudioFormat]:
    """Pull the stream of a queue to its end (see `_open`) and return it with its format."""
    stream, pcm_format = _open(mass, item, channels, flow_layout, media_type)
    return b"".join([chunk async for chunk in stream]), pcm_format


async def _load_tone_files(
    mass: MusicAssistant, player: PlayerProtocol, tmp_path: Path, files: tuple[int, ...] = FILES
) -> list[QueueItem]:
    """Put a file with a tone on each of its channels on the queue, for each channel count."""
    loaded: list[tuple[Path, AudioFormat, float]] = []
    for index, channels in enumerate(files):
        path = tmp_path / f"{index}.flac"
        loaded.append((path, write_tones(path, channels, SECONDS), SECONDS))
    return await load_files(mass, player, loaded)


def _folded(layout: ChannelLayout, held: list[dict[int, float]]) -> list[dict[int, float]]:
    """
    Return what `assert_tones` expects of 5.1 or 7.1 audio once it is folded into a layout.

    :param layout: The layout.
    :param held: What each channel of the audio holds, as `assert_tones` expects it.
    """
    names = NAMES[len(held)]
    stream = NAMES[get_layout_stream_channels(layout) or 0]
    fold: dict[str, dict[str, float]] = {name: {} for name in stream}
    for name, sources in FOLDS[layout, len(held)].items():
        fold[name] = sources
        fold[_right(name)] = {_right(source): gain for source, gain in sources.items()}
    expected: list[dict[int, float]] = []
    for name in stream:
        tones: dict[int, float] = {}
        for source, gain in fold[name].items():
            for tone, level in held[names.index(source)].items():
                tones[tone] = tones.get(tone, 0.0) + gain * level
        expected.append(tones)
    return expected


def _all_speakers(source: str, output: str, mono: bool = False) -> str:
    """
    Return the graph that shares each side of an item over the two speakers of that side.

    :param source: The label of the audio it reads.
    :param output: The label of the audio it gives, in a 5.1 stream.
    :param mono: Whether the item is mono.
    """
    duplicate = "pan=stereo|c0=c0|c1=c0," if mono else ""
    return (
        f"[{source}]aformat=sample_fmts=fltp,{duplicate}asplit=2[{output}low][{output}high];"
        f"[{output}low]lowpass=f=250:p=2,lowpass=f=250:p=2,pan=5.1|FL=FL|FR=FR[{output}front];"
        f"[{output}high]highpass=f=250:p=2,highpass=f=250:p=2,"
        "pan=5.1|FL=0.7071067811865476*FL|FR=0.7071067811865476*FR"
        f"|BL=0.7071067811865476*FL|BR=0.7071067811865476*FR[{output}placed];"
        f"[{output}front][{output}placed]amix=inputs=2:normalize=0:duration=first[{output}]"
    )


def _item_reads(built: list[list[str]]) -> list[str | None]:
    """Return the filters of each read of an item from its buffer, None for a read without."""
    return [
        next(
            (
                args[args.index(option) + 1]
                for option in ("-af", "-filter_complex")
                if option in args
            ),
            None,
        )
        for args in built
        if args[args.index("-i") + 1] == "-"
    ]


def _scaled(expected: list[dict[int, float]], gain: float) -> list[dict[int, float]]:
    """Return what `assert_tones` expects of audio at another level."""
    return [{tone: level * gain for tone, level in tones.items()} for tones in expected]


def _item(pcm: bytes, pcm_format: AudioFormat, index: int) -> bytes:
    """Return the part of a continuous stream that an item of `SECONDS` plays in."""
    size = SECONDS * RATE * pcm_format.channels * 4
    return pcm[index * size : (index + 1) * size]


@pytest.mark.parametrize("layout", [L.LAYOUT_3_1, L.LAYOUT_4_0, L.LAYOUT_5_1, L.LAYOUT_7_1])
async def test_every_item_of_a_continuous_stream_plays_in_the_layout(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: ChannelLayout,
) -> None:
    """
    A mono, a stereo, a four-channel, a 5.1 and a 7.1 file each play on the speakers of the layout.

    A mono or stereo file keeps its level on the front pair. A wider file is folded from
    what its buffer holds, so a 7.1 file in a stream of six channels is folded twice.
    """
    channels = get_layout_stream_channels(layout)
    assert channels is not None
    _pulls_in(monkeypatch, pulling_player, channels)
    items = await _load_tone_files(mass, pulling_player, tmp_path)

    pcm, pcm_format = await _pull(mass, items[0], channels, FlowLayout(layout))

    assert len(pcm) == len(FILES) * SECONDS * RATE * channels * 4
    for index, file_channels in enumerate(FILES):
        held = played_in(file_channels, channels)
        expected = held if file_channels <= 2 else _folded(layout, held)
        assert_tones(_item(pcm, pcm_format, index), pcm_format, expected)


async def test_a_7_1_file_in_a_stream_of_six_channels_is_folded_twice(
    mass: MusicAssistant, pulling_player: PlayerProtocol, tmp_path: Path
) -> None:
    """Its buffer holds it as 5.1, which is folded into the layout: these are the levels."""
    (item,) = await _load_tone_files(mass, pulling_player, tmp_path, (8,))

    pcm, pcm_format = await _pull(mass, item, 6, FlowLayout(L.LAYOUT_3_1))

    front_left, front_right, centre, lfe, rear_left, rear_right, side_left, side_right = TONES
    expected = [
        {front_left: 0.343, side_left: 0.243, rear_left: 0.172},
        {front_right: 0.343, side_right: 0.243, rear_right: 0.172},
        {centre: 0.343},
        {lfe: 0.343},
        {},
        {},
    ]
    assert_tones(pcm, pcm_format, _scaled(expected, LEVEL))


@pytest.mark.parametrize("layout", [L.LAYOUT_5_1, L.LAYOUT_7_1])
async def test_a_layout_that_is_the_stream_gives_the_stream_as_without_a_layout(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: ChannelLayout,
) -> None:
    """Nothing is folded into a layout with a speaker on every channel: the same bytes."""
    channels = get_layout_stream_channels(layout)
    assert channels is not None
    _pulls_in(monkeypatch, pulling_player, channels)
    items = await _load_tone_files(mass, pulling_player, tmp_path)

    in_layout, _ = await _pull(mass, items[0], channels, FlowLayout(layout))
    plain, _ = await _pull(mass, items[0], channels)

    assert len(plain) == len(FILES) * SECONDS * RATE * channels * 4
    assert in_layout == plain


# -- a read without a layout --


@pytest.mark.parametrize("method", [PlaybackMethod.CONTINUOUS, PlaybackMethod.PLAYER_QUEUE])
@pytest.mark.parametrize("stereo_sources", [None, "all_speakers"])
async def test_a_pull_without_a_layout_reads_its_items_with_these_filters(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    stereo_sources: str | None,
    method: PlaybackMethod,
) -> None:
    """A mono, two stereo, a four-channel, a 5.1 and a 7.1 file, by the setting of the player."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_PLAYBACK_METHOD, method)
    if stereo_sources is not None:
        mass.config.set_protocol_value(PLAYER_ID, CONF_STEREO_SOURCES, stereo_sources)
    items = await _load_tone_files(mass, pulling_player, tmp_path, (1, 2, 2, 4, 6, 8))

    for item in items if method == PlaybackMethod.PLAYER_QUEUE else items[:1]:
        await _pull(mass, item, 6)

    if stereo_sources is None:
        stereo_reads = [MONO_IN_5_1, STEREO_IN_5_1, STEREO_IN_5_1]
    else:
        stereo_reads = [
            _all_speakers("0:a", "dsp1", mono=True),
            _all_speakers("0:a", "dsp1"),
            _all_speakers("0:a", "dsp1"),
        ]
        if method == PlaybackMethod.CONTINUOUS:
            # the second stereo file starts on the end of the first one
            stereo_reads[2] += ";[dsp1]atrim=start_sample=5888[dsp2]"
    # a wider file is read as its buffer holds it
    assert _item_reads(built_args) == [*stereo_reads, None, None, None]


@pytest.mark.parametrize("plays", ["item by item", "a station"])
async def test_an_item_that_plays_by_itself_is_read_without_the_layout(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    plays: str,
) -> None:
    """Only the items of a continuous stream are brought into a layout the protocol names."""
    media_type = MediaType.TRACK
    if plays == "item by item":
        mass.config.set_protocol_value(PLAYER_ID, CONF_PLAYBACK_METHOD, PlaybackMethod.PLAYER_QUEUE)
    else:
        # a station plays by itself on a player that plays its queue as a continuous stream
        media_type = MediaType.RADIO
    items = await _load_tone_files(mass, pulling_player, tmp_path, (6, 2))

    wide, wide_format = await _pull(mass, items[0], 6, FlowLayout(L.LAYOUT_3_1), media_type)
    # an item pulled in stereo is no stream of the layout, and is not refused
    stereo, stereo_format = await _pull(mass, items[1], 2, FlowLayout(L.LAYOUT_3_1), media_type)

    assert_tones(wide, wide_format, in_place(6))
    assert_tones(stereo, stereo_format, in_place(2))
    assert _item_reads(built_args) == [None, None]


@pytest.mark.parametrize(
    ("layout", "channels"),
    [(L.LAYOUT_3_1, 2), (L.LAYOUT_7_1, 6), (L.LAYOUT_5_1, 8), (L.LAYOUT_2_1, 2)],
)
async def test_a_continuous_stream_in_another_width_than_its_layout_is_refused(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: ChannelLayout,
    channels: int,
) -> None:
    """A layout plays in the one channel count of its stream, and a stereo layout in none."""
    _pulls_in(monkeypatch, pulling_player, channels)
    (item,) = await _load_tone_files(mass, pulling_player, tmp_path, (2,))

    with pytest.raises(ValueError, match=f"No continuous stream of {channels} channels"):
        _open(mass, item, channels, FlowLayout(layout))


# -- the placement of a stereo item, and its lead-in --


async def test_the_layout_names_how_a_stereo_item_plays_not_the_player(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
) -> None:
    """The stereo sources choice of the layout places the item, whatever the player stores."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_STEREO_SOURCES, "upmix")
    items = await _load_tone_files(mass, pulling_player, tmp_path, (2, 2))

    await _pull(mass, items[0], 6, FlowLayout(L.LAYOUT_5_1, "front_speakers"))
    await _pull(mass, items[0], 6, FlowLayout(L.LAYOUT_4_0, "all_speakers"))

    assert _item_reads(built_args) == [
        STEREO_IN_5_1,
        STEREO_IN_5_1,
        _all_speakers("0:a", "dsp1"),
        _all_speakers("0:a", "dsp1") + ";[dsp1]atrim=start_sample=5888[dsp2]",
    ]


@pytest.mark.parametrize(
    ("layout", "stereo_sources"),
    [
        (L.LAYOUT_3_1, "upmix"),
        (L.LAYOUT_4_0, "all_speakers"),
        (L.LAYOUT_4_0, "upmix"),
        (L.LAYOUT_5_1, "upmix"),
        (L.LAYOUT_7_1, "all_speakers"),
    ],
)
async def test_two_files_back_to_back_play_as_one_in_the_layout(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: ChannelLayout,
    stereo_sources: str,
) -> None:
    """The second file starts on the end of the first: no click where music plays on."""
    channels = get_layout_stream_channels(layout)
    assert channels is not None
    _pulls_in(monkeypatch, pulling_player, channels)
    whole = _bass(6)
    items = await _load_cut(mass, pulling_player, tmp_path, whole, [3 * RATE])

    pcm, pcm_format = await _pull(mass, items[0], channels, FlowLayout(layout, stereo_sources))

    _assert_joined(
        stereo_sources,
        _frames(pcm, pcm_format),
        _into_layout(layout, whole, stereo_sources),
        3 * RATE,
    )


async def test_a_stream_that_starts_inside_a_file_plays_it_as_placed_from_its_start(
    mass: MusicAssistant, pulling_player: PlayerProtocol, tmp_path: Path
) -> None:
    """The placement into the layout starts on the audio ahead of the position in the file."""
    whole = _bass(5)
    (item,) = await _load_cut(mass, pulling_player, tmp_path, whole, [])
    assert item.streamdetails is not None
    item.streamdetails.seek_position = 2

    pcm, pcm_format = await _pull(mass, item, 6, FlowLayout(L.LAYOUT_4_0, "upmix"))

    frames = _frames(pcm, pcm_format)
    assert len(frames) == 3 * RATE
    np.testing.assert_allclose(
        frames, _into_layout(L.LAYOUT_4_0, whole, "upmix")[2 * RATE :], atol=JOINED
    )


@pytest.mark.parametrize("flow_layout", [None, FlowLayout(L.LAYOUT_4_0, "all_speakers")])
async def test_a_5_1_file_that_its_buffer_holds_in_stereo_is_not_placed(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flow_layout: FlowLayout | None,
) -> None:
    """It plays as the stereo mix it is held as, on the front pair alone."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_STEREO_SOURCES, "all_speakers")
    _pulls_in(monkeypatch, pulling_player, 2)
    (item,) = await _load_tone_files(mass, pulling_player, tmp_path, (6,))
    await _pull(mass, item, 2)
    assert item.streamdetails is not None
    in_stereo = item.streamdetails.buffer
    assert in_stereo is not None
    assert in_stereo.pcm_format.channels == 2
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=6
    )

    stream = mass.streams.audio.get_queue_item_stream(
        item,
        pcm_format,
        session_id=SESSION_ID,
        prepared_buffer=in_stereo,
        flow_layout=flow_layout,
    )
    pcm = b"".join([chunk async for chunk in stream])

    assert_tones(pcm, pcm_format, [*folded_to_stereo(6), {}, {}, {}, {}])


async def test_the_layout_follows_the_volume_normalization(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gain of an item applies to its own channels, ahead of its placement or its fold."""
    audio = mass.streams.audio
    monkeypatch.setattr(
        audio, "_resolve_normalization_mode", lambda *_: VolumeNormalizationMode.FIXED_GAIN
    )
    monkeypatch.setattr(audio, "_fixed_normalization_gain", lambda _: -6.0)
    items = await _load_tone_files(mass, pulling_player, tmp_path, (2, 6))

    pcm, pcm_format = await _pull(mass, items[0], 6, FlowLayout(L.LAYOUT_4_0, "all_speakers"))

    # the loudness measurement of an item reads its buffer too
    reads = [read for read in _item_reads(built_args) if not (read or "").startswith("ebur128")]
    assert reads == [
        f"[0:a]volume=-6.0dB[dsp1];{_all_speakers('dsp1', 'dsp2')}",
        f"volume=-6.0dB,{FOLD_INTO_4_0}",
    ]
    folded = _folded(L.LAYOUT_4_0, in_place(6))
    assert_tones(_item(pcm, pcm_format, 1), pcm_format, _scaled(folded, 10 ** (-6 / 20)))


# -- the read ahead for a crossfade, and the read after a mix that fails --


async def _load_fading_pair(
    mass: MusicAssistant, player: PlayerProtocol, tmp_path: Path
) -> list[QueueItem]:
    """Put a stereo and a 5.1 file of ten seconds on a queue that crossfades over three."""
    _crossfade(mass, 3)
    first = write_tones(tmp_path / "stereo.flac", 2, 10)
    second = write_tones(tmp_path / "wide.flac", 6, 10, OTHER_TONES)
    items = await load_files(
        mass, player, [(tmp_path / "stereo.flac", first, 10), (tmp_path / "wide.flac", second, 10)]
    )
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation
    return items


async def _failing_mix(smart_fade: object, **_kwargs: object) -> AsyncGenerator[bytes]:
    """Stand in for the mixer of a crossfade, and fail ahead of its first audio."""
    if smart_fade is not None:
        raise RuntimeError("mixer failed")
    yield b""  # pragma: no cover


async def test_a_file_that_is_read_ahead_for_a_crossfade_plays_in_the_layout(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    stream_log: list[tuple[str, str]],
) -> None:
    """The stereo file mixes into the 5.1 file as that file is folded into the layout."""
    items = await _load_fading_pair(mass, pulling_player, tmp_path)

    pcm, pcm_format = await _pull(mass, items[0], 6, FlowLayout(L.LAYOUT_3_1))

    assert len(pcm) == 17 * RATE * 6 * 4
    stereo, folded = played_in(2, 6), _folded(L.LAYOUT_3_1, in_place(6, OTHER_TONES))
    assert_tones(pcm, pcm_format, stereo)
    mixed = channel_tones(pcm, pcm_format, start=8.25)
    assert [sorted(tones) for tones in mixed] == [
        sorted({*stereo[channel], *folded[channel]}) for channel in range(6)
    ]
    assert_tones(pcm, pcm_format, folded, start=11)
    # the 5.1 file was read once, ahead of its start, and that read plays on
    assert stream_log.count(("read", "wide.flac")) == 1
    assert _item_reads(built_args) == [STEREO_IN_5_1, FOLD_INTO_3_1]


async def test_a_file_played_again_after_a_mix_that_fails_plays_in_the_layout(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    stream_log: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The file whose crossfade failed plays whole from a read of its own, folded as well."""
    items = await _load_fading_pair(mass, pulling_player, tmp_path)
    monkeypatch.setattr(mass.streams.audio.smart_fades_mixer, "mix", _failing_mix)

    pcm, pcm_format = await _pull(mass, items[0], 6, FlowLayout(L.LAYOUT_3_1))

    assert len(pcm) == 20 * RATE * 6 * 4
    assert_tones(pcm, pcm_format, played_in(2, 6), start=9)
    folded = _folded(L.LAYOUT_3_1, in_place(6, OTHER_TONES))
    assert_tones(pcm, pcm_format, folded, start=10.25)
    assert_tones(pcm, pcm_format, folded, start=19)
    # the read ahead of the 5.1 file was given up for a second read
    assert stream_log.count(("read", "wide.flac")) == 2
    assert _item_reads(built_args) == [STEREO_IN_5_1, FOLD_INTO_3_1, FOLD_INTO_3_1]


async def test_the_track_after_one_that_is_played_again_for_a_mix_that_fails_starts_on_its_end(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second track of an album joins the first, also when the fade into the first failed."""
    _crossfade(mass, 3)
    whole = _bass(18)
    wide = tmp_path / "wide.flac"
    files: list[tuple[Path, AudioFormat, float]] = [
        (wide, write_tones(wide, 6, 10, OTHER_TONES), 10)
    ]
    for index, track in enumerate((whole[: 9 * RATE], whole[9 * RATE :])):
        path = tmp_path / f"{index}.flac"
        files.append((path, _write_flac(path, track), 9))
    items = await load_files(mass, pulling_player, files)
    album = Album(item_id="1", provider="library", name="Album", provider_mappings=set())
    for item in items[1:]:
        item.origin = QueueItemOrigin(container=ItemMapping.from_item(album))
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation
    monkeypatch.setattr(mass.streams.audio.smart_fades_mixer, "mix", _failing_mix)

    pcm, pcm_format = await _pull(mass, items[0], 6, FlowLayout(L.LAYOUT_4_0, "upmix"))

    frames = _frames(pcm, pcm_format)
    assert len(frames) == 28 * RATE
    # the album plays as placed in one go from a start on silence, behind the whole 5.1 file
    _assert_joined(
        "upmix",
        frames[10 * RATE :],
        _into_layout(L.LAYOUT_4_0, whole, "upmix"),
        9 * RATE,
    )


async def test_a_mono_and_a_stereo_item_next_to_a_5_1_item_play_as_placed_from_silence(
    mass: MusicAssistant, pulling_player: PlayerProtocol, tmp_path: Path
) -> None:
    """A mono item is placed as a stereo one, and a stereo item behind a 5.1 item as from silence."""
    stereo = _bass(3)
    mono = stereo[:, :1]
    paths = [tmp_path / f"{index}.flac" for index in range(4)]
    files: list[tuple[Path, AudioFormat, float]] = [
        (paths[0], _write_flac(paths[0], mono), 3),
        (paths[1], _write_flac(paths[1], stereo), 3),
        (paths[2], write_tones(paths[2], 6, 3, OTHER_TONES), 3),
        (paths[3], _write_flac(paths[3], stereo), 3),
    ]
    items = await load_files(mass, pulling_player, files)

    pcm, pcm_format = await _pull(mass, items[0], 6, FlowLayout(L.LAYOUT_4_0, "upmix"))

    frames = _frames(pcm, pcm_format)
    assert len(frames) == 12 * RATE
    np.testing.assert_allclose(
        frames[: 3 * RATE], _into_layout(L.LAYOUT_4_0, mono, "upmix"), atol=JOINED
    )
    # the 5.1 item left no end to start on: the item behind it starts on silence
    np.testing.assert_allclose(
        frames[9 * RATE :], _into_layout(L.LAYOUT_4_0, stereo, "upmix"), atol=JOINED
    )


async def test_the_tracks_of_an_album_play_as_one_in_the_layout_of_a_queue_that_crossfades(
    mass: MusicAssistant,
    pulling_player: PlayerProtocol,
    tmp_path: Path,
    built_args: list[list[str]],
    stream_log: list[tuple[str, str]],
) -> None:
    """A track that was read ahead for a fade that does not play starts on the end before it."""
    _crossfade(mass, 3)
    whole = _bass(16)
    items = await _load_cut(mass, pulling_player, tmp_path, whole, [8 * RATE])
    album = Album(item_id="1", provider="library", name="Album", provider_mappings=set())
    for item in items:
        item.origin = QueueItemOrigin(container=ItemMapping.from_item(album))
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation

    pcm, pcm_format = await _pull(mass, items[0], 6, FlowLayout(L.LAYOUT_4_0, "upmix"))

    _assert_joined(
        "upmix", _frames(pcm, pcm_format), _into_layout(L.LAYOUT_4_0, whole, "upmix"), 8 * RATE
    )
    # each file is still decoded once
    assert _opened_files(built_args) == ["0.flac", "1.flac"]
    # the track was read ahead for its fade and read again, and its play is reported once
    assert [stream_log.count((event, "1.flac")) for event in ("read", "started", "streamed")] == [
        2,
        1,
        1,
    ]
