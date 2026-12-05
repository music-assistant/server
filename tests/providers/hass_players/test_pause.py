"""Tests for the pause feature of a Home Assistant media player."""

from __future__ import annotations

from music_assistant_models.enums import PlayerFeature

from music_assistant.models.player import PlayerSource
from music_assistant.providers.hass.constants import MediaPlayerEntityFeature
from music_assistant.providers.hass_players.player import HomeAssistantPlayer

WITH_PAUSE = int(
    MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
)
WITHOUT_PAUSE = int(MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.PLAY)


def test_a_paused_entity_keeps_the_pause_it_offered(player: HomeAssistantPlayer) -> None:
    """
    An entity that stops offering pause while it is paused keeps its pause, so play unpauses it.

    A DLNA renderer offers pause only while it plays.
    """
    player.update_from_compressed_state({"s": "playing", "a": {"supported_features": WITH_PAUSE}})
    player.update_from_compressed_state({"s": "paused", "a": {"supported_features": WITHOUT_PAUSE}})

    assert PlayerFeature.PAUSE in player.supported_features


def test_a_paused_entity_that_never_offered_pause_has_none(player: HomeAssistantPlayer) -> None:
    """An entity that is paused without having offered pause gets no pause."""
    player.update_from_compressed_state({"s": "paused", "a": {"supported_features": WITHOUT_PAUSE}})

    assert PlayerFeature.PAUSE not in player.supported_features


def test_a_playing_entity_that_stops_offering_pause_has_none(player: HomeAssistantPlayer) -> None:
    """An entity that stops offering pause while it plays loses its pause."""
    player.update_from_compressed_state({"s": "playing", "a": {"supported_features": WITH_PAUSE}})
    player.update_from_compressed_state(
        {"s": "playing", "a": {"supported_features": WITHOUT_PAUSE}}
    )

    assert PlayerFeature.PAUSE not in player.supported_features


def test_a_paused_external_source_keeps_its_play_pause(player: HomeAssistantPlayer) -> None:
    """Content another app started on the entity can still be resumed after a pause."""
    player._attr_source_list = [PlayerSource(id="External", name="External Source")]
    player.update_from_compressed_state({"s": "playing", "a": {"supported_features": WITH_PAUSE}})
    player.update_from_compressed_state({"s": "paused", "a": {"supported_features": WITHOUT_PAUSE}})

    assert player._attr_source_list[0].can_play_pause
