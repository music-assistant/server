"""Tests for the setting that picks the formats of local files a player gets untouched."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import ConfigEntryType, ContentType, PlayerFeature

from music_assistant.constants import CONF_OUTPUT_CHANNELS, CONF_PLAY_ORIGINAL_FORMATS
from music_assistant.models.player_protocol import PlayableFormat
from tests.common import MockProtocol

from .helpers import attach_on_config

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry

    from music_assistant.mass import MusicAssistant

FLAC = PlayableFormat(ContentType.FLAC, (48000,), (16, 24))


class _Protocol(MockProtocol):
    """A protocol with a table of playable formats of its own."""

    formats: tuple[PlayableFormat, ...] = (FLAC,)

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the table."""
        return list(self.formats)


def _dolby_digital(*channels: int, plays_original: bool) -> PlayableFormat:
    """Return the entry of a player for Dolby Digital Plus."""
    return PlayableFormat(
        ContentType.EAC3, (48000,), (16,), channels=channels, plays_original=plays_original
    )


async def _entries(
    mass: MusicAssistant, *formats: PlayableFormat
) -> tuple[_Protocol, dict[str, ConfigEntry]]:
    """
    Return an attached protocol and its config entries by key.

    :param mass: A server with a real config controller.
    :param formats: What the protocol plays besides FLAC.
    """
    _, protocol = attach_on_config(
        mass,
        "community",
        "community_1",
        features={PlayerFeature.PLAY_MEDIA},
        protocol_class=_Protocol,
    )
    assert isinstance(protocol, _Protocol)
    protocol.formats = (FLAC, *formats)
    protocol.set_config(await mass.config.get_protocol_config(protocol))
    entries = await mass.config._get_protocol_config_entries(protocol)
    return protocol, {entry.key: entry for entry in entries}


async def test_a_player_that_decodes_atmos_offers_it(mass_minimal: MusicAssistant) -> None:
    """The setting lists Dolby Atmos, has nothing picked, and shows with the 5.1 output only."""
    protocol, entries = await _entries(mass_minimal, _dolby_digital(2, 6, plays_original=True))

    entry = entries[CONF_PLAY_ORIGINAL_FORMATS]
    assert entry.type == ConfigEntryType.STRING
    assert entry.multi_value
    # the value is stored: it can not change
    assert [option.value for option in entry.options or []] == ["dolby_atmos"]
    assert entry.default_value == []
    assert (entry.depends_on, entry.depends_on_value) == (CONF_OUTPUT_CHANNELS, "5.1")
    assert not entry.requires_reload
    config = await mass_minimal.config.get_protocol_config(protocol)
    assert config.get_value(CONF_PLAY_ORIGINAL_FORMATS) == []


@pytest.mark.parametrize(
    "formats",
    [
        (),
        (_dolby_digital(2, 6, plays_original=False),),
        (_dolby_digital(2, plays_original=True),),
    ],
    ids=["no-dolby-digital", "not-declared", "stereo"],
)
async def test_another_player_does_not_get_the_setting(
    mass_minimal: MusicAssistant, formats: tuple[PlayableFormat, ...]
) -> None:
    """A player that decodes no such format in its channels has nothing to pick."""
    _, entries = await _entries(mass_minimal, *formats)

    assert CONF_PLAY_ORIGINAL_FORMATS not in entries


async def test_a_picked_format_is_saved(mass_minimal: MusicAssistant) -> None:
    """The stored choice comes back as the list of formats that was picked."""
    protocol, _ = await _entries(mass_minimal, _dolby_digital(2, 6, plays_original=True))
    mass_minimal.config.set_protocol_value(
        "community_1", CONF_PLAY_ORIGINAL_FORMATS, ["dolby_atmos"]
    )

    config = await mass_minimal.config.get_protocol_config(protocol)

    assert config.get_value(CONF_PLAY_ORIGINAL_FORMATS) == ["dolby_atmos"]
