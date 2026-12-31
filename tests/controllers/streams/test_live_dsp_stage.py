"""Tests for when a stream runs its DSP in a live stage that follows DSP changes."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import numpy as np
import pytest
from music_assistant_models.dsp import DSPConfig, GainFilter, LoudnessFilter
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import AudioFormat

from music_assistant.controllers.streams.audio import LiveDspAnswer, StreamsAudio
from music_assistant.controllers.streams.constants import DSP_LIVE_AFTER_SAVE_SECONDS
from music_assistant.helpers.filter_handover import FilterHandover, _FilterProcess

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator


RATE = 48000
PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=2
)
# the tone below peaks at 0.5, and at about 0.25 with this gain
GAIN = GainFilter(enabled=True, gain=-6.0)
DSP = DSPConfig(enabled=True, filters=[GAIN])
LOUDNESS = LoudnessFilter(enabled=True, reference_volume=40)


def _audio(dsp: DSPConfig) -> tuple[StreamsAudio, list[DSPConfig]]:
    """Return a streams audio controller for player-1 and the DSP config it streams with."""
    stored = [dsp]
    protocol = MagicMock(protocol_id="player-1", group_members=[], supported_features=set())
    protocol.provider.domain = "test"
    protocol.player.player_id = "player-1"
    mass = MagicMock()
    mass.loop.time.return_value = 1000.0
    mass.players.get_output_protocol.return_value = protocol
    mass.config.get_player_dsp_config.side_effect = lambda _player_id: deepcopy(stored[0])
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.return_value = "stereo"
    return StreamsAudio(cast("Any", mass)), stored


async def _tone() -> AsyncGenerator[bytes]:
    """Yield a stereo tone in 100 ms chunks, at about the pace it plays."""
    t = np.arange(RATE // 10) / RATE
    mono = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    chunk = np.column_stack([mono, mono]).tobytes()
    while True:
        yield chunk
        await asyncio.sleep(0.02)


@asynccontextmanager
async def _playing(stream: AsyncGenerator[bytes]) -> AsyncIterator[bytearray]:
    """Read a stream in the background, as a player does, into the buffer that is yielded."""
    received = bytearray()

    async def _read() -> None:
        async for chunk in stream:
            received.extend(chunk)

    reader = asyncio.create_task(_read())
    try:
        yield received
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        await stream.aclose()


async def _peak_of_next(received: bytearray, seconds: float = 0.5) -> float:
    """Return the peak of the audio a stream puts out from now on."""
    start = len(received)
    size = int(seconds * RATE) * 8
    async with asyncio.timeout(10):
        while len(received) < start + size:
            await asyncio.sleep(0.01)
    return float(np.max(np.abs(np.frombuffer(bytes(received[start : start + size]), np.float32))))


async def _has_stage(audio: StreamsAudio, allow_stage: bool = True) -> bool:
    """Return whether a stream of player-1 that starts now gets the live stage."""
    source = _tone()
    plan = audio.get_player_output_plan("player-1", PCM_FORMAT, PCM_FORMAT)
    stream, _rest = audio.get_live_dsp_stream(source, plan, lambda: plan, allow_stage=allow_stage)
    await stream.aclose()
    await source.aclose()
    return stream is not source


async def test_a_held_dsp_stays_live_until_every_hold_is_released() -> None:
    """A hold gives streams the stage for as long as one of its holders has not let go."""
    audio, _stored = _audio(DSP)
    release_first = audio.hold_dsp_live("player-1")
    release_second = audio.hold_dsp_live("player-1")
    cast("Any", audio.mass).loop.time.return_value += DSP_LIVE_AFTER_SAVE_SECONDS + 1

    held = await _has_stage(audio)
    release_first()
    release_first()
    held_by_second = await _has_stage(audio)
    release_second()

    assert (held, held_by_second, await _has_stage(audio)) == (True, True, False)


@pytest.mark.parametrize(
    ("since_save", "allow_stage", "has_stage"),
    [
        (None, True, False),
        (DSP_LIVE_AFTER_SAVE_SECONDS - 1, True, True),
        (DSP_LIVE_AFTER_SAVE_SECONDS + 1, True, False),
        (DSP_LIVE_AFTER_SAVE_SECONDS - 1, False, False),
    ],
)
async def test_only_a_stream_that_expects_dsp_changes_gets_the_stage(
    since_save: float | None, allow_stage: bool, has_stage: bool
) -> None:
    """A stream that may have the stage gets it while the last DSP save is recent, else none."""
    audio, _stored = _audio(DSP)
    if since_save is not None:
        audio.mark_dsp_live("player-1")
        cast("Any", audio.mass).loop.time.return_value += since_save

    assert await _has_stage(audio, allow_stage) == has_stage


@pytest.mark.parametrize(
    ("dsp_enabled", "group_members", "has_stage"),
    [(True, [], True), (False, [], False), (True, ["player-1", "player-2"], False)],
    ids=["loudness_plays", "dsp_off", "group_without_dsp"],
)
async def test_a_stream_that_plays_loudness_gets_the_stage_without_a_save(
    dsp_enabled: bool, group_members: list[str], has_stage: bool
) -> None:
    """A stream gets the stage when its plan plays loudness, not for a loudness that is silent."""
    audio, _stored = _audio(DSPConfig(enabled=dsp_enabled, filters=[LOUDNESS]))
    mass = cast("Any", audio.mass)
    mass.players.get_player.return_value.state.volume_level = 20
    mass.players.get_output_protocol.return_value.group_members = group_members

    assert await _has_stage(audio) == has_stage


def test_loudness_does_not_make_the_dsp_live() -> None:
    """Only a recent save makes a player's DSP live, also while its loudness plays."""
    audio, _stored = _audio(DSPConfig(enabled=True, filters=[LOUDNESS]))
    cast("Any", audio.mass).players.get_player.return_value.state.volume_level = 20

    assert not audio.is_dsp_live("player-1")


async def test_a_stream_with_the_stage_plays_a_dsp_change_without_a_restart() -> None:
    """A stream that started on a live DSP plays a change, also one made long after."""
    audio, stored = _audio(DSPConfig(enabled=False, filters=[GAIN]))
    audio.mark_dsp_live("player-1")

    get_plan = partial(audio.get_player_output_plan, "player-1", PCM_FORMAT, PCM_FORMAT)
    stream, _rest = audio.get_live_dsp_stream(_tone(), get_plan(), get_plan)
    async with _playing(stream) as received:
        assert await _peak_of_next(received) == pytest.approx(0.5, rel=0.01)
        cast("Any", audio.mass).loop.time.return_value += 2 * DSP_LIVE_AFTER_SAVE_SECONDS
        stored[0] = DSP

        assert await audio.hand_over_dsp("player-1")

        assert await _peak_of_next(received) == pytest.approx(0.25, rel=0.01)


async def test_a_dsp_change_is_heard_when_the_player_plays_the_frame_it_starts_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream tells when its player plays the frame its handover reports."""
    audio, stored = _audio(DSPConfig(enabled=False, filters=[GAIN]))
    audio.mark_dsp_live("player-1")

    async def _hand_over(_handover: FilterHandover, _filter_params: Any) -> int:
        return 2 * RATE

    monkeypatch.setattr(FilterHandover, "hand_over", _hand_over)

    get_plan = partial(audio.get_player_output_plan, "player-1", PCM_FORMAT, PCM_FORMAT)
    stream, _rest = audio.get_live_dsp_stream(
        _tone(), get_plan(), get_plan, heard_at=lambda seconds: 500.0 + seconds
    )
    async with _playing(stream) as received:
        await _peak_of_next(received)
        stored[0] = DSP

        assert await audio.hand_over_dsp("player-1") == 502.0


@pytest.mark.parametrize(
    ("head_start", "heard_in", "heard_late", "taken"),
    [
        pytest.param(None, 11.0, False, True, id="the head start the player holds"),
        pytest.param(None, 15.0, False, True, id="at the bound"),
        pytest.param(None, 16.0, False, False, id="past the bound"),
        pytest.param(
            None, 41.0, False, False, id="a player that paused without closing the stream"
        ),
        pytest.param(5.0, 15.0, False, True, id="a shorter head start counts as that of a track"),
        pytest.param(
            12.0, 16.0, False, True, id="a live HLS stream with whole segments of head start"
        ),
        pytest.param(12.0, 18.0, False, False, id="past the bound of a live HLS stream"),
        pytest.param(None, 41.0, True, True, id="a loudness change, which may be heard late"),
    ],
)
async def test_a_dsp_change_heard_later_than_the_bound_restarts(
    monkeypatch: pytest.MonkeyPatch,
    head_start: float | None,
    heard_in: float,
    heard_late: bool,
    taken: bool,
) -> None:
    """A change the player would hear long after the head start restarts, which is sooner."""
    audio, stored = _audio(DSPConfig(enabled=False, filters=[GAIN]))
    audio.mark_dsp_live("player-1")
    now = audio.mass.loop.time()

    async def _hand_over(_handover: FilterHandover, _filter_params: Any) -> int:
        return 0

    monkeypatch.setattr(FilterHandover, "hand_over", _hand_over)
    get_plan = partial(audio.get_player_output_plan, "player-1", PCM_FORMAT, PCM_FORMAT)
    stream, _rest = audio.get_live_dsp_stream(
        _tone(),
        get_plan(),
        get_plan,
        heard_at=lambda seconds: now + heard_in + seconds,
        head_start=head_start,
    )
    async with _playing(stream) as received:
        await _peak_of_next(received)
        stored[0] = DSP

        heard = await audio.hand_over_dsp("player-1", heard_late=heard_late)

        assert heard == (now + heard_in if taken else None)


@pytest.mark.parametrize(
    ("answers", "heard_at"),
    [
        (
            [LiveDspAnswer(True), LiveDspAnswer(True, 1300.0), LiveDspAnswer(True, 1200.0), None],
            1200.0,
        ),
        # no stream can tell, so the change counts as heard now
        ([LiveDspAnswer(True), None], None),
    ],
)
async def test_a_dsp_change_is_heard_at_the_earliest_moment_a_stream_tells(
    answers: list[LiveDspAnswer | None], heard_at: float | None
) -> None:
    """Streams that cannot tell when a change is heard leave that to the ones that can."""
    audio, _stored = _audio(DSP)
    for answer in answers:

        async def _answer(
            _dsp_config_id: str, _heard_late: bool, answer: LiveDspAnswer | None = answer
        ) -> LiveDspAnswer | None:
            return answer

        audio.add_live_dsp_handler(_answer)

    heard = await audio.hand_over_dsp("player-1")

    assert heard == (heard_at if heard_at is not None else audio.mass.loop.time())


async def test_a_stream_starts_with_a_dsp_change_made_after_its_output_plan() -> None:
    """A change saved between the output plan of a stream and its start plays from the start."""
    audio, stored = _audio(DSPConfig(enabled=False, filters=[GAIN]))
    audio.mark_dsp_live("player-1")

    get_plan = partial(audio.get_player_output_plan, "player-1", PCM_FORMAT, PCM_FORMAT)
    stream, _rest = audio.get_live_dsp_stream(_tone(), get_plan(), get_plan)
    stored[0] = DSP

    async with _playing(stream) as received:
        assert await _peak_of_next(received) == pytest.approx(0.25, rel=0.01)


async def test_a_stream_cancelled_while_it_starts_closes_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream that is cancelled while its stage takes up the current DSP closes its source."""
    audio, _stored = _audio(DSP)
    audio.mark_dsp_live("player-1")
    following = asyncio.Event()

    async def _never_done(_handover: FilterHandover, _filter_params: Any) -> None:
        following.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(FilterHandover, "hand_over", _never_done)
    plan = audio.get_player_output_plan("player-1", PCM_FORMAT, PCM_FORMAT)
    source = _tone()
    stream, _rest = audio.get_live_dsp_stream(source, plan, lambda **_kwargs: plan)
    first_chunk = asyncio.create_task(anext(stream))
    await following.wait()

    first_chunk.cancel()
    await asyncio.gather(first_chunk, return_exceptions=True)

    with pytest.raises(StopAsyncIteration):
        await anext(source)


@pytest.mark.parametrize(
    "next_item",
    [
        "started before the DSP was live",
        "mono",
        "followed by a late request of an earlier session",
    ],
)
async def test_a_next_item_that_streams_without_the_stage_is_restarted(next_item: str) -> None:
    """A change the playing item takes, but the item streaming next would miss, restarts."""
    audio, stored = _audio(DSPConfig(enabled=False, filters=[GAIN]))
    queue_data = cast("Any", audio.mass).player_queues.queue_data_or_none.return_value
    queue_data.session_id = "session-1"
    queue_data.queue.current_item.queue_item_id = "item-1"
    queue_data.queue.next_item.queue_item_id = "item-2"
    next_format = PCM_FORMAT
    if next_item == "mono":
        audio.mark_dsp_live("player-1")
        next_format = AudioFormat(
            content_type=ContentType.PCM_F32LE, sample_rate=RATE, bit_depth=32, channels=1
        )
    next_source = _tone()
    plan = audio.get_player_output_plan("player-1", next_format, next_format)
    audio.get_live_dsp_stream(next_source, plan, lambda: plan, ("queue-1", "session-1", "item-2"))
    await next_source.aclose()
    if next_item == "followed by a late request of an earlier session":
        late_source = _tone()
        audio.get_live_dsp_stream(late_source, plan, lambda: plan, ("queue-1", "session-0", None))
        await late_source.aclose()
    audio.mark_dsp_live("player-1")

    get_plan = partial(audio.get_player_output_plan, "player-1", PCM_FORMAT, PCM_FORMAT)
    stream, _rest = audio.get_live_dsp_stream(
        _tone(), get_plan(), get_plan, ("queue-1", "session-1", "item-1")
    )
    async with _playing(stream) as received:
        await _peak_of_next(received)
        stored[0] = DSP

        assert not await audio.hand_over_dsp("player-1")

        assert await _peak_of_next(received) == pytest.approx(0.25, rel=0.01)


@pytest.mark.parametrize(
    ("current_still_streams", "heard_late", "restarts"),
    [
        (True, False, True),
        (False, False, False),
        # a loudness change never restarts, so the next item takes it as well
        (True, True, False),
    ],
)
async def test_a_next_item_fetched_while_the_one_before_streams_restarts_for_a_change(
    current_still_streams: bool, heard_late: bool, restarts: bool
) -> None:
    """A change would play new, old, new across an item and the next one, so it restarts."""
    audio, stored = _audio(DSPConfig(enabled=False, filters=[GAIN]))
    audio.mark_dsp_live("player-1")

    get_plan = partial(audio.get_player_output_plan, "player-1", PCM_FORMAT, PCM_FORMAT)

    current, _rest = audio.get_live_dsp_stream(
        _tone(), get_plan(), get_plan, ("queue-1", "session-1", "item-1")
    )
    await anext(current)
    if not current_still_streams:
        await current.aclose()
    next_stream, _rest = audio.get_live_dsp_stream(
        _tone(), get_plan(), get_plan, ("queue-1", "session-1", "item-2")
    )
    # the player holds the start of the next item, which it plays once the one before ends
    await anext(next_stream)
    stored[0] = DSP

    assert (await audio.hand_over_dsp("player-1", heard_late=heard_late) is None) is restarts

    await next_stream.aclose()
    await current.aclose()


async def test_a_repeated_item_fetched_while_it_still_streams_restarts_for_a_change() -> None:
    """The next round of an item on repeat is told apart from the round that streams."""
    audio, stored = _audio(DSPConfig(enabled=False, filters=[GAIN]))
    audio.mark_dsp_live("player-1")

    get_plan = partial(audio.get_player_output_plan, "player-1", PCM_FORMAT, PCM_FORMAT)

    playing = ("queue-1", "session-1", "item-1")
    current, _rest = audio.get_live_dsp_stream(_tone(), get_plan(), get_plan, playing)
    await anext(current)
    next_round, _rest = audio.get_live_dsp_stream(_tone(), get_plan(), get_plan, playing)
    await anext(next_round)
    stored[0] = DSP

    assert not await audio.hand_over_dsp("player-1")

    await next_round.aclose()
    await current.aclose()


async def test_a_stream_that_cannot_start_the_new_chain_restarts_for_a_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A filter process that fails to start, with any error, makes the change a restart."""
    audio, stored = _audio(DSPConfig(enabled=False, filters=[GAIN]))
    audio.mark_dsp_live("player-1")

    get_plan = partial(audio.get_player_output_plan, "player-1", PCM_FORMAT, PCM_FORMAT)

    stream, _rest = audio.get_live_dsp_stream(_tone(), get_plan(), get_plan)
    async with _playing(stream) as received:
        await _peak_of_next(received)

        async def _cannot_start(_process: Any) -> None:
            raise OSError(24, "Too many open files")

        monkeypatch.setattr(_FilterProcess, "start", _cannot_start)
        stored[0] = DSP

        assert not await audio.hand_over_dsp("player-1")


async def test_a_stream_that_raises_makes_the_change_a_restart_for_every_stream(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One stream that fails while another takes the change restarts both, so they agree."""
    audio, _stored = _audio(DSP)
    took: list[str] = []

    async def _taking(changed_id: str, _heard_late: bool) -> LiveDspAnswer:
        took.append(changed_id)
        return LiveDspAnswer(taken=True)

    async def _raising(_changed_id: str, _heard_late: bool) -> LiveDspAnswer:
        raise RuntimeError("the filter process of a member could not start")

    audio.add_live_dsp_handler(_taking)
    audio.add_live_dsp_handler(_raising)

    assert not await audio.hand_over_dsp("player-1")
    assert took == ["player-1"]
    # an error no stream expects keeps its traceback in the log
    assert [record.exc_info is not None for record in caplog.records] == [True]


async def test_only_a_stream_with_the_stage_says_the_player_takes_dsp_changes() -> None:
    """While it plays, a stream with the stage makes its player one that follows a change live."""
    audio, _stored = _audio(DSP)
    audio.mark_dsp_live("player-1")
    idle = audio.has_live_dsp_stage("player-1")

    get_plan = partial(audio.get_player_output_plan, "player-1", PCM_FORMAT, PCM_FORMAT)
    stream, _rest = audio.get_live_dsp_stream(_tone(), get_plan(), get_plan)
    async with _playing(stream) as received:
        await _peak_of_next(received, 0.1)
        playing = (audio.has_live_dsp_stage("player-1"), audio.has_live_dsp_stage("player-2"))

    assert (idle, playing, audio.has_live_dsp_stage("player-1")) == (False, (True, False), False)
