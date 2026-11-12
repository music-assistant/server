"""Tests for the DSP loudness filter in a player's chain and how it follows its volume."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from music_assistant_models.audio_processing import AudioQueueProcessing
from music_assistant_models.dsp import (
    DSPConfig,
    LoudnessFilter,
    ToneControlFilter,
)
from music_assistant_models.enums import ContentType, EventType, MediaType
from music_assistant_models.errors import AudioError
from music_assistant_models.event import MassEvent
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_processing import AudioProcessingManager
from music_assistant.controllers.streams.dsp_loudness import (
    LOUDNESS_SETTLE_SECONDS,
    PlayerDspLoudness,
)
from music_assistant.helpers.dsp import filter_to_ffmpeg_params
from music_assistant.helpers.dsp_loudness import loudness_bass_db, loudness_params
from music_assistant.helpers.filter_handover import FilterHandover

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.mass import MusicAssistant

PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32, channels=2
)
TONE = ToneControlFilter(enabled=True, bass_level=2.0)
LOUDNESS = LoudnessFilter(enabled=True, reference_volume=40)
LOUDNESS_DSP = DSPConfig(enabled=True, filters=[LOUDNESS, TONE])
HEARD_AT = 1000.0


def _player(volume: int | None = 20) -> MagicMock:
    player = MagicMock(player_id="player-1")
    player.state.volume_level = volume
    return player


def _audio(
    dsp: DSPConfig, group_members: list[str] | None = None, volume: int | None = 20
) -> StreamsAudio:
    """Return a streams audio controller for player-1 with a DSP config."""
    protocol = MagicMock(
        protocol_id="player-1", group_members=group_members or [], supported_features=set()
    )
    protocol.provider.domain = "test"
    protocol.player.player_id = "player-1"
    mass = MagicMock()
    mass.players.get_output_protocol.return_value = protocol
    mass.players.get_player.return_value = _player(volume)
    mass.config.get_player_dsp_config.side_effect = lambda _player_id: deepcopy(dsp)
    mass.room_correction.playing_profile.return_value = None
    mass.config.get_protocol_value.return_value = "stereo"
    return StreamsAudio(cast("Any", mass))


def test_loudness_plays_at_its_place_with_the_boost_of_the_volume() -> None:
    """Loudness plays where it sits in the list and reports the bass boost it plays."""
    audio = _audio(LOUDNESS_DSP)

    plan = audio.get_player_output_plan("player-1", PCM_FORMAT, PCM_FORMAT)

    loudness = plan.output_details.dsp.filters[0]
    assert isinstance(loudness, LoudnessFilter)
    assert loudness.bass_db is not None
    assert loudness.bass_db > 0
    assert plan.output_details.dsp.filters == [
        LoudnessFilter(enabled=True, reference_volume=40, bass_db=loudness.bass_db),
        TONE,
    ]
    assert plan.filter_params == [
        *loudness_params(loudness.bass_db),
        *filter_to_ffmpeg_params(TONE, PCM_FORMAT, ir_dir=""),
    ]
    assert plan.dsp_param_count == len(plan.filter_params)


@pytest.mark.parametrize(
    ("dsp", "group_members", "volume"),
    [
        (DSPConfig(enabled=False, filters=[LOUDNESS]), None, 20),
        (DSPConfig(enabled=True, filters=[LOUDNESS]), ["player-1", "player-2"], 20),
        (DSPConfig(enabled=True, filters=[LOUDNESS]), None, None),
    ],
    ids=["dsp_off", "group_without_dsp", "unknown_volume"],
)
def test_loudness_stays_off_where_it_cannot_play(
    dsp: DSPConfig, group_members: list[str] | None, volume: int | None
) -> None:
    """The DSP switch, a group that cannot run DSP and an unknown volume each play no loudness."""
    audio = _audio(dsp, group_members, volume)

    plan = audio.get_player_output_plan("player-1", PCM_FORMAT, PCM_FORMAT)

    assert plan.filter_params == []
    assert plan.output_details.dsp.filters == []


@dataclass
class _Following:
    """Loudness that follows the volume of player-1, with the timers it set."""

    dsp_loudness: PlayerDspLoudness
    player: MagicMock
    mass: MusicAssistant
    timers: list[asyncio.TimerHandle] = field(default_factory=list)

    @property
    def hand_over(self) -> AsyncMock:
        """Return the handover of the streams, which takes a change by default."""
        return cast("AsyncMock", self.mass.streams.audio.hand_over_dsp)

    async def change_volume(self, *volumes: int) -> None:
        """Change the volume step by step, then run the timer of the volume it settles at."""
        self.timers.clear()
        scheduled = cast("MagicMock", self.mass.call_later)
        scheduled.reset_mock()
        for volume in volumes:
            before, self.player.state.volume_level = self.player.state.volume_level, volume
            self.dsp_loudness._on_player_update(self.player, {"volume_level": (before, volume)})
        # each step replaced the timer of the step before
        assert [timer.cancelled() for timer in self.timers] == [True] * (len(volumes) - 1) + [False]
        delay, follow, *args = scheduled.call_args.args
        assert delay == LOUDNESS_SETTLE_SECONDS
        self.mass.cancel_timer(scheduled.call_args.kwargs["task_id"])
        with suppress(asyncio.CancelledError):
            await follow(*args)


@pytest.fixture
def following(mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> _Following:
    """Return loudness at the reference volume of a player that plays a stream."""
    player = _player(volume=40)
    mass_minimal.players = MagicMock()
    mass_minimal.players.get_player.return_value = player
    mass_minimal.streams = MagicMock()
    mass_minimal.streams.audio.hand_over_dsp = AsyncMock(return_value=HEARD_AT)
    monkeypatch.setattr(mass_minimal, "signal_event", MagicMock())
    monkeypatch.setattr(
        mass_minimal.config, "get_player_dsp_config", lambda _player_id: deepcopy(LOUDNESS_DSP)
    )
    loudness = PlayerDspLoudness(mass_minimal)
    following = _Following(loudness, player, mass_minimal)
    call_later = mass_minimal.call_later

    def _keep_timer(*args: Any, **kwargs: Any) -> asyncio.TimerHandle:
        timer = call_later(*args, **kwargs)
        following.timers.append(timer)
        return timer

    monkeypatch.setattr(mass_minimal, "call_later", MagicMock(side_effect=_keep_timer))
    assert loudness.bass_db("player-1", LOUDNESS_DSP) == 0.0
    return following


@pytest.mark.parametrize("heard_at", [HEARD_AT, None], ids=["taken", "not_taken"])
async def test_volume_change_hands_the_stream_over_and_never_restarts(
    following: _Following, heard_at: float | None
) -> None:
    """A stream moves to the new boost or keeps its own, without a restart or a DSP event."""
    mass = following.mass
    following.hand_over.return_value = heard_at

    await following.change_volume(20)

    bass_db = following.dsp_loudness.bass_db("player-1", LOUDNESS_DSP)
    assert bass_db is not None
    assert bass_db > 0
    following.hand_over.assert_awaited_once_with("player-1", heard_late=True)
    # a restart would stop or play the player, or apply a DSP change through it
    assert {name for name, _args, _kwargs in cast("MagicMock", mass.players).method_calls} == {
        "get_player"
    }
    cast("MagicMock", mass.signal_event).assert_not_called()


async def test_volume_hands_over_once_it_settles_and_only_for_a_step_worth_hearing(
    following: _Following,
) -> None:
    """A slider drag hands over once, a change under 0.5 dB of bass waits for a bigger one."""
    hand_over = following.hand_over

    await following.change_volume(35, 30, 25, 20)
    dragged = hand_over.await_count
    await following.change_volume(21)
    small = hand_over.await_count
    await following.change_volume(22)

    assert (dragged, small, hand_over.await_count) == (1, 1, 2)


@pytest.mark.parametrize(
    "failure", [None, asyncio.CancelledError()], ids=["not_taken", "cancelled"]
)
async def test_boost_a_stream_did_not_take_is_handed_over_at_the_next_settle(
    following: _Following, failure: Any
) -> None:
    """After a handover that failed, a small volume step still moves the stream to its boost."""
    hand_over = following.hand_over
    if isinstance(failure, BaseException):
        hand_over.side_effect = failure
    else:
        hand_over.return_value = failure

    await following.change_volume(20)
    hand_over.side_effect, hand_over.return_value = None, HEARD_AT
    await following.change_volume(21)

    assert hand_over.await_count == 2


async def test_a_volume_change_while_loudness_is_off_plays_once_it_is_back_on(
    following: _Following, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A volume step while loudness is off waits for nothing, and plays once loudness is back."""
    loudness, player = following.dsp_loudness, following.player
    with monkeypatch.context() as off:
        off.setattr(
            following.mass.config,
            "get_player_dsp_config",
            lambda _player_id: DSPConfig(enabled=False, filters=[LOUDNESS]),
        )
        player.state.volume_level = 10
        loudness._on_player_update(player, {"volume_level": (40, 10)})
        player.state.volume_level = 15
        loudness._on_player_update(player, {"volume_level": (10, 15)})

    assert following.timers == []
    assert (loudness.bass_db("player-1", LOUDNESS_DSP) or 0.0) > 0


async def test_a_removed_player_is_no_longer_followed(following: _Following) -> None:
    """A removed player's pending step is dropped, and its boost is worked out anew if it returns."""
    loudness, player = following.dsp_loudness, following.player
    player.state.volume_level = 20
    loudness._on_player_update(player, {"volume_level": (40, 20)})

    loudness._on_player_removed(MassEvent(EventType.PLAYER_REMOVED, object_id="player-1"))
    loudness._on_player_update(player, {"volume_level": (20, 20)})

    assert [timer.cancelled() for timer in following.timers] == [True]
    assert (loudness.bass_db("player-1", LOUDNESS_DSP) or 0.0) > 0


async def test_a_boost_replaced_during_a_handover_that_fails_is_kept(
    following: _Following,
) -> None:
    """A save that changes the reference volume during a handover keeps the boost of its chain."""
    loudness, player = following.dsp_loudness, following.player
    started, release = asyncio.Event(), asyncio.Event()

    async def _fails_later(_player_id: str, **_kwargs: Any) -> None:
        started.set()
        await release.wait()

    following.hand_over.side_effect = _fails_later
    player.state.volume_level = 20
    handover = asyncio.create_task(loudness._follow_volume("player-1"))
    await started.wait()
    # the plan the save hands over reads the boost of the new reference volume
    saved = DSPConfig(enabled=True, filters=[LoudnessFilter(enabled=True, reference_volume=60)])
    boost = loudness.bass_db("player-1", saved)
    release.set()
    await handover
    player.state.volume_level = 30

    # a boost that was dropped would be worked out again from the volume
    assert loudness.bass_db("player-1", saved) == boost


async def test_a_settle_during_a_handover_hands_over_also_a_small_step(
    following: _Following,
) -> None:
    """A step too small to hand over on its own still moves streams a running handover moves."""
    loudness, player, mass = following.dsp_loudness, following.player, following.mass
    lands = asyncio.Event()

    async def _lands_later(_player_id: str, **_kwargs: Any) -> float:
        await lands.wait()
        return HEARD_AT

    def _settle(volume: int) -> asyncio.Task[None]:
        """Follow a volume as the settle timer does, which cancels a handover that still runs."""
        player.state.volume_level = volume
        return mass.create_task(
            loudness._follow_volume("player-1"),
            task_id="dsp_loudness_player-1",
            abort_existing=True,
        )

    following.hand_over.side_effect = _lands_later
    first = _settle(20)
    second = _settle(21)
    # the first handover ends cancelled while the second one runs
    await asyncio.gather(first, return_exceptions=True)
    third = _settle(22)
    lands.set()
    await asyncio.gather(second, third, return_exceptions=True)

    assert following.hand_over.await_count == 3


STREAM_ITEMS = ("item-1", "item-2")


@dataclass
class _Streaming:
    """Player-1 with loudness and a queue whose streams report their playback details."""

    audio: StreamsAudio
    items: dict[str, SimpleNamespace]

    def stream(self, item_id: str, channels: int) -> AsyncGenerator[bytes]:
        """Return the stream of a queue item, with the live stage when it is stereo."""
        pcm_format = AudioFormat(
            content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32, channels=channels
        )
        get_plan = partial(
            self.audio.get_player_output_plan,
            "player-1",
            pcm_format,
            pcm_format,
            queue_id="queue-1",
            session_id="session-1",
            queue_item_id=item_id,
        )
        stream, _rest = self.audio.get_live_dsp_stream(
            _silence(channels), get_plan(), get_plan, ("queue-1", "session-1", item_id)
        )
        return stream

    async def settle_at(self, volume: int) -> None:
        """Change the volume of the player and follow it as the settle timer does."""
        cast("Any", self.audio.mass).players.get_player.return_value.state.volume_level = volume
        await self.audio.dsp_loudness._follow_volume("player-1")

    def shown_boosts(self) -> dict[str, float | None]:
        """Return the loudness boost the playback details of each streamed queue item show."""
        shown: dict[str, float | None] = {}
        for item_id, item in self.items.items():
            if item.streamdetails.audio_processing is None:
                continue
            (output,) = item.streamdetails.audio_processing.outputs
            (loudness,) = output.dsp.filters
            shown[item_id] = loudness.bass_db
        return shown


async def _silence(channels: int) -> AsyncGenerator[bytes]:
    chunk = np.zeros((4800, channels), dtype=np.float32).tobytes()
    while True:
        yield chunk
        await asyncio.sleep(0)


@pytest.fixture
def streaming() -> _Streaming:
    """Return player-1 at volume 30 with loudness, playing item-1 with item-2 next."""
    audio = _audio(DSPConfig(enabled=True, filters=[LOUDNESS]), volume=30)
    mass = cast("Any", audio.mass)
    mass.streams.audio = audio
    manager = mass.streams.audio_processing = AudioProcessingManager(mass)
    items = {
        item_id: SimpleNamespace(
            queue_item_id=item_id,
            streamdetails=StreamDetails(
                provider="test",
                item_id=item_id,
                audio_format=PCM_FORMAT,
                media_type=MediaType.TRACK,
            ),
        )
        for item_id in STREAM_ITEMS
    }
    queue = SimpleNamespace(
        queue_id="queue-1", current_item=items["item-1"], next_item=items["item-2"], current_index=0
    )
    mass.player_queues.get.return_value = queue
    mass.player_queues.get_item.side_effect = lambda _queue_id, item_id: items[item_id]
    mass.player_queues.queue_data_or_none.return_value = SimpleNamespace(
        session_id="session-1", items=list(items.values()), queue=queue
    )
    manager.start_session("queue-1", "session-1")
    for item_id in STREAM_ITEMS:
        manager.update_item_context(
            "queue-1", "session-1", item_id, AudioQueueProcessing(pcm_format=PCM_FORMAT)
        )
    return _Streaming(audio, items)


async def test_a_stream_without_the_stage_keeps_showing_its_boost_when_the_next_one_moves(
    streaming: _Streaming, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mono stream shows the boost it started with, the stereo stream after it the new one."""
    monkeypatch.setattr(FilterHandover, "hand_over", AsyncMock(return_value=0))
    streaming.stream("item-1", channels=1)
    prepared = streaming.stream("item-2", channels=2)
    await anext(prepared)

    await streaming.settle_at(20)
    await prepared.aclose()

    assert streaming.shown_boosts() == {
        "item-1": loudness_bass_db(30, 40),
        "item-2": loudness_bass_db(20, 40),
    }


async def test_a_stream_whose_new_chain_fails_to_start_keeps_showing_its_boost(
    streaming: _Streaming, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stream that could not take the boost of a volume step shows the one it still plays."""
    hand_over = AsyncMock(return_value=0)
    monkeypatch.setattr(FilterHandover, "hand_over", hand_over)
    playing = streaming.stream("item-1", channels=2)
    await anext(playing)
    hand_over.side_effect = AudioError("The new filter chain did not start")

    await streaming.settle_at(20)
    await playing.aclose()

    assert streaming.shown_boosts() == {"item-1": loudness_bass_db(30, 40)}
