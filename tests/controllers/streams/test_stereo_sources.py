"""Tests for which protocol's stereo sources setting places a stereo item in a 5.1 or 7.1 stream."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import MediaType, PlaybackState, ProtocolRole

from music_assistant.constants import CONF_OUTPUT_CHANNELS, CONF_STEREO_SOURCES
from music_assistant.helpers.ffmpeg import get_ffmpeg_stereo_source_filter
from tests.controllers.streams.test_stream_channel_count import WIDE
from tests.controllers.streams.test_stream_channel_count import _Rig as _ChannelCountRig

if TYPE_CHECKING:
    from music_assistant.helpers.dsp import ComplexFilter


class _Rig(_ChannelCountRig):
    """The audio side of the streams controller, with output channels and stereo sources stored."""

    def __init__(self) -> None:
        """Set up without players and with nothing stored."""
        super().__init__()
        self.stereo_sources: dict[str, str] = {}
        stored = {CONF_OUTPUT_CHANNELS: self.stored, CONF_STEREO_SOURCES: self.stereo_sources}
        self.mass.config.get_protocol_value = MagicMock(
            side_effect=lambda protocol_id, key, default=None: stored.get(key, {}).get(
                protocol_id, default
            )
        )


@pytest.fixture
def rig() -> _Rig:
    """Return a rig without players."""
    return _Rig()


def test_the_layout_and_the_placement_follow_the_same_output(rig: _Rig) -> None:
    """A queue item gets the layout and the stereo sources of one protocol, the one that plays."""
    native = rig.protocol("native", WIDE, "5.1")
    assert native.player is not None
    rig.stereo_sources["native"] = "upmix"
    audio_protocol = rig.protocol(
        "audio", WIDE, "7.1", domain="other", player=native.player, role=ProtocolRole.AUDIO
    )
    rig.stereo_sources["audio"] = "all_speakers"
    item = rig.queue_item(native, MediaType.TRACK)
    player_id = native.player.player_id

    def _played() -> tuple[int, ComplexFilter | None]:
        channels = rig.audio.queue_item_channel_count(item)
        return channels, rig.audio._stereo_source_filter(player_id, 2, channels)

    assert _played() == (6, get_ffmpeg_stereo_source_filter("upmix", 2, 6))
    # the output a fresh start picks
    rig.preferred_output[player_id] = audio_protocol.protocol_id
    assert _played() == (8, get_ffmpeg_stereo_source_filter("all_speakers", 2, 8))
    # the output the player plays through
    del rig.preferred_output[player_id]
    native.player.set_active_output_protocol(audio_protocol.protocol_id)
    audio_protocol._attr_playback_state = PlaybackState.PLAYING
    native.player.update_state(signal_event=False)
    assert _played() == (8, get_ffmpeg_stereo_source_filter("all_speakers", 2, 8))


def test_a_protocol_that_rides_on_another_one_plays_its_setting(rig: _Rig) -> None:
    """A protocol that rides on another one follows the stereo sources of that protocol."""
    rig.protocol("underlying", WIDE)
    rig.stereo_sources["underlying"] = "upmix"
    riding = rig.protocol("riding", WIDE, domain="other")
    rig.stereo_sources["riding"] = "all_speakers"

    assert rig.audio.get_stereo_sources(riding) == "all_speakers"
    riding._attr_underlying_protocol_id = "underlying"
    assert rig.audio.get_stereo_sources(riding) == "upmix"


def test_an_audio_protocol_without_a_value_plays_that_of_its_player(rig: _Rig) -> None:
    """Nothing stored on the protocol that renders: the native protocol's value applies."""
    native = rig.protocol("native", WIDE)
    assert native.player is not None
    rig.stereo_sources["native"] = "upmix"
    audio_protocol = rig.protocol(
        "audio", WIDE, domain="other", player=native.player, role=ProtocolRole.AUDIO
    )

    assert rig.audio.get_stereo_sources(audio_protocol) == "upmix"
    assert rig.audio.get_stereo_sources(rig.protocol("alone", WIDE)) == "front_speakers"


def test_a_read_that_needs_no_placement_looks_nothing_up(rig: _Rig) -> None:
    """A stereo stream, or a source of more than two channels, never reads the setting."""
    player = rig.protocol("player", WIDE)
    assert player.player is not None
    rig.stereo_sources["player"] = "upmix"
    rig.mass.players.get_player = MagicMock(wraps=rig.mass.players.get_player)

    assert rig.audio._stereo_source_filter(player.player.player_id, 2, 2) is None
    assert rig.audio._stereo_source_filter(player.player.player_id, 6, 6) is None
    rig.mass.players.get_player.assert_not_called()
    assert rig.audio._stereo_source_filter(player.player.player_id, 1, 8) is not None


def test_no_player_gets_no_placement(rig: _Rig) -> None:
    """A read whose player is unknown, or not given, plays on the front pair."""
    assert rig.audio._stereo_source_filter(None, 2, 6) is None
    assert rig.audio._stereo_source_filter("unknown", 2, 6) is None
