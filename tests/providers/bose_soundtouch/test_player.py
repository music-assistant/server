"""Tests for the Bose SoundTouch player."""

from __future__ import annotations

import time
from typing import cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.config_entries import PlayerConfig
from music_assistant_models.enums import MediaType, PlaybackState, PlayerFeature

from music_assistant.models.player import Player, PlayerMedia
from music_assistant.providers.bose_soundtouch.client.schema.enums import (
    Key,
    PlayStatus,
    SourceStatus,
)
from music_assistant.providers.bose_soundtouch.client.schema.models import (
    ContentItem,
    Info,
    NowPlaying,
    Source,
    Sources,
)
from music_assistant.providers.bose_soundtouch.helpers import extract_skip_error
from music_assistant.providers.bose_soundtouch.player import BoseSoundTouchPlayer
from tests.common import MockProvider, bind_queue_id, mock_player_mass


def _make_player() -> tuple[Player, BoseSoundTouchPlayer]:
    """Return a speaker attached to a player of its own, without contacting it."""
    mass = mock_player_mass()
    provider = MockProvider("bose_soundtouch", instance_id="bose_soundtouch_test", mass=mass)
    provider.get_setup_value = MagicMock(return_value=None)  # type: ignore[attr-defined]
    info = Info(device_id="AABBCCDDEEFF", name="Kitchen")
    protocol = BoseSoundTouchPlayer(
        provider,  # type: ignore[arg-type]
        "soundtouch_AABBCCDDEEFF",
        MagicMock(),
        info,
    )
    protocol.set_static_attributes(info)
    player_id = "pl_soundtouch"
    player = Player(
        mass,
        player_id,
        PlayerConfig(
            values={}, provider=provider.instance_id, player_id=player_id, default_name="Kitchen"
        ),
    )
    mass.players._players[player_id] = player
    mass.players._protocols[protocol.protocol_id] = protocol
    player.add_protocol(protocol, protocol.role)
    protocol.set_player(player)
    player.set_initialized()
    return player, protocol


def test_pause_withheld_while_music_assistant_streams() -> None:
    """Resuming a paused UPnP stream stalls on the speaker, so pause is only offered natively."""
    player, protocol = _make_player()
    queue_id = bind_queue_id(protocol.mass.player_queues, player.player_id)
    queue = MagicMock(current_item=MagicMock())
    protocol.mass.player_queues.get = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda id_: queue if id_ == queue_id else None
    )

    protocol._update_state_from_now_playing(
        NowPlaying(play_status=PlayStatus.PLAY_STATE, content_item=ContentItem(source="UPNP"))
    )
    assert PlayerFeature.PAUSE not in protocol._attr_supported_features
    assert protocol.active_source == protocol.protocol_id

    protocol._update_state_from_now_playing(
        NowPlaying(play_status=PlayStatus.PLAY_STATE, content_item=ContentItem(source="BLUETOOTH"))
    )
    assert PlayerFeature.PAUSE in protocol._attr_supported_features


async def test_music_assistant_stream_names_its_queue_item_from_the_start() -> None:
    """A started stream names the queue item it plays at position 0, until a native source."""
    player, protocol = _make_player()
    queue_id = bind_queue_id(protocol.mass.player_queues, player.player_id)
    queue = MagicMock(current_item=MagicMock())
    protocol.mass.player_queues.get = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda id_: queue if id_ == queue_id else None
    )
    stream_url = f"http://mass.local:8097/single/session_a/{queue_id}/item_a/kitchen.mp3"
    protocol.mass.streams.resolve_stream_url = AsyncMock(  # type: ignore[method-assign]
        return_value=stream_url
    )
    # the position of what played before
    protocol._attr_elapsed_time = 120.0
    media = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        source_id=queue_id,
        queue_item_id="item_a",
    )
    avt = MagicMock(stop=AsyncMock(), set_url=AsyncMock(), play=AsyncMock())

    with patch.object(BoseSoundTouchPlayer, "avt", new_callable=PropertyMock, return_value=avt):
        await protocol.play_media(media)
    protocol._update_state_from_now_playing(
        NowPlaying(play_status=PlayStatus.PLAY_STATE, content_item=ContentItem(source="UPNP"))
    )

    assert protocol.playback_state == PlaybackState.PLAYING
    assert protocol.current_media is not None
    assert protocol.current_media.uri == stream_url
    assert protocol.current_media.source_id == queue_id
    assert protocol.current_media.queue_item_id == "item_a"
    assert protocol.elapsed_time == 0

    protocol._update_state_from_now_playing(
        NowPlaying(
            play_status=PlayStatus.PLAY_STATE,
            track="Song",
            content_item=ContentItem(source="BLUETOOTH"),
        )
    )
    assert protocol.current_media is not None
    assert protocol.current_media.uri == "soundtouch://BLUETOOTH"


async def test_aux_and_the_product_inputs_are_marked_as_inputs() -> None:
    """AUX and the TV and HDMI inputs are inputs; Bluetooth and a music service are not."""
    _, protocol = _make_player()
    cast("MagicMock", protocol._client).get_sources = AsyncMock(
        return_value=Sources(
            sources=[
                Source(
                    source=source,
                    source_account=account,
                    source_name=name,
                    status=SourceStatus.READY,
                )
                for source, account, name in (
                    ("AUX", "AUX", "AUX IN"),
                    ("PRODUCT", "TV", "TV"),
                    ("PRODUCT", "HDMI_1", "HDMI 1"),
                    ("BLUETOOTH", None, "Bluetooth"),
                    ("SPOTIFY", "user1", "Spotify"),
                )
            ]
        )
    )

    await protocol._refresh_sources()

    assert {x.id: x.is_input for x in protocol._attr_source_list} == {
        "AUX:AUX": True,
        "PRODUCT:TV": True,
        "PRODUCT:HDMI_1": True,
        "BLUETOOTH": False,
        "SPOTIFY:user1": False,
    }


SKIP_NEXT_FAILED = (
    '<errorUpdate deviceID="8030DC7390C2"><error value="4301" name="QPLAY_SKIP_NEXT_FAILED" '
    'severity="Unknown">SkipNext failed.</error></errorUpdate>'
)
SKIP_PREV_FAILED = (
    '<errorUpdate deviceID="8030DC7390C2"><error value="4302" name="QPLAY_SKIP_PREV_FAILED" '
    'severity="Unknown">SkipPrev failed.</error></errorUpdate>'
)


def _now_playing(status: PlayStatus | None, source: str = "UPNP") -> NowPlaying:
    return NowPlaying(play_status=status, content_item=ContentItem(source=source))


def _streaming_protocol() -> tuple[Player, BoseSoundTouchPlayer, MagicMock, MagicMock]:
    """Return a speaker that renders the queue stream of its player, with its mocks."""
    player, protocol = _make_player()
    mass = cast("MagicMock", protocol.mass)
    client = cast("MagicMock", protocol._client)
    queue = MagicMock(current_item=MagicMock())
    mass.player_queues.get = MagicMock(
        side_effect=lambda queue_id: queue if queue_id == player.player_id else None
    )
    mass.players.cmd_next_track = AsyncMock()
    mass.players.cmd_previous_track = AsyncMock()
    client.press_key = AsyncMock()
    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PLAY_STATE))
    return player, protocol, mass, client


def _mock_avt(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    avt = MagicMock(stop=AsyncMock())
    monkeypatch.setattr(BoseSoundTouchPlayer, "avt", property(lambda _self: avt))
    return avt


def test_extract_skip_error() -> None:
    """A failed NEXT/PREV press on the remote is reported as an errorUpdate."""
    assert extract_skip_error(SKIP_NEXT_FAILED) == Key.NEXT_TRACK
    assert extract_skip_error(SKIP_PREV_FAILED) == Key.PREV_TRACK
    assert extract_skip_error('<userActivityUpdate deviceID="8030DC7390C2" />') is None
    assert (
        extract_skip_error(
            '<errorUpdate deviceID="8030DC7390C2"><error value="1005" name="OTHER" '
            'severity="Unknown">Other.</error></errorUpdate>'
        )
        is None
    )
    assert extract_skip_error("<errorUpdate>not xml") is None


@pytest.mark.parametrize(
    ("message", "command"),
    [(SKIP_NEXT_FAILED, "cmd_next_track"), (SKIP_PREV_FAILED, "cmd_previous_track")],
)
async def test_remote_skip_forwarded_to_player(message: str, command: str) -> None:
    """A NEXT/PREV press on the remote is sent to the player as a skip command."""
    player, protocol, mass, _ = _streaming_protocol()

    await protocol._handle_update_message(message)

    getattr(mass.players, command).assert_awaited_once_with(player.player_id)


async def test_remote_skip_ignored_for_native_source() -> None:
    """A skip failure while a native source plays is left to the speaker."""
    _, protocol, mass, _ = _streaming_protocol()
    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PLAY_STATE, "BLUETOOTH"))

    await protocol._handle_update_message(SKIP_NEXT_FAILED)

    mass.players.cmd_next_track.assert_not_awaited()


def test_invalid_source_after_forwarded_skip_keeps_state() -> None:
    """The speaker drops its source after a failed skip; that is not a stop."""
    _, protocol, _, _ = _streaming_protocol()
    protocol._skip_forwarded_at = time.monotonic()

    protocol._update_state_from_now_playing(_now_playing(None, "INVALID_SOURCE"))

    assert protocol._attr_playback_state == PlaybackState.PLAYING


async def test_stop_ends_music_assistant_stream_with_upnp_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The STOP key leaves the speaker paused on a dead stream, so a UPnP Stop is used."""
    avt = _mock_avt(monkeypatch)
    _, protocol, _, client = _streaming_protocol()

    await protocol.stop()

    avt.stop.assert_awaited_once()
    client.press_key.assert_not_awaited()
    assert protocol._attr_playback_state == PlaybackState.IDLE


async def test_stop_uses_key_for_native_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """A native source is stopped with the speaker's own STOP key."""
    avt = _mock_avt(monkeypatch)
    _, protocol, _, client = _streaming_protocol()
    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PLAY_STATE, "BLUETOOTH"))

    await protocol.stop()

    client.press_key.assert_awaited_once_with(Key.STOP)
    avt.stop.assert_not_awaited()
