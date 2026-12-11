"""Tests for the in-place player refresh and player class selection."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock

import pytest
from aiosendspin.server import ClientConnectedEvent
from music_assistant_models.enums import PlayerFeature, PlayerType

import music_assistant.providers.sendspin.player as player_module
import music_assistant.providers.sendspin.provider as provider_module
from music_assistant.helpers.config_entries import PLAYBACK_TARGET_TYPES
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.providers.sendspin.player import (
    SendspinBasePlayer,
    SendspinPlayer,
    SendspinSourcePlayer,
    SendspinVisualizerPlayer,
)
from music_assistant.providers.sendspin.provider import SendspinProvider

if TYPE_CHECKING:
    from aiosendspin.server import SendspinServer
    from aiosendspin.server.client import SendspinClient
    from music_assistant_models.config_entries import ProviderConfig

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_provider import PlayerProvider


def _make_provider(player: SendspinBasePlayer | None) -> SendspinProvider:
    provider = SendspinProvider.__new__(SendspinProvider)
    provider.mass = cast(
        "MusicAssistant",
        SimpleNamespace(
            loop=asyncio.get_running_loop(),
            players=SimpleNamespace(get_protocol=lambda _client_id: player),
            create_task=Mock(side_effect=AssertionError("refresh must not spawn tasks")),
            call_later=Mock(),
        ),
    )
    provider.server_api = cast(
        "SendspinServer", SimpleNamespace(get_client=lambda _client_id: None)
    )
    provider._held_elsewhere = set()
    provider._multi_channel_speakers = {}
    provider._sent_groups = {}
    provider._held_unapproved = set()
    provider._held_paired = set()
    provider._refused_here = {}
    provider._unencrypted_clients = set()
    provider._announced_clients = set()
    provider._hass_auto_pairer = Mock()
    provider._local_auto_pairer = Mock()
    provider._bridge_receiver_pairer = Mock()
    return provider


def _mock_player(*, attached: bool = True) -> Mock:
    player = Mock(spec=SendspinBasePlayer)
    player.player = Mock() if attached else None
    return player


async def test_refresh_player_updates_in_place() -> None:
    """A refresh re-applies config and state on the registered player object."""
    player = _mock_player()
    provider = _make_provider(player)
    await provider._refresh_player("c")
    player.on_config_updated.assert_awaited_once()
    player.update_state.assert_called_once()


async def test_refresh_player_ignores_unknown_player() -> None:
    """A refresh for a client without a registered player is a no-op."""
    provider = _make_provider(None)
    await provider._refresh_player("c")


async def test_refresh_player_ignores_a_protocol_waiting_for_its_player() -> None:
    """A refresh before the protocol is attached is a no-op (the attach applies config)."""
    player = _mock_player(attached=False)
    provider = _make_provider(player)
    await provider._refresh_player("c")
    player.on_config_updated.assert_not_awaited()
    player.update_state.assert_not_called()


async def test_reconnect_recalculates_the_player_state_once_attached() -> None:
    """A reconnect that reuses the player, as right after an unpair, re-reads its setup state."""
    player = _mock_player()
    provider = _make_provider(player)
    provider.event_cb(cast("SendspinServer", None), ClientConnectedEvent("c"))
    # aiosendspin attaches the new connection's roles after the event, so nothing is read yet
    player.update_state.assert_not_called()
    await asyncio.sleep(0)
    player.update_state.assert_called_once()


class _StubPlayer:
    def __init__(
        self,
        provider: SendspinProvider,
        client_id: str,
        initial_hello: object | None = None,
    ) -> None:
        self.protocol_id = client_id
        self.api = SimpleNamespace(info_or_none=None)
        self.session_only = False
        self._attr_type: PlayerType | None = None
        self._attr_underlying_protocol_id: str | None = None

    @property
    def underlying_protocol_id(self) -> str | None:
        return self._attr_underlying_protocol_id

    def preserve_control_features_from(self, other: object) -> None:
        pass


def _class_selection_provider(monkeypatch: pytest.MonkeyPatch) -> SendspinProvider:
    provider = _bare_class_selection_provider()
    monkeypatch.setattr(provider_module, "SendspinPlayer", _StubPlayer)
    monkeypatch.setattr(provider_module, "SendspinVisualizerPlayer", _StubPlayer)
    return provider


def _bare_class_selection_provider() -> SendspinProvider:
    provider = SendspinProvider.__new__(SendspinProvider)
    provider.mass = cast(
        "MusicAssistant",
        SimpleNamespace(
            config=SimpleNamespace(
                get_protocol_record=lambda _: None, get_protocol_value=lambda *_args: None
            )
        ),
    )
    provider._bridge_identifiers = {}
    provider._bridge_player_types = {}
    provider._bridge_underlying_protocols = {}
    provider._bridge_static_delay_defaults = {}
    return provider


def _client(negotiated_role_ids: list[str]) -> SendspinClient:
    return cast(
        "SendspinClient",
        SimpleNamespace(
            negotiated_role_ids=negotiated_role_ids,
            roles_by_family=Mock(side_effect=AssertionError("must select on negotiated roles")),
        ),
    )


@pytest.mark.parametrize(
    ("negotiated_role_ids", "expected_type"),
    [
        (["player@v1", "metadata@v1"], None),
        (["metadata@v1"], PlayerType.DISPLAY),
        (["visualizer@v1"], PlayerType.VISUALIZER),
        (["artwork@v1"], PlayerType.DISPLAY),
        (["color@v1"], PlayerType.LIGHT),
        (["controller@v1"], PlayerType.CONTROLLER),
        (["controller@v1", "color@v1"], PlayerType.LIGHT),
        (["controller@v1", "artwork@v1", "color@v1"], PlayerType.DISPLAY),
        ([], None),
    ],
)
def test_create_player_selects_class_on_negotiated_roles(
    monkeypatch: pytest.MonkeyPatch,
    negotiated_role_ids: list[str],
    expected_type: PlayerType | None,
) -> None:
    """The player class/type follows negotiated roles, not the (trust-gated) active roles."""
    provider = _class_selection_provider(monkeypatch)
    player = provider._create_player("c", _client(negotiated_role_ids), None)
    assert cast("_StubPlayer", player)._attr_type == expected_type


class _StubSourcePlayer(_StubPlayer):
    pass


def test_create_player_uses_the_capture_only_class_for_source_only_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source-only client must not become a player that advertises playback."""
    provider = _class_selection_provider(monkeypatch)
    monkeypatch.setattr(provider_module, "SendspinSourcePlayer", _StubSourcePlayer)
    source_only = provider._create_player("c", _client(["source@v1"]), None)
    assert isinstance(cast("object", source_only), _StubSourcePlayer)
    # A device that also plays keeps the full player class.
    combo = provider._create_player("c", _client(["source@v1", "player@v1"]), None)
    assert not isinstance(cast("object", combo), _StubSourcePlayer)


@pytest.mark.parametrize("role_id", ["artwork@v1", "color@v1", "controller@v1"])
def test_create_player_never_makes_an_audio_player_without_the_player_role(
    monkeypatch: pytest.MonkeyPatch, role_id: str
) -> None:
    """A client without an audio sink is no playback target, so it can never lead a group."""

    def _init_player(self: PlayerProtocol, provider: PlayerProvider, protocol_id: str) -> None:
        self._provider = provider
        self._protocol_id = protocol_id
        self._player = None

    provider = _bare_class_selection_provider()
    provider.server_api = cast(
        "SendspinServer", SimpleNamespace(get_client=lambda _client_id: _client([role_id]))
    )
    provider.config = cast("ProviderConfig", SimpleNamespace(instance_id="sendspin--test"))
    provider.logger = Mock()
    monkeypatch.setattr(PlayerProtocol, "__init__", _init_player)
    monkeypatch.setattr(SendspinBasePlayer, "_refresh_client_info", Mock())
    player = provider._create_player("c", _client([role_id]), None)
    assert isinstance(player, SendspinVisualizerPlayer)
    assert player.type not in PLAYBACK_TARGET_TYPES
    assert PlayerFeature.PLAY_MEDIA not in player.supported_features
    assert player.hidden_by_default is True
    assert player.session_only is True
    assert player.expose_to_ha_by_default is False


def test_player_classes_declare_their_visibility() -> None:
    """
    Sendspin device players are shared devices, so none of them are private.

    Visualizers and lights stay hidden by default but keep offering themselves as
    group members. Source clients are listed as audio inputs, hidden by default.
    """
    assert SendspinVisualizerPlayer._attr_hidden_by_default is True
    assert SendspinVisualizerPlayer._attr_private is False
    assert SendspinSourcePlayer._attr_private is False
    assert SendspinSourcePlayer._attr_hidden_by_default is True
    assert SendspinSourcePlayer._attr_type is PlayerType.SOURCE


def test_player_classes_advertise_grouping_by_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only Sendspin clients with an output role advertise grouping capability."""

    def _init_player(self: PlayerProtocol, provider: PlayerProvider, protocol_id: str) -> None:
        self._provider = provider
        self._protocol_id = protocol_id
        self._player = None
        self._attr_can_group_with = set()

    client = SimpleNamespace(info=SimpleNamespace(player_support=None))
    provider = cast(
        "SendspinProvider",
        SimpleNamespace(
            instance_id="sendspin--test",
            logger=Mock(),
            server_api=SimpleNamespace(
                get_client=Mock(return_value=client), allow_noncompliant_clients=True
            ),
        ),
    )
    monkeypatch.setattr(PlayerProtocol, "__init__", _init_player)
    monkeypatch.setattr(SendspinBasePlayer, "_refresh_client_info", Mock())
    monkeypatch.setattr(SendspinBasePlayer, "_subscribe_client_callbacks", Mock())
    monkeypatch.setattr(SendspinPlayer, "_refresh_client_info", Mock())
    monkeypatch.setattr(SendspinPlayer, "_subscribe_client_callbacks", Mock())
    monkeypatch.setattr(SendspinVisualizerPlayer, "_subscribe_client_callbacks", Mock())
    monkeypatch.setattr(player_module, "SendspinPlaybackSession", Mock())

    audio_player = SendspinPlayer(provider, "audio")
    visualizer_player = SendspinVisualizerPlayer(provider, "visualizer")
    source_player = SendspinSourcePlayer(provider, "source")

    assert audio_player.can_group_with == {provider.instance_id}
    assert visualizer_player.can_group_with == {provider.instance_id}
    assert source_player.can_group_with == set()
