"""Tests for the bass management settings of a protocol that plays 5.1 or 7.1."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import ConfigEntryType

import music_assistant
from music_assistant.constants import (
    CONF_BASS_MANAGEMENT,
    CONF_CROSSOVER_FREQUENCY,
    CONF_OUTPUT_CHANNELS,
)
from tests.controllers.config.test_stereo_sources_entry import _entries, _formats
from tests.controllers.streams.multi_channel_rig import add_demo_players, wait_for_queue

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayableFormat


@pytest.mark.parametrize("formats", [_formats(2, 6), _formats(2, 8), _formats(2, 6, 8)])
async def test_a_player_that_plays_5_1_or_7_1_gets_the_settings(
    mass_minimal: MusicAssistant, formats: list[PlayableFormat]
) -> None:
    """A protocol that lists 5.1 or 7.1 offers bass management, off, with its frequency at 80 Hz."""
    protocol, entries = await _entries(mass_minimal, formats)

    bass_management = entries[CONF_BASS_MANAGEMENT]
    assert bass_management.type == ConfigEntryType.BOOLEAN
    assert bass_management.default_value is False
    frequency = entries[CONF_CROSSOVER_FREQUENCY]
    assert frequency.options is not None
    assert [option.value for option in frequency.options] == list(range(40, 201, 10))
    assert frequency.default_value == 80
    for entry in (bass_management, frequency):
        assert entry.requires_reload
        assert not entry.advanced
    config = await mass_minimal.config.get_protocol_config(protocol)
    assert config.get_value(CONF_BASS_MANAGEMENT) is False
    assert config.get_value(CONF_CROSSOVER_FREQUENCY) == 80


@pytest.mark.parametrize("formats", [_formats(2), _formats(2, 4)])
async def test_a_stereo_player_does_not_get_the_settings(
    mass_minimal: MusicAssistant, formats: list[PlayableFormat]
) -> None:
    """A protocol without a 5.1 or 7.1 choice has no LFE channel to play the bass on."""
    _, entries = await _entries(mass_minimal, formats)

    assert CONF_OUTPUT_CHANNELS in entries
    assert not {CONF_BASS_MANAGEMENT, CONF_CROSSOVER_FREQUENCY} & set(entries)


async def test_the_settings_stay_while_a_stored_layout_does(mass_minimal: MusicAssistant) -> None:
    """A client that is away keeps its stored 5.1, and its bass management with it."""
    _, entries = await _entries(mass_minimal, _formats(2), stored="5.1")

    # out of sight as advanced settings, as long as the client lists stereo only
    assert entries[CONF_BASS_MANAGEMENT].advanced
    assert entries[CONF_CROSSOVER_FREQUENCY].advanced


@pytest.mark.parametrize(
    ("output_channels", "usable"),
    [
        ("stereo", False),
        ("5.1", True),
        ("7.1", True),
        # one value only can be named, so it is usable here too, where it does nothing
        ("left", True),
        ("right", True),
        ("mono", True),
    ],
)
async def test_bass_management_is_usable_unless_the_output_is_stereo(
    mass_minimal: MusicAssistant, output_channels: str, usable: bool
) -> None:
    """The setting can be switched unless the output channel mode is stereo."""
    _, entries = await _entries(mass_minimal, _formats(2, 6, 8))
    output_entry = replace(entries[CONF_OUTPUT_CHANNELS], value=output_channels)

    assert entries[CONF_BASS_MANAGEMENT].dependency_met([output_entry]) == usable


@pytest.mark.parametrize("bass_management", [True, False])
async def test_the_frequency_is_usable_while_bass_management_is_on(
    mass_minimal: MusicAssistant, bass_management: bool
) -> None:
    """The crossover frequency can be picked only with bass management on."""
    _, entries = await _entries(mass_minimal, _formats(2, 6, 8))
    setting = replace(entries[CONF_BASS_MANAGEMENT], value=bass_management)

    assert entries[CONF_CROSSOVER_FREQUENCY].dependency_met([setting]) == bass_management


async def test_a_protocol_that_rides_on_another_one_has_no_settings_of_its_own(
    mass_minimal: MusicAssistant,
) -> None:
    """A protocol that rides on another one plays the bass management of that one."""
    protocol, _ = await _entries(mass_minimal, _formats(2, 6))
    protocol._attr_underlying_protocol_id = "underlying"

    entries = await mass_minimal.config._get_protocol_config_entries(protocol)

    assert not {CONF_BASS_MANAGEMENT, CONF_CROSSOVER_FREQUENCY} & {entry.key for entry in entries}


async def test_the_settings_have_their_texts(mass_minimal: MusicAssistant) -> None:
    """Both settings are named and described, the frequency in the words of a single player."""
    _, entries = await _entries(mass_minimal, _formats(2, 6))
    strings = json.loads((Path(music_assistant.__file__).parent / "strings.json").read_text())

    for key, texts in (
        (CONF_BASS_MANAGEMENT, "bass_management"),
        (CONF_CROSSOVER_FREQUENCY, "bass_management_frequency"),
    ):
        assert (entries[key].translation_key or key) == texts
        assert set(strings["config_entries"][texts]) == {"label", "description"}


async def test_saved_settings_survive_a_save_of_another_setting(mass: MusicAssistant) -> None:
    """The settings of a player that lists stereo only, with a stored 5.1, stay through a save."""
    await add_demo_players(mass, 2)
    protocol = await wait_for_queue(mass, "demo_1")
    assert protocol.player is not None
    player_id = protocol.player.player_id
    assert all(playable.channels == (2,) for playable in protocol.playable_formats)
    mass.config.set_protocol_value("demo_1", CONF_OUTPUT_CHANNELS, "5.1")
    await mass.config.save_player_config(
        player_id, {CONF_BASS_MANAGEMENT: True, CONF_CROSSOVER_FREQUENCY: 120}
    )

    await mass.config.save_player_config(player_id, {"demo_player_setting": "another value"})

    values = (mass.config.get_protocol_record("demo_1") or {})["values"]
    assert values[CONF_BASS_MANAGEMENT] is True
    assert values[CONF_CROSSOVER_FREQUENCY] == 120
    config = await mass.config.get_player_config(player_id)
    assert config.get_value(CONF_BASS_MANAGEMENT) is True
    assert config.get_value(CONF_CROSSOVER_FREQUENCY) == 120
