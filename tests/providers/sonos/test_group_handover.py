"""Tests for a Sonos speaker that leaves the sync group it leads while the group plays on."""

import asyncio
import copy
import json
import logging
import secrets
import time
from collections.abc import AsyncGenerator, Callable, Coroutine, Iterator
from contextlib import contextmanager
from functools import partial
from types import MethodType
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock

import pytest
from aiosonos.client import SonosLocalApiClient
from aiosonos.const import EventType as SonosEventType
from aiosonos.exceptions import CommandTimeout, ConnectionClosed
from aiosonos.group import SonosGroup as AiosonosGroup
from aiosonos.player import SonosPlayer as AiosonosPlayer
from music_assistant_models.config_entries import PlayerConfig
from music_assistant_models.enums import (
    EventType,
    MediaType,
    PlaybackState,
    PlayerType,
    ProtocolRole,
)
from music_assistant_models.player import DeviceInfo, PlayerMedia
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem

from music_assistant.constants import ATTR_GROUP_MEMBERS, OUTPUT_PROTOCOL_NATIVE
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.players import PlayerController
from music_assistant.controllers.players.state_updates import (
    PLAYER_UPDATE_DEBOUNCE,
    QUEUE_UPDATE_DEBOUNCE,
)
from music_assistant.mass import MusicAssistant
from music_assistant.models.player import Player
from music_assistant.providers.sonos import player as player_module
from music_assistant.providers.sonos.cloud_queue import SonosCloudQueue
from music_assistant.providers.sonos.player import SonosPlayer
from music_assistant.providers.sonos.provider import SonosPlayerProvider
from music_assistant.providers.sync_group.player import SyncGroupPlayer
from tests.common import (
    UnlinkedQueueIds,
    bare_player_controller,
    bare_queue_controller,
    record_lock_waits,
    use_player_registry,
)
from tests.providers.sonos.test_cloud_queue import (
    QUEUE_ID,
    _FakeQueues,
    _loads_into_a_session,
    _make_cloud_queue,
    _make_media_queue_item,
    _make_player,
    _set_playback_quality,
)
from tests.providers.sonos.test_player import _connected_player
from tests.providers.sync_group.test_sync_group import _make_mock_mass, _make_sync_group

HOUSEHOLD = "Sonos_household"
# Kitchen leads; Bathroom joined it first and Study last, which Sonos lists the other way round
KITCHEN = "RINCON_F0F6C100000101400"
STUDY = "RINCON_38420B00000201400"
BATHROOM = "RINCON_48A6B800000301400"
KITCHEN_GROUP = f"{KITCHEN}:400"
BATHROOM_GROUP = f"{BATHROOM}:401"
KITCHEN_ALONE = f"{KITCHEN}:402"
STUDY_GROUP = f"{STUDY}:403"
BATHROOM_ALONE = f"{BATHROOM}:404"
STUDY_ALONE = f"{STUDY}:405"
# the queue of the player of Kitchen itself, which is what a group made by hand plays
KITCHEN_QUEUE = f"pl_{KITCHEN}"
# the own queues of the players of the speakers, for ids of their own
KITCHEN_OWN = "plkitchen0001"
BATHROOM_OWN = "plbathroom001"
STUDY_OWN = "plstudy000001"
GENERATION = 7

PLAYING = {
    "_objectType": "playbackStatus",
    "playbackState": "PLAYBACK_STATE_PLAYING",
    "positionMillis": 25000,
    "availablePlaybackActions": {"canPause": True, "canStop": True},
    "playModes": {},
}
IDLE = {**PLAYING, "playbackState": "PLAYBACK_STATE_IDLE", "positionMillis": 0}
NOTHING_LOADED = {"_objectType": "metadataStatus"}
# what a speaker is sent to stop what it plays without a session of its own
STOP = ["playback_session.create_session", "playback_session.leave_session"]


def _metadata(queue_id: str, item_id: str, generation: int = GENERATION) -> dict[str, Any]:
    """Build the metadata a speaker reports while it plays an item of a cloud queue of ours."""
    return {
        "_objectType": "metadataStatus",
        "container": {
            "name": "Music Assistant",
            "type": "trackList",
            "id": {"serviceId": "mass", "objectId": f"mass:{queue_id}"},
            "service": {"name": "Music Assistant", "id": "mass"},
        },
        "currentItem": {
            "id": f"{item_id}@{generation}",
            "track": {"name": item_id, "durationMillis": 180000},
        },
    }


def _groups(*groups: tuple[str, str, list[str]]) -> dict[str, Any]:
    """Build a groups event (or getGroups reply) as the speakers send it."""
    return {
        "_objectType": "groups",
        "groups": [
            {
                "_objectType": "group",
                "id": group_id,
                "coordinatorId": coordinator,
                "playerIds": members,
                "name": coordinator,
            }
            for group_id, coordinator, members in groups
        ],
        "players": [
            {"_objectType": "player", "id": player_id, "name": player_id}
            for player_id in (KITCHEN, STUDY, BATHROOM)
        ],
    }


SYNCED = _groups((KITCHEN_GROUP, KITCHEN, [KITCHEN, STUDY, BATHROOM]))
# Sonos hands the group to the member that joined first, not to the first one it lists
MOVED = _groups((BATHROOM_GROUP, BATHROOM, [BATHROOM, STUDY]), (KITCHEN_ALONE, KITCHEN, [KITCHEN]))
MOVED_AGAIN = _groups(
    (STUDY_GROUP, STUDY, [STUDY]),
    (BATHROOM_ALONE, BATHROOM, [BATHROOM]),
    (KITCHEN_ALONE, KITCHEN, [KITCHEN]),
)
# the group a leader that leaves had, the household after it left and the member that takes over
MOVES = {
    KITCHEN: (KITCHEN_GROUP, MOVED, BATHROOM),
    BATHROOM: (BATHROOM_GROUP, MOVED_AGAIN, STUDY),
}
# Kitchen joins the group Bathroom leads, and Bathroom leaves it again
KITCHEN_AGAIN = f"{KITCHEN}:406"
REJOINED = _groups((BATHROOM_GROUP, BATHROOM, [BATHROOM, STUDY, KITCHEN]))
MOVED_BACK = _groups(
    (KITCHEN_AGAIN, KITCHEN, [KITCHEN, STUDY]), (BATHROOM_ALONE, BATHROOM, [BATHROOM])
)


def _own_item(item_id: str, queue_id: str = KITCHEN_QUEUE) -> QueueItem:
    """Build a track of the queue of a player itself, by default the one of Kitchen."""
    item = QueueItem(queue_id=queue_id, queue_item_id=item_id, name=item_id, duration=180)
    item.media_item = MagicMock(media_type=MediaType.TRACK, uri=f"library://track/{item_id}")
    return item


def _use_player_locks(players: MagicMock, player_locks: PlayerController) -> None:
    """
    Let a stand-in for the players controller hand out the real playback locks of another one.

    :param players: The stand-in, which records each call for a lock.
    :param player_locks: The players controller whose locks it hands out.
    """
    for name in ("get_player_lock", "get_group_and_player_lock", "get_playback_locks"):
        setattr(players, name, MagicMock(side_effect=getattr(player_locks, name)))


class _Queues(UnlinkedQueueIds):
    """The queues the speakers read, by queue id."""

    def __init__(self, queues: dict[str, _FakeQueues]) -> None:
        self._queues = queues
        self.transfer_queue = AsyncMock()
        self.move_playing_queue = MagicMock(side_effect=self._swap_players)
        # the queues that change hands, while they do
        self.changing: set[str] = set()
        # the queues a pause or stop command halted
        self.halted: set[str] = set()
        # the playback session of each queue that plays in one
        self.sessions: dict[str, str] = {}
        # the links a move swaps; no queue has an id of its own before that
        self._queue_id_by_player: dict[str, str] = {}
        self._player_by_queue_id: dict[str, str] = {}

    @contextmanager
    def changing_hands(self, *queue_ids: str) -> Iterator[None]:
        """Hold queues while their players hand them over."""
        self.changing.update(queue_ids)
        try:
            yield
        finally:
            self.changing.difference_update(queue_ids)

    def get(self, queue_id: str) -> MagicMock | None:
        """Return the queue with the given id."""
        return self._queues[queue_id].queue if queue_id in self._queues else None

    def get_items(self, queue_id: str) -> list[QueueItem]:
        """Return the items the queue with the given id holds, for a test to change."""
        return self._queues[queue_id].items

    def index_by_id(self, queue_id: str, item_id: str) -> int | None:
        """Return the index of the item with the given id."""
        return self._queues[queue_id].index_by_id(queue_id, item_id)

    def get_item(self, queue_id: str, index_or_id: int | str) -> QueueItem | None:
        """Return the item at the given index, or with the given id."""
        return self._queues[queue_id].get_item(queue_id, index_or_id)

    def get_next_item(self, queue_id: str, index_or_id: int | str) -> QueueItem | None:
        """Return the item that plays after the given index or item id."""
        return self._queues[queue_id].get_next_item(queue_id, index_or_id)

    def queue_data(self, queue_id: str) -> MagicMock:
        """Return the record of the queue with the given id, also of one without items here."""
        queues = self._queues.get(queue_id)
        queue_data = queues.queue_data(queue_id) if queues is not None else MagicMock()
        # no step within the queue is about to start an item
        queue_data.transitioning = False
        queue_data.halted_by_command = queue_id in self.halted
        queue_data.session_id = self.sessions.get(queue_id)
        queue_data.items = queues.items if queues is not None else []
        return queue_data

    async def player_media_from_queue_item(self, queue_item: QueueItem) -> PlayerMedia:
        """Return the media for the given queue item."""
        return PlayerMedia(
            uri=queue_item.uri,
            media_type=MediaType.TRACK,
            title=queue_item.name,
            queue_item_id=queue_item.queue_item_id,
            source_id=queue_item.queue_id,
        )

    def _swap_players(self, source_queue_id: str, target_queue_id: str) -> None:
        """Give the player of each queue the other queue, as a move does."""
        source_player_id = self._player_by_queue_id.get(source_queue_id, source_queue_id)
        target_player_id = self._player_by_queue_id.get(target_queue_id, target_queue_id)
        for player_id, queue_id in (
            (source_player_id, target_queue_id),
            (target_player_id, source_queue_id),
        ):
            self._queue_id_by_player[player_id] = queue_id
            self._player_by_queue_id[queue_id] = player_id


class _Household:
    """Three Sonos speakers around real aiosonos clients: Kitchen leads a sync group's queue."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, playback_quality: str = "lossless_uncompressed"
    ) -> None:
        """
        Create the household, with the group playing the first track of the group's queue.

        :param monkeypatch: The fixture that restores what the household patches.
        :param playback_quality: The playback quality the speakers get their streams in.
        """
        own_queue = _FakeQueues([_own_item(f"own{i}") for i in range(2)])
        # the speakers stop it when Kitchen leaves its group
        own_queue.queue.state = PlaybackState.IDLE
        self.queues = _Queues(
            {
                QUEUE_ID: _FakeQueues(
                    [_make_media_queue_item(f"track{i}", MediaType.TRACK) for i in range(3)]
                ),
                KITCHEN_QUEUE: own_queue,
            }
        )
        self.mass = MagicMock()
        self.mass.create_task.side_effect = self._create_task
        self.mass.players.get_playback_quirks_override.return_value = None
        # the sync group whose queue plays, which follows any speaker its session moves to
        self.sync_group = MagicMock()
        self.sync_group.on_session_moved = AsyncMock(return_value=True)
        group_player = MagicMock(
            player_id=QUEUE_ID, own_protocol=self.sync_group, type=PlayerType.GROUP
        )
        self.mass.players.get_player.side_effect = {QUEUE_ID: group_player}.get
        # the playback locks of the players, as the players controller holds them
        self.player_locks = bare_player_controller()
        _use_player_locks(self.mass.players, self.player_locks)
        # what Music Assistant started in the background
        self.tasks: list[asyncio.Task[None]] = []
        # what every speaker answers getGroups with, and answered before the last move
        self.grouping = self.grouping_before = SYNCED
        # what a leader that leaves makes of the household, by leader
        self.moves = dict(MOVES)
        # how often a speaker still answers with the grouping before the last move
        self.asked_too_early: dict[str, int] = {}
        # the speakers that answer nothing
        self.silent: set[str] = set()
        # set to let a leader that leaves answer for it late, or not at all
        self.leave_answer: asyncio.Event | None = None
        # whether a leader that leaves tells its own connection which member leads its group
        self.tells_of_move = True
        # the playback state and the queue item each speaker reported, in order
        self.reports: dict[str, list[tuple[PlaybackState | None, str | None]]] = {}
        self.apis = {player_id: self._api(player_id) for player_id in (KITCHEN, STUDY, BATHROOM)}
        self.speakers = {
            player_id: self._speaker(player_id, playback_quality) for player_id in self.apis
        }
        self.kitchen._loaded_session_id = "session"
        self.kitchen.cloud_queue_version = 12.5
        self.kitchen.cloud_queue_item_generation = GENERATION
        group = self.kitchen.group_controller
        group._playback_status_data = cast("Any", dict(PLAYING))
        group._unsubscribe_callbacks = [MagicMock()]
        speakers = list(self.speakers.values())
        monkeypatch.setattr(SonosPlayerProvider, "protocols", property(lambda _self: speakers))
        monkeypatch.setattr(SonosPlayer, "flow_mode", property(lambda _self: False))
        self.cloud_queue: SonosCloudQueue = _make_cloud_queue()
        # the path Kitchen was handed its cloud queue under, which its group reads
        self.queue_path = ""
        self.play(QUEUE_ID, "track0", group_queue=True)
        for reports in self.reports.values():
            reports.clear()

    @property
    def kitchen(self) -> SonosPlayer:
        """The speaker that leads the group."""
        return self.speakers[KITCHEN]

    @property
    def study(self) -> SonosPlayer:
        """The member Sonos lists first."""
        return self.speakers[STUDY]

    @property
    def bathroom(self) -> SonosPlayer:
        """The member that takes the group over."""
        return self.speakers[BATHROOM]

    def play(self, queue_id: str, item_id: str, *, group_queue: bool) -> None:
        """
        Let the group of Kitchen play an item of a cloud queue that Kitchen loaded.

        :param queue_id: The queue.
        :param item_id: The item of it that plays.
        :param group_queue: Whether the queue is that of a sync group Kitchen leads.
        """
        self.kitchen.cloud_queue_id = queue_id
        self.kitchen._renders_group_queue = group_queue
        if self.kitchen.cloud_queue_path_tag is None:
            self.kitchen.cloud_queue_path_tag = secrets.token_hex(4)
        self.queue_path = f"{queue_id}/{self.kitchen.cloud_queue_path_tag}"
        group = self.kitchen.group_controller
        group._playback_metadata_data = cast("Any", _metadata(queue_id, item_id))
        for speaker in self.speakers.values():
            speaker.on_player_event(None)

    def commands(self, player_id: str) -> list[str]:
        """Return the commands a speaker was sent that play, stop or (re)group something."""
        reads = ("groups.get_groups", "get_volume", "get_playback_status", "get_metadata_status")
        return [
            name
            for name, _args, _kwargs in self.apis[player_id].mock_calls
            if name and "(" not in name and not name.endswith(("subscribe", *reads))
        ]

    async def window(self, path: str, item_id: str | None = None) -> dict[str, Any]:
        """Return the window the cloud queue answers a speaker with under the given path."""
        request = MagicMock()
        request.path = f"/sonos_queue/{path}/v2.3/itemWindow"
        request.query = {"itemId": item_id} if item_id else {}
        response = await self.cloud_queue.handle_request(request)
        assert response.status == 200
        return cast("dict[str, Any]", json.loads(response.text or "{}"))

    async def report_position(self, path: str, item_id: str, seconds: int) -> None:
        """Let a speaker report its position in an item under the given path."""
        request = MagicMock()
        request.path = f"/sonos_queue/{path}/v2.3/timePlayed"
        request.json = AsyncMock(
            return_value={
                "items": [{"type": "update", "id": item_id, "positionMillis": seconds * 1000}]
            }
        )
        assert (await self.cloud_queue.handle_request(request)).status == 204

    def serving(self, path: str) -> SonosPlayer | None:
        """Return the speaker the cloud queue answers the given path for."""
        path_id, _, tag = path.partition("/")
        return self.cloud_queue._speaker_for(path_id, tag or None)

    async def leave(self, leader: str = KITCHEN) -> None:
        """
        Let a leader leave its group by itself, as one that is taken out in the Sonos app.

        :param leader: The speaker that leads the group.
        """
        await self._change_group(leader, self.moves[leader][0], [], [leader])
        # it tells of the move well before it reports its new grouping
        await asyncio.sleep(0)

    async def settle(self) -> None:
        """Deliver the groups event each speaker sends by itself, and let everything finish."""
        self.report_groups()
        for _ in range(50):
            await asyncio.sleep(0)
        await asyncio.gather(*self.tasks)

    def report_groups(self) -> None:
        """Deliver the groups event each speaker sends by itself."""
        for speaker in self.speakers.values():
            # each speaker sends an event of its own: a client keeps what it is handed
            speaker.client._handle_groups_event(cast("Any", copy.deepcopy(self.grouping)))

    async def close(self) -> None:
        """End what still runs in the background."""
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def _create_task(
        self,
        target: Coroutine[Any, Any, None] | Callable[..., Coroutine[Any, Any, None]],
        *args: object,
        **_kwargs: object,
    ) -> asyncio.Task[None]:
        task = asyncio.ensure_future(target if asyncio.iscoroutine(target) else target(*args))
        self.tasks.append(task)
        return task

    async def _groups_of(self, player_id: str) -> dict[str, Any]:
        """Answer getGroups for a speaker."""
        if player_id in self.silent:
            await asyncio.Event().wait()
        if self.asked_too_early.get(player_id, 0) > 0:
            self.asked_too_early[player_id] -= 1
            return copy.deepcopy(self.grouping_before)
        return copy.deepcopy(self.grouping)

    async def _change_group(
        self, player_id: str, group_id: str, *_args: object, **kwargs: Any
    ) -> dict[str, Any]:
        """Answer a group command of a speaker: a leader that takes itself out moves its group."""
        leader = self.speakers[player_id]
        if kwargs.get("player_ids_to_remove", [*_args, None, None][1]) != [player_id]:
            return {"_objectType": "groupInfo"}
        old_group_id, grouping, new_coordinator = self.moves[player_id]
        assert group_id == old_group_id
        self.grouping_before, self.grouping = self.grouping, grouping
        # the others play on, led by one of them, and the leader that left plays nothing
        for speaker_id, status, metadata in (
            (new_coordinator, PLAYING, leader.group_controller.playback_metadata),
            (player_id, IDLE, NOTHING_LOADED),
        ):
            api = self.apis[speaker_id]
            api.playback.get_playback_status.return_value = dict(status)
            api.playback_metadata.get_metadata_status.return_value = dict(metadata)
        if self.tells_of_move:
            # the former coordinator hears of the move at once
            leader.client._handle_group_coordinator_changed(
                old_group_id,
                cast(
                    "Any",
                    {
                        "_objectType": "groupCoordinatorChanged",
                        "groupStatus": "GROUP_STATUS_MOVED",
                        "playerId": new_coordinator,
                    },
                ),
            )
        if self.leave_answer is not None:
            await self.leave_answer.wait()
        return {"_objectType": "groupInfo"}

    def _api(self, player_id: str) -> AsyncMock:
        """Create the api of a speaker, which is idle in every group it is asked about."""
        api = AsyncMock()

        async def _get_groups(*_args: object, **_kwargs: object) -> dict[str, Any]:
            return await self._groups_of(player_id)

        async def _modify_group_members(*args: object, **kwargs: Any) -> dict[str, Any]:
            return await self._change_group(player_id, cast("str", args[0]), *args[1:], **kwargs)

        api.groups.get_groups.side_effect = _get_groups
        api.groups.modify_group_members.side_effect = _modify_group_members
        api.playback.get_playback_status.return_value = dict(IDLE)
        api.playback_metadata.get_metadata_status.return_value = dict(NOTHING_LOADED)
        api.group_volume.get_volume.return_value = {"volume": 20, "muted": False, "fixed": False}
        return api

    def _speaker(self, player_id: str, playback_quality: str) -> SonosPlayer:
        """Create a connected speaker that reports its state, around a real aiosonos client."""
        speaker, _ = _make_player([])
        _set_playback_quality(speaker, playback_quality)
        streams = cast("MagicMock", speaker.mass).streams
        streams.resolve_stream_url = AsyncMock(
            side_effect=lambda url_id, _media, queue_index=None: f"{url_id}/{queue_index}"
        )
        self.mass.streams = streams
        self.mass.player_queues = streams.mass.player_queues = self.queues
        speaker.mass = self.mass
        speaker._protocol_id = player_id
        speaker._attr_name = player_id
        speaker._player = MagicMock(
            spec=Player,
            player_id=f"pl_{player_id}",
            stop_called=False,
            active_output_protocol=None,
            own_protocol=speaker,
        )
        speaker._provider = MagicMock(
            instance_id="sonos", get_protocol=lambda protocol_id: self.speakers.get(protocol_id)
        )
        speaker.cloud_queue_id = None
        speaker._loaded_session_id = None
        speaker._hand_over_tasks = set()
        speaker._airplay_rejoin_members = set()
        speaker._own_airplay_session = False
        speaker._reported_bonded_ids = set()
        speaker._sleeps = False
        speaker._attr_group_members = []
        speaker._attr_can_group_with = set()
        speaker._attr_source_list = []
        speaker._attr_active_source = None
        speaker._attr_current_media = None
        speaker._attr_playback_state = PlaybackState.IDLE
        speaker.discovery_info = cast(
            "Any", {"device": {"modelDisplayName": "Era 100", "capabilities": ["PLAYBACK"]}}
        )
        speaker.client = client = self._client(player_id)
        reports = self.reports.setdefault(player_id, [])

        def _report(*_args: object, **_kwargs: object) -> None:
            media = speaker.current_media
            reports.append((speaker.playback_state, media.queue_item_id if media else None))

        speaker.update_state = MagicMock(side_effect=_report)  # type: ignore[method-assign, misc]
        # what on_attach subscribes to
        client.subscribe(
            speaker.on_player_event,
            (
                SonosEventType.GROUP_ADDED,
                SonosEventType.GROUP_UPDATED,
                SonosEventType.PLAYER_UPDATED,
            ),
        )
        client.subscribe(
            speaker._on_group_coordinator_changed, SonosEventType.GROUP_COORDINATOR_CHANGED
        )
        return speaker

    def _client(self, player_id: str) -> SonosLocalApiClient:
        """Create an aiosonos client of one speaker, set up from the synced household."""
        client = SonosLocalApiClient("192.168.1.10", MagicMock())
        client._loop = cast("Any", asyncio.get_running_loop())
        client._player_id = player_id
        client._household_id = HOUSEHOLD
        client.api = self.apis[player_id]
        for group_data in SYNCED["groups"]:
            client._groups[group_data["id"]] = AiosonosGroup(client, cast("Any", dict(group_data)))
        player_data = next(x for x in SYNCED["players"] if x["id"] == player_id)
        client._player = AiosonosPlayer(client, cast("Any", dict(player_data)))
        return client


@pytest.fixture
async def make_home(
    monkeypatch: pytest.MonkeyPatch,
    virtual_clock: None,  # noqa: ARG001
) -> AsyncGenerator[Callable[..., _Household]]:
    """
    Return a factory of households, whose background work ends with the test.

    A test with a household runs on the virtual clock: time passes only while it waits.
    """
    homes: list[_Household] = []

    def _make(playback_quality: str = "lossless_uncompressed") -> _Household:
        homes.append(_Household(monkeypatch, playback_quality))
        return homes[-1]

    yield _make
    for home in homes:
        await home.close()


@pytest.fixture
async def home(make_home: Callable[..., _Household]) -> _Household:
    """Return a household whose sync group plays a track that is served as a file."""
    return make_home()


def _holds_no_lock(home: _Household) -> bool:
    """Return whether no command holds the playback lock of any player."""
    return not any(lock.locked() for lock in home.player_locks._player_command_locks.values())


def _both_players_locked(home: _Household) -> bool:
    """Return whether a command holds the playback locks of Kitchen's and Bathroom's player."""
    return all(
        home.player_locks.is_player_locked(f"pl_{speaker}") for speaker in (KITCHEN, BATHROOM)
    )


def _kept(speaker: SonosPlayer) -> dict[str, object]:
    """Return what a speaker keeps for the cloud queue it has loaded."""
    return {
        "cloud_queue_id": speaker.cloud_queue_id,
        "path_tag": speaker.cloud_queue_path_tag,
        "renders_group_queue": speaker._renders_group_queue,
        "loaded_session_id": speaker._loaded_session_id,
        "version": speaker.cloud_queue_version,
        "generation": speaker.cloud_queue_item_generation,
        "window_item_ids": speaker._window_item_ids,
        "window_open_end": speaker._window_open_end,
        "served_bindings": speaker._served_bindings,
    }


CLEAN: dict[str, object] = {
    "cloud_queue_id": None,
    "path_tag": None,
    "renders_group_queue": False,
    "loaded_session_id": None,
    "version": 12.5,
    "generation": GENERATION + 1,
    "window_item_ids": {},
    "window_open_end": None,
    "served_bindings": {},
}


def _play_at_another_speed(home: _Household, queue_id: str = QUEUE_ID) -> None:
    """Let the first track of a queue play at another speed, which only a stream without a length does."""
    queue_item = home.queues.get_item(queue_id, 0)
    assert queue_item is not None
    queue_item.extra_attributes["playback_speed"] = 1.5


async def _step_out(home: _Household, leader: str = KITCHEN) -> None:
    """Let the sync group take its leader out, as its change of leader does."""
    await home.speakers[leader].set_members(player_ids_to_remove=[leader])


async def _until(condition: Callable[[], bool]) -> None:
    """Let the event loop run until a condition holds."""
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.mark.parametrize(
    ("state", "hands_over"),
    [
        ("plays a file of the group's queue", True),
        ("paused in it", True),
        ("gets its tracks as flac", True),
        ("gets its track as a stream", False),
        ("plays a radio stream of the group's queue", False),
        ("plays its own queue", False),
        ("plays the queue as one stream", False),
        ("follows another speaker", False),
        ("disconnected", False),
        ("plays nothing", False),
    ],
)
async def test_a_leader_hands_its_session_over_only_while_it_plays_an_item_in_parts(
    make_home: Callable[..., _Household], state: str, hands_over: bool
) -> None:
    """Test the session only survives a leader that plays a file or HLS out of a group's queue."""
    home = make_home(
        "lossless_compressed"
        if state in ("gets its tracks as flac", "gets its track as a stream")
        else "lossless_uncompressed"
    )
    kitchen, group = home.kitchen, home.kitchen.group_controller
    if state == "gets its track as a stream":
        _play_at_another_speed(home)
    elif state == "paused in it":
        group._playback_status_data = cast(
            "Any", {**PLAYING, "playbackState": "PLAYBACK_STATE_PAUSED"}
        )
    elif state == "plays a radio stream of the group's queue":
        home.queues.get_item(QUEUE_ID, 0).media_item.media_type = MediaType.RADIO  # type: ignore[union-attr]
    elif state == "plays its own queue":
        # what a group made by hand plays
        home.play(KITCHEN_QUEUE, "own0", group_queue=False)
    elif state == "plays the queue as one stream":
        kitchen.cloud_queue_id = None
        kitchen._renders_group_queue = False
        kitchen._flow_queue_id = QUEUE_ID
    elif state == "follows another speaker":
        kitchen.client._handle_groups_event(
            cast("Any", _groups((BATHROOM_GROUP, BATHROOM, [BATHROOM, KITCHEN, STUDY])))
        )
        # the group it follows plays the same track
        kitchen.group_controller._playback_metadata_data = group.playback_metadata
    elif state == "disconnected":
        kitchen.connected = False
    elif state == "plays nothing":
        group._playback_metadata_data = cast("Any", dict(NOTHING_LOADED))

    assert kitchen.can_hand_over_session is hands_over


@pytest.mark.parametrize(
    ("state", "hands_over"),
    [
        ("plays its own queue", True),
        ("paused in it", False),
        ("has a member that plays in flow mode", False),
        ("gets its track as a stream", False),
        ("plays the group's queue", False),
        ("follows another speaker", False),
        ("disconnected", False),
    ],
)
async def test_a_leader_hands_its_own_queue_over_only_while_any_member_can_play_it_on(
    make_home: Callable[..., _Household],
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    hands_over: bool,
) -> None:
    """Test the own queue survives a leader whose group plays it in parts, with no member in flow mode."""
    home = make_home(
        "lossless_compressed" if state == "gets its track as a stream" else "lossless_uncompressed"
    )
    kitchen, group = home.kitchen, home.kitchen.group_controller
    if state != "plays the group's queue":
        _play(home, "own queue")
    if state == "paused in it":
        group._playback_status_data = cast(
            "Any", {**PLAYING, "playbackState": "PLAYBACK_STATE_PAUSED"}
        )
    elif state == "has a member that plays in flow mode":
        # not the member Sonos picks: any member can end up leading the group
        monkeypatch.setattr(SonosPlayer, "flow_mode", property(lambda s: s is home.study))
    elif state == "gets its track as a stream":
        _play_at_another_speed(home, KITCHEN_QUEUE)
    elif state == "follows another speaker":
        kitchen.client._handle_groups_event(
            cast("Any", _groups((BATHROOM_GROUP, BATHROOM, [BATHROOM, KITCHEN, STUDY])))
        )
        # the group it follows plays the same track
        kitchen.group_controller._playback_metadata_data = group.playback_metadata
        kitchen.group_controller._playback_status_data = group._playback_status_data
    elif state == "disconnected":
        kitchen.connected = False

    assert kitchen.hands_over_own_queue is hands_over
    assert kitchen.can_hand_over_session is (state == "plays the group's queue")


async def test_a_leader_that_steps_out_hands_its_cloud_queue_to_the_new_coordinator(
    home: _Household,
) -> None:
    """Test what is kept for the group's cloud queue moves, and the old leader is left clean."""
    await home.window(home.queue_path, f"track0@{GENERATION}")
    home.kitchen.on_queue_position_served(0, "track0")
    kept = _kept(home.kitchen)

    await _step_out(home)

    assert _kept(home.bathroom) == kept
    assert kept["window_item_ids"]
    assert kept["served_bindings"]
    assert _kept(home.kitchen) == CLEAN
    assert home.study.cloud_queue_id is None


async def test_the_new_coordinator_answers_for_the_item_after_the_window_the_group_read(
    home: _Household,
) -> None:
    """Test the speaker that takes the group over knows where the window it holds goes on."""
    items = home.queues._queues[QUEUE_ID].items
    items.extend(_make_media_queue_item(f"track{i}", MediaType.TRACK) for i in range(3, 13))
    await home.window(home.queue_path, f"track0@{GENERATION}")

    await _step_out(home)

    assert home.bathroom.has_received_next_item(items[11])
    assert not home.bathroom.has_received_next_item(items[12])
    assert _kept(home.kitchen) == CLEAN


async def test_the_new_coordinator_forgets_a_flow_stream_it_played_itself(
    home: _Household,
) -> None:
    """Test a speaker that takes a group over answers with the group's queue, not its own stream."""
    home.bathroom._flow_media = PlayerMedia(uri="http://ma/flow/own.wav", queue_item_id="flow")

    await _step_out(home)

    assert home.bathroom.plays_flow_item is False
    window = await home.bathroom.build_cloud_queue_window(f"track0@{GENERATION}")
    assert window.items[0].queue_item_id == "track0"


async def test_the_speakers_report_what_they_play_once_the_leader_stepped_out(
    home: _Household,
) -> None:
    """Test the new coordinator reports the track of the group's queue, the old leader nothing."""
    await _step_out(home)
    await home.settle()

    assert home.bathroom.playback_state == PlaybackState.PLAYING
    assert home.bathroom.active_source is None
    assert home.bathroom.current_media is not None
    assert home.bathroom.current_media.queue_item_id == "track0"
    assert home.bathroom.elapsed_time == pytest.approx(25, abs=1)
    assert home.bathroom.group_members == [BATHROOM, STUDY]
    assert home.study.synced_to == BATHROOM
    assert home.kitchen.playback_state == PlaybackState.IDLE
    assert home.kitchen.active_source is None
    assert home.kitchen.current_media is None
    assert home.kitchen.group_members == []


async def test_the_new_coordinator_never_reports_idle_while_it_takes_the_group_over(
    home: _Household,
) -> None:
    """Test the speakers report what plays all the way: the group reads what its leader does."""
    home.kitchen.update_elapsed_time(20)
    home.reports[KITCHEN].clear()

    await _step_out(home)
    await home.settle()

    # as its former leader did, until its own connection has read the group it leads
    assert home.reports[BATHROOM]
    assert set(home.reports[BATHROOM]) == {(PlaybackState.PLAYING, "track0")}
    # the members follow the old leader until then: it reports nothing before it has left
    assert set(home.reports[KITCHEN]) == {(PlaybackState.IDLE, None)}


async def test_the_new_coordinator_starts_at_the_position_of_its_former_leader(
    home: _Household,
) -> None:
    """Test the position does not jump while the new coordinator has not read its group yet."""
    home.kitchen.update_elapsed_time(20)
    reported_at = home.kitchen.elapsed_time_last_updated
    # its own connection does not get to read the group it leads
    home.apis[BATHROOM].playback.get_playback_status.side_effect = asyncio.CancelledError

    await _step_out(home)

    assert home.bathroom.playback_state == PlaybackState.PLAYING
    assert home.bathroom.elapsed_time == 20
    assert home.bathroom.elapsed_time_last_updated == reported_at
    assert home.bathroom.current_media is not None
    assert home.bathroom.current_media.queue_item_id == "track0"


async def test_the_group_path_answers_the_same_from_the_new_coordinator(home: _Household) -> None:
    """Test the speakers read the same window from the speaker that leads them now."""
    item_id = f"track0@{GENERATION}"
    before = await home.window(home.queue_path, item_id)
    home.kitchen.on_queue_position_served(0, "track0")
    assert home.serving(home.queue_path) is home.kitchen

    await _step_out(home)

    assert home.serving(home.queue_path) is home.bathroom
    assert await home.window(home.queue_path, item_id) == before
    assert [item["id"] for item in before["items"]] == [f"track{i}@{GENERATION}" for i in range(3)]
    assert [item["track"]["mediaUrl"] for item in before["items"]] == [
        f"{QUEUE_ID}/{i}" for i in range(3)
    ]
    assert before["queueVersion"] == "12.5"


@pytest.mark.parametrize("moved_in", ["Music Assistant", "the Sonos app"])
async def test_the_group_reads_on_under_the_url_its_leader_was_loaded_with(
    home: _Household, moved_in: str
) -> None:
    """Test the cloud queue url sent to the leader is answered by the member that took over."""
    home.mass.players.get_player(QUEUE_ID).resolve_output_protocol.return_value = home.sync_group
    home.sync_group.resolve_output_protocol.return_value = home.kitchen
    group = cast("MagicMock", home.kitchen.group_controller)
    _loads_into_a_session(group)
    await home.kitchen.play_media(
        PlayerMedia(
            uri="library://track/0",
            media_type=MediaType.TRACK,
            source_id=QUEUE_ID,
            queue_item_id="track0",
            queue_session_id="session",
        )
    )
    sent = _path_sent(group)
    item_id = f"track0@{GENERATION + 1}"
    _report(home.kitchen, named=item_id, position_in=item_id, seconds=5)
    before = await home.window(sent, item_id)
    home.kitchen.on_queue_position_served(0, "track0")

    if moved_in == "Music Assistant":
        # the sync group renders through the member it picked before its leader steps out
        home.sync_group.resolve_output_protocol.return_value = home.bathroom
        await _step_out(home)
    else:
        await home.leave()

    assert home.serving(sent) is home.bathroom
    assert await home.window(sent, item_id) == before
    assert home.bathroom._renders_group_queue


async def test_a_position_reported_for_the_item_that_was_taken_over_is_not_its_position(
    home: _Household,
) -> None:
    """Test the new coordinator counts from where it took over: its own status has the position."""
    item_id = f"track0@{GENERATION}"
    await home.report_position(home.queue_path, item_id, 20)
    assert home.kitchen.elapsed_time == 20
    await _step_out(home)
    await home.settle()

    # it took over at 25 seconds and reports the 7 seconds it played since
    await home.report_position(home.queue_path, item_id, 7)

    assert home.bathroom.elapsed_time == pytest.approx(25, abs=1)
    assert home.kitchen.elapsed_time != 7


async def test_a_hand_over_right_after_a_change_of_track_takes_the_new_item_over(
    home: _Household,
) -> None:
    """Test the item that plays is the one the status names, ahead of the metadata."""
    # the leader moved on to the next track, which its metadata does not name yet
    leader_group = home.kitchen.group_controller
    leader_group._playback_status_data = cast("Any", {**PLAYING, "itemId": f"track1@{GENERATION}"})
    assert home.kitchen.can_hand_over_session

    await _step_out(home)
    await home.settle()
    group = home.bathroom.group_controller
    group._playback_metadata_data = cast("Any", _metadata(QUEUE_ID, "track1"))
    home.bathroom.on_player_event(None)
    assert home.bathroom.current_media is not None
    assert home.bathroom.current_media.queue_item_id == "track1"

    # it took over in the new track, and counts its reports for it from there
    await home.report_position(home.queue_path, f"track1@{GENERATION}", 7)

    assert home.bathroom.elapsed_time == pytest.approx(25, abs=1)


@pytest.mark.parametrize(
    ("leaves", "final", "update", "position"),
    [
        ("removed in Music Assistant", 53985, 5041, 9.49),
        ("taken out in the Sonos app", 48451, 1703, 14.14),
    ],
)
async def test_the_position_in_the_track_after_a_late_hand_over_is_not_what_the_speaker_counted(
    home: _Household, leaves: str, final: int, update: int, position: float
) -> None:
    """
    Test a speaker that took over at the end of a track is not believed in the next one either.

    :param leaves: How the leader left the group, shortly before the end of its track.
    :param final: The position in the last report on that track, in milliseconds.
    :param update: The position in the report on the track that follows, in milliseconds.
    :param position: Where the speaker is in the track that follows by then, in seconds.
    """
    ending, following = f"track0@{GENERATION}", f"track1@{GENERATION}"
    _report(home.kitchen, named=ending, position_in=ending, seconds=177)
    if leaves == "removed in Music Assistant":
        await _step_out(home)
    else:
        await home.leave()
    await home.settle()
    # the track that follows plays, and the playback status has where the speaker is in it
    _report(home.bathroom, named=following, position_in=following, seconds=position)
    reported_at = home.bathroom.elapsed_time_last_updated

    await _time_played(home, {"type": "final", "id": ending, "positionMillis": final})
    # what it played since it went over to its own download of that track
    await _time_played(home, {"type": "update", "id": following, "positionMillis": update})

    assert home.bathroom.current_media is not None
    assert home.bathroom.current_media.queue_item_id == "track1"
    assert home.bathroom.elapsed_time == pytest.approx(position, abs=1)
    assert home.bathroom.elapsed_time_last_updated == reported_at


async def test_a_speaker_that_loaded_the_queue_itself_is_believed_on_the_position(
    home: _Household,
) -> None:
    """Test the reports of a speaker that counts from the start of a track set the position."""
    following = f"track1@{GENERATION}"
    _report(home.kitchen, named=following, position_in=following, seconds=9.49)

    await _time_played(home, {"type": "update", "id": following, "positionMillis": 5041})

    assert home.kitchen.elapsed_time == 5.041


async def test_a_position_reported_after_a_new_load_is_taken(home: _Household) -> None:
    """Test a seek on the new coordinator loads the track anew, whose reports count as ever."""
    await _step_out(home)
    await home.settle()
    group = cast("MagicMock", home.bathroom.group_controller)
    _loads_into_a_session(group)

    await home.bathroom.play_media(
        PlayerMedia(
            uri="library://track/1",
            media_type=MediaType.TRACK,
            source_id=QUEUE_ID,
            queue_item_id="track0",
            queue_session_id="session2",
        )
    )
    group._playback_metadata_data = cast("Any", _metadata(QUEUE_ID, "track0", GENERATION + 1))
    home.bathroom.on_player_event(None)
    await home.report_position(_path_sent(group), f"track0@{GENERATION + 1}", 7)

    assert home.bathroom.elapsed_time == 7


def _path_sent(group: MagicMock) -> str:
    """Return the path of the cloud queue a group was handed last, as its speakers read it."""
    url: str = group.play_cloud_queue.call_args.args[0]
    return url.split("/sonos_queue/")[1].removesuffix("/v2.3/")


def _report(speaker: SonosPlayer, *, named: str, position_in: str, seconds: float) -> None:
    """
    Let the group a speaker leads report a position and the item it names.

    :param speaker: The speaker that leads the group.
    :param named: The id of the item its metadata names, as the speaker reports it.
    :param position_in: The id of the item its playback status has the position of.
    :param seconds: The position its playback status reports.
    """
    group = speaker.group_controller
    group._playback_status_data = cast(
        "Any", {**PLAYING, "itemId": position_in, "positionMillis": seconds * 1000}
    )
    group._playback_status_last_updated = time.time()
    item_id, generation = named.split("@")
    group._playback_metadata_data = cast("Any", _metadata(QUEUE_ID, item_id, int(generation)))
    speaker.on_player_event(None)


async def _time_played(home: _Household, *items: dict[str, Any]) -> None:
    """
    Let the speakers that play the queue of the group send a report on what they played.

    :param home: The household.
    :param items: The items of the report, as a speaker sends them.
    """
    request = MagicMock()
    request.path = f"/sonos_queue/{home.queue_path}/v2.3/timePlayed"
    request.json = AsyncMock(return_value={"items": list(items)})
    assert (await home.cloud_queue.handle_request(request)).status == 204


@pytest.mark.parametrize("handed_over", [False, True])
async def test_a_position_in_an_item_the_speaker_does_not_name_yet_is_not_in_the_one_it_names(
    home: _Household, handed_over: bool
) -> None:
    """Test the position of the next track is not read as one in the track that ends."""
    if handed_over:
        await _step_out(home)
        await home.settle()
    leader = home.bathroom if handed_over else home.kitchen
    ending, following = f"track0@{GENERATION}", f"track1@{GENERATION}"
    _report(leader, named=ending, position_in=ending, seconds=118)
    reported_at = leader.elapsed_time_last_updated

    # the speaker moved on: the position comes first, the item it is in after it
    _report(leader, named=ending, position_in=following, seconds=3)

    assert leader.current_media is not None
    assert leader.current_media.queue_item_id == "track0"
    assert leader.elapsed_time == pytest.approx(118, abs=1)
    assert leader.elapsed_time_last_updated == reported_at

    _report(leader, named=following, position_in=following, seconds=4)

    assert leader.current_media.queue_item_id == "track1"
    assert leader.elapsed_time == pytest.approx(4, abs=1)
    assert leader.elapsed_time_last_updated != reported_at


async def test_a_position_in_a_new_load_is_taken_before_the_speaker_names_an_item_of_it(
    home: _Household,
) -> None:
    """Test a seek shows at once, also on a speaker that names the new load seconds later."""
    leader = home.kitchen
    replaced, loaded = f"track0@{GENERATION}", f"track0@{GENERATION + 1}"
    _report(leader, named=replaced, position_in=replaced, seconds=20)
    leader.cloud_queue_item_generation = GENERATION + 1

    _report(leader, named=replaced, position_in=loaded, seconds=90)

    assert leader.elapsed_time == pytest.approx(90, abs=1)


async def test_a_step_out_stops_nothing_and_loads_nothing(home: _Household) -> None:
    """Test the leader only leaves its group, also once the speakers report the move themselves."""
    await _step_out(home)
    await home.settle()

    assert home.commands(KITCHEN) == ["groups.modify_group_members"]
    assert home.commands(STUDY) == []
    assert home.commands(BATHROOM) == []
    # only the report of the leader that left
    assert len(home.tasks) == 1
    assert home.kitchen._stepping_out is False
    assert home.serving(home.queue_path) is home.bathroom
    assert home.bathroom._renders_group_queue


def _play(home: _Household, queue: str) -> str:
    """
    Let the group of Kitchen play the first item of a queue, and return the id of that item.

    :param queue: "sync group" for the queue of the sync group, "own queue" for the queue of
        the player of Kitchen, which a group made by hand plays.
    """
    if queue == "sync group":
        return "track0"
    home.play(KITCHEN_QUEUE, "own0", group_queue=False)
    for reports in home.reports.values():
        reports.clear()
    return "own0"


@pytest.mark.parametrize("queue", ["sync group", "own queue"])
async def test_a_group_whose_leader_left_outside_music_assistant_plays_on(
    home: _Household, queue: str
) -> None:
    """Test the queue follows the member the speakers moved the group to, and nothing is stopped."""
    item_id = _play(home, queue)
    await home.window(home.queue_path, f"{item_id}@{GENERATION}")
    home.kitchen.on_queue_position_served(0, item_id)
    kept = _kept(home.kitchen)

    await home.leave()
    await home.settle()

    assert all(home.commands(player_id) == [] for player_id in home.speakers)
    assert _kept(home.bathroom) == kept
    assert _kept(home.kitchen) == CLEAN
    if queue == "sync group":
        home.sync_group.on_session_moved.assert_awaited_once_with(home.kitchen, home.bathroom)
        home.mass.players.get_player_lock.assert_called_once_with(QUEUE_ID)
        home.mass.players.get_playback_locks.assert_not_called()
    else:
        home.queues.move_playing_queue.assert_called_once_with(KITCHEN_QUEUE, f"pl_{BATHROOM}")
        home.queues.transfer_queue.assert_not_awaited()
        assert home.queues.changing == set()
        home.mass.players.get_playback_locks.assert_called_once_with(
            f"pl_{KITCHEN}", f"pl_{BATHROOM}"
        )
        home.mass.players.get_player_lock.assert_not_called()
    assert _holds_no_lock(home)
    assert home.bathroom.playback_state == PlaybackState.PLAYING
    assert home.bathroom.current_media is not None
    assert home.bathroom.current_media.queue_item_id == item_id
    assert home.bathroom.group_members == [BATHROOM, STUDY]
    assert home.kitchen.playback_state == PlaybackState.IDLE
    assert home.kitchen.current_media is None
    assert home.kitchen.group_members == []
    assert home.kitchen._stepping_out is False
    # only the hand-over of this move
    assert len(home.tasks) == 1


@pytest.mark.parametrize("queue", ["sync group", "own queue"])
async def test_the_member_the_speakers_chose_answers_for_the_queue_at_once(
    home: _Household, queue: str
) -> None:
    """Test the member is served its part of the track before any speaker was asked a thing."""
    item_id = f"{_play(home, queue)}@{GENERATION}"
    window = await home.window(home.queue_path, item_id)
    kept = _kept(home.kitchen)

    await home.leave()

    assert not home.tasks[0].done()
    assert home.serving(home.queue_path) is home.bathroom
    assert _kept(home.bathroom) == kept
    answer = await home.window(home.queue_path, item_id)
    if queue == "own queue":
        # its stream urls name the speaker itself until the queue is that of its player
        assert all(x["track"]["mediaUrl"].startswith(f"{BATHROOM}/") for x in answer["items"])
        answer, window = _item_ids_of(answer), _item_ids_of(window)
        assert home.study.cloud_queue_id is None
    assert answer == window
    for api in home.apis.values():
        api.groups.get_groups.assert_not_awaited()


def _item_ids_of(window: dict[str, Any]) -> dict[str, Any]:
    """Return a window of a cloud queue with the id of each item in place of the item."""
    return {**window, "items": [item["id"] for item in window["items"]]}


async def test_the_leader_that_left_reports_nothing_until_the_group_follows_the_member(
    home: _Household,
) -> None:
    """Test the sync group is told of its new leader before the old one reports to be idle."""
    told, go_on = asyncio.Event(), asyncio.Event()

    async def _follow(*_args: object) -> bool:
        told.set()
        await go_on.wait()
        return True

    home.sync_group.on_session_moved.side_effect = _follow

    await home.leave()
    for speaker in home.speakers.values():
        speaker.client._handle_groups_event(cast("Any", home.grouping))
    async with asyncio.timeout(2):
        await told.wait()

    # its own connection has it alone and idle by now
    assert home.kitchen.client.player.group_members == [KITCHEN]
    assert home.reports[KITCHEN] == []
    assert home.reports[BATHROOM]
    assert set(home.reports[BATHROOM]) == {(PlaybackState.PLAYING, "track0")}
    go_on.set()
    await home.settle()
    assert set(home.reports[KITCHEN]) == {(PlaybackState.IDLE, None)}
    assert set(home.reports[BATHROOM]) == {(PlaybackState.PLAYING, "track0")}


async def test_a_member_that_does_not_report_the_role_in_time_leads_the_group_all_the_same(
    home: _Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the sync group is told of the member that holds its queue once the wait is over."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    monkeypatch.setattr(player_module, "MOVED_GROUP_TIMEOUT", 0.1)
    home.asked_too_early[BATHROOM] = 1000

    await home.leave()
    await asyncio.gather(*home.tasks)

    assert not home.bathroom.client.player.is_coordinator
    home.sync_group.on_session_moved.assert_awaited_once_with(home.kitchen, home.bathroom)
    assert home.serving(home.queue_path) is home.bathroom
    assert home.commands(BATHROOM) == []
    assert home.kitchen._stepping_out is False
    assert home.kitchen.playback_state == PlaybackState.IDLE


async def test_the_leader_that_left_reports_nothing_until_its_own_queue_moved(
    home: _Household,
) -> None:
    """Test the own queue moves to the member that leads before the old leader reports idle."""
    _play(home, "own queue")
    at_the_move: dict[str, list[tuple[PlaybackState | None, str | None]]] = {}
    move = home.queues.move_playing_queue.side_effect

    def _move(*args: str) -> None:
        at_the_move.update((player_id, list(x)) for player_id, x in home.reports.items())
        move(*args)

    home.queues.move_playing_queue.side_effect = _move

    await home.leave()
    await home.settle()

    assert home.bathroom.client.player.is_coordinator
    home.queues.move_playing_queue.assert_called_once_with(KITCHEN_QUEUE, f"pl_{BATHROOM}")
    assert at_the_move[KITCHEN] == []
    assert set(home.reports[KITCHEN]) == {(PlaybackState.IDLE, None)}
    assert set(home.reports[BATHROOM]) == {(PlaybackState.PLAYING, "own0")}


@pytest.mark.parametrize(("answers_too_early", "moves"), [(2, True), (1000, False)])
async def test_an_own_queue_moves_only_to_a_member_that_reports_the_role_in_time(
    home: _Household, monkeypatch: pytest.MonkeyPatch, answers_too_early: int, moves: bool
) -> None:
    """Test a member that is asked for its role and reports it late still gets the queue."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    monkeypatch.setattr(player_module, "MOVED_GROUP_TIMEOUT", 0.1)
    _play(home, "own queue")
    home.asked_too_early[BATHROOM] = answers_too_early

    await home.leave()
    await asyncio.gather(*home.tasks)

    assert home.bathroom.client.player.is_coordinator is moves
    bathroom_player = cast("MagicMock", home.bathroom.player)
    clear_output = home.mass.players.schedule_active_output_protocol_clear
    if moves:
        home.queues.move_playing_queue.assert_called_once_with(KITCHEN_QUEUE, f"pl_{BATHROOM}")
        # Bathroom renders the queue itself now, and Kitchen plays nothing anymore
        bathroom_player.set_active_output_protocol.assert_called_once_with(OUTPUT_PROTOCOL_NATIVE)
        clear_output.assert_called_once_with(home.kitchen.player)
    else:
        # the speakers play on from what Bathroom was handed, while the queue reads idle here
        home.queues.move_playing_queue.assert_not_called()
        assert home.mass.player_queues.queue_id_for(f"pl_{KITCHEN}") == KITCHEN_QUEUE
        bathroom_player.set_active_output_protocol.assert_not_called()
        clear_output.assert_not_called()
    home.queues.transfer_queue.assert_not_awaited()
    assert home.queues.changing == set()
    assert home.serving(home.queue_path) is home.bathroom
    # read back without a groups event of its own
    assert home.study.synced_to == BATHROOM
    assert home.commands(BATHROOM) == []
    assert home.kitchen._stepping_out is False
    assert home.kitchen.playback_state == PlaybackState.IDLE


@pytest.mark.parametrize("speaker", [KITCHEN, BATHROOM])
async def test_an_own_queue_stays_when_a_speaker_plays_something_else_before_the_move(
    home: _Household, monkeypatch: pytest.MonkeyPatch, speaker: str
) -> None:
    """Test a new play on either speaker, while the new leader's role is waited for, ends the move."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    _play(home, "own queue")
    # Bathroom does not report the role yet
    home.asked_too_early[BATHROOM] = 1000
    await home.leave()
    # the hand-over waits for the role by now
    await _until(lambda: home.asked_too_early[BATHROOM] < 1000)
    # what play_media does first, on the speaker that is given something else to play
    home.speakers[speaker].cloud_queue_item_generation += 1

    home.asked_too_early[BATHROOM] = 0
    await asyncio.gather(*home.tasks)

    assert home.bathroom.client.player.is_coordinator is True
    home.queues.move_playing_queue.assert_not_called()
    assert home.mass.player_queues.queue_id_for(f"pl_{KITCHEN}") == KITCHEN_QUEUE
    assert home.queues.changing == set()
    assert home.kitchen._stepping_out is False


@pytest.mark.parametrize("holder", [KITCHEN, BATHROOM], ids=["old leader", "new leader"])
async def test_an_own_queue_stays_while_a_command_holds_one_of_the_players_too_long(
    home: _Household, monkeypatch: pytest.MonkeyPatch, holder: str
) -> None:
    """
    Test the move gives up when a command holds a player past its deadline, and holds nothing.

    :param holder: The speaker whose player the command holds.
    """
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    _play(home, "own queue")
    holding, release = asyncio.Event(), asyncio.Event()

    async def _hold() -> None:
        async with home.mass.players.get_group_and_player_lock(f"pl_{holder}"):
            holding.set()
            await release.wait()

    held = asyncio.ensure_future(_hold())
    await holding.wait()
    loop = asyncio.get_running_loop()
    started = loop.time()

    await home.leave()
    home.report_groups()
    await asyncio.gather(*home.tasks)

    assert loop.time() - started == pytest.approx(player_module.MOVED_GROUP_TIMEOUT, abs=0.1)
    assert home.bathroom.client.player.is_coordinator is True
    home.queues.move_playing_queue.assert_not_called()
    assert home.mass.player_queues.queue_id_for(f"pl_{KITCHEN}") == KITCHEN_QUEUE
    assert all(home.commands(player_id) == [] for player_id in home.speakers)
    assert home.queues.changing == set()
    assert home.kitchen._stepping_out is False
    assert home.kitchen.playback_state == PlaybackState.IDLE
    # once the command lets go, another one takes both players at once
    release.set()
    await held
    waits = record_lock_waits(home.player_locks)
    async with home.mass.players.get_playback_locks(f"pl_{KITCHEN}", f"pl_{BATHROOM}"):
        pass
    assert waits == []
    assert _holds_no_lock(home)


async def test_an_own_queue_stays_when_a_command_gave_the_new_leader_another_queue(
    home: _Household,
) -> None:
    """Test the queues stay where they are when one of the players holds another queue by then."""
    _play(home, "own queue")
    waits = record_lock_waits(home.player_locks)

    async with home.mass.players.get_group_and_player_lock(f"pl_{BATHROOM}"):
        await home.leave()
        # the hand-over waits for the player by now
        await _until(lambda: bool(waits))
        # what a transfer of the queue of Study to Bathroom does
        home.queues.move_playing_queue(f"pl_{STUDY}", f"pl_{BATHROOM}")
        home.queues.move_playing_queue.reset_mock()
    await home.settle()

    assert home.bathroom.client.player.is_coordinator is True
    home.queues.move_playing_queue.assert_not_called()
    assert home.mass.player_queues.queue_id_for(f"pl_{KITCHEN}") == KITCHEN_QUEUE
    assert home.mass.player_queues.queue_id_for(f"pl_{BATHROOM}") == f"pl_{STUDY}"
    assert all(home.commands(player_id) == [] for player_id in home.speakers)
    assert home.queues.changing == set()
    assert home.kitchen._stepping_out is False
    assert _holds_no_lock(home)


@pytest.mark.parametrize("change", ["stopped", "cleared", "started anew"])
async def test_a_group_whose_own_queue_was_stopped_before_it_moved_is_stopped_too(
    home: _Household, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """
    Test the new leader stops the copy it plays when the queue ended that play before it moved.

    :param change: What happened to the queue while the new leader took its role: a stop or a
        new start, by a command that held the player of the old leader, or a clear, which takes
        no lock.
    """
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    home.queues.sessions[KITCHEN_QUEUE] = "session"
    _play(home, "own queue")
    if change == "cleared":
        # Bathroom does not report the role yet
        home.asked_too_early[BATHROOM] = 1000
        await home.leave()
        # the hand-over waits for the role by now
        await _until(lambda: home.asked_too_early[BATHROOM] < 1000)
        home.queues.get_items(KITCHEN_QUEUE).clear()
        home.asked_too_early[BATHROOM] = 0
    else:
        waits = record_lock_waits(home.player_locks)
        async with home.mass.players.get_group_and_player_lock(f"pl_{KITCHEN}"):
            await home.leave()
            # the hand-over waits for the player by now
            await _until(lambda: bool(waits))
            if change == "stopped":
                del home.queues.sessions[KITCHEN_QUEUE]
            else:
                home.queues.sessions[KITCHEN_QUEUE] = "another session"

    await asyncio.gather(*home.tasks)

    home.queues.move_playing_queue.assert_not_called()
    assert home.mass.player_queues.queue_id_for(f"pl_{KITCHEN}") == KITCHEN_QUEUE
    assert home.commands(BATHROOM) == STOP
    assert home.queues.changing == set()
    assert home.kitchen._stepping_out is False
    assert _holds_no_lock(home)


@pytest.mark.parametrize("meanwhile", ["nothing", "given something else", "plays another"])
async def test_a_paused_own_queue_stops_the_group_once_the_new_leader_read_what_it_plays(
    home: _Household, monkeypatch: pytest.MonkeyPatch, meanwhile: str
) -> None:
    """
    Test the stop waits for the new leader to read what its group plays.

    :param meanwhile: What happens while the new leader reads that: nothing, it is told to play
        something else, or it reads that its group plays something other than the queue. The
        last two are left alone.
    """
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    home.queues.sessions[KITCHEN_QUEUE] = "session"
    _play(home, "own queue")
    # Bathroom does not report the role yet
    home.asked_too_early[BATHROOM] = 1000
    await home.leave()
    # the hand-over waits for the role by now
    await _until(lambda: home.asked_too_early[BATHROOM] < 1000)
    # a pause of the queue, which takes no lock
    home.queues.halted.add(KITCHEN_QUEUE)
    # Bathroom reads what its group plays a moment after it reports to lead it
    read = asyncio.Event()
    read_metadata = home.apis[BATHROOM].playback_metadata.get_metadata_status
    metadata = read_metadata.return_value

    async def _read_late(*_args: object) -> dict[str, Any]:
        await read.wait()
        if meanwhile == "plays another":
            # a radio station, started from the Sonos app
            return {**metadata, "container": {"type": "station", "id": {"objectId": "s24896"}}}
        return dict(metadata)

    read_metadata.side_effect = _read_late

    home.asked_too_early[BATHROOM] = 0
    await _until(lambda: read_metadata.await_count > 0)
    await asyncio.sleep(0.05)
    assert home.bathroom.client.player.is_coordinator is True
    assert home.commands(BATHROOM) == []
    if meanwhile == "given something else":
        # what play_media does first
        home.bathroom.cloud_queue_item_generation += 1
    read.set()
    await asyncio.gather(*home.tasks)

    home.queues.move_playing_queue.assert_not_called()
    assert home.commands(BATHROOM) == (STOP if meanwhile == "nothing" else [])
    assert home.queues.changing == set()
    assert home.kitchen._stepping_out is False


@pytest.mark.parametrize("ends", ["with an error", "cancelled"])
async def test_the_hold_on_the_old_leader_ends_with_the_move_of_its_own_queue(
    home: _Household, ends: str
) -> None:
    """Test the old leader reports again and the queues follow their players, however it ends."""
    _play(home, "own queue")
    if ends == "with an error":
        home.queues.move_playing_queue.side_effect = RuntimeError("failed")
    else:
        # Bathroom does not report the role before the move is called off
        home.asked_too_early[BATHROOM] = 1000

    await home.leave()
    await asyncio.sleep(0)
    if ends == "cancelled":
        assert home.kitchen._stepping_out
        assert home.queues.changing == {KITCHEN_QUEUE, f"pl_{BATHROOM}"}
        home.tasks[0].cancel()
    with pytest.raises(RuntimeError if ends == "with an error" else asyncio.CancelledError):
        await home.settle()

    if ends == "cancelled":
        home.queues.move_playing_queue.assert_not_called()
    assert home.queues.changing == set()
    assert home.kitchen._stepping_out is False
    assert home.kitchen.playback_state == PlaybackState.IDLE
    assert home.commands(BATHROOM) == []


@pytest.mark.parametrize(
    "state",
    [
        "paused",
        "gets its track as a stream",
        "plays a radio stream",
        "goes to a speaker that plays in flow mode",
    ],
)
async def test_an_own_queue_the_new_leader_can_not_play_on_is_transferred(
    make_home: Callable[..., _Household], monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Test the queue is transferred to the player of the new leader, and not handed over."""
    home = make_home(
        "lossless_compressed" if state == "gets its track as a stream" else "lossless_uncompressed"
    )
    _play(home, "own queue")
    if state == "paused":
        home.kitchen.group_controller._playback_status_data = cast(
            "Any", {**PLAYING, "playbackState": "PLAYBACK_STATE_PAUSED"}
        )
    elif state == "gets its track as a stream":
        _play_at_another_speed(home, KITCHEN_QUEUE)
    elif state == "plays a radio stream":
        home.queues.get_item(KITCHEN_QUEUE, 0).media_item.media_type = MediaType.RADIO  # type: ignore[union-attr]
    else:
        monkeypatch.setattr(SonosPlayer, "flow_mode", property(lambda s: s is home.bathroom))

    await home.leave()

    assert home.kitchen._stepping_out is False
    assert home.bathroom.cloud_queue_id is None
    await home.settle()
    home.queues.transfer_queue.assert_awaited_once_with(
        KITCHEN_QUEUE, f"pl_{BATHROOM}", auto_play=False
    )
    home.queues.move_playing_queue.assert_not_called()
    assert home.queues.changing == set()
    assert home.kitchen.cloud_queue_id is None


@pytest.mark.parametrize("queue", ["sync group", "own queue"])
async def test_the_member_that_took_the_group_over_is_followed_in_its_turn(
    home: _Household, queue: str
) -> None:
    """Test a second leader that leaves by itself hands the group over the same way."""
    _play(home, queue)
    kept = _kept(home.kitchen)
    await home.leave()
    await home.settle()

    await home.leave(BATHROOM)
    await home.settle()

    assert _kept(home.study) == kept
    if queue == "sync group":
        assert [call.args for call in home.sync_group.on_session_moved.await_args_list] == [
            (home.kitchen, home.bathroom),
            (home.bathroom, home.study),
        ]
    else:
        # by the second move, the moved queue is the own queue of the player of Bathroom
        assert [call.args for call in home.queues.move_playing_queue.call_args_list] == [
            (KITCHEN_QUEUE, f"pl_{BATHROOM}"),
            (KITCHEN_QUEUE, f"pl_{STUDY}"),
        ]
        assert home.mass.player_queues.queue_id_for(f"pl_{STUDY}") == KITCHEN_QUEUE
    assert home.study.playback_state == PlaybackState.PLAYING
    assert home.bathroom.playback_state == PlaybackState.IDLE
    assert all(home.commands(player_id) == [] for player_id in home.speakers)


@pytest.mark.parametrize(
    "state",
    [
        "gets its track as a stream",
        "paused",
        "the sync group does not follow",
    ],
)
async def test_a_move_made_outside_music_assistant_still_stops_the_group(
    make_home: Callable[..., _Household], state: str
) -> None:
    """Test only a sync group that plays an item in parts on is followed; any other one stops."""
    home = make_home(
        "lossless_compressed" if state == "gets its track as a stream" else "lossless_uncompressed"
    )
    if state == "gets its track as a stream":
        _play_at_another_speed(home)
    elif state == "paused":
        home.kitchen.group_controller._playback_status_data = cast(
            "Any", {**PLAYING, "playbackState": "PLAYBACK_STATE_PAUSED"}
        )
    elif state == "the sync group does not follow":
        home.sync_group.on_session_moved.return_value = False

    await home.leave()
    await home.settle()

    assert home.commands(BATHROOM) == STOP
    assert home.kitchen._renders_group_queue is False
    assert home.bathroom._renders_group_queue is False
    assert home.kitchen._stepping_out is False
    if state != "the sync group does not follow":
        home.sync_group.on_session_moved.assert_not_awaited()
        assert len(home.tasks) == 1


@pytest.mark.parametrize("state", ["paused", "the sync group does not follow"])
async def test_a_move_that_is_not_followed_after_a_hand_over_stops_the_speaker_it_went_to(
    home: _Household, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Test the speaker is stopped without a groups event of its own, and no speaker keeps the queue."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    monkeypatch.setattr(player_module, "MOVED_GROUP_TIMEOUT", 1)
    await home.leave()
    # the queue names its next track while the group changes hands
    await home.kitchen.enqueue_next_media(
        PlayerMedia(
            uri="library://track/1",
            media_type=MediaType.TRACK,
            source_id=QUEUE_ID,
            queue_item_id="track1",
            queue_session_id="session",
        )
    )
    await home.settle()
    assert home.serving(home.queue_path) is home.bathroom
    if state == "paused":
        home.bathroom.group_controller._playback_status_data = cast(
            "Any", {**PLAYING, "playbackState": "PLAYBACK_STATE_PAUSED"}
        )
    else:
        home.sync_group.on_session_moved.return_value = False

    await home.leave(BATHROOM)
    # the speaker that took over sends no groups event of its own
    await asyncio.gather(*home.tasks)

    assert home.commands(STUDY) == STOP
    for speaker in home.speakers.values():
        assert speaker.cloud_queue_id is None
        assert speaker._renders_group_queue is False
    # as the path of a speaker that holds nothing
    assert (await home.window(home.queue_path))["items"] == []


def _real_sync_group(home: _Household, *members: str, dynamic: bool = True) -> SyncGroupPlayer:
    """
    Put a real sync group behind the queue of a household, led by Kitchen.

    The group is told of what its members report, as the players controller tells it.

    :param home: The household.
    :param members: The speakers that are members of the group, its leader first.
    :param dynamic: Whether the members of the group can change.
    """
    mass = _make_mock_mass()
    member_ids = [f"pl_{player_id}" for player_id in members]
    group = _make_sync_group(mass, dynamic=dynamic, members=member_ids)
    group.update_state = MagicMock()  # type: ignore[method-assign, misc]
    group._schedule_idle_grace_timer = MagicMock()  # type: ignore[method-assign]
    held: dict[str, list[str]] = {}

    def _held_by(speaker: SonosPlayer) -> list[str]:
        return [f"pl_{player_id}" for player_id in speaker.group_members]

    def _tell_group(speaker: SonosPlayer, report: Callable[[], None]) -> None:
        report()
        player_id = f"pl_{speaker.protocol_id}"
        previous, current = held[player_id], _held_by(speaker)
        held[player_id] = current
        if player_id in group.group_members:
            changed = {ATTR_GROUP_MEMBERS: (previous, current)} if previous != current else {}
            group.on_group_member_updated(cast("Player", speaker.player), changed)

    for speaker in home.speakers.values():
        player = cast("MagicMock", speaker.player)
        mass.players._players[player.player_id] = player
        player.device_protocol = speaker
        player.attached_protocols = {speaker.protocol_id: speaker}
        player.resolve_output_protocol.return_value = speaker
        cast("MagicMock", speaker.provider).domain = "sonos"
        type(player).group_members = PropertyMock(side_effect=partial(_held_by, speaker))
        type(player).playback_state = PropertyMock(
            side_effect=lambda speaker=speaker: speaker.playback_state
        )
        held[player.player_id] = _held_by(speaker)
        speaker.update_state = MagicMock(  # type: ignore[method-assign, misc]
            side_effect=partial(_tell_group, speaker, speaker.update_state)
        )
    group.sync_leader = cast("Player", home.kitchen.player)
    group._attr_group_members = member_ids
    group._attr_static_group_members = [] if dynamic else list(member_ids)
    group._update_attributes()
    home.mass.players.get_player.side_effect = {QUEUE_ID: group.player}.get
    return group


async def _regroup(home: _Household, *groups: tuple[str, str, list[str]]) -> None:
    """
    Let the speakers report a grouping that was made in the Sonos app.

    :param home: The household.
    :param groups: The groups of the household: the group id, its coordinator and its players.
    """
    home.grouping_before, home.grouping = home.grouping, _groups(*groups)
    await home.settle()


@pytest.mark.parametrize(
    ("moved_in", "renders"), [("Music Assistant", BATHROOM), ("the Sonos app", KITCHEN)]
)
async def test_a_group_renders_through_its_own_leader_while_the_member_is_read_back(
    home: _Household, monkeypatch: pytest.MonkeyPatch, moved_in: str, renders: str
) -> None:
    """Test the stream of the group goes to the leader the group names, until it follows."""
    group = _real_sync_group(home, KITCHEN, BATHROOM, STUDY)
    # the stream server of the group, which knows the group's queue by the id the speakers use
    group.mass.player_queues._bind_queue_id(cast("Player", group.player).player_id, QUEUE_ID)
    get_output_protocol = group.mass.players.get_output_protocol
    # the stream url the speakers fetch the group's music with names who renders it
    stream_url = (await home.window(home.queue_path))["items"][0]["track"]["mediaUrl"]
    renderer_id = stream_url.split("/")[0]
    assert renderer_id == QUEUE_ID
    assert get_output_protocol(renderer_id) is home.kitchen
    rendering: list[object] = []
    read_back = SonosPlayer._read_moved_group

    async def _read_moved_group(speaker: SonosPlayer, *args: Any, **kwargs: Any) -> None:
        rendering.append(get_output_protocol(renderer_id))
        await read_back(speaker, *args, **kwargs)

    monkeypatch.setattr(SonosPlayer, "_read_moved_group", _read_moved_group)
    if moved_in == "Music Assistant":
        # its change of leader names the member before the leader steps out
        group.sync_leader = cast("Player", home.bathroom.player)
        await _step_out(home)
    else:
        await home.leave()
    await home.settle()

    assert rendering == [home.speakers[renders]]
    assert get_output_protocol(renderer_id) is home.bathroom


async def test_a_dynamic_group_keeps_up_with_speakers_regrouped_in_the_sonos_app(
    home: _Household,
) -> None:
    """Test the group follows its leader out, lists it once it is back and follows the other way."""
    group = _real_sync_group(home, KITCHEN, BATHROOM)
    study = (STUDY_ALONE, STUDY, [STUDY])
    await _regroup(home, (KITCHEN_GROUP, KITCHEN, [KITCHEN, BATHROOM]), study)
    group_ids = (f"{KITCHEN}:{i}" for i in range(500, 600))

    for leader, member in ((KITCHEN, BATHROOM), (BATHROOM, KITCHEN), (KITCHEN, BATHROOM)):
        # the leader is taken out in the Sonos app
        moved, alone = next(group_ids), next(group_ids)
        home.moves[leader] = (
            home.speakers[leader].group_controller.id,
            _groups((moved, member, [member]), (alone, leader, [leader]), study),
            member,
        )
        await home.leave(leader)
        await home.settle()

        assert group.sync_leader is home.speakers[member].player
        assert group._attr_group_members == [f"pl_{member}"]
        assert home.serving(home.queue_path) is home.speakers[member]
        assert home.speakers[member].playback_state == PlaybackState.PLAYING
        assert home.speakers[leader].playback_state == PlaybackState.IDLE
        assert home.speakers[leader].cloud_queue_id is None

        # and added to the group that plays again, in the Sonos app as well
        await _regroup(home, (moved, member, [member, leader]), study)

        assert group._attr_group_members == [f"pl_{member}", f"pl_{leader}"]
        assert group.counts_in(f"pl_{leader}")
    assert all(home.commands(player_id) == [] for player_id in home.speakers)


@pytest.mark.parametrize("dynamic", [True, False])
async def test_a_speaker_that_joins_in_the_sonos_app_is_a_member_of_a_dynamic_group_only(
    home: _Household, dynamic: bool
) -> None:
    """Test a group with fixed members does not take a speaker that is none of them."""
    group = _real_sync_group(home, KITCHEN, STUDY, dynamic=dynamic)
    await _regroup(
        home, (KITCHEN_GROUP, KITCHEN, [KITCHEN, STUDY]), (BATHROOM_ALONE, BATHROOM, [BATHROOM])
    )

    await _regroup(home, (KITCHEN_GROUP, KITCHEN, [KITCHEN, STUDY, BATHROOM]))

    assert group.counts_in(f"pl_{BATHROOM}") is dynamic
    assert group._attr_group_members == [
        f"pl_{player_id}" for player_id in (KITCHEN, STUDY, *([BATHROOM] if dynamic else []))
    ]
    assert all(home.commands(player_id) == [] for player_id in home.speakers)


@pytest.mark.parametrize("dynamic", [True, False])
async def test_a_move_to_a_speaker_the_group_does_not_list_yet(
    home: _Household, dynamic: bool
) -> None:
    """Test a dynamic group follows the speaker and lists it; fixed members stop the music."""
    # Bathroom joined Kitchen in the Sonos app, which the group was not told of
    group = _real_sync_group(home, KITCHEN, STUDY, dynamic=dynamic)

    await home.leave()
    await home.settle()

    if dynamic:
        assert group.sync_leader is home.bathroom.player
        assert group._attr_group_members == [f"pl_{BATHROOM}", f"pl_{STUDY}"]
        assert home.serving(home.queue_path) is home.bathroom
        assert home.bathroom.playback_state == PlaybackState.PLAYING
        assert all(home.commands(player_id) == [] for player_id in home.speakers)
        return
    assert group.sync_leader is home.kitchen.player
    assert group._attr_group_members == [f"pl_{KITCHEN}", f"pl_{STUDY}"]
    assert home.commands(BATHROOM) == STOP
    assert all(speaker.cloud_queue_id is None for speaker in home.speakers.values())
    # as the path of a speaker that holds nothing
    assert (await home.window(home.queue_path))["items"] == []


async def test_the_new_coordinator_hands_the_group_over_in_its_turn(home: _Household) -> None:
    """Test a speaker that took the group over steps out of it the same way."""
    kept = _kept(home.kitchen)
    await _step_out(home)
    await home.settle()
    assert home.bathroom.can_hand_over_session
    # its connection does not get to read the group it is in once it has left
    home.apis[BATHROOM].playback.get_playback_status.side_effect = asyncio.CancelledError

    await _step_out(home, BATHROOM)
    await home.settle()

    assert _kept(home.study) == kept
    assert _kept(home.bathroom) == {**CLEAN, "generation": GENERATION + 1}
    assert home.study.playback_state == PlaybackState.PLAYING
    assert home.study.current_media is not None
    assert home.study.current_media.queue_item_id == "track0"
    assert home.bathroom.playback_state == PlaybackState.IDLE
    assert home.commands(BATHROOM) == ["groups.modify_group_members"]
    assert home.commands(STUDY) == []


@pytest.mark.parametrize(
    "asked",
    [(KITCHEN, STUDY, BATHROOM), (BATHROOM,)],
    ids=["every speaker", "the new coordinator"],
)
async def test_a_speaker_that_was_asked_too_early_is_asked_again(
    home: _Household, asked: tuple[str, ...]
) -> None:
    """Test a speaker that still answers with the group it was in does not end the hand-over."""
    home.tells_of_move = False
    for player_id in asked:
        home.asked_too_early[player_id] = 2

    await _step_out(home)
    await asyncio.gather(*home.tasks)

    assert home.serving(home.queue_path) is home.bathroom
    assert home.bathroom._renders_group_queue
    assert _kept(home.kitchen) == CLEAN
    assert home.bathroom.client.player.is_coordinator
    assert home.bathroom.group_members == [BATHROOM, STUDY]
    assert home.kitchen.client.player.group_members == [KITCHEN]


async def test_the_old_leader_is_read_back_once_it_has_left(home: _Household) -> None:
    """Test the leader that left reports to be alone, also when a member told of the move first."""
    home.asked_too_early[KITCHEN] = 1

    await _step_out(home)
    await home.settle()

    assert home.serving(home.queue_path) is home.bathroom
    assert home.bathroom._renders_group_queue
    assert home.kitchen.client.player.group_members == [KITCHEN]
    assert home.kitchen.group_members == []
    assert home.kitchen.playback_state == PlaybackState.IDLE


async def test_what_is_left_of_a_group_a_member_was_in_before_is_not_the_moved_group(
    home: _Household,
) -> None:
    """Test a group without players that a connection still lists names no new coordinator."""
    group_id = f"{STUDY}:399"
    leftover = {"id": group_id, "coordinatorId": STUDY, "playerIds": [], "name": "Study"}
    client = home.kitchen.client
    client._groups[group_id] = AiosonosGroup(client, cast("Any", leftover))
    home.tells_of_move = False

    await _step_out(home)

    assert home.serving(home.queue_path) is home.bathroom
    assert home.study.cloud_queue_id is None


async def test_a_speaker_reports_again_once_a_group_it_leads_is_read() -> None:
    """Test the event that ends the reading of a group makes the speaker report what it plays."""
    speaker, _, client = _connected_player()

    await speaker.on_attach(MagicMock())

    subscribed = {
        event
        for call in client.subscribe.call_args_list
        if call.args[0] == speaker.on_player_event
        for event in call.args[1]
    }
    assert SonosEventType.GROUP_ADDED in subscribed


async def test_a_step_out_does_not_wait_for_the_answer_of_the_leader(home: _Household) -> None:
    """Test the step-out ends once a member leads, while the leader has not answered for it."""
    home.leave_answer = asyncio.Event()

    await _step_out(home)

    assert home.serving(home.queue_path) is home.bathroom
    assert home.bathroom.playback_state == PlaybackState.PLAYING
    assert home.bathroom.group_members == [BATHROOM, STUDY]
    # the leader that left reports for itself as soon as its own connection has it alone
    await _until(lambda: not home.kitchen._stepping_out)
    assert home.kitchen.playback_state == PlaybackState.IDLE
    assert home.kitchen.group_members == []
    assert not home.leave_answer.is_set()


async def test_the_leader_that_left_reports_nothing_of_the_group_until_it_is_alone(
    home: _Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the old leader is quiet while its connection still names the group it led."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    home.leave_answer = asyncio.Event()
    home.asked_too_early[KITCHEN] = 1000

    await _step_out(home)
    for _ in range(20):
        await asyncio.sleep(0.005)

    assert home.kitchen._stepping_out
    assert home.reports[KITCHEN] == []
    # its answer ends the wait as well
    home.asked_too_early[KITCHEN] = 0
    home.leave_answer.set()
    await _until(lambda: not home.kitchen._stepping_out)
    assert home.kitchen.playback_state == PlaybackState.IDLE
    assert home.kitchen.group_members == []


@pytest.mark.parametrize(
    "failure",
    [CommandTimeout("groups.modifyGroupMembers", 10), ConnectionClosed("Connection closed")],
    ids=["no answer", "connection closed"],
)
async def test_a_leader_whose_leave_fails_did_leave_once_a_member_leads(
    home: _Household, failure: Exception
) -> None:
    """Test a leave without an answer is no failure once a member leads the group."""
    leave = cast("AsyncMock", home.apis[KITCHEN].groups.modify_group_members)
    moves = leave.side_effect

    async def _no_answer(*args: object, **kwargs: object) -> None:
        await moves(*args, **kwargs)
        raise failure

    leave.side_effect = _no_answer

    await _step_out(home)
    await asyncio.gather(*home.tasks)

    assert home.serving(home.queue_path) is home.bathroom
    assert home.bathroom._renders_group_queue
    assert _kept(home.kitchen) == CLEAN
    assert home.kitchen._stepping_out is False


async def test_the_member_the_leader_names_takes_the_queue_before_any_speaker_lists_it(
    home: _Household, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the speaker that leaves tells which member leads its group, ahead of the groups."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    monkeypatch.setattr(player_module, "MOVED_GROUP_TIMEOUT", 0.1)
    home.asked_too_early = dict.fromkeys(home.speakers, 1000)

    with caplog.at_level(logging.WARNING):
        await _step_out(home)

    assert "could not be handed" not in caplog.text
    assert home.serving(home.queue_path) is home.bathroom
    assert _kept(home.kitchen) == CLEAN
    assert home.bathroom.playback_state == PlaybackState.PLAYING


async def test_a_window_asked_for_before_the_hand_over_leaves_nothing_on_the_old_leader(
    home: _Household,
) -> None:
    """Test a window that is built while the queue changes hands is not kept by the old leader."""
    handed = home.kitchen._window_item_ids
    resolve = home.mass.streams.resolve_stream_url
    resolved = resolve.side_effect
    asked, go_on = asyncio.Event(), asyncio.Event()

    async def _slow(*args: object, **kwargs: object) -> str:
        asked.set()
        await go_on.wait()
        return cast("str", resolved(*args, **kwargs))

    resolve.side_effect = _slow
    window = asyncio.ensure_future(home.kitchen.build_cloud_queue_window(f"track0@{GENERATION}"))
    await asked.wait()
    resolve.side_effect = resolved

    await _step_out(home)
    go_on.set()
    await window

    assert _kept(home.kitchen) == CLEAN
    assert home.bathroom._window_item_ids is handed


async def test_a_new_coordinator_that_does_not_answer_gets_the_queue_all_the_same(
    home: _Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test another speaker tells which member leads the group when that member is silent."""
    monkeypatch.setattr(player_module, "GROUPS_REFRESH_TIMEOUT", 0.02)
    monkeypatch.setattr(player_module, "MOVED_GROUP_TIMEOUT", 0.2)
    home.tells_of_move = False
    home.silent.add(BATHROOM)

    await _step_out(home)

    assert home.serving(home.queue_path) is home.bathroom
    assert _kept(home.kitchen) == CLEAN


async def test_a_new_coordinator_does_not_add_the_members_it_took_over(home: _Household) -> None:
    """Test the members the new coordinator leads already are not sent to it again."""
    await _step_out(home)

    await home.bathroom.set_members(player_ids_to_add=[STUDY])

    assert home.commands(BATHROOM) == []


@pytest.mark.parametrize(("took_over", "added"), [(True, [KITCHEN]), (False, [STUDY, KITCHEN])])
async def test_only_a_coordinator_that_took_a_group_over_skips_the_members_it_leads(
    took_over: bool, added: list[str]
) -> None:
    """Test a member list is only gone by right after a hand-over, when it was just read."""
    speaker, _ = _make_player([])
    speaker._airplay_rejoin_members = set()
    speaker._taken_over_item_id = f"track0@{GENERATION}" if took_over else None
    speaker.client = MagicMock()
    speaker.client.player.is_coordinator = True
    speaker.client.player.group_members = [BATHROOM, STUDY]
    speaker._modify_group_members = AsyncMock()  # type: ignore[method-assign]

    await speaker.set_members(player_ids_to_add=[STUDY, KITCHEN])

    speaker._modify_group_members.assert_awaited_once_with(added, [])


async def test_a_new_load_ends_what_is_kept_of_the_take_over(home: _Household) -> None:
    """Test a new coordinator is a coordinator like any other once it loaded something itself."""
    await _step_out(home)
    await home.settle()
    _loads_into_a_session(cast("MagicMock", home.bathroom.group_controller))

    await home.bathroom.play_media(
        PlayerMedia(
            uri="library://track/1",
            media_type=MediaType.TRACK,
            source_id=QUEUE_ID,
            queue_item_id="track0",
            queue_session_id="session2",
        )
    )
    home.apis[BATHROOM].reset_mock()
    await home.bathroom.set_members(player_ids_to_add=[STUDY])

    assert home.commands(BATHROOM) == ["groups.modify_group_members"]


async def test_the_old_leader_plays_something_else_next_to_the_group(home: _Household) -> None:
    """Test a new play on the old leader is served under its own path, the group's untouched."""
    # the speakers a load looks through for another holder of its queue
    speakers = list(home.speakers.values())
    for speaker in speakers:
        cast("MagicMock", speaker.provider).protocols = speakers
    item_id = f"track0@{GENERATION}"
    group_window = await home.window(home.queue_path, item_id)
    await _step_out(home)
    await home.settle()
    group = cast("MagicMock", home.kitchen.group_controller)
    _loads_into_a_session(group)
    # the queue of Kitchen's own player
    home.mass.players.get_player.side_effect = {
        QUEUE_ID: home.mass.players.get_player(QUEUE_ID),
        KITCHEN_QUEUE: home.kitchen.player,
    }.get

    await home.kitchen.play_media(
        PlayerMedia(
            uri="library://track/9",
            media_type=MediaType.TRACK,
            source_id=KITCHEN_QUEUE,
            queue_item_id="own0",
            queue_session_id="own_session",
        )
    )

    own_path = _path_sent(group)
    assert own_path.startswith(f"{KITCHEN_QUEUE}/")
    assert home.serving(home.queue_path) is home.bathroom
    assert await home.window(home.queue_path, item_id) == group_window
    assert home.serving(own_path) is home.kitchen
    own_window = await home.window(own_path)
    assert [item["track"]["mediaUrl"] for item in own_window["items"]] == [
        f"{KITCHEN_QUEUE}/{i}" for i in range(2)
    ]
    # under ids of its own: a report on an item of the group is not about this speaker
    assert [item["id"] for item in own_window["items"]] == [
        f"own{i}@{GENERATION + 2}" for i in range(2)
    ]


async def test_the_old_leader_plays_something_else_next_to_its_moved_own_queue(
    home: _Household,
) -> None:
    """Test a new play on the old leader leaves the own queue that moved to the new leader alone."""
    speakers = list(home.speakers.values())
    for speaker in speakers:
        cast("MagicMock", speaker.provider).protocols = speakers
    home.mass.players.get_player.side_effect = {
        f"pl_{KITCHEN}": home.kitchen.player,
        f"pl_{BATHROOM}": home.bathroom.player,
    }.get
    item_id = f"{_play(home, 'own queue')}@{GENERATION}"
    moved_path = home.queue_path
    moved_window = await home.window(moved_path, item_id)
    await home.leave()
    await home.settle()
    # the queue the move left the player of Kitchen with
    left_queue = home.mass.player_queues.queue_id_for(f"pl_{KITCHEN}")
    assert left_queue == f"pl_{BATHROOM}"
    home.queues._queues[left_queue] = _FakeQueues(
        [_own_item(f"new{i}", left_queue) for i in range(2)]
    )
    group = cast("MagicMock", home.kitchen.group_controller)
    _loads_into_a_session(group)

    await home.kitchen.play_media(
        PlayerMedia(
            uri="library://track/9",
            media_type=MediaType.TRACK,
            source_id=left_queue,
            queue_item_id="new0",
            queue_session_id="new_session",
        )
    )

    new_path = _path_sent(group)
    assert new_path.startswith(f"{left_queue}/")
    assert home.serving(new_path) is home.kitchen
    assert home.serving(moved_path) is home.bathroom
    # its stream urls name the queue, which is that of the player of Bathroom now
    assert await home.window(moved_path, item_id) == moved_window
    assert home.bathroom.cloud_queue_id == KITCHEN_QUEUE
    assert home.commands(BATHROOM) == []


@pytest.mark.parametrize(
    "state",
    [
        "gets its track as a stream",
        "leads a paused group made by hand",
        "leads a group made by hand whose member plays in flow mode",
    ],
)
async def test_a_leader_that_can_not_hand_over_leaves_its_group_as_before(
    make_home: Callable[..., _Household], monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Test such a leader only leaves, and the move is handled as one the speakers made."""
    home = make_home(
        "lossless_compressed" if state == "gets its track as a stream" else "lossless_uncompressed"
    )
    if state == "gets its track as a stream":
        _play_at_another_speed(home)
    else:
        home.play(KITCHEN_QUEUE, "own0", group_queue=False)
    if state == "leads a paused group made by hand":
        home.kitchen.group_controller._playback_status_data = cast(
            "Any", {**PLAYING, "playbackState": "PLAYBACK_STATE_PAUSED"}
        )
    elif state == "leads a group made by hand whose member plays in flow mode":
        monkeypatch.setattr(SonosPlayer, "flow_mode", property(lambda s: s is home.bathroom))

    await _step_out(home)

    home.apis[KITCHEN].groups.modify_group_members.assert_awaited_once_with(
        KITCHEN_GROUP, [], [KITCHEN]
    )
    for api in home.apis.values():
        api.groups.get_groups.assert_not_awaited()
    assert home.bathroom.cloud_queue_id is None
    # it tells of the move well before it reports its new grouping
    await asyncio.sleep(0)
    await home.settle()
    assert home.kitchen.cloud_queue_id is None
    if state == "gets its track as a stream":
        # the queue of a group player stops with the group
        assert home.commands(BATHROOM) == STOP
        home.queues.transfer_queue.assert_not_awaited()
    else:
        # the queue of the leader is transferred to the player that leads the group now
        home.queues.transfer_queue.assert_awaited_once_with(
            KITCHEN_QUEUE, f"pl_{BATHROOM}", auto_play=False
        )
        home.queues.move_playing_queue.assert_not_called()
        assert home.commands(BATHROOM) == []


async def test_a_leader_of_a_group_made_by_hand_steps_out_and_its_own_queue_moves_with_it(
    home: _Household,
) -> None:
    """Test the own queue has moved to the player of the member that leads when the leave returns."""
    item_id = f"{_play(home, 'own queue')}@{GENERATION}"
    window = await home.window(home.queue_path, item_id)
    kept = _kept(home.kitchen)

    await _step_out(home)

    home.queues.move_playing_queue.assert_called_once_with(KITCHEN_QUEUE, f"pl_{BATHROOM}")
    home.queues.transfer_queue.assert_not_awaited()
    assert home.queues.changing == set()
    assert home.kitchen._stepping_out is False
    assert home.kitchen.playback_state == PlaybackState.IDLE
    assert home.bathroom.playback_state == PlaybackState.PLAYING
    assert home.bathroom.group_members == [BATHROOM, STUDY]
    # no hand-over of a move the speakers made, and no report left to run
    assert home.tasks == []
    assert _kept(home.bathroom) == kept
    assert _kept(home.kitchen) == CLEAN
    assert _item_ids_of(await home.window(home.queue_path, item_id)) == _item_ids_of(window)
    assert home.commands(KITCHEN) == ["groups.modify_group_members"]
    assert home.commands(BATHROOM) == []
    assert home.commands(STUDY) == []


async def test_a_leader_that_moved_its_own_queue_leaves_its_answer_to_come(
    home: _Household, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the leave of a leader whose queue moved is not called off, and a failed answer logged."""
    _play(home, "own queue")
    home.leave_answer = asyncio.Event()
    leave = cast("AsyncMock", home.apis[KITCHEN].groups.modify_group_members)
    moves = leave.side_effect

    async def _late_failure(*args: object, **kwargs: object) -> None:
        await moves(*args, **kwargs)
        raise CommandTimeout("groups.modifyGroupMembers", 10)

    leave.side_effect = _late_failure

    with caplog.at_level(logging.DEBUG):
        async with asyncio.timeout(2):
            await _step_out(home)
        home.queues.move_playing_queue.assert_called_once_with(KITCHEN_QUEUE, f"pl_{BATHROOM}")
        assert "did not answer for leaving its group" not in caplog.text
        home.leave_answer.set()
        for _ in range(5):
            await asyncio.sleep(0)

    assert f"{KITCHEN} did not answer for leaving its group" in caplog.text
    assert home.kitchen._stepping_out is False


async def test_a_leader_that_moved_its_own_queue_returns_on_its_answer_while_it_names_its_group(
    home: _Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the answer of the leader ends the wait, while its connection still names the group."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    _play(home, "own queue")
    home.asked_too_early[KITCHEN] = 1000

    async with asyncio.timeout(2):
        await _step_out(home)

    home.queues.move_playing_queue.assert_called_once_with(KITCHEN_QUEUE, f"pl_{BATHROOM}")
    assert home.kitchen._stepping_out is False


@pytest.mark.parametrize("failure", ["no speaker reports the move", "a speaker that is not ours"])
async def test_a_queue_stays_where_it_is_when_no_member_is_known_to_lead_the_group(
    home: _Household,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    """Test the hand-over is given up on in time, and the queue is left with the old leader."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    monkeypatch.setattr(player_module, "MOVED_GROUP_TIMEOUT", 0.1)
    if failure == "no speaker reports the move":
        home.tells_of_move = False
        home.asked_too_early = dict.fromkeys(home.speakers, 1000)
    else:
        del home.speakers[BATHROOM]
    kept = _kept(home.kitchen)
    loop = asyncio.get_running_loop()

    with caplog.at_level(logging.WARNING):
        started = loop.time()
        await _step_out(home)
        elapsed = loop.time() - started

    assert elapsed < 1
    assert "could not be handed" in caplog.text
    assert _kept(home.kitchen) == kept
    assert home.kitchen._stepping_out is False


class _RealQueues:
    """The players of Kitchen and Bathroom, with their own queues on a real queue controller."""

    def __init__(self, home: _Household, *, study: bool = False) -> None:
        """
        Put the players and their queues in place: Kitchen's plays its first item in a session.

        :param home: The household, whose group plays nothing of these queues yet.
        :param study: Give Study a player and a queue as well.
        """
        self._loop = asyncio.get_running_loop()
        self._pending: dict[str, asyncio.TimerHandle] = {}
        # what the players published and the queues read, in order, with the moves
        self.log: list[tuple[str, ...]] = []
        mass = home.mass
        mass.closing = False
        config = mass.config
        config.get = MagicMock(side_effect=lambda _key, default=None: default)
        config.get_player_value = MagicMock(side_effect=lambda _pid, _key, default=None: default)
        config.get_protocol_value = MagicMock(side_effect=lambda _pid, _key, default=None: default)
        config.get_protocol_record = MagicMock(return_value=None)
        config.get_protocol_ids_of_player = MagicMock(return_value=[])
        config.get_primary_protocol_id = MagicMock(return_value=None)
        mass.streams.is_smart_fades_active.return_value = False
        mass.streams.base_url = "http://192.168.1.10:8097"
        players = use_player_registry(mass)
        players.signal_player_state_update.side_effect = self._published
        players.trigger_player_update.side_effect = self._trigger_update
        # the locks find the owner of each player among these players, as the server does
        players._players = home.player_locks._players
        _use_player_locks(players, home.player_locks)
        # a stop of a player reaches its speaker the way the players controller sends it
        players._get_reachable_player = MethodType(PlayerController._get_reachable_player, players)
        players._fake_pause_task_id = PlayerController._fake_pause_task_id
        players._handle_cmd_stop = AsyncMock(side_effect=self._stop_player)
        mass.signal_event.side_effect = self._signalled
        self.queues = queues = bare_queue_controller()
        queues.mass = mass
        queues.logger = logging.getLogger("test.sonos.player_queues")
        queues._queue_data = {}
        queues._smart_shuffle = MagicMock()
        queues._smart_shuffle.is_enabled.return_value = False
        queues._managed_pool = MagicMock()
        mass.player_queues = mass.streams.mass.player_queues = queues
        self.players: dict[str, Player] = {}
        self._attach(home.kitchen, KITCHEN_OWN, ["own0", "own1"])
        self._attach(home.bathroom, BATHROOM_OWN, ["bath0"])
        if study:
            self._attach(home.study, STUDY_OWN, ["study0"])
        kitchen_queue = queues._queue_data[KITCHEN_OWN]
        kitchen_queue.queue.active = True
        kitchen_queue.queue.state = PlaybackState.PLAYING
        kitchen_queue.session_id = "session"
        move = queues.move_playing_queue

        def _move(source_queue_id: str, target_queue_id: str) -> None:
            self.log.append(("move", source_queue_id, target_queue_id))
            move(source_queue_id, target_queue_id)
            self.log.append(("moved",))

        queues.move_playing_queue = _move  # type: ignore[method-assign]
        self.players[KITCHEN].set_active_mass_source(KITCHEN_OWN)

    def published(self, protocol_id: str) -> list[tuple[str, ...]]:
        """Return what the player of a speaker published, in order."""
        return [entry for entry in self.log if entry[:2] == ("player", protocol_id)]

    def queue_states(self, queue_id: str) -> list[tuple[str, ...]]:
        """Return what a queue read each time it was signalled or followed its player, in order."""
        return [entry for entry in self.log if entry[:2] == ("queue", queue_id)]

    def _attach(self, speaker: SonosPlayer, queue_id: str, item_ids: list[str]) -> None:
        """
        Give a speaker a player of its own, whose idle queue holds the given items.

        :param speaker: The speaker.
        :param queue_id: The id of the queue of its player.
        :param item_ids: The items of that queue, the first one current.
        """
        mass = self.queues.mass
        player_id = f"pl_{speaker.protocol_id}"
        player = Player(
            mass, player_id, PlayerConfig(values={}, provider="sonos", player_id=player_id)
        )
        # the speaker reports through its player
        del speaker.update_state
        # what a protocol is given when it is created
        speaker._cache = {}
        speaker._attr_supported_features = set()
        speaker._attr_static_group_members = []
        speaker._attr_device_info = DeviceInfo(model="Era 100", manufacturer="Sonos")
        speaker._attr_sound_mode_list = []
        speaker._attr_options = []
        speaker._extra_attributes = {}
        speaker._reported_mac = None
        speaker._on_detach_callbacks = []
        speaker._player = None
        player.add_protocol(speaker, ProtocolRole.NATIVE)
        speaker.set_player(player)
        mass.players._players[player_id] = player
        mass.players._protocols[speaker.protocol_id] = speaker
        player.set_initialized()
        self.players[speaker.protocol_id] = player
        self.queues._bind_queue_id(player_id, queue_id)
        items = [_own_item(item_id, queue_id) for item_id in item_ids]
        queue = PlayerQueue(
            queue_id=queue_id,
            active=False,
            display_name=player_id,
            available=True,
            items=len(items),
        )
        queue.current_index = 0
        queue.current_item = items[0]
        self.queues._queue_data[queue_id] = PlayerQueueData(queue=queue, items=items)

    async def _stop_player(self, player_id: str) -> None:
        """Stop a player as the players controller does, and record the queue it held then."""
        self.log.append(("stop", player_id, self.queues.queue_id_for(player_id)))
        await PlayerController._handle_cmd_stop(self.queues.mass.players, player_id)

    def _published(self, player: Player, changed_values: dict[str, Any], **_kwargs: object) -> None:
        """Record what a player published, and let its queue follow it as the controller does."""
        media = player.current_media
        self.log.append(
            (
                "player",
                player.own_protocol.protocol_id if player.own_protocol else player.player_id,
                str(player.playback_state),
                str(media.queue_item_id if media else None),
                str(player.active_source),
            )
        )
        self._debounce(
            f"queue_on_player_update_{player.player_id}",
            QUEUE_UPDATE_DEBOUNCE,
            partial(self._follow, player, changed_values),
        )

    def _follow(self, player: Player, changed_values: dict[str, Any]) -> None:
        """Let the queue of a player follow it, and record what the queue reads then."""
        self.queues.on_player_update(player, changed_values)
        if (queue := self.queues.get(self.queues.queue_id_for(player.player_id))) is not None:
            self._record(queue)

    def _trigger_update(self, player_id: str, *_args: object, **_kwargs: object) -> None:
        """Update a player shortly, as the players controller does when a queue changed."""
        if (player := self.queues.mass.players.get_player(player_id)) is None:
            return
        player.mark_state_dirty()
        self._debounce(
            f"player_update_state_{player_id}", PLAYER_UPDATE_DEBOUNCE, player.update_state
        )

    def _signalled(self, event: EventType, object_id: str | None = None, **kwargs: Any) -> None:
        """Record the state of a queue each time it is signalled."""
        if event == EventType.QUEUE_UPDATED and isinstance(
            queue := kwargs.get("data"), PlayerQueue
        ):
            self._record(queue)

    def _record(self, queue: PlayerQueue) -> None:
        item = queue.current_item
        self.log.append(
            ("queue", queue.queue_id, str(queue.state), str(item.queue_item_id if item else None))
        )

    def _debounce(self, task_id: str, delay: float, call: Callable[[], object]) -> None:
        if (handle := self._pending.pop(task_id, None)) is not None:
            handle.cancel()
        self._pending[task_id] = self._loop.call_later(delay, call)


async def test_an_own_queue_moves_to_the_player_of_the_new_leader_and_plays_on(
    home: _Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the own queue keeps its session and item at the player of the new leader, and back."""
    # the queues get the reports of their players while the hand-over waits for the role
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 2 * QUEUE_UPDATE_DEBOUNCE)
    real = _RealQueues(home)
    queues = real.queues
    home.play(KITCHEN_OWN, "own0", group_queue=False)
    await asyncio.sleep(1)
    real.log.clear()

    await _leave_and_report_the_role_late(home, KITCHEN, BATHROOM)
    await asyncio.sleep(1)

    _assert_plays_on(real, holder=BATHROOM, left=KITCHEN)
    assert queues.queue_id_for(f"pl_{KITCHEN}") == BATHROOM_OWN

    home.grouping = REJOINED
    await home.settle()
    home.moves[BATHROOM] = (BATHROOM_GROUP, MOVED_BACK, KITCHEN)
    real.log.clear()
    await _leave_and_report_the_role_late(home, BATHROOM, KITCHEN)
    await asyncio.sleep(1)

    _assert_plays_on(real, holder=KITCHEN, left=BATHROOM)
    assert queues.queue_id_for(f"pl_{BATHROOM}") == BATHROOM_OWN


async def test_an_own_queue_has_moved_when_its_leader_taken_out_in_music_assistant_returns(
    home: _Household,
) -> None:
    """Test the own queue plays on at the player of the new leader once the leave returns."""
    real = _RealQueues(home)
    queues = real.queues
    home.play(KITCHEN_OWN, "own0", group_queue=False)
    await asyncio.sleep(1)
    real.log.clear()

    await _step_out(home)

    assert queues.queue_id_for(f"pl_{BATHROOM}") == KITCHEN_OWN
    assert queues.queue_id_for(f"pl_{KITCHEN}") == BATHROOM_OWN
    assert not queues._queues_changing_hands
    moved = queues.queue_data(KITCHEN_OWN)
    assert (moved.queue.state, moved.session_id) == (PlaybackState.PLAYING, "session")
    assert moved.queue.current_item is not None
    assert moved.queue.current_item.queue_item_id == "own0"
    emptied = queues.queue_data(BATHROOM_OWN)
    assert (emptied.queue.state, emptied.queue.items, emptied.items) == (PlaybackState.IDLE, 0, [])
    playing = real.players[BATHROOM]
    assert (playing.playback_state, playing.active_source) == (PlaybackState.PLAYING, KITCHEN_OWN)
    assert real.players[KITCHEN].playback_state == PlaybackState.IDLE
    await asyncio.sleep(1)
    _assert_plays_on(real, holder=BATHROOM, left=KITCHEN)


async def _leave_and_report_the_role_late(home: _Household, leader: str, member: str) -> None:
    """
    Let a leader leave its group, whose member reads its new role only from its own groups event.

    :param home: The household.
    :param leader: The speaker that leaves.
    :param member: The member the speakers move the group to.
    """
    home.asked_too_early[member] = 1
    await home.leave(leader)
    # the hand-over asks the member for its role too early, and waits
    await _until(lambda: home.asked_too_early[member] == 0)
    await home.settle()


def _assert_plays_on(real: _RealQueues, *, holder: str, left: str) -> None:
    """
    Assert the own queue of Kitchen plays on at the player of one speaker, and the other is idle.

    :param real: The players and their queues.
    :param holder: The speaker whose player holds the queue.
    :param left: The speaker that left the group.
    """
    queues = real.queues
    assert queues.queue_id_for(f"pl_{holder}") == KITCHEN_OWN
    moved_at = real.log.index(("move", KITCHEN_OWN, queues.queue_id_for(f"pl_{left}")))
    # the speaker that left reports nothing until the queue moved, the other plays all the way
    assert not [x for x in real.log[:moved_at] if x[:2] == ("player", left)]
    assert {x[2] for x in real.published(holder)} == {"playing"}
    after_the_move = [x[3:] for x in real.log[moved_at:] if x[:2] == ("player", holder)]
    assert set(after_the_move) == {("own0", KITCHEN_OWN)}
    moved = queues.queue_data(KITCHEN_OWN)
    assert (moved.queue.state, moved.session_id) == (PlaybackState.PLAYING, "session")
    assert moved.queue.current_item is not None
    assert moved.queue.current_item.queue_item_id == "own0"
    emptied = queues.queue_data(queues.queue_id_for(f"pl_{left}"))
    assert (emptied.queue.state, emptied.queue.items, emptied.items) == (PlaybackState.IDLE, 0, [])
    assert {x[2] for x in real.queue_states(emptied.queue.queue_id)} == {"idle"}
    playing, idle = real.players[holder], real.players[left]
    assert (playing.playback_state, playing.active_source) == (PlaybackState.PLAYING, KITCHEN_OWN)
    assert playing.current_media is not None
    assert playing.current_media.queue_item_id == "own0"
    assert (idle.playback_state, idle.current_media) == (PlaybackState.IDLE, None)
    # the moved queue never went idle on its way
    assert {x[2] for x in real.queue_states(KITCHEN_OWN)} == {"playing"}


@pytest.mark.parametrize(
    ("holder", "command"),
    [
        (KITCHEN, "changes nothing"),
        (KITCHEN, "is given something else"),
        (KITCHEN, "stops the queue"),
        (BATHROOM, "changes nothing"),
        (BATHROOM, "is given something else"),
    ],
    ids=[
        "old leader, nothing",
        "old leader, given something else",
        "old leader, a stop",
        "new leader, nothing",
        "new leader, given something else",
    ],
)
async def test_an_own_queue_moves_only_once_a_command_on_either_player_is_done(
    home: _Household, monkeypatch: pytest.MonkeyPatch, holder: str, command: str
) -> None:
    """
    Test the move waits for a command that holds one of the two players, and decides after it.

    :param holder: The speaker whose player the command holds when the speakers move.
    :param command: What the command does before it lets go of the player, after the new leader
        confirmed its role: nothing, the first step of a load on that speaker (which marks it
        as given something else to play), or a stop of the queue that ends its session.
    """
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    real = _RealQueues(home)
    queues = real.queues
    home.play(KITCHEN_OWN, "own0", group_queue=False)
    await asyncio.sleep(1)
    real.log.clear()
    held, release = await _start_a_command_that_holds(home, real, holder, command)
    waits = record_lock_waits(home.player_locks)

    await home.leave()
    home.report_groups()
    await asyncio.sleep(1)
    assert home.bathroom.client.player.is_coordinator
    moved_while_held = ("move", KITCHEN_OWN, BATHROOM_OWN) in real.log
    held_back = home.kitchen._stepping_out
    release.set()
    await held
    await asyncio.gather(*home.tasks)

    if command == "changes nothing":
        _assert_plays_on(real, holder=BATHROOM, left=KITCHEN)
        assert all(home.commands(player_id) == [] for player_id in home.speakers)
    else:
        assert ("move", KITCHEN_OWN, BATHROOM_OWN) not in real.log
        assert queues.queue_id_for(f"pl_{KITCHEN}") == KITCHEN_OWN
        assert queues.queue_id_for(f"pl_{BATHROOM}") == BATHROOM_OWN
    if command == "is given something else":
        # the queues stay, and neither speaker is told to stop
        assert queues.queue_data(KITCHEN_OWN).session_id == "session"
        assert all(home.commands(player_id) == [] for player_id in home.speakers)
    elif command == "stops the queue":
        assert queues.queue_data(KITCHEN_OWN).session_id is None
        assert [x for x in real.log if x[0] == "stop"] == [("stop", f"pl_{KITCHEN}", KITCHEN_OWN)]
        assert home.commands(KITCHEN) == STOP
        # no queue drives what the new leader still plays
        assert home.commands(BATHROOM) == STOP
    assert not moved_while_held
    assert held_back
    # a command on the member holds the lock of its leader as well
    assert waits == [f"playback_pl_{KITCHEN}"]
    assert home.kitchen._stepping_out is False
    assert queues._queues_changing_hands == set()
    assert _holds_no_lock(home)


async def _start_a_command_that_holds(
    home: _Household, real: _RealQueues, holder: str, command: str
) -> tuple[asyncio.Future[None], asyncio.Event]:
    """
    Start a command that holds the player of a speaker until it is released.

    :param home: The household.
    :param real: The players and their queues.
    :param holder: The speaker whose player the command holds.
    :param command: What the command does before it lets go of the player: nothing, the first
        step of a load on that speaker, or a stop of the own queue of Kitchen.
    :return: The command, and the event that releases it.
    """
    holding, release = asyncio.Event(), asyncio.Event()
    if command == "stops the queue":
        stop_player = home.mass.players._handle_cmd_stop.side_effect

        async def _stop_late(player_id: str) -> None:
            holding.set()
            await release.wait()
            await stop_player(player_id)

        home.mass.players._handle_cmd_stop.side_effect = _stop_late
        held = asyncio.ensure_future(real.queues.stop(KITCHEN_OWN))
    else:

        async def _hold() -> None:
            async with home.mass.players.get_group_and_player_lock(f"pl_{holder}"):
                holding.set()
                await release.wait()
                if command == "is given something else":
                    # what play_media does first
                    home.speakers[holder].cloud_queue_item_generation += 1

        held = asyncio.ensure_future(_hold())
    await holding.wait()
    return held, release


async def test_a_command_on_either_player_runs_once_the_old_leader_reports_for_itself_again(
    home: _Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a command asked for during the move waits all through it, then runs on the new queue."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    real = _RealQueues(home)
    queues = real.queues
    home.play(KITCHEN_OWN, "own0", group_queue=False)
    await asyncio.sleep(1)
    real.log.clear()
    # Bathroom does not report the role yet, nor Kitchen that it left
    home.asked_too_early[BATHROOM] = home.asked_too_early[KITCHEN] = 1000
    await home.leave()
    # the hand-over holds both players by now, and waits for the role
    await _until(lambda: home.asked_too_early[BATHROOM] < 1000)
    waits = record_lock_waits(home.player_locks)
    # a stop of each queue, asked for its player: the one of Kitchen and the one of Bathroom
    stops = [
        asyncio.ensure_future(queues.stop(queue_id)) for queue_id in (KITCHEN_OWN, BATHROOM_OWN)
    ]
    await asyncio.sleep(0.5)
    # Bathroom still follows Kitchen, so both wait for the player of Kitchen
    assert waits == [f"playback_pl_{KITCHEN}"] * 2
    assert _both_players_locked(home)

    home.asked_too_early[BATHROOM] = 0
    await _until(lambda: ("moved",) in real.log)
    await asyncio.sleep(0.5)
    # Bathroom leads itself by now, and Kitchen still reports nothing
    assert home.player_locks._playback_owner_id(f"pl_{BATHROOM}") == f"pl_{BATHROOM}"
    held_back = home.kitchen._stepping_out
    assert [x for x in real.log if x[0] == "stop"] == []
    assert _both_players_locked(home)

    home.asked_too_early[KITCHEN] = 0
    await asyncio.gather(*stops)
    await asyncio.gather(*home.tasks)

    assert held_back
    assert home.kitchen._stepping_out is False
    stopped = [x for x in real.log[real.log.index(("moved",)) :] if x[0] == "stop"]
    assert sorted(stopped) == sorted(
        [("stop", f"pl_{KITCHEN}", BATHROOM_OWN), ("stop", f"pl_{BATHROOM}", KITCHEN_OWN)]
    )
    assert queues.queue_id_for(f"pl_{BATHROOM}") == KITCHEN_OWN
    assert queues.queue_data(KITCHEN_OWN).session_id is None
    # Kitchen stands alone and plays nothing, so its stop has nothing to send it
    assert home.commands(KITCHEN) == []
    assert home.commands(BATHROOM) == STOP
    assert _holds_no_lock(home)


def _use_step_timers(home: _Household) -> None:
    """Give the household the timers of the server, which a step within a queue waits on."""
    mass = home.mass
    mass._tracked_timers = {}
    mass.loop = asyncio.get_running_loop()
    mass.verify_event_loop_thread = MagicMock()
    mass.get_task = MagicMock(return_value=None)
    mass.call_later = MethodType(MusicAssistant.call_later, mass)
    mass.cancel_timer = MethodType(MusicAssistant.cancel_timer, mass)


async def test_a_step_asked_for_before_the_move_keeps_the_own_queue_with_the_old_leader(
    home: _Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a next that has yet to play its item keeps the queue here, and plays its item here."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    real = _RealQueues(home)
    queues = real.queues
    _use_step_timers(home)
    play_media = home.mass.players.play_media = AsyncMock()
    queues._load_start_item = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda queue_id, _data, index, *_args: (index, queues.get_item(queue_id, index))
    )
    home.play(KITCHEN_OWN, "own0", group_queue=False)
    await asyncio.sleep(1)
    real.log.clear()
    # another step came right before it, so this one waits for a further one before it plays
    queues.queue_data(KITCHEN_OWN).last_step_time = time.monotonic()

    await queues.next(KITCHEN_OWN)
    await home.leave()
    home.report_groups()
    await _until(lambda: not home.kitchen._stepping_out)

    # the hand-over is done before the step plays its item
    assert queues.queue_data(KITCHEN_OWN).transitioning
    play_media.assert_not_awaited()
    await asyncio.sleep(1)
    await asyncio.gather(*home.tasks)

    assert ("move", KITCHEN_OWN, BATHROOM_OWN) not in real.log
    assert queues.queue_id_for(f"pl_{KITCHEN}") == KITCHEN_OWN
    play_media.assert_awaited_once()
    assert play_media.await_args is not None
    player_id, media = play_media.await_args.args
    assert (player_id, media.queue_item_id) == (f"pl_{KITCHEN}", "own1")
    assert not queues.queue_data(KITCHEN_OWN).transitioning
    # the new leader plays the copy on
    assert all(home.commands(player_id) == [] for player_id in home.speakers)
    assert _holds_no_lock(home)


async def test_a_step_asked_for_during_the_move_runs_on_the_queue_left_with_the_old_leader(
    home: _Household, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a next asked for while the queue moves waits for it, and reaches nothing that plays."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    real = _RealQueues(home)
    queues = real.queues
    _use_step_timers(home)
    play_media = home.mass.players.play_media = AsyncMock()
    queues._load_start_item = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda queue_id, _data, index, *_args: (index, queues.get_item(queue_id, index))
    )
    home.play(KITCHEN_OWN, "own0", group_queue=False)
    await asyncio.sleep(1)
    real.log.clear()
    # Bathroom does not report the role yet
    home.asked_too_early[BATHROOM] = 1000
    await home.leave()
    await _until(lambda: home.asked_too_early[BATHROOM] < 1000)

    step = asyncio.ensure_future(queues.next(KITCHEN_OWN))
    await asyncio.sleep(0.5)
    assert not step.done()
    home.asked_too_early[BATHROOM] = 0
    await asyncio.gather(step, *home.tasks)
    await asyncio.sleep(2)

    _assert_plays_on(real, holder=BATHROOM, left=KITCHEN)
    # the step ran on the emptied queue of the player of Kitchen, which has no item to go to
    assert "has no current index" in caplog.text
    for queue_id in (KITCHEN_OWN, BATHROOM_OWN):
        assert not queues.queue_data(queue_id).transitioning
    play_media.assert_not_awaited()
    assert all(home.commands(player_id) == [] for player_id in home.speakers)
    assert _holds_no_lock(home)


def _pause_as_the_players_controller(home: _Household) -> None:
    """Let a pause of a player go the way the players controller handles it."""
    players = home.mass.players
    for name in (
        "_handle_cmd_pause",
        "_get_control_target",
        "_stop_player_or_its_queue",
        "get_active_queue",
        "queue_id_for_source",
        "_handle_fake_pause",
        "_schedule_fake_pause_end",
    ):
        setattr(players, name, MethodType(getattr(PlayerController, name), players))
    players._get_active_audio_source = MagicMock(return_value=None)


async def test_a_queue_paused_while_the_new_leader_takes_its_role_stays_paused_on_the_old_leader(
    home: _Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a pause while the new leader takes its role keeps the queue, paused, where it was."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    real = _RealQueues(home)
    queues = real.queues
    _pause_as_the_players_controller(home)
    home.play(KITCHEN_OWN, "own0", group_queue=False)
    await asyncio.sleep(1)
    real.log.clear()
    # Bathroom does not report the role yet
    home.asked_too_early[BATHROOM] = 1000
    await home.leave()
    await _until(lambda: home.asked_too_early[BATHROOM] < 1000)
    paused_at = queues.queue_data(KITCHEN_OWN).queue.corrected_elapsed_time

    pause = asyncio.ensure_future(queues.pause(KITCHEN_OWN))
    await asyncio.sleep(0.5)
    # Kitchen has handed its cloud queue over, so its pause is a stop of its queue, which waits
    assert home.kitchen.stops_on_pause
    assert not pause.done()
    home.asked_too_early[BATHROOM] = 0
    await asyncio.gather(pause, *home.tasks)
    await asyncio.sleep(1)

    assert ("move", KITCHEN_OWN, BATHROOM_OWN) not in real.log
    assert queues.queue_id_for(f"pl_{KITCHEN}") == KITCHEN_OWN
    assert queues.queue_id_for(f"pl_{BATHROOM}") == BATHROOM_OWN
    # no queue drives what Bathroom still played
    assert home.commands(BATHROOM) == STOP
    # the stop that stands in for the pause of Kitchen, which can not pause what it plays
    assert home.commands(KITCHEN) == STOP
    paused = queues.queue_data(KITCHEN_OWN)
    assert (paused.queue.state, paused.halted_by_command, paused.session_id) == (
        PlaybackState.PAUSED,
        True,
        None,
    )
    assert paused.queue.resume_pos == pytest.approx(paused_at, abs=1)
    assert [item.queue_item_id for item in paused.items] == ["own0", "own1"]
    assert paused.queue.current_index == 0
    kitchen = real.players[KITCHEN]
    assert (kitchen.fake_paused, kitchen.playback_state, kitchen.active_source) == (
        True,
        PlaybackState.PAUSED,
        KITCHEN_OWN,
    )
    assert home.kitchen.client.player.group_members == [KITCHEN]
    assert home.kitchen._stepping_out is False
    assert queues._queues_changing_hands == set()
    assert _holds_no_lock(home)

    # Bathroom reports that it stopped
    home.bathroom.group_controller._playback_status_data = cast("Any", IDLE)
    home.bathroom.on_player_event(None)
    await asyncio.sleep(1)

    assert queues.queue_data(BATHROOM_OWN).queue.state == PlaybackState.IDLE
    assert queues.queue_data(KITCHEN_OWN).queue.state == PlaybackState.PAUSED
    for queue_id in (KITCHEN_OWN, BATHROOM_OWN):
        data = queues.queue_data(queue_id)
        assert data.queue.state != PlaybackState.PLAYING or not data.halted_by_command


# the players the removal of Kitchen in Music Assistant locks: Kitchen and each member that stays
REMOVAL = [f"pl_{speaker}" for speaker in (KITCHEN, BATHROOM, STUDY)]
REMOVAL_LOCKS = {f"playback_{player_id}" for player_id in REMOVAL}


def _held_by_this_task(home: _Household) -> set[str]:
    """Return the keys of the playback locks the running task holds."""
    task = asyncio.current_task()
    assert task is not None
    return set(home.player_locks._task_held_locks.get(task, set()))


def _locked_keys(home: _Household) -> set[str]:
    """Return the keys of the playback locks any command holds."""
    return {key for key, lock in home.player_locks._player_command_locks.items() if lock.locked()}


@pytest.mark.parametrize("picked", [BATHROOM, STUDY], ids=["Bathroom", "Study"])
async def test_an_own_queue_moves_under_the_locks_of_the_removal_of_its_leader(
    home: _Household, picked: str
) -> None:
    """
    Test the leader taken out in Music Assistant moves its own queue under the locks held for it.

    The removal holds the players of Kitchen and of both members while Kitchen steps out, and
    the speakers pick either member to lead on.

    :param picked: The member the speakers pick.
    """
    if picked == STUDY:
        moved_to_study = _groups(
            (STUDY_GROUP, STUDY, [STUDY, BATHROOM]), (KITCHEN_ALONE, KITCHEN, [KITCHEN])
        )
        home.moves[KITCHEN] = (KITCHEN_GROUP, moved_to_study, STUDY)
    real = _RealQueues(home, study=True)
    queues = real.queues
    home.play(KITCHEN_OWN, "own0", group_queue=False)
    await asyncio.sleep(1)
    real.log.clear()
    waits = record_lock_waits(home.player_locks)

    async with home.player_locks.get_playback_locks(*REMOVAL):
        await _step_out(home)
        holder = queues.player_id_for(KITCHEN_OWN)
        held, locked = _held_by_this_task(home), _locked_keys(home)

    assert waits == []
    assert holder == f"pl_{picked}"
    assert held == locked == REMOVAL_LOCKS
    assert home.kitchen._stepping_out is False
    assert queues._queues_changing_hands == set()
    assert _holds_no_lock(home)
    await asyncio.sleep(1)
    _assert_plays_on(real, holder=picked, left=KITCHEN)


async def test_a_removal_given_up_while_the_new_leader_takes_its_role_holds_only_its_own_locks(
    home: _Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a removal cancelled during the move of the own queue leaves both queues where they are."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    real = _RealQueues(home, study=True)
    queues = real.queues
    home.play(KITCHEN_OWN, "own0", group_queue=False)
    await asyncio.sleep(1)
    real.log.clear()
    # Bathroom does not report the role
    home.asked_too_early[BATHROOM] = 1000
    left: list[tuple[object, ...]] = []

    async def _remove_kitchen() -> None:
        async with home.player_locks.get_playback_locks(*REMOVAL):
            try:
                await _step_out(home)
            finally:
                left.append(
                    (
                        _held_by_this_task(home),
                        _locked_keys(home),
                        set(queues._queues_changing_hands),
                        home.kitchen._stepping_out,
                    )
                )

    removal = asyncio.ensure_future(_remove_kitchen())
    await _until(lambda: home.asked_too_early[BATHROOM] < 1000)
    await asyncio.sleep(0.5)
    # the move holds both queues while it waits for the role
    assert queues._queues_changing_hands == {KITCHEN_OWN, BATHROOM_OWN}
    removal.cancel()
    with pytest.raises(asyncio.CancelledError):
        await removal

    assert left == [(REMOVAL_LOCKS, REMOVAL_LOCKS, set(), False)]
    assert ("move", KITCHEN_OWN, BATHROOM_OWN) not in real.log
    assert queues.queue_id_for(f"pl_{KITCHEN}") == KITCHEN_OWN
    assert queues.queue_id_for(f"pl_{BATHROOM}") == BATHROOM_OWN
    assert _holds_no_lock(home)


async def test_a_queue_paused_while_its_leader_is_removed_stays_and_the_new_leader_stops(
    home: _Household, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a pause while Kitchen is taken out keeps its queue there, and waits for the removal."""
    monkeypatch.setattr(player_module, "GROUPS_POLL_INTERVAL", 0.01, raising=False)
    real = _RealQueues(home, study=True)
    queues = real.queues
    _pause_as_the_players_controller(home)
    home.play(KITCHEN_OWN, "own0", group_queue=False)
    await asyncio.sleep(1)
    real.log.clear()
    # Bathroom does not report the role yet
    home.asked_too_early[BATHROOM] = 1000
    removed, release = asyncio.Event(), asyncio.Event()

    async def _remove_kitchen() -> str | None:
        async with home.player_locks.get_playback_locks(*REMOVAL):
            await _step_out(home)
            removed.set()
            # the removal goes on under its locks with what it finds here
            await release.wait()
            return queues.player_id_for(KITCHEN_OWN)

    removal = asyncio.ensure_future(_remove_kitchen())
    await _until(lambda: home.asked_too_early[BATHROOM] < 1000)
    waits = record_lock_waits(home.player_locks)
    pause = asyncio.ensure_future(queues.pause(KITCHEN_OWN))
    await asyncio.sleep(0.5)
    home.asked_too_early[BATHROOM] = 0
    await _until(removed.is_set)
    await asyncio.sleep(1)

    assert ("move", KITCHEN_OWN, BATHROOM_OWN) not in real.log
    # the stop that stands in for the pause of Kitchen waits for the removal
    assert not pause.done()
    assert waits == [f"playback_pl_{KITCHEN}"]
    paused = queues.queue_data(KITCHEN_OWN)
    assert (paused.halted_by_command, paused.session_id) == (True, "session")
    # no queue drives what Bathroom still played
    assert home.commands(BATHROOM) == STOP
    assert home.commands(KITCHEN) == ["groups.modify_group_members"]
    assert home.kitchen._stepping_out is False
    assert queues._queues_changing_hands == set()

    release.set()
    holder = await removal
    await asyncio.gather(pause, *home.tasks)

    assert holder == f"pl_{KITCHEN}"
    assert home.commands(KITCHEN) == ["groups.modify_group_members", *STOP]
    assert _holds_no_lock(home)
