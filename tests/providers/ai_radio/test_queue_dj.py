"""Unit tests for the AI Radio sticky queue DJ state."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Callable, Coroutine
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from music_assistant_models.enums import EventType, ImageType, MediaType, PlaybackState
from music_assistant_models.errors import (
    InsufficientPermissions,
    InvalidCommand,
    InvalidDataError,
    MusicAssistantError,
)
from music_assistant_models.event import MassEvent
from music_assistant_models.media_items import MediaItemImage

from music_assistant.constants import PlaybackMethod
from music_assistant.controllers.player_queues.helpers import committed_index
from music_assistant.providers.ai_radio import queue_dj
from music_assistant.providers.ai_radio.constants import (
    ATTR_AIRED_AT,
    ATTR_GAP_NEXT_ID,
    ATTR_HOST_ID,
    ATTR_QUEUE_DJ,
    ATTR_SECTION_IDS,
    ATTR_SESSION_ID,
    ATTR_SLOT_WHEN,
    EVENT_QUEUE_DJ_UPDATED,
    RENDER_COOLDOWN_SECONDS,
)
from music_assistant.providers.ai_radio.media import AIRadioMediaMixin
from music_assistant.providers.ai_radio.models import PlannedSection
from music_assistant.providers.ai_radio.queue_dj import AIRadioQueueDJMixin
from music_assistant.providers.ai_radio.runtime import AIRadioRuntimeMixin
from music_assistant.providers.ai_radio.storage import AIRadioStorageMixin
from tests.common import UnlinkedQueueIds, bind_queue_id, use_queue_id_binding

from .events import ProviderEventRecorder
from .playback import playback_protocol, queue_controller, sync_group

if TYPE_CHECKING:
    from music_assistant_models.player_queue import PlayerQueue

    from music_assistant.models.player_protocol import PlayerProtocol

STRINGS_FILE = Path(__file__).parents[3] / "music_assistant/providers/ai_radio/strings.json"


class FakeQueue:
    """Minimal PlayerQueue stand-in."""

    def __init__(
        self,
        queue_id: str,
        current_index: int | None,
        index_in_buffer: int | None,
        sources: list[Any] | None = None,
        ended: bool = False,
    ) -> None:
        """Initialize the fake queue with its playback pointers."""
        self.queue_id = queue_id
        self.current_index = current_index
        self.index_in_buffer = index_in_buffer
        self.sources = sources or []
        self.ended = ended
        self.state = PlaybackState.IDLE
        self.current_item: FakeQueueItem | None = None
        self.corrected_elapsed_time = 0.0


class FakeQueueItem:
    """Minimal QueueItem stand-in."""

    _counter = 0

    def __init__(
        self, name: str, duration: int | None = 200, extra: dict[str, Any] | None = None
    ) -> None:
        """Initialize the fake queue item with a unique id."""
        FakeQueueItem._counter += 1
        self.queue_item_id = f"qi{FakeQueueItem._counter}"
        # mirrors the insert order a real queue restores when it is un-shuffled
        self.sort_index = FakeQueueItem._counter
        self.name = name
        self.duration = duration
        self.media_item = None
        self.extra_attributes: dict[str, Any] = dict(extra or {})


class FakePlayerQueues(UnlinkedQueueIds):
    """Minimal PlayerQueues controller stand-in."""

    def __init__(self, queue: FakeQueue, items: list[FakeQueueItem]) -> None:
        """Initialize with one queue and its items."""
        self._queue = queue
        self._items = items
        # what each update_items call added, as (items, index), and what it dropped. the real
        # controller only ever replaces the whole list, so both are derived from the diff
        self.loads: list[tuple[list[Any], int]] = []
        self.deleted: list[str] = []
        self.update_calls = 0
        # stands in for the QUEUE_ITEMS_UPDATED event a real update_items emits
        self.on_items_updated: Callable[[], None] | None = None
        # the playback method check, which refuses nothing unless a test judges by a protocol
        self.check_playback_method: Callable[..., None] = lambda *_args: None
        # (queue_id, items_changed) per signal_update call
        self.signals: list[tuple[str, bool]] = []

    def committed_index(self, queue_id: str) -> int | None:
        """Return the highest queue index the player holds."""
        return committed_index(cast("PlayerQueue", self._queue), next_item_replaceable=False)

    def get(self, queue_id: str) -> FakeQueue | None:
        """Return the queue when the id matches."""
        return self._queue if queue_id == self._queue.queue_id else None

    def items(self, queue_id: str, limit: int = 500, offset: int = 0) -> list[Any]:
        """Return one page of queue items."""
        return self._items[offset : offset + limit]

    def signal_update(self, queue_id: str, items_changed: bool = False) -> None:
        """Record the update signal."""
        self.signals.append((queue_id, items_changed))

    def update_items(self, queue_id: str, queue_items: list[Any]) -> None:
        """Replace the queue items with the given list."""
        self.update_calls += 1
        previous_ids = {item.queue_item_id for item in self._items}
        current_ids = {item.queue_item_id for item in queue_items}
        self.deleted.extend(
            item.queue_item_id for item in self._items if item.queue_item_id not in current_ids
        )
        self.loads.extend(
            ([item], index)
            for index, item in enumerate(queue_items)
            if item.queue_item_id not in previous_ids
        )
        self._items = queue_items
        if self.on_items_updated is not None:
            self.on_items_updated()


class FakeMass:
    """Minimal MusicAssistant stand-in for the queue DJ mixin."""

    def __init__(self, player_queues: FakePlayerQueues) -> None:
        """Initialize with the fake player queues controller."""
        self.player_queues = player_queues
        self.tasks: list[asyncio.Task[Any]] = []
        self._tasks_by_id: dict[str, asyncio.Task[Any]] = {}
        self.timers: list[tuple[float, Callable[..., Any], tuple[Any, ...], str | None]] = []
        # (queue_id, required) for every boundary-mix requirement the DJ placed or released
        self.boundary_mix_calls: list[tuple[str, bool]] = []
        # the players the DJ asked to keep
        self.kept_players: list[str] = []
        self.players = SimpleNamespace(keep_player=self.kept_players.append)
        self.streams = SimpleNamespace(
            set_boundary_mix_required=lambda queue_id, _owner, required: (
                self.boundary_mix_calls.append((queue_id, required))
            )
        )

    def create_task(
        self, target: Coroutine[Any, Any, Any], task_id: str | None = None
    ) -> asyncio.Task[Any]:
        """Run the given coroutine as a task, deduplicating on task id like mass does."""
        if task_id and (existing := self._tasks_by_id.get(task_id)) and not existing.done():
            target.close()
            return existing
        task = asyncio.ensure_future(target)
        self.tasks.append(task)
        if task_id:
            self._tasks_by_id[task_id] = task
        return task

    def call_later(
        self, delay: float, target: Callable[..., Any], *args: Any, task_id: str | None = None
    ) -> None:
        """Record the delayed call instead of scheduling it."""
        self.timers.append((delay, target, args, task_id))

    def subscribe(self, *args: Any, **kwargs: Any) -> Any:
        """Return a no-op unsubscribe callback."""
        return lambda: None


class StubConfig:
    """Minimal ProviderConfig stand-in exposing get_value."""

    def get_value(self, key: str, default: Any = None) -> Any:
        """Return the default for every config key."""
        return default


class DummyQueueDJ(
    ProviderEventRecorder, AIRadioQueueDJMixin, AIRadioStorageMixin, AIRadioMediaMixin
):
    """Minimal harness for queue DJ state tests."""

    instance_id = "ai_radio_test"

    def __init__(self, tmp_path: Path) -> None:
        """Initialize dummy mixin state."""
        self.logger = logging.getLogger(__name__)
        self._hosts: dict[str, dict[str, Any]] = {
            "rick": {"id": "rick", "name": "Rick", "instructions": "x", "tts_engine": ""},
        }
        self._stations: dict[str, dict[str, Any]] = {}
        self._sections: dict[str, dict[str, Any]] = {}
        self._armed_show_queues: dict[str, str] = {}
        self._show_library_ids: dict[str, str] = {}
        self._dj_queues: dict[str, Any] = {}
        self._dj_file = tmp_path / "queue_dj.json"
        self._dj_lock = asyncio.Lock()
        self._unloading = False
        self.rendered_ahead: list[str] = []
        # the disable path reaches the real clip cleanup, which needs a queue layer;
        # this one holds no queue at all, so cleanup finds nothing to do
        # the mixin declares `mass: MusicAssistant`; a fake stands in for tests, so its own
        # attributes (not MusicAssistant's) are what callers here actually see
        self.mass: FakeMass = FakeMass(  # type: ignore[assignment]
            FakePlayerQueues(FakeQueue("other-queue", None, None), [])
        )

    def _schedule_replan(self, queue_id: str) -> None:
        """Record replan requests instead of running them."""
        self.replanned = getattr(self, "replanned", [])
        self.replanned.append(queue_id)

    def _render_ahead(self, queue_id: str) -> None:
        """Record render-ahead requests instead of rendering."""
        self.rendered_ahead.append(queue_id)


def _dj_harness(tmp_path: Path) -> DummyQueueDJ:
    """Build a queue DJ harness with a morning_show station bound to host amy."""
    dj = DummyQueueDJ(tmp_path)
    dj._hosts["amy"] = {"id": "amy", "name": "Amy", "instructions": "x", "tts_engine": ""}
    dj._stations["morning_show"] = {"id": "morning_show", "host_id": "amy"}
    return dj


def _player_removed(queue_id: str) -> MassEvent:
    """Build the PLAYER_REMOVED event of the player of a queue."""
    return MassEvent(EventType.PLAYER_REMOVED, queue_id)


def _fake_queue_with_sources(dj: DummyQueueDJ, queue_id: str, source_uris: list[str]) -> FakeQueue:
    """Register a fake queue exposing the given source uris on the harness's player_queues."""
    sources = [SimpleNamespace(uri=uri) for uri in source_uris]
    queue = FakeQueue(queue_id, None, None, sources=sources)
    dj.mass.player_queues._queue = queue
    return queue


class ReplanQueueDJ(
    ProviderEventRecorder,
    AIRadioRuntimeMixin,
    AIRadioQueueDJMixin,
    AIRadioStorageMixin,
    AIRadioMediaMixin,
):
    """Harness combining the queue DJ mixin with the real planner and clip builder."""

    instance_id = "ai_radio_test"
    domain = "ai_radio"

    def __init__(
        self,
        tmp_path: Path,
        queue: FakeQueue,
        items: list[FakeQueueItem],
        host: dict[str, Any],
    ) -> None:
        """Initialize the harness around one fake queue."""
        self.logger = logging.getLogger(__name__)
        self.config = cast("Any", StubConfig())
        self._sections = {_transition_section()["id"]: _transition_section()}
        self._hosts: dict[str, dict[str, Any]] = {host["id"]: host}
        self._stations: dict[str, dict[str, Any]] = {}
        self._armed_show_queues: dict[str, str] = {}
        self._show_library_ids: dict[str, str] = {}
        self._dj_queues: dict[str, Any] = {}
        self._dj_file = tmp_path / "queue_dj.json"
        self._dj_lock = asyncio.Lock()
        self._unloading = False
        self.player_queues = FakePlayerQueues(queue, items)
        # see DummyQueueDJ.__init__ for why this needs its own annotation
        self.mass: FakeMass = FakeMass(self.player_queues)  # type: ignore[assignment]

    def _render_ahead(self, queue_id: str) -> None:
        """Skip rendering ahead, which these tests do not exercise."""


def _transition_section() -> dict[str, Any]:
    """Return the single shared section used by the queue DJ test hosts."""
    return {
        "id": "Song_Transition",
        "name": "Song Transition",
        "type": "ai_text",
        "web_search": "disabled",
        "prompt": "From <prev_songinfo> to <next_songinfo>",
        "constraints": {"max_chars": 200},
    }


def _must_host() -> dict[str, Any]:
    """Return a host that always plans a section between songs."""
    return {
        "id": "rick",
        "name": "Rick",
        "instructions": "keep it short",
        "tts_engine": "",
        "section_ids": ["Song_Transition"],
        "section_order": [{"when": "between_songs", "flow": [{"MUST": "Song_Transition"}]}],
        "merge_section_id": "",
    }


def _optional_host(min_gap_songs: int) -> dict[str, Any]:
    """Return a host whose section is certain to fire but guarded by a song gap."""
    host = _must_host()
    host["section_order"] = [
        {
            "when": "between_songs",
            "flow": [
                {
                    "OPTIONAL": {
                        "section": "Song_Transition",
                        "chance": 1.0,
                        "guards": {"min_gap_songs": min_gap_songs},
                    }
                }
            ],
        }
    ]
    return host


def _hourly_sections() -> list[dict[str, Any]]:
    """Return two once-per-hour sections plus the ai_meta section that merges them."""
    return [
        {
            "id": "Weather",
            "name": "Weather",
            "type": "ai_text",
            "web_search": "disabled",
            "prompt": "Give the forecast",
            "constraints": {"max_chars": 200},
        },
        {
            "id": "News",
            "name": "News",
            "type": "ai_text",
            "web_search": "disabled",
            "prompt": "Give the headlines",
            "constraints": {"max_chars": 200},
        },
        {
            "id": "Smoother",
            "name": "Between Songs Mix",
            "type": "ai_meta",
            "prompt": "Combine these: <section_drafts>",
        },
    ]


def _hourly_host() -> dict[str, Any]:
    """Return a host whose two hourly sections merge into a single clip per gap."""
    host = _must_host()
    host["section_ids"] = ["Weather", "News", "Smoother"]
    host["section_order"] = [
        {
            "when": "between_songs",
            "flow": [
                {
                    "OPTIONAL": {
                        "section": "Weather",
                        "chance": 1.0,
                        "guards": {"min_gap_minutes": 60},
                    }
                },
                {
                    "OPTIONAL": {
                        "section": "News",
                        "chance": 1.0,
                        "guards": {"min_gap_minutes": 60},
                    },
                },
            ],
        }
    ]
    host["merge_section_id"] = "Smoother"
    return host


def _track(index: int) -> FakeQueueItem:
    """Return a fake music queue item."""
    return FakeQueueItem(f"Artist {index} - Song {index}")


def _dj_clip(gap_next_id: str, session_id: str) -> FakeQueueItem:
    """Return a fake DJ clip queue item announcing the given track."""
    return FakeQueueItem(
        "Song Transition",
        duration=30,
        extra={
            ATTR_QUEUE_DJ: True,
            ATTR_GAP_NEXT_ID: gap_next_id,
            ATTR_SESSION_ID: session_id,
            ATTR_SECTION_IDS: "Song_Transition",
            ATTR_SLOT_WHEN: "between_songs",
        },
    )


def _make_replan_dj(
    tmp_path: Path,
    items: list[FakeQueueItem],
    current_index: int | None = 0,
    index_in_buffer: int | None = 0,
    host: dict[str, Any] | None = None,
) -> ReplanQueueDJ:
    """Build an armed replan harness around the given queue items."""
    queue = FakeQueue("queue-1", current_index, index_in_buffer)
    dummy = ReplanQueueDJ(tmp_path, queue, items, host or _must_host())
    # set_queue_dj marks a state plannable once its clip cleanup ran, and these harnesses
    # start from a queue whose switch already settled
    dummy._arm_dj_state("queue-1", "rick").ready = True
    return dummy


async def test_set_queue_dj_enables_and_persists(tmp_path: Path) -> None:
    """Arm a queue DJ, persist it, and reload it into a fresh instance."""
    dummy = DummyQueueDJ(tmp_path)
    mapping = await dummy.set_queue_dj("queue-1", "rick")
    assert mapping == {"queue-1": {"host_id": "rick", "station_id": ""}}
    assert dummy._dj_queues["queue-1"].host_id == "rick"
    assert dummy._dj_queues["queue-1"].dj_session_id
    assert dummy._dj_queues["queue-1"].ready is True
    assert dummy.replanned == ["queue-1"]
    assert dummy.mass.kept_players == ["queue-1"]
    assert dummy._dj_file.exists()

    fresh = DummyQueueDJ(tmp_path)
    await fresh._load_queue_dj()
    assert fresh._dj_queues["queue-1"].host_id == "rick"
    # nothing has to be cleaned up before a boot arm, so it may plan on the first event
    assert fresh._dj_queues["queue-1"].ready is True


async def test_set_queue_dj_rejects_unknown_host(tmp_path: Path) -> None:
    """Reject arming a queue DJ with an unknown host id."""
    dummy = DummyQueueDJ(tmp_path)
    with pytest.raises(InvalidDataError):
        await dummy.set_queue_dj("queue-1", "nobody")


async def test_set_queue_dj_none_disables(tmp_path: Path) -> None:
    """Disable an armed queue DJ by passing host_id=None."""
    dummy = DummyQueueDJ(tmp_path)
    await dummy.set_queue_dj("queue-1", "rick")
    mapping = await dummy.set_queue_dj("queue-1", None)
    assert mapping == {}
    assert dummy._dj_queues == {}


async def test_status_returns_mapping(tmp_path: Path) -> None:
    """Return the queue-to-host mapping for an armed queue DJ."""
    dummy = DummyQueueDJ(tmp_path)
    await dummy.set_queue_dj("queue-1", "rick")
    assert await dummy.get_queue_dj_status() == {"queue-1": {"host_id": "rick", "station_id": ""}}


def _linked_dj(tmp_path: Path) -> DummyQueueDJ:
    """Build a queue DJ harness whose queues get ids of their own as on a server that does that."""
    dj = DummyQueueDJ(tmp_path)
    queues = dj.mass.player_queues
    use_queue_id_binding(queues)
    # no player has a stored config
    cast("Any", queues).mass = SimpleNamespace(config=SimpleNamespace(get=lambda *_args: None))
    return dj


def _store_queue_djs(dj: DummyQueueDJ, content: Any) -> None:
    """
    Write the stored DJ assignments.

    :param dj: The harness whose file to write.
    :param content: The assignments by key, or the whole file as text.
    """
    if not isinstance(content, str):
        content = json.dumps({"version": 1, "queues": content})
    dj._dj_file.write_text(content)


def _stored_queue_djs(dj: DummyQueueDJ) -> dict[str, Any]:
    """Return the stored DJ assignments of a harness, by key."""
    queues: dict[str, Any] = json.loads(dj._dj_file.read_text())["queues"]
    return queues


async def test_a_dj_stored_under_the_id_of_a_player_moves_to_its_queue(tmp_path: Path) -> None:
    """The first event of a queue that got its id moves the DJ stored under its player to it."""
    dj = _linked_dj(tmp_path)
    _store_queue_djs(dj, {"living": {"host_id": "rick", "show_last_track_id": "track-1"}})
    await dj._load_queue_dj()
    queue_id = bind_queue_id(dj.mass.player_queues, "living")

    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_UPDATED, queue_id))

    state = dj._dj_queues[queue_id]
    assert list(dj._dj_queues) == [queue_id]
    assert state.queue_id == queue_id
    assert (state.host_id, state.show_last_track_id) == ("rick", "track-1")
    assert list(_stored_queue_djs(dj)) == [queue_id]
    assert dj.replanned == [queue_id]


async def test_a_dj_file_of_queues_with_the_ids_of_their_players_is_not_written(
    tmp_path: Path,
) -> None:
    """Where each queue has the id of its player, the events of the queues store nothing."""
    dj = DummyQueueDJ(tmp_path)
    _store_queue_djs(dj, {"queue-1": {"host_id": "rick"}})
    stored = dj._dj_file.read_text()
    await dj._load_queue_dj()

    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_ADDED, "queue-1"))

    assert list(dj._dj_queues) == ["queue-1"]
    assert dj._dj_file.read_text() == stored
    assert getattr(dj, "provider_events", []) == []


async def test_the_dj_stored_under_the_queue_id_wins_over_the_one_under_its_player(
    tmp_path: Path,
) -> None:
    """A file with a DJ under both ids of a queue keeps the one under the queue's own id."""
    dj = _linked_dj(tmp_path)
    dj._hosts["amy"] = {"id": "amy", "name": "Amy", "instructions": "x", "tts_engine": ""}
    queue_id = bind_queue_id(dj.mass.player_queues, "living")
    _store_queue_djs(dj, {"living": {"host_id": "rick"}, queue_id: {"host_id": "amy"}})
    await dj._load_queue_dj()

    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_ADDED, queue_id))

    assert {key: state.host_id for key, state in dj._dj_queues.items()} == {queue_id: "amy"}
    assert {key: entry["host_id"] for key, entry in _stored_queue_djs(dj).items()} == {
        queue_id: "amy"
    }


@pytest.mark.parametrize(
    "content",
    [
        '{"version": 1, "queues": {"living": ',
        "[]",
        '{"version": 1, "queues": ["living"]}',
        '{"version": 1, "queues": {"living": "rick"}}',
        '{"version": 1, "queues": {"living": {"station_id": "morning_show"}}}',
    ],
    ids=["cut_off", "no_mapping", "no_queues_mapping", "entry_no_mapping", "entry_without_host"],
)
async def test_a_broken_dj_file_is_left_as_it_is(tmp_path: Path, content: str) -> None:
    """A DJ file that cannot be read starts no DJ and is not written by the move."""
    dj = _linked_dj(tmp_path)
    _store_queue_djs(dj, content)
    await dj._load_queue_dj()
    queue_id = bind_queue_id(dj.mass.player_queues, "living")

    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_ADDED, queue_id))

    assert dj._dj_queues == {}
    assert dj._dj_file.read_text() == content


async def test_a_dj_that_was_moved_is_not_stored_again_at_the_next_event(tmp_path: Path) -> None:
    """Once the DJ is under the queue's id, the next event of the queue stores nothing."""
    dj = _linked_dj(tmp_path)
    _store_queue_djs(dj, {"living": {"host_id": "rick"}})
    await dj._load_queue_dj()
    queue_id = bind_queue_id(dj.mass.player_queues, "living")
    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_ADDED, queue_id))
    stored = dj._dj_file.read_text()
    stores = getattr(dj, "provider_events", []).count({"event": EVENT_QUEUE_DJ_UPDATED})

    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_UPDATED, queue_id))

    assert list(dj._dj_queues) == [queue_id]
    assert dj._dj_file.read_text() == stored
    assert getattr(dj, "provider_events", []).count({"event": EVENT_QUEUE_DJ_UPDATED}) == stores


async def test_the_dj_status_names_each_queue_by_its_player(tmp_path: Path) -> None:
    """The status, also as the result of a change, names a queue by its player, and only so."""
    dj = _linked_dj(tmp_path)
    queue_id = bind_queue_id(dj.mass.player_queues, "living")
    # a queue with an id of its own that no player has
    dj._arm_dj_state("mq_00000000000000ff", "rick")

    changed = await dj.set_queue_dj(queue_id, "rick")

    expected = {"living": {"host_id": "rick", "station_id": ""}}
    assert changed == expected
    assert await dj.get_queue_dj_status() == expected


async def test_a_dj_whose_queue_moved_to_another_player_is_shown_on_that_player(
    tmp_path: Path,
) -> None:
    """The first event of a queue that moved to another player tells the apps to look again."""
    dj = _linked_dj(tmp_path)
    queues = cast("Any", dj.mass.player_queues)
    kitchen_queue_id = bind_queue_id(queues, "kitchen")
    living_queue_id = bind_queue_id(queues, "living")
    await dj.set_queue_dj(kitchen_queue_id, "rick")
    dj.provider_events.clear()
    # a move swaps the queues of the two players
    queues._bind_queue_id("living", kitchen_queue_id)
    queues._bind_queue_id("kitchen", living_queue_id)

    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_UPDATED, kitchen_queue_id))
    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_UPDATED, kitchen_queue_id))

    assert dj.provider_events == [{"event": EVENT_QUEUE_DJ_UPDATED}]
    assert await dj.get_queue_dj_status() == {"living": {"host_id": "rick", "station_id": ""}}


async def test_ensure_show_dj_arms_host_for_show_queue(tmp_path: Path) -> None:
    """Playing a show with no DJ armed yet arms its station's host."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])

    await dj._ensure_show_dj("q1")

    state = dj._dj_queues["q1"]
    assert state.host_id == "amy"
    assert state.station_id == "morning_show"
    assert dj._armed_show_queues["q1"] == "morning_show"


def _let_amy_post(dj: DummyQueueDJ) -> None:
    """Give host amy one section whose break carries over the next track."""
    dj._sections["talk_over"] = {"id": "talk_over", "allow_post": True}
    dj._hosts["amy"]["section_ids"] = ["talk_over"]


async def test_arming_a_posting_show_requires_mixed_boundaries(tmp_path: Path) -> None:
    """A show whose host carries a break over the next track asks for mixed boundaries."""
    dj = _dj_harness(tmp_path)
    _let_amy_post(dj)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])

    await dj._ensure_show_dj("q1")

    assert dj.mass.boundary_mix_calls == [("q1", True)]


async def test_arming_a_show_without_posting_sections_asks_for_nothing(tmp_path: Path) -> None:
    """A show whose breaks never carry over places no requirement on the queue."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])

    await dj._ensure_show_dj("q1")

    assert dj.mass.boundary_mix_calls == []


async def test_disabling_the_show_dj_releases_the_requirement(tmp_path: Path) -> None:
    """Detaching or disabling the show's host lets go of the mixed boundaries."""
    dj = _dj_harness(tmp_path)
    _let_amy_post(dj)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    await dj._ensure_show_dj("q1")

    await dj.set_queue_dj("q1", None)

    assert dj.mass.boundary_mix_calls == [("q1", True), ("q1", False)]


def _let_rick_post(dj: DummyQueueDJ) -> None:
    """Give host rick one section whose break carries over the next track."""
    dj._sections["talk_over"] = {"id": "talk_over", "allow_post": True}
    dj._hosts["rick"]["section_ids"] = ["talk_over"]


def _judge_by(
    dj: DummyQueueDJ,
    protocol: PlayerProtocol | None,
    queue_id: str = "queue-1",
    name: str = "Player A",
) -> None:
    """Have the queue controller judge the playback method of a queue by the given protocol."""
    controller = queue_controller(protocol, queue_id=queue_id, name=name)
    dj.mass.player_queues.check_playback_method = controller.check_playback_method


def _not_mixing(player_id: str = "queue-1") -> PlayerProtocol:
    """Return the protocol of a player queue that does not play gapless, as on a Cast player."""
    return playback_protocol(PlaybackMethod.PLAYER_QUEUE, gapless=False, player_id=player_id)


def _leader(*, gapless: bool) -> PlayerProtocol:
    """Return the protocol of a player queue that leads a group."""
    return playback_protocol(
        PlaybackMethod.PLAYER_QUEUE, gapless=gapless, player_id="player_b", name="Player B"
    )


@pytest.mark.parametrize(
    "protocol",
    [
        _not_mixing(),
        playback_protocol(PlaybackMethod.TRACK_BY_TRACK, gapless=False, player_id="queue-1"),
    ],
    ids=["queued on a player without gapless", "track by track"],
)
async def test_a_talking_dj_is_refused_where_the_player_does_not_mix_tracks(
    tmp_path: Path, protocol: PlayerProtocol
) -> None:
    """Switching it on by hand names the playback method to pick, and arms nothing."""
    dummy = DummyQueueDJ(tmp_path)
    _let_rick_post(dummy)
    _judge_by(dummy, protocol)

    with pytest.raises(InvalidCommand) as err:
        await dummy.set_queue_dj("queue-1", "rick")

    assert err.value.translation_key == "ai_radio_dj_needs_playback_method"
    assert err.value.translation_owner == "provider.ai_radio"
    assert err.value.translation_args == ["Player A"]
    assert dummy._dj_queues == {}
    assert dummy.mass.boundary_mix_calls == []
    assert not dummy._dj_file.exists()


async def test_a_talking_dj_on_a_group_is_refused_with_the_name_of_its_leader(
    tmp_path: Path,
) -> None:
    """A group whose leader does not mix tracks names the leader whose method has to change."""
    dummy = DummyQueueDJ(tmp_path)
    _let_rick_post(dummy)
    _judge_by(dummy, sync_group(_leader(gapless=False), player_id="queue-1"), name="Group A")

    with pytest.raises(InvalidCommand) as err:
        await dummy.set_queue_dj("queue-1", "rick")

    assert err.value.translation_key == "ai_radio_dj_needs_leader_playback_method"
    assert err.value.translation_args == ["Group A", "Player B"]
    assert dummy._dj_queues == {}


@pytest.mark.parametrize(
    "protocol",
    [
        playback_protocol(PlaybackMethod.PLAYER_QUEUE, gapless=True),
        playback_protocol(PlaybackMethod.CONTINUOUS, gapless=False),
        sync_group(_leader(gapless=True), player_id="queue-1"),
        sync_group(None, player_id="queue-1"),
        None,
    ],
    ids=[
        "queued on a gapless player",
        "continuous stream",
        "group led by a gapless player queue",
        "group without a leader yet",
        "unknown protocol",
    ],
)
async def test_a_talking_dj_is_switched_on_where_the_player_mixes_tracks_or_is_unknown(
    tmp_path: Path, protocol: PlayerProtocol | None
) -> None:
    """A player that mixes one track into the next, or whose protocol is not known yet, gets it."""
    dummy = DummyQueueDJ(tmp_path)
    _let_rick_post(dummy)
    _judge_by(dummy, protocol)

    await dummy.set_queue_dj("queue-1", "rick")

    assert dummy._dj_queues["queue-1"].host_id == "rick"


async def test_a_dj_that_never_talks_over_a_track_is_switched_on_on_any_player(
    tmp_path: Path,
) -> None:
    """A host without talk-over needs nothing mixed, so no playback method stands in its way."""
    dummy = DummyQueueDJ(tmp_path)
    _judge_by(dummy, _not_mixing())

    await dummy.set_queue_dj("queue-1", "rick")

    assert dummy._dj_queues["queue-1"].host_id == "rick"


async def test_a_talking_dj_can_always_be_switched_off(tmp_path: Path) -> None:
    """Switching the DJ off works whatever the playback method."""
    dummy = DummyQueueDJ(tmp_path)
    _let_rick_post(dummy)
    await dummy.set_queue_dj("queue-1", "rick")
    _judge_by(dummy, _not_mixing())

    await dummy.set_queue_dj("queue-1", None)

    assert dummy._dj_queues == {}


async def test_a_show_with_talk_over_starts_by_itself_where_the_player_does_not_mix_tracks(
    tmp_path: Path,
) -> None:
    """A queue event arms the show's host without an error; its breaks then play without posts."""
    dj = _dj_harness(tmp_path)
    _let_amy_post(dj)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    _judge_by(dj, _not_mixing("q1"), queue_id="q1")

    await dj._on_dj_queue_event(
        cast("Any", SimpleNamespace(event=EventType.QUEUE_ADDED, object_id="q1"))
    )

    state = dj._dj_queues["q1"]
    assert state.host_id == "amy"
    assert state.station_id == "morning_show"
    assert dj.mass.boundary_mix_calls == [("q1", True)]


@pytest.mark.parametrize(
    ("key", "settings_of"),
    [
        ("ai_radio_dj_needs_playback_method", "{0}"),
        ("ai_radio_dj_needs_leader_playback_method", "{1}"),
    ],
)
def test_the_refusal_texts_name_the_method_and_the_player_to_change(
    key: str, settings_of: str
) -> None:
    """Each error tells which playback method to pick, in the settings of which player."""
    text = json.loads(STRINGS_FILE.read_text())["errors"][key]

    assert '"Continuous stream"' in text
    assert f"in the settings of {settings_of}." in text


async def test_ensure_show_dj_skips_when_already_armed_this_play(tmp_path: Path) -> None:
    """A show already recorded as armed this play (e.g. a manual disable) is not re-armed."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    dj._armed_show_queues["q1"] = "morning_show"

    await dj._ensure_show_dj("q1")

    assert "q1" not in dj._dj_queues


async def test_ensure_show_dj_leaves_a_manual_dj_alone(tmp_path: Path) -> None:
    """A manual DJ (no station binding) is never bound to the show nor auto-detached."""
    dj = _dj_harness(tmp_path)
    queue = _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    state = dj._arm_dj_state("q1", "bob")
    state.ready = True

    await dj._ensure_show_dj("q1")

    assert dj._dj_queues["q1"].host_id == "bob"
    assert dj._dj_queues["q1"].station_id == ""
    assert "q1" not in dj._armed_show_queues

    queue.ended = True
    await dj._maybe_detach_show_dj("q1")

    assert dj._dj_queues["q1"] is state


async def test_show_binding_survives_a_restart(tmp_path: Path) -> None:
    """The station binding of an auto-armed show DJ is persisted and restored."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    await dj._ensure_show_dj("q1")

    fresh = _dj_harness(tmp_path)
    await fresh._load_queue_dj()

    assert fresh._dj_queues["q1"].host_id == "amy"
    assert fresh._dj_queues["q1"].station_id == "morning_show"


async def test_host_switch_keeps_the_show_binding(tmp_path: Path) -> None:
    """Switching the host mid-show keeps the station binding of the replaced state."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    await dj._ensure_show_dj("q1")

    await dj.set_queue_dj("q1", "rick")

    assert dj._dj_queues["q1"].host_id == "rick"
    assert dj._dj_queues["q1"].station_id == "morning_show"


async def test_manual_disable_mid_show_is_not_rearmed(tmp_path: Path) -> None:
    """Turning off the show's own DJ mid-show must not bring it back on the next check."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    await dj._ensure_show_dj("q1")
    assert "q1" in dj._dj_queues

    await dj.set_queue_dj("q1", None)
    await dj._ensure_show_dj("q1")

    assert "q1" not in dj._dj_queues


async def test_replacing_show_a_with_show_b_arms_bs_host(tmp_path: Path) -> None:
    """Playing show B over show A detaches A's DJ and arms B's on the following event."""
    dj = _dj_harness(tmp_path)
    dj._hosts["bob"] = {"id": "bob", "name": "Bob", "instructions": "x", "tts_engine": ""}
    dj._stations["evening_show"] = {"id": "evening_show", "host_id": "bob"}
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    await dj._ensure_show_dj("q1")
    assert dj._dj_queues["q1"].host_id == "amy"

    # the queue's sources now name show B; the same event ensures, then detaches
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/evening_show"])
    await dj._ensure_show_dj("q1")
    # A's binding must not have stamped B as already armed
    assert dj._armed_show_queues.get("q1") != "evening_show"
    await dj._maybe_detach_show_dj("q1")
    assert "q1" not in dj._dj_queues

    # the next event arms B's host afresh
    await dj._ensure_show_dj("q1")
    assert dj._dj_queues["q1"].host_id == "bob"
    assert dj._dj_queues["q1"].station_id == "evening_show"


async def test_auto_armed_dj_detaches_and_forgets_the_armed_record_when_source_gone(
    tmp_path: Path,
) -> None:
    """An auto-armed DJ whose show left the queue's sources is disarmed and forgotten."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [])
    state = dj._arm_dj_state("q1", "amy")
    state.ready = True
    state.station_id = "morning_show"
    dj._armed_show_queues["q1"] = "morning_show"

    await dj._maybe_detach_show_dj("q1")

    assert "q1" not in dj._dj_queues
    assert "q1" not in dj._armed_show_queues


async def test_show_dj_survives_its_player_dropping(tmp_path: Path) -> None:
    """A show DJ and its arm-once record stay while the queue is temporarily unregistered."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    await dj._ensure_show_dj("q1")
    state = dj._dj_queues["q1"]

    _fake_queue_with_sources(dj, "other", [])
    await dj._maybe_detach_show_dj("q1")
    dj._forget_armed_show("q1")

    assert dj._dj_queues["q1"] is state
    assert dj._armed_show_queues["q1"] == "morning_show"


async def test_manually_armed_dj_is_never_auto_detached(tmp_path: Path) -> None:
    """A DJ with no station binding (a manual pick) is left alone by the auto-detach."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [])
    state = dj._arm_dj_state("q1", "amy")
    state.ready = True

    await dj._maybe_detach_show_dj("q1")

    assert "q1" in dj._dj_queues


async def test_status_includes_station_binding(tmp_path: Path) -> None:
    """The status payload surfaces the station a queue DJ is bound to."""
    dj = _dj_harness(tmp_path)
    state = dj._arm_dj_state("q1", "amy")
    state.station_id = "morning_show"

    status = await dj.get_queue_dj_status()

    assert status == {"q1": {"host_id": "amy", "station_id": "morning_show"}}


async def test_on_dj_queue_event_auto_arms_a_show_queue(tmp_path: Path) -> None:
    """A queue event for a freshly loaded show arms its host without an explicit dj call."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])

    await dj._on_dj_queue_event(
        cast("Any", SimpleNamespace(event=EventType.QUEUE_ADDED, object_id="q1"))
    )

    state = dj._dj_queues["q1"]
    assert state.host_id == "amy"
    assert state.station_id == "morning_show"
    # armed twice: once by _set_queue_dj's own arm, once by the event's usual replan request
    assert dj.replanned == ["q1", "q1"]
    assert dj.rendered_ahead == ["q1"]


async def test_on_dj_queue_event_renders_ahead_only_once_the_dj_is_ready(tmp_path: Path) -> None:
    """A DJ still clearing the previous host's clips renders nothing ahead."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [])
    state = dj._arm_dj_state("q1", "amy")
    event = cast("Any", SimpleNamespace(event=EventType.QUEUE_UPDATED, object_id="q1"))

    await dj._on_dj_queue_event(event)
    assert dj.rendered_ahead == []

    state.ready = True
    await dj._on_dj_queue_event(event)
    assert dj.rendered_ahead == ["q1"]


async def test_on_dj_queue_event_does_not_rearm_a_manually_disabled_show(tmp_path: Path) -> None:
    """A user disabling the DJ mid-show must not get it re-armed by the next queue event."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    await dj._ensure_show_dj("q1")
    assert "q1" in dj._dj_queues

    await dj.set_queue_dj("q1", None)
    assert "q1" not in dj._dj_queues

    await dj._on_dj_queue_event(
        cast("Any", SimpleNamespace(event=EventType.QUEUE_ITEMS_UPDATED, object_id="q1"))
    )

    assert "q1" not in dj._dj_queues
    assert dj._armed_show_queues["q1"] == "morning_show"
    assert dj.rendered_ahead == []


async def test_ending_the_queue_detaches_and_clears_the_armed_record(tmp_path: Path) -> None:
    """An ended queue's auto-armed DJ detaches, and a later replay can arm it again."""
    dj = _dj_harness(tmp_path)
    queue = _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    queue.ended = True

    await dj._on_dj_queue_event(
        cast("Any", SimpleNamespace(event=EventType.QUEUE_ITEMS_UPDATED, object_id="q1"))
    )

    assert "q1" not in dj._dj_queues
    assert "q1" not in dj._armed_show_queues
    # the detached DJ's clips are not rendered ahead on its way out
    assert dj.rendered_ahead == []

    # a genuine replay resets the queue before the show is enqueued on it again
    queue.ended = False
    await dj._ensure_show_dj("q1")

    assert dj._dj_queues["q1"].host_id == "amy"


async def test_on_dj_queue_event_forgets_armed_show_on_player_removed(tmp_path: Path) -> None:
    """Removing the player behind a show-bound DJ also forgets its arm-once record."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [])
    state = dj._arm_dj_state("q1", "amy")
    state.station_id = "morning_show"
    dj._armed_show_queues["q1"] = "morning_show"

    await dj._on_dj_queue_event(_player_removed("q1"))

    assert "q1" not in dj._dj_queues
    assert "q1" not in dj._armed_show_queues


async def test_a_show_dj_outlives_a_disabled_player(tmp_path: Path) -> None:
    """
    A show-bound DJ and its arm-once record stay while the player is disabled, and run again.

    A disable takes the queue away and sends a last QUEUE_UPDATED for it, no PLAYER_REMOVED.
    """
    dj = _dj_harness(tmp_path)
    show = [f"{dj.instance_id}://radio/morning_show"]
    _fake_queue_with_sources(dj, "q1", show)
    await dj._ensure_show_dj("q1")
    _fake_queue_with_sources(dj, "other-queue", [])

    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_UPDATED, "q1"))

    assert dj._dj_queues["q1"].station_id == "morning_show"
    assert dj._armed_show_queues["q1"] == "morning_show"

    dj.replanned.clear()
    dj.rendered_ahead.clear()
    _fake_queue_with_sources(dj, "q1", show)
    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_ADDED, "q1"))

    assert dj._dj_queues["q1"].station_id == "morning_show"
    assert dj._armed_show_queues["q1"] == "morning_show"
    assert dj.replanned == ["q1"]
    assert dj.rendered_ahead == ["q1"]


async def test_a_show_dj_goes_with_a_removed_player(tmp_path: Path) -> None:
    """A removal takes the queue away as a disable does, then PLAYER_REMOVED drops both."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    await dj._ensure_show_dj("q1")
    _fake_queue_with_sources(dj, "other-queue", [])

    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_UPDATED, "q1"))
    await dj._on_dj_queue_event(_player_removed("q1"))

    assert "q1" not in dj._dj_queues
    assert "q1" not in dj._armed_show_queues


async def test_ensure_show_dj_arms_via_the_shows_library_uri(tmp_path: Path) -> None:
    """A queue sourcing the show by its library identity still arms the show's host."""
    dj = _dj_harness(tmp_path)
    dj._show_library_ids = {"7": "morning_show"}
    _fake_queue_with_sources(dj, "q1", ["library://radio/7"])

    await dj._ensure_show_dj("q1")

    state = dj._dj_queues["q1"]
    assert state.host_id == "amy"
    assert state.station_id == "morning_show"


async def test_ensure_show_dj_skips_arming_for_a_deleted_host(tmp_path: Path) -> None:
    """A show whose host was deleted is not armed, and the event handler does not raise."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    del dj._hosts["amy"]

    await dj._ensure_show_dj("q1")

    assert "q1" not in dj._dj_queues


async def test_forget_armed_show_keeps_the_record_while_sources_still_match(
    tmp_path: Path,
) -> None:
    """The arm-once record survives a queue event as long as sources still name the show."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [f"{dj.instance_id}://radio/morning_show"])
    dj._armed_show_queues["q1"] = "morning_show"

    await dj._on_dj_queue_event(
        cast("Any", SimpleNamespace(event=EventType.QUEUE_UPDATED, object_id="q1"))
    )

    assert dj._armed_show_queues["q1"] == "morning_show"


async def test_forget_armed_show_drops_the_record_once_sources_change(tmp_path: Path) -> None:
    """The independent cleanup forgets a queue's record once its sources drop the show."""
    dj = _dj_harness(tmp_path)
    _fake_queue_with_sources(dj, "q1", [])
    dj._armed_show_queues["q1"] = "morning_show"

    await dj._on_dj_queue_event(
        cast("Any", SimpleNamespace(event=EventType.QUEUE_UPDATED, object_id="q1"))
    )

    assert "q1" not in dj._armed_show_queues


async def test_repair_never_treats_a_trailing_outro_as_stale(tmp_path: Path) -> None:
    """An outro clip carries no gap-next id, so repair must not delete it for lacking one."""
    tracks = [_track(index) for index in range(2)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    state = dummy._dj_queues["queue-1"]
    outro = FakeQueueItem(
        "Song Transition",
        duration=30,
        extra={ATTR_QUEUE_DJ: True, ATTR_SESSION_ID: state.dj_session_id},
    )
    dummy.player_queues._items = [*tracks, outro]

    repaired = dummy._repair_dj_clips("queue-1", dummy.player_queues.items("queue-1"), -1)

    assert repaired is False
    assert dummy.player_queues.deleted == []


async def test_splice_dj_clip_inserts_after_the_last_window_track(tmp_path: Path) -> None:
    """An end_of_playlist section splices its clip after the target, not before it."""
    tracks = [_track(index) for index in range(2)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    state = dummy._dj_queues["queue-1"]
    program = dummy._build_program({"id": "", "name": "AI DJ Rick"}, dummy._hosts["rick"])
    section = PlannedSection(
        order=0,
        clip_id="",
        section_id="Song_Transition",
        section_name="Song Transition",
        when="end_of_playlist",
        insert_at_index=len(tracks),
        prompt="",
        max_chars=200,
        web_search_mode="disabled",
    )
    items = list(dummy.player_queues.items("queue-1"))

    outcome = dummy._splice_dj_clip(
        queue_id="queue-1",
        items=items,
        guard_index=-1,
        state=state,
        program=program,
        target={"item_id": tracks[-1].queue_item_id},
        section=section,
        after_target=True,
    )

    assert outcome == "injected"
    assert items[-1].extra_attributes[ATTR_QUEUE_DJ] is True
    assert items[-1].extra_attributes.get(ATTR_GAP_NEXT_ID) is None


def _outro_host() -> dict[str, Any]:
    """Return a host that always plans a section at the end of the playlist."""
    host = _must_host()
    host["section_order"] = [{"when": "end_of_playlist", "flow": [{"MUST": "Song_Transition"}]}]
    return host


async def test_replan_plans_an_outro_at_the_queue_tail(tmp_path: Path) -> None:
    """A replan plans and splices an outro after the queue's last (non-DJ) item."""
    tracks = [_track(index) for index in range(2)]
    dummy = _make_replan_dj(
        tmp_path, list(tracks), current_index=-1, index_in_buffer=-1, host=_outro_host()
    )
    state = dummy._dj_queues["queue-1"]
    state.station_id = "station_a"

    await dummy._replan_queue("queue-1")

    final_items = dummy.player_queues.items("queue-1")
    assert final_items[-1].extra_attributes[ATTR_QUEUE_DJ] is True
    assert final_items[-1].extra_attributes.get(ATTR_GAP_NEXT_ID) is None


async def test_show_bound_two_track_show_gets_exactly_one_outro(tmp_path: Path) -> None:
    """With track 1 owned by the player, the one-track window of a show still earns its outro."""
    tracks = [_track(0), _track(1)]
    dummy = _make_replan_dj(
        tmp_path, list(tracks), current_index=0, index_in_buffer=0, host=_outro_host()
    )
    state = dummy._dj_queues["queue-1"]
    state.station_id = "station_a"

    await dummy._replan_queue("queue-1")
    await dummy._replan_queue("queue-1")

    final_items = dummy.player_queues.items("queue-1")
    assert len(final_items) == 3
    assert final_items[-2].queue_item_id == tracks[1].queue_item_id
    assert final_items[-1].extra_attributes.get(ATTR_QUEUE_DJ) is True
    assert final_items[-1].extra_attributes.get(ATTR_GAP_NEXT_ID) is None


async def test_outro_not_offered_without_a_station_binding(tmp_path: Path) -> None:
    """A queue DJ with no station binding never gets an end_of_playlist outro."""
    tracks = [_track(index) for index in range(2)]
    dummy = _make_replan_dj(
        tmp_path, list(tracks), current_index=-1, index_in_buffer=-1, host=_outro_host()
    )

    await dummy._replan_queue("queue-1")

    final_items = dummy.player_queues.items("queue-1")
    assert not any(item.extra_attributes.get(ATTR_QUEUE_DJ) for item in final_items)


async def test_outro_targets_whatever_is_currently_the_queue_tail(tmp_path: Path) -> None:
    """The outro tracks the queue's last item, even one appended behind the show's tracks."""
    tracks = [_track(0), _track(1)]
    appended = _track(2)  # user appended a track behind the show
    dummy = _make_replan_dj(
        tmp_path, [*tracks, appended], current_index=-1, index_in_buffer=-1, host=_outro_host()
    )
    state = dummy._dj_queues["queue-1"]
    state.station_id = "station_a"

    await dummy._replan_queue("queue-1")

    final_items = dummy.player_queues.items("queue-1")
    assert len(final_items) == 4
    assert final_items[-1].extra_attributes.get(ATTR_QUEUE_DJ) is True
    assert final_items[-2].queue_item_id == appended.queue_item_id


async def test_no_second_outro_behind_user_appended_tracks(tmp_path: Path) -> None:
    """A song appended behind an already-spliced outro never earns a second outro."""
    tracks = [_track(0), _track(1)]
    dummy = _make_replan_dj(
        tmp_path, list(tracks), current_index=-1, index_in_buffer=-1, host=_outro_host()
    )
    state = dummy._dj_queues["queue-1"]
    state.station_id = "station_a"
    await dummy._replan_queue("queue-1")
    assert dummy.player_queues.items("queue-1")[-1].extra_attributes.get(ATTR_QUEUE_DJ) is True

    dummy.player_queues._items = [*dummy.player_queues.items("queue-1"), _track(2)]
    await dummy._replan_queue("queue-1")

    final_items = dummy.player_queues.items("queue-1")
    dj_clips = [item for item in final_items if item.extra_attributes.get(ATTR_QUEUE_DJ)]
    assert len(dj_clips) == 1


@pytest.mark.usefixtures("kitchen_only_user")
async def test_set_queue_dj_refuses_a_queue_the_user_has_no_access_to(tmp_path: Path) -> None:
    """A member restricted to some players can not arm or clear the DJ of another queue."""
    dummy = DummyQueueDJ(tmp_path)
    dummy._arm_dj_state("living_room", "rick")

    with pytest.raises(InsufficientPermissions, match="living_room"):
        await dummy.set_queue_dj("living_room", None)
    with pytest.raises(InsufficientPermissions, match="garage"):
        await dummy.set_queue_dj("garage", "rick")

    assert set(dummy._dj_queues) == {"living_room"}
    assert not dummy._dj_file.exists()


@pytest.mark.usefixtures("kitchen_only_user")
async def test_status_only_shows_the_queues_the_user_has_access_to(tmp_path: Path) -> None:
    """A member restricted to some players does not see the DJs of the other queues."""
    dummy = DummyQueueDJ(tmp_path)
    dummy._arm_dj_state("living_room", "rick")

    expected = {"kitchen": {"host_id": "rick", "station_id": ""}}
    assert await dummy.set_queue_dj("kitchen", "rick") == expected
    assert await dummy.get_queue_dj_status() == expected
    assert set(dummy._dj_queues) == {"kitchen", "living_room"}


async def test_replan_inserts_clip_between_upcoming_tracks(tmp_path: Path) -> None:
    """Inject one DJ clip into every plannable gap ahead of the playback guards."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))

    await dummy._replan_queue("queue-1")

    queues = dummy.player_queues
    assert len(queues.loads) == 2
    for queue_items, insert_at_index in queues.loads:
        assert insert_at_index > 1
        clip = queue_items[0]
        assert clip.extra_attributes[ATTR_QUEUE_DJ] is True
        assert clip.extra_attributes[ATTR_HOST_ID] == "rick"
    announced = {items[0].extra_attributes[ATTR_GAP_NEXT_ID] for items, _ in queues.loads}
    assert announced == {tracks[2].queue_item_id, tracks[3].queue_item_id}

    final_items = queues.items("queue-1")
    for index, item in enumerate(final_items):
        if item.extra_attributes.get(ATTR_QUEUE_DJ):
            successor = final_items[index + 1]
            assert successor.queue_item_id == item.extra_attributes[ATTR_GAP_NEXT_ID]
    state = dummy._dj_queues["queue-1"]
    assert state.clip_counter == 2
    # both gaps are served, so a pass over the same queue changes nothing
    await dummy._replan_queue("queue-1")
    assert queues.update_calls == 1


async def test_replan_skips_gaps_that_already_have_a_clip(tmp_path: Path) -> None:
    """Leave a gap alone when it already holds a DJ clip for the following track."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    state = dummy._dj_queues["queue-1"]
    existing = _dj_clip(tracks[2].queue_item_id, state.dj_session_id)
    dummy.player_queues._items = [tracks[0], tracks[1], existing, tracks[2], tracks[3]]

    await dummy._replan_queue("queue-1")

    queues = dummy.player_queues
    assert queues.deleted == []
    assert len(queues.loads) == 1
    assert queues.loads[0][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == tracks[3].queue_item_id


async def test_replan_repairs_stale_clip_after_reorder(tmp_path: Path) -> None:
    """Delete a DJ clip that no longer sits in front of the track it announces."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    state = dummy._dj_queues["queue-1"]
    stale = _dj_clip("vanished-item", state.dj_session_id)
    dummy.player_queues._items = [tracks[0], tracks[1], stale, tracks[2], tracks[3]]

    await dummy._replan_queue("queue-1")

    queues = dummy.player_queues
    assert queues.deleted == [stale.queue_item_id]
    # the freed gap is plannable again in the same pass
    announced = {items[0].extra_attributes[ATTR_GAP_NEXT_ID] for items, _ in queues.loads}
    assert announced == {tracks[2].queue_item_id, tracks[3].queue_item_id}


async def test_replan_respects_buffer_guard(tmp_path: Path) -> None:
    """Never insert into the gap right after the item already loaded into the buffer."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks), current_index=0, index_in_buffer=1)

    await dummy._replan_queue("queue-1")

    queues = dummy.player_queues
    assert len(queues.loads) == 1
    queue_items, insert_at_index = queues.loads[0]
    assert insert_at_index == 3
    assert queue_items[0].extra_attributes[ATTR_GAP_NEXT_ID] == tracks[3].queue_item_id


async def test_disable_removes_all_pending_clips(tmp_path: Path) -> None:
    """Disabling drops every upcoming DJ clip whatever session it came from, played ones stay."""
    tracks = [_track(index) for index in range(3)]
    dummy = _make_replan_dj(tmp_path, [], current_index=2, index_in_buffer=2)
    state = dummy._dj_queues["queue-1"]
    played_clip = _dj_clip(tracks[1].queue_item_id, state.dj_session_id)
    pending_clip = _dj_clip(tracks[2].queue_item_id, state.dj_session_id)
    foreign_clip = _dj_clip(tracks[2].queue_item_id, "other-session")
    dummy.player_queues._items = [
        tracks[0],
        played_clip,
        tracks[1],
        pending_clip,
        tracks[2],
        foreign_clip,
    ]

    await dummy.set_queue_dj("queue-1", None)

    assert dummy._dj_queues == {}
    assert dummy.player_queues.deleted == [pending_clip.queue_item_id, foreign_clip.queue_item_id]


async def test_switch_removes_clips_of_a_session_no_state_ever_knew(tmp_path: Path) -> None:
    """Clear a clip left behind by an earlier provider run, whose session id nothing remembers."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, [])
    stale = _dj_clip(tracks[2].queue_item_id, "dj_from_a_previous_run")
    dummy.player_queues._items = [tracks[0], tracks[1], stale, tracks[2], tracks[3]]

    daisy = _must_host()
    daisy["id"] = "daisy"
    dummy._hosts["daisy"] = daisy
    await dummy.set_queue_dj("queue-1", "daisy")

    assert stale.queue_item_id in dummy.player_queues.deleted
    await asyncio.gather(*dummy.mass.tasks)


async def test_cleanup_keeps_the_freshly_armed_sessions_clips(tmp_path: Path) -> None:
    """A clip the newly armed session already injected survives the previous host's cleanup."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, [])
    old_state = dummy._dj_queues["queue-1"]
    old_clip = _dj_clip(tracks[2].queue_item_id, old_state.dj_session_id)
    dummy.player_queues._items = [tracks[0], tracks[1], old_clip, tracks[2], tracks[3]]
    write_queue_dj = dummy._write_queue_dj

    async def _write_and_inject_racing_clip() -> None:
        # stands in for a replan of the freshly armed session landing a clip in the window
        # before the cleanup of the previous host's clips got its turn
        await write_queue_dj()
        session_id = dummy._dj_queues["queue-1"].dj_session_id
        dummy.player_queues._items.insert(4, _dj_clip(tracks[3].queue_item_id, session_id))

    dummy._write_queue_dj = _write_and_inject_racing_clip  # type: ignore[method-assign]
    daisy = _must_host()
    daisy["id"] = "daisy"
    dummy._hosts["daisy"] = daisy

    await dummy.set_queue_dj("queue-1", "daisy")

    assert dummy.player_queues.deleted == [old_clip.queue_item_id]
    await asyncio.gather(*dummy.mass.tasks)


async def test_switching_host_removes_old_hosts_pending_clips(tmp_path: Path) -> None:
    """Switching the sticky DJ to a new host clears the old host's unplayed clips."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    old_state = dummy._dj_queues["queue-1"]
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    old_clip_ids = {
        item.queue_item_id
        for item in queues.items("queue-1")
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    }
    assert old_clip_ids  # sanity: rick's clips actually landed

    daisy = _must_host()
    daisy["id"] = "daisy"
    daisy["name"] = "Daisy"
    dummy._hosts["daisy"] = daisy

    await dummy.set_queue_dj("queue-1", "daisy")
    await asyncio.gather(*dummy.mass.tasks)

    # rick's pending clips were removed rather than left to render under his persona
    assert old_clip_ids <= set(queues.deleted)
    remaining_dj_clips = [
        item for item in queues.items("queue-1") if item.extra_attributes.get(ATTR_QUEUE_DJ)
    ]
    assert remaining_dj_clips
    for clip in remaining_dj_clips:
        assert clip.extra_attributes[ATTR_HOST_ID] == "daisy"
        assert clip.extra_attributes[ATTR_SESSION_ID] != old_state.dj_session_id


async def test_min_gap_songs_guard_holds_across_passes(tmp_path: Path) -> None:
    """Carry the section history across passes so a min_gap_songs guard keeps holding."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks), host=_optional_host(3))

    await dummy._replan_queue("queue-1")

    queues = dummy.player_queues
    assert len(queues.loads) == 1
    assert queues.loads[0][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == tracks[2].queue_item_id

    extra = [_track(4), _track(5)]
    queues._items.extend(extra)
    await dummy._replan_queue("queue-1")

    # the clip announced track 2, so the next one may land no earlier than track 5
    assert len(queues.loads) == 2
    assert queues.loads[1][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == extra[1].queue_item_id


async def test_planning_axis_stays_anchored_to_real_queue_positions(tmp_path: Path) -> None:
    """Growing the queue tail must not rewind the song axis the guards count on."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues

    extra = [_track(4), _track(5)]
    queues._items.extend(extra)
    await dummy._replan_queue("queue-1")

    # the clips of the first pass stay where they are and the appended tracks get their own
    assert queues.deleted == []
    assert [
        item.extra_attributes[ATTR_GAP_NEXT_ID]
        for item in queues._items
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    ] == [track.queue_item_id for track in (tracks[2], tracks[3], *extra)]


async def test_forward_axis_progress_leaves_history_untouched(tmp_path: Path) -> None:
    """A pass whose planning axis only moves forward must not touch the guard history."""
    tracks = [_track(index) for index in range(10)]
    dummy = _make_replan_dj(tmp_path, list(tracks), host=_optional_host(3))

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    layout_before = list(queues._items)
    assert len(queues.loads) == 3  # sanity: something is actually there to protect

    queues._queue.current_index = 1
    queues._queue.index_in_buffer = 1
    await dummy._replan_queue("queue-1")

    # more songs sit behind the window now, yet no break moved with it
    assert queues._items == layout_before
    assert queues.update_calls == 1


async def test_queue_clear_and_refill_speaks_again(tmp_path: Path) -> None:
    """A queue clear followed by a refill must not leave the DJ permanently muted."""
    tracks = [_track(index) for index in range(10)]
    dummy = _make_replan_dj(
        tmp_path, list(tracks), current_index=5, index_in_buffer=5, host=_optional_host(3)
    )

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    assert queues.loads
    loaded_before_clear = len(queues.loads)

    # clearing the queue leaves nothing to plan against, so the pass is a no-op
    queues._items = []
    queues._queue.current_index = None
    queues._queue.index_in_buffer = None
    await dummy._replan_queue("queue-1")
    assert len(queues.loads) == loaded_before_clear

    fresh = [_track(index) for index in range(8)]
    queues._items = fresh
    queues._queue.current_index = 0
    queues._queue.index_in_buffer = 0
    await dummy._replan_queue("queue-1")

    new_loads = queues.loads[loaded_before_clear:]
    assert new_loads
    # the discarded break never aired, so nothing but the buffer guard holds the DJ back
    assert new_loads[0][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == fresh[2].queue_item_id


async def test_clear_and_refill_at_the_same_position_speaks_again(tmp_path: Path) -> None:
    """A clear and refill that lands the player back on the same position must not mute the DJ."""
    tracks = [_track(index) for index in range(10)]
    dummy = _make_replan_dj(tmp_path, list(tracks), host=_optional_host(3))

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    assert queues.loads
    loaded_before_clear = len(queues.loads)

    queues._items = []
    queues._queue.current_index = None
    queues._queue.index_in_buffer = None
    await dummy._replan_queue("queue-1")

    # same track count behind the window as before, so the offsets cannot tell them apart
    fresh = [_track(index) for index in range(8)]
    queues._items = fresh
    queues._queue.current_index = 0
    queues._queue.index_in_buffer = 0
    await dummy._replan_queue("queue-1")

    new_loads = queues.loads[loaded_before_clear:]
    assert new_loads
    assert new_loads[0][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == fresh[2].queue_item_id


async def test_a_break_that_aired_holds_nothing_after_a_clear(tmp_path: Path) -> None:
    """A clear and refill starts the guards fresh, even after a break the listener heard."""
    tracks = [_track(index) for index in range(10)]
    dummy = _make_replan_dj(tmp_path, list(tracks), host=_optional_host(3))

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    # playback reaches the track the first break announced, so that break has aired
    clip = next(item for item in queues._items if item.extra_attributes.get(ATTR_QUEUE_DJ))
    aired_index = next(
        index
        for index, item in enumerate(queues._items)
        if item.queue_item_id == clip.extra_attributes[ATTR_GAP_NEXT_ID]
    )
    clip.extra_attributes[ATTR_AIRED_AT] = 1000.0
    queues._queue.current_index = aired_index
    queues._queue.index_in_buffer = aired_index
    await dummy._replan_queue("queue-1")
    loaded_before_clear = len(queues.loads)

    queues._items = []
    queues._queue.current_index = None
    queues._queue.index_in_buffer = None
    await dummy._replan_queue("queue-1")

    fresh = [_track(index) for index in range(10)]
    queues._items = fresh
    queues._queue.current_index = 0
    queues._queue.index_in_buffer = 0
    await dummy._replan_queue("queue-1")

    new_loads = queues.loads[loaded_before_clear:]
    assert new_loads
    # the aired break left with the old queue, so nothing but the buffer guard holds the DJ back
    assert new_loads[0][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == fresh[2].queue_item_id


async def test_a_pending_break_at_the_buffer_edge_holds_nothing_after_a_clear(
    tmp_path: Path,
) -> None:
    """A clear that discards a break sitting right at the buffer edge frees its budget too."""
    tracks = [_track(index) for index in range(10)]
    dummy = _make_replan_dj(tmp_path, list(tracks), host=_optional_host(3))

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    # playback advances to the track right before the first staged clip, so the clip sits
    # one slot past the buffer and its event lands exactly on the recorded window start
    queues._queue.current_index = 1
    queues._queue.index_in_buffer = 1
    await dummy._replan_queue("queue-1")
    assert queues._items[2].extra_attributes.get(ATTR_QUEUE_DJ)
    loaded_before_clear = len(queues.loads)

    queues._items = []
    queues._queue.current_index = None
    queues._queue.index_in_buffer = None
    await dummy._replan_queue("queue-1")

    fresh = [_track(index) for index in range(8)]
    queues._items = fresh
    queues._queue.current_index = 0
    queues._queue.index_in_buffer = 0
    await dummy._replan_queue("queue-1")

    new_loads = queues.loads[loaded_before_clear:]
    assert new_loads
    # the discarded clip never aired, so nothing holds the DJ past the first allowed gap
    assert new_loads[0][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == fresh[2].queue_item_id


async def test_an_airing_break_still_holds_the_dj_back_when_the_tail_is_swapped(
    tmp_path: Path,
) -> None:
    """A break the player owns keeps its guard weight when every upcoming track is swapped."""
    tracks = [_track(index) for index in range(10)]
    dummy = _make_replan_dj(tmp_path, list(tracks), host=_optional_host(3))

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    # the first staged clip reaches the player and starts airing
    clip_index = next(
        index
        for index, item in enumerate(queues._items)
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    )
    queues._queue.current_index = clip_index
    queues._queue.index_in_buffer = clip_index
    await dummy._replan_queue("queue-1")
    loaded_before_swap = len(queues.loads)

    # everything behind the airing clip is swapped out, so no decided track is left
    head = queues._items[: clip_index + 1]
    fresh = [_track(20 + index) for index in range(8)]
    queues._items = [*head, *fresh]
    await dummy._replan_queue("queue-1")

    new_loads = queues.loads[loaded_before_swap:]
    assert new_loads
    # the listener is hearing that break right now, so the guard clears three songs later
    assert new_loads[0][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == fresh[3].queue_item_id


async def test_jump_to_top_plans_the_breaks_again_from_the_play_head(tmp_path: Path) -> None:
    """Jumping playback back to the top spaces the breaks from the new position on."""
    tracks = [_track(index) for index in range(10)]
    dummy = _make_replan_dj(
        tmp_path, list(tracks), current_index=5, index_in_buffer=5, host=_optional_host(3)
    )

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    assert queues.loads

    queues._queue.current_index = 0
    queues._queue.index_in_buffer = 0
    await dummy._replan_queue("queue-1")

    # the first gap clear of the buffer gets a break and the rest follow three songs apart,
    # which moves the pending break of the first pass
    assert [
        item.extra_attributes[ATTR_GAP_NEXT_ID]
        for item in queues._items
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    ] == [tracks[index].queue_item_id for index in (2, 5, 8)]


async def test_stepping_back_a_track_keeps_staged_breaks_apart(tmp_path: Path) -> None:
    """A break staged further down the queue still spaces the ones planned behind it."""
    tracks = [_track(index) for index in range(12)]
    dummy = _make_replan_dj(
        tmp_path, list(tracks), current_index=5, index_in_buffer=5, host=_optional_host(3)
    )

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues

    # the listener steps back a track, which reopens the gaps behind the staged clips
    queues._queue.current_index = 4
    queues._queue.index_in_buffer = 4
    await dummy._replan_queue("queue-1")

    clip_positions = [
        index
        for index, item in enumerate(queues._items)
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    ]
    for before, after in pairwise(clip_positions):
        tracks_between = sum(
            1
            for item in queues._items[before + 1 : after]
            if not item.extra_attributes.get(ATTR_QUEUE_DJ)
        )
        assert tracks_between >= 3


async def test_a_probed_duration_behind_the_play_head_moves_no_break(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A played track whose duration is corrected leaves the hourly spacing where it is."""
    now = 10_000_000.0
    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: now))
    tracks = [FakeQueueItem(f"Song {index}", duration=240) for index in range(14)]
    aired = _aired_news_clip(tracks[1].queue_item_id, aired_at=now - 30 * 60)
    dummy = _news_dj(tmp_path, [tracks[0], aired, *tracks[1:]], current_index=2, index_in_buffer=2)

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    layout_before = list(queues._items)
    assert queues.loads

    # a shorter probed duration replaces the estimate of a track that already played
    tracks[0].duration = 30
    await dummy._replan_queue("queue-1")

    assert queues._items == layout_before
    assert queues.update_calls == 1


async def test_hourly_host_speaks_again_after_a_clear_and_refill(tmp_path: Path) -> None:
    """A min_gap_minutes guard must not keep muting the DJ off the old queue's high-water mark."""
    old_items = [_track(index) for index in range(24)]
    dummy = _make_replan_dj(
        tmp_path, list(old_items), current_index=19, index_in_buffer=19, host=_hourly_host()
    )
    for section in _hourly_sections():
        dummy._sections[section["id"]] = section

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    assert queues.loads
    loaded_before_clear = len(queues.loads)

    queues._items = []
    queues._queue.current_index = None
    queues._queue.index_in_buffer = None
    await dummy._replan_queue("queue-1")
    assert len(queues.loads) == loaded_before_clear

    fresh = [_track(index) for index in range(6)]
    queues._items = fresh
    queues._queue.current_index = 0
    queues._queue.index_in_buffer = 0
    await dummy._replan_queue("queue-1")

    new_loads = queues.loads[loaded_before_clear:]
    assert new_loads
    # the discarded break never aired, so it spends none of the once-per-hour budget
    assert new_loads[0][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == fresh[2].queue_item_id


async def test_replacing_the_upcoming_tracks_reanchors_the_guard(tmp_path: Path) -> None:
    """Swapping every upcoming track leaves the DJ speaking at its normal gap, not silent."""
    tracks_v1 = [_track(index) for index in range(6)]
    dummy = _make_replan_dj(
        tmp_path, list(tracks_v1), current_index=0, index_in_buffer=0, host=_optional_host(2)
    )

    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    assert queues.loads
    loaded_after_pass1 = len(queues.loads)

    # the playing track stays, so the axis holds still and only the history's tracks go
    new_tail = [_track(20 + index) for index in range(5)]
    queues._items = [tracks_v1[0], *new_tail]
    await dummy._replan_queue("queue-1")

    new_loads = queues.loads[loaded_after_pass1:]
    assert new_loads
    assert new_loads[0][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == new_tail[1].queue_item_id


async def test_scheduled_replan_serves_requests_landing_during_a_pass(tmp_path: Path) -> None:
    """A replan request raised by the pass's own inserts is served and then converges."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    queues = dummy.player_queues
    queues.on_items_updated = lambda: dummy._schedule_replan("queue-1")

    dummy._schedule_replan("queue-1")
    await asyncio.gather(*dummy.mass.tasks)

    assert len(queues.loads) == 2
    assert dummy._dj_queues["queue-1"].replan_pending is False


async def test_failing_pass_leaves_the_dj_schedulable(tmp_path: Path) -> None:
    """A raising pass clears its request, does not retry, and recovers on a later event."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    working_build_program = dummy._build_program
    attempts: list[str] = []

    def _failing_build_program(_station: dict[str, Any], host: dict[str, Any]) -> dict[str, Any]:
        attempts.append(host["id"])
        # an event landing mid-pass re-requests a replan behind the still running task
        dummy._schedule_replan("queue-1")
        raise MusicAssistantError("misconfigured host")

    dummy._build_program = _failing_build_program  # type: ignore[method-assign, assignment]
    dummy._schedule_replan("queue-1")
    await asyncio.gather(*dummy.mass.tasks)

    assert attempts == ["rick"]
    assert dummy.player_queues.loads == []
    assert dummy._dj_queues["queue-1"].replan_pending is False

    dummy._build_program = working_build_program  # type: ignore[method-assign]
    dummy._schedule_replan("queue-1")
    await asyncio.gather(*dummy.mass.tasks)

    assert len(dummy.player_queues.loads) == 2


async def test_failing_pass_clears_the_state_the_queue_was_rearmed_with(tmp_path: Path) -> None:
    """A re-arm during a failing pass must leave the new state schedulable, not the old one."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    old_state = dummy._dj_queues["queue-1"]
    working_build_program = dummy._build_program

    def _failing_build_program(_station: dict[str, Any], host: dict[str, Any]) -> dict[str, Any]:
        # set_queue_dj re-arms the queue mid-pass, marks the fresh state plannable once its
        # clip cleanup ran, and latches its request onto the still running task
        dummy._arm_dj_state("queue-1", host["id"]).ready = True
        dummy._schedule_replan("queue-1")
        raise MusicAssistantError("misconfigured host")

    dummy._build_program = _failing_build_program  # type: ignore[method-assign, assignment]
    dummy._schedule_replan("queue-1")
    await asyncio.gather(*dummy.mass.tasks)

    new_state = dummy._dj_queues["queue-1"]
    assert new_state is not old_state
    assert new_state.replan_pending is False

    dummy._build_program = working_build_program  # type: ignore[method-assign]
    dummy._schedule_replan("queue-1")
    await asyncio.gather(*dummy.mass.tasks)

    assert len(dummy.player_queues.loads) == 2


async def test_unloading_provider_schedules_no_replans(tmp_path: Path) -> None:
    """An unloading provider starts no new replan work."""
    dummy = _make_replan_dj(tmp_path, [_track(index) for index in range(4)])
    dummy._unloading = True

    dummy._schedule_replan("queue-1")

    assert dummy.mass.tasks == []
    state = dummy._dj_queues["queue-1"]
    assert state.replan_pending is False
    assert state.task is None


async def test_injection_rereads_a_guard_that_moved_during_the_pass(tmp_path: Path) -> None:
    """A guard that advanced while the pass awaited is honoured by the injections."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks), current_index=0, index_in_buffer=0)
    prepare_runtime_tokens = dummy._prepare_runtime_tokens

    async def _slow_prepare(program: dict[str, Any]) -> dict[str, str]:
        # stands in for a slow token source: the player buffers ahead while we wait
        dummy.player_queues._queue.index_in_buffer = 1
        return await prepare_runtime_tokens(program)

    dummy._prepare_runtime_tokens = _slow_prepare  # type: ignore[method-assign]
    await dummy._replan_queue("queue-1")

    queues = dummy.player_queues
    assert len(queues.loads) == 1
    assert queues.loads[0][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == tracks[3].queue_item_id


async def test_stale_pass_inserts_nothing_after_a_mid_pass_dj_switch(tmp_path: Path) -> None:
    """A pass that resumes after set_queue_dj replaced its state must not insert clips."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    old_state = dummy._dj_queues["queue-1"]
    prepare_runtime_tokens = dummy._prepare_runtime_tokens

    daisy = _must_host()
    daisy["id"] = "daisy"
    dummy._hosts["daisy"] = daisy

    async def _switch_mid_pass(program: dict[str, Any]) -> dict[str, str]:
        # stands in for set_queue_dj swapping this queue to another host while the
        # in-flight pass is still awaiting a slow runtime token fetch
        dummy._arm_dj_state("queue-1", "daisy")
        return await prepare_runtime_tokens(program)

    dummy._prepare_runtime_tokens = _switch_mid_pass  # type: ignore[method-assign]
    await dummy._replan_queue("queue-1")

    assert dummy.player_queues.loads == []
    new_state = dummy._dj_queues["queue-1"]
    assert new_state is not old_state


async def test_replan_holds_off_until_the_switch_cleanup_ran(tmp_path: Path) -> None:
    """A pass entering between arming a host and clearing the old clips must not plan."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    # stands in for set_queue_dj arming the new host while a drain task is already awake
    state = dummy._arm_dj_state("queue-1", "rick")
    state.replan_pending = True

    await dummy._replan_queue("queue-1")

    assert dummy.player_queues.loads == []
    # the request is dropped, not kept, or the drain loop would spin on the bail
    assert state.replan_pending is False


async def test_switch_refills_the_gaps_its_own_cleanup_frees(tmp_path: Path) -> None:
    """A replan racing a host switch must not leave the gaps its cleanup frees unplanned."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    old_clip_ids = {
        item.queue_item_id
        for item in queues.items("queue-1")
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    }
    assert len(old_clip_ids) == 2  # sanity: rick filled both gaps

    daisy = _must_host()
    daisy["id"] = "daisy"
    dummy._hosts["daisy"] = daisy
    write_queue_dj = dummy._write_queue_dj

    async def _write_and_replan() -> None:
        # a queue event wakes the drain task while the switch sits between arming the new
        # state and clearing the previous host's clips
        await write_queue_dj()
        await dummy._replan_queue("queue-1")

    dummy._write_queue_dj = _write_and_replan  # type: ignore[method-assign]
    await dummy.set_queue_dj("queue-1", "daisy")
    await asyncio.gather(*dummy.mass.tasks)

    assert old_clip_ids <= set(queues.deleted)
    remaining = [
        item for item in queues.items("queue-1") if item.extra_attributes.get(ATTR_QUEUE_DJ)
    ]
    assert len(remaining) == 2
    for clip in remaining:
        assert clip.extra_attributes[ATTR_HOST_ID] == "daisy"


async def test_a_failing_switch_cleanup_leaves_no_armed_state(tmp_path: Path) -> None:
    """A switch whose cleanup blows up must not leave behind a state that can never plan."""
    dummy = _make_replan_dj(tmp_path, [_track(index) for index in range(3)])
    daisy = _must_host()
    daisy["id"] = "daisy"
    dummy._hosts["daisy"] = daisy

    def _failing_cleanup(queue_id: str) -> None:  # noqa: ARG001
        raise MusicAssistantError("queue layer is unhappy")

    dummy._remove_pending_dj_clips = _failing_cleanup  # type: ignore[method-assign]

    with pytest.raises(MusicAssistantError):
        await dummy.set_queue_dj("queue-1", "daisy")

    assert dummy._dj_queues == {}
    assert dummy.mass.tasks == []


async def test_a_rejected_clip_keeps_no_guard_history(tmp_path: Path) -> None:
    """A merged clip the splice rejects must not block its own sections from airing later."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks), host=_hourly_host())
    for section in _hourly_sections():
        dummy._sections[section["id"]] = section
    state = dummy._dj_queues["queue-1"]
    # an intro is never replaced by a between-songs break, so the gap it holds is occupied
    occupant = _dj_clip(tracks[2].queue_item_id, state.dj_session_id)
    occupant.extra_attributes[ATTR_SLOT_WHEN] = "start_of_playlist"
    dummy.player_queues._items = [tracks[0], tracks[1], occupant, tracks[2], tracks[3]]
    await dummy._replan_queue("queue-1")

    assert dummy.player_queues.loads == []

    # the player moves on, so both sections get a fresh gap to air in
    dummy.player_queues._queue.current_index = 1
    dummy.player_queues._queue.index_in_buffer = 1
    await dummy._replan_queue("queue-1")

    assert len(dummy.player_queues.loads) == 1
    clip = dummy.player_queues.loads[0][0][0]
    assert clip.name == "Weather + News"
    assert clip.extra_attributes[ATTR_GAP_NEXT_ID] == tracks[3].queue_item_id


async def test_a_pass_applies_all_its_clips_in_one_queue_update(tmp_path: Path) -> None:
    """A whole window of clips reaches the clients as one update, not one per clip."""
    tracks = [_track(index) for index in range(6)]
    dummy = _make_replan_dj(tmp_path, list(tracks))

    await dummy._replan_queue("queue-1")

    queues = dummy.player_queues
    assert len(queues.loads) == 4  # one clip per plannable gap
    assert queues.update_calls == 1
    for clip_items, _index in queues.loads:
        clip = clip_items[0]
        target = next(
            item
            for item in queues.items("queue-1")
            if item.queue_item_id == clip.extra_attributes[ATTR_GAP_NEXT_ID]
        )
        # sharing the target's sort index keeps the clip next to it when un-shuffling
        assert clip.sort_index == target.sort_index


async def test_a_switch_clears_and_refills_in_one_update_per_phase(tmp_path: Path) -> None:
    """The cleanup and the refill of a switch each replace the queue exactly once."""
    tracks = [_track(index) for index in range(6)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    assert queues.update_calls == 1
    daisy = _must_host()
    daisy["id"] = "daisy"
    dummy._hosts["daisy"] = daisy

    await dummy.set_queue_dj("queue-1", "daisy")

    assert queues.update_calls == 2
    assert len(queues.deleted) == 4

    await asyncio.gather(*dummy.mass.tasks)

    assert queues.update_calls == 3
    assert len(queues.loads) == 8


async def test_a_vanished_target_leaves_its_gap_open(tmp_path: Path) -> None:
    """A gap whose target left the queue mid-pass stays open, so its return is planned."""
    tracks = [_track(index) for index in range(6)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    prepare_runtime_tokens = dummy._prepare_runtime_tokens

    async def _slow_prepare(program: dict[str, Any]) -> dict[str, str]:
        # stands in for a slow token source: the planned tracks are already fixed when the
        # user removes one of them from the queue
        dummy.player_queues.update_items(
            "queue-1",
            [item for item in dummy.player_queues.items("queue-1") if item is not tracks[3]],
        )
        return await prepare_runtime_tokens(program)

    dummy._prepare_runtime_tokens = _slow_prepare  # type: ignore[method-assign]
    await dummy._replan_queue("queue-1")

    queues = dummy.player_queues
    announced = {items[0].extra_attributes[ATTR_GAP_NEXT_ID] for items, _ in queues.loads}
    assert announced == {
        tracks[2].queue_item_id,
        tracks[4].queue_item_id,
        tracks[5].queue_item_id,
    }

    # the track returns, as a reorder that rebuilds the queue does
    dummy._prepare_runtime_tokens = prepare_runtime_tokens  # type: ignore[method-assign]
    queues._items.append(tracks[3])
    await dummy._replan_queue("queue-1")

    assert queues.loads[-1][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == tracks[3].queue_item_id


async def test_reordering_the_queue_keeps_the_moved_gaps_plannable(tmp_path: Path) -> None:
    """Shuffling new tracks into the upcoming items must not hide the moved gaps for good."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    assert len(queues.loads) == 2
    clips = {
        item.extra_attributes[ATTR_GAP_NEXT_ID]: item
        for item in queues.items("queue-1")
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    }

    # shuffle on add: the new tracks land in front of the old ones, moving the previously
    # last planned track to the very back. the clips travelled along with their own track
    extra = [_track(4), _track(5)]
    queues._items = [
        tracks[0],
        extra[0],
        tracks[1],
        extra[1],
        clips[tracks[2].queue_item_id],
        tracks[2],
        clips[tracks[3].queue_item_id],
        tracks[3],
    ]
    await dummy._replan_queue("queue-1")

    assert queues.deleted == []
    announced = {items[0].extra_attributes[ATTR_GAP_NEXT_ID] for items, _ in queues.loads[2:]}
    assert announced == {tracks[1].queue_item_id, extra[1].queue_item_id}


async def test_appending_a_batch_plans_only_the_new_gaps(tmp_path: Path) -> None:
    """A batch appended to a progressive queue is planned without re-rolling settled gaps."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues

    extra = [_track(4), _track(5)]
    queues._items.extend(extra)
    await dummy._replan_queue("queue-1")

    assert len(queues.loads) == 4
    announced = {items[0].extra_attributes[ATTR_GAP_NEXT_ID] for items, _ in queues.loads[2:]}
    assert announced == {extra[0].queue_item_id, extra[1].queue_item_id}
    # the settled gaps keep their clips
    assert queues.deleted == []


async def test_a_repaired_clip_reopens_its_gap(tmp_path: Path) -> None:
    """A clip the repair drops leaves its gap open, so a later pass fills it again."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    stale = next(
        item
        for item in queues.items("queue-1")
        if item.extra_attributes.get(ATTR_GAP_NEXT_ID) == tracks[3].queue_item_id
    )

    # a queue edit moved the clip away from the track it announces
    queues._items = [item for item in queues._items if item is not stale] + [stale]
    await dummy._replan_queue("queue-1")

    assert queues.deleted == [stale.queue_item_id]
    assert queues.loads[-1][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == tracks[3].queue_item_id


async def test_replan_injects_nothing_while_the_dj_is_paused(tmp_path: Path) -> None:
    """A DJ in its render cool-down plans no breaks, and plans again once it is over."""
    dummy = _make_replan_dj(tmp_path, [_track(index) for index in range(4)])
    state = dummy._dj_queues["queue-1"]
    loop = asyncio.get_running_loop()
    state.render_health.cooldown_until = loop.time() + 100

    await dummy._replan_queue("queue-1")
    assert dummy.player_queues.loads == []

    state.render_health.cooldown_until = loop.time() - 1
    await dummy._replan_queue("queue-1")
    assert len(dummy.player_queues.loads) == 2


async def test_pausing_the_dj_drops_its_pending_clips_and_books_a_replan(tmp_path: Path) -> None:
    """A paused DJ takes its unaired breaks out, reopens their gaps and books the next pass."""
    tracks = [_track(index) for index in range(6)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    loading, *pending = [item for item in queues._items if item.extra_attributes.get(ATTR_QUEUE_DJ)]
    assert len(pending) == 3
    # the player moves on to the track before the first break: that break sits right after
    # the guard, in the slot the queue is loading when its render fails
    queues._queue.current_index = 1
    queues._queue.index_in_buffer = 1
    await dummy._replan_queue("queue-1")

    dummy._pause_queue_dj("queue-1", loading.queue_item_id)

    assert queues.deleted == [clip.queue_item_id for clip in pending]
    assert queues._items[2] is loading
    assert dummy.mass.timers == [
        (
            RENDER_COOLDOWN_SECONDS,
            dummy._schedule_replan,
            ("queue-1",),
            "ai_radio_dj_cooldown_queue-1",
        )
    ]
    # the gaps of the breaks taken out are open again for the pass that ends the pause
    await dummy._replan_queue("queue-1")
    assert {items[0].extra_attributes[ATTR_GAP_NEXT_ID] for items, _ in queues.loads[-3:]} == {
        clip.extra_attributes[ATTR_GAP_NEXT_ID] for clip in pending
    }


async def test_pausing_keeps_a_failed_clip_that_sits_past_the_guard_slot(tmp_path: Path) -> None:
    """A clip the queue reached behind an unplayable track stays, so the queue's walk holds."""
    tracks = [_track(index) for index in range(6)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    airing, failed, *pending = [
        item for item in queues._items if item.extra_attributes.get(ATTR_QUEUE_DJ)
    ]
    # the first break is on air and the track behind it could not be loaded, so the queue
    # walked on to the second break, whose render is the failure that pauses the DJ
    queues._queue.current_index = queues._items.index(airing)
    queues._queue.index_in_buffer = queues._queue.current_index
    await dummy._replan_queue("queue-1")

    dummy._pause_queue_dj("queue-1", failed.queue_item_id)

    assert queues.deleted == [clip.queue_item_id for clip in pending]
    assert airing in queues._items
    assert failed in queues._items


async def test_pausing_forgets_the_failed_breaks_history_without_later_clips(
    tmp_path: Path,
) -> None:
    """A failed break with nothing pending behind it still loses its guard weight."""
    tracks = [_track(index) for index in range(9)]
    dummy = _make_replan_dj(tmp_path, list(tracks), host=_optional_host(3))
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    *_aired, failed = [item for item in queues._items if item.extra_attributes.get(ATTR_QUEUE_DJ)]
    assert failed.extra_attributes[ATTR_GAP_NEXT_ID] == tracks[8].queue_item_id
    # the player is on the track right before the last break, which is the one that fails
    queues._queue.current_index = queues._items.index(failed) - 1
    queues._queue.index_in_buffer = queues._queue.current_index

    dummy._pause_queue_dj("queue-1", failed.queue_item_id)

    assert queues.deleted == []
    # the queue skips the failed break and more tracks arrive once the pause is over
    queues._queue.current_index = queues._items.index(tracks[8])
    queues._queue.index_in_buffer = queues._queue.current_index
    extra = [_track(9 + index) for index in range(4)]
    queues._items.extend(extra)
    await dummy._replan_queue("queue-1")

    # the failed break never aired, so the first gap clear of the buffer guard gets a break
    assert queues.loads[-1][0][0].extra_attributes[ATTR_GAP_NEXT_ID] == extra[1].queue_item_id


async def test_a_pass_in_flight_when_the_pause_starts_injects_nothing(tmp_path: Path) -> None:
    """A replan suspended on its token fetch while the DJ pauses puts no breaks back."""
    dummy = _make_replan_dj(tmp_path, [_track(index) for index in range(4)])
    state = dummy._dj_queues["queue-1"]
    prepare_tokens = dummy._prepare_runtime_tokens

    async def _pause_mid_pass(program: dict[str, Any]) -> dict[str, str]:
        state.render_health.cooldown_until = asyncio.get_running_loop().time() + 100
        return await prepare_tokens(program)

    dummy._prepare_runtime_tokens = _pause_mid_pass  # type: ignore[method-assign]

    await dummy._replan_queue("queue-1")

    assert dummy.player_queues.loads == []


async def test_replan_keeps_state_when_the_queue_is_not_registered_yet(tmp_path: Path) -> None:
    """A queue that has not registered yet is not treated as a vanished queue."""
    dummy = _make_replan_dj(tmp_path, [_track(index) for index in range(4)])
    # the boot-time replan runs before on_player_register created the queue
    dummy.player_queues._queue = FakeQueue("some-other-queue", None, None)
    dummy._dj_file.write_text("untouched")

    await dummy._replan_queue("queue-1")

    assert "queue-1" in dummy._dj_queues
    assert dummy._dj_file.read_text() == "untouched"


async def test_queue_added_event_replans_an_armed_queue(tmp_path: Path) -> None:
    """A queue registering after the provider loaded resumes injection on its own."""
    tracks = [_track(index) for index in range(4)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    dummy.player_queues._queue = FakeQueue("some-other-queue", None, None)
    await dummy._replan_queue("queue-1")
    assert dummy.player_queues.loads == []

    dummy.player_queues._queue = FakeQueue("queue-1", 0, 0)
    await dummy._on_dj_queue_event(
        cast("Any", SimpleNamespace(event=EventType.QUEUE_ADDED, object_id="queue-1"))
    )
    await asyncio.gather(*dummy.mass.tasks)

    assert len(dummy.player_queues.loads) == 2


async def test_dj_clip_is_sound_effect_media_type(tmp_path: Path) -> None:
    """A DJ clip's media item is a SoundEffect, the type the dynamic pool exclusions key on."""
    dummy = _make_replan_dj(tmp_path, [])
    section = PlannedSection(
        order=0,
        clip_id="dj_clip_1",
        section_id="Song_Transition",
        section_name="Song Transition",
        when="between_songs",
        insert_at_index=0,
        prompt="",
        max_chars=200,
        web_search_mode="disabled",
    )
    clip = dummy._section_to_clip_item("queue-1", "sess", {"id": "", "host_id": "rick"}, section)
    assert clip.media_item is not None
    assert clip.media_item.media_type == MediaType.SOUND_EFFECT


async def test_set_queue_dj_emits_a_queue_dj_hint_on_enable_and_disable(tmp_path: Path) -> None:
    """Arming and disarming a queue DJ each announce one refetch hint."""
    dummy = DummyQueueDJ(tmp_path)

    await dummy.set_queue_dj("queue-1", "rick")
    await dummy.set_queue_dj("queue-1", None)

    assert dummy.provider_events == [
        {"event": EVENT_QUEUE_DJ_UPDATED},
        {"event": EVENT_QUEUE_DJ_UPDATED},
    ]


async def test_set_queue_dj_announces_the_rollback(tmp_path: Path) -> None:
    """A failed arm rolls the state back, and clients are told to refetch that too."""

    class FailingCleanupQueueDJ(DummyQueueDJ):
        def _remove_pending_dj_clips(self, queue_id: str) -> None:
            """Fail the clip cleanup that follows the persisted arm."""
            raise RuntimeError("cleanup failed")

    dummy = FailingCleanupQueueDJ(tmp_path)

    with pytest.raises(RuntimeError):
        await dummy.set_queue_dj("queue-1", "rick")

    assert "queue-1" not in dummy._dj_queues
    # one hint for the persisted arm, one for the rollback that undid it in memory
    assert dummy.provider_events == [
        {"event": EVENT_QUEUE_DJ_UPDATED},
        {"event": EVENT_QUEUE_DJ_UPDATED},
    ]


async def test_player_removed_emits_a_queue_dj_hint(tmp_path: Path) -> None:
    """Dropping the DJ of a removed player announces a refetch hint."""
    dummy = DummyQueueDJ(tmp_path)
    await dummy.set_queue_dj("queue-1", "rick")
    dummy.provider_events.clear()

    await dummy._on_dj_queue_event(_player_removed("queue-1"))

    assert "queue-1" not in dummy._dj_queues
    assert dummy.provider_events == [{"event": EVENT_QUEUE_DJ_UPDATED}]

    fresh = DummyQueueDJ(tmp_path)
    await fresh._load_queue_dj()
    assert "queue-1" not in fresh._dj_queues


def _show_host() -> dict[str, Any]:
    """Return a host that opens a show, links every two songs and closes the show."""
    host = _must_host()
    host["section_order"] = [
        {"when": when, "flow": [{"MUST": "Song_Transition"}]}
        for when in ("start_of_playlist", "between_songs", "end_of_playlist")
    ]
    return host


def _make_show_dj(
    tmp_path: Path, items: list[FakeQueueItem], current_index: int | None = None
) -> ReplanQueueDJ:
    """Build a replan harness, with no DJ armed, whose queue plays show morning_show."""
    sources = [SimpleNamespace(uri="ai_radio_test://radio/morning_show")]
    queue = FakeQueue("queue-1", current_index, None, sources=sources)
    dj = ReplanQueueDJ(tmp_path, queue, items, _show_host())
    dj._stations["morning_show"] = {"id": "morning_show", "host_id": "rick"}
    return dj


def _layout(dj: ReplanQueueDJ) -> list[str]:
    """Return the queue as song ids, with a clip shown as the song it announces or as outro."""
    return [
        f"dj>{item.extra_attributes.get(ATTR_GAP_NEXT_ID) or 'outro'}"
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
        else item.queue_item_id
        for item in dj.player_queues.items("queue-1")
    ]


def _show_layout(tracks: list[FakeQueueItem]) -> list[str]:
    """Return the layout of a fully planned show over the given tracks."""
    return [
        *(
            entry
            for track in tracks
            for entry in (f"dj>{track.queue_item_id}", track.queue_item_id)
        ),
        "dj>outro",
    ]


def _gate_dj_writes(dj: ReplanQueueDJ) -> asyncio.Event:
    """Hold every queue DJ file write until the returned gate opens."""
    gate = asyncio.Event()
    write_json_file = dj._write_json_file

    async def _gated_write(target: Path, payload: dict[str, Any]) -> None:
        await gate.wait()
        await write_json_file(target, payload)

    dj._write_json_file = _gated_write  # type: ignore[method-assign]
    return gate


async def test_a_show_opens_with_an_intro_and_links_its_first_songs(tmp_path: Path) -> None:
    """Before a show plays, its host's intro and the transitions from the first song are in."""
    tracks = [_track(index) for index in range(3)]
    # a replace leaves the queue's old position behind until playback starts
    dj = _make_show_dj(tmp_path, list(tracks), current_index=2)

    await dj.on_queue_start("queue-1", 0)

    assert _layout(dj) == _show_layout(tracks)
    state = dj._dj_queues["queue-1"]
    assert (state.host_id, state.station_id, state.ready) == ("rick", "morning_show", True)
    assert dj._armed_show_queues["queue-1"] == "morning_show"
    assert dj.mass.boundary_mix_calls == [("queue-1", False)]
    assert dj.mass.kept_players == ["queue-1"]
    fresh = _make_show_dj(tmp_path, [])
    await fresh._load_queue_dj()
    assert fresh._dj_queues["queue-1"].station_id == "morning_show"


async def test_a_single_track_show_gets_its_intro_and_outro(tmp_path: Path) -> None:
    """A show of one song still opens with an intro, which an outro at the tail cannot block."""
    tracks = [_track(0)]
    dj = _make_show_dj(tmp_path, list(tracks))

    await dj.on_queue_start("queue-1", 0)

    assert _layout(dj) == _show_layout(tracks)


async def test_a_host_picked_by_hand_is_left_alone_when_a_show_starts(tmp_path: Path) -> None:
    """A DJ picked by hand keeps the queue, and the show start plans nothing for it."""
    tracks = [_track(index) for index in range(2)]
    dj = _make_show_dj(tmp_path, list(tracks))
    state = dj._arm_dj_state("queue-1", "rick")
    state.ready = True

    await dj.on_queue_start("queue-1", 0)

    assert dj._dj_queues["queue-1"] is state
    assert _layout(dj) == [track.queue_item_id for track in tracks]


async def test_a_show_restart_keeps_a_dj_that_was_switched_off(tmp_path: Path) -> None:
    """A DJ switched off by hand during a show stays off when that show is started again."""
    tracks = [_track(index) for index in range(2)]
    dj = _make_show_dj(tmp_path, list(tracks))
    dj._armed_show_queues["queue-1"] = "morning_show"

    await dj.on_queue_start("queue-1", 0)

    assert "queue-1" not in dj._dj_queues
    assert _layout(dj) == [track.queue_item_id for track in tracks]


async def test_a_show_restart_replaces_the_clips_of_its_previous_play(tmp_path: Path) -> None:
    """A restarted show keeps the host it was switched to and none of its earlier clips."""
    tracks = [_track(index) for index in range(3)]
    stale = _dj_clip(tracks[2].queue_item_id, "previous-session")
    dj = _make_show_dj(tmp_path, [*tracks[:2], stale, tracks[2]])
    dj._hosts["daisy"] = {**_show_host(), "id": "daisy"}
    dj._arm_dj_state("queue-1", "daisy", "morning_show").ready = True

    await dj.on_queue_start("queue-1", 0)

    state = dj._dj_queues["queue-1"]
    assert state.host_id == "daisy"
    assert _layout(dj) == _show_layout(tracks)
    assert {
        item.extra_attributes[ATTR_SESSION_ID]
        for item in dj.player_queues.items("queue-1")
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    } == {state.dj_session_id}


async def test_a_show_opens_while_its_event_driven_arm_is_still_writing(tmp_path: Path) -> None:
    """The queue's own events arm the DJ first, but the opening is still planned and kept."""
    tracks = [_track(index) for index in range(3)]
    dj = _make_show_dj(tmp_path, list(tracks))
    gate = _gate_dj_writes(dj)
    arm = asyncio.create_task(dj._ensure_show_dj("queue-1"))
    await asyncio.sleep(0)
    assert not dj._dj_queues["queue-1"].ready

    opening = asyncio.create_task(dj.on_queue_start("queue-1", 0))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(arm, opening)
    await asyncio.gather(*dj.mass.tasks)

    assert _layout(dj) == _show_layout(tracks)
    assert dj._dj_queues["queue-1"].ready


async def test_a_show_replacing_another_keeps_its_opening(tmp_path: Path) -> None:
    """An event-driven arm queued behind the old show's detach leaves the new opening alone."""
    tracks = [_track(index) for index in range(3)]
    dj = _make_show_dj(tmp_path, list(tracks))
    dj._stations["evening_show"] = {"id": "evening_show", "host_id": "rick"}
    old_show = dj._arm_dj_state("queue-1", "rick")
    old_show.station_id = "evening_show"
    old_show.ready = True
    dj._armed_show_queues["queue-1"] = "evening_show"
    gate = _gate_dj_writes(dj)
    event = MassEvent(EventType.QUEUE_ITEMS_UPDATED, "queue-1")
    detach = asyncio.create_task(dj._on_dj_queue_event(event))
    await asyncio.sleep(0)
    arm = asyncio.create_task(dj._on_dj_queue_event(event))
    await asyncio.sleep(0)

    opening = asyncio.create_task(dj.on_queue_start("queue-1", 0))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(detach, arm, opening)
    await asyncio.gather(*dj.mass.tasks)

    assert _layout(dj) == _show_layout(tracks)
    assert dj._dj_queues["queue-1"].station_id == "morning_show"


async def test_a_show_added_to_a_playing_queue_gets_its_picture_on_the_first_break(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The breaks planned while a show joins a playing queue carry the show's own picture."""
    dj = _make_show_dj(tmp_path, [_track(index) for index in range(2)], current_index=0)
    dj.player_queues._queue.state = PlaybackState.PLAYING
    uploaded = MediaItemImage(
        type=ImageType.THUMB,
        path="custom_images/ai_radio.morning_show.abc.png",
        provider="builtin",
        remotely_accessible=False,
    )
    dj._stations["morning_show"]["image"] = uploaded.to_dict()

    def _create_task(
        target: Coroutine[Any, Any, Any], task_id: str | None = None
    ) -> asyncio.Task[Any]:
        # the server starts its tasks eagerly, so the first pass runs inside the arm
        return asyncio.Task(target, name=task_id, eager_start=True)

    monkeypatch.setattr(dj.mass, "create_task", _create_task)

    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_ITEMS_UPDATED, "queue-1"))

    clips = [
        item
        for item in dj.player_queues.items("queue-1")
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    ]
    assert clips
    assert [clip.media_item.metadata.images for clip in clips] == [[uploaded]] * len(clips)


async def test_a_regular_pass_after_the_opening_changes_nothing(tmp_path: Path) -> None:
    """Once playback started on the intro, the next pass finds every gap of the show decided."""
    tracks = [_track(index) for index in range(3)]
    dj = _make_show_dj(tmp_path, list(tracks))
    await dj.on_queue_start("queue-1", 0)
    update_calls = dj.player_queues.update_calls
    dj.player_queues._queue.current_index = 0
    dj.player_queues._queue.index_in_buffer = 0

    await dj._replan_queue("queue-1")

    assert _layout(dj) == _show_layout(tracks)
    assert dj.player_queues.update_calls == update_calls


def _news_dj(tmp_path: Path, items: list[FakeQueueItem], **kwargs: Any) -> ReplanQueueDJ:
    """Build a replan harness whose host airs the news at every gap, at most once an hour."""
    host = _hourly_host()
    host["section_ids"] = ["News", "Smoother"]
    host["section_order"][0]["flow"] = [
        {"OPTIONAL": {"section": "News", "chance": 1.0, "guards": {"min_gap_minutes": 60}}}
    ]
    dummy = _make_replan_dj(tmp_path, items, host=host, **kwargs)
    for section in _hourly_sections():
        dummy._sections[section["id"]] = section
    return dummy


def _aired_news_clip(gap_next_id: str, aired_at: float) -> FakeQueueItem:
    """Return a news clip that aired at the given wall-clock time."""
    return FakeQueueItem(
        "News",
        duration=30,
        extra={
            ATTR_QUEUE_DJ: True,
            ATTR_GAP_NEXT_ID: gap_next_id,
            ATTR_SECTION_IDS: "News",
            ATTR_SLOT_WHEN: "between_songs",
            ATTR_AIRED_AT: aired_at,
        },
    )


def _news_minute_gaps(items: list[FakeQueueItem]) -> list[float]:
    """Return the minutes of music between consecutive DJ clips in the queue."""
    minute = 0.0
    clip_minutes: list[float] = []
    for item in items:
        if item.extra_attributes.get(ATTR_QUEUE_DJ):
            clip_minutes.append(minute)
        else:
            minute += (item.duration or 0) / 60
    return [after - before for before, after in pairwise(clip_minutes)]


@pytest.mark.parametrize("seed", range(20))
async def test_hourly_news_spacing_survives_mixed_in_adds(tmp_path: Path, seed: int) -> None:
    """News clips stay 60 minutes of music apart after adds are mixed into the queue."""
    rng = random.Random(seed)  # noqa: S311
    counter = iter(range(1000))

    def track() -> FakeQueueItem:
        return FakeQueueItem(f"Song {next(counter)}", duration=240)

    dummy = _news_dj(tmp_path, [track() for _ in range(25)])
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues

    # the queue sizes of the reported case: 25, then 38, 47 and 64 tracks
    for batch in (13, 9, 17):
        items = list(queues._items)
        for _ in range(batch):
            items.insert(rng.randint(2, len(items)), track())
        queues._items = items
        await dummy._replan_queue("queue-1")

    assert all(round(gap) >= 60 for gap in _news_minute_gaps(queues._items))


@pytest.mark.parametrize("seed", range(20))
async def test_hourly_news_spacing_survives_a_shuffle(tmp_path: Path, seed: int) -> None:
    """News clips stay 60 minutes of music apart after the upcoming items are shuffled."""
    rng = random.Random(seed)  # noqa: S311
    tracks = [FakeQueueItem(f"Song {index}", duration=240) for index in range(40)]
    dummy = _news_dj(tmp_path, tracks)
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues

    for _ in range(3):
        upcoming = queues._items[2:]
        rng.shuffle(upcoming)
        queues._items = [*queues._items[:2], *upcoming]
        await dummy._replan_queue("queue-1")

    assert _news_minute_gaps(queues._items)
    assert all(round(gap) >= 60 for gap in _news_minute_gaps(queues._items))


async def test_a_dj_clip_is_stamped_once_per_play(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clip a playing queue is on gets its aired stamp and persist signal once per play."""
    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: 1000.0))
    tracks = [_track(index) for index in range(3)]
    dummy = _make_replan_dj(tmp_path, [])
    clip = _dj_clip(tracks[1].queue_item_id, dummy._dj_queues["queue-1"].dj_session_id)
    dummy.player_queues._items = [tracks[0], clip, *tracks[1:]]
    queue = dummy.player_queues._queue
    queue.current_index = 1
    queue.current_item = clip
    queue.state = PlaybackState.PLAYING
    event = MassEvent(EventType.QUEUE_UPDATED, "queue-1")

    await dummy._on_dj_queue_event(event)

    assert clip.extra_attributes[ATTR_AIRED_AT] == 1000.0
    assert dummy.player_queues.signals == [("queue-1", True)]

    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: 2000.0))
    await dummy._on_dj_queue_event(event)
    await asyncio.gather(*dummy.mass.tasks)

    assert clip.extra_attributes[ATTR_AIRED_AT] == 1000.0
    assert dummy.player_queues.signals == [("queue-1", True)]

    # the queue moves on and later comes back to the clip, which airs it a second time
    queue.current_index = 2
    queue.current_item = tracks[1]
    await dummy._on_dj_queue_event(event)
    queue.current_index = 1
    queue.current_item = clip
    await dummy._on_dj_queue_event(event)
    await asyncio.gather(*dummy.mass.tasks)

    assert clip.extra_attributes[ATTR_AIRED_AT] == 2000.0


@pytest.mark.parametrize(
    ("aired_minutes_ago", "expected_track"),
    # track k starts 4 * (k - 1) minutes from now, the playing track 1 ends in 4 minutes
    [(30, 9), (61, 3)],
    ids=["32 minutes from now is the first gap past the hour", "the first plannable gap"],
)
async def test_the_hourly_guard_counts_wall_clock_minutes_since_the_aired_break(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, aired_minutes_ago: int, expected_track: int
) -> None:
    """The next news lands at the first gap more than 60 minutes after the last one aired."""
    now = 10_000_000.0
    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: now))
    tracks = [FakeQueueItem(f"Song {index}", duration=240) for index in range(14)]
    aired = _aired_news_clip(tracks[1].queue_item_id, aired_at=now - aired_minutes_ago * 60)
    dummy = _news_dj(tmp_path, [tracks[0], aired, *tracks[1:]], current_index=2, index_in_buffer=2)

    await dummy._replan_queue("queue-1")

    first_news = dummy.player_queues.loads[0][0][0]
    assert first_news.extra_attributes[ATTR_GAP_NEXT_ID] == tracks[expected_track].queue_item_id


async def test_the_hourly_guard_holds_across_a_queue_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """News that aired keeps its hour when a new queue replaces the one it aired in."""
    now = 10_000_000.0
    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: now))
    old = [FakeQueueItem(f"Old {index}", duration=240) for index in range(3)]
    clip = _aired_news_clip(old[1].queue_item_id, aired_at=0.0)
    dummy = _news_dj(tmp_path, [old[0], clip, *old[1:]], current_index=1, index_in_buffer=1)
    queues = dummy.player_queues
    queues._queue.current_item = clip
    queues._queue.state = PlaybackState.PLAYING
    await dummy._on_dj_queue_event(MassEvent(EventType.QUEUE_UPDATED, "queue-1"))
    await asyncio.gather(*dummy.mass.tasks)
    assert clip.extra_attributes[ATTR_AIRED_AT] == now

    # ten minutes later a new queue replaces the old one: track k starts 4 * k minutes on
    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: now + 600))
    fresh = [FakeQueueItem(f"Song {index}", duration=240) for index in range(16)]
    queues._items = list(fresh)
    queues._queue.current_index = 0
    queues._queue.index_in_buffer = 0
    queues._queue.current_item = fresh[0]
    await dummy._replan_queue("queue-1")

    announced = [
        item.extra_attributes[ATTR_GAP_NEXT_ID]
        for item in queues._items
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    ]
    # 52 minutes from now is the first gap more than an hour after the news aired
    assert announced == [fresh[13].queue_item_id]


async def test_a_repaired_hourly_clip_frees_its_region(tmp_path: Path) -> None:
    """A stale hourly clip the repair deletes leaves no guard weight behind."""
    tracks = [_track(index) for index in range(6)]
    dummy = _make_replan_dj(tmp_path, list(tracks), host=_hourly_host())
    for section in _hourly_sections():
        dummy._sections[section["id"]] = section
    await dummy._replan_queue("queue-1")
    queues = dummy.player_queues
    stale = next(item for item in queues._items if item.extra_attributes.get(ATTR_QUEUE_DJ))
    assert stale.extra_attributes[ATTR_GAP_NEXT_ID] == tracks[2].queue_item_id

    # a queue edit moved the clip away from the track it announces
    queues._items = [item for item in queues._items if item is not stale] + [stale]
    await dummy._replan_queue("queue-1")

    assert stale.queue_item_id in queues.deleted
    clip = queues.loads[-1][0][0]
    assert clip.name == "Weather + News"
    assert clip.extra_attributes[ATTR_GAP_NEXT_ID] == tracks[2].queue_item_id


async def test_a_pass_plans_no_further_ahead_than_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long queue gets its breaks as the play head comes within reach of them."""
    monkeypatch.setattr(queue_dj, "DJ_PLAN_AHEAD_TRACKS", 4)
    tracks = [_track(index) for index in range(10)]
    dummy = _make_replan_dj(tmp_path, list(tracks))
    queues = dummy.player_queues

    def announced() -> list[str]:
        return [
            item.extra_attributes[ATTR_GAP_NEXT_ID]
            for item in queues._items
            if item.extra_attributes.get(ATTR_QUEUE_DJ)
        ]

    await dummy._replan_queue("queue-1")
    assert announced() == [tracks[index].queue_item_id for index in (2, 3, 4)]

    queues._queue.current_index = queues._items.index(tracks[2])
    queues._queue.index_in_buffer = queues._queue.current_index
    await dummy._replan_queue("queue-1")
    assert announced() == [tracks[index].queue_item_id for index in (2, 3, 4, 5, 6)]


async def test_jumping_back_to_the_song_before_aired_news_removes_the_news(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Jumping back to the preceding song must not replay the news within the hour."""
    now = 10_000_000.0
    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: now))
    tracks = [_track(index) for index in range(5)]
    dj = _news_dj(tmp_path, list(tracks))
    queues = dj.player_queues
    queue = queues._queue
    await dj._replan_queue("queue-1")
    (news,) = [item for item in queues._items if item.extra_attributes.get(ATTR_QUEUE_DJ)]
    assert news.extra_attributes[ATTR_GAP_NEXT_ID] == tracks[2].queue_item_id

    queue.state = PlaybackState.PLAYING
    event = MassEvent(EventType.QUEUE_UPDATED, "queue-1")
    for current in (news, tracks[2], tracks[1]):
        queue.current_item = current
        queue.current_index = queue.index_in_buffer = queues._items.index(current)
        await dj._on_dj_queue_event(event)
        await asyncio.gather(*dj.mass.tasks)

    assert news.extra_attributes[ATTR_AIRED_AT] == now
    assert queues._items == tracks


async def test_restored_news_keeps_its_hour_after_the_queue_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A regular replan sees restored news and remembers it after the clip disappears."""
    now = 10_000_000.0
    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: now))
    old = [_track(index) for index in range(5)]
    news = _aired_news_clip(old[1].queue_item_id, aired_at=now - 600)
    dj = _news_dj(tmp_path, [old[0], news, *old[1:]], current_index=2, index_in_buffer=2)
    queues = dj.player_queues
    queue = queues._queue
    queue.state = PlaybackState.PLAYING
    queue.current_item = old[1]
    await dj._replan_queue("queue-1")
    assert queues._items == [old[0], news, *old[1:]]

    fresh = [_track(index) for index in range(5, 10)]
    queues._items = list(fresh)
    queue.current_index = queue.index_in_buffer = 0
    queue.current_item = fresh[0]
    await dj._replan_queue("queue-1")

    assert queues._items == fresh


def _two_hourly_news_dj(tmp_path: Path, items: list[FakeQueueItem], **kwargs: Any) -> ReplanQueueDJ:
    """Build a replan harness whose host airs the news at most once every 120 minutes."""
    dummy = _news_dj(tmp_path, items, **kwargs)
    host = next(iter(dummy._hosts.values()))
    host["section_order"][0]["flow"][0]["OPTIONAL"]["guards"] = {"min_gap_minutes": 120}
    return dummy


async def test_a_two_hour_gap_holds_after_the_aired_clip_left_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """News that aired 90 minutes ago waits out its 120 minutes in a queue that replaced it."""
    now = 10_000_000.0
    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: now - 90 * 60))
    old = [FakeQueueItem(f"Old {index}", duration=240) for index in range(3)]
    clip = _aired_news_clip(old[1].queue_item_id, aired_at=0.0)
    dummy = _two_hourly_news_dj(
        tmp_path, [old[0], clip, *old[1:]], current_index=1, index_in_buffer=1
    )
    queues = dummy.player_queues
    queues._queue.current_item = clip
    queues._queue.state = PlaybackState.PLAYING
    await dummy._on_dj_queue_event(MassEvent(EventType.QUEUE_UPDATED, "queue-1"))
    await asyncio.gather(*dummy.mass.tasks)
    assert clip.extra_attributes[ATTR_AIRED_AT] == now - 90 * 60

    # a new queue replaces the old one: track k starts 4 * k minutes from now
    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: now))
    fresh = [FakeQueueItem(f"Song {index}", duration=240) for index in range(16)]
    queues._items = list(fresh)
    queues._queue.current_index = 0
    queues._queue.index_in_buffer = 0
    queues._queue.current_item = fresh[0]
    await dummy._replan_queue("queue-1")

    announced = [
        item.extra_attributes[ATTR_GAP_NEXT_ID]
        for item in queues._items
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    ]
    # 32 minutes from now is the first gap more than 120 minutes after the news aired
    assert announced == [fresh[8].queue_item_id]


async def test_a_two_hour_gap_holds_after_a_restart_and_the_clip_left_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restored airing older than an hour still holds a 120 minute gap once its clip is gone."""
    now = 10_000_000.0
    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: now))
    old = [FakeQueueItem(f"Old {index}", duration=240) for index in range(5)]
    news = _aired_news_clip(old[1].queue_item_id, aired_at=now - 90 * 60)
    dj = _two_hourly_news_dj(tmp_path, [old[0], news, *old[1:]], current_index=2, index_in_buffer=2)
    queues = dj.player_queues
    queue = queues._queue
    queue.state = PlaybackState.PLAYING
    queue.current_item = old[1]
    await dj._replan_queue("queue-1")
    assert queues._items == [old[0], news, *old[1:]]

    # track k of the new queue starts 4 * k minutes from now
    fresh = [FakeQueueItem(f"Song {index}", duration=240) for index in range(16)]
    queues._items = list(fresh)
    queue.current_index = queue.index_in_buffer = 0
    queue.current_item = fresh[0]
    await dj._replan_queue("queue-1")

    announced = [
        item.extra_attributes[ATTR_GAP_NEXT_ID]
        for item in queues._items
        if item.extra_attributes.get(ATTR_QUEUE_DJ)
    ]
    assert announced == [fresh[8].queue_item_id]


async def test_a_long_shows_outro_goes_before_a_song_appended_during_playback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An append before the outro is planned does not change the show's final song."""
    monkeypatch.setattr(queue_dj, "DJ_PLAN_AHEAD_TRACKS", 3)
    tracks = [_track(index) for index in range(5)]
    dj = _make_show_dj(tmp_path, list(tracks))
    dj._hosts["rick"] = _outro_host()
    queues = dj.player_queues
    await dj.on_queue_start("queue-1", 0)
    assert not any(
        item.extra_attributes.get(ATTR_SLOT_WHEN) == "end_of_playlist" for item in queues._items
    )

    appended = _track(5)
    queues._items.append(appended)
    queue = queues._queue
    queue.state = PlaybackState.PLAYING
    queue.current_item = tracks[2]
    queue.current_index = queue.index_in_buffer = queues._items.index(tracks[2])
    await dj._replan_queue("queue-1")

    (outro,) = [
        item
        for item in queues._items
        if item.extra_attributes.get(ATTR_SLOT_WHEN) == "end_of_playlist"
    ]
    assert queues._items[-3:] == [tracks[-1], outro, appended]


async def test_a_section_id_with_a_comma_survives_replanning_and_guards_the_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the same news clip on replan and count its full section ID when it airs."""
    monkeypatch.setattr(queue_dj, "time", SimpleNamespace(time=lambda: 10_000_000.0))
    tracks = [_track(index) for index in range(5)]
    dj = _news_dj(tmp_path, list(tracks))
    section_id = "News,Local"
    dj._sections[section_id] = {**dj._sections["News"], "id": section_id}
    host = dj._hosts["rick"]
    host["section_ids"][0] = section_id
    host["section_order"][0]["flow"][0]["OPTIONAL"]["section"] = section_id
    queues = dj.player_queues
    queue = queues._queue

    await dj._replan_queue("queue-1")
    (original,) = [item for item in queues._items if item.extra_attributes.get(ATTR_QUEUE_DJ)]
    await dj._replan_queue("queue-1")
    (replanned,) = [item for item in queues._items if item.extra_attributes.get(ATTR_QUEUE_DJ)]

    queue.state = PlaybackState.PLAYING
    queue.current_item = replanned
    queue.current_index = queue.index_in_buffer = queues._items.index(replanned)
    await dj._on_dj_queue_event(MassEvent(EventType.QUEUE_UPDATED, "queue-1"))
    await asyncio.gather(*dj.mass.tasks)
    fresh = [_track(index) for index in range(5, 10)]
    queues._items = list(fresh)
    queue.current_index = queue.index_in_buffer = 0
    queue.current_item = fresh[0]
    await dj._replan_queue("queue-1")

    assert (replanned.queue_item_id, len(queues._items)) == (original.queue_item_id, len(fresh))
