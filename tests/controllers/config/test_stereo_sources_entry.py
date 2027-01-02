"""Tests for the stereo sources setting of a protocol that plays 5.1 or 7.1."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import ContentType, PlayerFeature

import music_assistant
from music_assistant.constants import (
    CONF_BASS_MANAGEMENT,
    CONF_OUTPUT_CHANNELS,
    CONF_STEREO_SOURCES,
)
from music_assistant.models.player_protocol import PlayableFormat
from tests.common import MockProtocol
from tests.controllers.streams.multi_channel_rig import add_demo_players, wait_for_queue

from .helpers import attach_on_config

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry

    from music_assistant.mass import MusicAssistant


def _formats(*channels: int) -> list[PlayableFormat]:
    """Return a table that lists FLAC in these channel counts and MP3 in stereo."""
    return [
        PlayableFormat(ContentType.FLAC, (48000,), (16, 24), channels=channels),
        PlayableFormat(ContentType.MP3, (48000,), (16,)),
    ]


class _Protocol(MockProtocol):
    """A protocol with a table of playable formats of its own."""

    formats: list[PlayableFormat] = _formats(2)

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the table."""
        return self.formats


async def _entries(
    mass: MusicAssistant, formats: list[PlayableFormat], stored: str | None = None
) -> tuple[_Protocol, dict[str, ConfigEntry]]:
    """
    Return an attached protocol and its config entries by key.

    :param mass: A server with a real config controller.
    :param formats: The playable formats the protocol lists.
    :param stored: The output channels stored for the protocol, None when the user picked none.
    """
    _, protocol = attach_on_config(
        mass,
        "community",
        "community_1",
        features={PlayerFeature.PLAY_MEDIA},
        protocol_class=_Protocol,
    )
    assert isinstance(protocol, _Protocol)
    protocol.formats = formats
    protocol.set_config(await mass.config.get_protocol_config(protocol))
    if stored is not None:
        mass.config.set_protocol_value("community_1", CONF_OUTPUT_CHANNELS, stored)
    entries = await mass.config._get_protocol_config_entries(protocol)
    return protocol, {entry.key: entry for entry in entries}


@pytest.mark.parametrize("formats", [_formats(2, 6), _formats(2, 8), _formats(2, 6, 8)])
async def test_a_player_that_plays_surround_gets_the_setting(
    mass_minimal: MusicAssistant, formats: list[PlayableFormat]
) -> None:
    """A protocol that lists 5.1 or 7.1 offers the three choices, front speakers by default."""
    protocol, entries = await _entries(mass_minimal, formats)

    entry = entries[CONF_STEREO_SOURCES]
    assert entry.options is not None
    assert [option.value for option in entry.options] == [
        "front_speakers",
        "all_speakers",
        "upmix",
    ]
    assert entry.default_value == "front_speakers"
    assert entry.requires_reload
    assert not entry.advanced
    config = await mass_minimal.config.get_protocol_config(protocol)
    assert config.get_value(CONF_STEREO_SOURCES) == "front_speakers"


@pytest.mark.parametrize("formats", [_formats(2), _formats(2, 4)])
async def test_a_stereo_player_does_not_get_the_setting(
    mass_minimal: MusicAssistant, formats: list[PlayableFormat]
) -> None:
    """A protocol without a 5.1 or 7.1 choice has nothing to place stereo sources in."""
    _, entries = await _entries(mass_minimal, formats)

    assert CONF_OUTPUT_CHANNELS in entries
    assert CONF_STEREO_SOURCES not in entries


async def test_a_player_that_plays_surround_for_surround_sources_only_has_no_setting(
    mass_minimal: MusicAssistant,
) -> None:
    """A layout that is listed in a codec music does not go out in never holds a stereo source."""
    formats = [*_formats(2), PlayableFormat(ContentType.EAC3, (48000,), (16,), channels=(2, 6))]

    _, entries = await _entries(mass_minimal, formats)

    options = entries[CONF_OUTPUT_CHANNELS].options
    assert options is not None
    assert "5.1" in [option.value for option in options]
    assert CONF_STEREO_SOURCES not in entries
    assert CONF_BASS_MANAGEMENT in entries


@pytest.mark.parametrize(
    ("flac_channels", "eac3_channels", "stored", "texts", "offered"),
    [
        ((2,), (2, 6), None, "output_channels_multi_channel_items_only", False),
        ((2, 6), (2,), None, "output_channels_multi_channel", True),
        ((2,), (2,), None, None, False),
        # a client that is away lists stereo only
        ((2,), (2,), "5.1", "output_channels_multi_channel", True),
    ],
)
async def test_the_output_channels_name_the_setting_only_where_it_is_offered(
    mass_minimal: MusicAssistant,
    flac_channels: tuple[int, ...],
    eac3_channels: tuple[int, ...],
    stored: str | None,
    texts: str | None,
    offered: bool,
) -> None:
    """The help text of the output channel mode refers to this setting exactly when it is there."""
    # a playback quality level picks FLAC, none picks E-AC-3
    formats = [
        *_formats(*flac_channels),
        PlayableFormat(ContentType.EAC3, (48000,), (16,), channels=eac3_channels),
    ]

    _, entries = await _entries(mass_minimal, formats, stored)

    assert entries[CONF_OUTPUT_CHANNELS].translation_key == texts
    assert (CONF_STEREO_SOURCES in entries) == offered
    strings = json.loads((Path(music_assistant.__file__).parent / "strings.json").read_text())
    named = strings["config_entries"]
    description = named[texts or CONF_OUTPUT_CHANNELS]["description"]
    assert (named[CONF_STEREO_SOURCES]["label"] in description) == offered


async def test_the_setting_stays_while_a_stored_layout_does(
    mass_minimal: MusicAssistant,
) -> None:
    """A client that is away keeps its stored 5.1, and its stereo sources setting with it."""
    _, entries = await _entries(mass_minimal, _formats(2), stored="5.1")

    # both stay out of sight as advanced settings, as long as the client lists stereo only
    assert entries[CONF_OUTPUT_CHANNELS].advanced
    assert entries[CONF_STEREO_SOURCES].advanced


async def test_a_saved_choice_survives_a_save_of_another_setting(mass: MusicAssistant) -> None:
    """The choice of a player that lists stereo only, with a stored 5.1, stays through a save."""
    await add_demo_players(mass, 2)
    protocol = await wait_for_queue(mass, "demo_1")
    assert protocol.player is not None
    player_id = protocol.player.player_id
    assert all(playable.channels == (2,) for playable in protocol.playable_formats)
    mass.config.set_protocol_value("demo_1", CONF_OUTPUT_CHANNELS, "5.1")
    await mass.config.save_player_config(player_id, {CONF_STEREO_SOURCES: "upmix"})

    await mass.config.save_player_config(player_id, {"demo_player_setting": "another value"})

    assert (mass.config.get_protocol_record("demo_1") or {})["values"][CONF_STEREO_SOURCES] == (
        "upmix"
    )
    config = await mass.config.get_player_config(player_id)
    assert config.get_value(CONF_STEREO_SOURCES) == "upmix"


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
async def test_the_setting_is_usable_unless_the_output_is_stereo(
    mass_minimal: MusicAssistant, output_channels: str, usable: bool
) -> None:
    """The choice can be made unless the output channel mode is stereo."""
    _, entries = await _entries(mass_minimal, _formats(2, 6, 8))
    output_entry = replace(entries[CONF_OUTPUT_CHANNELS], value=output_channels)

    assert entries[CONF_STEREO_SOURCES].dependency_met([output_entry]) == usable


async def test_a_protocol_that_rides_on_another_one_has_no_setting_of_its_own(
    mass_minimal: MusicAssistant,
) -> None:
    """A protocol that rides on another one plays the settings of that one, as for output channels."""
    protocol, _ = await _entries(mass_minimal, _formats(2, 6))
    protocol._attr_underlying_protocol_id = "underlying"

    entries = await mass_minimal.config._get_protocol_config_entries(protocol)

    assert not {CONF_OUTPUT_CHANNELS, CONF_STEREO_SOURCES} & {entry.key for entry in entries}


def test_every_choice_has_its_text() -> None:
    """Each value of the setting is named in the strings."""
    strings = json.loads((Path(music_assistant.__file__).parent / "strings.json").read_text())
    named = strings["config_entries"][CONF_STEREO_SOURCES]["options"]

    assert list(named) == ["front_speakers", "all_speakers", "upmix"]
