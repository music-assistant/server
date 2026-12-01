"""Tests for the MPD player provider."""

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

from music_assistant_models.enums import ContentType, MediaType

from music_assistant.providers.mpd.player import MPDPlayer
from music_assistant.providers.mpd.provider import MPDPlayerProvider


def test_mpd_plays_live_sources_as_wav_by_default() -> None:
    """MPD players default to the known-compatible low-latency WAV path."""
    player = MPDPlayer.__new__(MPDPlayer)
    player._config = MagicMock(get_value=MagicMock(return_value=None))

    assert player.output_codec_for(MediaType.AUDIO_SOURCE) == ContentType.WAV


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
