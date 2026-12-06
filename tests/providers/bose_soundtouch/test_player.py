"""Tests for the Bose SoundTouch player."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from music_assistant_models.config_entries import PlayerConfig
from music_assistant_models.enums import MediaType, PlaybackState, PlayerFeature

from music_assistant.models.player import Player, PlayerMedia
from music_assistant.providers.bose_soundtouch.client.schema.enums import PlayStatus, SourceStatus
from music_assistant.providers.bose_soundtouch.client.schema.models import (
    ContentItem,
    Info,
    NowPlaying,
    Source,
    Sources,
)
from music_assistant.providers.bose_soundtouch.player import BoseSoundTouchPlayer
from tests.common import MockProvider, mock_player_mass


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
    queue = MagicMock(current_item=MagicMock())
    protocol.mass.player_queues.get = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda queue_id: queue if queue_id == player.player_id else None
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
    queue = MagicMock(current_item=MagicMock())
    protocol.mass.player_queues.get = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda queue_id: queue if queue_id == player.player_id else None
    )
    stream_url = f"http://mass.local:8097/single/session_a/{player.player_id}/item_a/kitchen.mp3"
    protocol.mass.streams.resolve_stream_url = AsyncMock(  # type: ignore[method-assign]
        return_value=stream_url
    )
    # the position of what played before
    protocol._attr_elapsed_time = 120.0
    media = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        source_id=player.player_id,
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
    assert protocol.current_media.source_id == player.player_id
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
