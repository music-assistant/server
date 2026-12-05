"""Tests for the Bose SoundTouch player."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.config_entries import PlayerConfig
from music_assistant_models.enums import MediaType, PlaybackState, PlayerFeature

from music_assistant.models.player import Player, PlayerMedia
from music_assistant.providers.bose_soundtouch import player as player_module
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
    mass.player_queues.next = AsyncMock()
    mass.player_queues.previous = AsyncMock()
    mass.player_queues.resume = AsyncMock()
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
    ("message", "queue_method"), [(SKIP_NEXT_FAILED, "next"), (SKIP_PREV_FAILED, "previous")]
)
async def test_remote_skip_forwarded_to_queue(message: str, queue_method: str) -> None:
    """A NEXT/PREV press on the remote moves the queue of the player."""
    player, protocol, mass, _ = _streaming_protocol()

    await protocol._handle_update_message(message)

    getattr(mass.player_queues, queue_method).assert_awaited_once_with(player.player_id)


async def test_remote_skip_ignored_for_native_source() -> None:
    """A skip failure while a native source plays is left to the speaker."""
    _, protocol, mass, _ = _streaming_protocol()
    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PLAY_STATE, "BLUETOOTH"))

    await protocol._handle_update_message(SKIP_NEXT_FAILED)

    mass.player_queues.next.assert_not_awaited()


async def test_remote_skip_timeout_does_not_block_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queue that hangs on a forwarded skip is abandoned instead of stalling updates."""
    monkeypatch.setattr(player_module, "REMOTE_SKIP_TIMEOUT", 0.01)
    _, protocol, mass, _ = _streaming_protocol()
    mass.player_queues.next = AsyncMock(side_effect=lambda _queue_id: asyncio.sleep(1))

    await protocol._handle_update_message(SKIP_NEXT_FAILED)

    mass.player_queues.next.assert_awaited_once()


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


async def test_play_resumes_queue_when_music_assistant_streams() -> None:
    """PLAY on a paused queue stream starts a new stream instead of unpausing the speaker."""
    player, protocol, mass, client = _streaming_protocol()
    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PAUSE_STATE))

    await protocol.play()

    mass.player_queues.resume.assert_awaited_once_with(player.player_id)
    client.press_key.assert_not_awaited()


async def test_play_after_own_stop_resumes_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a UPnP Stop the speaker reports INVALID_SOURCE; PLAY still resumes the queue."""
    _mock_avt(monkeypatch)
    player, protocol, mass, client = _streaming_protocol()
    await protocol.stop()
    protocol._update_state_from_now_playing(_now_playing(None, "INVALID_SOURCE"))

    await protocol.play()

    mass.player_queues.resume.assert_awaited_once_with(player.player_id)
    client.press_key.assert_not_awaited()


async def test_play_uses_key_for_native_source() -> None:
    """PLAY on a native source is sent to the speaker."""
    _, protocol, mass, client = _streaming_protocol()
    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PAUSE_STATE, "BLUETOOTH"))

    await protocol.play()

    client.press_key.assert_awaited_once_with(Key.PLAY)
    mass.player_queues.resume.assert_not_awaited()


def test_remote_play_after_pause_schedules_resume() -> None:
    """PLAY on the remote after a pause schedules a queue restart of the stream."""
    _, protocol, mass, _ = _streaming_protocol()
    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PAUSE_STATE))

    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PLAY_STATE))

    mass.call_later.assert_called_once()
    assert mass.call_later.call_args.args[1] == protocol._resume_after_remote_play


def test_play_right_after_own_command_is_not_a_remote_press() -> None:
    """State changes caused by our own commands do not trigger a restart."""
    _, protocol, mass, _ = _streaming_protocol()
    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PAUSE_STATE))
    protocol._last_command_at = time.monotonic()

    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PLAY_STATE))

    mass.call_later.assert_not_called()


async def test_resume_after_remote_play_restarts_queue() -> None:
    """When the remote PLAY settled, the queue starts a new stream at the position."""
    player, protocol, mass, client = _streaming_protocol()
    client.get_now_playing = AsyncMock(return_value=_now_playing(PlayStatus.PLAY_STATE))
    protocol._remote_play_at = time.monotonic()

    await protocol._resume_after_remote_play()

    mass.player_queues.resume.assert_awaited_once_with(player.player_id, fade_in=False)


async def test_resume_after_remote_play_ignores_flicker() -> None:
    """A single PAUSE press can flicker to PLAY; nothing restarts once it settled on pause."""
    _, protocol, mass, client = _streaming_protocol()
    client.get_now_playing = AsyncMock(return_value=_now_playing(PlayStatus.PAUSE_STATE))
    protocol._remote_play_at = time.monotonic()

    await protocol._resume_after_remote_play()

    mass.player_queues.resume.assert_not_awaited()


async def test_resume_after_remote_play_yields_to_own_command() -> None:
    """A stream restart of ours after the press already took care of it."""
    _, protocol, mass, client = _streaming_protocol()
    client.get_now_playing = AsyncMock(return_value=_now_playing(PlayStatus.PLAY_STATE))
    protocol._remote_play_at = time.monotonic() - 1
    protocol._last_command_at = time.monotonic()

    await protocol._resume_after_remote_play()

    mass.player_queues.resume.assert_not_awaited()


async def test_slow_stream_start_is_not_a_remote_press(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stream start that outlasts the settle time still counts as our own PLAY."""
    clock = [1000.0]
    monkeypatch.setattr(
        player_module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    )
    avt = _mock_avt(monkeypatch)
    avt.set_url = AsyncMock()
    avt.play = AsyncMock()
    _, protocol, mass, _ = _streaming_protocol()
    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PAUSE_STATE))

    async def _slow_resolve(*_args: object) -> str:
        clock[0] += 10
        return "http://music-assistant/stream"

    mass.streams.resolve_stream_url = AsyncMock(side_effect=_slow_resolve)

    await protocol.play_media(MagicMock())
    protocol._update_state_from_now_playing(_now_playing(PlayStatus.PLAY_STATE))

    assert all(
        call.args[1] != protocol._resume_after_remote_play
        for call in mass.call_later.call_args_list
    )


async def test_resume_after_remote_play_publishes_settled_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the remote PLAY settled back on pause, that state is still published."""
    _, protocol, mass, client = _streaming_protocol()
    client.get_now_playing = AsyncMock(return_value=_now_playing(PlayStatus.PAUSE_STATE))
    protocol._remote_play_at = time.monotonic()
    update_state = MagicMock()
    monkeypatch.setattr(protocol, "update_state", update_state)

    await protocol._resume_after_remote_play()

    update_state.assert_called()
    assert protocol._attr_playback_state == PlaybackState.PAUSED
    mass.player_queues.resume.assert_not_awaited()
