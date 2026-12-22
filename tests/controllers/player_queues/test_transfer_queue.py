"""Tests for PlayerQueuesController.transfer_queue: the swap of two queues, its locks and ungroup."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Generator
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import (
    AlbumType,
    EventType,
    PlaybackState,
    PlayerType,
    SleepTimerMode,
)
from music_assistant_models.errors import (
    PlayerCommandFailed,
    PlayerUnavailableError,
    QueueEmpty,
    ResourceBusyError,
)
from music_assistant_models.media_items import Album, ItemMapping, Radio, Track
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem, QueueItemOrigin

from music_assistant.constants import ATTR_PLAY_ACTION_IN_PROGRESS
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.helpers import (
    handle_play_action,
    played_as_part_of_album,
    played_from_album,
)
from music_assistant.controllers.player_queues.state import PlayerQueueData, SleepTimerTarget
from music_assistant.controllers.players import PlayerController
from music_assistant.controllers.players.constants import PlayerLockPurpose
from tests.common import (
    bare_player_controller,
    bind_queue_id,
    use_queue_id_binding,
    virtual_loop_clock,
)

from .test_flow_position_jump import QUEUE_ID as FLOW_QUEUE_ID
from .test_flow_position_jump import _controller as _flow_controller
from .test_flow_position_jump import _player as _flow_player
from .test_queue_snapshot import QUEUE_ID, _mix_in_a_used_up_album, _track
from .test_queue_snapshot import _controller as _content_controller


class _DummyACM:
    """Minimal async context manager stand-in for wait_for_player_update."""

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> bool:
        return False


def _fake_controller(target_player: MagicMock) -> MagicMock:
    """
    Build a controller stand-in for the ungroup tests, with the given player as every player.

    The source queue is idle so the capture/stop/resume path is a no-op; the test
    only exercises the pre-transfer ungroup branch.
    """
    fake = _shuffle_controller(source_shuffle_enabled=False)
    fake.mass.players.get_player = MagicMock(return_value=target_player)
    fake.mass.players.cmd_ungroup = AsyncMock()
    fake.mass.players.wait_for_player_update = MagicMock(return_value=_DummyACM())
    return fake


async def test_transfer_queue_ad_hoc_member_ungroups_target_not_leader() -> None:
    """
    Transferring onto an ad-hoc sync member frees the target itself, not its leader.

    Ungrouping the leader would transfer leadership to a remaining member and
    recurse back into transfer_queue, so only the target may be ungrouped.
    """
    target_player = MagicMock()
    target_player.type = PlayerType.PLAYER
    target_player.synced_to = "leaderA"
    target_player.active_group = None
    fake = _fake_controller(target_player)

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    fake.mass.players.cmd_ungroup.assert_awaited_once_with("tgt")


async def test_transfer_queue_refuses_non_audio_target() -> None:
    """
    A target that can never render audio is refused before anything is touched.

    The source queue must survive intact: no stop, no swap, no clear.
    """
    target_player = MagicMock()
    target_player.type = PlayerType.VISUALIZER
    target_player.name = "Lights"
    fake = _fake_controller(target_player)
    source_queue_id = fake.queue_id_for("src")

    with pytest.raises(PlayerCommandFailed) as error:
        await PlayerQueuesController.transfer_queue(
            cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
        )

    assert error.value.translation_key == "player_cannot_play_audio"
    assert error.value.translation_args == ["Lights"]

    fake.stop.assert_not_awaited()
    fake._clear.assert_not_called()
    assert fake.queue_id_for("src") == source_queue_id
    fake.mass.players.cmd_ungroup.assert_not_awaited()


async def test_transfer_queue_group_member_ungroups_group() -> None:
    """Transferring onto a virtual-group member releases the group player itself."""
    target_player = MagicMock()
    target_player.type = PlayerType.PLAYER
    target_player.synced_to = None
    target_player.active_group = "groupP"
    fake = _fake_controller(target_player)

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    fake.mass.players.cmd_ungroup.assert_awaited_once_with("groupP")


def _shuffle_controller(
    source_shuffle_enabled: bool,
    target_shuffle_enabled: bool = False,
    source_is_dynamic: bool = False,
    *,
    source_crossfade_override: bool | None = None,
    source_autoplay_override: bool | None = None,
    target_crossfade_override: bool | None = None,
    target_autoplay_override: bool | None = None,
) -> MagicMock:
    """
    Build a controller stand-in for the players "src" and "tgt", whose queues are real records.

    Each player has a queue id of its own, which the transfer swaps.

    :param source_shuffle_enabled: Whether shuffle is on for the queue being handed over.
    :param target_shuffle_enabled: Whether shuffle is on for the queue being handed to.
    :param source_is_dynamic: Whether the source queue is managed by a dynamic source.
    :param source_crossfade_override: Pinned crossfade override on the source queue, if any.
    :param source_autoplay_override: Pinned autoplay override on the source queue, if any.
    :param target_crossfade_override: Pinned crossfade override already on the target, if any.
    :param target_autoplay_override: Pinned autoplay override already on the target, if any.
    """
    fake = MagicMock()
    use_queue_id_binding(fake)
    source_queue_id = bind_queue_id(fake, "src")
    target_queue_id = bind_queue_id(fake, "tgt")
    source_queue = PlayerQueue(
        queue_id=source_queue_id,
        active=True,
        display_name="Src",
        available=True,
        items=0,
        shuffle_enabled=source_shuffle_enabled,
        smart_shuffle_active=source_is_dynamic,
        is_dynamic=source_is_dynamic,
        # the wire fields carry the already-resolved effective value for these tests
        crossfade_enabled=bool(source_crossfade_override),
        autoplay_enabled=bool(source_autoplay_override),
    )
    target_queue = PlayerQueue(
        queue_id=target_queue_id,
        active=True,
        display_name="Tgt",
        available=True,
        items=0,
        shuffle_enabled=target_shuffle_enabled,
        crossfade_enabled=bool(target_crossfade_override),
        autoplay_enabled=bool(target_autoplay_override),
    )

    fake._resolve_queue_id = fake.queue_id_for
    fake.get = MagicMock(side_effect=lambda queue_id: _queue(fake, queue_id))
    fake._queue_data = {
        source_queue_id: PlayerQueueData(
            queue=source_queue,
            items=[
                QueueItem.from_media_item(
                    source_queue_id,
                    Track(item_id="t0", provider="library", name="T0", provider_mappings=set()),
                )
            ],
            crossfade_override=source_crossfade_override,
            autoplay_override=source_autoplay_override,
        ),
        target_queue_id: PlayerQueueData(
            queue=target_queue,
            crossfade_override=target_crossfade_override,
            autoplay_override=target_autoplay_override,
        ),
    }
    fake.stop = AsyncMock()
    fake.resume = AsyncMock()
    fake._clear = MagicMock()
    fake.update_items = MagicMock()
    fake.is_smart_shuffle_active = MagicMock(side_effect=lambda queue: queue.is_dynamic)
    # bind the real toggle resolver (with stubbed globals) so the swap under test
    # exercises actual logic
    defaults = {"autoplay_enabled": True, "crossfade_enabled": False}
    fake.mass.config.get_raw_core_config_value = MagicMock(
        side_effect=lambda _core_module, key, _default: defaults[key]
    )
    fake._resolve_default_toggles = lambda queue_data: (
        PlayerQueuesController._resolve_default_toggles(fake, queue_data)
    )
    target_player = MagicMock()
    target_player.type = PlayerType.PLAYER
    target_player.synced_to = None
    target_player.active_group = None
    target_player.offline_by_power_control = False
    fake.mass.players.get_player = MagicMock(return_value=target_player)
    fake.mass.streams.is_smart_fades_active = MagicMock(return_value=False)
    _bind_transfer_steps(fake)
    return fake


async def test_the_moved_queue_keeps_its_album_credit_bookkeeping() -> None:
    """A credited album stays credited on the player the queue moves to."""
    fake = _shuffle_controller(source_shuffle_enabled=False)
    album = Album(
        item_id="a1",
        provider="library",
        name="A",
        provider_mappings=set(),
        album_type=AlbumType.ALBUM,
    )
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set(), album=album)
    source_data = _queue_of(fake, "src")
    item = QueueItem.from_media_item(source_data.queue.queue_id, track)
    item.origin = QueueItemOrigin(container=ItemMapping.from_item(album))
    source_data.credited_albums = {"library://album/a1"}

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    target_data = _queue_of(fake, "tgt")
    assert target_data is source_data
    assert target_data.credited_albums == {"library://album/a1"}
    # and the album is not credited a second time on the new player
    assert (
        PlayerQueuesController._claim_album_credit(
            cast("PlayerQueuesController", fake), target_data, item
        )
        is None
    )
    assert _queue_of(fake, "src").credited_albums == set()


async def test_the_moved_queue_keeps_its_owner() -> None:
    """The queue stays its owner's, not whoever last played on the target."""
    fake = _shuffle_controller(source_shuffle_enabled=False)
    _queue_of(fake, "src").userid = "listener"
    _queue_of(fake, "tgt").userid = "housemate"

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    assert _queue_of(fake, "tgt").userid == "listener"
    assert _queue_of(fake, "src").userid is None


async def test_the_targets_own_shuffle_does_not_survive_a_move() -> None:
    """The queue brings its own shuffle state, and the source keeps showing its own."""
    fake = _shuffle_controller(source_shuffle_enabled=False, target_shuffle_enabled=True)

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    assert _queue_of(fake, "tgt").queue.shuffle_enabled is False
    assert _queue_of(fake, "src").queue.shuffle_enabled is False


async def test_a_shuffled_queue_stays_shuffled_and_the_source_keeps_its_shuffle() -> None:
    """A shuffled queue moved to another player stays shuffled there; the source shows shuffle."""
    fake = _shuffle_controller(source_shuffle_enabled=True)

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    assert _queue_of(fake, "tgt").queue.shuffle_enabled is True
    assert _queue_of(fake, "src").queue.shuffle_enabled is True


async def test_the_moved_queue_keeps_where_the_smart_fades_ordering_ended() -> None:
    """The target orders Smart Fades batches behind the same item; the emptied queue orders none."""
    fake = _shuffle_controller(source_shuffle_enabled=True)
    _queue_of(fake, "src").fade_ordered_until = "item-24"
    _queue_of(fake, "tgt").fade_ordered_until = "item-7"

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    assert _queue_of(fake, "tgt").fade_ordered_until == "item-24"
    assert _queue_of(fake, "src").fade_ordered_until is None


async def test_the_shuffle_of_a_dynamic_source_goes_with_it() -> None:
    """The shuffle imposed by a dynamic source follows it to the target player."""
    fake = _shuffle_controller(source_shuffle_enabled=True, source_is_dynamic=True)
    fake._clear.side_effect = lambda queue_id, skip_stop=False: PlayerQueuesController._clear(
        cast("PlayerQueuesController", fake), queue_id, skip_stop
    )

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    target_queue = _queue_of(fake, "tgt").queue
    source_queue = _queue_of(fake, "src").queue
    assert target_queue.is_dynamic is True
    assert target_queue.shuffle_enabled is True
    assert source_queue.is_dynamic is False
    assert source_queue.shuffle_enabled is False
    assert source_queue.smart_shuffle_active is False


async def test_the_moved_queue_and_the_source_keep_the_pinned_toggle_overrides() -> None:
    """
    The moved queue keeps its pinned overrides, and the source player's new queue gets a copy.

    The target's own overrides do not survive on either player.
    """
    fake = _shuffle_controller(
        source_shuffle_enabled=False,
        source_crossfade_override=True,
        source_autoplay_override=False,
        target_crossfade_override=False,
        target_autoplay_override=True,
    )

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    for player_id in ("tgt", "src"):
        queue_data = _queue_of(fake, player_id)
        assert queue_data.crossfade_override is True, player_id
        assert queue_data.autoplay_override is False, player_id
        assert queue_data.queue.crossfade_enabled is True, player_id
        assert queue_data.queue.autoplay_enabled is False, player_id


@pytest.fixture
def frozen_clock() -> Generator[None]:
    """Stop the wall clock, so a playing source stays at the position the test gave it."""
    with patch("time.time", return_value=1_000.0):
        yield


def _playing_transfer(
    target_state: PlaybackState,
    media_item: Track | Radio,
    *,
    source_position: float = 20,
    item_in_queue: bool = True,
    target_ended: bool = False,
) -> tuple[MagicMock, QueueItem]:
    """
    Build a controller stand-in whose source plays an item, with a target on its own clock at 150 s.

    :param target_state: Playback state of the target queue.
    :param media_item: The media the source queue is playing.
    :param source_position: Where the source is in that item, in seconds.
    :param item_in_queue: Whether the current item is still among the transferred items.
    :param target_ended: Whether the target's own queue had played to its end.
    """
    fake = _shuffle_controller(source_shuffle_enabled=False)
    source_data = _queue_of(fake, "src")
    item = QueueItem.from_media_item(source_data.queue.queue_id, media_item)
    source_queue = source_data.queue
    source_queue.state = PlaybackState.PLAYING
    source_queue.elapsed_time = source_position
    source_queue.elapsed_time_last_updated = time.time()
    source_queue.current_item = item
    target_queue = _queue_of(fake, "tgt").queue
    target_queue.state = target_state
    target_queue.elapsed_time = 150
    target_queue.elapsed_time_last_updated = time.time()
    target_queue.ended = target_ended
    source_data.items = [item]
    fake.index_by_id = MagicMock(return_value=0 if item_in_queue else None)
    fake.play_index = AsyncMock()
    return fake, item


async def test_a_moved_queue_whose_current_item_is_gone_is_resumed_from_another_item() -> None:
    """
    A moved queue whose current item was deleted starts its remaining item from the start.

    The index the source's player had buffered describes the play on the source player, so
    the moved queue drops it.
    """
    fake = _shuffle_controller(source_shuffle_enabled=False)
    fake.play_index = AsyncMock()
    # the real resume (without its play action wrapper) picks the item and position to load
    fake.resume = cast("Any", PlayerQueuesController.resume).__wrapped__.__get__(fake)
    for name in ("index_by_id", "get_item", "queue_data_or_none"):
        setattr(fake, name, getattr(PlayerQueuesController, name).__get__(fake))
    source_data = _queue_of(fake, "src")
    source_queue_id = source_data.queue.queue_id
    deleted = QueueItem.from_media_item(
        source_queue_id, Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    )
    remaining = QueueItem.from_media_item(
        source_queue_id, Track(item_id="t2", provider="library", name="T2", provider_mappings=set())
    )
    source_queue = source_data.queue
    source_queue.state = PlaybackState.PAUSED
    source_queue.resume_pos = 150
    source_queue.current_index = 0
    source_queue.current_item = deleted
    source_queue.index_in_buffer = 0
    source_data.items = [remaining]

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=True
    )

    assert _queue_of(fake, "tgt").queue.index_in_buffer is None
    fake.play_index.assert_awaited_once_with(source_queue_id, remaining.queue_item_id, 0, False)


@pytest.mark.parametrize(
    ("target_state", "target_ended"),
    [
        (PlaybackState.PLAYING, False),
        (PlaybackState.PAUSED, False),
        (PlaybackState.IDLE, False),
        (PlaybackState.IDLE, True),
    ],
)
@pytest.mark.usefixtures("frozen_clock")
async def test_transfer_queue_starts_the_item_at_the_source_position(
    target_state: PlaybackState, target_ended: bool
) -> None:
    """
    The moved item starts where the source was, whatever the target played before.

    A target that plays or is paused is stopped first, as the source is.

    :param target_state: Playback state of the target queue.
    :param target_ended: Whether the target's own queue had played to its end.
    """
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, item = _playing_transfer(target_state, track, target_ended=target_ended)
    source_queue_id = fake.queue_id_for("src")
    target_queue_id = fake.queue_id_for("tgt")

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=True
    )

    fake.play_index.assert_awaited_once_with(source_queue_id, item.queue_item_id, 20)
    fake.resume.assert_not_awaited()
    stopped = [source_queue_id]
    if target_state != PlaybackState.IDLE:
        stopped.append(target_queue_id)
    assert [call.args[0] for call in fake.stop.await_args_list] == stopped


@pytest.mark.usefixtures("frozen_clock")
async def test_transfer_queue_starts_an_item_the_source_just_began_at_zero() -> None:
    """A source at 0 s does not let the target fall back to its own last position."""
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, item = _playing_transfer(PlaybackState.PAUSED, track, source_position=0)
    source_queue_id = fake.queue_id_for("src")

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=True
    )

    fake.play_index.assert_awaited_once_with(source_queue_id, item.queue_item_id, 0)


async def test_transfer_queue_starts_radio_from_the_start() -> None:
    """A radio stream is not started part way in."""
    radio = Radio(item_id="r1", provider="library", name="R1", provider_mappings=set())
    fake, item = _playing_transfer(PlaybackState.PLAYING, radio)
    source_queue_id = fake.queue_id_for("src")

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=True
    )

    fake.play_index.assert_awaited_once_with(source_queue_id, item.queue_item_id, 0)


@pytest.mark.parametrize("current_item", ["missing", "none"])
@pytest.mark.usefixtures("frozen_clock")
async def test_transfer_queue_resumes_without_a_current_item_in_the_queue(
    current_item: str,
) -> None:
    """
    Without a current item that is in the queue, resume() picks where to start.

    :param current_item: Whether the current item is missing from the items or not set at all.
    """
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, _item = _playing_transfer(PlaybackState.PLAYING, track, item_in_queue=False)
    source_queue_id = fake.queue_id_for("src")
    if current_item == "none":
        _queue_of(fake, "src").queue.current_item = None

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=True
    )

    fake.resume.assert_awaited_once_with(source_queue_id)
    fake.play_index.assert_not_awaited()
    assert _queue_of(fake, "tgt").queue.resume_pos == 20


async def test_the_targets_own_ended_state_does_not_stay_on_either_player() -> None:
    """A target whose own queue had ended shows neither the moved music nor its source ended."""
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, _item = _playing_transfer(PlaybackState.IDLE, track, target_ended=True)

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    assert _queue_of(fake, "tgt").queue.ended is False
    assert _queue_of(fake, "src").queue.ended is False


async def test_transfer_queue_restarts_a_queue_that_had_ended() -> None:
    """A queue that played to its end stays ended on the target, so resume() starts it over."""
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, _item = _playing_transfer(PlaybackState.PLAYING, track, source_position=0)
    source_queue_id = fake.queue_id_for("src")
    source_queue = _queue_of(fake, "src").queue
    source_queue.state = PlaybackState.IDLE
    source_queue.ended = True

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=True
    )

    fake.resume.assert_awaited_once_with(source_queue_id)
    fake.play_index.assert_not_awaited()
    assert _queue_of(fake, "tgt").queue.ended is True


@pytest.mark.usefixtures("frozen_clock")
async def test_transfer_queue_carries_the_source_clock_without_auto_play() -> None:
    """A later resume() on the target reads the source's position, not the target's own clock."""
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, _item = _playing_transfer(PlaybackState.IDLE, track, source_position=0)

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    target_queue = _queue_of(fake, "tgt").queue
    assert target_queue.elapsed_time == 0
    assert (
        PlayerQueuesController._last_played_position(
            cast("PlayerQueuesController", fake), target_queue
        )
        == 0
    )


async def test_transfer_queue_carries_no_position_from_a_queue_that_had_ended() -> None:
    """An ended queue arrives at 0 s, not at the end of the item it finished on."""
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, item = _playing_transfer(PlaybackState.IDLE, track, source_position=0)
    source_data = _queue_of(fake, "src")
    source_queue = source_data.queue
    source_queue.state = PlaybackState.IDLE
    source_queue.ended = True
    source_queue.resume_pos = 0
    fake._queue_data[source_queue.queue_id].prev_state = {
        "current_item_id": item.queue_item_id,
        "last_playing_elapsed_time": 238,
    }
    fake._last_played_position = lambda queue: PlayerQueuesController._last_played_position(
        cast("PlayerQueuesController", fake), queue
    )

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    target_queue = _queue_of(fake, "tgt").queue
    assert target_queue.ended is True
    assert target_queue.resume_pos == 0
    assert target_queue.elapsed_time == 0


async def test_transfer_queue_holds_the_playback_locks_of_both_players() -> None:
    """The transfer runs under the playback locks of the source's and the target's player."""
    fake = _shuffle_controller(source_shuffle_enabled=False)

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    fake.mass.players.get_playback_locks.assert_called_once_with("src", "tgt")


async def test_a_play_action_on_the_target_waits_for_the_whole_transfer() -> None:
    """
    A play action on the target does not run in the middle of a transfer onto it.

    Without the lock, a play on the target while the transfer stops the source would be
    replaced by the transfer's own start. Once the transfer is done, the play runs on the
    queue the target holds now: the moved one.
    """
    fake = _shuffle_controller(source_shuffle_enabled=False)
    _with_real_locks(fake)
    source_queue_id = fake.queue_id_for("src")
    target_queue_id = fake.queue_id_for("tgt")
    source_queue = _queue_of(fake, "src").queue
    source_queue.state = PlaybackState.PLAYING
    source_queue.elapsed_time_last_updated = time.time()
    order: list[str] = []
    stopping = asyncio.Event()
    release = asyncio.Event()

    async def _stop(_queue_id: str) -> None:
        stopping.set()
        await release.wait()
        order.append("transfer")

    fake.stop = AsyncMock(side_effect=_stop)

    async def _play(queue_id: str) -> None:
        order.append(f"play on {queue_id}")

    transfer = asyncio.create_task(
        PlayerQueuesController.transfer_queue(
            cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
        )
    )
    await stopping.wait()
    play = asyncio.create_task(
        _play_action(cast("PlayerQueuesController", fake), target_queue_id, _play)
    )
    for _ in range(5):
        await asyncio.sleep(0)
    assert not play.done()

    release.set()
    await asyncio.gather(transfer, play)

    assert order == ["transfer", f"play on {source_queue_id}"]


async def test_a_play_action_on_the_source_runs_on_the_emptied_queue() -> None:
    """
    A play action on the source waits for the transfer, and then runs on its emptied new queue.

    Without the lock, a play on the source while the transfer stops it would run on the items
    the transfer is taking away. After the transfer, the source player holds the queue the
    target had, emptied.
    """
    fake = _shuffle_controller(source_shuffle_enabled=False)
    _with_real_locks(fake)
    source_queue_id = fake.queue_id_for("src")
    target_queue_id = fake.queue_id_for("tgt")
    source_queue = _queue_of(fake, "src").queue
    source_queue.state = PlaybackState.PLAYING
    source_queue.elapsed_time_last_updated = time.time()
    order: list[str] = []
    stopping = asyncio.Event()
    release = asyncio.Event()

    async def _stop(_queue_id: str) -> None:
        stopping.set()
        await release.wait()

    fake.stop = AsyncMock(side_effect=_stop)
    fake._clear = MagicMock(
        side_effect=lambda queue_id, **_kwargs: order.append(f"cleared {queue_id}")
    )

    async def _play(queue_id: str) -> None:
        order.append(f"play on {queue_id}")

    transfer = asyncio.create_task(
        PlayerQueuesController.transfer_queue(
            cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
        )
    )
    await stopping.wait()
    play = asyncio.create_task(
        _play_action(cast("PlayerQueuesController", fake), source_queue_id, _play)
    )
    for _ in range(5):
        await asyncio.sleep(0)
    assert not play.done()

    release.set()
    await asyncio.gather(transfer, play)

    assert order == [f"cleared {target_queue_id}", f"play on {target_queue_id}"]
    assert fake.queue_id_for("src") == target_queue_id


async def test_transfer_queue_reads_the_source_state_once_a_play_action_on_it_is_done() -> None:
    """
    Whether the transfer plays follows the source's state after the play action it waited for.

    Read before the lock, a source that a play action was just starting would be handed
    over as not playing.
    """
    fake = _shuffle_controller(source_shuffle_enabled=False)
    _with_real_locks(fake)
    source_queue_id = fake.queue_id_for("src")
    source_queue = _queue_of(fake, "src").queue
    source_queue.elapsed_time_last_updated = time.time()
    started = asyncio.Event()
    release = asyncio.Event()

    async def _start_playing(_queue_id: str) -> None:
        started.set()
        await release.wait()
        source_queue.state = PlaybackState.PLAYING

    play = asyncio.create_task(
        _play_action(cast("PlayerQueuesController", fake), source_queue_id, _start_playing)
    )
    await started.wait()
    transfer = asyncio.create_task(
        PlayerQueuesController.transfer_queue(cast("PlayerQueuesController", fake), "src", "tgt")
    )
    for _ in range(5):
        await asyncio.sleep(0)
    release.set()
    await asyncio.gather(play, transfer)

    fake.resume.assert_awaited_once_with(source_queue_id)


async def test_transfer_queue_reports_a_source_that_went_away_while_it_waited() -> None:
    """A source removed during the wait for its lock is reported as unavailable, not as a crash."""
    fake = _shuffle_controller(source_shuffle_enabled=False)
    _with_real_locks(fake)
    source_queue_id = fake.queue_id_for("src")
    started = asyncio.Event()
    release = asyncio.Event()

    async def _remove_the_source(_queue_id: str) -> None:
        started.set()
        await release.wait()
        fake._queue_data.pop(source_queue_id)

    play = asyncio.create_task(
        _play_action(cast("PlayerQueuesController", fake), source_queue_id, _remove_the_source)
    )
    await started.wait()
    transfer = asyncio.create_task(
        PlayerQueuesController.transfer_queue(cast("PlayerQueuesController", fake), "src", "tgt")
    )
    await asyncio.sleep(0)
    release.set()
    await play

    with pytest.raises(PlayerUnavailableError):
        await transfer
    fake._clear.assert_not_called()
    assert fake.queue_id_for("tgt") != source_queue_id


async def test_transfer_queue_onto_the_same_player_swaps_nothing() -> None:
    """
    A transfer onto the player itself only stops and starts it, under its lock like any other.

    A play action that arrives meanwhile waits for the start.
    """
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, item = _playing_transfer(PlaybackState.IDLE, track)
    _with_real_locks(fake)
    source_queue_id = fake.queue_id_for("src")
    source_data = _queue_of(fake, "src")
    order: list[str] = []
    stopping = asyncio.Event()
    release = asyncio.Event()

    async def _stop(_queue_id: str) -> None:
        stopping.set()
        await release.wait()

    async def _start(*_args: object) -> None:
        order.append("start")

    async def _play(_queue_id: str) -> None:
        order.append("play")

    fake.stop = AsyncMock(side_effect=_stop)
    fake.play_index = AsyncMock(side_effect=_start)
    transfer = asyncio.create_task(
        PlayerQueuesController.transfer_queue(
            cast("PlayerQueuesController", fake), "src", "src", auto_play=True
        )
    )
    await stopping.wait()
    play = asyncio.create_task(
        _play_action(cast("PlayerQueuesController", fake), source_queue_id, _play)
    )
    for _ in range(5):
        await asyncio.sleep(0)
    release.set()
    await asyncio.gather(transfer, play)

    assert order == ["start", "play"]
    fake.play_index.assert_awaited_once_with(source_queue_id, item.queue_item_id, 20)
    assert fake.queue_id_for("src") == source_queue_id
    assert _queue_of(fake, "src") is source_data
    assert source_data.items == [item]
    fake._clear.assert_not_called()


@pytest.mark.parametrize("busy", ["src", "tgt"])
async def test_a_transfer_that_can_not_get_a_player_fails_as_busy_and_changes_nothing(
    busy: str,
) -> None:
    """
    A transfer whose source or target stays busy fails as busy, with both queues as they were.

    :param busy: The player another command holds.
    """
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, _item = _playing_transfer(PlaybackState.PAUSED, track)
    players = _with_real_locks(fake)
    queues_before = {
        player_id: _queue_of(fake, player_id).queue.to_dict() for player_id in ("src", "tgt")
    }
    holding = asyncio.Event()
    release = asyncio.Event()

    async def _hold() -> None:
        async with players.get_player_lock(busy, PlayerLockPurpose.PLAYBACK):
            holding.set()
            await release.wait()

    with virtual_loop_clock():
        holder = asyncio.create_task(_hold())
        await holding.wait()
        try:
            with pytest.raises(ResourceBusyError):
                await PlayerQueuesController.transfer_queue(
                    cast("PlayerQueuesController", fake), "src", "tgt"
                )
        finally:
            release.set()
            await holder

    assert {
        player_id: _queue_of(fake, player_id).queue.to_dict() for player_id in ("src", "tgt")
    } == queues_before
    fake.stop.assert_not_awaited()
    fake._clear.assert_not_called()
    fake.play_index.assert_not_awaited()
    fake.mass.players.cmd_ungroup.assert_not_called()


@pytest.mark.parametrize("comes_online", [True, False])
@pytest.mark.usefixtures("frozen_clock")
async def test_a_transfer_powers_a_switched_off_target_on_before_it_takes_the_locks(
    comes_online: bool,
) -> None:
    """
    A target switched off at its power control is powered on while no player is locked.

    One that is still switched off once the locks are held (switched off again) fails as
    unavailable, before anything changed.

    :param comes_online: Whether the device is back when the power on returns.
    """
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, item = _playing_transfer(PlaybackState.IDLE, track)
    players = _with_real_locks(fake)
    source_queue_id = fake.queue_id_for("src")
    target_player = fake.mass.players.get_player("tgt")
    target_player.offline_by_power_control = True
    locked_at_power_on: list[bool] = []

    async def _power_on(_player_id: str) -> None:
        locked_at_power_on.append(
            any(lock.locked() for lock in players._player_command_locks.values())
        )
        target_player.offline_by_power_control = not comes_online

    fake.mass.players._power_on_switched_off_player = AsyncMock(side_effect=_power_on)

    if comes_online:
        await PlayerQueuesController.transfer_queue(
            cast("PlayerQueuesController", fake), "src", "tgt"
        )
        fake.play_index.assert_awaited_once_with(source_queue_id, item.queue_item_id, 20)
    else:
        with pytest.raises(PlayerUnavailableError, match="switched off"):
            await PlayerQueuesController.transfer_queue(
                cast("PlayerQueuesController", fake), "src", "tgt"
            )
        fake.stop.assert_not_awaited()
        fake._clear.assert_not_called()
        assert fake.queue_id_for("src") == source_queue_id
    assert locked_at_power_on == [False]


async def test_a_transfer_that_does_not_play_leaves_a_switched_off_target_off() -> None:
    """Without auto play, the queue moves to a switched-off target without powering it on."""
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, _item = _playing_transfer(PlaybackState.IDLE, track)
    _with_real_locks(fake)
    source_queue_id = fake.queue_id_for("src")
    fake.mass.players.get_player("tgt").offline_by_power_control = True
    fake.mass.players._power_on_switched_off_player = AsyncMock()

    await PlayerQueuesController.transfer_queue(
        cast("PlayerQueuesController", fake), "src", "tgt", auto_play=False
    )

    fake.mass.players._power_on_switched_off_player.assert_not_awaited()
    assert fake.queue_id_for("tgt") == source_queue_id


@pytest.mark.parametrize("wait", ["starts up", "fails"])
async def test_a_transfer_shows_on_a_target_that_starts_up(wait: str) -> None:
    """
    A transfer that plays on a switched-off target shows on the target while it starts up.

    It shows on the target player until it plays, also once the target holds the moved queue,
    and no more when the power on failed. The source player shows none.

    :param wait: How the wait for the target ends.
    """
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, _item = _playing_transfer(PlaybackState.IDLE, track)
    _with_real_locks(fake)
    fake._show_play_action = lambda queue_id: PlayerQueuesController._show_play_action(
        cast("PlayerQueuesController", fake), queue_id
    )
    records = list(fake._queue_data.values())
    target_player = fake.mass.players.get_player("tgt")
    target_player.offline_by_power_control = True
    seen: list[tuple[str, bool, bool]] = []

    def _flagged(player_id: str) -> bool:
        queue = _queue_of(fake, player_id).queue
        return queue.extra_attributes.get(ATTR_PLAY_ACTION_IN_PROGRESS, False) is True

    async def _power_on(_player_id: str) -> None:
        seen.append(("power on", _flagged("tgt"), _flagged("src")))
        if wait == "fails":
            raise PlayerUnavailableError("Player tgt could not be reached")
        target_player.offline_by_power_control = False

    async def _play(*_args: object) -> None:
        seen.append(("play", _flagged("tgt"), _flagged("src")))

    fake.mass.players._power_on_switched_off_player = AsyncMock(side_effect=_power_on)
    fake.play_index = AsyncMock(side_effect=_play)

    if wait == "fails":
        with pytest.raises(PlayerUnavailableError):
            await PlayerQueuesController.transfer_queue(
                cast("PlayerQueuesController", fake), "src", "tgt"
            )
    else:
        await PlayerQueuesController.transfer_queue(
            cast("PlayerQueuesController", fake), "src", "tgt"
        )

    expected = [("power on", True, False)]
    if wait == "starts up":
        expected.append(("play", True, False))
    assert seen == expected, f"the transfer does not show on the target while it starts up: {seen}"
    for queue_data in records:
        assert queue_data.queue.extra_attributes.get(ATTR_PLAY_ACTION_IN_PROGRESS, False) is False
        assert queue_data.play_action_refcount == 0


@pytest.mark.parametrize("taken", [False, True])
@pytest.mark.usefixtures("frozen_clock")
async def test_a_transfer_starts_a_target_a_group_took_once_it_let_go_of_the_players(
    taken: bool,
) -> None:
    """
    The target starts under the transfer's locks, unless it got another owner meanwhile.

    A target that a group took while the transfer held it is started once the transfer let go
    of both players, as a play action that takes the group's lock first.

    :param taken: Whether a group takes the target while the transfer swaps the queues.
    """
    track = Track(item_id="t1", provider="library", name="T1", provider_mappings=set())
    fake, item = _playing_transfer(PlaybackState.IDLE, track)
    players = _with_real_locks(fake)
    source_queue_id = fake.queue_id_for("src")
    owners: dict[str, str] = {}
    players._playback_owner_id = lambda player_id: owners.get(player_id, player_id)  # type: ignore[method-assign]
    fake.mass.players.holds_playback_owner_lock = players.holds_playback_owner_lock
    locked_at_start: list[bool] = []

    def _clear(*_args: object, **_kwargs: object) -> None:
        if taken:
            owners["tgt"] = "group"

    async def _start(*_args: object) -> None:
        locked_at_start.append(
            any(lock.locked() for lock in players._player_command_locks.values())
        )

    fake._clear = MagicMock(side_effect=_clear)
    fake.play_index = AsyncMock(side_effect=_start)

    await PlayerQueuesController.transfer_queue(cast("PlayerQueuesController", fake), "src", "tgt")

    fake.play_index.assert_awaited_once_with(source_queue_id, item.queue_item_id, 20)
    assert locked_at_start == [not taken]


def _queue(fake: MagicMock, queue_id: str) -> PlayerQueue | None:
    """Return the queue of a controller stand-in by its id, None for an unknown id."""
    queue_data = fake._queue_data.get(queue_id)
    return queue_data.queue if queue_data is not None else None


def _queue_of(controller: Any, player_id: str) -> PlayerQueueData:
    """Return the record of the queue a player holds now."""
    return cast("PlayerQueueData", controller._queue_data[controller.queue_id_for(player_id)])


def _bind_transfer_steps(fake: MagicMock) -> None:
    """Let the controller stand-in run the real private steps of a transfer."""
    for name in (
        "_prepare_transfer_target",
        "_swap_queues",
        "_position_to_keep",
        "_put_content_state",
    ):
        setattr(fake, name, getattr(PlayerQueuesController, name).__get__(fake))


def _with_real_locks(fake: MagicMock) -> PlayerController:
    """Give the controller stand-in the real playback locks of a bare players controller."""
    players = bare_player_controller()
    fake.mass.players.get_playback_locks = players.get_playback_locks
    fake.mass.players.get_group_and_player_lock = players.get_group_and_player_lock
    return players


@handle_play_action
async def _play_action(
    _self: PlayerQueuesController, queue_id: str, body: Callable[[str], Awaitable[None]]
) -> None:
    """Run the body as a play action on the queue, under its playback lock."""
    await body(queue_id)


def _content_transfer() -> tuple[PlayerQueuesController, list[QueueItem]]:
    """
    Build a real controller whose source queue holds full content, next to a target with its own.

    The source is the dynamic, shuffled queue of the snapshot tests on the player "src", with a
    play-next pick; the target queue "tgt" on the player "tgt" holds an item, a position,
    seeds, a credited album and an owner of its own.
    """
    ctrl = _content_controller()
    ctrl._bind_queue_id("src", QUEUE_ID)
    ctrl._bind_queue_id("tgt", "tgt")
    source_data = ctrl._queue_data[QUEUE_ID]
    source_items = list(source_data.items)
    source_data.play_next_item_ids = {source_items[2].queue_item_id}
    target_item = QueueItem.from_media_item("tgt", _track("own"))
    target_queue = PlayerQueue(
        queue_id="tgt", active=True, display_name="Tgt", available=True, items=1
    )
    target_queue.current_index = 0
    target_queue.current_item = target_item
    target_queue.resume_pos = 7
    ctrl._queue_data["tgt"] = PlayerQueueData(
        queue=target_queue,
        items=[target_item],
        enqueued_media_items=[_track("own")],
        credited_albums={"test://album/own"},
        userid="user-2",
        fade_ordered_until=target_item.queue_item_id,
        play_next_item_ids={target_item.queue_item_id},
    )
    target_player = MagicMock()
    target_player.type = PlayerType.PLAYER
    target_player.synced_to = None
    target_player.active_group = None
    target_player.offline_by_power_control = False
    ctrl.mass.players.get_player.return_value = target_player
    ctrl.mass.streams.is_smart_fades_active.return_value = False
    return ctrl, source_items


async def test_transfer_queue_moves_the_whole_queue_and_empties_the_targets_own() -> None:
    """
    The target player holds the source's queue with all its content; the source the target's.

    The items, position, shuffle, sources, seeds, credits, owner and picks are the queue's
    own; the queue the source player gets has none of the target's content left.
    """
    ctrl, source_items = _content_transfer()
    source_ids = [item.queue_item_id for item in source_items]
    moved = ctrl._queue_data[QUEUE_ID]

    await ctrl.transfer_queue(QUEUE_ID, "tgt", auto_play=False)

    assert (ctrl.queue_id_for("tgt"), ctrl.queue_id_for("src")) == (QUEUE_ID, "tgt")
    assert (ctrl.player_id_for(QUEUE_ID), ctrl.player_id_for("tgt")) == ("tgt", "src")
    target_data = _queue_of(ctrl, "tgt")
    target_queue = target_data.queue
    # the queue moves with its items, nothing is copied
    assert target_data is moved
    assert [id(item) for item in target_data.items] == [id(item) for item in source_items]
    assert {item.queue_id for item in target_data.items} == {QUEUE_ID}
    assert target_queue.items == 3
    assert target_queue.current_index == 1
    assert target_queue.current_item is source_items[1]
    assert target_queue.resume_pos == 42
    assert target_queue.elapsed_time == 42
    assert target_queue.ended is False
    assert target_queue.shuffle_enabled is True
    assert target_queue.is_dynamic is True
    assert target_queue.smart_shuffle_active is True
    assert [source.uri for source in target_queue.sources] == ["test://playlist/radio"]
    assert [item.uri for item in target_data.source_items] == ["test://playlist/radio"]
    assert [item.uri for item in target_data.enqueued_media_items] == ["test://playlist/radio"]
    assert target_data.credited_albums == {"test://album/1"}
    assert target_data.userid == "user-1"
    assert target_data.fade_ordered_until == source_ids[2]
    assert target_data.play_next_item_ids == {source_ids[2]}
    assert (target_queue.display_name, target_queue.active) == ("Tgt", True)

    source_data = _queue_of(ctrl, "src")
    source_queue = source_data.queue
    assert source_data.items == []
    assert source_queue.items == 0
    assert source_queue.current_index is None
    assert source_queue.current_item is None
    assert source_queue.next_item is None
    assert source_queue.resume_pos == 0
    assert source_queue.sources == []
    assert source_data.source_items == []
    assert source_data.enqueued_media_items == []
    assert source_data.credited_albums == set()
    assert source_data.userid is None
    assert source_data.fade_ordered_until is None
    assert source_queue.is_dynamic is False
    assert source_queue.shuffle_enabled is False
    assert source_data.play_next_item_ids == set()
    assert source_queue.display_name == "Q1"


async def test_transfer_queue_carries_a_used_up_source_whose_song_is_still_to_play() -> None:
    """A source the mix used up stays listed on the target, as a song from it is still to play."""
    ctrl, _ = _content_transfer()
    album = _mix_in_a_used_up_album(ctrl)

    await ctrl.transfer_queue(QUEUE_ID, "tgt", auto_play=False)

    target_data = _queue_of(ctrl, "tgt")
    assert [item.uri for item in target_data.retired_source_items] == [album.uri]
    assert [source.uri for source in target_data.queue.sources] == [
        "test://playlist/radio",
        album.uri,
    ]
    # the song still plays on its own, as the mix picked it
    assert played_from_album(target_data.items[2]) is not None
    assert played_as_part_of_album(target_data.items[2]) is None
    source_data = _queue_of(ctrl, "src")
    assert source_data.retired_source_items == []
    assert source_data.queue.sources == []


async def test_transfer_queue_moves_a_queue_that_played_to_its_end() -> None:
    """A queue that had played to its end arrives finished, on its last item, without a position."""
    ctrl, source_items = _content_transfer()
    ctrl.mark_ended(QUEUE_ID)

    await ctrl.transfer_queue(QUEUE_ID, "tgt", auto_play=False)

    target_queue = _queue_of(ctrl, "tgt").queue
    assert target_queue.ended is True
    assert target_queue.current_index == 2
    assert target_queue.current_item is source_items[2]
    assert target_queue.resume_pos == 0
    assert target_queue.elapsed_time == 0


async def test_transfer_queue_from_an_empty_queue_leaves_the_target_as_it_is() -> None:
    """
    A source without items fails the transfer before the target or its group changes.

    A group that plays the queue of one of its members has an empty queue of its own: a
    transfer from it must not empty the target, nor take the target out of the group.
    """
    ctrl, _ = _content_transfer()
    ctrl._queue_data[QUEUE_ID].items = []
    target_data = ctrl._queue_data["tgt"]
    target_items = list(target_data.items)
    players = cast("MagicMock", ctrl.mass.players)
    players.get_player.return_value.active_group = "group"
    players.cmd_ungroup = AsyncMock()
    players.wait_for_player_update = MagicMock(return_value=_DummyACM())

    with pytest.raises(QueueEmpty):
        await ctrl.transfer_queue(QUEUE_ID, "tgt", auto_play=False)

    assert ctrl.queue_id_for("tgt") == "tgt"
    assert target_data.items == target_items
    assert target_data.queue.current_item is target_items[0]
    assert target_data.queue.resume_pos == 7
    players.cmd_ungroup.assert_not_awaited()


def _playing_move() -> tuple[PlayerQueuesController, MagicMock, MagicMock]:
    """
    Build the content transfer with its source queue playing in a session, and its two players.

    Both players name the source queue as their source, as a leader and a member of its group do.
    """
    ctrl, _ = _content_transfer()
    source_player = MagicMock(player_id="src", active_source=QUEUE_ID, fake_paused=False)
    target_player = MagicMock(player_id="tgt", active_source=QUEUE_ID, fake_paused=False)
    players = cast("MagicMock", ctrl.mass.players)
    players.get_player.side_effect = {"src": source_player, "tgt": target_player}.get
    players.iter_players.return_value = [source_player, target_player]
    moved = ctrl._queue_data[QUEUE_ID]
    moved.queue.state = PlaybackState.PLAYING
    moved.session_id = "session"
    return ctrl, source_player, target_player


async def test_a_queue_that_plays_on_is_signalled_once_both_queues_are_complete() -> None:
    """
    The target player learns that it plays the moved queue first, then both queues are signalled.

    By then the target player holds the moved queue, still playing in its session, and the source
    player the target queue, idle; clearing it is the first queue signal. The source player
    forgets the moved queue last; the target player is not told to forget it.
    """
    ctrl, source_player, target_player = _playing_move()
    signals: list[tuple[Any, ...]] = []

    def _target_plays(queue_id: str) -> None:
        moved, emptied = _queue_of(ctrl, "tgt"), _queue_of(ctrl, "src")
        signals.append(
            (
                "target plays",
                queue_id,
                (moved.queue.queue_id, moved.queue.state, moved.session_id),
                (emptied.queue.queue_id, emptied.queue.state, emptied.queue.active),
            )
        )

    target_player.set_active_mass_source.side_effect = _target_plays
    cast("MagicMock", ctrl.mass).signal_event.side_effect = (
        lambda event, object_id=None, **_kwargs: signals.append((event, object_id))
    )
    source_player.forget_active_mass_source.side_effect = lambda *queue_ids: signals.append(
        ("source forgets", *queue_ids)
    )
    source_player.update_state.side_effect = lambda: signals.append(("source publishes",))

    ctrl.move_playing_queue(QUEUE_ID, "tgt")

    assert signals == [
        (
            "target plays",
            QUEUE_ID,
            (QUEUE_ID, PlaybackState.PLAYING, "session"),
            ("tgt", PlaybackState.IDLE, False),
        ),
        (EventType.QUEUE_ITEMS_UPDATED, "tgt"),
        (EventType.QUEUE_UPDATED, "tgt"),
        (EventType.QUEUE_ITEMS_UPDATED, QUEUE_ID),
        (EventType.QUEUE_UPDATED, QUEUE_ID),
        ("source forgets", QUEUE_ID, "tgt"),
        ("source publishes",),
    ]
    target_player.forget_active_mass_source.assert_not_called()


async def test_moving_a_playing_queue_clears_a_sleep_timer_that_waits_for_its_item() -> None:
    """
    A sleep timer that stops the moved queue at the end of its item ends with the move.

    The queue gets its next item back, and the timer the source player shows is reset.
    """
    ctrl, source_player, _ = _playing_move()
    moved = ctrl._queue_data[QUEUE_ID]
    current_item = moved.queue.current_item
    assert current_item is not None
    moved.sleep_timer_target = SleepTimerTarget(
        SleepTimerMode.END_OF_ITEM, current_item.queue_item_id, 60.0
    )
    moved.queue.next_item = None

    ctrl.move_playing_queue(QUEUE_ID, "tgt")

    # read through the controller: the move changed what the test set on the queue
    after = ctrl._queue_data[QUEUE_ID]
    assert after.sleep_timer_target is None
    assert after.queue.next_item is moved.items[2]
    cast("MagicMock", ctrl.mass).cancel_timer.assert_any_call(f"sleep_timer_stop_{QUEUE_ID}")
    cast("MagicMock", ctrl.mass.players).reset_sleep_timer.assert_called_once_with(source_player)


def test_a_queue_changing_hands_follows_no_report_of_a_player() -> None:
    """A report of the player of a queue that changes hands leaves the queue as it is."""
    ctrl = _flow_controller()
    queue = ctrl._queue_data[FLOW_QUEUE_ID].queue
    queue.state = PlaybackState.PLAYING
    cast("MagicMock", ctrl.mass.players).get_player.return_value = None

    with ctrl.changing_hands(FLOW_QUEUE_ID):
        ctrl.on_player_update(_flow_player(PlaybackState.IDLE, 0), {})

        assert (queue.state, queue.active, queue.current_index, queue.elapsed_time) == (
            PlaybackState.PLAYING,
            True,
            1,
            10,
        )


def test_a_queue_changing_hands_follows_no_position_correction_of_a_player() -> None:
    """A position correction of the player of a queue that changes hands leaves the queue alone."""
    ctrl = _flow_controller()
    queue = ctrl._queue_data[FLOW_QUEUE_ID].queue
    queue.state = PlaybackState.PLAYING
    cast("MagicMock", ctrl.mass.players).get_player.return_value = None

    with ctrl.changing_hands(FLOW_QUEUE_ID):
        ctrl.on_player_elapsed_time_corrected(_flow_player(PlaybackState.PLAYING, 150))

        assert (queue.current_index, queue.elapsed_time) == (1, 10)


@pytest.mark.parametrize("ends", ["normally", "with an error"])
def test_a_queue_that_changed_hands_follows_the_player_it_belongs_to_then(ends: str) -> None:
    """
    Once the hand-over ends, the queue follows the report of the player it belongs to by then.

    :param ends: How the block of the hand-over ends.
    """
    ctrl = _flow_controller()
    queue = ctrl._queue_data[FLOW_QUEUE_ID].queue
    queue.state = PlaybackState.PLAYING
    new_player = _flow_player(PlaybackState.PLAYING, 150)
    new_player.player_id = "player-2"
    cast("MagicMock", ctrl.mass.players).get_player.side_effect = {"player-2": new_player}.get

    with (
        pytest.raises(RuntimeError) if ends == "with an error" else contextlib.nullcontext(),
        ctrl.changing_hands(FLOW_QUEUE_ID),
    ):
        ctrl._bind_queue_id("player-2", FLOW_QUEUE_ID)
        if ends == "with an error":
            raise RuntimeError

    assert queue.current_index == 0
    assert queue.elapsed_time == pytest.approx(150)
