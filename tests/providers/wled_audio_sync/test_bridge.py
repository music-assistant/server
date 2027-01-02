"""Tests for the WLED sync-zone bridge."""

from __future__ import annotations

import struct
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
import pytest
from aiosendspin.server.roles.visualizer.features import ExtractedFrame

from music_assistant.providers.wled_audio_sync.bridge import WledBridge
from music_assistant.providers.wled_audio_sync.constants import SPECTRUM_BINS, ScalingMode


def _make_bridge(source_ip: str | None = None) -> tuple[WledBridge, Mock, Mock]:
    call_later = Mock(return_value=Mock())
    mass = SimpleNamespace(
        loop=SimpleNamespace(call_later=call_later, create_datagram_endpoint=AsyncMock()),
    )
    provider: Any = SimpleNamespace(mass=mass, logger=Mock())
    server = SimpleNamespace(
        clock=SimpleNamespace(now_us=lambda: 1_000_000),
        register_external_player=Mock(),
        get_client=Mock(return_value=None),
        remove_client=AsyncMock(),
    )
    sendspin_provider: Any = SimpleNamespace(server_api=server, register_bridge_player_type=Mock())
    bridge = WledBridge(
        provider,
        sendspin_provider,
        11988,
        gain_db=0.0,
        scaling_mode=ScalingMode.LINEAR,
        latency_ms=0,
        source_ip=source_ip,
    )
    return bridge, call_later, server.remove_client


def _frame(
    timestamp_us: int, loudness: int = 40000, peak: int | None = None, spectrum: int = 1000
) -> ExtractedFrame:
    return ExtractedFrame(
        timestamp_us=timestamp_us,
        loudness=loudness,
        spectrum=np.array([spectrum] * SPECTRUM_BINS),
        f_peak_freq=440,
        f_peak_amp=5000,
        peak=peak,
    )


async def test_start_opens_transport_before_registering_client() -> None:
    """The UDP transport opens first, so a failure leaves no Sendspin client behind."""
    bridge, _, _ = _make_bridge()
    cast("Any", bridge.mass.loop).create_datagram_endpoint.side_effect = OSError("bind failed")
    with pytest.raises(OSError, match="bind failed"):
        await bridge.start()
    cast("Any", bridge.sendspin_provider).register_bridge_player_type.assert_not_called()


@pytest.mark.parametrize(
    ("source_ip", "local_addr"), [(None, None), ("192.168.1.5", ("192.168.1.5", 0))]
)
async def test_start_binds_to_the_source_ip(
    source_ip: str | None, local_addr: tuple[str, int] | None
) -> None:
    """A source IP pins the sending interface, without one the OS picks it."""
    bridge, _, _ = _make_bridge(source_ip)
    create_endpoint = cast("Any", bridge.mass.loop).create_datagram_endpoint
    create_endpoint.return_value = (Mock(), Mock())
    with patch.object(bridge, "register_client"):
        await bridge.start()
    assert create_endpoint.await_args.kwargs == {
        "local_addr": local_addr,
        "remote_addr": ("239.0.0.1", 11988),
    }


async def test_stop_removes_client_and_closes_transport() -> None:
    """Stopping unregisters from Sendspin and closes the socket."""
    bridge, _, remove_client = _make_bridge()
    transport = Mock()
    bridge._transport = transport
    bridge._sendspin_client = Mock(client_id="wled-zone-11988")
    await bridge.stop()
    remove_client.assert_awaited_once_with("wled-zone-11988")
    transport.close.assert_called_once()


async def test_stop_sends_silence_before_closing_transport() -> None:
    """WLED keeps the last values it received, so stopping zeroes them first."""
    bridge, _, _ = _make_bridge()
    transport = Mock()
    transport.is_closing.return_value = False
    bridge._transport = transport
    bridge._latest_loudness = 40000
    await bridge.stop()
    packet = transport.sendto.call_args.args[0]
    assert packet[8:16] == bytes(8)
    assert packet[18:34] == bytes(16)
    assert transport.method_calls[-1] == ("close", (), {})


def test_stream_end_sends_silence() -> None:
    """Ending a stream leaves the lights at silence rather than the last frame."""
    bridge, _, _ = _make_bridge()
    transport = Mock()
    transport.is_closing.return_value = False
    bridge._transport = transport
    bridge._on_stream_start()
    bridge._latest_loudness = 40000
    bridge._on_stream_end()
    packet = transport.sendto.call_args.args[0]
    assert packet[8:16] == bytes(8)
    assert packet[18:34] == bytes(16)


def test_frames_are_only_queued_while_streaming() -> None:
    """Frames outside a stream are ignored."""
    bridge, _, _ = _make_bridge()
    bridge._on_frame(_frame(0))
    assert not bridge._pending_frames
    bridge._on_stream_start()
    bridge._on_frame(_frame(0))
    assert len(bridge._pending_frames) == 1


def test_render_only_promotes_due_frames_and_sends_packet() -> None:
    """A frame becomes sendable once the playhead reaches it, and not before."""
    bridge, call_later, _ = _make_bridge()
    transport = Mock()
    bridge._transport = transport
    bridge._on_stream_start()
    bridge._on_frame(_frame(500_000, peak=255))
    bridge._on_frame(_frame(2_000_000, loudness=60000))
    bridge._render_tick()
    assert bridge._latest_loudness == 40000
    assert len(bridge._pending_frames) == 1
    (packet,) = transport.sendto.call_args.args
    assert len(packet) == 44
    assert struct.unpack_from("<B", packet, 16)[0] == 1
    bridge._render_tick()
    assert struct.unpack_from("<B", transport.sendto.call_args.args[0], 16)[0] == 0
    assert call_later.call_count >= 2


def test_render_drops_features_once_frames_stop() -> None:
    """A stream that stops delivering frames without ending leaves the lights at silence."""
    bridge, _, _ = _make_bridge()
    transport = Mock()
    transport.is_closing.return_value = False
    bridge._transport = transport
    server = cast("Any", bridge.sendspin_server)
    bridge._on_stream_start()
    bridge._on_frame(_frame(900_000))
    bridge._render_tick()
    assert transport.sendto.call_args.args[0][8:16] != bytes(8)
    # Within the limit the last values still count as current audio.
    server.clock = SimpleNamespace(now_us=lambda: 2_500_000)
    bridge._render_tick()
    assert transport.sendto.call_args.args[0][8:16] != bytes(8)
    server.clock = SimpleNamespace(now_us=lambda: 3_500_000)
    bridge._render_tick()
    packet = transport.sendto.call_args.args[0]
    assert packet[8:16] == bytes(8)
    assert packet[18:34] == bytes(16)
    # Nothing more is sent while the lights are at silence.
    transport.sendto.reset_mock()
    bridge._render_tick()
    transport.sendto.assert_not_called()
    # Frames that come again are sent again.
    bridge._on_frame(_frame(3_500_000))
    bridge._render_tick()
    assert transport.sendto.call_args.args[0][8:16] != bytes(8)


def test_render_keeps_features_while_frames_are_queued() -> None:
    """A gap before a queued frame is not treated as frames having stopped."""
    bridge, _, _ = _make_bridge()
    transport = Mock()
    transport.is_closing.return_value = False
    bridge._transport = transport
    server = cast("Any", bridge.sendspin_server)
    bridge._on_stream_start()
    bridge._on_frame(_frame(900_000))
    bridge._on_frame(_frame(9_000_000))
    server.clock = SimpleNamespace(now_us=lambda: 3_500_000)
    bridge._render_tick()
    assert bridge._latest_loudness == 40000
    assert len(bridge._pending_frames) == 1


def test_spectrum_is_smoothed_after_the_first_frame() -> None:
    """The first frame is taken as is, later frames only move the spectrum part way."""
    bridge, _, _ = _make_bridge()
    bridge._on_stream_start()
    bridge._on_frame(_frame(100_000, spectrum=30000))
    bridge._on_frame(_frame(200_000, spectrum=0))
    bridge._drain_pending(100_000)
    assert bridge._latest_spectrum == [30000] * SPECTRUM_BINS
    bridge._drain_pending(200_000)
    assert bridge._latest_spectrum is not None
    assert 0 < bridge._latest_spectrum[0] < 30000


def test_smoothed_spectrum_returns_to_silence() -> None:
    """Silent frames after loud ones bring every band back to exactly zero."""
    bridge, _, _ = _make_bridge()
    bridge._on_stream_start()
    bridge._on_frame(_frame(0, spectrum=65535))
    for i in range(1, 60):
        bridge._on_frame(_frame(i * 25_000, spectrum=0))
    bridge._drain_pending(60 * 25_000)
    assert bridge._latest_spectrum == [0] * SPECTRUM_BINS


def test_seek_and_stream_end_reset_state() -> None:
    """Seeking drops queued features and sends silence; ending the stream stops the loop."""
    bridge, _, _ = _make_bridge()
    transport = Mock()
    transport.is_closing.return_value = False
    bridge._transport = transport
    bridge._on_stream_start()
    bridge._on_frame(_frame(1_000_000))
    bridge._on_frame(_frame(2_000_000))
    bridge._drain_pending(1_000_000)
    bridge._on_stream_clear()
    assert not bridge._pending_frames
    assert bridge._latest_loudness is None
    transport.sendto.assert_called_once()
    packet = transport.sendto.call_args.args[0]
    assert packet[8:16] == bytes(8)
    assert packet[18:34] == bytes(16)
    bridge._on_stream_end()
    assert not bridge._is_streaming
    assert bridge._render_handle is None


def test_update_settings() -> None:
    """Settings change in place."""
    bridge, _, _ = _make_bridge()
    bridge.update_settings(250, 3.0, ScalingMode.LOGARITHMIC)
    assert bridge._latency_us == 250_000
    assert bridge._gain_db == 3.0
    assert bridge._scaling_mode is ScalingMode.LOGARITHMIC
