"""Tests for which protocol's stereo sources setting places a stereo item in a 5.1 or 7.1 stream."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from music_assistant_models.enums import ProtocolRole

from music_assistant.constants import CONF_STEREO_SOURCES
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.helpers.ffmpeg import get_ffmpeg_stereo_source_filter
from tests.common import MockProtocol, MockProvider, attach_mock, mock_player_mass

ALL_SPEAKERS = get_ffmpeg_stereo_source_filter("all_speakers", 2, 6)
UPMIX = get_ffmpeg_stereo_source_filter("upmix", 2, 6)


class _Rig:
    """The audio side of the streams controller, with players a test attaches."""

    def __init__(self) -> None:
        """Set up without players and with nothing stored."""
        self.mass = mock_player_mass()
        self.stored: dict[str, str] = {}
        self.mass.config.get_protocol_value = MagicMock(
            side_effect=lambda protocol_id, key, default=None: (
                self.stored.get(protocol_id, default) if key == CONF_STEREO_SOURCES else default
            )
        )
        self.audio: Any = object.__new__(StreamsAudio)
        self.audio.mass = self.mass
        self._providers: dict[str, MockProvider] = {}

    def protocol(
        self,
        protocol_id: str,
        stereo_sources: str | None = None,
        *,
        domain: str = "test",
        player: Any = None,
        role: ProtocolRole = ProtocolRole.NATIVE,
    ) -> MockProtocol:
        """
        Attach a protocol, with the stereo sources stored for it.

        :param protocol_id: The id of the protocol.
        :param stereo_sources: The value stored for it, None for nothing.
        :param domain: The domain of its provider.
        :param player: The player to attach it to, a new one by default.
        :param role: The role it attaches in.
        """
        provider = self._providers.setdefault(domain, MockProvider(domain, domain, self.mass))
        _, protocol = attach_mock(provider, protocol_id, role=role, player=player)
        if stereo_sources is not None:
            self.stored[protocol_id] = stereo_sources
        return protocol


def test_the_protocol_that_renders_places_a_stereo_item() -> None:
    """A player that plays through an audio protocol uses the setting of that protocol."""
    rig = _Rig()
    native = rig.protocol("native", "upmix")
    assert native.player is not None
    audio_protocol = rig.protocol(
        "audio", "all_speakers", domain="other", player=native.player, role=ProtocolRole.AUDIO
    )
    player_id = native.player.player_id
    assert rig.audio._stereo_source_filter(player_id, 2, 6) == UPMIX

    native.player._active_output_protocol = audio_protocol.protocol_id

    assert rig.audio._stereo_source_filter(player_id, 2, 6) == ALL_SPEAKERS


def test_a_protocol_that_rides_on_another_one_plays_its_setting() -> None:
    """A protocol that rides on another one follows the stereo sources of that protocol."""
    rig = _Rig()
    rig.protocol("underlying", "upmix")
    riding = rig.protocol("riding", "all_speakers", domain="other")

    assert rig.audio.get_stereo_sources(riding) == "all_speakers"
    riding._attr_underlying_protocol_id = "underlying"
    assert rig.audio.get_stereo_sources(riding) == "upmix"


def test_an_audio_protocol_without_a_value_plays_that_of_its_player() -> None:
    """Nothing stored on the protocol that renders: the native protocol's value applies."""
    rig = _Rig()
    native = rig.protocol("native", "upmix")
    assert native.player is not None
    audio_protocol = rig.protocol(
        "audio", domain="other", player=native.player, role=ProtocolRole.AUDIO
    )

    assert rig.audio.get_stereo_sources(audio_protocol) == "upmix"
    assert rig.audio.get_stereo_sources(rig.protocol("alone")) == "front_speakers"


def test_a_read_that_needs_no_placement_looks_nothing_up() -> None:
    """A stereo stream, or a source of more than two channels, never reads the setting."""
    rig = _Rig()
    player = rig.protocol("player", "upmix")
    assert player.player is not None
    rig.mass.players.get_player = MagicMock(wraps=rig.mass.players.get_player)

    assert rig.audio._stereo_source_filter(player.player.player_id, 2, 2) is None
    assert rig.audio._stereo_source_filter(player.player.player_id, 6, 6) is None
    rig.mass.players.get_player.assert_not_called()
    assert rig.audio._stereo_source_filter(player.player.player_id, 1, 8) is not None
