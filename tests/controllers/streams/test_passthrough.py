"""Audio passthrough of a local Dolby Atmos file to a player that decodes the format itself."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.dsp import DSPConfig, DSPState, GainFilter
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    MediaType,
    PlayerFeature,
    RepeatMode,
    SpatialFormat,
    StreamType,
    VolumeNormalizationMode,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_CROSSFADE_MODE,
    CONF_OUTPUT_CHANNELS,
    CONF_PASSTHROUGH_FORMATS,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYBACK_QUALITY,
    CONF_PLAYER_QUEUES,
    PlaybackMethod,
    PlaybackQuality,
)
from music_assistant.controllers.streams import passthrough
from music_assistant.controllers.streams.hls_stream import MEDIA_PLAYLIST_NAME, PLAYLIST_NAME
from music_assistant.helpers.ffmpeg import FFMpegStreamInfo, probe_audio_stream
from music_assistant.models.player_protocol import Delivery, PlayableFormat, PlayerProtocol
from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from music_assistant.providers.filesystem_local.constants import TRACK_EXTENSIONS
from tests.controllers.streams.multi_channel_rig import (
    RATE,
    SESSION_ID,
    TONES,
    add_demo_players,
    file_details,
    load_files,
    tone_pcm,
    wait_for_queue,
    write_tones,
)

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant_models.queue_item import QueueItem

    from music_assistant.mass import MusicAssistant

PLAYER_ID = "demo_0"
OTHER_PLAYER_ID = "demo_1"
ATMOS_PROFILE = "Dolby Digital Plus + Dolby Atmos"
FRAME_SAMPLES = 1536
# the frames of a segment of eight seconds
SEGMENT_FRAMES = 250
# long enough for a third segment, and a whole number of frames
SECONDS = 19.2
FRAMES = 600
BIT_RATE = 640
SOUNDBAR_FORMATS = [
    PlayableFormat(ContentType.FLAC, (44100, RATE), (16, 24), (Delivery.HLS,)),
    PlayableFormat(ContentType.MP3, (44100, RATE), (16,)),
    PlayableFormat(
        ContentType.EAC3,
        (RATE,),
        (16,),
        (Delivery.HLS,),
        channels=(2, 6),
        passthrough=True,
    ),
]


@pytest.fixture
def probed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """
    Return what a probe tells of an E-AC-3 file in place of what the file holds.

    FFmpeg has no encoder for Dolby Atmos, so its profile is set here.
    """
    told: dict[str, Any] = {"profile": ATMOS_PROFILE}

    async def _probe(path: str, **kwargs: Any) -> FFMpegStreamInfo | None:
        info = await probe_audio_stream(path, **kwargs)
        if info is not None and info.codec == ContentType.EAC3:
            for field, value in told.items():
                setattr(info, field, value)
        return info

    monkeypatch.setattr(passthrough, "probe_audio_stream", _probe)
    return told


@pytest.fixture
async def soundbar(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    probed: dict[str, Any],  # noqa: ARG001
) -> PlayerProtocol:
    """
    Return a player that plays Dolby Atmos itself and is set to get it passed through.

    :param mass: The booted server the player is of.
    :param monkeypatch: Gives the player its formats.
    :param probed: Makes the E-AC-3 files of these tests Dolby Atmos.
    """
    await add_demo_players(mass, 2)
    player = await wait_for_queue(mass, PLAYER_ID)
    await wait_for_queue(mass, OTHER_PLAYER_ID)
    monkeypatch.setattr(type(player), "playable_formats", SOUNDBAR_FORMATS)
    monkeypatch.setattr(type(player), "declares_supported_sample_rates", True)
    player.supported_features.update({PlayerFeature.ENQUEUE, PlayerFeature.GAPLESS_PLAYBACK})
    for key, value in (
        (CONF_PLAYBACK_METHOD, PlaybackMethod.PLAYER_QUEUE),
        (CONF_PLAYBACK_QUALITY, PlaybackQuality.LOSSLESS_COMPRESSED),
        (CONF_OUTPUT_CHANNELS, "5.1"),
        (CONF_PASSTHROUGH_FORMATS, ["dolby_atmos"]),
    ):
        mass.config.set_protocol_value(PLAYER_ID, key, value)
    return player


@pytest.fixture
async def file_source(mass: MusicAssistant, tmp_path: Path) -> str:
    """
    Return the instance id of a local file provider on the folder of a test.

    :param mass: The booted server.
    :param tmp_path: The folder.
    """
    config = await mass.config._create_provider_instance(
        "filesystem_local", {"path": str(tmp_path), "content_type": "music"}
    )
    return config.instance_id


def _write_dolby_digital(
    path: Path, *, channels: int = 6, tones: tuple[int, ...] = TONES, cover: bool = False
) -> AudioFormat:
    """
    Write a Dolby Digital Plus file with one tone per channel and return its format.

    :param path: The file to write, in the container its extension names.
    :param channels: The channel count of the file.
    :param tones: The tone of each channel.
    :param cover: Whether a picture is the first stream of the file, ahead of its audio.
    """
    source = path.with_suffix(".pcm")
    source.write_bytes(tone_pcm(channels, SECONDS, tones))
    layout = "5.1" if channels == 6 else "stereo"
    picture = ["-f", "lavfi", "-i", "color=red:size=32x32:rate=1"] if cover else []
    subprocess.run(  # noqa: S603
        [
            *("ffmpeg", "-y", "-v", "error"),
            *("-f", "f32le", "-ar", str(RATE), "-channel_layout", layout, "-i", str(source)),
            *picture,
            *(["-map", "1:v", "-c:v", "mjpeg", "-frames:v", "1"] if cover else []),
            *("-map", "0:a", "-c:a", "eac3", "-b:a", f"{BIT_RATE}k"),
            *("-metadata", "title=The title of the track", str(path)),
        ],
        check=True,
        capture_output=True,
    )
    source.unlink()
    # what a scan of a file with a cover makes of it
    return AudioFormat(
        content_type=ContentType.MP4,
        codec_type=ContentType.UNKNOWN if cover else ContentType.EAC3,
        sample_rate=RATE,
        channels=channels,
    )


async def _load(
    mass: MusicAssistant,
    player: PlayerProtocol,
    source: str,
    *files: tuple[Path, AudioFormat],
    changes: dict[str, Any] | None = None,
) -> list[QueueItem]:
    """
    Put files on the queue of a player, as items that are ready to play.

    :param mass: The booted server.
    :param player: The player.
    :param source: The provider the files are of.
    :param files: The path and the format of each file.
    :param changes: What to change in the first item before it is made ready.
    """
    items = await load_files(mass, player, [(*file, SECONDS) for file in files])
    for key, value in (changes or {}).items():
        setattr(items[0], key, value)
    for item in items:
        assert item.streamdetails is not None
        item.streamdetails.provider = source
        item.streamdetails.duration = item.duration
        await mass.streams.audio.get_stream_details(item)
    return items


async def _load_atmos(
    mass: MusicAssistant, player: PlayerProtocol, source: str, tmp_path: Path, **kwargs: Any
) -> QueueItem:
    """
    Put one Atmos file on the queue of a player, as an item that is ready to play.

    :param mass: The booted server.
    :param player: The player.
    :param source: The provider the file is of.
    :param tmp_path: The folder of that provider.
    :param kwargs: What `_load` takes.
    """
    path = tmp_path / "atmos.mp4"
    (item,) = await _load(mass, player, source, (path, _write_dolby_digital(path)), **kwargs)
    return item


async def _get(mass: MusicAssistant, url: str) -> bytes:
    """Return the body of a url of the stream server."""
    async with mass.http_session.get(url) as response:
        assert response.status == 200, await response.text()
        return await response.read()


def _item_url(mass: MusicAssistant, item: QueueItem) -> str:
    """Return the url the parts of the HLS stream of an item are under."""
    return (
        f"{mass.streams.base_url}/single/{SESSION_ID}/{item.queue_id}/{item.queue_item_id}"
        f"/{PLAYER_ID}.eac3/"
    )


def _multivariant_playlist(media_playlist: str) -> str:
    """Return the playlist of a passed through item, which names its media playlist."""
    return (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-INDEPENDENT-SEGMENTS\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Dolby Atmos",DEFAULT=YES,'
        f'AUTOSELECT=YES,CHANNELS="16/JOC",URI="{media_playlist}"\n'
        f'#EXT-X-STREAM-INF:BANDWIDTH={BIT_RATE * 1000},CODECS="ec-3",AUDIO="audio"\n'
        f"{media_playlist}\n"
    )


async def _fetch(
    mass: MusicAssistant, item: QueueItem, parts: slice = slice(None)
) -> tuple[str, bytes, list[bytes]]:
    """
    Fetch the HLS stream of an item as a player does.

    :param mass: The booted server.
    :param item: The queue item.
    :param parts: The segments to fetch.
    :return: The playlist that lists the segments, the init segment and the segments.
    """
    url = await mass.streams.resolve_stream_url(
        PLAYER_ID,
        PlayerMedia(
            uri=item.uri,
            media_type=MediaType.TRACK,
            source_id=item.queue_id,
            queue_item_id=item.queue_item_id,
            queue_session_id=SESSION_ID,
        ),
    )
    base = url.removesuffix(PLAYLIST_NAME)
    async with asyncio.timeout(60):
        playlist = (await _get(mass, url)).decode()
        if "#EXT-X-STREAM-INF:" in playlist:
            playlist = (await _get(mass, base + playlist.splitlines()[-1])).decode()
        (init,) = re.findall(r'#EXT-X-MAP:URI="([^"]+)"', playlist)
        names = [line for line in playlist.splitlines() if line and not line.startswith("#")]
        return (
            playlist,
            await _get(mass, base + init),
            [await _get(mass, base + name) for name in names[parts]],
        )


def _frames(source: Path | bytes) -> list[str]:
    """Return a hash of every compressed audio frame of a file."""
    shown = subprocess.run(  # noqa: S603
        [
            *("ffprobe", "-v", "error", "-select_streams", "a:0", "-show_packets"),
            *("-show_data_hash", "md5", "-show_entries", "packet=data_hash", "-of", "json"),
            "-" if isinstance(source, bytes) else str(source),
        ],
        input=source if isinstance(source, bytes) else None,
        check=True,
        capture_output=True,
    )
    return [packet["data_hash"] for packet in json.loads(shown.stdout)["packets"]]


def _playlist_seconds(playlist: str) -> list[float]:
    """Return the length of each segment a playlist lists."""
    return [float(seconds) for seconds in re.findall(r"#EXTINF:([\d.]+),", playlist)]


@pytest.mark.parametrize("extension", ["mp4", "ec3", "mka"])
async def test_the_player_gets_every_frame_of_the_file_untouched(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    extension: str,
) -> None:
    """The segments hold the frames of the file, whatever its container, at its real length."""
    path = tmp_path / f"atmos.{extension}"
    (item,) = await _load(mass, soundbar, file_source, (path, _write_dolby_digital(path)))
    frames = _frames(path)
    assert len(frames) == FRAMES

    playlist, init, segments = await _fetch(mass, item)

    assert mass.streams.passes_through(item)
    assert _playlist_seconds(playlist) == [8.0, 8.0, 3.2]
    assert _frames(init + b"".join(segments)) == frames
    assert [len(_frames(init + segment)) for segment in segments] == [250, 250, 100]
    # nothing of it was decoded
    assert item.streamdetails is not None
    assert item.streamdetails.buffer is None
    assert not item.streamdetails.stream_error


async def test_two_runs_of_the_copy_give_the_same_segments(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """A segment that is asked for on its own is the one a run from the start gives."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)
    _, init, segments = await _fetch(mass, item)
    mass.streams._hls_streams = type(mass.streams._hls_streams)()

    _, second_init, (last,) = await _fetch(mass, item, slice(2, None))

    assert second_init == init
    assert last == segments[2]


async def test_the_playlist_of_the_item_tells_that_it_is_atmos(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """The url of the item gives the multivariant playlist, which names the one with the segments."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)
    base = _item_url(mass, item)

    playlist = (await _get(mass, base + PLAYLIST_NAME)).decode()
    media_playlist = (await _get(mass, base + MEDIA_PLAYLIST_NAME)).decode()

    assert playlist == _multivariant_playlist("media.m3u8")
    assert media_playlist == (
        "#EXTM3U\n"
        "#EXT-X-VERSION:7\n"
        "#EXT-X-TARGETDURATION:8\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n"
        "#EXT-X-INDEPENDENT-SEGMENTS\n"
        '#EXT-X-MAP:URI="init.mp4"\n'
        "#EXTINF:8.000000,\n0.m4s\n"
        "#EXTINF:8.000000,\n1.m4s\n"
        "#EXTINF:3.200000,\n2.m4s\n"
        "#EXT-X-ENDLIST\n"
    )


async def test_the_media_playlist_is_that_of_the_play_it_was_named_in(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """Its url keeps the start and the round, also once the next play of the item is loaded."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)
    assert item.streamdetails is not None
    item.streamdetails.seek_position = 11
    base = _item_url(mass, item)

    unnamed = (await _get(mass, f"{base}{PLAYLIST_NAME}")).decode()
    first = (await _get(mass, f"{base}{PLAYLIST_NAME}?round=1")).decode()
    # the next play of an item that repeats itself starts at its start
    item.streamdetails.seek_position = 0
    repeat = (await _get(mass, f"{base}{PLAYLIST_NAME}?round=2")).decode()
    first_media = (await _get(mass, base + first.splitlines()[-1])).decode()
    repeat_media = (await _get(mass, base + repeat.splitlines()[-1])).decode()

    assert unnamed == _multivariant_playlist("media.m3u8?start=11")
    assert first == _multivariant_playlist("media.m3u8?start=11&round=1")
    assert repeat == _multivariant_playlist("media.m3u8?round=2")
    assert "\n0.m4s?start=11\n" in first_media
    assert len(_playlist_seconds(first_media)) == 2
    assert "?" not in repeat_media
    assert _playlist_seconds(repeat_media) == [8.0, 8.0, 3.2]


async def test_both_playlists_are_of_one_play(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They come from one stream, and the item loads once and is served once."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)
    base = _item_url(mass, item)
    loaded = MagicMock(wraps=mass.player_queues.track_loaded_in_buffer)
    monkeypatch.setattr(mass.player_queues, "track_loaded_in_buffer", loaded)
    served = MagicMock(wraps=mass.streams._queue_stream_requests.mark_served_to_end)
    monkeypatch.setattr(mass.streams._queue_stream_requests, "mark_served_to_end", served)
    made = MagicMock(wraps=mass.streams._passthrough_hls_stream)
    monkeypatch.setattr(mass.streams, "_passthrough_hls_stream", made)

    await _get(mass, base + PLAYLIST_NAME)
    # the setting counts from the next play on
    mass.config.set_protocol_value(PLAYER_ID, CONF_PASSTHROUGH_FORMATS, [])
    await _get(mass, base + MEDIA_PLAYLIST_NAME)
    loaded.assert_not_called()
    _, init, segments = await _fetch(mass, item)

    assert _frames(init + b"".join(segments)) == _frames(tmp_path / "atmos.mp4")
    made.assert_called_once()
    loaded.assert_called_once_with(item.queue_id, item.queue_item_id)
    served.assert_called_once_with(item.queue_id, SESSION_ID, item.queue_item_id)


async def test_an_encode_in_the_same_codec_has_no_multivariant_playlist(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    probed: dict[str, Any],
) -> None:
    """The url of an item in 5.1 that is encoded again gives the playlist with the segments."""
    probed["profile"] = "Dolby Digital Plus"
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    playlist = (await _get(mass, f"{_item_url(mass, item)}{PLAYLIST_NAME}?round=0")).decode()

    assert not mass.streams.passes_through(item)
    assert playlist.startswith("#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:8\n")
    assert '\n#EXT-X-MAP:URI="init.mp4"\n' in playlist
    assert "\n0.m4s\n" in playlist
    assert "STREAM-INF" not in playlist
    assert MEDIA_PLAYLIST_NAME not in playlist


@pytest.mark.parametrize("extension", ["mp4", "ec3", "mka"])
async def test_a_start_at_a_position_starts_on_the_frame_that_plays_there(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    extension: str,
) -> None:
    """A stream from 11 seconds holds every frame from the one that plays there on."""
    path = tmp_path / f"atmos.{extension}"
    (item,) = await _load(mass, soundbar, file_source, (path, _write_dolby_digital(path)))
    assert item.streamdetails is not None
    item.streamdetails.seek_position = 11
    first_frame = 11 * RATE // FRAME_SAMPLES

    playlist, init, segments = await _fetch(mass, item)

    assert _frames(init + b"".join(segments)) == _frames(path)[first_frame:]
    assert sum(_playlist_seconds(playlist)) == pytest.approx(
        (FRAMES - first_frame) * FRAME_SAMPLES / RATE
    )


async def test_the_init_segment_is_that_of_the_file(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """The box that describes the codec comes from the file, not from an encode of silence."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    _, init, _ = await _fetch(mass, item, slice(0))

    described = (tmp_path / "atmos.mp4").read_bytes()
    start = described.index(b"dec3") - 4
    size = int.from_bytes(described[start : start + 4])
    assert described[start : start + size] in init


async def test_a_file_that_opens_with_its_cover_is_passed_through(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """The audio of a file counts, also when a scan of its first stream found a picture."""
    path = tmp_path / "cover.mp4"
    (item,) = await _load(
        mass, soundbar, file_source, (path, _write_dolby_digital(path, cover=True))
    )

    _, init, segments = await _fetch(mass, item, slice(1))

    assert mass.streams.passes_through(item)
    assert item.streamdetails is not None
    assert item.streamdetails.audio_format.codec_type == ContentType.EAC3
    assert _frames(init + segments[0]) == _frames(path)[:SEGMENT_FRAMES]


@pytest.mark.parametrize(
    "told",
    [
        {"profile": None},
        {"profile": "Dolby Digital Plus"},
        {"channels": 2},
        {"channels": 8},
        {"sample_rate": 44100},
        {"codec": ContentType.AC3},
        {"duration": None},
    ],
    ids=str,
)
async def test_only_an_atmos_file_in_5_1_at_48_khz_qualifies(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    probed: dict[str, Any],
    told: dict[str, Any],
) -> None:
    """Any other codec, profile, channel count or sample rate gets the normal stream."""
    probed.update(told)

    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    assert not mass.streams.passes_through(item)


async def test_a_file_without_atmos_gets_the_normal_stream(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    probed: dict[str, Any],
) -> None:
    """The real profile of a plain 5.1 E-AC-3 file is not that of Atmos: it is encoded again."""
    probed.clear()
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    _, init, segments = await _fetch(mass, item, slice(1))

    assert not mass.streams.passes_through(item)
    assert not set(_frames(init + segments[0])) & set(_frames(tmp_path / "atmos.mp4"))


async def test_a_file_its_provider_does_not_open_gets_the_normal_stream(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A WebDAV or cloud drive leaves its path for ffmpeg to open: its file is not local."""
    monkeypatch.setattr(LocalFileSystemProvider, "open_local_file", AsyncMock(return_value=None))

    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    assert not mass.streams.passes_through(item)


async def test_a_streaming_provider_never_qualifies(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The audio of a music service is not passed through, also not from a file it opens."""
    monkeypatch.setattr(LocalFileSystemProvider, "is_streaming_provider", True)

    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    assert not mass.streams.passes_through(item)


@pytest.mark.parametrize(
    "changes",
    [
        {"stream_type": StreamType.HTTP},
        {"media_type": MediaType.PODCAST_EPISODE},
        {"path": []},
    ],
    ids=str,
)
async def test_only_a_track_in_one_local_file_qualifies(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    changes: dict[str, Any],
) -> None:
    """Another media type, a url and a set of parts are never probed for it."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)
    details = item.streamdetails
    assert details is not None
    for key, value in changes.items():
        setattr(details, key, value)

    assert await passthrough.PassthroughFiles(mass.streams.audio).identify(details) is None


async def test_nothing_is_passed_through_unless_the_user_picked_it(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """Without the setting an Atmos file is not even looked at, and plays as before."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_PASSTHROUGH_FORMATS, [])

    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    assert not mass.streams.passes_through(item)
    assert mass.streams.audio.passthrough_files.get(item.streamdetails) is None
    assert mass.streams.queue_item_codec(soundbar, item) == ContentType.EAC3


async def test_a_player_that_does_not_declare_the_format_gets_the_normal_stream(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored choice does nothing on a player that no longer declares the format."""
    monkeypatch.setattr(
        type(soundbar),
        "playable_formats",
        [
            *SOUNDBAR_FORMATS[:2],
            PlayableFormat(ContentType.EAC3, (RATE,), (16,), (Delivery.HLS,), channels=(2, 6)),
        ],
    )

    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    assert not mass.streams.passes_through(item)


async def test_a_player_set_to_stereo_gets_the_normal_stream(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """The file needs the 5.1 output of the player."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_OUTPUT_CHANNELS, "stereo")

    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    assert not mass.streams.passes_through(item)


async def test_a_group_gets_the_normal_stream(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """One stream for several players is never a passthrough."""
    soundbar._attr_group_members = [PLAYER_ID, OTHER_PLAYER_ID]
    soundbar.update_state()

    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    assert not mass.streams.passes_through(item)


async def test_a_player_that_gets_company_gets_the_normal_stream(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """An item that was to be passed through goes out as usual once the player leads a group."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)
    assert mass.streams.passes_through(item)

    soundbar._attr_group_members = [PLAYER_ID, OTHER_PLAYER_ID]
    soundbar.update_state()

    assert not mass.streams.passes_through(item)
    assert mass.streams.queue_item_codec(soundbar, item) == ContentType.FLAC


async def test_a_queue_that_plays_as_one_stream_gets_the_normal_stream(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """A continuous stream is one encode of all its items."""
    mass.config.set_protocol_value(PLAYER_ID, CONF_PLAYBACK_METHOD, PlaybackMethod.CONTINUOUS)

    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    assert not mass.streams.passes_through(item)


@pytest.mark.parametrize(
    "changes", [{"extra_attributes": {"playback_speed": 1.5}}, {"duration": None}], ids=str
)
async def test_another_speed_or_no_length_gives_the_normal_stream(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    changes: dict[str, Any],
) -> None:
    """The file plays at normal speed, as an HLS stream that lists its length."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path, changes=changes)

    assert not mass.streams.passes_through(item)


async def test_an_overlay_gives_the_normal_stream(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """A sound effect can not be mixed into a file that is not decoded."""
    assert soundbar.player is not None
    queue_id = mass.player_queues.queue_id_for(soundbar.player.player_id)
    queue = mass.player_queues.queue_data(queue_id).queue
    queue.overlay_enabled, queue.overlay_source = True, MagicMock()

    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    assert not mass.streams.passes_through(item)


async def test_a_fade_into_the_item_gives_the_normal_stream(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """An item whose start is being mixed by the item before it plays that mix."""
    assert soundbar.player is not None
    queue_id = mass.player_queues.queue_id_for(soundbar.player.player_id)
    mass.streams.audio._crossfade_pending[queue_id] = ("atmos.mp4", asyncio.Event())

    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    assert not mass.streams.passes_through(item)


async def test_the_answer_stands_for_the_playback_session(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """An item keeps its stream while its session plays, and is asked about again in the next."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)
    mass.config.set_protocol_value(PLAYER_ID, CONF_PASSTHROUGH_FORMATS, [])
    assert mass.streams.passes_through(item)

    mass.player_queues.queue_data(item.queue_id).session_id = "next session"

    assert not mass.streams.passes_through(item)


@pytest.mark.parametrize("atmos_first", [True, False])
async def test_a_passed_through_item_is_never_crossfaded(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    atmos_first: bool,
) -> None:
    """Neither the end nor the start of an Atmos item is mixed with its neighbour in 5.1."""
    mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, 3)
    mass.config.set_raw_core_config_value(
        CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, CrossfadeMode.STANDARD_CROSSFADE
    )
    atmos, plain = tmp_path / "atmos.mp4", tmp_path / "plain.flac"
    files = [(atmos, _write_dolby_digital(atmos)), (plain, write_tones(plain, 6, SECONDS))]
    items = await _load(mass, soundbar, file_source, *(files if atmos_first else reversed(files)))
    mass.player_queues.set_crossfade(items[0].queue_id, True)

    assert [mass.streams.passes_through(item) for item in items] == [atmos_first, not atmos_first]
    assert not mass.streams.audio.crossfade_allowed(
        items[0],
        crossfade_mode=CrossfadeMode.STANDARD_CROSSFADE,
        protocol_id=PLAYER_ID,
        next_queue_item=items[1],
        sample_rate=RATE,
        next_sample_rate=RATE,
    )
    # and the frames of the Atmos item arrive whole with crossfade on
    _, init, segments = await _fetch(mass, items[0 if atmos_first else 1])
    assert _frames(init + b"".join(segments)) == _frames(atmos)


async def test_a_repeated_item_is_passed_through_with_crossfade_on(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """A file has no mixes, so a queue that repeats it can serve the same stream again."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)
    mass.player_queues.queue_data(item.queue_id).queue.repeat_mode = RepeatMode.ONE
    mass.player_queues.set_crossfade(item.queue_id, True)

    _, init, segments = await _fetch(mass, item)

    assert _frames(init + b"".join(segments)) == _frames(tmp_path / "atmos.mp4")


async def test_the_setting_wins_over_the_dsp_and_the_report_tells_so(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """With DSP and volume normalization on, the file still goes out as it is."""
    assert soundbar.player is not None
    player_id = soundbar.player.player_id
    await mass.config.save_dsp_config(
        player_id, DSPConfig(enabled=True, filters=[GainFilter(enabled=True, gain=-12)])
    )
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)

    _, init, segments = await _fetch(mass, item)

    assert _frames(init + b"".join(segments)) == _frames(tmp_path / "atmos.mp4")
    details = item.streamdetails
    assert details is not None
    assert details.audio_format.codec_type == ContentType.EAC3
    assert details.audio_format.channels == 6
    assert details.audio_format.spatial_format == SpatialFormat.DOLBY_ATMOS
    assert details.volume_normalization_mode == VolumeNormalizationMode.DISABLED
    chain = details.audio_processing
    assert chain is not None
    assert chain.queue_processing is not None
    assert chain.queue_processing.normalization is None
    assert chain.queue_processing.crossfade_mode == CrossfadeMode.DISABLED
    (output,) = chain.outputs
    assert output.player_ids == [player_id]
    assert output.dsp.state == DSPState.DISABLED
    assert not output.dsp.filters
    assert output.output_format is not None
    assert output.output_format.content_type == ContentType.EAC3
    assert (output.output_format.sample_rate, output.output_format.channels) == (RATE, 6)
    assert output.output_format.bit_rate == BIT_RATE
    assert output.output_format.spatial_format == SpatialFormat.DOLBY_ATMOS
    assert output.fidelity.bit_perfect


async def test_playback_starts_and_goes_on_without_decoded_audio(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Nothing waits for PCM of the item, and the queue learns that it was loaded and served.

    The buffer of the item after it is made ready while the item plays.
    """
    atmos, plain = tmp_path / "atmos.mp4", tmp_path / "plain.flac"
    item, after = await _load(
        mass,
        soundbar,
        file_source,
        (atmos, _write_dolby_digital(atmos)),
        (plain, write_tones(plain, 2, SECONDS)),
    )
    loaded = MagicMock(wraps=mass.player_queues.track_loaded_in_buffer)
    monkeypatch.setattr(mass.player_queues, "track_loaded_in_buffer", loaded)

    await mass.player_queues._load_item(item, is_start=True)
    assert item.streamdetails is not None
    item.streamdetails.seek_position = 0
    await _fetch(mass, item)
    async with asyncio.timeout(10):
        while after.streamdetails is None or after.streamdetails.buffer is None:
            await asyncio.sleep(0.05)

    loaded.assert_called_with(item.queue_id, item.queue_item_id)
    assert item.streamdetails.buffer is None
    assert mass.streams._queue_stream_requests.served_to_end(
        item.queue_id, SESSION_ID, item.queue_item_id
    )


async def test_a_passed_through_item_is_not_decoded_ahead(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """The preparation of the next item makes no buffer for one that is passed through."""
    plain, atmos = tmp_path / "plain.flac", tmp_path / "atmos.mp4"
    first, after = await _load(
        mass,
        soundbar,
        file_source,
        (plain, write_tones(plain, 2, SECONDS)),
        (atmos, _write_dolby_digital(atmos)),
    )

    preparation = mass.player_queues.prepare_next_audio_buffer(first.queue_id, first.queue_item_id)
    assert preparation is not None
    await preparation

    assert mass.streams.passes_through(after)
    assert after.streamdetails is not None
    assert after.streamdetails.buffer is None


async def test_a_stream_that_carries_the_item_some_other_way_is_decoded(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """A reader of the decoded audio gets it, also of an item that was to be passed through."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)
    assert mass.streams.passes_through(item)
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=RATE, bit_depth=16, channels=2
    )

    audio = [chunk async for chunk in mass.streams.audio.get_queue_item_stream(item, pcm_format)]

    assert sum(map(len, audio)) == pytest.approx(SECONDS * RATE * 4, rel=0.01)


async def test_the_next_item_is_made_ready_once(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The requests after the first in the last minute of an item do not load the next again."""
    first_path, second_path = tmp_path / "atmos.mp4", tmp_path / "atmos_2.mp4"
    item, _ = await _load(
        mass,
        soundbar,
        file_source,
        (first_path, _write_dolby_digital(first_path)),
        (second_path, _write_dolby_digital(second_path)),
    )
    prepare = MagicMock(wraps=mass.player_queues.prepare_next_audio_buffer)
    monkeypatch.setattr(mass.player_queues, "prepare_next_audio_buffer", prepare)

    _, _, segments = await _fetch(mass, item)

    assert len(segments) == 3
    prepare.assert_called_once_with(item.queue_id, item.queue_item_id)


@pytest.mark.parametrize(
    ("name", "probes"),
    [("track.flac", 0), ("track.MP3", 0), ("track", 0), ("track.m4a", 1), ("track.EC3", 1)],
)
async def test_only_a_file_that_can_hold_the_format_is_probed(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,  # noqa: ARG001
    file_source: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    probes: int,
) -> None:
    """The extension of a file tells whether it is worth the read of a probe."""
    path = tmp_path / name
    path.touch()
    probe = AsyncMock(return_value=None)
    monkeypatch.setattr(passthrough, "probe_audio_stream", probe)
    details = file_details(path, AudioFormat(content_type=ContentType.UNKNOWN), file_source)

    assert await passthrough.PassthroughFiles(mass.streams.audio).identify(details) is None

    assert probe.await_count == probes


def test_the_local_source_scans_every_file_that_can_hold_a_format() -> None:
    """An extension that is never in the library would be listed for nothing."""
    for passthrough_format in passthrough.PASSTHROUGH_FORMATS:
        assert passthrough_format.extensions <= TRACK_EXTENSIONS


@pytest.mark.parametrize("part", ["init.mp4", "0.m4s"])
async def test_a_file_that_is_gone_fails_the_item(
    mass: MusicAssistant,
    soundbar: PlayerProtocol,
    file_source: str,
    tmp_path: Path,
    part: str,
) -> None:
    """A request for either part of a removed file tells the queue that its source failed."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)
    base = _item_url(mass, item)
    await _get(mass, base + PLAYLIST_NAME)
    (tmp_path / "atmos.mp4").unlink()

    # a probe of the part counts for nothing
    async with mass.http_session.head(base + part):
        assert not mass.player_queues.queue_data(item.queue_id).failed_source_items
    async with mass.http_session.get(base + part) as response:
        assert response.status == 404

    assert item.streamdetails is not None
    assert item.streamdetails.stream_error
    assert not item.available
    assert mass.player_queues.queue_data(item.queue_id).failed_source_items == {item.queue_item_id}


async def test_the_copy_leaves_out_the_tags_of_the_file(
    mass: MusicAssistant, soundbar: PlayerProtocol, file_source: str, tmp_path: Path
) -> None:
    """The init segment describes the stream alone, without the tags of the file."""
    item = await _load_atmos(mass, soundbar, file_source, tmp_path)
    assert b"The title of the track" in (tmp_path / "atmos.mp4").read_bytes()

    _, init, _ = await _fetch(mass, item, slice(0))

    assert b"The title of the track" not in init
