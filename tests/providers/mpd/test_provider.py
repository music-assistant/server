"""Tests for the MPD player provider."""

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from music_assistant_models.enums import ContentType, MediaType, PlaybackState
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import PlaybackMethod
from music_assistant.providers.mpd.player import MPDPlayer
from music_assistant.providers.mpd.provider import MPDPlayerProvider


def test_mpd_plays_live_sources_as_wav_by_default() -> None:
    """MPD players default to the known-compatible low-latency WAV path."""
    player = MPDPlayer.__new__(MPDPlayer)
    player._config = MagicMock(get_value=MagicMock(return_value=None))

    assert player.output_codec_for(MediaType.AUDIO_SOURCE) == ContentType.WAV


def test_mpd_plays_track_by_track_or_as_a_continuous_stream() -> None:
    """MPD offers track by track next to the continuous stream, which stays the default."""
    player = MPDPlayer.__new__(MPDPlayer)
    player._cache = {}
    player._attr_supported_features = set()

    assert player.playback_methods == {PlaybackMethod.TRACK_BY_TRACK, PlaybackMethod.CONTINUOUS}
    assert player.default_playback_method is PlaybackMethod.CONTINUOUS


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ({"state": "stop"}, PlaybackState.IDLE),
        ({"state": "pause", "elapsed": "197.5"}, PlaybackState.PAUSED),
    ],
    ids=["end of the song", "paused"],
)
async def test_mpd_keeps_its_item_when_it_stops_or_pauses(
    status: dict[str, str], state: PlaybackState
) -> None:
    """The item stays, so the queue can tell where the player stopped or paused."""
    player = MPDPlayer.__new__(MPDPlayer)
    media = PlayerMedia(uri="http://ma/single/s1/q1/first/mpd.wav")
    player._attr_current_media = media
    player._attr_playback_state = PlaybackState.PLAYING

    await player._sync_state(status)

    assert player._attr_playback_state is state
    assert player._attr_current_media is media


async def test_removed_player_prunes_manual_host_config() -> None:
    """Removing an MPD player should also remove its host entry from provider config."""
    provider = MPDPlayerProvider.__new__(MPDPlayerProvider)
    config_entries = {
        "manual_discovery_ip_addresses": SimpleNamespace(
            value=[
                "kitchen.local:6600",
                "office.local:6601",
                "office.local:6601",
                "bedroom.local",
            ]
        )
    }
    provider.config = Mock()
    provider.config.instance_id = "mpd_test"
    provider.config.values = config_entries
    provider.config.get_value.side_effect = lambda key, default=None: (
        config_entries.get(key, SimpleNamespace(value=default)).value
    )
    provider.mass = Mock()
    provider.mass.config = Mock()
    provider._host_players = {"mpd_office.local_6601": Mock(), "mpd_kitchen.local_6600": Mock()}
    player = MPDPlayer.__new__(MPDPlayer)
    player._provider = provider
    player.host = "office.local"
    player.port = 6601

    await player.on_remove()

    # the config controller stores the pruned list (and updates the in-place config copy)
    provider.mass.config.set_raw_provider_config_value.assert_called_once_with(
        "mpd_test",
        "manual_discovery_ip_addresses",
        ["kitchen.local:6600", "bedroom.local"],
        encrypted=False,
        immediate=False,
    )
    assert list(provider._host_players) == ["mpd_kitchen.local_6600"]
    # removing the player is up to the players controller
    provider.mass.players.remove_protocol.assert_not_called()
