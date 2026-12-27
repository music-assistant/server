"""Tests for sending track lyrics to the Music Assistant Cast receiver app."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import Track
from music_assistant_models.player import PlayerMedia

from music_assistant.providers.chromecast.constants import (
    APP_MEDIA_RECEIVER,
    DASHBOARD_NAMESPACE,
    MASS_APP_ID,
    MAX_CAST_LYRICS_BYTES,
)
from music_assistant.providers.chromecast.player import ChromecastPlayer, _cast_lyrics_payload

TRACK_URI = "library://track/1"


def _track() -> Track:
    return Track(item_id="1", provider="library", name="Song", provider_mappings=set())


def _media(**overrides: Any) -> PlayerMedia:
    values: dict[str, Any] = {
        "uri": TRACK_URI,
        "media_type": MediaType.TRACK,
        "title": "Song",
        "duration": 200,
        "source_id": "queue1",
        "queue_item_id": "item1",
    }
    values.update(overrides)
    return PlayerMedia(**values)


def _fake_player() -> Any:
    """Build a Cast player on mocked collaborators, without a live Chromecast."""
    fake = cast("Any", ChromecastPlayer.__new__(ChromecastPlayer))
    fake.mass = MagicMock()
    fake.logger = MagicMock()
    fake._attr_name = "Kitchen display"
    fake._protocol_id = "cast-1"
    fake._lyrics_key = None
    fake._lyrics_task_id = "cast_lyrics_cast-1"
    fake.cc = MagicMock()
    fake.cc.app_id = MASS_APP_ID
    fake.cc.socket_client.app_namespaces = {DASHBOARD_NAMESPACE}
    fake.cc.socket_client.send_app_message = MagicMock()
    fake.mass.metadata.get_track_lyrics = AsyncMock()
    fake.mass.music.get_item_by_uri = AsyncMock()
    return fake


async def test_request_cast_lyrics_runs_once_per_track() -> None:
    """The lyrics of a track are looked up once, in a replacing background task."""
    fake = _fake_player()

    fake._request_cast_lyrics(_media())

    fake.mass.create_task.assert_called_once()
    args, kwargs = fake.mass.create_task.call_args
    assert inspect.iscoroutine(args[0])  # the unstarted _send_cast_lyrics coroutine
    args[0].close()
    assert kwargs["task_id"] == "cast_lyrics_cast-1"
    assert kwargs["abort_existing"] is True
    assert kwargs["task_name"] == "cast_lyrics_cast-1"

    fake._request_cast_lyrics(_media())
    fake.mass.create_task.assert_called_once()


async def test_request_cast_lyrics_sends_again_for_another_track() -> None:
    """A queue item change requests the lyrics of the new track."""
    fake = _fake_player()
    fake._request_cast_lyrics(_media())
    fake.mass.create_task.call_args[0][0].close()

    fake._request_cast_lyrics(_media(queue_item_id="item2"))

    assert fake.mass.create_task.call_count == 2
    fake.mass.create_task.call_args[0][0].close()


async def test_request_cast_lyrics_skips_other_receivers_and_flow_stream() -> None:
    """Only the MA receiver showing a track gets lyrics; flow streams are skipped."""
    fake = _fake_player()
    fake.cc.app_id = APP_MEDIA_RECEIVER
    fake._request_cast_lyrics(_media())
    fake.cc.app_id = MASS_APP_ID
    fake._request_cast_lyrics(_media(media_type=MediaType.FLOW_STREAM))
    fake._request_cast_lyrics(_media(uri=""))
    fake.mass.create_task.assert_not_called()


async def test_send_cast_lyrics_sends_the_queue_track_lyrics() -> None:
    """Synchronized lyrics of the queue item are sent to the receiver namespace."""
    fake = _fake_player()
    track = _track()
    fake.mass.player_queues.get_item.return_value = MagicMock(media_item=track)
    fake.mass.metadata.get_track_lyrics.return_value = ("plain", "[00:01.00]line")
    media = _media()

    await fake._send_cast_lyrics(media, "queue1:item1")

    fake.mass.player_queues.get_item.assert_called_once_with("queue1", "item1")
    fake.mass.metadata.get_track_lyrics.assert_awaited_once_with(track)
    fake.mass.music.get_item_by_uri.assert_not_awaited()
    fake.cc.socket_client.send_app_message.assert_called_once_with(
        DASHBOARD_NAMESPACE,
        {
            "type": "lyrics",
            "key": "queue1:item1",
            "uri": TRACK_URI,
            "lrc": "[00:01.00]line",
            "plain": "",
        },
    )


async def test_send_cast_lyrics_sends_plain_lyrics_without_lrc() -> None:
    """Plain lyrics are sent when no synchronized lyrics exist."""
    fake = _fake_player()
    fake.mass.player_queues.get_item.return_value = MagicMock(media_item=_track())
    fake.mass.metadata.get_track_lyrics.return_value = ("Untimed lyrics", None)

    await fake._send_cast_lyrics(_media(), "queue1:item1")

    payload = fake.cc.socket_client.send_app_message.call_args[0][1]
    assert payload["lrc"] == ""
    assert payload["plain"] == "Untimed lyrics"


async def test_send_cast_lyrics_sends_empty_message_when_no_lyrics() -> None:
    """An empty lyrics message clears the overlay of the previous track."""
    fake = _fake_player()
    fake.mass.player_queues.get_item.return_value = MagicMock(media_item=_track())
    fake.mass.metadata.get_track_lyrics.return_value = (None, None)

    await fake._send_cast_lyrics(_media(), "queue1:item1")

    payload = fake.cc.socket_client.send_app_message.call_args[0][1]
    assert payload["lrc"] == ""
    assert payload["plain"] == ""


async def test_send_cast_lyrics_resolves_the_track_by_uri_without_queue_item() -> None:
    """Without a queue item the track is resolved from the media URI."""
    fake = _fake_player()
    track = _track()
    fake.mass.music.get_item_by_uri.return_value = track
    fake.mass.metadata.get_track_lyrics.return_value = (None, "[00:01.00]line")
    media = _media(uri="provider://track/1", source_id=None, queue_item_id=None)

    await fake._send_cast_lyrics(media, "provider://track/1")

    fake.mass.music.get_item_by_uri.assert_awaited_once_with("provider://track/1")
    fake.mass.metadata.get_track_lyrics.assert_awaited_once_with(track)
    fake.cc.socket_client.send_app_message.assert_called_once()


async def test_send_cast_lyrics_sends_empty_message_when_track_is_unknown() -> None:
    """A non-track or unresolvable media still clears the previous lyrics."""
    fake = _fake_player()
    fake.mass.music.get_item_by_uri.side_effect = Exception("not found")

    await fake._send_cast_lyrics(_media(uri="radio://station"), "radio://station")

    fake.mass.metadata.get_track_lyrics.assert_not_awaited()
    payload = fake.cc.socket_client.send_app_message.call_args[0][1]
    assert payload["lrc"] == ""
    assert payload["plain"] == ""


async def test_send_cast_lyrics_waits_for_the_receiver_namespace() -> None:
    """Lyrics are sent once the receiver app exposes its namespace."""
    fake = _fake_player()
    fake.cc.socket_client.app_namespaces = set()
    fake.mass.player_queues.get_item.return_value = MagicMock(media_item=_track())
    fake.mass.metadata.get_track_lyrics.return_value = (None, "[00:01.00]line")

    task = asyncio.create_task(fake._send_cast_lyrics(_media(), "queue1:item1"))
    await asyncio.sleep(0)
    fake.cc.socket_client.send_app_message.assert_not_called()

    fake.cc.socket_client.app_namespaces.add(DASHBOARD_NAMESPACE)
    await task

    fake.cc.socket_client.send_app_message.assert_called_once()


async def test_send_cast_lyrics_stops_when_another_app_takes_over() -> None:
    """Nothing is sent when the MA receiver app is replaced while waiting."""
    fake = _fake_player()
    fake.cc.socket_client.app_namespaces = set()

    task = asyncio.create_task(fake._send_cast_lyrics(_media(), "queue1:item1"))
    await asyncio.sleep(0)
    fake.cc.app_id = APP_MEDIA_RECEIVER
    await task

    fake.cc.socket_client.send_app_message.assert_not_called()


def test_cast_lyrics_payload_prefers_and_caps_synchronized_lyrics() -> None:
    """The payload keeps LRC lyrics and fits the Cast custom message size."""
    long_lrc = "é" * (MAX_CAST_LYRICS_BYTES + 100)

    payload = _cast_lyrics_payload(_media(), "queue1:item1", long_lrc, "plain")

    assert payload["type"] == "lyrics"
    assert payload["plain"] == ""
    assert len(payload["lrc"].encode("utf-8")) <= MAX_CAST_LYRICS_BYTES
    assert set(payload["lrc"]) == {"é"}


def test_cast_lyrics_payload_caps_plain_lyrics_and_trims() -> None:
    """Plain lyrics are only used without LRC and are capped and trimmed."""
    payload = _cast_lyrics_payload(_media(), "key", None, "  " + "a" * (MAX_CAST_LYRICS_BYTES + 5))

    assert payload["lrc"] == ""
    assert len(payload["plain"].encode("utf-8")) == MAX_CAST_LYRICS_BYTES
    assert payload["plain"].startswith("aaa")
