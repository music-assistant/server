"""Tests for the setting that picks the track info a player gets inside an endless stream."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import PlayerFeature

from music_assistant.constants import CONF_ENABLE_ICY_METADATA, IcyMetadata
from music_assistant.providers.bluesound.player import BluesoundPlayer
from music_assistant.providers.chromecast.player import ChromecastPlayer
from music_assistant.providers.dlna.player import DLNAPlayer
from music_assistant.providers.raumfeld.player import RaumfeldPlayer
from music_assistant.providers.sonos.player import SonosPlayer
from music_assistant.providers.sonos_s1.player import SonosPlayer as SonosS1Player
from music_assistant.providers.squeezelite.player import SqueezelitePlayer
from tests.common import MockProtocol

from .helpers import attach_on_config

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol


class _ShowsTitlesProtocol(MockProtocol):
    """A protocol whose player is known to show the titles inside a stream."""

    @property
    def default_icy_metadata(self) -> IcyMetadata:
        """Return basic."""
        return IcyMetadata.BASIC


class _NoUseForItProtocol(MockProtocol):
    """A protocol whose player never asks for ICY metadata."""

    @property
    def default_icy_metadata(self) -> IcyMetadata | None:
        """Return None."""
        return None


async def _attached(
    mass: MusicAssistant, protocol_class: type[MockProtocol], stored: IcyMetadata | None = None
) -> tuple[MockProtocol, ConfigEntry | None]:
    """
    Return an attached protocol with its loaded config, and its ICY metadata entry (if any).

    :param mass: A server with a real config controller.
    :param protocol_class: The protocol to attach.
    :param stored: The value stored for the setting, None when the user picked none.
    """
    _, protocol = attach_on_config(
        mass,
        "community",
        "community_1",
        features={PlayerFeature.PLAY_MEDIA},
        protocol_class=protocol_class,
    )
    protocol.set_config(await mass.config.get_protocol_config(protocol))
    if stored is not None:
        mass.config.set_protocol_value("community_1", CONF_ENABLE_ICY_METADATA, stored.value)
    entries = await mass.config._get_protocol_config_entries(protocol)
    return protocol, next((x for x in entries if x.key == CONF_ENABLE_ICY_METADATA), None)


@pytest.mark.parametrize(
    ("protocol_class", "default"),
    [(MockProtocol, IcyMetadata.DISABLED), (_ShowsTitlesProtocol, IcyMetadata.BASIC)],
)
async def test_a_player_the_user_picked_nothing_for_gets_its_default(
    mass_minimal: MusicAssistant, protocol_class: type[MockProtocol], default: IcyMetadata
) -> None:
    """The setting shows the default of the protocol, and that is what its streams follow."""
    protocol, entry = await _attached(mass_minimal, protocol_class)

    assert entry is not None
    assert entry.default_value == default.value
    assert protocol.icy_metadata is default


async def test_the_pick_of_the_user_wins_from_the_default(mass_minimal: MusicAssistant) -> None:
    """A player that shows titles by default gets none once the user turned them off."""
    protocol, _ = await _attached(mass_minimal, _ShowsTitlesProtocol, IcyMetadata.DISABLED)

    assert protocol.icy_metadata is IcyMetadata.DISABLED


async def test_a_player_without_a_use_for_it_gets_no_setting(mass_minimal: MusicAssistant) -> None:
    """The setting is left out, and a value stored for it earlier does nothing."""
    protocol, entry = await _attached(mass_minimal, _NoUseForItProtocol, IcyMetadata.FULL)

    assert entry is None
    assert protocol.icy_metadata is IcyMetadata.DISABLED


@pytest.mark.parametrize(
    ("protocol_class", "default"),
    [
        (SonosPlayer, IcyMetadata.BASIC),
        (SonosS1Player, IcyMetadata.BASIC),
        (RaumfeldPlayer, IcyMetadata.BASIC),
        (DLNAPlayer, IcyMetadata.DISABLED),
        (BluesoundPlayer, IcyMetadata.DISABLED),
        (SqueezelitePlayer, None),
        (ChromecastPlayer, None),
    ],
)
def test_the_default_of_each_kind_of_player(
    protocol_class: type[PlayerProtocol], default: IcyMetadata | None
) -> None:
    """Only a player that is known to show the titles gets them without the user asking."""
    declared = inspect.getattr_static(protocol_class, "default_icy_metadata").fget(None)

    assert declared is default
