"""
Tests for how a Cast receiver seeks.

A seek in a track the receiver plays as a file goes to the receiver itself only for a Google
receiver that is no group: the Samsung Music Frame takes a seek just past what it holds as done
but plays on, and any member of a Cast group may be the one that fetches its audio.
"""

from __future__ import annotations

from typing import cast
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from pychromecast.const import CAST_TYPE_AUDIO, CAST_TYPE_CHROMECAST, CAST_TYPE_GROUP

from music_assistant.providers.chromecast.helpers import ChromecastInfo
from music_assistant.providers.chromecast.player import ChromecastPlayer


def _player(
    model_name: str, cast_type: str, manufacturer: str, *, supports_seek: bool = True
) -> ChromecastPlayer:
    """
    Build a Cast player for a device of the given model, with a connected client.

    :param model_name: Model name the device reports.
    :param cast_type: Cast type of the device (audio, cast or group).
    :param manufacturer: Manufacturer the device reports.
    :param supports_seek: Whether the media status of the receiver lists SEEK.
    """
    cast_info = ChromecastInfo(
        services=set(),
        uuid=uuid4(),
        model_name=model_name,
        friendly_name=model_name,
        host="10.0.0.10",
        port=8009,
        cast_type=cast_type,
        manufacturer=manufacturer,
    )
    player = ChromecastPlayer(MagicMock(domain="chromecast"), str(cast_info.uuid), cast_info)
    player.cc = MagicMock()
    player.cc.media_controller.status.supports_seek = supports_seek
    player.cc.media_controller.status.media_session_id = 7
    return player


@pytest.mark.parametrize(
    ("model_name", "cast_type", "manufacturer", "supports_seek", "expected"),
    [
        ("Google Nest Hub", CAST_TYPE_CHROMECAST, "Google Inc.", True, True),
        ("Chromecast Audio", CAST_TYPE_AUDIO, "Google Inc.", True, True),
        ("Chromecast Audio", CAST_TYPE_AUDIO, "Google Inc.", False, False),
        ("LS60D", CAST_TYPE_AUDIO, "Samsung", True, False),
        ("Google Cast Group", CAST_TYPE_GROUP, "Google Inc.", True, False),
    ],
    ids=["google-display", "google-audio", "google-no-seek", "other-brand", "cast-group"],
)
def test_can_seek_in_file(
    model_name: str, cast_type: str, manufacturer: str, supports_seek: bool, expected: bool
) -> None:
    """Only a Google receiver that is no group and lists SEEK seeks in its file by itself."""
    player = _player(model_name, cast_type, manufacturer, supports_seek=supports_seek)

    assert player.can_seek_in_file is expected
    assert player.audiobook_seek_timeouts == ((5.0, 20.0) if expected else None)


async def test_seek_keeps_the_playback_state() -> None:
    """A seek sends no resume state, so a paused receiver stays paused at the new position."""
    player = _player("Google Nest Hub", CAST_TYPE_CHROMECAST, "Google Inc.")
    media_controller = cast("MagicMock", player.cc).media_controller

    await player.seek(42)

    media_controller.send_message.assert_called_once_with(
        data={"type": "SEEK", "currentTime": 42, "mediaSessionId": 7}, inc_session_id=True
    )
    media_controller.seek.assert_not_called()
