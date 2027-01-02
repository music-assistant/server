"""Tests for telling Music Assistant playback apart from external playback."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from music_assistant_models.enums import PlaybackState
from music_assistant_models.player import PlayerMedia

from music_assistant.constants import ATTR_ANNOUNCEMENT_IN_PROGRESS
from music_assistant.providers.hass_players.player import HomeAssistantPlayer
from music_assistant.providers.hass_players.provider import HomeAssistantPlayerProvider

BASE_URL = "http://10.0.0.5:8097"
PLAYER_ID = "media_player.bedroom"


def _external_attributes(content_id: str = "spotify:track:42") -> dict[str, Any]:
    """Return HA state attributes for content MA did not hand the entity."""
    return {
        "media_content_id": content_id,
        "media_title": "Some Song",
        "media_artist": "Some Artist",
    }


def _push_change(
    player: HomeAssistantPlayer, added: dict[str, Any], removed: list[str] | None = None
) -> None:
    """
    Deliver a changed state of the entity the way Home Assistant sends it.

    :param player: The player of the entity.
    :param added: The changed part of the compressed state.
    :param removed: The names of the attributes the entity no longer has.
    """
    provider = HomeAssistantPlayerProvider.__new__(HomeAssistantPlayerProvider)
    provider._entity_players = {PLAYER_ID: player}
    provider._updates_in_setup = {}
    diff: dict[str, Any] = {"+": added}
    if removed:
        diff["-"] = {"a": removed}
    provider._on_entity_state_update({"c": {PLAYER_ID: diff}})


async def test_ma_playback_detected_when_entity_hides_the_stream_url(
    player: HomeAssistantPlayer,
) -> None:
    """An entity that reports its own metadata instead of our URL is still MA playback."""
    media = PlayerMedia(uri="library://track/1", title="MA Track")
    player._ma_playback_active = True
    player._attr_current_media = media
    player._attr_playback_state = PlaybackState.PLAYING

    player._update_attributes(_external_attributes())

    assert player._attr_active_source is None
    # the queue controller provides the media, so the entity may not overwrite it
    assert player._attr_current_media is media


async def test_external_playback_detected_without_ma_session(player: HomeAssistantPlayer) -> None:
    """Playback that MA did not start is reported as an external source."""
    player._attr_playback_state = PlaybackState.PLAYING

    player._update_attributes(_external_attributes())

    assert player._attr_active_source == "External"
    assert player._attr_current_media is not None
    assert player._attr_current_media.title == "Some Song"


async def test_entity_echoing_stream_url_still_detects_takeover(
    player: HomeAssistantPlayer,
) -> None:
    """An entity that reports our stream URL is judged by it, also mid-session."""
    player._ma_playback_active = True
    player._attr_playback_state = PlaybackState.PLAYING

    player._update_attributes(
        {"media_content_id": f"{BASE_URL}/flow/s1/q1/i1/x.mp3", "media_title": "MA Track"}
    )
    assert player._attr_active_source is None
    assert player._reports_stream_url is True

    # another app takes the speaker over while MA still considers its session open
    player._update_attributes(_external_attributes())

    assert player._attr_active_source == "External"


async def test_idle_entity_ends_the_ma_session(player: HomeAssistantPlayer) -> None:
    """Playback that starts after the entity went idle is external again."""
    await player.play_media(PlayerMedia(uri="library://track/1", title="MA Track"))
    player.update_from_compressed_state({"s": "playing"})
    player.update_from_compressed_state({"s": "idle"})
    assert player._ma_playback_active is False

    player.update_from_compressed_state({"s": "playing", "a": _external_attributes()})

    assert player._attr_active_source == "External"


async def test_play_media_starts_the_ma_session(player: HomeAssistantPlayer) -> None:
    """A play command from MA marks the session as ours."""
    await player.play_media(PlayerMedia(uri="library://track/1", title="MA Track"))

    assert player._ma_playback_active is True


async def test_play_media_takes_over_from_an_external_source(player: HomeAssistantPlayer) -> None:
    """Starting MA playback drops the external source without waiting for the entity."""
    player._attr_playback_state = PlaybackState.PLAYING
    player._update_attributes(_external_attributes())
    assert player._attr_active_source == "External"

    # the entity may never report an attribute change to announce the handover
    await player.play_media(PlayerMedia(uri="library://track/1", title="MA Track"))

    assert player._attr_active_source is None


async def test_late_idle_of_previous_session_is_ignored(player: HomeAssistantPlayer) -> None:
    """An entity reporting the stop of the previous track late keeps our session ours."""
    player._ma_playback_active = True
    player._ma_playback_started = True
    player._attr_playback_state = PlaybackState.PLAYING

    # switching tracks stops the entity first, so its idle can arrive after our play
    await player.play_media(PlayerMedia(uri="library://track/2", title="Next Track"))
    player.update_from_compressed_state({"s": "idle"})
    player.update_from_compressed_state({"s": "playing", "a": _external_attributes()})

    assert player._ma_playback_active is True
    assert player._attr_active_source is None


async def test_power_on_state_does_not_end_the_ma_session(player: HomeAssistantPlayer) -> None:
    """An entity that reports powering on before it plays keeps our session ours."""
    await player.play_media(PlayerMedia(uri="library://track/1", title="MA Track"))
    player.update_from_compressed_state({"s": "on"})
    player.update_from_compressed_state({"s": "playing", "a": _external_attributes()})

    assert player._attr_active_source is None


async def test_announcement_does_not_disturb_source_detection(player: HomeAssistantPlayer) -> None:
    """An announcement neither ends our session nor proves the entity reports our URL."""
    player._attr_playback_state = PlaybackState.PLAYING
    player._update_attributes(_external_attributes())
    assert player._attr_active_source == "External"

    # the core flags the announcement on the player of the entity
    extra_data = {ATTR_ANNOUNCEMENT_IN_PROGRESS: True}
    player._player = SimpleNamespace(extra_data=extra_data)  # type: ignore[assignment]
    player.update_from_compressed_state(
        {
            "s": "playing",
            "a": {"media_content_id": f"{BASE_URL}/announcement/{PLAYER_ID}.mp3"},
        }
    )
    player.update_from_compressed_state({"s": "idle"})

    assert player._reports_stream_url is False
    assert player._attr_active_source == "External"

    # an unrelated update after the announcement may not pick the announcement up either
    extra_data[ATTR_ANNOUNCEMENT_IN_PROGRESS] = False
    player.update_from_compressed_state({"s": "playing", "a": {"volume_level": 0.5}})

    assert player._reports_stream_url is False


async def test_stop_ends_the_ma_session(player: HomeAssistantPlayer) -> None:
    """A stop command from MA releases the session."""
    player._ma_playback_active = True

    await player.stop()

    assert player._ma_playback_active is False


@pytest.mark.parametrize("content_id", [42, {"id": 42, "type": "movie"}], ids=["int", "dict"])
async def test_non_text_media_content_id_is_ignored(
    player: HomeAssistantPlayer, content_id: object
) -> None:
    """An entity reporting a library id instead of a URL does not break its state updates."""
    player.update_from_compressed_state(
        {"s": "playing", "a": {"media_content_id": content_id, "media_title": "Some Movie"}}
    )

    assert player._reports_stream_url is False
    assert player._attr_active_source is None
    assert player._attr_current_media is None


async def test_next_external_track_drops_the_details_it_does_not_have(
    player: HomeAssistantPlayer,
) -> None:
    """A track without an artist and album does not show those of the track before it."""
    _push_change(
        player, {"s": "playing", "a": {**_external_attributes(), "media_album_name": "Some Album"}}
    )

    _push_change(
        player,
        {"a": {"media_content_id": "spotify:episode:1", "media_title": "Some Podcast"}},
        removed=["media_artist", "media_album_name"],
    )

    media = player._attr_current_media
    assert media is not None
    assert (media.title, media.artist, media.album) == ("Some Podcast", None, None)


async def test_removed_detail_is_dropped_without_other_changes(player: HomeAssistantPlayer) -> None:
    """An attribute that only disappears is dropped, the ones left alone are kept."""
    _push_change(player, {"s": "playing", "a": _external_attributes()})

    _push_change(player, {}, removed=["media_artist"])

    media = player._attr_current_media
    assert media is not None
    assert (media.title, media.artist) == ("Some Song", None)


async def test_external_track_without_a_content_id_is_shown(player: HomeAssistantPlayer) -> None:
    """An entity that stops reporting a content id still shows what it plays next."""
    _push_change(player, {"s": "playing", "a": _external_attributes()})
    _push_change(player, {"s": "idle"}, removed=list(_external_attributes()))

    _push_change(player, {"s": "playing", "a": {"media_title": "Next Song"}})

    assert player._attr_active_source == "External"
    assert player._attr_current_media is not None
    assert player._attr_current_media.title == "Next Song"


async def test_untitled_external_media_takes_over_from_ma(player: HomeAssistantPlayer) -> None:
    """Another app that plays something without a title still takes the speaker over."""
    await player.play_media(PlayerMedia(uri="library://track/1", title="MA Track"))
    stream_url = f"{BASE_URL}/flow/s1/q1/i1/x.mp3"
    _push_change(
        player,
        {"s": "playing", "a": {"media_content_id": stream_url, "media_title": "MA Track"}},
    )

    other_url = "http://10.0.0.9/file.mp3"
    _push_change(player, {"a": {"media_content_id": other_url}}, removed=["media_title"])

    assert player._attr_active_source == "External"
    assert player._attr_current_media is not None
    assert player._attr_current_media.uri == other_url


async def test_external_media_is_cleared_when_the_entity_goes_idle(
    player: HomeAssistantPlayer,
) -> None:
    """An entity that goes idle and drops its media attributes has no external media left."""
    _push_change(player, {"s": "playing", "a": _external_attributes()})

    _push_change(player, {"s": "idle"}, removed=list(_external_attributes()))

    assert player._attr_active_source is None
    assert player._attr_current_media is None


def _external_song_with_position() -> dict[str, Any]:
    """Return external song attributes with a reported playback position."""
    return {
        **_external_attributes(),
        "media_position": 150,
        "media_position_updated_at": "2025-01-01T00:00:00+00:00",
    }


async def test_partial_position_updates_keep_unchanged_fields(player: HomeAssistantPlayer) -> None:
    """A seek to zero keeps the timestamp and unrelated updates keep both fields."""
    _push_change(player, {"s": "playing", "a": _external_song_with_position()})
    timestamp = player.elapsed_time_last_updated
    assert timestamp is not None

    _push_change(player, {"a": {"media_position": 0}})
    _push_change(player, {"a": {"volume_level": 0.5}})

    assert player.elapsed_time == 0
    assert player.elapsed_time_last_updated == timestamp

    _push_change(player, {}, removed=["media_position_updated_at"])
    assert player.elapsed_time == 0
    assert player.elapsed_time_last_updated is None


async def test_removed_detail_does_not_bring_back_the_source_before_ours(
    player: HomeAssistantPlayer,
) -> None:
    """An entity that drops old details before it reports our stream URL keeps our session ours."""
    player._reports_stream_url = True
    _push_change(player, {"s": "playing", "a": _external_song_with_position()})
    media = PlayerMedia(uri="library://track/1", title="MA Track")
    await player.play_media(media)

    started = player.elapsed_time_last_updated
    assert started is not None

    def assert_ma_playback() -> None:
        assert player.elapsed_time == 0
        assert player.elapsed_time_last_updated == started
        assert player._attr_active_source is None
        assert player._attr_current_media is media

    _push_change(
        player, {}, removed=["media_artist", "media_position", "media_position_updated_at"]
    )
    assert_ma_playback()
    _push_change(player, {"a": {"volume_level": 0.4}})
    assert_ma_playback()
    _push_change(player, {"a": {"media_content_id": f"{BASE_URL}/flow/s1/q1/i1/x.mp3"}})
    assert_ma_playback()
