"""Tests for the shared playback session helper."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.auth import UserRole
from music_assistant_models.enums import PlayerFeature
from music_assistant_models.errors import (
    InsufficientPermissions,
    SetupFailedError,
    UnsupportedFeaturedException,
)

from music_assistant.helpers.shared_playback import (
    SharedPlaybackMode,
    SharedPlaybackSession,
    check_listen_in_access,
)
from tests.common import (
    MockProvider,
    as_user,
    attach_mock,
    collect_loop_errors,
    grouping_player_controller,
    use_queue_id_binding,
)

if TYPE_CHECKING:
    from music_assistant.controllers.players import PlayerController
    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.sendspin.provider import SendspinProvider


def _create_mock_mass(venue_player: MagicMock | None) -> MagicMock:
    """Create a mock MusicAssistant with a mocked players controller."""
    mass = MagicMock()
    mass.players.get_player.return_value = venue_player
    mass.players.cmd_set_members = AsyncMock()
    use_queue_id_binding(mass.player_queues)
    return mass


def _create_mock_remote_mass(
    sendspin: MagicMock,
) -> tuple[MagicMock, list[asyncio.Task[object]]]:
    """Create a mock MusicAssistant that tracks created tasks."""
    mass = MagicMock()
    tasks: list[asyncio.Task[object]] = []

    def _create_task(
        target: Coroutine[object, object, object],
        **_kwargs: object,
    ) -> asyncio.Task[object]:
        task = asyncio.create_task(target)
        tasks.append(task)
        return task

    mass.get_provider.return_value = sendspin
    mass.create_task.side_effect = _create_task
    return mass, tasks


def _create_venue_player(
    *,
    can_group_with: set[str] | None = None,
    group_members: list[str] | None = None,
    supports_set_members: bool = True,
) -> MagicMock:
    """Create a mock venue player with the given grouping capabilities."""
    player = MagicMock()
    player.available = True
    player.supported_features = {PlayerFeature.SET_MEMBERS} if supports_set_members else set()
    player.can_group_with = can_group_with or set()
    player.group_members = group_members or []
    return player


async def _wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait until the given condition returns true."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if condition():
            return
        await asyncio.sleep(0.05)
    raise TimeoutError("Condition not met within timeout")


# ==================== VENUE mode ====================


async def test_create_venue_session() -> None:
    """A venue session exposes the venue player's player/queue id."""
    mass = _create_mock_mass(_create_venue_player())

    session = await SharedPlaybackSession.create_venue(mass, "venue_player")

    assert session.mode == SharedPlaybackMode.VENUE
    assert session.player_id == "venue_player"
    assert session.queue_id == "venue_player"


async def test_create_venue_unknown_player() -> None:
    """Creating a venue session for an unknown player raises."""
    mass = _create_mock_mass(None)

    with pytest.raises(SetupFailedError):
        await SharedPlaybackSession.create_venue(mass, "unknown_player")


async def test_create_venue_unavailable_player() -> None:
    """Creating a venue session for a registered but unavailable player raises."""
    venue_player = _create_venue_player()
    venue_player.available = False
    mass = _create_mock_mass(venue_player)

    with pytest.raises(SetupFailedError):
        await SharedPlaybackSession.create_venue(mass, "venue_player")


async def test_venue_can_listen_in_feature_detection() -> None:
    """Listen-in is only possible when the venue player can group with the web player."""
    venue_player = _create_venue_player(can_group_with={"web_player_1"})
    mass = _create_mock_mass(venue_player)
    session = await SharedPlaybackSession.create_venue(mass, "venue_player")

    assert session.can_listen_in("web_player_1") is True
    assert session.can_listen_in("web_player_2") is False


async def test_venue_can_listen_in_already_grouped() -> None:
    """A web player that is already a group member can (still) listen in."""
    venue_player = _create_venue_player(group_members=["web_player_1"])
    mass = _create_mock_mass(venue_player)
    session = await SharedPlaybackSession.create_venue(mass, "venue_player")

    assert session.can_listen_in("web_player_1") is True


async def test_venue_can_listen_in_no_set_members() -> None:
    """Listen-in is not possible when the venue player does not support grouping."""
    venue_player = _create_venue_player(can_group_with={"web_player_1"}, supports_set_members=False)
    mass = _create_mock_mass(venue_player)
    session = await SharedPlaybackSession.create_venue(mass, "venue_player")

    assert session.can_listen_in("web_player_1") is False


async def test_venue_add_and_remove_guest_listener() -> None:
    """Guest listeners are attached/detached via the players controller."""
    venue_player = _create_venue_player(can_group_with={"web_player_1"})
    mass = _create_mock_mass(venue_player)
    session = await SharedPlaybackSession.create_venue(mass, "venue_player")

    await session.add_guest_listener("web_player_1")
    mass.players.cmd_set_members.assert_awaited_with(
        "venue_player", player_ids_to_add=["web_player_1"]
    )

    await session.remove_guest_listener("web_player_1")
    mass.players.cmd_set_members.assert_awaited_with(
        "venue_player", player_ids_to_remove=["web_player_1"]
    )


async def test_venue_restores_remembered_listener_only_when_missing() -> None:
    """Restore a tracked listener after its actual group membership disappears."""
    venue_player = _create_venue_player(can_group_with={"web_player_1"})
    guest_player = MagicMock()
    mass = _create_mock_mass(venue_player)
    mass.players.get_player.side_effect = lambda player_id: (
        venue_player if player_id == "venue_player" else guest_player
    )
    session = await SharedPlaybackSession.create_venue(mass, "venue_player")
    await session.add_guest_listener("web_player_1")
    venue_player.group_members = ["venue_player", "web_player_1"]
    mass.players.cmd_set_members.reset_mock()

    await session.restore_guest_listeners()
    mass.players.cmd_set_members.assert_not_awaited()

    venue_player.group_members = ["venue_player"]
    await session.restore_guest_listeners()

    mass.players.cmd_set_members.assert_awaited_once_with(
        "venue_player", player_ids_to_add=["web_player_1"]
    )
    assert session._guest_listeners == {"web_player_1"}


async def test_venue_restore_skips_disappeared_listener() -> None:
    """Keep a missing listener remembered without blocking playback restoration."""
    venue_player = _create_venue_player(can_group_with={"web_player_1"})
    guest_player = MagicMock()
    mass = _create_mock_mass(venue_player)
    players = {
        "venue_player": venue_player,
        "web_player_1": guest_player,
    }
    mass.players.get_player.side_effect = players.get
    session = await SharedPlaybackSession.create_venue(mass, "venue_player")
    await session.add_guest_listener("web_player_1")
    mass.players.cmd_set_members.reset_mock()
    players.pop("web_player_1")

    await session.restore_guest_listeners()

    mass.players.cmd_set_members.assert_not_awaited()
    assert session._guest_listeners == {"web_player_1"}


async def test_venue_restore_failure_does_not_block_playback() -> None:
    """Keep listener restoration best-effort when grouping temporarily fails."""
    venue_player = _create_venue_player(can_group_with={"web_player_1"})
    guest_player = MagicMock()
    mass = _create_mock_mass(venue_player)
    mass.players.get_player.side_effect = lambda player_id: (
        venue_player if player_id == "venue_player" else guest_player
    )
    session = await SharedPlaybackSession.create_venue(mass, "venue_player")
    await session.add_guest_listener("web_player_1")
    mass.players.cmd_set_members.reset_mock()
    mass.players.cmd_set_members.side_effect = UnsupportedFeaturedException(
        "Grouping temporarily unavailable"
    )

    await session.restore_guest_listeners()

    mass.players.cmd_set_members.assert_awaited_once_with(
        "venue_player", player_ids_to_add=["web_player_1"]
    )
    assert session._guest_listeners == {"web_player_1"}


async def test_venue_add_guest_listener_unsupported() -> None:
    """Attaching an incompatible web player raises."""
    venue_player = _create_venue_player(can_group_with=set())
    mass = _create_mock_mass(venue_player)
    session = await SharedPlaybackSession.create_venue(mass, "venue_player")

    with pytest.raises(UnsupportedFeaturedException):
        await session.add_guest_listener("web_player_1")
    mass.players.cmd_set_members.assert_not_awaited()


async def test_venue_close_detaches_only_tracked_listeners() -> None:
    """Closing a venue session only detaches the guest listeners it added."""
    venue_player = _create_venue_player(can_group_with={"web_player_1"})
    mass = _create_mock_mass(venue_player)
    session = await SharedPlaybackSession.create_venue(mass, "venue_player")
    await session.add_guest_listener("web_player_1")

    await session.close()

    mass.players.cmd_set_members.assert_awaited_with(
        "venue_player", player_ids_to_remove=["web_player_1"]
    )


async def test_venue_close_without_listeners() -> None:
    """Closing a venue session without listeners never touches the venue player."""
    mass = _create_mock_mass(_create_venue_player())
    session = await SharedPlaybackSession.create_venue(mass, "venue_player")

    await session.close()

    mass.players.cmd_set_members.assert_not_awaited()


# ==================== Listen-in access ====================


@pytest.fixture
def players_with_client_player() -> PlayerController:
    """Return a players controller with regular player "a" and private client player "pl_w"."""
    controller = grouping_player_controller("a")
    provider = cast("MockProvider", controller._protocols["proto_a"].provider)
    _, web_protocol = attach_mock(provider, "w", "Player W")
    web_protocol._attr_private = True
    for player in controller._players.values():
        player.refresh_state(signal_event=False)
    return controller


def test_listen_in_access_refuses_another_player_without_player_control(
    players_with_client_player: PlayerController,
) -> None:
    """A guest, who can not control players, can not use a player other than their own device."""
    mass = players_with_client_player.mass
    with (
        as_user([], role=UserRole.GUEST, client_player_id="w"),
        pytest.raises(InsufficientPermissions),
    ):
        check_listen_in_access(mass, "a")


def test_listen_in_access_accepts_the_own_client_player(
    players_with_client_player: PlayerController,
) -> None:
    """A guest may use the client player they connected on."""
    mass = players_with_client_player.mass
    with as_user([], role=UserRole.GUEST, client_player_id="w"):
        check_listen_in_access(mass, "pl_w")


def test_listen_in_access_passes_without_a_current_user(
    players_with_client_player: PlayerController,
) -> None:
    """A server-internal call, without a current user, may use any player."""
    check_listen_in_access(players_with_client_player.mass, "a")


# ==================== REMOTE mode ====================


async def test_create_remote_session(mass: MusicAssistant) -> None:
    """A remote session creates a hidden virtual player that owns a queue."""
    sendspin = cast("SendspinProvider | None", mass.get_provider("sendspin"))
    assert sendspin is not None

    session = await SharedPlaybackSession.create_remote(
        mass, owner_instance_id=sendspin.instance_id, display_name="Test Party"
    )

    assert session.mode == SharedPlaybackMode.REMOTE
    player = mass.players.get_player(session.player_id)
    assert player is not None
    assert player._hide_in_ui is True
    assert mass.player_queues.get(session.queue_id) is not None
    # listen-in is only possible for real, groupable sendspin players
    guest_player_id = await sendspin.create_virtual_player(
        owner_instance_id=sendspin.instance_id, display_name="Guest"
    )
    # refresh the host player's calculated state (normally debounced)
    player.update_state(signal_event=False)
    assert session.can_listen_in(guest_player_id) is True
    assert session.can_listen_in("nonexistent_player") is False
    await sendspin.remove_virtual_player(guest_player_id)

    await session.close()
    assert mass.players.get_player(session.player_id) is None
    # with the virtual host player gone, listen-in is no longer possible
    assert session.can_listen_in(guest_player_id) is False


async def test_remote_session_restores_listener_before_next_track(
    mass: MusicAssistant,
) -> None:
    """Restore real Sendspin membership after stop before the next queue track."""
    sendspin = cast("SendspinProvider | None", mass.get_provider("sendspin"))
    assert sendspin is not None
    await mass.config._create_provider_instance("test", {})
    assert mass.get_provider("test") is not None
    session = await SharedPlaybackSession.create_remote(
        mass,
        owner_instance_id=sendspin.instance_id,
        display_name="Test Party",
    )
    guest_player_id = await sendspin.create_virtual_player(
        owner_instance_id=sendspin.instance_id,
        display_name="Guest",
    )
    host_player = mass.players.get_player(session.player_id)
    assert host_player is not None
    host_player.update_state(signal_event=False)

    try:
        await session.add_guest_listener(guest_player_id)
        await _wait_for(lambda: guest_player_id in host_player.group_members)
        await mass.player_queues.play_media(session.queue_id, "test://track/0_0_0")
        await mass.player_queues.stop(session.queue_id)
        await mass.players.cmd_set_members(
            session.player_id,
            player_ids_to_remove=[guest_player_id],
        )
        await _wait_for(lambda: guest_player_id not in host_player.group_members)

        await session.restore_guest_listeners()
        await _wait_for(lambda: guest_player_id in host_player.group_members)
        await mass.player_queues.play_media(session.queue_id, "test://track/0_0_1")

        queue = mass.player_queues.get(session.queue_id)
        assert queue is not None
        assert queue.current_item is not None
        assert queue.current_item.uri == "test://track/0_0_1"
        assert session._guest_listeners == {guest_player_id}
    finally:
        await session.close()
        await sendspin.remove_virtual_player(guest_player_id)


async def test_create_remote_session_deterministic_id(mass: MusicAssistant) -> None:
    """Re-creating a remote session with the same session_id yields the same player."""
    sendspin = mass.get_provider("sendspin")
    assert sendspin is not None

    session = await SharedPlaybackSession.create_remote(
        mass,
        owner_instance_id=sendspin.instance_id,
        display_name="Test Party",
        session_id="my_party",
    )
    player_id = session.player_id
    await session.close()

    session = await SharedPlaybackSession.create_remote(
        mass,
        owner_instance_id=sendspin.instance_id,
        display_name="Test Party",
        session_id="my_party",
    )
    assert session.player_id == player_id
    await session.close()


async def test_create_remote_session_no_sendspin() -> None:
    """Creating a remote session without the Sendspin provider raises."""
    mass = MagicMock()
    mass.get_provider.return_value = None

    with pytest.raises(SetupFailedError):
        await SharedPlaybackSession.create_remote(
            mass, owner_instance_id="some_plugin", display_name="Test Party"
        )


async def test_cancelled_remote_creation_cleans_up_virtual_player() -> None:
    """Cancel promptly and remove the virtual player after creation finishes."""
    sendspin = MagicMock()
    mass, tasks = _create_mock_remote_mass(sendspin)
    creation_started = asyncio.Event()
    allow_creation = asyncio.Event()
    cleanup_finished = asyncio.Event()

    async def _create_virtual_player(**_kwargs: object) -> str:
        creation_started.set()
        await allow_creation.wait()
        return "virtual-player"

    async def _remove_virtual_player(_player_id: str, **_kwargs: object) -> None:
        cleanup_finished.set()

    sendspin.create_virtual_player = AsyncMock(side_effect=_create_virtual_player)
    sendspin.is_virtual_player.return_value = True
    sendspin.remove_virtual_player = AsyncMock(side_effect=_remove_virtual_player)

    session_task = asyncio.create_task(
        SharedPlaybackSession.create_remote(
            mass,
            owner_instance_id="plugin--test",
            display_name="Test Party",
            session_id="test",
        )
    )
    await creation_started.wait()
    session_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await session_task
    assert not cleanup_finished.is_set()

    allow_creation.set()
    await cleanup_finished.wait()
    await asyncio.gather(*tasks)

    sendspin.remove_virtual_player.assert_awaited_once_with("virtual-player")
    assert all(task.done() for task in tasks)


async def test_cancelled_remote_creation_failure_is_observed() -> None:
    """Observe a creation error after the caller has already been cancelled."""
    sendspin = MagicMock()
    mass, tasks = _create_mock_remote_mass(sendspin)
    creation_started = asyncio.Event()
    allow_creation = asyncio.Event()

    async def _create_virtual_player(**_kwargs: object) -> str:
        creation_started.set()
        await allow_creation.wait()
        raise RuntimeError("creation failed")

    sendspin.create_virtual_player = AsyncMock(side_effect=_create_virtual_player)
    sendspin.remove_virtual_player = AsyncMock()

    with patch("music_assistant.helpers.shared_playback.LOGGER") as logger:
        session_task = asyncio.create_task(
            SharedPlaybackSession.create_remote(
                mass,
                owner_instance_id="plugin--test",
                display_name="Test Party",
            )
        )
        await creation_started.wait()
        session_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await session_task

        allow_creation.set()
        await tasks[1]

    logger.debug.assert_called_once()
    sendspin.remove_virtual_player.assert_not_awaited()
    assert all(task.done() for task in tasks)


async def test_cancelled_remote_creation_failure_logs_no_loop_error() -> None:
    """A creation failure observed after the caller was cancelled is not reported to the loop."""
    sendspin = MagicMock()
    mass, tasks = _create_mock_remote_mass(sendspin)
    creation_started = asyncio.Event()
    allow_creation = asyncio.Event()

    async def _create_virtual_player(**_kwargs: object) -> str:
        creation_started.set()
        await allow_creation.wait()
        raise RuntimeError("creation failed")

    sendspin.create_virtual_player = AsyncMock(side_effect=_create_virtual_player)
    sendspin.remove_virtual_player = AsyncMock()

    with (
        collect_loop_errors() as reported,
        patch("music_assistant.helpers.shared_playback.LOGGER") as logger,
    ):
        session_task = asyncio.create_task(
            SharedPlaybackSession.create_remote(
                mass,
                owner_instance_id="plugin--test",
                display_name="Test Party",
            )
        )
        await creation_started.wait()
        session_task.cancel()
        # the cancellation must be fully processed before the gate is released, so the
        # creation failure reliably lands after the caller has already given up -- releasing
        # the gate first would let the failure race the cancellation and pass even on the
        # buggy shield-based code
        with pytest.raises(asyncio.CancelledError):
            await session_task

        allow_creation.set()
        await tasks[1]

    logger.debug.assert_called_once()  # the cleanup task still observes and logs the failure
    sendspin.remove_virtual_player.assert_not_awaited()
    assert all(task.done() for task in tasks)
    assert reported == []


async def test_cancelled_remote_creation_timeout_cancels_task() -> None:
    """Bound cleanup when virtual-player creation does not finish."""
    sendspin = MagicMock()
    mass, tasks = _create_mock_remote_mass(sendspin)
    creation_started = asyncio.Event()
    creation_cancelled = asyncio.Event()
    never_finish = asyncio.Event()

    async def _create_virtual_player(**_kwargs: object) -> str:
        creation_started.set()
        try:
            await never_finish.wait()
        finally:
            creation_cancelled.set()
        return "virtual-player"

    sendspin.create_virtual_player = AsyncMock(side_effect=_create_virtual_player)

    with patch(
        "music_assistant.helpers.shared_playback.REMOTE_CREATION_CLEANUP_TIMEOUT",
        0.01,
    ):
        session_task = asyncio.create_task(
            SharedPlaybackSession.create_remote(
                mass,
                owner_instance_id="plugin--test",
                display_name="Test Party",
            )
        )
        await creation_started.wait()
        session_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await session_task

        await creation_cancelled.wait()
        await tasks[1]

    assert tasks[0].cancelled()
    assert all(task.done() for task in tasks)


async def test_cancelled_remote_creation_cleans_up_late_success() -> None:
    """Remove a virtual player returned after bounded creation cleanup ends."""
    sendspin = MagicMock()
    mass, tasks = _create_mock_remote_mass(sendspin)
    creation_started = asyncio.Event()
    cancellation_received = asyncio.Event()
    allow_late_success = asyncio.Event()
    cleanup_finished = asyncio.Event()
    never_finish = asyncio.Event()

    async def _create_virtual_player(**_kwargs: object) -> str:
        creation_started.set()
        try:
            await never_finish.wait()
        except asyncio.CancelledError:
            cancellation_received.set()
            await allow_late_success.wait()
        return "virtual-player"

    async def _remove_virtual_player(_player_id: str, **_kwargs: object) -> None:
        cleanup_finished.set()

    sendspin.create_virtual_player = AsyncMock(side_effect=_create_virtual_player)
    sendspin.is_virtual_player.return_value = True
    sendspin.remove_virtual_player = AsyncMock(side_effect=_remove_virtual_player)

    with patch(
        "music_assistant.helpers.shared_playback.REMOTE_CREATION_CLEANUP_TIMEOUT",
        0.01,
    ):
        session_task = asyncio.create_task(
            SharedPlaybackSession.create_remote(
                mass,
                owner_instance_id="plugin--test",
                display_name="Test Party",
            )
        )
        await creation_started.wait()
        session_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await session_task

        await cancellation_received.wait()
        await tasks[1]
        assert not cleanup_finished.is_set()
        allow_late_success.set()
        await cleanup_finished.wait()
        await asyncio.gather(*tasks)

    sendspin.remove_virtual_player.assert_awaited_once_with("virtual-player")
    assert all(task.done() for task in tasks)


async def test_cancelled_remote_creation_retries_cleanup() -> None:
    """Retry cleanup when removing the created virtual player fails temporarily."""
    sendspin = MagicMock()
    mass = MagicMock()
    sendspin.is_virtual_player.return_value = True
    sendspin.remove_virtual_player = AsyncMock(
        side_effect=[RuntimeError("temporary failure"), None]
    )
    cleanup_required = asyncio.get_running_loop().create_future()
    cleanup_required.set_result(True)

    async def _created_player() -> str:
        return "virtual-player"

    creation_task = asyncio.create_task(_created_player())
    with patch(
        "music_assistant.helpers.shared_playback.REMOTE_REMOVAL_CLEANUP_DELAYS",
        (0.0, 0.0),
    ):
        await SharedPlaybackSession._cleanup_cancelled_remote_creation(
            mass,
            sendspin,
            creation_task,
            cleanup_required,
        )

    assert sendspin.remove_virtual_player.await_count == 2


async def test_cancelled_remote_creation_awaits_a_slow_removal() -> None:
    """Await a slow virtual-player removal to completion instead of abandoning it."""
    sendspin = MagicMock()
    mass = MagicMock()
    removal_completed = asyncio.Event()

    async def _remove_virtual_player(_player_id: str, **_kwargs: object) -> None:
        await asyncio.sleep(0.1)
        removal_completed.set()

    sendspin.is_virtual_player.return_value = True
    sendspin.remove_virtual_player = AsyncMock(side_effect=_remove_virtual_player)
    cleanup_required = asyncio.get_running_loop().create_future()
    cleanup_required.set_result(True)

    async def _created_player() -> str:
        return "virtual-player"

    creation_task = asyncio.create_task(_created_player())
    with (
        patch(
            "music_assistant.helpers.shared_playback.REMOTE_REMOVAL_CLEANUP_DELAYS",
            (0.0,),
        ),
        # the bound this path used to carry, patched back in so the removal is
        # cut short - and this test fails - if it ever returns
        patch(
            "music_assistant.helpers.shared_playback.REMOTE_REMOVAL_CLEANUP_TIMEOUT",
            0.01,
            create=True,
        ),
        patch("music_assistant.helpers.shared_playback.LOGGER") as logger,
    ):
        await SharedPlaybackSession._cleanup_cancelled_remote_creation(
            mass,
            sendspin,
            creation_task,
            cleanup_required,
        )

    assert removal_completed.is_set()
    assert sendspin.remove_virtual_player.await_count == 1
    logger.warning.assert_not_called()


async def test_remote_close_is_idempotent(mass: MusicAssistant) -> None:
    """Closing a remote session twice does not raise."""
    sendspin = mass.get_provider("sendspin")
    assert sendspin is not None

    session = await SharedPlaybackSession.create_remote(
        mass, owner_instance_id=sendspin.instance_id, display_name="Test Party"
    )
    await session.close()
    await session.close()
