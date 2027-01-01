"""
Tests for a play request on a grouped player whose first item cannot be loaded.

Player "a" is synced to player "b", or a dynamic or static member of group player "g", and its
play_media_overrides_group setting is on: a play request on a's own queue loads the first item
on that queue and only then takes a out of its group. While the owner of the group plays a source
that allows one stream, a request for that source on a fails to load while a still plays the
group's stream. The failed start must not stop a's device, which would silence the group. With
the source's take-over setting on, the same request of a user stops the owner's playback and plays,
while an anonymous request, the restore after an announcement and the resume after a leader left
its group stop nobody.

The real queue and players controllers, the real audio buffer and the real source-slot code run;
only the source audio, the stream details lookup and the devices are fakes.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    ProtocolRole,
    ProviderType,
    QueueOption,
    StreamType,
)
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import AudioFormat, ItemMapping, ProviderMapping, Track
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails
from music_assistant_models.unique_list import UniqueList

import music_assistant.controllers.player_queues.stream_slots as slots_mod
import music_assistant.controllers.players.group_commands as group_commands_mod
import music_assistant.controllers.streams.audio as audio_mod
from music_assistant.constants import CONF_PLAY_MEDIA_OVERRIDES_GROUP, CONF_TAKE_OVER_PLAYBACK
from music_assistant.controllers.player_queues.media_resolver import ResolvedItem
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.players.announcements import _RestorePoint
from music_assistant.controllers.streams import audio_buffer as audio_buffer_mod
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.constants import RADIO_BUFFER_SIZE
from music_assistant.helpers.provider_access import PlaybackSources
from music_assistant.models.music_provider import (
    MusicProvider,
    ProviderStreamHeldError,
    ProviderStreamLimitError,
)
from music_assistant.models.player import Player, PlayerMedia
from tests.common import (
    MockProtocol,
    MockProvider,
    as_user,
    attach_mock,
    bare_queue_controller,
    grouping_player_controller,
)

# on the virtual clock the wait budget of a start (see _setup) runs out only while the loop
# waits, however slow the runner
pytestmark = pytest.mark.usefixtures("virtual_clock")

INSTANCE = "svc--one"
PCM = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=8000, bit_depth=16)
KINDS = ["synced", "dynamic", "static"]
OWNER = {"synced": "b", "dynamic": "g", "static": "g"}
# the source of an item with this id prefix is gone
GONE = "gone"
# the user a queue plays for
LISTENER = "listener"


class _OneStream(MusicProvider):
    """A music provider that allows one concurrent stream."""

    @property
    def max_concurrent_streams(self) -> int:
        """Return the one stream the provider allows."""
        return 1


def _provider() -> MusicProvider:
    """Build the single-stream provider."""
    manifest = MagicMock(domain="svc", type=ProviderType.MUSIC)
    manifest.name = "Svc"
    config = MagicMock(instance_id=INSTANCE)
    config.name = "Svc"
    config.get_value.return_value = "GLOBAL"
    return _OneStream(MagicMock(), manifest, config)


def _track(item_id: str) -> Track:
    """Build a track on the single-stream provider."""
    return Track(
        item_id=item_id,
        provider=INSTANCE,
        name=f"Track {item_id}",
        duration=180,
        artists=UniqueList(
            [ItemMapping(item_id="x", provider=INSTANCE, name="X", media_type=MediaType.ARTIST)]
        ),
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="svc", provider_instance=INSTANCE)
        },
    )


class _Setup:
    """Players a, b, c and group g, their queues, the provider and the streams side."""

    def __init__(self, kind: str | None, holder_realtime: bool) -> None:
        """
        Build the players with the owner of a's group playing an item of the provider.

        :param kind: How a is captured: synced (to b), dynamic or static (member of g), or None
            for an ungrouped a that plays on its own, as b does.
        :param holder_realtime: Whether the owner's item is a realtime source.
        """
        self.kind = kind
        self.owner = OWNER[kind] if kind else "b"
        self.holder_realtime = holder_realtime
        self.device_stops: list[str] = []
        self.device_plays: list[str] = []
        self.tasks: list[asyncio.Future[Any]] = []
        self.provider = _provider()
        players = grouping_player_controller("a", "b", "c")
        self.players = players
        mass = cast("MagicMock", players.mass)
        self.mass = mass
        mass.config.get_player_value = MagicMock(
            side_effect=lambda _pid, key, default=None: (
                True if key == CONF_PLAY_MEDIA_OVERRIDES_GROUP else default
            )
        )
        mass.config.get_raw_core_config_value = MagicMock(
            side_effect=lambda _conf, _key, default=None: default
        )
        mass.get_provider = Mock(
            side_effect=lambda inst, **_kwargs: self.provider if inst == INSTANCE else None
        )
        mass.create_task = Mock(side_effect=self._create_task)
        mass.music.get_library_item_by_prov_id = AsyncMock(return_value=None)
        mass.music.get_item_by_uri = AsyncMock(
            side_effect=lambda uri: _track(uri.rsplit("/", 1)[-1])
        )
        mass.music.mark_item_played = AsyncMock()
        mass.music.check_item_playable_for_user = Mock()
        mass.music.get_playback_speed = AsyncMock(return_value=1.0)
        mass.webserver.auth.get_user = AsyncMock(
            side_effect=lambda userid: User(user_id=userid, username=userid, role=UserRole.USER)
        )
        mass.streams.audio_analysis.start_analysis = AsyncMock()
        _, group = attach_mock(
            MockProvider("group", instance_id="group", mass=mass),
            "group_g",
            "Group G",
            role=ProtocolRole.VIRTUAL,
            player_type=PlayerType.GROUP,
            player_id="g",
        )
        group._attr_supported_features.add(PlayerFeature.SET_MEMBERS)
        for player_id in players._players:
            self.protocol(player_id)._attr_playback_state = PlaybackState.IDLE
        owner = self.protocol(self.owner)
        owner._attr_active_source = self.owner
        owner._attr_playback_state = PlaybackState.PLAYING
        if kind == "synced":
            owner._attr_group_members = ["proto_b", "proto_a", "proto_c"]
        elif kind is not None:
            group._attr_powered = True
            # a group reports its members by their player ids
            group._attr_group_members = ["a", "b", "c"]
            group._attr_static_group_members = ["a", "b", "c"] if kind == "static" else []
        if kind is not None:
            for player_id in "abc":
                self.protocol(player_id)._attr_playback_state = PlaybackState.PLAYING
        else:
            self.protocol("a")._attr_active_source = "a"
            self.protocol("a")._attr_playback_state = PlaybackState.PLAYING
        self._stub_devices()
        self.queues = self._queue_controller()
        mass.player_queues = self.queues
        self.audio = self._streams_audio()
        mass.streams.audio = self.audio
        self.refresh()
        if kind is not None:
            assert self.owner_of("a") == self.owner

    def protocol(self, player_id: str) -> MockProtocol:
        """Return the protocol of the given player's device."""
        return cast("MockProtocol", self.players._players[player_id].own_protocol)

    def owner_of(self, player_id: str) -> str:
        """Return the id of the player that owns the given player's playback."""
        player = self.players._players[player_id]
        return self.players.get_playback_owner(player).player_id

    def refresh(self) -> None:
        """Derive every player's state again, the owner first."""
        for _ in range(2):
            for player in sorted(self.players._players.values(), key=lambda p: p.player_id != "g"):
                player._cache.clear()
                for protocol in player.attached_protocols.values():
                    protocol._cache.clear()
                player.update_state(force_update=True, signal_event=False)

    async def start_owner(self, fill_up: bool = False) -> None:
        """
        Let the owner's queue play an item whose buffer takes the provider's one stream.

        :param fill_up: Whether the item's buffer fills up, so its source goes on at the pace of
            playback.
        """
        item = QueueItem(
            queue_id=self.owner,
            queue_item_id="held",
            name="Held",
            duration=180,
            media_item=_track("held"),
        )
        data = self.queues._queue_data[self.owner]
        data.session_id = f"session-{self.owner}"
        item.streamdetails = StreamDetails(
            provider=INSTANCE,
            item_id="held",
            audio_format=PCM,
            media_type=MediaType.TRACK,
            stream_type=StreamType.CUSTOM,
            duration=180,
            queue_id=self.owner,
            is_realtime=self.holder_realtime,
            queue_session_id=data.session_id,
        )
        data.items = [item]
        data.queue.state = PlaybackState.PLAYING
        data.queue.current_index = 0
        data.queue.current_item = item
        # a window shorter than the audio the source delivers fills up
        window = 2 if fill_up else RADIO_BUFFER_SIZE
        with patch.object(audio_buffer_mod, "RADIO_BUFFER_SIZE", window):
            self.holder_buffer = await AudioBuffer.get_buffer(
                self.mass,
                item.streamdetails,
                wait_ready=True,
                source_wait_timeout=0,
                on_created=functools.partial(self.queues.register_audio_buffer, item),
            )
        async with asyncio.timeout(1):
            while self.holder_buffer.paced_by_playback != (fill_up or self.holder_realtime):
                await asyncio.sleep(0)
        assert not self.provider.has_available_stream_slot

    async def cleanup(self) -> None:
        """Clear every buffer and cancel the tasks the test started."""
        for data in self.queues._queue_data.values():
            for item in data.items:
                if item.streamdetails and item.streamdetails.buffer:
                    await item.streamdetails.buffer.clear()
        await self.holder_buffer.clear()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def _create_task(self, target: Any, **_kwargs: Any) -> asyncio.Future[Any]:
        """Run a coroutine as a task; anything else is done at once."""
        if asyncio.iscoroutine(target):
            task = asyncio.ensure_future(target)
            self.tasks.append(task)
            return task
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        future.set_result(None)
        return future

    def _stub_devices(self) -> None:
        """Record what the devices are told to do instead of reaching any of them."""
        players = self.players

        async def _played(player_id: str, _media: PlayerMedia) -> None:
            self.device_plays.append(player_id)
            protocol = self.protocol(player_id)
            protocol._attr_playback_state = PlaybackState.PLAYING
            protocol._attr_active_source = player_id
            self.refresh()

        async def _set_members(
            parent: Player, _to_add: Any = None, player_ids_to_remove: Any = None, **_kwargs: Any
        ) -> None:
            protocol = self.protocol(parent.player_id)
            # a group names its members by player id, the protocol of a sync leader by protocol id
            removed = {
                player_id if protocol.role == ProtocolRole.VIRTUAL else f"proto_{player_id}"
                for player_id in player_ids_to_remove or []
            }
            protocol._attr_group_members = [
                member for member in protocol._attr_group_members if member not in removed
            ]
            for player_id in player_ids_to_remove or []:
                self.protocol(player_id)._attr_playback_state = PlaybackState.IDLE
            self.refresh()

        players._handle_play_media = AsyncMock(side_effect=_played)  # type: ignore[method-assign]
        players._handle_set_members = AsyncMock(side_effect=_set_members)  # type: ignore[method-assign]
        players._handle_cmd_power = AsyncMock()  # type: ignore[method-assign]

        for player_id in players._players:

            async def _stop(player_id: str = player_id) -> None:
                self.device_stops.append(player_id)
                stopped = self.protocol(player_id)
                stopped._attr_playback_state = PlaybackState.IDLE
                if player_id == "g":
                    # a static group that stops lets its members go
                    if self.kind == "static":
                        stopped._attr_group_members = []
                    stopped._attr_active_source = None
                self.refresh()

            self.protocol(player_id).stop = _stop  # type: ignore[method-assign]

        @contextlib.asynccontextmanager
        async def _no_wait(*_args: Any, **_kwargs: Any) -> AsyncIterator[None]:
            yield

        players.wait_for_player_update = _no_wait  # type: ignore[method-assign]

    def _streams_audio(self) -> StreamsAudio:
        """Build the real streams audio side, over a fake source of the provider."""
        audio = StreamsAudio(self.mass)
        audio.get_stream_details = AsyncMock(side_effect=self._stream_details)  # type: ignore[method-assign]
        audio._get_media_stream = self._source  # type: ignore[method-assign]
        audio._source_selection.get_stream_providers = Mock(return_value=[self.provider])  # type: ignore[method-assign]
        audio._source_selection.has_alternative_match_providers = Mock(return_value=False)  # type: ignore[method-assign]
        return audio

    def _queue_controller(self) -> Any:
        """Build the queue controller over the players, with an empty queue for each."""
        ctrl: Any = bare_queue_controller()
        ctrl.logger = Mock()
        ctrl.mass = self.mass
        ctrl._queue_data = {
            queue_id: PlayerQueueData(
                queue=PlayerQueue(
                    queue_id=queue_id,
                    active=True,
                    display_name=queue_id.upper(),
                    available=True,
                    items=0,
                )
            )
            for queue_id in ("a", "b", "c", "g")
        }
        ctrl.signal_update = Mock()
        ctrl.on_player_update = Mock()
        ctrl.get_config_value = Mock(return_value=QueueOption.REPLACE.value)
        ctrl._managed_pool = Mock()
        ctrl._smart_shuffle = Mock()
        ctrl._smart_shuffle.is_enabled = Mock(return_value=False)
        ctrl._media_resolver = Mock()
        ctrl._media_resolver._resolve_media_items = AsyncMock(
            side_effect=lambda media_item, *_args, **_kwargs: [ResolvedItem(media_item)]
        )
        return ctrl

    async def _stream_details(
        self,
        queue_item: QueueItem,
        *_args: Any,
        excluded_provider_instances: Any = None,
        **_kwargs: Any,
    ) -> StreamDetails:
        """Return the details of an item on the provider, the same kind of source as held."""
        item_id = queue_item.media_item.item_id if queue_item.media_item else ""
        if item_id.startswith(GONE) or (
            excluded_provider_instances and INSTANCE in excluded_provider_instances
        ):
            raise MediaNotFoundError(f"{item_id} is gone")
        if queue_item.streamdetails is not None:
            return queue_item.streamdetails
        return StreamDetails(
            provider=INSTANCE,
            item_id=item_id,
            audio_format=PCM,
            media_type=MediaType.TRACK,
            stream_type=StreamType.CUSTOM,
            duration=180,
            queue_id=queue_item.queue_id,
            is_realtime=self.holder_realtime,
        )

    async def _source(self, *_args: Any, **_kwargs: Any) -> AsyncGenerator[bytes]:
        """Deliver a little audio, then keep the source (and its stream) open."""
        for _ in range(3):
            yield b"\x00" * PCM.pcm_sample_size
        await asyncio.Event().wait()


@pytest.fixture(autouse=True)
def _no_playback_sources() -> Any:
    """Leave out the active playback sources a real server would report."""
    with (
        patch.object(
            audio_mod, "playback_sources", AsyncMock(return_value=PlaybackSources(None, []))
        ),
        patch.object(
            slots_mod, "playback_sources_for", Mock(return_value=PlaybackSources(None, []))
        ),
    ):
        yield


@contextlib.asynccontextmanager
async def _setup(
    kind: str | None, holder_realtime: bool, holder_fills_up: bool = False
) -> AsyncIterator[_Setup]:
    """Yield a setup whose owner is playing, cleaned up afterwards."""
    setup = _Setup(kind, holder_realtime)
    # a start waits this long for the held stream before it gives up
    setup.audio.get_audio_buffer = functools.partial(  # type: ignore[method-assign]
        setup.audio.get_audio_buffer, capacity_wait_timeout=0.2
    )
    await setup.start_owner(holder_fills_up)
    try:
        yield setup
    finally:
        await setup.cleanup()


def _shuffled_batch() -> list[Track]:
    return [_track("t1"), _track("t2"), _track("t3")]


# the request on a, the error its refused start raises, and whether the held item is realtime
REFUSED = {
    "shuffled-batch-realtime-holder": (_shuffled_batch, True, ProviderStreamHeldError, True),
    "timed-out-wait-non-realtime-holder": (
        lambda: _track("t1"),
        None,
        ProviderStreamLimitError,
        False,
    ),
}


def _assert_group_untouched(setup: _Setup) -> None:
    """Assert that a is still in its group and the group plays on as before."""
    assert setup.device_stops == []
    assert setup.owner_of("a") == setup.owner
    owner_data = setup.queues._queue_data[setup.owner]
    assert owner_data.session_id == f"session-{setup.owner}"
    assert owner_data.queue.state == PlaybackState.PLAYING
    assert setup.holder_buffer.is_buffering
    assert not setup.provider.has_available_stream_slot
    assert setup.queues._queue_data["a"].session_id is None


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("refusal", list(REFUSED))
async def test_a_refused_start_keeps_the_group_playing(kind: str, refusal: str) -> None:
    """A start that cannot get the held stream raises as before and stops no device."""
    media, shuffle, error, holder_realtime = REFUSED[refusal]
    async with _setup(kind, holder_realtime) as setup:
        with pytest.raises(error):
            await setup.queues.play_media("a", media(), QueueOption.REPLACE, shuffle=shuffle)
        await asyncio.sleep(0)

        _assert_group_untouched(setup)
        assert setup.device_plays == []


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("count", "message"),
    [(3, "no more tracks available"), (6, "No playable item found to start playback")],
    ids=["last-item-fails", "load-attempts-run-out"],
)
async def test_an_unplayable_start_keeps_the_group_playing(
    kind: str, count: int, message: str
) -> None:
    """A start whose items are all gone raises as before and stops no device."""
    async with _setup(kind, holder_realtime=False) as setup:
        with pytest.raises(MediaNotFoundError, match=message):
            await setup.queues.play_media(
                "a", [_track(f"{GONE}{i}") for i in range(count)], QueueOption.REPLACE
            )
        await asyncio.sleep(0)

        _assert_group_untouched(setup)


@pytest.mark.parametrize(
    ("media", "shuffle", "error", "holder_realtime"),
    [
        (_shuffled_batch, True, ProviderStreamHeldError, True),
        (lambda: [_track(f"{GONE}{i}") for i in range(3)], None, MediaNotFoundError, False),
    ],
    ids=["refused", "unplayable"],
)
async def test_a_failed_start_on_an_ungrouped_player_stops_it(
    media: Callable[[], list[Track]],
    shuffle: bool | None,
    error: type[Exception],
    holder_realtime: bool,
) -> None:
    """A player that plays on its own is stopped when its start fails."""
    async with _setup(None, holder_realtime) as setup:
        with pytest.raises(error):
            await setup.queues.play_media("a", media(), QueueOption.REPLACE, shuffle=shuffle)
        await asyncio.sleep(0)

        assert setup.device_stops == ["a"]
        assert setup.queues._queue_data["a"].session_id is None
        assert setup.queues._queue_data["b"].session_id == "session-b"


@pytest.mark.parametrize("kind", KINDS)
async def test_the_request_plays_once_the_holder_is_stopped(kind: str) -> None:
    """After the refusal the holder is stopped, and the same request takes a out and plays."""
    async with _setup(kind, holder_realtime=True) as setup:
        with pytest.raises(ProviderStreamHeldError) as exc_info:
            await setup.queues.play_media("a", _shuffled_batch(), QueueOption.REPLACE, shuffle=True)
        assert exc_info.value.data is not None
        holder = exc_info.value.data["queue_id"]
        assert holder == setup.owner

        await setup.queues.stop(holder)
        async with asyncio.timeout(1):
            while not setup.provider.has_available_stream_slot:
                await asyncio.sleep(0.01)
        await setup.queues.play_media("a", _shuffled_batch(), QueueOption.REPLACE, shuffle=True)

        assert setup.device_plays == ["a"]
        assert setup.owner_of("a") == "a"
        assert setup.queues._queue_data["a"].session_id is not None


def _take_over_on(setup: _Setup) -> None:
    """Turn the take-over setting of the provider's account on."""
    cast("MagicMock", setup.provider.config).get_value.side_effect = lambda key, *_args: (
        True if key == CONF_TAKE_OVER_PLAYBACK else "GLOBAL"
    )


def _paused_on_a(setup: _Setup) -> None:
    """Leave a's queue on an item it plays for the listener, while a's device is idle."""
    item = QueueItem(
        queue_id="a",
        queue_item_id="paused",
        name="Paused",
        duration=180,
        media_item=_track("paused"),
    )
    paused = setup.queues._queue_data["a"]
    paused.items = [item]
    paused.queue.items = 1
    paused.queue.current_index = 0
    paused.queue.current_item = item
    paused.userid = LISTENER
    setup.protocol("a")._attr_playback_state = PlaybackState.IDLE
    setup.refresh()


@pytest.mark.parametrize("kind", [*KINDS, None])
@pytest.mark.parametrize(
    ("holder_realtime", "holder_fills_up"),
    [(True, False), (False, True)],
    ids=["realtime-holder", "full-buffer-holder"],
)
async def test_with_the_take_over_setting_on_the_request_stops_the_holder_and_plays(
    kind: str | None, holder_realtime: bool, holder_fills_up: bool
) -> None:
    """The request of a user stops the playback that holds the stream itself, and plays at once."""
    async with _setup(kind, holder_realtime, holder_fills_up) as setup:
        _take_over_on(setup)

        with as_user([]):
            await setup.queues.play_media("a", _shuffled_batch(), QueueOption.REPLACE, shuffle=True)

        assert setup.owner in setup.device_stops
        assert setup.holder_buffer.cancelled
        assert setup.queues._queue_data[setup.owner].session_id is None
        assert setup.device_plays == ["a"]
        assert setup.owner_of("a") == "a"
        assert setup.queues._queue_data["a"].session_id is not None


@pytest.mark.parametrize("kind", [*KINDS, None])
@pytest.mark.parametrize(
    ("holder_realtime", "holder_fills_up"),
    [(True, False), (False, True)],
    ids=["realtime-holder", "full-buffer-holder"],
)
async def test_with_the_take_over_setting_on_an_anonymous_request_leaves_the_holder_playing(
    kind: str | None, holder_realtime: bool, holder_fills_up: bool
) -> None:
    """A request the server makes as itself, such as a Music Quiz round, is refused as before."""
    async with _setup(kind, holder_realtime, holder_fills_up) as setup:
        _take_over_on(setup)

        with pytest.raises(ProviderStreamHeldError):
            await setup.queues.play_media("a", _shuffled_batch(), QueueOption.REPLACE, shuffle=True)

        assert setup.owner not in setup.device_stops
        assert setup.device_plays == []
        assert setup.holder_buffer.is_buffering
        assert setup.queues._queue_data[setup.owner].session_id == f"session-{setup.owner}"


async def test_a_resume_of_a_queue_a_user_started_takes_over_without_a_current_user() -> None:
    """
    A player's own play button resumes a's queue by stopping b.

    No user is current, but a's queue plays for the user who started it.
    """
    async with _setup(None, holder_realtime=True) as setup:
        _take_over_on(setup)
        _paused_on_a(setup)

        await setup.queues.resume("a")

        assert setup.device_stops == ["b"]
        assert setup.holder_buffer.cancelled
        assert setup.queues._queue_data["b"].session_id is None
        assert setup.device_plays == ["a"]


@pytest.mark.parametrize(
    "playback_user",
    [User(user_id=LISTENER, username=LISTENER, role=UserRole.USER, player_filter=["a"]), None],
    ids=["a-user-who-may-not-control-b", "a-user-that-is-gone"],
)
async def test_a_resume_without_a_current_user_stops_no_player_its_user_may_not_control(
    playback_user: User | None,
) -> None:
    """
    A player's own play button does not resume a's queue by stopping b.

    No user is current, and the user a's queue plays for may not control b, or is gone.
    """
    async with _setup(None, holder_realtime=True) as setup:
        _take_over_on(setup)
        _paused_on_a(setup)
        setup.mass.webserver.auth.get_user = AsyncMock(return_value=playback_user)

        with pytest.raises(ProviderStreamHeldError):
            await setup.queues.resume("a")

        assert "b" not in setup.device_stops
        assert setup.device_plays == []
        assert setup.holder_buffer.is_buffering
        assert setup.queues._queue_data["b"].session_id == "session-b"


async def test_the_restore_after_an_announcement_takes_no_stream_over() -> None:
    """
    Music an announcement interrupted on a does not resume by stopping b.

    b started the account while a played the announcement: with the take-over setting on, a's
    restore is refused, though a's queue plays for a user, as playback the server resumes by itself.
    """
    async with _setup(None, holder_realtime=True) as setup:
        _take_over_on(setup)
        item = QueueItem(
            queue_id="a",
            queue_item_id="interrupted",
            name="Interrupted",
            duration=180,
            media_item=_track("interrupted"),
        )
        interrupted = setup.queues._queue_data["a"]
        interrupted.items = [item]
        interrupted.queue.current_index = 0
        interrupted.queue.current_item = item
        interrupted.userid = LISTENER
        setup.protocol("a")._attr_playback_state = PlaybackState.IDLE
        setup.refresh()
        restore_point = _RestorePoint(
            state=PlaybackState.PLAYING,
            power=True,
            synced_to=None,
            group=None,
            lending_group=None,
            members=[],
            source="a",
            media=None,
            media_name=None,
            restore_playback=True,
        )

        async with setup.players.get_group_and_player_lock("a"):
            await setup.players._restore_after_announcement(
                setup.players._players["a"], restore_point
            )
        await asyncio.sleep(0)

        assert setup.device_stops == []
        assert setup.device_plays == []
        assert setup.holder_buffer.is_buffering
        assert setup.queues._queue_data["b"].session_id == "session-b"


async def test_the_resume_after_a_leader_leaves_its_group_takes_no_stream_over() -> None:
    """
    The music of a group whose leader left does not resume on its new leader by stopping b.

    c led a group with a and b started the account meanwhile: with the take-over setting on, the
    queue that moves to a is refused, though it plays for a user, as playback the server resumes by
    itself.
    """
    async with _setup(None, holder_realtime=True) as setup:
        _take_over_on(setup)
        leaving = setup.queues._queue_data["c"]
        item = QueueItem(
            queue_id="c",
            queue_item_id="moved",
            name="Moved",
            duration=180,
            media_item=_track("moved"),
        )
        leaving.items = [item]
        leaving.queue.items = 1
        leaving.queue.state = PlaybackState.PLAYING
        leaving.queue.current_index = 0
        leaving.queue.current_item = item
        leaving.userid = LISTENER
        setup.protocol("a")._attr_playback_state = PlaybackState.IDLE
        setup.refresh()

        async def _transfer(_source_id: str, target_id: str, **_kwargs: Any) -> None:
            target = setup.queues._queue_data[target_id]
            item.queue_id = target_id
            target.items, leaving.items = [item], []
            target.queue.items, leaving.queue.items = 1, 0
            target.queue.current_index = 0
            target.queue.current_item = item
            target.userid = leaving.userid
            leaving.queue.state = PlaybackState.IDLE

        setup.queues.transfer_queue = AsyncMock(side_effect=_transfer)
        setup.players._own_queue_handed_over = AsyncMock(return_value=False)  # type: ignore[method-assign]
        setup.players._session_to_hand_over = Mock(return_value=None)  # type: ignore[method-assign]

        with (
            patch.object(group_commands_mod, "elect_ad_hoc_leader", return_value="a"),
            pytest.raises(ProviderStreamHeldError),
        ):
            await setup.players._transfer_ad_hoc_leadership(setup.players._players["c"], ["a"])
        await asyncio.sleep(0)

        assert setup.device_stops == []
        assert setup.device_plays == []
        assert setup.holder_buffer.is_buffering
        assert setup.queues._queue_data["b"].session_id == "session-b"
