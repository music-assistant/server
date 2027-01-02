"""Tests for the Snapcast provider."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bidict import bidict
from music_assistant_models.enums import MediaType
from music_assistant_models.helpers import create_safe_string
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import CONF_LOG_LEVEL, VERBOSE_LOG_LEVEL
from music_assistant.models.player_provider import PlayerProvider
from music_assistant.providers.snapcast.constants import MASS_GROUP_POSTFIX, MASS_STREAM_PREFIX
from music_assistant.providers.snapcast.ma_stream import SnapcastMAStream
from music_assistant.providers.snapcast.player import SnapCastPlayer
from music_assistant.providers.snapcast.provider import SnapCastProvider
from tests.common import bind_queue_id, use_queue_id_binding

if TYPE_CHECKING:
    from music_assistant.providers.snapcast.snap_cntrl_proto import SnapclientProto


def _provider_with_log_level(level: int) -> SnapCastProvider:
    provider = SnapCastProvider.__new__(SnapCastProvider)
    provider.logger = logging.getLogger("snapcast-provider-test")
    provider.logger.setLevel(level)
    return provider


@pytest.mark.parametrize(
    ("provider_level", "snapcast_level"),
    [
        (logging.INFO, logging.WARNING),
        (logging.DEBUG, logging.INFO),
        (VERBOSE_LOG_LEVEL, logging.DEBUG),
    ],
)
def test_snapcast_library_log_level(provider_level: int, snapcast_level: int) -> None:
    """Snapcast logging stays quieter than the provider unless verbose logging is enabled."""
    provider = _provider_with_log_level(provider_level)

    with patch("music_assistant.providers.snapcast.provider.logging.getLogger") as get_logger:
        provider._set_snapcast_log_level()

    get_logger.assert_called_once_with("snapcast")
    get_logger.return_value.setLevel.assert_called_once_with(snapcast_level)


async def test_log_level_config_update_realigns_snapcast_logger() -> None:
    """A log-level-only config update immediately realigns Snapcast logging."""
    provider = _provider_with_log_level(logging.INFO)
    config = MagicMock()
    changed_keys = {f"values/{CONF_LOG_LEVEL}"}

    with (
        patch.object(PlayerProvider, "update_config", new_callable=AsyncMock) as update_config,
        patch.object(SnapCastProvider, "_set_snapcast_log_level") as set_log_level,
    ):
        await provider.update_config(config, changed_keys)

    update_config.assert_awaited_once_with(config, changed_keys)
    set_log_level.assert_called_once_with()


async def test_unload_unregisters_mdns_services() -> None:
    """Unloading the provider unregisters the mdns records of the built-in Snapserver."""
    provider = _provider_with_log_level(logging.INFO)
    provider.mass = MagicMock()
    unregister = AsyncMock()
    provider.mass.discovery.aiozc.async_unregister_service = unregister
    provider._snapserver = MagicMock(clients=[])
    provider._snapcast_ma_streams = {}
    provider._snapserver_runner = None
    infos = {"-http": MagicMock(), "": MagicMock()}
    provider._zc_services = dict(infos)

    await provider.unload()

    assert [call.args[0] for call in unregister.await_args_list] == list(infos.values())
    assert provider._zc_services == {}


def test_lost_connection_arms_the_reload_under_the_load_task_id() -> None:
    """A lost SnapServer connection arms the reload so a (re)load starting first cancels it."""
    provider = _provider_with_log_level(logging.INFO)
    provider.config = MagicMock(instance_id="snapcast--test")
    provider.mass = MagicMock(closing=False)
    provider._stop_called = False

    provider._handle_disconnect(ConnectionError("connection lost"))

    retry = provider.mass.call_later.call_args
    assert retry.args == (5, provider.mass.load_provider, "snapcast--test")
    assert retry.kwargs == {"allow_retry": True, "task_id": "load_provider_snapcast--test"}


def _provider_with_clients(
    *identifiers: str,
) -> tuple[SnapCastProvider, MagicMock, list[MagicMock]]:
    """Return a provider whose snapserver has a client for each identifier, and its mass."""
    provider = _provider_with_log_level(logging.INFO)
    provider.mass = mass = MagicMock()
    provider._ids_map = bidict({})
    clients = [MagicMock(identifier=identifier) for identifier in identifiers]
    provider._snapserver = MagicMock(clients=clients, groups=[])
    provider._snapserver.client.side_effect = {c.identifier: c for c in clients}.get
    return provider, mass, clients


async def test_discovery_attaches_the_clients_without_an_attached_protocol() -> None:
    """A client whose player was re-enabled is attached again; attached or disabled ones not."""
    provider, mass, clients = _provider_with_clients("attached", "enabled", "disabled")
    attached = MagicMock()
    mass.players.get_protocol.side_effect = {"ma_attached": attached}.get
    mass.players.wants_protocol.side_effect = lambda protocol_id: protocol_id != "ma_disabled"

    with (
        patch("music_assistant.providers.snapcast.provider.SnapCastPlayer") as player_class,
        patch("music_assistant.providers.snapcast.provider.asyncio.run_coroutine_threadsafe"),
    ):
        await provider.discover_players()

    player_class.assert_called_once_with(
        provider=provider, protocol_id="ma_enabled", snap_client=clients[1]
    )
    mass.players.register.assert_called_once_with(player_class.return_value)
    clients[1].set_callback.assert_called_once_with(player_class.return_value._handle_player_update)
    clients[0].set_callback.assert_not_called()
    clients[2].set_callback.assert_not_called()


def _group_media(shared: bool) -> tuple[SnapCastProvider, PlayerMedia]:
    """Return a provider and media a group with a minted player id hands its members."""
    provider = _provider_with_log_level(logging.INFO)
    provider.mass = MagicMock()
    use_queue_id_binding(provider.mass.player_queues)
    provider._snapcast_ma_streams = {}
    provider._snapcast_ma_streams_lock = asyncio.Lock()
    provider._controlscript_available = False
    provider._use_builtin_server = False
    group_protocol = MagicMock()
    group_protocol.get_shared_stream.return_value = (
        MagicMock(aclose=AsyncMock()) if shared else None
    )
    group = MagicMock(player_id="pl0123456789ab", own_protocol=group_protocol)
    provider.mass.players.get_player.side_effect = {group.player_id: group}.get
    media = PlayerMedia(
        uri="http://ma.local/ugp/ugp_abc.mp3?player_id=member",
        media_type=MediaType.FLOW_STREAM,
        source_id=bind_queue_id(provider.mass.player_queues, group.player_id),
    )
    return provider, media


async def test_the_shared_stream_of_a_group_is_one_snapcast_stream() -> None:
    """Members of a group that renders one stream share one Snapcast stream, named by the group."""
    provider, media = _group_media(shared=True)

    with patch("music_assistant.providers.snapcast.provider.SnapcastMAStream") as stream_class:
        stream_class.return_value.setup = AsyncMock()
        await provider.get_snapcast_media_stream(media)

    stream_name = create_safe_string(media.source_id or "", lowercase=False)
    assert (
        stream_class.call_args.kwargs["stream_name"]
        == f"{MASS_STREAM_PREFIX}{stream_name}{MASS_GROUP_POSTFIX}"
    )
    assert stream_class.call_args.kwargs["destroy_on_stop"] is True


async def test_other_media_of_a_group_gets_a_stream_of_its_own() -> None:
    """Media a group does not share is no shared stream, also when it names the group."""
    provider, media = _group_media(shared=False)

    with patch("music_assistant.providers.snapcast.provider.SnapcastMAStream") as stream_class:
        stream_class.return_value.setup = AsyncMock()
        await provider.get_snapcast_media_stream(media)

    stream_name = create_safe_string(media.source_id or "", lowercase=False)
    assert stream_name not in stream_class.call_args.kwargs["stream_name"]


_DSP_GAIN_DB = {"snap_a": -3, "snap_b": 2}


def _queue_stream_provider() -> tuple[SnapCastProvider, MagicMock]:
    """Return a provider whose players each have a DSP gain of their own, and its mass."""
    provider = _provider_with_log_level(logging.INFO)
    provider.mass = mass = MagicMock(closing=True)
    mass.create_task.side_effect = asyncio.ensure_future
    mass.players.get_player.return_value = None
    use_queue_id_binding(mass.player_queues)
    mass.streams.audio.get_player_output_plan.side_effect = lambda player_id, *_, **__: MagicMock(
        filter_params=[f"volume={_DSP_GAIN_DB[player_id]}dB"]
    )
    provider._snapcast_ma_streams = {}
    provider._snapcast_ma_streams_lock = asyncio.Lock()
    provider._controlscript_available = False
    provider._use_builtin_server = True
    provider._snapcast_server_transport_codec = "flac"
    provider._snapcast_server_buffer_size = 1000
    provider._snapcast_server_host = "127.0.0.1"
    provider._snapserver = MagicMock(groups=[])
    return provider, mass


def _queue_media(queue_id: str, queue_item_id: str) -> PlayerMedia:
    """Return the media of an item of the given queue."""
    return PlayerMedia(
        uri=f"http://ma.local/{queue_item_id}.flac",
        media_type=MediaType.TRACK,
        source_id=queue_id,
        queue_item_id=queue_item_id,
    )


async def _play(
    provider: SnapCastProvider, media: PlayerMedia, player_id: str
) -> tuple[SnapcastMAStream, list[str]]:
    """Run the streamer once for a player; return the stream and its FFmpeg filters."""
    ffmpeg = MagicMock()
    ffmpeg.return_value.__aenter__.return_value.wait = AsyncMock(return_value=0)
    with (
        patch.object(SnapcastMAStream, "setup", AsyncMock()),
        patch("music_assistant.providers.snapcast.ma_stream.FFMpeg", ffmpeg),
    ):
        stream = await provider.get_snapcast_media_stream(media, filter_settings_owner=player_id)
        assert stream is not None
        stream.snap_stream = MagicMock(identifier="queue-stream", path="tcp://0.0.0.0:4953")
        await stream._streamer_task_impl()
    filter_params: list[str] = ffmpeg.call_args.kwargs["filter_params"]
    return stream, filter_params


async def test_a_reused_queue_stream_plays_with_the_settings_of_the_player_that_plays_it() -> None:
    """The stream of a queue takes the DSP settings of each player that plays the queue."""
    provider, mass = _queue_stream_provider()
    queue_id = bind_queue_id(mass.player_queues, "pl_a")

    stream, filter_params = await _play(provider, _queue_media(queue_id, "item-1"), "snap_a")
    assert filter_params == ["volume=-3dB"]

    reused, filter_params = await _play(provider, _queue_media(queue_id, "item-2"), "snap_b")
    assert reused is stream
    assert filter_params == ["volume=2dB"]
    assert mass.streams.get_stream.call_args.args[2] == "snap_b"

    _, filter_params = await _play(provider, _queue_media(queue_id, "item-3"), "snap_a")
    assert filter_params == ["volume=-3dB"]
    assert mass.streams.get_stream.call_args.args[2] == "snap_a"


async def test_a_queue_stream_reused_by_its_own_player_changes_nothing() -> None:
    """Looking a queue's stream up for its own player asks for no new output plan or restart."""
    provider, mass = _queue_stream_provider()
    media = _queue_media(bind_queue_id(mass.player_queues, "pl_a"), "item-1")
    stream, _ = await _play(provider, media, "snap_a")
    stream._streamer_task = asyncio.ensure_future(asyncio.sleep(10))
    mass.streams.audio.get_player_output_plan.reset_mock()

    with patch.object(SnapcastMAStream, "setup", AsyncMock()):
        reused = await provider.get_snapcast_media_stream(media, filter_settings_owner="snap_a")

    assert reused is stream
    mass.streams.audio.get_player_output_plan.assert_not_called()
    assert not stream._restart_requested
    stream._streamer_task.cancel()


async def test_a_shared_stream_keeps_the_settings_of_the_player_that_started_it() -> None:
    """Another member joining the shared stream of a group leaves its DSP settings as they are."""
    provider, media = _group_media(shared=True)

    with patch.object(SnapcastMAStream, "setup", AsyncMock()):
        stream = await provider.get_snapcast_media_stream(media, filter_settings_owner="snap_a")
        reused = await provider.get_snapcast_media_stream(media, filter_settings_owner="snap_b")

    assert stream is not None
    assert reused is stream
    assert stream.filter_settings_owner == "snap_a"


async def test_the_shared_stream_of_a_group_is_not_the_stream_of_the_queue_it_holds() -> None:
    """A group that holds a queue a player played before shares a stream of its own."""
    provider, media = _group_media(shared=True)

    with patch.object(SnapcastMAStream, "setup", AsyncMock()):
        # the queue plays on a player of its own first
        with patch.object(provider.mass.players, "get_player", return_value=None):
            queue_stream = await provider.get_snapcast_media_stream(
                _queue_media(media.source_id or "", "item-1"), filter_settings_owner="snap_a"
            )
        shared_stream = await provider.get_snapcast_media_stream(
            media, filter_settings_owner="snap_b"
        )

    assert queue_stream is not None
    assert shared_stream is not None
    assert shared_stream is not queue_stream
    assert shared_stream.filter_settings_owner == "snap_b"


async def test_a_player_that_takes_a_queue_over_takes_the_other_groups_off_its_stream() -> None:
    """A group that stayed on the stream of a queue does not play along with its next player."""
    provider, mass = _queue_stream_provider()
    queue_id = bind_queue_id(mass.player_queues, "pl_a")
    groups = _groups(snap_a="default", snap_b="default", linked="default", elsewhere="other")
    await _play_on_player(provider, _queue_media(queue_id, "item-1"), "snap_a", groups)
    await groups["linked"].set_stream("queue-stream")

    await _play_on_player(provider, _queue_media(queue_id, "item-1"), "snap_b", groups)

    assert {name: group.stream for name, group in groups.items()} == {
        "snap_a": "default",
        "snap_b": "queue-stream",
        "linked": "default",
        "elsewhere": "other",
    }


@pytest.mark.parametrize("queue_item_id", ["item-1", "item-2"], ids=["again or seek", "skip"])
async def test_a_player_that_plays_its_queue_on_keeps_the_other_groups_on_its_stream(
    queue_item_id: str,
) -> None:
    """A group a user put on the stream of a player follows that player through every start."""
    provider, mass = _queue_stream_provider()
    queue_id = bind_queue_id(mass.player_queues, "pl_a")
    groups = _groups(snap_a="default", linked="default")
    await _play_on_player(provider, _queue_media(queue_id, "item-1"), "snap_a", groups)
    await groups["linked"].set_stream("queue-stream")

    await _play_on_player(provider, _queue_media(queue_id, queue_item_id), "snap_a", groups)

    assert groups["linked"].stream == "queue-stream"


async def test_a_new_leader_on_the_stream_waits_for_the_new_run() -> None:
    """A player that plays the stream of its former leader on does not replay its old audio."""
    provider, mass = _queue_stream_provider()
    queue_id = bind_queue_id(mass.player_queues, "pl_a")
    groups = _groups(snap_a="default", snap_b="default")
    await _play_on_player(provider, _queue_media(queue_id, "item-1"), "snap_a", groups)
    await groups["snap_b"].set_stream("queue-stream")

    wait_for_started = await _play_on_player(
        provider, _queue_media(queue_id, "item-2"), "snap_b", groups
    )

    wait_for_started.assert_awaited_once()
    assert groups["snap_b"].stream == "queue-stream"


@pytest.mark.parametrize("media_type", [MediaType.FLOW_STREAM, MediaType.ANNOUNCEMENT])
async def test_a_player_that_joins_a_shared_stream_leaves_the_other_groups_on_it(
    media_type: MediaType,
) -> None:
    """The stream of a group or an announcement plays on for everyone that is on it."""
    provider, media = _group_media(shared=True)
    media.media_type = media_type
    groups = _groups(snap_a="default", snap_b="default")
    await _play_on_player(provider, media, "snap_a", groups)

    await _play_on_player(provider, media, "snap_b", groups)

    assert groups["snap_a"].stream == "queue-stream"
    assert groups["snap_b"].stream == "queue-stream"


def _groups(**streams: str) -> dict[str, SimpleNamespace]:
    """Return Snapcast groups by name, each on the given stream."""

    def make_group(name: str, stream: str) -> SimpleNamespace:
        group = SimpleNamespace(name=name, stream=stream, clients=[])

        async def set_stream(stream_id: str) -> None:
            group.stream = stream_id

        group.set_stream = set_stream
        return group

    return {name: make_group(name, stream) for name, stream in streams.items()}


async def _play_on_player(
    provider: SnapCastProvider,
    media: PlayerMedia,
    player_id: str,
    groups: dict[str, SimpleNamespace],
) -> AsyncMock:
    """Start media on the player that owns the group of the same name; return its run wait."""
    provider._snapserver = MagicMock(groups=list(groups.values()))
    player = SnapCastPlayer.__new__(SnapCastPlayer)
    player.mass = provider.mass
    player._protocol_id = player_id
    player._player = None
    player._provider = provider
    player._announcement_clip_playing = False
    player.snap_client = cast("SnapclientProto", SimpleNamespace(group=groups[player_id]))
    player._poke_evt = asyncio.Event()

    async def setup(stream: SnapcastMAStream) -> None:
        stream.snap_stream = MagicMock(identifier="queue-stream")

    with (
        patch.object(SnapcastMAStream, "setup", setup),
        patch.object(SnapcastMAStream, "start_stream", AsyncMock()),
        patch.object(SnapcastMAStream, "wait_for_started", AsyncMock()) as wait_for_started,
        patch.object(
            provider, "ensure_player_owned_group", AsyncMock(return_value=groups[player_id])
        ),
    ):
        await player.play_media(media)
    return wait_for_started
