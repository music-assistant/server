"""Tests for the choices of the output channels setting of a protocol."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import ContentType, PlayerFeature
from music_assistant_models.translations import TRANSLATION_RESOLVER

from music_assistant.constants import CONF_ENTRY_OUTPUT_CHANNELS, CONF_OUTPUT_CHANNELS
from music_assistant.models.player_protocol import PlayableFormat
from tests.common import MockProtocol

from .helpers import attach_on_config

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry

    from music_assistant.mass import MusicAssistant

STEREO_ONLY = ["stereo", "left", "right", "mono"]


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


async def _entry(
    mass: MusicAssistant, formats: list[PlayableFormat], stored: str | None = None
) -> tuple[_Protocol, ConfigEntry]:
    """
    Return an attached protocol and its output channels entry.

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
    return protocol, next(x for x in entries if x.key == CONF_OUTPUT_CHANNELS)


def _choices(entry: ConfigEntry) -> list[str]:
    """Return the values an entry offers, in their order."""
    assert entry.options is not None
    return [str(option.value) for option in entry.options]


async def test_a_stereo_player_keeps_the_setting_it_had(mass_minimal: MusicAssistant) -> None:
    """A protocol that lists two channels only gets the entry without a 5.1 or 7.1 choice."""
    _, entry = await _entry(mass_minimal, _formats(2))

    assert entry == CONF_ENTRY_OUTPUT_CHANNELS
    assert _choices(entry) == STEREO_ONLY
    assert entry.advanced
    assert entry.requires_reload


@pytest.mark.parametrize(
    ("formats", "choices"),
    [
        (_formats(2, 6), ["stereo", "5.1", "left", "right", "mono"]),
        (_formats(2, 8), ["stereo", "7.1", "left", "right", "mono"]),
        (_formats(2, 6, 8), ["stereo", "5.1", "7.1", "left", "right", "mono"]),
        # four channels are no layout to choose
        (_formats(2, 4), STEREO_ONLY),
        # each layout in a codec of its own
        (
            [
                PlayableFormat(ContentType.FLAC, (48000,), (16,), channels=(2, 6)),
                PlayableFormat(ContentType.WAV, (48000,), (16,), channels=(2, 8)),
            ],
            ["stereo", "5.1", "7.1", "left", "right", "mono"],
        ),
    ],
)
async def test_a_player_is_offered_the_layouts_it_lists(
    mass_minimal: MusicAssistant, formats: list[PlayableFormat], choices: list[str]
) -> None:
    """The 5.1 and 7.1 choices follow the channel counts in the playable formats."""
    protocol, entry = await _entry(mass_minimal, formats)

    assert _choices(entry) == choices
    assert entry.default_value == "stereo"
    assert entry.requires_reload
    # a choice a player was made for is no advanced setting
    assert entry.advanced == (choices == STEREO_ONLY)
    config = await mass_minimal.config.get_protocol_config(protocol)
    assert config.get_value(CONF_OUTPUT_CHANNELS) == "stereo"


@pytest.mark.parametrize(
    ("formats", "stored", "choices", "advanced"),
    [
        (_formats(2), "5.1", ["stereo", "5.1", "left", "right", "mono"], True),
        (_formats(2), "7.1", ["stereo", "7.1", "left", "right", "mono"], True),
        (_formats(2, 6), "7.1", ["stereo", "5.1", "7.1", "left", "right", "mono"], False),
        (_formats(2, 6), "5.1", ["stereo", "5.1", "left", "right", "mono"], False),
        (_formats(2, 6), "left", ["stereo", "5.1", "left", "right", "mono"], False),
    ],
)
async def test_a_stored_layout_stays_a_choice(
    mass_minimal: MusicAssistant,
    formats: list[PlayableFormat],
    stored: str,
    choices: list[str],
    advanced: bool,
) -> None:
    """A layout the player does not list (any more) is kept and stays a choice while stored."""
    protocol, entry = await _entry(mass_minimal, formats, stored)

    assert _choices(entry) == choices
    assert entry.advanced == advanced
    config = await mass_minimal.config.get_protocol_config(protocol)
    assert config.get_value(CONF_OUTPUT_CHANNELS) == stored
    assert mass_minimal.config.get_protocol_value("community_1", CONF_OUTPUT_CHANNELS) == stored


def _texts(mass: MusicAssistant, entry: ConfigEntry) -> tuple[str, str, dict[str, str]]:
    """Return the label, the description and the option titles a client gets of an entry."""
    token = TRANSLATION_RESOLVER.set(partial(mass.translations.get_translation, locale=None))
    try:
        shown = entry.to_dict()
    finally:
        TRANSLATION_RESOLVER.reset(token)
    titles = {option["value"]: option["title"] for option in shown["options"]}
    return shown["label"], shown["description"], titles


async def test_a_stereo_player_reads_nothing_about_5_1_and_7_1(
    mass_minimal: MusicAssistant,
) -> None:
    """The setting of a protocol that lists two channels only explains its own choices."""
    await mass_minimal.translations.setup(None)  # type: ignore[arg-type]
    _, entry = await _entry(mass_minimal, _formats(2))

    assert _texts(mass_minimal, entry) == (
        "Output channel mode",
        "Which channels of the music this player plays. Left or right channel only plays one "
        "side, mono plays both sides mixed together.",
        {
            "stereo": "Stereo (both channels)",
            "left": "Left channel only",
            "right": "Right channel only",
            "mono": "Mono (both channels)",
        },
    )


@pytest.mark.parametrize(
    ("formats", "explained"),
    [
        (_formats(2, 6, 8), "Pick 5.1 or 7.1"),
        # the layouts in a codec that no playback quality level picks
        (
            [
                *_formats(2),
                PlayableFormat(ContentType.EAC3, (48000,), (16,), channels=(2, 6, 8)),
            ],
            "Pick a surround mode",
        ),
    ],
)
async def test_a_player_that_is_offered_a_layout_reads_what_it_does(
    mass_minimal: MusicAssistant, formats: list[PlayableFormat], explained: str
) -> None:
    """The setting with 5.1 and 7.1 in it explains them and names every choice."""
    await mass_minimal.translations.setup(None)  # type: ignore[arg-type]
    _, stereo_entry = await _entry(mass_minimal, _formats(2))
    label, _, titles = _texts(mass_minimal, stereo_entry)
    _, entry = await _entry(mass_minimal, formats)

    wide_label, wide_description, wide_titles = _texts(mass_minimal, entry)

    assert wide_label == label
    assert explained in wide_description
    assert wide_titles == {**titles, "5.1": "5.1 surround", "7.1": "7.1 surround"}
    assert list(wide_titles) == ["stereo", "5.1", "7.1", "left", "right", "mono"]
