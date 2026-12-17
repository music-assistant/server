"""Tests for the announcement entries in the config of a player."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING
from unittest.mock import PropertyMock, patch

import pytest
from music_assistant_models.enums import PlayerFeature

from music_assistant.constants import CONF_ANNOUNCE_VOLUME, CONF_ANNOUNCE_VOLUME_STRATEGY
from music_assistant.models.player_protocol import AnnouncementFeature

# the real server with fake providers, so the players controller resolves the announce route
from tests.scenarios.conftest import scenario  # noqa: F401
from tests.scenarios.harness import DEFAULT_FEATURES, FakeProtocol

if TYPE_CHECKING:
    from tests.scenarios.harness import Scenario


@pytest.mark.parametrize(
    ("announcement_features", "expected_strategy", "volume_enabled"),
    [
        (set(), "none", False),
        ({AnnouncementFeature.SUPPORTS_VOLUME}, "percentual", True),
    ],
)
async def test_unset_strategy_shows_the_strategy_the_player_announces_with(
    scenario: Scenario,  # noqa: F811
    announcement_features: set[AnnouncementFeature],
    expected_strategy: str,
    volume_enabled: bool,
) -> None:
    """A player whose route ignores the level shows none, and no announcement volume to set."""
    player_id = await _add_announcing_player(scenario)

    with _announcement_features(announcement_features):
        config = await scenario.mass.config.get_player_config(player_id)

    entries = list(config.values.values())
    assert config.values[CONF_ANNOUNCE_VOLUME_STRATEGY].default_value == expected_strategy
    assert config.values[CONF_ANNOUNCE_VOLUME].dependency_met(entries) is volume_enabled


async def test_picking_percentual_on_a_player_that_defaults_to_none_is_stored(
    scenario: Scenario,  # noqa: F811
) -> None:
    """Percentual is an explicit choice on a player whose route ignores the level."""
    player_id = await _add_announcing_player(scenario)

    with _announcement_features(set()):
        await scenario.configure_player(player_id, **{CONF_ANNOUNCE_VOLUME_STRATEGY: "percentual"})

    stored = scenario.mass.config.get_player_value(player_id, CONF_ANNOUNCE_VOLUME_STRATEGY)
    assert stored == "percentual"


async def _add_announcing_player(scenario: Scenario) -> str:  # noqa: F811
    """
    Register a player that announces through its own protocol and return its id.

    :param scenario: The real server with fake providers.
    """
    provider = await scenario.add_provider("sonos")
    speaker = provider.protocol(
        "speaker_1",
        "Speaker",
        supported_features={*DEFAULT_FEATURES, PlayerFeature.PLAY_ANNOUNCEMENT},
    )
    await scenario.register(speaker)
    return scenario.single_player(speaker).player_id


@contextmanager
def _announcement_features(features: set[AnnouncementFeature]) -> Iterator[None]:
    """
    Let every fake protocol report the given announcement behaviour.

    :param features: The announcement features the protocols report.
    """
    with patch.object(
        FakeProtocol, "announcement_features", new_callable=PropertyMock, return_value=features
    ):
        yield
