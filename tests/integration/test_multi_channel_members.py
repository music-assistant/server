"""
The members of a player and the channel count of its streams, on the demo players of a booted server.

The first demo player lists 5.1 and 7.1 and gets such a stream only when it plays alone at
the start of that stream. The tests stand in for the devices: they fetch the streams a
player was told to play.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import threading
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    PlaybackState,
    PlayerFeature,
    VolumeNormalizationMode,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem

from music_assistant.constants import (
    CONF_CROSSFADE_DURATION,
    CONF_CROSSFADE_MODE,
    CONF_ENTRY_OUTPUT_CHANNELS,
    CONF_OUTPUT_CHANNELS,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYBACK_QUALITY,
    CONF_PLAYER_QUEUES,
    CONF_STEREO_SOURCES,
    CONF_VOLUME_NORMALIZATION_TRACKS,
    MULTI_CHANNEL_LAYOUTS,
    STEREO_SOURCES_ALL_SPEAKERS,
    STEREO_SOURCES_FRONT_SPEAKERS,
    PlaybackMethod,
    PlaybackQuality,
)
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from tests.controllers.streams.multi_channel_rig import (
    LAYOUTS,
    OTHER_TONES,
    RATE,
    TONES,
    assert_tones,
    channel_tones,
    decode,
    file_details,
    file_provider,
    front_pair,
    in_place,
    played_in,
    tone_pcm,
    write_tones,
)

from .conftest import demo_players, wait_for

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from music_assistant_models.player import PlayerMedia

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol

# a file of two parts holds TONES in its first part and OTHER_TONES from there on, so the
# tones of a stream tell where in the file it starts
FIRST_PART = 5.0
SECOND_PART = 25.0
# a position in the second part
POSITION = 8
# the time a reaction to a change of members would take to reach a device
SETTLE = 1.0
# the standard crossfade of the queues that crossfade, in seconds
CROSSFADE = 5

type Command = tuple[str, str, Any]
type File = tuple[Path, AudioFormat, float]
type Audio = tuple[bytes, AudioFormat]


@dataclass
class _Devices:
    """
    The demo players of a booted server, with every command they were given.

    :param mass: The booted server.
    :param players: The players of the demo devices, the one that lists 5.1 and 7.1 first.
    :param commands: The protocol, the name and the detail of each command, in order: the
        stream URL of a play_media and of an enqueue_next_media, the added and the removed
        members of a set_members.
    :param buffers_read: The file and the channel count of each audio buffer a stream read,
        in order.
    """

    mass: MusicAssistant
    players: list[Player]
    commands: list[Command] = field(default_factory=list)
    buffers_read: list[tuple[str, int]] = field(default_factory=list)

    def protocol(self, player: Player) -> PlayerProtocol:
        """Return the protocol of a demo player."""
        assert player.own_protocol is not None
        return player.own_protocol

    def queue_id(self, player: Player) -> str:
        """Return the id of the queue of a player."""
        return self.mass.player_queues.queue_id_for(player.player_id)

    def stream_urls(self, command: str = "play_media") -> list[str]:
        """
        Return the stream URL of each start of a stream a player was given.

        :param command: The command that gave the URL: play_media or enqueue_next_media.
        """
        return [detail for _, name, detail in self.commands if name == command]

    async def play(self, player: Player, files: list[File], index: int = 0) -> str:
        """
        Play files from the queue of a player and return the URL of the stream it was given.

        :param player: The player.
        :param files: The path, the format and the length in seconds of each file.
        :param index: The file the queue starts at.
        """
        queue_id = self.queue_id(player)
        items = []
        for path, audio_format, seconds in files:
            details = file_details(path, audio_format, file_provider(self.mass))
            details.queue_id = queue_id
            details.duration = seconds
            details.allow_seek = details.can_seek = True
            items.append(
                QueueItem(
                    queue_id=queue_id,
                    queue_item_id=path.name,
                    name=path.name,
                    duration=seconds,
                    streamdetails=details,
                )
            )
        await self.mass.player_queues.load(queue_id, items, keep_remaining=False, keep_played=False)
        for item in items:
            queue_item = self.mass.player_queues.get_item(queue_id, item.queue_item_id)
            assert queue_item is not None
            queue_item.streamdetails = item.streamdetails
        self.commands.clear()
        await self.mass.player_queues.play_index(queue_id, items[index].queue_item_id)
        return self.stream_urls()[-1]

    async def started(self, command: str = "play_media") -> str:
        """
        Return the URL of the last start of a stream a player was given, once there is one.

        :param command: The command that gives the URL: play_media or enqueue_next_media.
        """
        assert await wait_for(lambda: bool(self.stream_urls(command)), 15), self.commands
        return self.stream_urls(command)[-1]

    async def set_member(self, leader: Player, member: Player, plays_along: bool) -> None:
        """
        Let a player play along with another one, or stop that.

        :param leader: The player that leads.
        :param member: The player that plays along.
        :param plays_along: Whether the member joins; it leaves otherwise.
        """
        if plays_along:
            await self.mass.players.cmd_group(member.player_id, leader.player_id)
        else:
            await self.mass.players.cmd_ungroup(member.player_id)

    def is_buffered(self, player: Player, queue_item_id: str) -> bool:
        """
        Return whether the audio of an item in the queue of a player is ready to be read.

        :param player: The player.
        :param queue_item_id: The id of the queue item.
        """
        item = self.mass.player_queues.get_item(self.queue_id(player), queue_item_id)
        details = item.streamdetails if item else None
        return bool(details and details.buffer and details.buffer.ready.is_set())

    def takes_next_track_ahead(self, player: Player) -> None:
        """Let the device of a player take its next track ahead of time and play gapless."""
        protocol = self.protocol(player)
        protocol._attr_supported_features.update(
            {PlayerFeature.ENQUEUE, PlayerFeature.GAPLESS_PLAYBACK}
        )
        self.mass.config.set_protocol_value(
            protocol.protocol_id, CONF_PLAYBACK_METHOD, PlaybackMethod.PLAYER_QUEUE
        )
        protocol.update_state()

    def crossfades(
        self, player: Player, mode: CrossfadeMode = CrossfadeMode.STANDARD_CROSSFADE
    ) -> None:
        """
        Let the queue of a player crossfade its tracks.

        :param player: The player.
        :param mode: The crossfade mode of the queue.
        """
        config = self.mass.config
        config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_DURATION, CROSSFADE)
        config.set_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_CROSSFADE_MODE, mode)
        self.mass.player_queues.set_crossfade(self.queue_id(player), True)
        queue = self.mass.player_queues.get(self.queue_id(player))
        assert queue is not None
        assert self.mass.streams.get_crossfade_mode(queue) == mode

    async def fetch(
        self, url: str, after_start: Callable[[], Awaitable[None]] | None = None
    ) -> Audio:
        """
        Fetch a whole stream as a player does and return it as PCM.

        :param url: The URL a player was given.
        :param after_start: What happens once the player has the start of the stream.
        """
        body = bytearray()
        async with asyncio.timeout(60), self.mass.http_session.get(url) as response:
            assert response.status == 200, await response.text()
            async for chunk in response.content.iter_any():
                body += chunk
                if after_start is not None and len(body) > 300_000:
                    await after_start()
                    after_start = None
        assert after_start is None, (
            f"the stream ended after {len(body)} bytes, before what follows its start"
        )
        return _as_pcm(bytes(body))

    async def fetch_start(self, url: str) -> Audio:
        """
        Fetch the start of a stream as a player does and return it as PCM.

        :param url: The URL a player was given.
        """
        body = bytearray()
        async with asyncio.timeout(30), self.mass.http_session.get(url) as response:
            assert response.status == 200, await response.text()
            async for chunk in response.content.iter_any():
                body += chunk
                # over a second of audio in every format of these tests
                if len(body) > 1_600_000:
                    break
        return _as_pcm(bytes(body))

    async def fetch_two_tracks(
        self, player: Player, url: str, before_first_ends: Callable[[], Awaitable[None]]
    ) -> tuple[Audio, Audio]:
        """
        Fetch the stream of a track and that of the next track its device took ahead of time.

        :param player: The player.
        :param url: The URL of the first track.
        :param before_first_ends: What happens while the first track plays, once the audio of
            the second one is ready, as it is for a queue that plays in real time.
        """

        async def while_first_plays() -> None:
            # within the time a stream waits for the audio of its source
            assert await wait_for(lambda: self.is_buffered(player, "second.flac"), 15), (
                "the audio of the second track is not ready"
            )
            await before_first_ends()

        first = await self.fetch(url, after_start=while_first_plays)
        # the queue hands the next track over once the device fetched the first one
        return first, await self.fetch(await self.started("enqueue_next_media"))


def _as_pcm(audio: bytes) -> Audio:
    """
    Decode a WAV stream, or the start of one, to PCM in the channel count it states.

    :param audio: The stream.
    """
    probe = subprocess.run(
        [  # noqa: S607
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=channels",
            "-of",
            "csv=p=0",
            "-",
        ],
        input=audio,
        check=True,
        capture_output=True,
    )
    return decode(audio, int(probe.stdout.decode().strip()))


def _seconds(pcm: bytes, pcm_format: AudioFormat) -> float:
    """Return the length of PCM audio in seconds."""
    return len(pcm) / pcm_format.pcm_sample_size


def _tone_file(path: Path, channels: int, seconds: float, tones: tuple[int, ...] = TONES) -> File:
    """
    Write a FLAC file with one tone per channel.

    :param path: The file to write.
    :param channels: The channel count of the file.
    :param seconds: Length of the file.
    :param tones: The tone of each channel.
    """
    return path, write_tones(path, channels, seconds, tones), seconds


def _paced_file(path: Path, seconds: int, held_back: int) -> tuple[File, Callable[[], None]]:
    """
    Write a 5.1 tone file of which the end reaches its reader on request.

    The source of the track then delivers its audio over time, as that of a streaming
    provider does, so a test decides what happens before the track ends.

    :param path: The file to write.
    :param seconds: Length of the file.
    :param held_back: Length of the end that waits for the request, in seconds.
    :return: The file, and the call that lets its end through.
    """
    whole = path.with_suffix(".whole.flac")
    audio_format = write_tones(whole, 6, seconds)
    audio = whole.read_bytes()
    start = len(audio) * (seconds - held_back) // seconds
    os.mkfifo(path)
    end_may_follow = threading.Event()

    def feed() -> None:
        # opening the pipe waits for the server to read the file
        with suppress(OSError), path.open("wb") as pipe:
            pipe.write(audio[:start])
            pipe.flush()
            # a file of which the end is never asked for ends here, and its stream with it
            if end_may_follow.wait(60):
                pipe.write(audio[start:])

    threading.Thread(target=feed, daemon=True).start()
    return (path, audio_format, seconds), end_may_follow.set


def _write_parts(path: Path, channels: int) -> File:
    """
    Write a FLAC file of two parts, each with tones of its own in every channel.

    :param path: The file to write.
    :param channels: The channel count of the file.
    """
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "f32le",
            "-ar",
            str(RATE),
            "-channel_layout",
            LAYOUTS[channels],
            "-i",
            "-",
            "-c:a",
            "flac",
            "-sample_fmt",
            "s16",
            str(path),
        ],
        input=tone_pcm(channels, FIRST_PART) + tone_pcm(channels, SECOND_PART, OTHER_TONES),
        check=True,
        capture_output=True,
    )
    audio_format = AudioFormat(
        content_type=ContentType.FLAC, sample_rate=RATE, bit_depth=16, channels=channels
    )
    return path, audio_format, FIRST_PART + SECOND_PART


def _folded(channels: int, tones: tuple[int, ...] = TONES) -> list[dict[int, float]]:
    """
    Return what `assert_tones` expects of a 5.1 file folded to stereo, in a stream of a width.

    :param channels: The channel count of the stream: the front pair of a wide one holds the
        folded file.
    :param tones: The tone of each channel of the file.
    """
    sides = [
        {tones[TONES.index(tone)]: level for tone, level in side.items()}
        for side in played_in(6, 2)
    ]
    return [*sides, *({} for _ in range(channels - 2))]


def _played(channels: int, tones: tuple[int, ...] = TONES) -> list[dict[int, float]]:
    """
    Return what `assert_tones` expects of a 5.1 file in a stream that started in a width.

    :param channels: The channel count of the stream: 2 or 6.
    :param tones: The tone of each channel of the file.
    """
    return in_place(6, tones) if channels == 6 else _folded(2, tones)


def _tone_sets(pcm: bytes, pcm_format: AudioFormat, start: float) -> list[list[int]]:
    """
    Return the tones each channel of PCM audio holds in a tenth of a second.

    :param pcm: The audio.
    :param pcm_format: The format of the audio.
    :param start: Where the part that is measured starts, in seconds.
    """
    return [sorted(tones) for tones in channel_tones(pcm, pcm_format, start, seconds=0.1)]


@pytest.fixture
async def devices(e2e_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> _Devices:
    """
    Return the demo players of a booted server, the first one set to 5.1.

    :param e2e_mass: The booted server.
    :param monkeypatch: Records the commands the players are given.
    """
    mass = e2e_mass
    # the level of a file is the level of its stream
    mass.config.set_raw_core_config_value(
        "streams", CONF_VOLUME_NORMALIZATION_TRACKS, VolumeNormalizationMode.DISABLED
    )
    rig = _Devices(mass, demo_players(mass))
    protocol_type = type(rig.protocol(rig.players[0]))

    def recorded(name: str) -> Callable[..., Awaitable[None]]:
        command = getattr(protocol_type, name)

        async def call(self: PlayerProtocol, *args: Any, **kwargs: Any) -> None:
            rig.commands.append((self.protocol_id, name, _detail(*args, **kwargs)))
            await command(self, *args, **kwargs)

        return call

    for name in ("stop", "set_members"):
        monkeypatch.setattr(protocol_type, name, recorded(name))
    resolve_stream_url = mass.streams.resolve_stream_url

    async def play_media_url(player_id: str, *args: Any, **kwargs: Any) -> str:
        url = await resolve_stream_url(player_id, *args, **kwargs)
        rig.commands.append((player_id, "play_media", url))
        return url

    # a demo player resolves the URL of every play_media it gets
    monkeypatch.setattr(mass.streams, "resolve_stream_url", play_media_url)

    async def enqueue_next_media(self: PlayerProtocol, media: PlayerMedia) -> None:
        url = await resolve_stream_url(self.protocol_id, media)
        rig.commands.append((self.protocol_id, "enqueue_next_media", url))

    # a device that takes its next track ahead of time resolves the URL of that track
    monkeypatch.setattr(protocol_type, "enqueue_next_media", enqueue_next_media)
    get_stream = AudioBuffer.get_stream

    def read_buffer(self: AudioBuffer, *args: Any, **kwargs: Any) -> AsyncGenerator[bytes]:
        rig.buffers_read.append((Path(self.source_name).name, self.pcm_format.channels))
        return get_stream(self, *args, **kwargs)

    monkeypatch.setattr(AudioBuffer, "get_stream", read_buffer)
    # smart fades use the analysis, as on a server that has the provider for it
    monkeypatch.setattr(type(mass.streams.audio_analysis), "smart_fades_provider_available", True)
    for protocol_id in ("demo_0", "demo_1", "demo_2"):
        # WAV, of which the start of a stream decodes as it is
        mass.config.set_protocol_value(
            protocol_id, CONF_PLAYBACK_QUALITY, PlaybackQuality.LOSSLESS_UNCOMPRESSED
        )
    mass.config.set_protocol_value("demo_0", CONF_OUTPUT_CHANNELS, MULTI_CHANNEL_LAYOUTS[6])
    # every player knows by now which players it can group with
    for player in rig.players:
        player.update_state(force_update=True)
    await asyncio.sleep(0.5)
    return rig


def _detail(
    player_ids_to_add: list[str] | None = None, player_ids_to_remove: list[str] | None = None
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """Return the detail of a recorded stop or set_members: the added and removed members."""
    if player_ids_to_add is None and player_ids_to_remove is None:
        return None
    return tuple(player_ids_to_add or ()), tuple(player_ids_to_remove or ())


@pytest.mark.parametrize("channels", [6, 8])
async def test_a_player_that_plays_alone_gets_its_layout(
    devices: _Devices, tmp_path: Path, channels: int
) -> None:
    """The first demo player gets 5.1 and 7.1 while it plays alone, every channel in place."""
    leader = devices.players[0]
    devices.mass.config.set_protocol_value(
        "demo_0", CONF_OUTPUT_CHANNELS, MULTI_CHANNEL_LAYOUTS[channels]
    )

    url = await devices.play(leader, [_tone_file(tmp_path / "wide.flac", channels, 4)])

    assert_tones(*await devices.fetch_start(url), in_place(channels))


async def test_a_change_of_members_leaves_the_stream_alone_and_the_next_start_follows_it(
    devices: _Devices, tmp_path: Path
) -> None:
    """A new start is stereo while the player leads a member, and 5.1 again once it left."""
    mass = devices.mass
    leader, member, _ = devices.players
    files = [_write_parts(tmp_path / "wide.flac", 6)]
    url = await devices.play(leader, files)
    assert_tones(*await devices.fetch_start(url), in_place(6))
    session_id = mass.player_queues.queue_data(devices.queue_id(leader)).session_id
    devices.commands.clear()

    await devices.set_member(leader, member, plays_along=True)
    await asyncio.sleep(SETTLE)

    # the member joined, and nothing else reached a device
    assert devices.commands == [("demo_0", "set_members", (("demo_1",), ()))]
    assert mass.player_queues.queue_data(devices.queue_id(leader)).session_id == session_id
    assert leader.playback_state == PlaybackState.PLAYING
    url = await devices.play(leader, files)
    assert_tones(*await devices.fetch_start(url), _played(2))
    devices.commands.clear()

    await devices.set_member(leader, member, plays_along=False)
    await asyncio.sleep(SETTLE)

    assert devices.commands == [("demo_0", "set_members", ((), ("demo_1",)))]
    assert leader.playback_state == PlaybackState.PLAYING
    url = await devices.play(leader, files)
    assert_tones(*await devices.fetch_start(url), in_place(6))


@pytest.mark.parametrize(
    ("joins", "stereo_sources"),
    [
        (True, STEREO_SOURCES_FRONT_SPEAKERS),
        (True, STEREO_SOURCES_ALL_SPEAKERS),
        (False, STEREO_SOURCES_FRONT_SPEAKERS),
    ],
    ids=["join", "join-all-speakers", "leave"],
)
async def test_a_continuous_stream_keeps_its_layout_into_the_next_item(
    devices: _Devices, tmp_path: Path, joins: bool, stereo_sources: str
) -> None:
    """
    A continuous stream plays its next item in the layout it started with.

    :param joins: Whether a member joins a player that plays 5.1; otherwise the last member
        leaves a player that plays stereo.
    :param stereo_sources: The stereo sources choice of the player, which a 5.1 file
        that is folded on its way into the stream does not follow.
    """
    leader, member, _ = devices.players
    devices.mass.config.set_protocol_value("demo_0", CONF_STEREO_SOURCES, stereo_sources)
    before, after = (6, 2) if joins else (2, 6)
    first, let_first_end = _paced_file(tmp_path / "first.flac", 12, held_back=4)
    files = [first, _tone_file(tmp_path / "second.flac", 6, 4, OTHER_TONES)]
    if not joins:
        await devices.set_member(leader, member, plays_along=True)
    url = await devices.play(leader, files)

    async def change_members() -> None:
        await devices.set_member(leader, member, plays_along=joins)
        let_first_end()

    pcm, pcm_format = await devices.fetch(url, after_start=change_members)

    assert pcm_format.channels == before
    assert _seconds(pcm, pcm_format) == pytest.approx(16, abs=0.1)
    assert_tones(pcm, pcm_format, _played(before))
    # the buffer of the second file has the width the members give by then, and the stream
    # reads it in its own: a stereo buffer fills the front pair of a 5.1 stream, and a 5.1
    # buffer is folded for a stereo one
    assert devices.buffers_read == [("first.flac", before), ("second.flac", after)]
    assert_tones(pcm, pcm_format, _folded(before, OTHER_TONES), start=13)


@pytest.mark.parametrize("crossfade", [False, True], ids=["gapless", "crossfade"])
@pytest.mark.parametrize("joins", [True, False], ids=["join", "leave"])
async def test_a_next_track_taken_ahead_of_time_starts_in_the_layout_the_members_give(
    devices: _Devices, tmp_path: Path, joins: bool, crossfade: bool
) -> None:
    """
    The stream of a next track has the layout of its own start, and no crossfade leads into it.

    :param joins: Whether a member joins a player that plays 5.1; otherwise the last member
        leaves a player that plays stereo.
    :param crossfade: Whether the queue crossfades its tracks, with smart fades.
    """
    leader, member, _ = devices.players
    before, after = (6, 2) if joins else (2, 6)
    devices.takes_next_track_ahead(leader)
    if crossfade:
        devices.crossfades(leader, CrossfadeMode.SMART_CROSSFADE)
    # smart fades hold back half of a short track to fade out of, and read as much of the
    # next one as that, up to half of it: more than the fade without an analysis mixes
    length, held_back, next_length = (20, 6, 20) if crossfade else (12, 4, 10)
    first_file, let_first_end = _paced_file(tmp_path / "first.flac", length, held_back)
    files = [first_file, _tone_file(tmp_path / "second.flac", 6, next_length, OTHER_TONES)]
    if not joins:
        await devices.set_member(leader, member, plays_along=True)
    url = await devices.play(leader, files)

    async def change_members() -> None:
        await devices.set_member(leader, member, plays_along=joins)
        let_first_end()

    (first, first_format), (second, second_format) = await devices.fetch_two_tracks(
        leader, url, change_members
    )

    assert (first_format.channels, second_format.channels) == (before, after)
    # both tracks play their whole length, and the end of the first one holds nothing else
    assert _seconds(first, first_format) == pytest.approx(length, abs=0.05)
    assert _seconds(second, second_format) == pytest.approx(next_length, abs=0.05)
    assert_tones(first, first_format, _played(before))
    assert_tones(first, first_format, _played(before), start=length - 1)
    # the second one has its level and its channels from its first samples on
    for start in (0, 3):
        assert_tones(second, second_format, _played(after, OTHER_TONES), start)


@pytest.mark.parametrize("leads", [False, True], ids=["alone", "leading"])
async def test_two_tracks_of_the_same_width_crossfade(
    devices: _Devices, tmp_path: Path, leads: bool
) -> None:
    """
    A player that keeps its members crossfades into the next track it took ahead of time.

    :param leads: Whether the player leads a member and plays stereo; it plays 5.1 alone
        otherwise.
    """
    leader, member, _ = devices.players
    channels = 2 if leads else 6
    devices.takes_next_track_ahead(leader)
    devices.crossfades(leader)
    # a queue that crossfades starts once it has eight seconds of its first track
    first_file, let_first_end = _paced_file(tmp_path / "first.flac", 20, held_back=6)
    files = [first_file, _tone_file(tmp_path / "second.flac", 6, 10, OTHER_TONES)]
    if leads:
        await devices.set_member(leader, member, plays_along=True)
    url = await devices.play(leader, files)

    async def end_first() -> None:
        let_first_end()

    (first, first_format), (second, second_format) = await devices.fetch_two_tracks(
        leader, url, end_first
    )

    assert (first_format.channels, second_format.channels) == (channels, channels)
    # the end of the first track holds the start of the second one
    fading_out, fading_in = _played(channels), _played(channels, OTHER_TONES)
    assert _tone_sets(first, first_format, 20 - 2.5) == [
        sorted({*fading_out[channel], *fading_in[channel]}) for channel in range(channels)
    ]
    # which the stream of the second track leaves out
    assert _seconds(second, second_format) == pytest.approx(10 - CROSSFADE, abs=0.75)
    assert_tones(second, second_format, _played(channels, OTHER_TONES), start=0.5)


@pytest.mark.parametrize("command", ["seek", "next"])
@pytest.mark.parametrize("joins", [True, False], ids=["join", "leave"])
async def test_a_seek_and_a_next_by_command_start_in_the_layout_the_members_give(
    devices: _Devices, tmp_path: Path, joins: bool, command: str
) -> None:
    """
    A seek and a next track by command start a stream in the layout the members give then.

    :param joins: Whether a member joined a player that plays 5.1; otherwise the last member
        left a player that plays stereo.
    :param command: The first command after the change of members.
    """
    mass = devices.mass
    leader, member, _ = devices.players
    queue_id = devices.queue_id(leader)
    before, after = (6, 2) if joins else (2, 6)
    files = [_write_parts(tmp_path / "first.flac", 6), _write_parts(tmp_path / "second.flac", 6)]
    if not joins:
        await devices.set_member(leader, member, plays_along=True)
    url = await devices.play(leader, files)
    assert_tones(*await devices.fetch_start(url), _played(before))
    await devices.set_member(leader, member, plays_along=joins)
    devices.commands.clear()

    if command == "seek":
        await mass.player_queues.seek(queue_id, POSITION)
    else:
        await mass.player_queues.next(queue_id)

    url = await devices.started()
    # a seek stays in the first file, in its second part
    file, tones = ("first.flac", OTHER_TONES) if command == "seek" else ("second.flac", TONES)
    assert file in url
    assert_tones(*await devices.fetch_start(url), _played(after, tones))


async def test_a_player_that_lists_no_wide_format_plays_stereo_whatever_its_members(
    devices: _Devices, tmp_path: Path
) -> None:
    """A player that lists stereo only gets stereo alone, with a member and after it left."""
    mass = devices.mass
    _, leader, member = devices.players
    # its output channels setting asks for a layout it does not list
    mass.config.set_protocol_value("demo_1", CONF_OUTPUT_CHANNELS, MULTI_CHANNEL_LAYOUTS[6])
    files = [_write_parts(tmp_path / "wide.flac", 6)]
    url = await devices.play(leader, files)
    assert_tones(*await devices.fetch_start(url), _played(2))
    devices.commands.clear()

    await devices.set_member(leader, member, plays_along=True)
    await asyncio.sleep(SETTLE)

    assert devices.commands == [("demo_1", "set_members", (("demo_2",), ()))]
    url = await devices.play(leader, files)
    assert_tones(*await devices.fetch_start(url), _played(2))
    devices.commands.clear()

    await devices.set_member(leader, member, plays_along=False)
    await asyncio.sleep(SETTLE)

    assert devices.commands == [("demo_1", "set_members", ((), ("demo_2",)))]
    url = await devices.play(leader, files)
    assert_tones(*await devices.fetch_start(url), _played(2))


async def test_a_stereo_track_plays_on_the_front_pair_of_a_wide_stream(
    devices: _Devices, tmp_path: Path
) -> None:
    """A stereo file in the queue of a player that plays alone in 5.1 fills its front pair."""
    leader = devices.players[0]
    files = [
        _write_parts(tmp_path / "wide.flac", 6),
        _write_parts(tmp_path / "stereo.flac", 2),
    ]

    url = await devices.play(leader, files, index=1)

    assert_tones(*await devices.fetch_start(url), front_pair(6))


async def test_the_first_demo_player_offers_the_layouts(devices: _Devices) -> None:
    """The first demo player lists and offers 5.1 and 7.1, the others stay stereo."""
    mass = devices.mass
    first, second, _ = (devices.protocol(player) for player in devices.players)

    assert {playable.codec: playable.channels for playable in first.playable_formats} == {
        ContentType.WAV: (2, 6, 8),
        ContentType.FLAC: (2, 6, 8),
        ContentType.MP3: (2,),
    }
    assert {playable.channels for playable in second.playable_formats} == {(2,)}
    first_entry, second_entry = [
        next(
            entry
            for entry in await mass.config._get_protocol_config_entries(protocol)
            if entry.key == CONF_OUTPUT_CHANNELS
        )
        for protocol in (first, second)
    ]
    assert first_entry.options is not None
    assert [option.value for option in first_entry.options] == [
        "stereo",
        "5.1",
        "7.1",
        "left",
        "right",
        "mono",
    ]
    assert not first_entry.advanced
    assert second_entry == CONF_ENTRY_OUTPUT_CHANNELS
