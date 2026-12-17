"""Tests for resolving the protocol that renders a player's audio output."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import ProtocolRole

from music_assistant.models.player import Player
from tests.common import MockProtocol, MockProvider, attach_mock, mock_player_mass


@pytest.fixture
def mock_mass() -> MagicMock:
    """Create a mock MusicAssistant instance."""
    mass = mock_player_mass()
    mass.config.get_player_value = MagicMock(return_value=None)
    return mass


def _make_player(mock_mass: MagicMock) -> tuple[Player, MockProtocol, MockProtocol]:
    """Create a player with its native protocol ("parent") and an audio protocol ("child")."""
    provider = MockProvider("test", mass=mock_mass)
    player, native = attach_mock(provider, "parent", "Parent")
    _, audio = attach_mock(provider, "child", "Child", role=ProtocolRole.AUDIO, player=player)
    return player, native, audio


class TestResolveOutputPlayer:
    """Tests for Player.resolve_output_protocol."""

    def test_returns_active_protocol_player(self, mock_mass: MagicMock) -> None:
        """An active (non-native) output protocol resolves to that protocol."""
        player, _, audio = _make_player(mock_mass)
        player.set_active_output_protocol("child")
        assert player.resolve_output_protocol() is audio

    def test_returns_self_for_native_output(self, mock_mass: MagicMock) -> None:
        """Native output resolves to the player itself."""
        player, native, _audio = _make_player(mock_mass)
        player.set_active_output_protocol("native")
        assert player.resolve_output_protocol() is native

    def test_returns_self_without_active_protocol(self, mock_mass: MagicMock) -> None:
        """No active output protocol resolves to the player itself."""
        player, native, _audio = _make_player(mock_mass)
        assert player.resolve_output_protocol() is native

    def test_returns_self_when_protocol_player_missing(self, mock_mass: MagicMock) -> None:
        """A dangling active protocol id falls back to the player itself."""
        player, native, _audio = _make_player(mock_mass)
        player.set_active_output_protocol("ghost")
        assert player.resolve_output_protocol() is native
