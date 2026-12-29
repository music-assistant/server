"""Tests for what a player provider and its protocols declare about how they play."""

from __future__ import annotations

import inspect
from typing import cast
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import PlayerFeature, ProtocolRole

from music_assistant.models.player import Player
from music_assistant.models.player_protocol import PlayerProtocol
from music_assistant.models.player_provider import DEFAULT_PROTOCOL_PRIORITY, PlayerProvider
from music_assistant.providers.airplay.player import AirPlayPlayer
from music_assistant.providers.airplay.provider import AirPlayProvider
from music_assistant.providers.chromecast.provider import ChromecastProvider
from music_assistant.providers.dlna.provider import DLNAPlayerProvider
from music_assistant.providers.sendspin.player import SendspinBasePlayer
from music_assistant.providers.sendspin.provider import SendspinProvider
from music_assistant.providers.snapcast.player import SnapCastPlayer
from music_assistant.providers.squeezelite.provider import SqueezelitePlayerProvider
from tests.common import MockProtocol, MockProvider, attach_mock, mock_player_mass


@pytest.fixture
def mock_mass() -> MagicMock:
    """Create a mock MusicAssistant instance that looks providers up by instance id."""
    mass = mock_player_mass()
    mass.providers_by_id = {}
    mass.get_provider = MagicMock(
        side_effect=lambda instance_id, *_, **__: mass.providers_by_id.get(instance_id)
    )
    return mass


def _provider(mass: MagicMock, domain: str, protocol_priority: int | None) -> MockProvider:
    """Return a provider of the given domain that declares the given protocol priority."""
    provider = MockProvider(
        domain, instance_id=domain, mass=mass, protocol_priority=protocol_priority
    )
    mass.providers_by_id[domain] = provider
    return provider


def _link(player: Player, provider: MockProvider, protocol_id: str) -> MockProtocol:
    """Attach an available audio protocol of a provider to a player."""
    _, protocol = attach_mock(provider, protocol_id, role=ProtocolRole.AUDIO, player=player)
    protocol._attr_supported_features = {PlayerFeature.PLAY_MEDIA}
    player._cache.clear()
    return protocol


def _uses_http_streaming(protocol_class: type[PlayerProtocol]) -> bool:
    """Return what a protocol class declares for uses_http_streaming, without an instance."""
    return bool(inspect.getattr_static(protocol_class, "uses_http_streaming").fget(None))


# ---------------------------------------------------------------- uses_http_streaming


def test_a_protocol_streams_over_http_by_default() -> None:
    """A protocol that declares nothing gets its audio as an HTTP stream."""
    assert _uses_http_streaming(PlayerProtocol) is True


@pytest.mark.parametrize("protocol_class", [AirPlayPlayer, SendspinBasePlayer, SnapCastPlayer])
def test_the_built_in_protocols_that_push_their_audio(protocol_class: type[PlayerProtocol]) -> None:
    """AirPlay, Sendspin and Snapcast are fed their audio over a protocol of their own."""
    assert _uses_http_streaming(protocol_class) is False


# ---------------------------------------------------------- follows_source_play_times


@pytest.mark.parametrize(
    ("protocol_class", "follows"),
    [
        (PlayerProtocol, False),
        (SnapCastPlayer, False),
        (AirPlayPlayer, True),
        (SendspinBasePlayer, True),
    ],
)
def test_the_built_in_protocols_that_follow_the_play_times_of_a_source(
    protocol_class: type[PlayerProtocol], follows: bool
) -> None:
    """A protocol plays a live source as it arrives, unless it declares otherwise."""
    prop = inspect.getattr_static(protocol_class, "follows_source_play_times")
    assert prop.fget(None) is follows


# --------------------------------------------------------- keeps_live_source_reserve


@pytest.mark.parametrize(
    ("protocol_class", "keeps"),
    [
        (PlayerProtocol, False),
        (SnapCastPlayer, False),
        (SendspinBasePlayer, False),
        (AirPlayPlayer, True),
    ],
)
def test_the_built_in_protocols_that_keep_the_reserve_of_a_live_source(
    protocol_class: type[PlayerProtocol], keeps: bool
) -> None:
    """A protocol leaves the reserve of a live source to the server, unless it declares otherwise."""
    prop = inspect.getattr_static(protocol_class, "keeps_live_source_reserve")
    assert prop.fget(None) is keeps


# ---------------------------------------------------------------- protocol_priority


def test_a_player_provider_declares_no_protocol_priority_by_default() -> None:
    """A player provider is no output protocol of other players unless it declares a rank."""
    assert PlayerProvider.protocol_priority is None
    assert DEFAULT_PROTOCOL_PRIORITY == 100


def test_the_protocol_priorities_of_the_built_in_providers() -> None:
    """The built-in protocol providers keep their rank: AirPlay first, DLNA last."""
    assert AirPlayProvider.protocol_priority == 10
    assert SqueezelitePlayerProvider.protocol_priority == 20
    assert ChromecastProvider.protocol_priority == 30
    assert SendspinProvider.protocol_priority == 40
    assert DLNAPlayerProvider.protocol_priority == 50


def test_a_community_protocol_ranks_by_the_priority_it_declares(mock_mass: MagicMock) -> None:
    """An attached protocol of a community provider takes the place its provider declares."""
    player, _ = attach_mock(_provider(mock_mass, "sonos", None), "parent", "Parent")
    cast("MockProtocol", player.own_protocol)._attr_supported_features = {PlayerFeature.PLAY_MEDIA}
    _link(player, _provider(mock_mass, "airplay", 10), "ap_1")
    _link(player, _provider(mock_mass, "community", 5), "cm_1")
    _link(player, _provider(mock_mass, "undeclared", None), "un_1")

    outputs = [(o.output_protocol_id, o.priority) for o in player._output_protocols]

    assert outputs == [
        ("native", 0),
        ("cm_1", 5),
        ("ap_1", 10),
        ("un_1", DEFAULT_PROTOCOL_PRIORITY),
    ]
    assert player.playback_domains == {"sonos", "community", "airplay", "undeclared"}


def test_a_detached_community_protocol_keeps_its_rank(mock_mass: MagicMock) -> None:
    """A protocol that is not attached ranks by the priority its loaded provider declares."""
    player, _ = attach_mock(_provider(mock_mass, "sonos", None), "parent", "Parent")
    cast("MockProtocol", player.own_protocol)._attr_supported_features = {PlayerFeature.PLAY_MEDIA}
    _link(player, _provider(mock_mass, "airplay", 10), "ap_1")
    _link(player, _provider(mock_mass, "community", 5), "cm_1")
    _link(player, _provider(mock_mass, "unloaded", 1), "ul_1")
    del mock_mass.providers_by_id["unloaded"]
    records = {
        "cm_1": {"provider": "community", "role": ProtocolRole.AUDIO.value},
        "ul_1": {"provider": "unloaded", "role": ProtocolRole.AUDIO.value},
    }
    for protocol_id in records:
        player.remove_protocol(protocol_id)
    mock_mass.config.get_protocol_record = MagicMock(side_effect=records.get)
    player._cache.clear()

    outputs = {o.output_protocol_id: (o.priority, o.available) for o in player._output_protocols}

    assert outputs == {
        "native": (0, True),
        "cm_1": (5, False),
        "ap_1": (10, True),
        # the rank of a provider that is not loaded is not known
        "ul_1": (DEFAULT_PROTOCOL_PRIORITY, False),
    }
    assert player.playback_domains == {"sonos", "airplay"}


@pytest.mark.parametrize(("protocol_priority", "listed"), [(15, True), (None, False)])
def test_an_own_protocol_that_groups_is_an_output_when_its_provider_ranks(
    mock_mass: MagicMock, protocol_priority: int | None, listed: bool
) -> None:
    """An own protocol that only groups is an output of the player when its provider ranks."""
    player, protocol = attach_mock(_provider(mock_mass, "community", protocol_priority), "parent")
    protocol._attr_supported_features = {PlayerFeature.SET_MEMBERS}
    player._cache.clear()

    outputs = [(o.output_protocol_id, o.priority, o.is_native) for o in player._output_protocols]

    assert outputs == ([("parent", 15, True)] if listed else [])
