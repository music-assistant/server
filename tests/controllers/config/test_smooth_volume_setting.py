"""Tests for the smooth volume transitions setting of a player."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import PlayerFeature, PlayerType, ProtocolRole

from music_assistant.constants import CONF_MAX_VOLUME, CONF_PLAYERS, CONF_SMOOTH_VOLUME

from .helpers import attach_on_config

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

PLAYER_ID = "pl0123456789ab"
GLIDES = {PlayerFeature.VOLUME_SET, PlayerFeature.SMOOTH_VOLUME}


@pytest.mark.parametrize(
    ("own_features", "audio_features", "offered"),
    [
        pytest.param(GLIDES, None, True, id="its own protocol glides"),
        pytest.param({PlayerFeature.VOLUME_SET}, GLIDES, True, id="an audio protocol glides"),
        pytest.param({PlayerFeature.VOLUME_SET}, None, False, id="no protocol glides"),
        pytest.param(
            {PlayerFeature.SMOOTH_VOLUME}, None, False, id="a protocol without a volume control"
        ),
    ],
)
async def test_the_setting_is_offered_where_a_protocol_glides(
    mass_minimal: MusicAssistant,
    own_features: set[PlayerFeature],
    audio_features: set[PlayerFeature] | None,
    offered: bool,
) -> None:
    """The setting follows the maximum volume, for a player with a protocol that glides."""
    player, _ = attach_on_config(
        mass_minimal, "native", "native_1", player_id=PLAYER_ID, features=own_features
    )
    if audio_features is not None:
        attach_on_config(
            mass_minimal,
            "sendspin",
            "sendspin_1",
            role=ProtocolRole.AUDIO,
            player=player,
            features=audio_features | {PlayerFeature.PLAY_MEDIA},
        )

    keys = [entry.key for entry in await mass_minimal.config.get_player_config_entries(PLAYER_ID)]

    assert (CONF_SMOOTH_VOLUME in keys) is offered
    if offered:
        assert keys.index(CONF_SMOOTH_VOLUME) == keys.index(CONF_MAX_VOLUME) + 1


async def test_the_setting_is_stored_with_the_player(mass_minimal: MusicAssistant) -> None:
    """The setting is a value of the player itself, not of its protocol."""
    config = mass_minimal.config
    config.create_player_record(
        PLAYER_ID, provider="native", player_type=PlayerType.PLAYER, default_name="Player"
    )
    config.create_protocol_record(
        "native_1",
        provider="native",
        player_id=PLAYER_ID,
        role=ProtocolRole.NATIVE,
        default_name="Player",
    )
    attach_on_config(mass_minimal, "native", "native_1", player_id=PLAYER_ID, features=GLIDES)

    await config.save_player_config(PLAYER_ID, {CONF_SMOOTH_VOLUME: True})

    assert config.get(f"{CONF_PLAYERS}/{PLAYER_ID}/values/{CONF_SMOOTH_VOLUME}") is True
    assert config.get_player_value(PLAYER_ID, CONF_SMOOTH_VOLUME) is True
