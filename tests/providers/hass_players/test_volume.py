"""Tests for volume reported by Home Assistant media players."""

from __future__ import annotations

import pytest

from music_assistant.providers.hass_players.player import HomeAssistantPlayer


@pytest.mark.parametrize(
    ("reported", "expected"), [(0.0, 0), (0.03999999910593033, 4), (0.29, 29), (1.0, 100)]
)
def test_volume_level_is_rounded_to_percent(
    player: HomeAssistantPlayer, reported: float, expected: int
) -> None:
    """A level reported just below a whole percentage retains that percentage."""
    player.update_from_compressed_state({"a": {"volume_level": reported}})

    assert player.volume_level == expected
