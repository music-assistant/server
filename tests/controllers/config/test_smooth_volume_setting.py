"""Tests for the smooth volume transitions setting of a player."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.constants import PLAYER_CONTROL_NATIVE, PLAYER_CONTROL_NONE
from music_assistant_models.enums import PlayerFeature, PlayerType, ProtocolRole
from music_assistant_models.translations import TRANSLATION_RESOLVER

from music_assistant.constants import (
    CONF_MAX_VOLUME,
    CONF_PLAYERS,
    CONF_SMOOTH_VOLUME,
    CONF_VOLUME_CONTROL,
    PLAYER_CONTROL_PROTOCOL,
)

from .helpers import attach_on_config

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry

    from music_assistant.mass import MusicAssistant

PLAYER_ID = "pl0123456789ab"
GLIDES = {PlayerFeature.VOLUME_SET, PlayerFeature.SMOOTH_VOLUME}


@pytest.mark.parametrize(
    ("own_features", "audio_features", "usable_with"),
    [
        pytest.param(
            GLIDES,
            None,
            {PLAYER_CONTROL_NATIVE, PLAYER_CONTROL_PROTOCOL},
            id="its own protocol glides",
        ),
        pytest.param(
            GLIDES,
            GLIDES,
            {PLAYER_CONTROL_NATIVE, PLAYER_CONTROL_PROTOCOL},
            id="each of its protocols glides",
        ),
        pytest.param(
            {PlayerFeature.VOLUME_SET},
            GLIDES,
            {PLAYER_CONTROL_PROTOCOL},
            id="only an audio protocol glides",
        ),
        pytest.param({PlayerFeature.VOLUME_SET}, None, None, id="no protocol glides"),
        pytest.param(
            {PlayerFeature.SMOOTH_VOLUME}, None, None, id="a protocol without a volume control"
        ),
    ],
)
async def test_the_setting_is_offered_where_a_protocol_glides(
    mass_minimal: MusicAssistant,
    own_features: set[PlayerFeature],
    audio_features: set[PlayerFeature] | None,
    usable_with: set[str] | None,
) -> None:
    """
    The setting follows the maximum volume, and works with a volume control that glides.

    :param own_features: The features of the own protocol of the player.
    :param audio_features: The features of its audio protocol, None without one.
    :param usable_with: The volume controls it can be used with, None when it is not offered.
    """
    entries = await _entries(mass_minimal, own_features, audio_features)

    assert (CONF_SMOOTH_VOLUME in entries) is (usable_with is not None)
    if usable_with is None:
        return
    keys = list(entries)
    assert keys.index(CONF_SMOOTH_VOLUME) == keys.index(CONF_MAX_VOLUME) + 1
    setting = entries[CONF_SMOOTH_VOLUME]
    assert setting.depends_on == CONF_VOLUME_CONTROL
    controls = (PLAYER_CONTROL_NATIVE, PLAYER_CONTROL_PROTOCOL, PLAYER_CONTROL_NONE)
    assert {control for control in controls if _is_usable(setting, control)} == usable_with


async def test_the_setting_names_the_volume_control_it_needs(mass_minimal: MusicAssistant) -> None:
    """The user of a player whose own volume control does not glide reads what to pick."""
    await mass_minimal.translations.setup(None)  # type: ignore[arg-type]
    own = await _entries(mass_minimal, GLIDES, None, player_id="pl1111111111aa")
    other = await _entries(
        mass_minimal, {PlayerFeature.VOLUME_SET}, GLIDES, player_id="pl2222222222bb"
    )

    label, description = _texts(mass_minimal, own[CONF_SMOOTH_VOLUME])
    other_label, other_description = _texts(mass_minimal, other[CONF_SMOOTH_VOLUME])

    assert other_label == label
    assert other_description.startswith(description)
    assert '"Follow protocol"' in other_description.removeprefix(description)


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


async def _entries(
    mass: MusicAssistant,
    own_features: set[PlayerFeature],
    audio_features: set[PlayerFeature] | None,
    player_id: str = PLAYER_ID,
) -> dict[str, ConfigEntry]:
    """
    Return the settings of a new player by their key, in the order the app shows them.

    :param mass: A server with a real config controller.
    :param own_features: The features of the own protocol of the player.
    :param audio_features: The features of its audio protocol, None without one.
    :param player_id: The id of the player.
    """
    player, _ = attach_on_config(
        mass, "native", f"native_{player_id}", player_id=player_id, features=own_features
    )
    if audio_features is not None:
        attach_on_config(
            mass,
            "sendspin",
            f"sendspin_{player_id}",
            role=ProtocolRole.AUDIO,
            player=player,
            features=audio_features | {PlayerFeature.PLAY_MEDIA},
        )
    return {entry.key: entry for entry in await mass.config.get_player_config_entries(player_id)}


def _is_usable(entry: ConfigEntry, volume_control: str) -> bool:
    """Return whether the app lets the user change a setting with the given volume control."""
    if entry.depends_on_value is not None:
        return volume_control == entry.depends_on_value
    return volume_control != entry.depends_on_value_not


def _texts(mass: MusicAssistant, entry: ConfigEntry) -> tuple[str, str]:
    """Return the label and the description a client gets of an entry."""
    token = TRANSLATION_RESOLVER.set(partial(mass.translations.get_translation, locale=None))
    try:
        shown = entry.to_dict()
    finally:
        TRANSLATION_RESOLVER.reset(token)
    return shown["label"], shown["description"]
