"""Tests for the playback quality entry the config controller gives a protocol."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, ContentType, PlayerFeature

from music_assistant.constants import (
    CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
    CONF_OUTPUT_CHANNELS,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYBACK_QUALITY,
    CONF_RADIO_PLAYBACK_QUALITY,
    PlaybackQuality,
)
from music_assistant.models.player_protocol import PlayableFormat
from music_assistant.providers.sonos.player import SonosPlayer
from tests.common import MockProtocol

from .helpers import attach_on_config

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

# PLAY_MEDIA is required for the audio/protocol config entries to be emitted.
FEATURES = {PlayerFeature.VOLUME_SET, PlayerFeature.PLAY_MEDIA}


class _LossyOnlyProtocol(MockProtocol):
    """A protocol that plays the uncompressed and the compressed level only."""

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codecs it plays."""
        return [
            PlayableFormat(ContentType.WAV, (44100,), (16,)),
            PlayableFormat(ContentType.AAC, (44100,), (16,)),
        ]

    @property
    def default_playback_quality(self) -> PlaybackQuality:
        """Return its default level."""
        return PlaybackQuality.COMPRESSED


class _NoLevelsProtocol(MockProtocol):
    """A protocol that picks its format with its own settings."""

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return no formats."""
        return []


class _UncompressedLiveProtocol(MockProtocol):
    """A protocol that plays a live source uncompressed unless the user picks otherwise."""

    @property
    def default_live_source_quality(self) -> PlaybackQuality:
        """Return the uncompressed level."""
        return PlaybackQuality.LOSSLESS_UNCOMPRESSED


class _CompressedLiveProtocol(MockProtocol):
    """A protocol that plays a live source compressed only."""

    @property
    def live_source_codecs(self) -> dict[PlaybackQuality, ContentType]:
        """Return the compressed level only."""
        return {PlaybackQuality.COMPRESSED: ContentType.MP3}

    @property
    def default_live_source_quality(self) -> PlaybackQuality:
        """Return the compressed level."""
        return PlaybackQuality.COMPRESSED


class _OneLevelProtocol(MockProtocol):
    """A protocol that plays one compressed level only."""

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codec of its one level."""
        return [
            PlayableFormat(ContentType.MP3, (44100,), (16,)),
        ]


class _UncompressedOnlyProtocol(MockProtocol):
    """A protocol that plays uncompressed audio only."""

    @property
    def playable_formats(self) -> list[PlayableFormat]:
        """Return the codec of its one level."""
        return [
            PlayableFormat(ContentType.WAV, (44100,), (16,)),
        ]


class _OwnEntryProtocol(MockProtocol):
    """A protocol with a setting of its own."""

    async def get_config_entries(self) -> list[ConfigEntry]:
        """Return its own setting."""
        return [ConfigEntry(key="own_entry", type=ConfigEntryType.BOOLEAN, label="Own entry")]


class _PushedProtocol(MockProtocol):
    """A protocol that is fed its audio over a protocol of its own, not over HTTP."""

    @property
    def uses_http_streaming(self) -> bool:
        """Return False: the audio is pushed to it."""
        return False


async def _playback_quality_entry(
    mass: MusicAssistant,
    protocol_class: type[MockProtocol],
    domain: str = "dlna",
    key: str = CONF_PLAYBACK_QUALITY,
) -> ConfigEntry | None:
    """
    Return a playback quality entry of a new protocol of the given class, if it has one.

    :param mass: A server with a real config controller.
    :param protocol_class: The class of the protocol.
    :param domain: The domain of the protocol's provider.
    :param key: The key of the entry to return.
    """
    _, protocol = attach_on_config(
        mass, domain, "proto_1", features=set(FEATURES), protocol_class=protocol_class
    )
    entries = await mass.config._get_protocol_config_entries(protocol)
    return next((entry for entry in entries if entry.key == key), None)


async def test_entry_lists_every_level_with_the_protocol_default(
    mass_minimal: MusicAssistant,
) -> None:
    """A protocol with the default codecs can pick every level, lossless uncompressed by default."""
    entry = await _playback_quality_entry(mass_minimal, MockProtocol)

    assert entry is not None
    assert [(option.value, option.disabled) for option in entry.options] == [
        ("lossless_uncompressed", False),
        ("lossless_compressed", False),
        ("compressed", False),
    ]
    assert entry.default_value == "lossless_uncompressed"
    assert entry.advanced is False
    assert entry.hidden is False
    assert entry.requires_reload is True


async def test_entry_lists_a_level_the_protocol_cannot_play_as_disabled(
    mass_minimal: MusicAssistant,
) -> None:
    """A level the protocol leaves out is still listed, but disabled."""
    entry = await _playback_quality_entry(mass_minimal, _LossyOnlyProtocol)

    assert entry is not None
    assert [(option.value, option.disabled) for option in entry.options] == [
        ("lossless_uncompressed", False),
        ("lossless_compressed", True),
        ("compressed", False),
    ]
    assert entry.default_value == "compressed"


async def test_entry_is_offered_to_a_non_http_protocol(mass_minimal: MusicAssistant) -> None:
    """The entry does not depend on the protocol streaming over HTTP."""
    entry = await _playback_quality_entry(mass_minimal, MockProtocol, domain="airplay")

    assert entry is not None


async def test_no_entry_for_a_protocol_without_levels(mass_minimal: MusicAssistant) -> None:
    """A protocol that offers no level gets no playback quality setting."""
    assert await _playback_quality_entry(mass_minimal, _NoLevelsProtocol) is None


async def test_live_source_entry_offers_every_level_and_the_playback_quality(
    mass_minimal: MusicAssistant,
) -> None:
    """A protocol can play a live source at any level or at its playback quality, by default."""
    entry = await _playback_quality_entry(
        mass_minimal, _LossyOnlyProtocol, key=CONF_LIVE_SOURCE_PLAYBACK_QUALITY
    )

    assert entry is not None
    # uncompressed is offered even where the playback quality has no such level
    assert [(option.value, option.disabled) for option in entry.options] == [
        ("same_as_playback_quality", False),
        ("lossless_uncompressed", False),
        ("lossless_compressed", True),
        ("compressed", False),
    ]
    assert entry.default_value == "same_as_playback_quality"
    assert entry.advanced is True
    assert entry.requires_reload is True


async def test_live_source_entry_takes_the_protocol_default(mass_minimal: MusicAssistant) -> None:
    """A protocol that plays live sources uncompressed by default has that level as default."""
    entry = await _playback_quality_entry(
        mass_minimal, _UncompressedLiveProtocol, key=CONF_LIVE_SOURCE_PLAYBACK_QUALITY
    )

    assert entry is not None
    assert entry.default_value == "lossless_uncompressed"


async def test_live_source_entry_of_a_compressed_only_protocol(
    mass_minimal: MusicAssistant,
) -> None:
    """Only the compressed level can be picked, and following the playback quality can not."""
    entry = await _playback_quality_entry(
        mass_minimal, _CompressedLiveProtocol, key=CONF_LIVE_SOURCE_PLAYBACK_QUALITY
    )

    assert entry is not None
    assert [(option.value, option.disabled) for option in entry.options] == [
        ("same_as_playback_quality", True),
        ("lossless_uncompressed", True),
        ("lossless_compressed", True),
        ("compressed", False),
    ]
    assert entry.default_value == "compressed"


def test_sonos_plays_a_live_source_at_every_level() -> None:
    """A Sonos speaker disables no level for live sources, so it explains none."""
    strings_path = (
        Path(__file__).parents[3] / "music_assistant" / "providers" / "sonos" / "strings.json"
    )
    strings = json.loads(strings_path.read_text(encoding="utf-8"))
    entry = strings["config_entries"].get(CONF_LIVE_SOURCE_PLAYBACK_QUALITY, {})
    speaker = SonosPlayer.__new__(SonosPlayer)
    disabled = {level.value for level in PlaybackQuality if level not in speaker.live_source_codecs}

    assert disabled == set()
    assert "disabled_reasons" not in entry


async def test_radio_entry_follows_the_station_by_default(mass_minimal: MusicAssistant) -> None:
    """The radio entry offers to follow the station, the playback quality or a level."""
    entry = await _playback_quality_entry(
        mass_minimal, _LossyOnlyProtocol, key=CONF_RADIO_PLAYBACK_QUALITY
    )

    assert entry is not None
    assert [(option.value, option.disabled) for option in entry.options] == [
        ("follow_station", False),
        ("same_as_playback_quality", False),
        ("lossless_uncompressed", False),
        ("lossless_compressed", True),
        ("compressed", False),
    ]
    assert entry.default_value == "follow_station"
    assert entry.advanced is True
    assert entry.requires_reload is True


async def test_the_playback_quality_entries_lead_the_settings_of_a_protocol(
    mass_minimal: MusicAssistant,
) -> None:
    """The playback quality comes first, then radio, live sources and the playback method."""
    _, protocol = attach_on_config(
        mass_minimal, "dlna", "proto_1", features=set(FEATURES), protocol_class=_OwnEntryProtocol
    )

    entries = await mass_minimal.config._get_protocol_config_entries(protocol)

    keys = [entry.key for entry in entries]
    assert keys[:4] == [
        CONF_PLAYBACK_QUALITY,
        CONF_RADIO_PLAYBACK_QUALITY,
        CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
        CONF_PLAYBACK_METHOD,
    ]
    # the entry of the protocol itself still comes before the shared ones
    assert keys[4] == "own_entry"
    assert keys.index("own_entry") < keys.index(CONF_OUTPUT_CHANNELS)


@pytest.mark.parametrize(
    ("protocol_class", "has_live", "has_radio"),
    [
        (MockProtocol, True, True),
        # one level: radio plays at that level whatever is picked
        (_OneLevelProtocol, True, False),
        # one level, which is also the only one for a live source
        (_UncompressedOnlyProtocol, False, False),
    ],
)
async def test_entries_are_left_out_where_they_change_nothing(
    mass_minimal: MusicAssistant,
    protocol_class: type[MockProtocol],
    has_live: bool,
    has_radio: bool,
) -> None:
    """An entry is only offered where it can change the codec or has a limit to explain."""
    live = await _playback_quality_entry(
        mass_minimal, protocol_class, key=CONF_LIVE_SOURCE_PLAYBACK_QUALITY
    )
    radio = await _playback_quality_entry(
        mass_minimal, protocol_class, key=CONF_RADIO_PLAYBACK_QUALITY
    )

    assert (live is not None, radio is not None) == (has_live, has_radio)


@pytest.mark.parametrize("key", [CONF_LIVE_SOURCE_PLAYBACK_QUALITY, CONF_RADIO_PLAYBACK_QUALITY])
async def test_no_radio_or_live_source_entry_for_a_non_http_protocol(
    mass_minimal: MusicAssistant, key: str
) -> None:
    """A protocol that does not stream over HTTP gets neither entry."""
    assert await _playback_quality_entry(mass_minimal, _PushedProtocol, "airplay", key) is None
