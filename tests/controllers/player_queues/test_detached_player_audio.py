"""
Tests for the audio of a queue whose player lost the protocol that plays it.

A device plays on when only its provider went away: the flow stream it still fetches has to
play the track to its end. A device that is gone must not hold a stream slot of a provider.
"""

from __future__ import annotations

import asyncio
from functools import partial
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import CrossfadeMode

from music_assistant.controllers.streams.constants import BUFFER_INACTIVITY_TIMEOUT
from tests.controllers.streams.stream_slot_rig import (
    PCM_FORMAT,
    QUEUE_ID,
    SESSION_ID,
    SlotRig,
    UnlimitedProvider,
    source,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.queue_item import QueueItem

TRACK_SECONDS = 20


async def _start_flow(rig: SlotRig, gate: asyncio.Event) -> tuple[AsyncGenerator[bytes], QueueItem]:
    """
    Let a player fetch the first audio of a flow stream of two tracks.

    :param rig: The rig that plays the queue.
    :param gate: Opened by the test when the source of the first track may go on.
    """
    first, _second = rig.play("track 0", "track 1")
    rig.mass.streams.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
    rig.mass.streams.requested_item_ids.return_value = {first.queue_item_id}
    rig.sources["track 0"] = partial(source, 5, TRACK_SECONDS - 5, gate)
    rig.sources["track 1"] = partial(source, TRACK_SECONDS)
    queue = rig.queues._queue_data[QUEUE_ID].queue
    stream = rig.audio.get_queue_flow_stream(queue, first, PCM_FORMAT, SESSION_ID)
    await anext(stream)
    return stream, first


@pytest.mark.parametrize("rig", [UnlimitedProvider], indirect=True)
async def test_a_track_plays_to_its_end_when_only_the_provider_goes(rig: SlotRig) -> None:
    """The stream a device still fetches sends the whole track before it goes on."""
    gate = asyncio.Event()
    stream, _ = await _start_flow(rig, gate)

    rig.queues.on_player_detached(QUEUE_ID, provider_unloading=True)
    await asyncio.sleep(1)
    gate.set()
    async for _ in stream:
        pass

    play_log = rig.queues._queue_data[QUEUE_ID].flow_mode_stream_log
    assert [(entry.queue_item_id, entry.seconds_streamed) for entry in play_log] == [
        ("item-track 0", TRACK_SECONDS),
        ("item-track 1", TRACK_SECONDS),
    ]


async def test_a_lost_device_frees_its_stream_slot_at_once(rig: SlotRig) -> None:
    """A device that is gone holds no stream slot, also while its request still looks open."""
    stream, _ = await _start_flow(rig, asyncio.Event())
    assert not rig.slot_free()

    rig.queues.on_player_detached(QUEUE_ID)
    await rig.settle()

    assert rig.slot_free()
    await stream.aclose()


@pytest.mark.parametrize("closes", [False, True], ids=["stops_reading", "closes_the_stream"])
async def test_a_device_that_stops_after_all_frees_its_stream_slot(
    rig: SlotRig, monkeypatch: pytest.MonkeyPatch, closes: bool
) -> None:
    """Audio that was kept for a device goes once nothing has read it for a while."""
    # the buffer reads the wall clock, which has to follow the virtual clock here
    monkeypatch.setattr("time.time", asyncio.get_running_loop().time)
    stream, first = await _start_flow(rig, asyncio.Event())
    rig.queues.on_player_detached(QUEUE_ID, provider_unloading=True)
    await rig.settle()
    if closes:
        await stream.aclose()
    assert not rig.slot_free()
    assert rig.fills(rig.buffer(first))

    # the buffer looks every 30 seconds whether it is still read
    await asyncio.sleep(BUFFER_INACTIVITY_TIMEOUT + 60)

    assert rig.slot_free()
    await stream.aclose()
