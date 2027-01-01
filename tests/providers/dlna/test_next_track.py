"""Tests for how a DLNA renderer gets the next track of a queue."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from async_upnp_client.exceptions import UpnpResponseError
from music_assistant_models.enums import PlayerFeature

from music_assistant.constants import CONF_PLAYBACK_METHOD, PlaybackMethod
from music_assistant.models.player import PlayerMedia
from music_assistant.models.player_protocol import PlaybackQuirk
from music_assistant.providers.dlna.player import DLNAPlayer
from tests.common import MockProvider

STREAM_URL = "http://192.168.1.2:8097/single/session1/queue1/q2/renderer.wav"
# the manufacturers of a renderer that keeps its old next track, and of one that does not
GMRENDER = "Ivo Clarysse, Henner Zeller"
HIFI_ROSE = "CITECH"


def _player(
    *,
    has_next_transport_uri: bool = True,
    manufacturer: str = HIFI_ROSE,
    tried_quirks: set[PlaybackQuirk] | None = None,
) -> tuple[DLNAPlayer, MagicMock]:
    """
    Return a renderer and its mocked device.

    :param has_next_transport_uri: Whether the device lists the action to set its next track.
    :param manufacturer: The manufacturer the device reports.
    :param tried_quirks: The playback quirks the user tries instead of the declared ones.
    """
    provider = MockProvider("dlna", instance_id="dlna_test")
    provider.mass.players.get_playback_quirks_override = MagicMock(return_value=tried_quirks)
    provider.mass.streams.resolve_stream_url = AsyncMock(return_value=STREAM_URL)
    provider.mass.streams.stream_url_serves_as_file = MagicMock(return_value=True)
    device = MagicMock()
    device.profile_device.available = True
    device.has_play_media = True
    device.has_next_transport_uri = has_next_transport_uri
    device.manufacturer = manufacturer
    device.can_stop = False
    for command in (
        "async_set_transport_uri",
        "async_set_next_transport_uri",
        "async_wait_for_can_play",
        "async_play",
    ):
        setattr(device, command, AsyncMock())
    player = DLNAPlayer(
        provider,  # type: ignore[arg-type]
        "renderer",
        "http://192.168.1.50:8080/description.xml",
        device,
    )
    player._attr_available = True
    player.set_static_attributes()
    return player, device


@pytest.mark.parametrize("has_next_transport_uri", [True, False])
def test_a_renderer_plays_track_by_track_only_when_it_lists_the_next_track_action(
    has_next_transport_uri: bool,
) -> None:
    """A renderer without the action to set its next track can only play a queue as one stream."""
    player, _device = _player(has_next_transport_uri=has_next_transport_uri)

    for feature in (PlayerFeature.ENQUEUE, PlayerFeature.GAPLESS_PLAYBACK):
        assert (feature in player.supported_features) is has_next_transport_uri
    assert (PlaybackMethod.PLAYER_QUEUE in player.playback_methods) is has_next_transport_uri


async def test_playback_method_follows_the_default_of_every_player() -> None:
    """DLNA declares no playback method setting of its own, so it is queued on the player."""
    player, _device = _player()

    assert CONF_PLAYBACK_METHOD not in {entry.key for entry in await player.get_config_entries()}
    assert player.default_playback_method is PlaybackMethod.PLAYER_QUEUE


def test_the_queue_starts_the_next_track_on_a_renderer_that_stopped_at_the_end() -> None:
    """A renderer that lists the action may still stop at the end of a track."""
    player, _device = _player()

    assert player.end_of_item_advance_delay == 5


async def test_a_refused_next_track_is_left_to_the_queue() -> None:
    """A renderer that refuses its next track gets it from the queue when the current one ends."""
    player, device = _player()
    device.async_set_next_transport_uri.side_effect = UpnpResponseError(status=401)
    player.logger = MagicMock()
    media = PlayerMedia(uri="library://track/1", title="Buena", duration=198, queue_item_id="q2")

    await player.enqueue_next_media(media)

    player.logger.warning.assert_called_once()
    assert "started when the current track ends" in player.logger.warning.call_args.args[0]
    player.logger.error.assert_not_called()


@pytest.mark.parametrize(
    ("manufacturer", "tried_quirks"),
    [(HIFI_ROSE, None), (GMRENDER, {PlaybackQuirk.FETCHES_FILES})],
    ids=["declared", "tried"],
)
async def test_a_new_play_only_hands_over_its_own_media(
    manufacturer: str, tried_quirks: set[PlaybackQuirk] | None
) -> None:
    """A renderer is not handed an empty next track, as some play nothing after it."""
    player, device = _player(manufacturer=manufacturer, tried_quirks=tried_quirks)
    media = PlayerMedia(uri="library://track/1", title="Buena", duration=198, queue_item_id="q1")

    with patch.object(DLNAPlayer, "update_state"):
        await player.play_media(media)

    device.async_set_next_transport_uri.assert_not_awaited()
    assert device.async_set_transport_uri.await_args.args[0] == STREAM_URL
    device.async_play.assert_awaited_once()


@pytest.mark.parametrize(
    ("manufacturer", "tried_quirks"),
    [(GMRENDER, None), (HIFI_ROSE, {PlaybackQuirk.KEEPS_OLD_NEXT_TRACK})],
    ids=["declared", "tried"],
)
async def test_a_new_play_takes_back_the_next_track_of_a_renderer_that_keeps_it(
    manufacturer: str, tried_quirks: set[PlaybackQuirk] | None
) -> None:
    """A renderer that keeps its next track would go on into it after the new media."""
    player, device = _player(manufacturer=manufacturer, tried_quirks=tried_quirks)
    commands = MagicMock()
    commands.attach_mock(device.async_set_next_transport_uri, "next_uri")
    commands.attach_mock(device.async_set_transport_uri, "uri")
    media = PlayerMedia(uri="announcement://clip", title="Doorbell")

    with patch.object(DLNAPlayer, "update_state"):
        await player.play_media(media)

    assert commands.mock_calls[0] == call.next_uri("", "", "")
    assert commands.mock_calls[1].args[0] == STREAM_URL


async def test_a_renderer_that_refuses_to_give_up_its_next_track_still_plays() -> None:
    """A renderer that refuses to give up its next track is played to all the same."""
    player, device = _player(manufacturer=GMRENDER)
    device.async_set_next_transport_uri.side_effect = UpnpResponseError(status=500)
    media = PlayerMedia(uri="library://track/1", title="Buena", duration=198, queue_item_id="q1")

    with patch.object(DLNAPlayer, "update_state"):
        await player.play_media(media)

    device.async_set_transport_uri.assert_awaited_once()
    device.async_play.assert_awaited_once()


async def test_a_renderer_without_the_next_track_action_is_not_asked_to_clear_it() -> None:
    """A renderer that cannot be handed a next track has none to take back."""
    player, device = _player(has_next_transport_uri=False, manufacturer=GMRENDER)
    media = PlayerMedia(uri="library://track/1", title="Buena", duration=198, queue_item_id="q1")

    with patch.object(DLNAPlayer, "update_state"):
        await player.play_media(media)

    device.async_set_next_transport_uri.assert_not_awaited()
    device.async_play.assert_awaited_once()
