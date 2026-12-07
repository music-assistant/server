"""Tests for relative volume commands on Home Assistant media players."""

from __future__ import annotations

from music_assistant_models.enums import PlayerFeature

from music_assistant.providers.hass.constants import MediaPlayerEntityFeature
from music_assistant.providers.hass_players.player import HomeAssistantPlayer


def test_volume_step_feature_tracks_ha_supported_features(player: HomeAssistantPlayer) -> None:
    """The HA relative-volume feature is exposed and removed with its reported capability."""
    player.update_from_compressed_state(
        {"s": "idle", "a": {"supported_features": int(MediaPlayerEntityFeature.VOLUME_STEP)}}
    )

    assert PlayerFeature.VOLUME_STEP in player.supported_features
    assert PlayerFeature.VOLUME_SET not in player.supported_features

    player.update_from_compressed_state({"s": "idle", "a": {"supported_features": 0}})

    assert PlayerFeature.VOLUME_STEP not in player.supported_features


async def test_volume_up_calls_ha_service(player: HomeAssistantPlayer) -> None:
    """A volume-up command calls HA's relative volume service for this entity."""
    await player.volume_up()

    player.hass.call_service.assert_awaited_once_with(
        domain="media_player",
        service="volume_up",
        target={"entity_id": "media_player.bedroom"},
    )


async def test_volume_down_calls_ha_service(player: HomeAssistantPlayer) -> None:
    """A volume-down command calls HA's relative volume service for this entity."""
    await player.volume_down()

    player.hass.call_service.assert_awaited_once_with(
        domain="media_player",
        service="volume_down",
        target={"entity_id": "media_player.bedroom"},
    )
