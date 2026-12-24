"""Files in 5.1 and 7.1 through the stream routes of a booted server, to a player that plays them."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerFeature,
    VolumeNormalizationMode,
)
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_CROSSFADE_MODE,
    CONF_OUTPUT_CHANNELS,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYBACK_QUALITY,
    CONF_PLAYER_QUEUES,
    CONF_VOLUME_NORMALIZATION_TRACKS,
    MULTI_CHANNEL_LAYOUTS,
    PlaybackMethod,
    PlaybackQuality,
)
from music_assistant.controllers.players.helpers import AnnounceData
from music_assistant.models.player_protocol import PlayableFormat, PlayerProtocol
from tests.controllers.streams.multi_channel_rig import (
    OTHER_TONES,
    RATE,
    SESSION_ID,
    TONES,
    add_demo_players,
    assert_tones,
    channel_tones,
    decode,
    fetch_stream,
    in_place,
    load_files,
    played_in,
    wait_for_queue,
    write_tones,
)

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant_models.media_items import AudioFormat

    from music_assistant.mass import MusicAssistant

PLAYER_ID = "demo_0"
STEREO_PLAYER_ID = "demo_1"
# the formats the player of these tests plays: every channel count in FLAC and in WAV
WIDE_FORMATS = [
    PlayableFormat(ContentType.WAV, (44100, RATE), (16, 24), channels=(2, 6, 8)),
    PlayableFormat(ContentType.FLAC, (44100, RATE), (16, 24), channels=(2, 6, 8)),
    PlayableFormat(ContentType.MP3, (44100, RATE), (16,)),
]
QUALITY = {
    ContentType.FLAC: PlaybackQuality.LOSSLESS_COMPRESSED,
    ContentType.WAV: PlaybackQuality.LOSSLESS_UNCOMPRESSED,
    ContentType.MP3: PlaybackQuality.COMPRESSED,
}


@pytest.fixture
async def wide_player(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> PlayerProtocol:
    """
    Return a player that plays 5.1 and 7.1 on its own, next to a second one that plays stereo.

    :param mass: The booted server the players are of.
    :param monkeypatch: Gives the first player its formats.
    """
    await add_demo_players(mass, 2)
    # the level of a file is the level of its stream
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_TRACKS, VolumeNormalizationMode.DISABLED
    )
    player = await wait_for_queue(mass, PLAYER_ID)
    await wait_for_queue(mass, STEREO_PLAYER_ID)
    player_type = type(player)
    formats = player_type.playable_formats
    declares = player_type.declares_supported_sample_rates
    monkeypatch.setattr(
        player_type,
        "playable_formats",
        property(lambda self: WIDE_FORMATS if self is player else formats.fget(self)),  # type: ignore[attr-defined]
    )
    monkeypatch.setattr(
        player_type,
        "declares_supported_sample_rates",
        property(lambda self: self is player or declares.fget(self)),  # type: ignore[attr-defined]
    )
    # a player that syncs others itself plays stereo
    player.supported_features.discard(PlayerFeature.SET_MEMBERS)
    # it takes its next item ahead of time and plays gapless, so its item streams crossfade
    player.supported_features.update({PlayerFeature.ENQUEUE, PlayerFeature.GAPLESS_PLAYBACK})
    return player


def _play_in(
    mass: MusicAssistant,
    player: PlayerProtocol,
    channels: int,
    codec: ContentType = ContentType.FLAC,
) -> None:
    """Set the output channels and the playback quality of a player."""
    mass.config.set_protocol_value(
        player.protocol_id, CONF_OUTPUT_CHANNELS, MULTI_CHANNEL_LAYOUTS.get(channels, "stereo")
    )
    mass.config.set_protocol_value(player.protocol_id, CONF_PLAYBACK_QUALITY, QUALITY[codec])


@pytest.fixture(params=["flac", "wav", "pcm"])
def codec(
    request: pytest.FixtureRequest, wide_player: PlayerProtocol, monkeypatch: pytest.MonkeyPatch
) -> ContentType:
    """
    Return the codec the player is streamed in: FLAC, WAV, or WAV as raw PCM without a header.

    :param request: Names the codec.
    :param wide_player: The player.
    :param monkeypatch: Makes the player one that reads no WAV header.
    """
    if request.param == "pcm":
        reads_header = type(wide_player).reads_wav_header
        monkeypatch.setattr(
            type(wide_player),
            "reads_wav_header",
            property(lambda self: self is not wide_player and reads_header.fget(self)),  # type: ignore[attr-defined]
        )
        return ContentType.WAV
    return ContentType(request.param)


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize("channels", [6, 8])
async def test_a_file_plays_in_the_layout_of_its_player(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    channels: int,
    codec: ContentType,
    route: str,
) -> None:
    """A 5.1 or 7.1 file reaches a player that plays that layout with every channel in place."""
    _play_in(mass, wide_player, channels, codec)
    audio_format = write_tones(tmp_path / "wide.flac", channels, 2)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "wide.flac", audio_format, 2)])

    pcm, pcm_format = await fetch_stream(mass, route, item, wide_player, channels)

    assert pcm_format.sample_rate == RATE
    assert_tones(pcm, pcm_format, in_place(channels))


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize("channels", [6, 8])
async def test_a_crossfade_keeps_the_layout(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    channels: int,
    codec: ContentType,
    route: str,
) -> None:
    """Two files that are crossfaded keep every channel in place, in the mix as well."""
    _play_in(mass, wide_player, channels, codec)
    mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 3)
    mass.config.set_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, CrossfadeMode.STANDARD_CROSSFADE
    )
    first = write_tones(tmp_path / "first.flac", channels, 10)
    second = write_tones(tmp_path / "second.flac", channels, 10, OTHER_TONES)
    items = await load_files(
        mass,
        wide_player,
        [(tmp_path / "first.flac", first, 10), (tmp_path / "second.flac", second, 10)],
    )
    mass.player_queues.set_crossfade(items[0].queue_id, True)
    # the audio of the second file is ready ahead of the boundary, as it is for a queue that
    # plays in real time
    preparation = mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    )
    assert preparation is not None
    await preparation

    pcm, pcm_format = await fetch_stream(mass, route, items[0], wide_player, channels)

    assert_tones(pcm, pcm_format, in_place(channels))
    mixed = channel_tones(pcm, pcm_format, start=8.25)
    assert [sorted(tones) for tones in mixed] == [
        [TONES[channel], OTHER_TONES[channel]] for channel in range(channels)
    ]
    if route == "flow":
        assert_tones(pcm, pcm_format, in_place(channels, OTHER_TONES), start=11)


@pytest.mark.parametrize("stream_channels", [2, 6, 8])
@pytest.mark.parametrize("source_channels", [1, 2, 4, 6, 8])
async def test_every_source_plays_in_the_layout_of_its_player(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    source_channels: int,
    stream_channels: int,
) -> None:
    """A narrower file keeps its channels in a wider stream, a wider one is folded into it."""
    _play_in(mass, wide_player, stream_channels)
    audio_format = write_tones(tmp_path / "file.flac", source_channels, 2)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "file.flac", audio_format, 2)])

    pcm, pcm_format = await fetch_stream(mass, "single", item, wide_player, stream_channels)

    assert_tones(pcm, pcm_format, played_in(source_channels, stream_channels))


@pytest.mark.parametrize("stream_channels", [6, 8])
async def test_a_queue_of_every_source_plays_as_one_stream_in_the_layout_of_its_player(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    stream_channels: int,
    codec: ContentType,
) -> None:
    """Files of every channel count play after each other in one stream of one layout."""
    _play_in(mass, wide_player, stream_channels, codec)
    queued = [2, 6, 1, 8, 4]
    files = []
    for source_channels in queued:
        path = tmp_path / f"{source_channels}.flac"
        files.append((path, write_tones(path, source_channels, 2), 2.0))
    items = await load_files(mass, wide_player, files)

    pcm, pcm_format = await fetch_stream(mass, "flow", items[0], wide_player, stream_channels)

    # every frame of every file, and each file heard where its turn is
    assert len(pcm) == len(queued) * 2 * pcm_format.pcm_sample_size
    for index, source_channels in enumerate(queued):
        assert_tones(
            pcm, pcm_format, played_in(source_channels, stream_channels), start=2 * index + 0.25
        )


@pytest.mark.parametrize("flow", [False, True])
@pytest.mark.parametrize("channels", [6, 8])
async def test_a_player_that_pulls_pcm_gets_its_layout(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path, channels: int, flow: bool
) -> None:
    """The PCM a provider pulls for a player holds every channel of its layout in place."""
    _play_in(mass, wide_player, channels)
    mass.config.set_protocol_value(
        PLAYER_ID,
        CONF_PLAYBACK_METHOD,
        PlaybackMethod.CONTINUOUS if flow else PlaybackMethod.PLAYER_QUEUE,
    )
    audio_format = write_tones(tmp_path / "wide.flac", channels, 2)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "wide.flac", audio_format, 2)])
    assert item.streamdetails is not None
    if flow:
        pcm_format = await mass.streams.audio.select_flow_pcm_format(
            wide_player, item.streamdetails
        )
    else:
        pcm_format = await mass.streams.audio.select_pcm_format(
            wide_player, item.streamdetails, crossfade_enabled=False
        )
    media = PlayerMedia(
        uri=item.uri,
        media_type=MediaType.FLOW_STREAM if flow else MediaType.TRACK,
        source_id=item.queue_id,
        queue_item_id=item.queue_item_id,
        queue_session_id=SESSION_ID,
    )

    pcm = b"".join(
        [chunk async for chunk in mass.streams.get_stream(media, pcm_format, player_id=PLAYER_ID)]
    )

    assert pcm_format.channels == channels
    assert len(pcm) % (channels * pcm_format.bit_depth // 8) == 0
    assert_tones(pcm, pcm_format, in_place(channels))


@pytest.mark.parametrize("route", ["single", "flow"])
@pytest.mark.parametrize(("first_channels", "then_channels"), [(2, 6), (6, 2), (6, 8)])
async def test_audio_buffered_in_another_width_is_not_played(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    first_channels: int,
    then_channels: int,
    route: str,
) -> None:
    """Audio that was buffered before the output channels of its player changed is read again."""
    _play_in(mass, wide_player, first_channels)
    first = write_tones(tmp_path / "first.flac", 8, 2)
    second = write_tones(tmp_path / "second.flac", 8, 2, OTHER_TONES)
    items = await load_files(
        mass,
        wide_player,
        [(tmp_path / "first.flac", first, 2), (tmp_path / "second.flac", second, 2)],
    )
    # the first file was played, and the second one buffered ahead, in the first width
    await fetch_stream(mass, "single", items[0], wide_player, first_channels)
    if preparation := mass.player_queues.prepare_next_audio_buffer(
        items[0].queue_id, items[0].queue_item_id
    ):
        await preparation
    assert items[1].streamdetails is not None
    assert items[1].streamdetails.buffer is not None

    _play_in(mass, wide_player, then_channels)
    played = [await fetch_stream(mass, route, items[0], wide_player, then_channels)]
    if route == "single":
        played.append(await fetch_stream(mass, route, items[1], wide_player, then_channels))

    assert_tones(*played[0], played_in(8, then_channels))
    expected_second = [
        {OTHER_TONES[TONES.index(tone)]: level for tone, level in tones.items()}
        for tones in played_in(8, then_channels)
    ]
    assert_tones(*played[-1], expected_second, start=2.25 if route == "flow" else 0.25)


async def test_audio_prepared_in_another_width_is_prepared_again(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path
) -> None:
    """The audio of the next item that waits in stereo is read again once its player plays 5.1."""
    _play_in(mass, wide_player, 2)
    first = write_tones(tmp_path / "first.flac", 6, 2)
    second = write_tones(tmp_path / "second.flac", 6, 2, OTHER_TONES)
    items = await load_files(
        mass,
        wide_player,
        [(tmp_path / "first.flac", first, 2), (tmp_path / "second.flac", second, 2)],
    )
    queues = mass.player_queues
    preparation = queues.prepare_next_audio_buffer(items[0].queue_id, items[0].queue_item_id)
    assert preparation is not None
    await preparation
    assert items[1].streamdetails is not None
    in_stereo = items[1].streamdetails.buffer
    assert in_stereo is not None
    assert in_stereo.pcm_format.channels == 2
    # the audio that waits is good for the stream it was prepared for
    assert queues.prepare_next_audio_buffer(items[0].queue_id, items[0].queue_item_id) is None

    _play_in(mass, wide_player, 6)
    preparation = queues.prepare_next_audio_buffer(items[0].queue_id, items[0].queue_item_id)

    assert preparation is not None
    await preparation
    in_5_1 = items[1].streamdetails.buffer
    assert in_5_1 is not None
    assert in_5_1 is not in_stereo
    assert in_5_1.pcm_format.channels == 6


@pytest.mark.parametrize("channels", [6, 8])
@pytest.mark.parametrize("clip_channels", [1, 2])
async def test_an_announcement_plays_on_the_front_pair(
    mass: MusicAssistant,
    wide_player: PlayerProtocol,
    tmp_path: Path,
    channels: int,
    clip_channels: int,
) -> None:
    """An announcement to a player that plays 5.1 or 7.1 comes in that layout, on its front pair."""
    write_tones(tmp_path / "clip.flac", clip_channels, 2)
    mass.streams.announcement_renderer._by_player[wide_player.protocol_id] = AnnounceData(
        announcement_url=str(tmp_path / "clip.flac"),
        pre_announce=False,
        pre_announce_url="",
        announce_player_id=None,
    )
    url = f"{mass.streams.base_url}/announcement/{wide_player.protocol_id}.flac"

    async def _announcement(stream_channels: int) -> tuple[bytes, AudioFormat]:
        _play_in(mass, wide_player, stream_channels)
        async with asyncio.timeout(60), mass.http_session.get(url) as response:
            assert response.status == 200, await response.text()
            return decode(await response.read(), stream_channels)

    as_stereo = channel_tones(*await _announcement(2))
    pcm, pcm_format = await _announcement(channels)

    # a clip of one channel plays on both speakers of the pair
    assert [sorted(tones) for tones in as_stereo] == [
        [TONES[0]],
        [TONES[min(clip_channels, 2) - 1]],
    ]
    assert_tones(pcm, pcm_format, [*as_stereo, *({} for _ in range(channels - 2))])


async def test_a_lossy_stream_stays_stereo(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path
) -> None:
    """A player that plays 5.1 gets stereo in a codec it lists no 5.1 for."""
    _play_in(mass, wide_player, 6, ContentType.MP3)
    audio_format = write_tones(tmp_path / "wide.flac", 6, 2)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "wide.flac", audio_format, 2)])

    pcm, pcm_format = await fetch_stream(mass, "single", item, wide_player, 2)

    assert [sorted(tones) for tones in channel_tones(pcm, pcm_format)] == [
        sorted(tones) for tones in played_in(6, 2)
    ]


@pytest.mark.usefixtures("wide_player")
async def test_a_player_that_lists_no_wide_format_stays_stereo(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """A stored 5.1 plays as stereo on a player whose formats list no six channels."""
    stereo_player = mass.players.get_protocol(STEREO_PLAYER_ID)
    assert stereo_player is not None
    _play_in(mass, stereo_player, 6)
    audio_format = write_tones(tmp_path / "wide.flac", 6, 2)
    (item,) = await load_files(mass, stereo_player, [(tmp_path / "wide.flac", audio_format, 2)])

    pcm, pcm_format = await fetch_stream(mass, "single", item, stereo_player, 2)

    assert_tones(pcm, pcm_format, played_in(6, 2))


async def test_a_player_that_syncs_others_stays_stereo(
    mass: MusicAssistant, wide_player: PlayerProtocol, tmp_path: Path
) -> None:
    """A player that syncs other players itself gets stereo, alone as well."""
    wide_player.supported_features.add(PlayerFeature.SET_MEMBERS)
    _play_in(mass, wide_player, 6)
    audio_format = write_tones(tmp_path / "wide.flac", 6, 2)
    (item,) = await load_files(mass, wide_player, [(tmp_path / "wide.flac", audio_format, 2)])

    pcm, pcm_format = await fetch_stream(mass, "single", item, wide_player, 2)

    assert_tones(pcm, pcm_format, played_in(6, 2))
