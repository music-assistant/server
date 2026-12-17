"""
Tests for a Cast member of a universal group that another app takes over.

The device plays what took it over, so the group has to play on without it: the group is told
once, with the media it handed the device, and nothing is sent to the device.
"""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from pychromecast import IDLE_APP_ID

from music_assistant.models.player import PlayerMedia
from music_assistant.providers.chromecast.constants import (
    APP_MEDIA_RECEIVER,
    MASS_APP_ID,
    SENDSPIN_CAST_APP_ID,
)
from music_assistant.providers.chromecast.player import ChromecastPlayer
from tests.common import use_queue_id_binding
from tests.providers.chromecast.test_idle_volume_defer import _make_player
from tests.providers.chromecast.test_media_status_updates import _media_status

STREAM_BASE_URL = "http://192.168.1.10:8097"
GROUP_ID = "ugp_group"
FOREIGN_URL = "https://radio.example.com/live.mp3"
# app id, app name and loaded content of another app that has the device
FOREIGN_APP = ("3927FA74", "BubbleUPnP", FOREIGN_URL)
TAKEOVERS = {
    "app_without_media": ("3927FA74", "BubbleUPnP", ""),
    "app_with_media": FOREIGN_APP,
    "media_in_default_receiver": (APP_MEDIA_RECEIVER, "Default Media Receiver", FOREIGN_URL),
}


def _make_member() -> tuple[ChromecastPlayer, MagicMock]:
    """Return a Cast device running Music Assistant's app, and the protocol of a group that plays."""
    player = _make_player(MASS_APP_ID, defer_idle_volume=False)
    mass = cast("MagicMock", player.mass)
    use_queue_id_binding(mass.player_queues)
    mass.streams.base_url = STREAM_BASE_URL
    mass.streams.resolve_stream_url = AsyncMock(side_effect=lambda _protocol_id, media: media.uri)
    player._create_cc_media_item = MagicMock(return_value={})  # type: ignore[method-assign]
    player._launch_app = AsyncMock()  # type: ignore[method-assign]
    group_protocol = MagicMock()
    group_protocol.plays_shared_stream.return_value = True
    mass.players.get_player.side_effect = {GROUP_ID: MagicMock(own_protocol=group_protocol)}.get
    return player, group_protocol


def _group_stream_media(session_id: str = "ugp-session") -> PlayerMedia:
    """
    Return the media a universal group hands the device as one of its members.

    :param session_id: The session of the stream of the group.
    """
    return PlayerMedia(
        uri=f"{STREAM_BASE_URL}/ugp/ugp_protocol.mp3?player_id=cast_member",
        media_type=MediaType.FLOW_STREAM,
        title="Group",
        source_id=GROUP_ID,
        queue_session_id=session_id,
    )


def _report(player: ChromecastPlayer, app_id: str | None, app_name: str, content_id: str) -> None:
    """
    Let the receiver report the app it runs and the media status of what it plays.

    :param player: The Cast player.
    :param app_id: The id of the app the receiver runs.
    :param app_name: The name of that app.
    :param content_id: The content that app has loaded, empty for none.
    """
    client = cast("MagicMock", player.cc)
    client.app_id = app_id
    client.app_display_name = app_name
    player._handle_media_status(_media_status(playing=bool(content_id), content_id=content_id))


@pytest.mark.parametrize("takeover", TAKEOVERS.values(), ids=TAKEOVERS.keys())
async def test_another_app_lets_the_group_play_on_without_the_device(
    takeover: tuple[str, str, str],
) -> None:
    """The group is told once, with the media it handed over, and the device is sent nothing."""
    player, group_protocol = _make_member()
    media = _group_stream_media()
    await player.play_media(media)
    client = cast("MagicMock", player.cc)
    client.reset_mock()

    _report(player, *takeover)
    _report(player, *takeover)

    group_protocol.leave_shared_stream.assert_called_once_with(media)
    assert client.mock_calls == []
    cast("MagicMock", player.logger).info.assert_called_once()


@pytest.mark.parametrize(
    ("app_id", "app_name", "content_id"),
    [
        (MASS_APP_ID, "Music Assistant", f"{STREAM_BASE_URL}/ugp/ugp_protocol.mp3"),
        (APP_MEDIA_RECEIVER, "Default Media Receiver", f"{STREAM_BASE_URL}/ugp/ugp_protocol.mp3"),
        (SENDSPIN_CAST_APP_ID, "Sendspin", ""),
        (IDLE_APP_ID, "Backdrop", ""),
        (None, "", ""),
    ],
    ids=["own_app", "own_stream_in_default_receiver", "sendspin_app", "idle_screen", "no_app"],
)
async def test_the_device_stays_in_the_group_until_another_app_has_it(
    app_id: str | None, app_name: str, content_id: str
) -> None:
    """
    Music Assistant's own session, an idle device or no app at all is no takeover.

    :param app_id: The id of the app the receiver reports.
    :param app_name: The name of that app.
    :param content_id: The content the receiver reports, empty for none.
    """
    player, group_protocol = _make_member()
    media = _group_stream_media()
    await player.play_media(media)

    _report(player, app_id, app_name, content_id)

    group_protocol.leave_shared_stream.assert_not_called()

    _report(player, *FOREIGN_APP)

    group_protocol.leave_shared_stream.assert_called_once_with(media)


async def test_a_queue_that_plays_as_one_stream_is_left_alone() -> None:
    """A queue's flow stream carries a queue item, and is no stream of a group."""
    player, group_protocol = _make_member()
    await player.play_media(
        PlayerMedia(
            uri=f"{STREAM_BASE_URL}/flow/session/{GROUP_ID}/item.flac",
            media_type=MediaType.FLOW_STREAM,
            source_id=GROUP_ID,
            queue_item_id="item",
            queue_session_id="queue-session",
        )
    )

    _report(player, *FOREIGN_APP)

    group_protocol.leave_shared_stream.assert_not_called()


async def test_other_media_loaded_after_the_stream_of_a_group_forgets_it() -> None:
    """Once the device was handed other media, it no longer plays the stream of the group."""
    player, group_protocol = _make_member()
    await player.play_media(_group_stream_media())
    await player.play_media(
        PlayerMedia(
            uri=f"{STREAM_BASE_URL}/single/track.flac",
            media_type=MediaType.TRACK,
            source_id="queue",
            queue_item_id="item",
        )
    )

    _report(player, *FOREIGN_APP)

    group_protocol.leave_shared_stream.assert_not_called()


async def test_a_group_that_plays_without_the_device_is_left_alone() -> None:
    """A group that no longer plays the stream with the device is not told, nor is it logged."""
    player, group_protocol = _make_member()
    await player.play_media(_group_stream_media())
    group_protocol.plays_shared_stream.return_value = False

    _report(player, *FOREIGN_APP)

    group_protocol.leave_shared_stream.assert_not_called()
    cast("MagicMock", player.logger).info.assert_not_called()


async def test_the_app_the_device_is_taken_back_from_does_not_end_the_stream() -> None:
    """Statuses of the other app that arrive while Music Assistant's app starts change nothing."""
    player, group_protocol = _make_member()
    await player.play_media(_group_stream_media("earlier-session"))
    media = _group_stream_media()

    async def _launch_over_the_other_app() -> None:
        _report(player, *FOREIGN_APP)
        cast("MagicMock", player.cc).app_id = MASS_APP_ID

    player._launch_app = AsyncMock(side_effect=_launch_over_the_other_app)  # type: ignore[method-assign]
    await player.play_media(media)

    group_protocol.leave_shared_stream.assert_not_called()

    _report(player, *FOREIGN_APP)

    group_protocol.leave_shared_stream.assert_called_once_with(media)
