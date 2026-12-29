"""A 5.1 file to a player that lists 5.1 in another codec than the one its music goes out in."""

from __future__ import annotations

import asyncio
import re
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
from music_assistant.controllers.streams.hls_stream import PLAYLIST_NAME
from music_assistant.helpers.ffmpeg import DOLBY_DIGITAL_CODECS
from music_assistant.models.player_protocol import Delivery, PlayableFormat, PlayerProtocol
from tests.controllers.streams.multi_channel_rig import (
    LEVEL,
    OTHER_SURROUND_TONES,
    OTHER_TONES,
    RATE,
    SESSION_ID,
    SURROUND_TONES,
    TONES,
    add_demo_players,
    assert_tones,
    channel_tones,
    decode,
    load_files,
    played_in,
    wait_for_queue,
    write_tones,
)

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant

PLAYER_ID = "demo_0"
OTHER_PLAYER_ID = "demo_1"
STEREO_FORMATS = [
    PlayableFormat(ContentType.WAV, (44100, RATE), (16,)),
    PlayableFormat(ContentType.FLAC, (44100, RATE), (16, 24), (Delivery.HLS,)),
    PlayableFormat(ContentType.MP3, (44100, RATE), (16,)),
]
DOLBY_DIGITAL = PlayableFormat(ContentType.EAC3, (RATE,), (16,), (Delivery.HLS,), channels=(2, 6))
# the formats of the player of these tests: music in stereo, 5.1 in Dolby Digital Plus only
SOUNDBAR_FORMATS = [*STEREO_FORMATS, DOLBY_DIGITAL]


@pytest.fixture
async def soundbar(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> PlayerProtocol:
    """
    Return a player set to 5.1 that takes it in Dolby Digital Plus, next to a second player.

    :param mass: The booted server the players are of.
    :param monkeypatch: Gives the first player its formats.
    """
    await add_demo_players(mass, 2)
    # the level of a file is the level of its stream
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_TRACKS, VolumeNormalizationMode.DISABLED
    )
    player = await wait_for_queue(mass, PLAYER_ID)
    await wait_for_queue(mass, OTHER_PLAYER_ID)
    _give_formats(monkeypatch, player, SOUNDBAR_FORMATS)
    # it takes its next item ahead of time and plays gapless, so its item streams crossfade
    player.supported_features.update({PlayerFeature.ENQUEUE, PlayerFeature.GAPLESS_PLAYBACK})
    mass.config.set_protocol_value(PLAYER_ID, CONF_PLAYBACK_METHOD, PlaybackMethod.PLAYER_QUEUE)
    mass.config.set_protocol_value(
        PLAYER_ID, CONF_PLAYBACK_QUALITY, PlaybackQuality.LOSSLESS_COMPRESSED
    )
    mass.config.set_protocol_value(PLAYER_ID, CONF_OUTPUT_CHANNELS, MULTI_CHANNEL_LAYOUTS[6])
    return player


def _give_formats(
    monkeypatch: pytest.MonkeyPatch, player: PlayerProtocol, playable: list[PlayableFormat]
) -> None:
    """
    Make a player one that states the formats it plays.

    :param monkeypatch: Sets the formats.
    :param player: The player.
    :param playable: The formats.
    """
    player_type = type(player)
    formats = player_type.playable_formats
    declares = player_type.declares_supported_sample_rates
    monkeypatch.setattr(
        player_type,
        "playable_formats",
        property(lambda self: playable if self is player else formats.fget(self)),  # type: ignore[attr-defined]
    )
    monkeypatch.setattr(
        player_type,
        "declares_supported_sample_rates",
        property(lambda self: self is player or declares.fget(self)),  # type: ignore[attr-defined]
    )


async def _load(
    mass: MusicAssistant,
    player: PlayerProtocol,
    tmp_path: Path,
    *files: tuple[int, tuple[int, ...]],
    seconds: float = 2,
) -> list[QueueItem]:
    """
    Put tone files on the queue of a player and return their queue items.

    :param mass: The booted server.
    :param player: The player.
    :param tmp_path: Where the files are written.
    :param files: The channel count and the tones of each file.
    :param seconds: Length of each file.
    """
    loaded = []
    for number, (channels, tones) in enumerate(files):
        path = tmp_path / f"{number}_{channels}.flac"
        loaded.append((path, write_tones(path, channels, seconds, tones), seconds))
    return await load_files(mass, player, loaded)


async def _stream_url(
    mass: MusicAssistant,
    item: QueueItem,
    session_id: str = SESSION_ID,
    queue_index: int | None = None,
) -> str:
    """
    Return the url the player of these tests is given for a queue item.

    :param mass: The booted server.
    :param item: The queue item.
    :param session_id: The playback session the item is played in.
    :param queue_index: The queue position the url names, None for the item itself.
    """
    return await mass.streams.resolve_stream_url(
        PLAYER_ID,
        PlayerMedia(
            uri=item.uri,
            media_type=MediaType.TRACK,
            source_id=item.queue_id,
            queue_item_id=item.queue_item_id,
            queue_session_id=session_id,
        ),
        queue_index=queue_index,
    )


def _url_codec(url: str) -> str:
    """Return the codec a stream url names."""
    return url.removesuffix(f"/{PLAYLIST_NAME}").rsplit(".", 1)[-1]


async def _fetch_hls(mass: MusicAssistant, url: str, channels: int) -> tuple[bytes, AudioFormat]:
    """
    Fetch an HLS stream with its length as a player does and return it as PCM.

    :param mass: The booted server.
    :param url: The url of its playlist.
    :param channels: The channel count the stream must have.
    """
    assert url.endswith(f"/{PLAYLIST_NAME}")

    async def _get(part: str) -> bytes:
        async with mass.http_session.get(url.removesuffix(PLAYLIST_NAME) + part) as response:
            assert response.status == 200, await response.text()
            return await response.read()

    async with asyncio.timeout(60):
        playlist = (await _get(PLAYLIST_NAME)).decode()
        assert "#EXT-X-ENDLIST" in playlist
        (init,) = re.findall(r'#EXT-X-MAP:URI="([^"]+)"', playlist)
        parts = [line for line in playlist.splitlines() if line and not line.startswith("#")]
        return decode(b"".join([await _get(part) for part in (init, *parts)]), channels)


async def test_a_5_1_file_goes_out_in_the_codec_that_carries_5_1(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """A 5.1 file is sent as Dolby Digital Plus over HLS, with every channel in place."""
    (item,) = await _load(mass, soundbar, tmp_path, (6, SURROUND_TONES), seconds=10)

    url = await _stream_url(mass, item)
    pcm, pcm_format = await _fetch_hls(mass, url, 6)

    assert url.endswith(f"/{PLAYER_ID}.eac3/{PLAYLIST_NAME}")
    assert mass.streams.queue_item_codec(soundbar, item) == ContentType.EAC3
    assert mass.streams.audio.queue_item_channel_count(item) == 6
    assert pcm_format.sample_rate == RATE
    # the stream declares the length of the file, in frames of the codec that hold it
    frame_samples = DOLBY_DIGITAL_CODECS[ContentType.EAC3].frame_samples
    assert len(pcm) == -(-10 * RATE // frame_samples) * frame_samples * 6 * 4
    found = channel_tones(pcm, pcm_format)
    assert [list(tones) for tones in found] == [[tone] for tone in SURROUND_TONES]
    for channel, tone in enumerate(SURROUND_TONES):
        assert found[channel][tone] == pytest.approx(LEVEL, rel=0.05)


async def test_a_stereo_file_keeps_the_codec_of_its_player(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """Stereo music goes out as before: in the codec of the playback quality, in stereo."""
    (item,) = await _load(mass, soundbar, tmp_path, (2, TONES))

    url = await _stream_url(mass, item)
    pcm, pcm_format = await _fetch_hls(mass, url, 2)

    assert url.endswith(f"/{PLAYER_ID}.flac/{PLAYLIST_NAME}")
    assert mass.streams.queue_item_codec(soundbar, item) == ContentType.FLAC
    assert mass.streams.audio.queue_item_channel_count(item) == 2
    assert soundbar.layout_channel_count() is None
    assert_tones(pcm, pcm_format, played_in(2, 2))


@pytest.mark.parametrize("channels", [1, 2, 4, 6, 8])
async def test_the_codec_follows_the_channels_of_the_source(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path, channels: int
) -> None:
    """Every source with more than two channels goes out in the codec that carries the layout."""
    (item,) = await _load(mass, soundbar, tmp_path, (channels, TONES))

    assert _url_codec(await _stream_url(mass, item)) == ("eac3" if channels > 2 else "flac")


async def test_a_player_set_to_stereo_gets_its_own_codec(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """A 5.1 file is folded to stereo in the codec of the player while it is set to stereo."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_OUTPUT_CHANNELS, "stereo")
    (item,) = await _load(mass, soundbar, tmp_path, (6, TONES))

    url = await _stream_url(mass, item)
    pcm, pcm_format = await _fetch_hls(mass, url, 2)

    assert _url_codec(url) == "flac"
    assert_tones(pcm, pcm_format, played_in(6, 2))


async def test_a_player_that_leads_others_gets_its_own_codec(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """One stream for several players stays stereo, in the codec of the player."""
    soundbar._attr_group_members = [PLAYER_ID, OTHER_PLAYER_ID]
    soundbar.update_state()
    (item,) = await _load(mass, soundbar, tmp_path, (6, TONES))

    assert _url_codec(await _stream_url(mass, item)) == "flac"
    assert mass.streams.audio.queue_item_channel_count(item) == 2


async def test_a_queue_that_plays_as_one_stream_keeps_its_codec(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """The stream of a whole queue stays in the codec of the player, whatever its items hold."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_PLAYBACK_METHOD, PlaybackMethod.CONTINUOUS)
    (item,) = await _load(mass, soundbar, tmp_path, (6, TONES))

    assert _url_codec(await _stream_url(mass, item)) == "flac"
    assert mass.streams.queue_item_codec(soundbar, item) == ContentType.FLAC


async def test_an_item_without_a_length_keeps_the_codec_of_its_player(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """An item that would go out as a stream without a length stays in the codec of the player."""
    (item,) = await _load(mass, soundbar, tmp_path, (6, TONES))
    item.duration = None

    assert _url_codec(await _stream_url(mass, item)) == "flac"


async def test_an_item_whose_channels_are_not_known_keeps_the_codec_and_nothing_stands(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """Without stream details the codec of the player is named, until they are there."""
    (item,) = await _load(mass, soundbar, tmp_path, (6, TONES))
    details, item.streamdetails = item.streamdetails, None

    before = await _stream_url(mass, item)
    item.streamdetails = details
    after = await _stream_url(mass, item)

    assert _url_codec(before) == "flac"
    assert _url_codec(after) == "eac3"


async def test_an_item_plays_in_5_1_under_a_url_that_was_made_before_it_was_known(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """A player that holds the url of an item further on in the queue gets that item in 5.1."""
    _first, item = await _load(
        mass, soundbar, tmp_path, (2, TONES), (6, SURROUND_TONES), seconds=10
    )
    details, item.streamdetails = item.streamdetails, None
    held_url = await _stream_url(mass, item, queue_index=1)
    item.streamdetails = details

    pcm, pcm_format = await _fetch_hls(mass, held_url, 6)

    assert held_url.endswith(f"/pos/1/{PLAYER_ID}.flac/{PLAYLIST_NAME}")
    assert [list(tones) for tones in channel_tones(pcm, pcm_format)] == [
        [tone] for tone in SURROUND_TONES
    ]
    # the url it would get now goes to the same stream
    new_url = await _stream_url(mass, item, queue_index=1)
    assert _url_codec(new_url) == "eac3"
    assert (await _fetch_hls(mass, new_url, 6))[0] == pcm


async def test_a_stereo_item_that_took_a_position_plays_in_the_codec_of_the_player(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """The url of a position that held a 5.1 item gives the stereo item there now in FLAC."""
    surround, stereo = await _load(mass, soundbar, tmp_path, (6, SURROUND_TONES), (2, TONES))
    held_url = await _stream_url(mass, surround, queue_index=0)
    mass.player_queues.queue_data(surround.queue_id).items = [stereo, surround]

    pcm, pcm_format = await _fetch_hls(mass, held_url, 2)

    assert _url_codec(held_url) == "eac3"
    assert_tones(pcm, pcm_format, played_in(2, 2))


async def test_an_item_keeps_its_hls_stream_when_its_codec_becomes_one_without_hls(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """The url of an HLS stream is answered in the codec it names when no other one is HLS."""
    (item,) = await _load(mass, soundbar, tmp_path, (2, TONES))
    url = await _stream_url(mass, item)
    mass.config.set_protocol_value(PLAYER_ID, CONF_PLAYBACK_QUALITY, PlaybackQuality.COMPRESSED)

    pcm, pcm_format = await _fetch_hls(mass, url, 2)

    assert mass.streams.queue_item_codec(soundbar, item) == ContentType.MP3
    assert_tones(pcm, pcm_format, played_in(2, 2))


async def test_the_codec_of_an_item_stands_for_its_playback_session(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """An item keeps the codec its url named, and is asked about again in a new session."""
    surround, stereo = await _load(mass, soundbar, tmp_path, (6, TONES), (2, TONES))
    urls = [await _stream_url(mass, item) for item in (surround, stereo)]
    assert [_url_codec(url) for url in urls] == ["eac3", "flac"]

    # the files are read again, while the player still asks for 5.1
    for item, channels in ((surround, 2), (stereo, 6)):
        assert item.streamdetails is not None
        item.streamdetails.audio_format.channels = channels
    assert [await _stream_url(mass, item) for item in (surround, stereo)] == urls

    # and the player is set to stereo while the session plays
    mass.config.set_protocol_value(PLAYER_ID, CONF_OUTPUT_CHANNELS, "stereo")
    assert [await _stream_url(mass, item) for item in (surround, stereo)] == urls
    assert mass.streams.queue_item_codec(soundbar, surround) == ContentType.EAC3
    assert mass.streams.queue_item_codec(soundbar, stereo) == ContentType.FLAC
    mass.player_queues.queue_data(surround.queue_id).session_id = "next session"
    assert _url_codec(await _stream_url(mass, surround, "next session")) == "flac"


async def test_a_player_that_lists_the_layout_in_its_own_codec_keeps_that_codec(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A player whose music already goes out in 5.1 is streamed as before."""
    _give_formats(
        monkeypatch,
        soundbar,
        [
            PlayableFormat(ContentType.FLAC, (44100, RATE), (16, 24), channels=(2, 6)),
            PlayableFormat(ContentType.MP3, (44100, RATE), (16,)),
            DOLBY_DIGITAL,
        ],
    )
    surround, stereo = await _load(mass, soundbar, tmp_path, (6, TONES), (2, TONES))

    assert (await _stream_url(mass, surround)).endswith(f"/{PLAYER_ID}.flac")
    assert (await _stream_url(mass, stereo)).endswith(f"/{PLAYER_ID}.flac")
    assert mass.streams.audio.queue_item_channel_count(stereo) == 6
    assert soundbar.layout_channel_count() == 6


async def test_a_5_1_file_and_a_stereo_file_are_not_mixed(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """A crossfade is left out between two streams of different widths: they play gapless."""
    mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 3)
    mass.config.set_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, CrossfadeMode.STANDARD_CROSSFADE
    )
    surround, stereo = await _load(
        mass, soundbar, tmp_path, (6, SURROUND_TONES), (2, OTHER_TONES), seconds=10
    )
    mass.player_queues.set_crossfade(surround.queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(
        surround.queue_id, surround.queue_item_id
    )
    if preparation is not None:
        await preparation

    pcm, pcm_format = await _fetch_hls(mass, await _stream_url(mass, surround), 6)
    then_pcm, then_format = await _fetch_hls(mass, await _stream_url(mass, stereo), 2)

    assert [list(tones) for tones in channel_tones(pcm, pcm_format, start=9.25)] == [
        [tone] for tone in SURROUND_TONES
    ]
    assert_tones(then_pcm, then_format, [{OTHER_TONES[0]: LEVEL}, {OTHER_TONES[1]: LEVEL}])


async def test_two_5_1_files_are_mixed_in_5_1(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """A crossfade between two 5.1 files keeps every channel in place."""
    mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 3)
    mass.config.set_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, CrossfadeMode.STANDARD_CROSSFADE
    )
    first, _second = await _load(
        mass, soundbar, tmp_path, (6, SURROUND_TONES), (6, OTHER_SURROUND_TONES), seconds=10
    )
    mass.player_queues.set_crossfade(first.queue_id, True)
    preparation = mass.player_queues.prepare_next_audio_buffer(first.queue_id, first.queue_item_id)
    assert preparation is not None
    await preparation

    pcm, pcm_format = await _fetch_hls(mass, await _stream_url(mass, first), 6)

    mixed = channel_tones(pcm, pcm_format, start=8.25)
    assert [sorted(tones) for tones in mixed] == [
        sorted([SURROUND_TONES[channel], OTHER_SURROUND_TONES[channel]]) for channel in range(6)
    ]


async def test_an_item_that_lost_its_length_plays_on_as_a_live_stream_in_its_codec(
    mass: MusicAssistant, soundbar: PlayerProtocol, tmp_path: Path
) -> None:
    """An item whose url names the codec is a live HLS stream in it once it has no length."""
    (item,) = await _load(mass, soundbar, tmp_path, (6, SURROUND_TONES), seconds=10)
    url = await _stream_url(mass, item)
    assert item.streamdetails is not None
    item.streamdetails.allow_seek = False

    async def _get(part: str) -> bytes:
        async with mass.http_session.get(url.removesuffix(PLAYLIST_NAME) + part) as response:
            assert response.status == 200, await response.text()
            return await response.read()

    fetched: dict[str, bytes] = {}
    async with asyncio.timeout(60):
        # a player fetches each segment once it is listed, and the stream runs on with it
        while True:
            playlist = (await _get(PLAYLIST_NAME)).decode()
            for part in re.findall(r'URI="([^"]+)"|^([^#\n]+)$', playlist, re.MULTILINE):
                name = part[0] or part[1]
                if name not in fetched:
                    fetched[name] = await _get(name)
            if "#EXT-X-ENDLIST" in playlist:
                break
            await asyncio.sleep(0.2)
    pcm, pcm_format = decode(b"".join(fetched.values()), 6)

    assert "#EXT-X-PLAYLIST-TYPE:EVENT" in playlist
    # a segment is the frames of the codec that hold three seconds
    assert playlist.count("#EXTINF:3.008000,") == 3
    assert [list(tones) for tones in channel_tones(pcm, pcm_format)] == [
        [tone] for tone in SURROUND_TONES
    ]
