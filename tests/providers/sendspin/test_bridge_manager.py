"""Tests for the shared Sendspin bridge manager lifecycle reconciliation."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import IdentifierType

from music_assistant.constants import CONF_UNDERLYING_PLAYER_ID
from music_assistant.providers.sendspin.bridge_manager import (
    SendspinBridgeManagerBase,
    evaluate_bridge_of,
    evaluate_bridges_of_player,
)
from music_assistant.providers.sendspin.player import SendspinPlayer
from tests.common import use_real_bridge_holders

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tests.scenarios.harness import FakeProtocol, Scenario

BASE_ID = "base_1"
CLIENT_ID = f"spb_{BASE_ID}"
# the player of the bridged protocol has an id of its own
PLAYER_ID = "pl0123456789ab"
# the Sendspin client the bridged device runs itself
OWN_CLIENT_ID = "sendspin_own"
KITCHEN = {IdentifierType.MAC_ADDRESS: "54:78:C9:E6:0D:A0"}


class FakeBridge:
    """Minimal Sendspin bridge implementation for testing."""

    def __init__(self, sendspin_server: Any, protocol: Any = None) -> None:
        """Initialize the fake bridge."""
        self.sendspin_server = sendspin_server
        self.protocol = protocol
        self.started = False
        self.stopped = False

    @property
    def is_registered(self) -> bool:
        """Return whether the bridge is registered with Sendspin."""
        return self.started and not self.stopped

    async def start(self) -> None:
        """Register the bridge as an external Sendspin client."""
        self.started = True

    async def stop(self) -> None:
        """Stop and unregister the bridge."""
        self.stopped = True


class FakeBridgeManager(SendspinBridgeManagerBase[FakeBridge]):
    """Concrete bridge manager with controllable policy for testing."""

    policy_result = True

    def qualifies(self, protocol: Any) -> bool:
        """Return whether provider policy wants a bridge for this protocol."""
        return self.policy_result

    def _own_client_id(self, protocol: Any) -> str | None:
        """Return the Sendspin client_id a bridge gives the device of the given protocol."""
        return f"spb_{protocol.protocol_id}"

    def _create_bridge(self, protocol: Any) -> FakeBridge:
        """Create a (not yet started) bridge instance for the given protocol."""
        return FakeBridge(self.sendspin_server, protocol)


class _Environment:
    """A bridge manager with a mocked server around it."""

    def __init__(self) -> None:
        """Build the manager and one attached protocol of its provider."""
        # the protocols the controller holds, the protocol records, the player records
        self.protocols: dict[str, Any] = {}
        self.records: dict[str, dict[str, Any]] = {}
        self.player_records: dict[str, Any] = {f"players/{PLAYER_ID}": {"enabled": True}}
        # the protocols the server does not want attached (switched off, player disabled)
        self.unwanted: set[str] = set()
        mass = MagicMock()
        mass.subscribe = MagicMock(return_value=MagicMock())
        mass.create_task = MagicMock(
            side_effect=lambda coro, **_kwargs: asyncio.get_running_loop().create_task(coro)
        )
        self.sendspin_provider = MagicMock()
        use_real_bridge_holders(self.sendspin_provider)
        mass.get_provider = MagicMock(
            side_effect=lambda domain: self.sendspin_provider if domain == "sendspin" else None
        )
        mass.players.get_protocol = MagicMock(side_effect=self.protocols.get)
        mass.players.wants_protocol = MagicMock(
            side_effect=lambda protocol_id: protocol_id not in self.unwanted
        )
        mass.players.remove_protocol = AsyncMock()
        # the player of the protocols, with those that are attached to it
        self.player = MagicMock(player_id=PLAYER_ID, attached_protocols={})
        mass.players.get_player = MagicMock(return_value=self.player)
        mass.players.get_player_id_of_protocol = MagicMock(return_value=PLAYER_ID)
        mass.config.get_protocol_record = MagicMock(side_effect=self.records.get)
        mass.config.get_protocol_ids_of_player = MagicMock(
            side_effect=lambda player_id: [
                protocol_id
                for protocol_id, record in self.records.items()
                if record["player_id"] == player_id
            ]
        )
        mass.config.get_protocol_value = MagicMock(
            side_effect=lambda protocol_id, key, default=None: (
                self.records.get(protocol_id) or {"values": {}}
            )["values"].get(key, default)
        )
        mass.config.is_protocol_switched_on = MagicMock(
            side_effect=lambda protocol_id: (self.records.get(protocol_id) or {}).get(
                "enabled", True
            )
        )
        mass.config.get = MagicMock(
            side_effect=lambda key, default=None: self.player_records.get(key, default)
        )
        mass.config.save_protocol_config = AsyncMock()
        self.mass = mass
        provider = MagicMock(domain="fake")
        provider.mass = mass
        provider.get_protocol = lambda protocol_id: self.protocols.get(protocol_id)
        provider.logger = logging.getLogger("test.bridge_manager")
        self.provider = provider
        self.manager = FakeBridgeManager(provider)
        provider.bridge_manager = self.manager
        self.protocol = self.attach(BASE_ID)

    def attach(self, protocol_id: str) -> Any:
        """
        Attach a new protocol object of the provider to the player.

        :param protocol_id: Id of the protocol.
        """
        protocol = MagicMock()
        protocol.protocol_id = protocol_id
        protocol.display_name = "Test Player"
        protocol.provider = self.provider
        protocol.player = self.player
        protocol._on_detach_callbacks = []
        self.protocols[protocol_id] = protocol
        self.player.attached_protocols[protocol_id] = protocol
        self.provider.protocols = list(self.protocols.values())
        return protocol

    def detach(self, protocol: Any) -> None:
        """
        Detach a protocol the way the controller does: it runs the detach callbacks.

        :param protocol: The protocol object to detach.
        """
        self.protocols.pop(protocol.protocol_id, None)
        self.player.attached_protocols.pop(protocol.protocol_id, None)
        protocol.player = None
        callbacks, protocol._on_detach_callbacks = protocol._on_detach_callbacks, []
        for callback in callbacks:
            callback()

    def store_client(self, *, underlying_id: str = BASE_ID, enabled: bool = True) -> None:
        """
        Store the protocol record of the bridge client, as its attach does.

        :param underlying_id: The protocol the client rides on.
        :param enabled: Whether its output is switched on.
        """
        self.records[CLIENT_ID] = {
            "protocol_id": CLIENT_ID,
            "provider": "sendspin",
            "player_id": PLAYER_ID,
            "enabled": enabled,
            "values": {CONF_UNDERLYING_PLAYER_ID: underlying_id},
        }

    def store_own_client(self, client_id: str = OWN_CLIENT_ID) -> None:
        """
        Store the protocol record of a Sendspin client that rides on no other protocol.

        :param client_id: Id of the client.
        """
        self.records[client_id] = {
            "protocol_id": client_id,
            "provider": "sendspin",
            "player_id": PLAYER_ID,
            "enabled": True,
            "values": {},
        }

    def attach_own_client(self, client_id: str = OWN_CLIENT_ID) -> None:
        """
        Attach a Sendspin client that rides on no other protocol to the player.

        :param client_id: Id of the client.
        """
        self.store_own_client(client_id)
        self.player.attached_protocols[client_id] = SimpleNamespace(
            protocol_id=client_id,
            provider=SimpleNamespace(domain="sendspin", bridge_manager=None),
            underlying_protocol_id=None,
        )


def _register(scenario: Scenario, client: FakeProtocol) -> Callable[[FakeBridge], Awaitable[None]]:
    """
    Return the start of a bridge that registers its client with the running server.

    :param scenario: The running server.
    :param client: The Sendspin protocol of the bridge.
    """

    async def _start(bridge: FakeBridge) -> None:
        bridge.started = True
        await scenario.mass.players.register(client)

    return _start


def _unregister(
    scenario: Scenario, client: FakeProtocol
) -> Callable[[FakeBridge], Awaitable[None]]:
    """
    Return the stop of a bridge that takes its client off the running server.

    :param scenario: The running server.
    :param client: The Sendspin protocol of the bridge.
    """

    async def _stop(bridge: FakeBridge) -> None:
        bridge.stopped = True
        await scenario.mass.players.unregister(client.protocol_id)

    return _stop


async def _bridged_kitchen(
    scenario: Scenario,
) -> tuple[FakeProtocol, FakeProtocol, FakeBridgeManager]:
    """
    Add an AirPlay device with a bridge manager to the running server.

    Returns its protocol, the Sendspin protocol of its bridge and the manager.

    :param scenario: The running server.
    """
    airplay: Any = await scenario.add_provider("airplay")
    sendspin: Any = await scenario.add_provider("sendspin")
    use_real_bridge_holders(sendspin)
    sendspin.server_api = object()
    carrier = airplay.protocol("ap_kitchen", "Kitchen", role="audio", identifiers=KITCHEN)
    bridge_client = sendspin.protocol(
        "spb_ap_kitchen", "Kitchen", role="audio", underlying_protocol_id="ap_kitchen"
    )
    # only the bridge registers its client
    scenario.set_present("spb_ap_kitchen", False)
    manager = airplay.bridge_manager = FakeBridgeManager(airplay)
    return carrier, bridge_client, manager


async def test_bridge_created_for_an_attached_protocol() -> None:
    """A protocol attached to its player gets a bridge while Sendspin is loaded."""
    env = _Environment()

    await env.manager.evaluate_bridge(env.protocol)

    bridge = env.manager.get_bridge(BASE_ID)
    assert bridge is not None
    assert bridge.is_registered


async def test_no_bridge_for_a_protocol_that_waits_for_its_player() -> None:
    """A bridge belongs to the player of the protocol it rides on, so it waits for that."""
    env = _Environment()
    env.protocol.player = None

    await env.manager.evaluate_bridge(env.protocol)

    assert env.manager.get_bridge(BASE_ID) is None


async def test_no_bridge_for_an_object_that_is_not_the_attached_one() -> None:
    """An object the controller does not hold under its id gets no bridge."""
    env = _Environment()
    del env.protocols[BASE_ID]

    await env.manager.evaluate_bridge(env.protocol)

    assert env.manager.get_bridge(BASE_ID) is None


async def test_no_bridge_without_sendspin() -> None:
    """Without the Sendspin provider there is no server to register a bridge with."""
    env = _Environment()
    env.mass.get_provider = MagicMock(return_value=None)

    await env.manager.evaluate_bridge(env.protocol)

    assert env.manager.get_bridge(BASE_ID) is None


async def test_bridge_stops_when_its_protocol_is_detached() -> None:
    """A device that is gone, a disabled player or an unloading provider takes the bridge along."""
    env = _Environment()
    await env.manager.evaluate_bridge(env.protocol)
    bridge = env.manager.get_bridge(BASE_ID)
    assert bridge is not None

    env.detach(env.protocol)
    await asyncio.sleep(0)

    assert env.manager.get_bridge(BASE_ID) is None
    assert bridge.stopped
    env.mass.players.remove_protocol.assert_not_awaited()


async def test_protocol_attached_again_gets_a_new_bridge() -> None:
    """The bridge of a protocol found again is built anew, after the old one went."""
    env = _Environment()
    await env.manager.evaluate_bridge(env.protocol)
    old_bridge = env.manager.get_bridge(BASE_ID)
    assert old_bridge is not None

    env.detach(env.protocol)
    new_protocol = env.attach(BASE_ID)
    await env.manager.evaluate_bridge(new_protocol)

    new_bridge = env.manager.get_bridge(BASE_ID)
    assert old_bridge.stopped
    assert new_bridge is not None
    assert new_bridge.protocol is new_protocol


async def test_bridge_stops_when_its_output_is_switched_off() -> None:
    """The user switching the Sendspin output off takes the bridge away, its config stays."""
    env = _Environment()
    await env.manager.evaluate_bridge(env.protocol)
    bridge = env.manager.get_bridge(BASE_ID)
    assert bridge is not None

    env.store_client(enabled=False)
    env.unwanted.add(CLIENT_ID)
    # what the Sendspin protocol of the bridge asks for when it is detached
    await evaluate_bridge_of(env.mass, BASE_ID)

    assert env.manager.get_bridge(BASE_ID) is None
    assert bridge.stopped
    env.mass.players.remove_protocol.assert_not_awaited()
    env.mass.config.save_protocol_config.assert_not_awaited()


async def test_bridge_comes_back_when_its_output_is_switched_on() -> None:
    """Switching the output on again sets the bridge up through the protocol it rides on."""
    env = _Environment()
    env.store_client(enabled=False)
    env.unwanted.add(CLIENT_ID)
    await env.manager.evaluate_bridge(env.protocol)
    assert env.manager.get_bridge(BASE_ID) is None

    env.records[CLIENT_ID]["enabled"] = True
    env.unwanted.clear()
    await evaluate_bridge_of(env.mass, BASE_ID)

    assert env.manager.get_bridge(BASE_ID) is not None


@pytest.mark.parametrize("own_client", ["attached", "away"])
async def test_no_bridge_for_a_player_with_its_own_sendspin_client(own_client: str) -> None:
    """A device that is a Sendspin client itself gets no bridge, also while that client is away."""
    env = _Environment()
    env.store_client()
    if own_client == "attached":
        env.attach_own_client()
    else:
        env.store_own_client()

    await env.manager.evaluate_bridge(env.protocol)
    await env.manager.setup_bridge(env.protocol)

    assert env.manager.get_bridge(BASE_ID) is None


async def test_bridge_gives_way_to_the_own_client_and_comes_back_when_that_is_off() -> None:
    """The bridge stops with its record kept, and is set up again once the client is off."""
    env = _Environment()
    env.store_client()
    await env.manager.evaluate_bridge(env.protocol)
    bridge = env.manager.get_bridge(BASE_ID)
    assert bridge is not None
    record = deepcopy(env.records[CLIENT_ID])

    env.attach_own_client()
    await env.manager.evaluate_bridge(env.protocol)

    assert env.manager.get_bridge(BASE_ID) is None
    assert bridge.stopped
    assert env.records[CLIENT_ID] == record
    env.mass.players.remove_protocol.assert_not_awaited()

    del env.player.attached_protocols[OWN_CLIENT_ID]
    env.records[OWN_CLIENT_ID]["enabled"] = False
    await env.manager.evaluate_bridge(env.protocol)

    assert env.manager.get_bridge(BASE_ID) is not None


async def test_a_client_under_the_id_of_a_bridge_does_not_keep_the_bridge_away() -> None:
    """A Cast receiver app that connected before its bridge is no client of the device itself."""
    env = _Environment()
    env.attach_own_client(CLIENT_ID)

    await env.manager.evaluate_bridge(env.protocol)

    assert env.manager.get_bridge(BASE_ID) is not None


async def test_bridge_follows_the_own_client_of_its_player(scenario: Scenario) -> None:
    """The bridge is evaluated when the own client attaches, is switched off or on, or is removed."""
    carrier, bridge_client, manager = await _bridged_kitchen(scenario)
    own_client = scenario.provider("sendspin").protocol(
        "sendspin_own", "Kitchen", role="audio", identifiers=KITCHEN
    )
    scenario.set_present("sendspin_own", False)
    with (
        patch.object(FakeBridge, "start", _register(scenario, bridge_client)),
        patch.object(FakeBridge, "stop", _unregister(scenario, bridge_client)),
    ):
        await scenario.register(carrier)
        # as a provider does for a protocol of its own that was attached
        await manager.evaluate_bridge(carrier)
        await scenario.idle()
        player_id = scenario.single_player(carrier, bridge_client).player_id
        assert manager.get_bridge("ap_kitchen") is not None

        await scenario.register(own_client)
        await scenario.idle()
        assert scenario.player_of(own_client) == player_id
        assert manager.get_bridge("ap_kitchen") is None
        assert scenario.mass.config.get_protocol_record("spb_ap_kitchen") is not None

        await scenario.mass.config.save_protocol_config("sendspin_own", {"enabled": False})
        await scenario.idle()
        assert manager.get_bridge("ap_kitchen") is not None
        assert scenario.player_of(bridge_client) == player_id

        await scenario.mass.config.save_protocol_config("sendspin_own", {"enabled": True})
        await scenario.idle()
        assert manager.get_bridge("ap_kitchen") is None

        await scenario.mass.players.remove_protocol("sendspin_own")
        await scenario.idle()
        assert manager.get_bridge("ap_kitchen") is not None
        assert scenario.player_of(bridge_client) == player_id
        await manager.close()


async def test_bridge_runs_while_the_own_client_is_connected_as_a_web_player(
    scenario: Scenario,
) -> None:
    """A stored client that connects as a browser is a player of its own, no output of the device."""
    carrier, bridge_client, manager = await _bridged_kitchen(scenario)
    sendspin = scenario.provider("sendspin")
    own_client = sendspin.protocol("sendspin_own", "Kitchen", role="audio", identifiers=KITCHEN)
    with (
        patch.object(FakeBridge, "start", _register(scenario, bridge_client)),
        patch.object(FakeBridge, "stop", _unregister(scenario, bridge_client)),
    ):
        await scenario.register(carrier)
        player_id = scenario.single_player(carrier).player_id
        await scenario.register(own_client)
        await scenario.unregister(own_client)
        await manager.evaluate_bridge(carrier)
        await scenario.idle()
        assert manager.get_bridge("ap_kitchen") is None

        web = sendspin.protocol("sendspin_own", "Kitchen", role="native", session_only=True)
        await scenario.register(web)
        # as the Sendspin protocol of a client does that attached as a player of its own
        await evaluate_bridges_of_player(scenario.mass, player_id)
        await scenario.idle()

        assert scenario.player_of(web) == "sendspin_own"
        assert manager.get_bridge("ap_kitchen") is not None
        assert scenario.player_of(bridge_client) == player_id
        await manager.close()


async def test_evaluating_a_protocol_that_is_not_attached_does_nothing() -> None:
    """A protocol that is not attached, or of a provider without bridges, is left alone."""
    env = _Environment()
    env.protocol.player = None

    await evaluate_bridge_of(env.mass, BASE_ID)
    await evaluate_bridge_of(env.mass, "unknown")

    assert env.manager.get_bridge(BASE_ID) is None


@pytest.mark.parametrize("underlying_id", [BASE_ID, "gone", None])
async def test_a_sendspin_output_rejoins_a_group_its_bridge_returns_to(
    underlying_id: str | None,
) -> None:
    """The return of a bridge counts as that of the Sendspin output that rides on it."""
    env = _Environment()
    output = MagicMock(spec=SendspinPlayer, mass=env.mass, underlying_protocol_id=underlying_id)
    assert not SendspinPlayer.rejoins_group(output, "group_player")

    with patch.object(env.manager, "returns_to_group", return_value=True) as returns:
        assert SendspinPlayer.rejoins_group(output, "group_player") is (underlying_id == BASE_ID)

    if underlying_id == BASE_ID:
        returns.assert_called_once_with(BASE_ID, "group_player")


async def test_policy_denial_removes_the_bridge_and_its_client() -> None:
    """A protocol that must not have a bridge loses it, with the client protocol and config."""
    env = _Environment()
    await env.manager.evaluate_bridge(env.protocol)
    assert env.manager.get_bridge(BASE_ID) is not None
    env.store_client()

    env.manager.policy_result = False
    await env.manager.evaluate_bridge(env.protocol)

    assert env.manager.get_bridge(BASE_ID) is None
    env.mass.players.remove_protocol.assert_awaited_once_with(CLIENT_ID)


async def test_permanent_removal_leaves_a_client_riding_on_another_protocol_alone() -> None:
    """Another manager can compute the same client id for the device: its client stays."""
    env = _Environment()
    await env.manager.evaluate_bridge(env.protocol)
    # the client with this id rides on the Cast protocol of the same speaker
    env.store_client(underlying_id="cast_protocol")

    await env.manager.remove_bridge(BASE_ID, permanent=True)

    assert env.manager.get_bridge(BASE_ID) is None
    env.mass.players.remove_protocol.assert_not_awaited()


async def test_permanent_removal_of_an_attached_client_checks_what_it_rides_on() -> None:
    """An attached client is judged by the protocol it reports to ride on."""
    env = _Environment()
    await env.manager.evaluate_bridge(env.protocol)
    client = env.attach(CLIENT_ID)
    client.underlying_protocol_id = "cast_protocol"

    await env.manager.remove_bridge(BASE_ID, permanent=True)
    env.mass.players.remove_protocol.assert_not_awaited()

    client.underlying_protocol_id = BASE_ID
    await env.manager.remove_bridge(BASE_ID, permanent=True)
    env.mass.players.remove_protocol.assert_awaited_once_with(CLIENT_ID)


async def test_stale_disabled_client_is_enabled_again_when_its_player_is_gone() -> None:
    """A client disabled under a player that no longer exists is switched on again."""
    env = _Environment()
    env.store_client(enabled=False)
    env.records[CLIENT_ID]["player_id"] = "pl_gone"

    await env.manager.evaluate_bridge(env.protocol)

    env.mass.config.save_protocol_config.assert_awaited_once_with(CLIENT_ID, {"enabled": True})


async def test_stale_disabled_client_without_a_player_is_enabled_again() -> None:
    """A disabled client that never belonged to a player is switched on again."""
    env = _Environment()
    env.store_client(enabled=False)
    env.records[CLIENT_ID]["player_id"] = None

    await env.manager.evaluate_bridge(env.protocol)

    env.mass.config.save_protocol_config.assert_awaited_once_with(CLIENT_ID, {"enabled": True})


async def test_disabled_client_of_an_existing_player_is_respected() -> None:
    """A client the user switched off on a player that exists stays off."""
    env = _Environment()
    env.store_client(enabled=False)
    env.unwanted.add(CLIENT_ID)

    await env.manager.evaluate_bridge(env.protocol)

    env.mass.config.save_protocol_config.assert_not_awaited()
    assert env.manager.get_bridge(BASE_ID) is None


async def test_stale_bridge_rebuilt_after_sendspin_reload() -> None:
    """A bridge bound to a replaced Sendspin server is rebuilt."""
    env = _Environment()
    await env.manager.evaluate_bridge(env.protocol)
    old_bridge = env.manager.get_bridge(BASE_ID)
    assert old_bridge is not None

    # Simulate a sendspin provider reload (new server instance)
    new_provider = MagicMock()
    use_real_bridge_holders(new_provider)
    env.mass.get_provider = MagicMock(
        side_effect=lambda domain: new_provider if domain == "sendspin" else None
    )
    await env.manager.evaluate_bridge(env.protocol)

    new_bridge = env.manager.get_bridge(BASE_ID)
    assert old_bridge.stopped
    assert new_bridge is not None
    assert new_bridge is not old_bridge
    assert new_bridge.sendspin_server is new_provider.server_api


async def test_provider_change_evaluates_the_attached_protocols_only() -> None:
    """A provider (un)loading re-evaluates the protocols that are attached to a player."""
    env = _Environment()
    waiting = env.attach("base_2")
    del env.player.attached_protocols["base_2"]
    waiting.player = None

    await env.manager._on_providers_updated(MagicMock())

    assert env.manager.get_bridge(BASE_ID) is not None
    assert env.manager.get_bridge("base_2") is None


@pytest.mark.parametrize("claimed", [False, True], ids=["registered", "claimed"])
async def test_the_bridge_that_registers_or_claims_its_client_holds_it(claimed: bool) -> None:
    """The bridge that registered or claimed a client holds it until its bridge goes."""
    env = _Environment()

    with patch.object(env.manager, "_try_claim_existing", AsyncMock(return_value=claimed)):
        await env.manager.evaluate_bridge(env.protocol)

    assert env.sendspin_provider.get_bridge_holder(CLIENT_ID) == BASE_ID

    await env.manager.remove_bridge(BASE_ID)

    assert env.sendspin_provider.get_bridge_holder(CLIENT_ID) is None


async def test_a_bridge_that_fails_after_registering_takes_its_client_along() -> None:
    """A bridge whose start fails after it registered its client holds it while it is stopped."""
    env = _Environment()
    holder_at_stop: list[str | None] = []

    class _FailingBridge(FakeBridge):
        async def start(self) -> None:
            self.started = True
            raise RuntimeError("the wiring after the registration failed")

        async def stop(self) -> None:
            holder_at_stop.append(env.sendspin_provider.get_bridge_holder(CLIENT_ID))
            await super().stop()

    with patch.object(
        env.manager,
        "_create_bridge",
        lambda protocol: _FailingBridge(env.manager.sendspin_server, protocol),
    ):
        await env.manager.evaluate_bridge(env.protocol)

    assert holder_at_stop == [BASE_ID], "the bridge did not hold its client when it was stopped"
    assert env.sendspin_provider.get_bridge_holder(CLIENT_ID) is None
    assert env.manager.get_bridge(BASE_ID) is None
