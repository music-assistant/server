"""
The start reports of a queue item that plays again.

A new play of an item that already played (a repeat, previous, playing it again) reports its
start to the item's music provider; a later stream of the same playback (a seek, a reconnect,
a resume) does not.

A real server (the scenario harness: a virtual player, the real queue and the real streams
code) plays tracks of the server's test music provider, whose start and end hooks record what
they receive. The audio comes from a real AudioBuffer that a silent fake source fills, and is
read the way the item route and the flow route read it; no ffmpeg runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import pytest
from music_assistant_models.enums import (
    PlaybackState,
    PlayerFeature,
    RepeatMode,
    VolumeNormalizationMode,
)

from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.providers import test as test_music_provider
from tests.scenarios.harness import DEFAULT_FEATURES, MUSIC_PROVIDER, FakeProtocol, Scenario

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncGenerator

    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.queue_item import QueueItem
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.mass import MusicAssistant

# seconds a track of the test music provider lasts
TRACK_SECONDS = 60
TRACK_A = "test://track/0_0_0"
TRACK_B = "test://track/0_0_1"
# the stream details of an item expire after this many seconds (StreamDetails.expiration)
DETAILS_EXPIRATION = 600

# read when the module loads, which is before the harness of any scenario patches it away
_get_audio_buffer = StreamsAudio.get_audio_buffer


@dataclass(frozen=True)
class Report:
    """A playback report the music provider received."""

    kind: str
    item_id: str
    seconds_streamed: float | None = None


def start(item_id: str) -> Report:
    """Return the start report of an item."""
    return Report("start", item_id)


def end(item_id: str, seconds_streamed: float) -> Report:
    """Return the end report of an item, with the seconds it says were streamed."""
    return Report("end", item_id, seconds_streamed)


@pytest.fixture
async def scenario(tmp_path: pathlib.Path) -> AsyncGenerator[Scenario]:
    """Boot a real server with fake player providers."""
    scenario = Scenario(tmp_path)
    try:
        await scenario.start()
        yield scenario
    finally:
        await scenario.close()


class _ItemStream:
    """The single item stream of a queue item, read as the item route serves it to a player."""

    def __init__(self, rig: _Rig, queue_item: QueueItem) -> None:
        """
        Open the stream of a queue item in the current session of its queue.

        :param rig: The rig the stream belongs to.
        :param queue_item: The queue item, with its stream details loaded by the queue.
        """
        self._rig = rig
        self.queue_item = queue_item
        self._queue_data = rig.mass.player_queues.queue_data(queue_item.queue_id)
        self.session_id = self._queue_data.session_id
        streamdetails = queue_item.streamdetails
        assert streamdetails is not None
        self._stream = rig.mass.streams.audio.get_queue_item_stream(
            queue_item,
            rig.pcm_format,
            seek_position=int(streamdetails.seek_position),
            session_id=self.session_id,
        )
        self.bytes_read = 0

    async def play(self, seconds: int | None = None) -> None:
        """
        Read the stream for the given seconds, or to its end.

        Like the item route, it ends when the session of its queue is no longer current and
        tells the queue once the first audio is out.
        """
        target = None if seconds is None else self.bytes_read + seconds * self._sample_size
        while target is None or self.bytes_read < target:
            if self._queue_data.session_id != self.session_id:
                break
            try:
                chunk = await anext(self._stream)
            except StopAsyncIteration:
                break
            if not self.bytes_read:
                self._rig.mass.player_queues.track_loaded_in_buffer(
                    self.queue_item.queue_id, self.queue_item.queue_item_id
                )
            self.bytes_read += len(chunk)
        await self._rig.scenario.settle()

    async def close(self) -> None:
        """Close the stream, as the route does when the player leaves or the session moved on."""
        await self._stream.aclose()
        await self._rig.scenario.settle()

    @property
    def _sample_size(self) -> int:
        return self._rig.pcm_format.pcm_sample_size


class _Rig:
    """A player of the server and what the music provider of its tracks was told."""

    def __init__(self, scenario: Scenario, speaker: FakeProtocol) -> None:
        """
        Initialize the rig.

        :param scenario: The scenario of the server.
        :param speaker: The device of the player.
        """
        self.scenario = scenario
        self.speaker = speaker
        self.player_id = scenario.single_player(speaker).player_id
        self.reports: list[Report] = []
        self.pcm_format: AudioFormat

    @property
    def mass(self) -> MusicAssistant:
        """Return the server."""
        return self.scenario.mass

    async def play(self, *uris: str, repeat: RepeatMode = RepeatMode.OFF) -> None:
        """Play the tracks on the player through its queue, as a client does."""
        if self.mass.get_provider(MUSIC_PROVIDER) is None:
            await self.mass.config._create_provider_instance(MUSIC_PROVIDER, {})
        await self.mass.player_queues.set_repeat(self.player_id, repeat)
        await self._run(self.mass.player_queues.play_media(self.player_id, list(uris)))
        # the format of the buffer the queue prepared: read in it, no ffmpeg converts it
        streamdetails = self.item(0).streamdetails
        assert streamdetails is not None
        assert streamdetails.buffer is not None
        self.pcm_format = streamdetails.buffer.pcm_format

    async def previous(self) -> None:
        """Press previous, as a client does; the queue acts on it after a debounce."""
        await self.mass.player_queues.previous(self.player_id)
        await self.scenario.advance(1)

    async def play_index(self, index: int) -> None:
        """Play the item at the index, as a client does."""
        await self._run(self.mass.player_queues.play_index(self.player_id, index))

    async def seek(self, position: int) -> None:
        """Seek in the current item, as a client does."""
        await self._run(self.mass.player_queues.seek(self.player_id, position))

    async def resume(self) -> None:
        """Resume the queue where it was, as a client does."""
        await self._run(self.mass.player_queues.resume(self.player_id))

    async def load_next(self, queue_item: QueueItem) -> QueueItem:
        """Let the queue load the item that plays after the given one, as its player asks."""
        return await self.mass.player_queues.load_next_queue_item(
            queue_item.queue_id, queue_item.queue_item_id
        )

    def item(self, index: int) -> QueueItem:
        """Return the queue item at the index."""
        return self.mass.player_queues.queue_data(self.player_id).items[index]

    def details(self, index: int) -> StreamDetails:
        """Return the stream details of the queue item at the index."""
        streamdetails = self.item(index).streamdetails
        assert streamdetails is not None
        return streamdetails

    def stream(self, queue_item: QueueItem) -> _ItemStream:
        """Open the item stream of a queue item, as its player fetches it."""
        return _ItemStream(self, queue_item)

    async def play_flow(self, seconds: int) -> None:
        """Let the player play the flow stream of the queue for the given seconds, from its start."""
        queue_data = self.mass.player_queues.queue_data(self.player_id)
        queue = queue_data.queue
        queue.flow_mode = True
        stream = self.mass.streams.audio.get_queue_flow_stream(
            queue, self.item(0), self.pcm_format, session_id=queue_data.session_id
        )
        target = seconds * self.pcm_format.pcm_sample_size
        read = 0
        try:
            async for chunk in stream:
                read += len(chunk)
                await self.scenario.settle()
                if read >= target:
                    break
        finally:
            await stream.aclose()
            await self.scenario.settle()

    async def _run(self, command: Any) -> None:
        """Run a client command and let the clock run until it is done."""
        task = await self.scenario.command(command)
        for _ in range(20):
            if task.done():
                break
            await self.scenario.advance(0.5)
        await task


def _silent_source(
    _audio: StreamsAudio,
    _streamdetails: StreamDetails,
    pcm_format: AudioFormat,
    seek_position: int = 0,
    *_args: Any,
    **_kwargs: Any,
) -> AsyncGenerator[bytes]:
    """Deliver the rest of a track from the seek position, a second of silence per chunk."""

    async def _chunks() -> AsyncGenerator[bytes]:
        for _ in range(TRACK_SECONDS - int(seek_position)):
            yield bytes(pcm_format.pcm_sample_size)

    return _chunks()


@pytest.fixture
async def rig(scenario: Scenario) -> AsyncGenerator[_Rig]:
    """Give a player whose tracks are reported to a provider that implements both hooks."""
    sendspin = await scenario.add_provider("sendspin")
    speaker = sendspin.protocol(
        "sendspin-kitchen",
        "Kitchen",
        supported_features=set(DEFAULT_FEATURES | {PlayerFeature.ENQUEUE}),
    )
    await scenario.register(speaker)
    await scenario.idle()
    rig = _Rig(scenario, speaker)

    async def _on_stream_started(
        _provider: test_music_provider.TestProvider, streamdetails: StreamDetails
    ) -> None:
        rig.reports.append(start(streamdetails.item_id))

    async def _on_streamed(
        _provider: test_music_provider.TestProvider, streamdetails: StreamDetails
    ) -> None:
        rig.reports.append(
            end(streamdetails.item_id, cast("float", streamdetails.seconds_streamed))
        )

    real_get_stream_details = test_music_provider.TestProvider.get_stream_details

    async def _get_stream_details(
        provider: test_music_provider.TestProvider, *args: Any
    ) -> StreamDetails:
        streamdetails = await real_get_stream_details(provider, *args)
        # created on the clock of the scenario, so their expiry follows it
        streamdetails.created_at = scenario.wall_time()
        return streamdetails

    async def _no_analysis(*_args: Any) -> None:
        return

    def _no_normalization(*_args: Any) -> VolumeNormalizationMode:
        return VolumeNormalizationMode.DISABLED

    with pytest.MonkeyPatch.context() as patches:
        patches.setattr(StreamsAudio, "get_audio_buffer", _get_audio_buffer)
        patches.setattr(StreamsAudio, "get_media_stream", _silent_source)
        patches.setattr(StreamsAudio, "_resolve_normalization_mode", _no_normalization)
        patches.setattr(scenario.mass.streams.audio_analysis, "start_analysis", _no_analysis)
        patches.setattr(
            test_music_provider.TestProvider, "on_stream_started", _on_stream_started, raising=False
        )
        patches.setattr(
            test_music_provider.TestProvider, "on_streamed", _on_streamed, raising=False
        )
        patches.setattr(test_music_provider.TestProvider, "get_stream_details", _get_stream_details)
        yield rig


# --- new plays of an item that already played ---


async def test_repeat_one_reports_the_start_of_every_play(rig: _Rig) -> None:
    """With repeat one, the track that ends and plays again starts a new playback."""
    await rig.play(TRACK_A, repeat=RepeatMode.ONE)
    first = rig.details(0)
    await rig.stream(rig.item(0)).play()

    # the player fetches the item the queue handed it next: the same item, loaded again
    replay = await rig.load_next(rig.item(0))
    assert replay is rig.item(0)
    assert replay.streamdetails is first
    await rig.stream(replay).play()

    assert rig.reports == [start("0_0_0"), end("0_0_0", 60), start("0_0_0"), end("0_0_0", 60)]


async def test_repeat_one_in_a_flow_stream_reports_the_start_of_every_play(rig: _Rig) -> None:
    """A flow stream that plays a repeated track again starts a new playback of it."""
    await rig.play(TRACK_A, repeat=RepeatMode.ONE)

    await rig.play_flow(seconds=2 * TRACK_SECONDS + 1)

    assert rig.reports[:4] == [start("0_0_0"), end("0_0_0", 60), start("0_0_0"), end("0_0_0", 60)]


async def test_previous_after_five_seconds_reports_a_new_start(rig: _Rig) -> None:
    """Previous pressed after more than 5 s plays the track over: a new playback."""
    await rig.play(TRACK_A)
    first = rig.details(0)
    playing = rig.stream(rig.item(0))
    await playing.play(seconds=20)
    await rig.scenario.advance(20)

    await rig.previous()
    # the route ends the stream of the superseded session
    await playing.play(seconds=1)
    await playing.close()
    assert rig.details(0) is first
    await rig.stream(rig.item(0)).play()

    assert rig.reports == [start("0_0_0"), end("0_0_0", 20), start("0_0_0"), end("0_0_0", 60)]


async def test_previous_to_the_track_before_reports_a_new_start(rig: _Rig) -> None:
    """Previous pressed within 5 s goes back to the track before: a new playback of it."""
    await rig.play(TRACK_A, TRACK_B)
    first = rig.details(0)
    await rig.stream(rig.item(0)).play()
    await rig.play_index(1)
    playing = rig.stream(rig.item(1))
    await playing.play(seconds=2)
    await rig.scenario.advance(2)

    await rig.previous()
    await playing.play(seconds=1)
    await playing.close()
    assert rig.details(0) is first
    await rig.stream(rig.item(0)).play()

    assert rig.reports == [
        start("0_0_0"),
        end("0_0_0", 60),
        start("0_0_1"),
        end("0_0_1", 2),
        start("0_0_0"),
        end("0_0_0", 60),
    ]


async def test_playing_an_earlier_item_again_reports_a_new_start(rig: _Rig) -> None:
    """An earlier item of the queue that is played again starts a new playback."""
    await rig.play(TRACK_A, TRACK_B)
    first = rig.details(0)
    await rig.stream(rig.item(0)).play()
    await rig.play_index(1)
    playing = rig.stream(rig.item(1))
    await playing.play(seconds=30)
    await rig.scenario.advance(30)

    await rig.play_index(0)
    await playing.play(seconds=1)
    await playing.close()
    assert rig.details(0) is first
    await rig.stream(rig.item(0)).play()

    assert rig.reports == [
        start("0_0_0"),
        end("0_0_0", 60),
        start("0_0_1"),
        end("0_0_1", 30),
        start("0_0_0"),
        end("0_0_0", 60),
    ]


async def test_repeat_all_reports_the_start_of_every_play(rig: _Rig) -> None:
    """A short queue on repeat all plays its first track again: a new playback of it."""
    await rig.play(TRACK_A, TRACK_B, repeat=RepeatMode.ALL)
    first = rig.details(0)
    await rig.stream(rig.item(0)).play()
    second = await rig.load_next(rig.item(0))
    await rig.stream(second).play()

    again = await rig.load_next(second)
    assert again is rig.item(0)
    assert again.streamdetails is first
    await rig.stream(again).play()

    assert rig.reports == [
        start("0_0_0"),
        end("0_0_0", 60),
        start("0_0_1"),
        end("0_0_1", 60),
        start("0_0_0"),
        end("0_0_0", 60),
    ]


async def test_repeat_one_keeps_the_details_past_their_expiry(rig: _Rig) -> None:
    """A repeated track whose buffer still holds it keeps its details after ten minutes too."""
    await rig.play(TRACK_A, repeat=RepeatMode.ONE)
    first = rig.details(0)
    await rig.stream(rig.item(0)).play()
    # as if the details were resolved for a play eleven minutes ago
    first.created_at -= DETAILS_EXPIRATION + 60

    replay = await rig.load_next(rig.item(0))
    assert replay.streamdetails is first
    await rig.stream(replay).play()

    assert rig.reports == [start("0_0_0"), end("0_0_0", 60), start("0_0_0"), end("0_0_0", 60)]


async def test_a_replay_on_new_details_reports_its_start(rig: _Rig) -> None:
    """A replay whose details expired and whose buffer is gone gets new details and starts."""
    await rig.play(TRACK_A, TRACK_B)
    first = rig.details(0)
    await rig.stream(rig.item(0)).play()
    await rig.play_index(1)
    playing = rig.stream(rig.item(1))
    await playing.play(seconds=30)
    await playing.close()
    first.created_at -= DETAILS_EXPIRATION + 60
    assert first.buffer is not None
    await first.buffer.clear()

    await rig.play_index(0)
    assert rig.details(0) is not first
    await rig.stream(rig.item(0)).play()

    assert rig.reports == [
        start("0_0_0"),
        end("0_0_0", 60),
        start("0_0_1"),
        end("0_0_1", 30),
        start("0_0_0"),
        end("0_0_0", 60),
    ]


# --- later streams of the same playback ---


async def test_a_seek_reports_no_new_start(rig: _Rig) -> None:
    """A seek within the track goes on with its playback."""
    await rig.play(TRACK_A)
    first = rig.details(0)
    playing = rig.stream(rig.item(0))
    await playing.play(seconds=20)
    await rig.scenario.advance(20)

    await rig.seek(40)
    await playing.play(seconds=1)
    await playing.close()
    assert rig.details(0) is first
    await rig.stream(rig.item(0)).play()

    assert rig.reports == [start("0_0_0"), end("0_0_0", 20), end("0_0_0", 20)]


async def test_a_reconnect_reports_no_new_start(rig: _Rig) -> None:
    """A player that fetches the item again in the same session goes on with its playback."""
    await rig.play(TRACK_A)
    playing = rig.stream(rig.item(0))
    await playing.play(seconds=10)
    await playing.close()

    await rig.stream(rig.item(0)).play()

    assert rig.reports == [start("0_0_0"), end("0_0_0", 10), end("0_0_0", 60)]


async def test_a_pause_on_the_player_reports_nothing(rig: _Rig) -> None:
    """A player that pauses by itself keeps its stream: nothing is reported for the pause."""
    await rig.play(TRACK_A)
    playing = rig.stream(rig.item(0))
    await playing.play(seconds=10)

    await rig.mass.players.cmd_pause(rig.player_id)
    # shorter than the pause timeout, after which the server stops the player
    await rig.scenario.advance(10)
    # the speaker plays on from what it holds, on the stream it kept open
    await rig.scenario.report(rig.speaker, playback_state=PlaybackState.PLAYING)
    await playing.play()

    assert rig.reports == [start("0_0_0"), end("0_0_0", 60)]


async def test_a_resume_after_a_stop_reports_no_new_start(rig: _Rig) -> None:
    """A playback that was stopped and resumed where it was goes on with its playback."""
    await rig.play(TRACK_A)
    first = rig.details(0)
    playing = rig.stream(rig.item(0))
    await playing.play(seconds=20)
    await rig.scenario.advance(20)
    await rig.mass.players.cmd_stop(rig.player_id)
    await rig.scenario.settle()
    await playing.close()

    await rig.resume()
    assert rig.details(0) is first
    assert rig.details(0).seek_position == 20
    await rig.stream(rig.item(0)).play()

    assert rig.reports == [start("0_0_0"), end("0_0_0", 20), end("0_0_0", 40)]
