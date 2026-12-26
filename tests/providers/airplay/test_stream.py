"""Unit tests for the AirPlay stream CLI argument assembly."""

import asyncio
import errno
import logging
import os
import select
import threading
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import ContentType, MediaType, PlaybackState, RepeatMode
from music_assistant_models.errors import PlayerCommandFailed
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.player import PlayerMedia

from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)
from music_assistant.helpers.named_pipe import WRITE_POLL_INTERVAL_MS, AsyncNamedPipeWriter
from music_assistant.helpers.process import AsyncProcess
from music_assistant.helpers.timeline_clock import TimelineClock
from music_assistant.providers.airplay.constants import (
    AIRPLAY_ARTWORK_SIZE,
    AIRPLAY_JOIN_START_ACK_TIMEOUT_MS,
    AIRPLAY_QUEUED_VOLUME_COMMAND_S,
    AIRPLAY_START_ACK_TIMEOUT_MS,
    CONF_AIRPLAY_CREDENTIALS,
    CONF_BUFFER_DEPTH,
    CONF_ENCRYPTION,
    STREAMING_MODE_AP2_COMPAT,
    STREAMING_MODE_AP2_NTP,
    STREAMING_MODE_AP2_PTP,
    STREAMING_MODE_AUTO,
    STREAMING_MODE_RAOP,
    AirPlayRemoteCommand,
    ClockReadiness,
    StreamingProtocol,
)
from music_assistant.providers.airplay.helpers import RemoteControls
from music_assistant.providers.airplay.stream import AirPlayStream, CliError
from tests.common import use_queue_id_binding

START_UNIX_MS = 1_750_000_000_000
AP2_FEATURES = "0x4A7FDFD5,0x3C177FDE"
# status lines of a native stream to a receiver that lists ALAC and AAC
ROUTE_NATIVE = "[STATUS] route protocol=airplay2 flow=native timing=ptp buffered=0"
CAPABILITIES = (
    "[STATUS] capabilities requested={requested} realtime_formats=0x440000 realtime_known=1 "
    "buffered_formats=0x440000 buffered_known=1 aac_formats={aac_formats}"
)


def _make_cli_proc(*, quiesced: bool = True, calls: list[str] | None = None) -> MagicMock:
    """
    Build a mock cliairplay process that answers its awaited calls.

    :param quiesced: What holding stdin quiet reports about emptying the buffer.
    :param calls: Records "quiesce" as stdin is held, for ordering assertions.
    """

    @asynccontextmanager
    async def _stdin_quiesced(*_args: object) -> AsyncIterator[bool]:
        if calls is not None:
            calls.append("quiesce")
        yield quiesced

    return MagicMock(closed=False, stdin_quiesced=_stdin_quiesced)


def _make_player() -> MagicMock:
    """Build a mock AirPlay player with both discovery records present."""
    player = MagicMock()
    player.protocol_id = "apaabbccddeeff"
    player.player.player_id = "plplayera0001"
    player.display_name = "Player A"
    player.address = "192.168.1.50"
    player.protocol = StreamingProtocol.AIRPLAY2
    player.protocol_override = None
    player.volume_level = 40
    player.native_start_volume = None
    player.refresh_native_start_volume = AsyncMock()
    player.commanded_start_volume = MagicMock(return_value=None)
    player.device_info.mac_address = "AA:BB:CC:DD:EE:FF"
    player.device_info.ip_address = "192.168.1.50"
    player.device_info.manufacturer = "Acme, Inc."
    player.device_info.model = "Test1,1"
    player.logger = logging.getLogger("test.airplay.player")
    player.config.get_value = MagicMock(side_effect=lambda _key, default=None: default)
    player.settings = player.config
    player.device_password = None
    player.player.active_group = None
    player.streaming_mode = STREAMING_MODE_AUTO
    player.streaming_mode_options = [
        MagicMock(value=STREAMING_MODE_AUTO),
        MagicMock(value=STREAMING_MODE_AP2_NTP),
    ]
    player.synced_to = None
    player.group_members = []
    player.owner = player
    player.speakers = []
    # A real None: a stream only speaks for the player while it is the published
    # one, and a bare MagicMock reads as some other stream having taken over.
    player.stream = None

    airplay_info = MagicMock()
    airplay_info.port = 7000
    airplay_info.server = "playera.local."
    airplay_info.decoded_properties = {
        "features": "0x5A7FFFF7,0x1E",
        "flags": "0x4",
        "model": "Test1,1",
        "manufacturer": "Acme, Inc.",  # contains a space: must be skipped in --txt
    }
    player.airplay_discovery_info = airplay_info

    raop_info = MagicMock()
    raop_info.port = 5000
    raop_info.name = "AABBCCDDEEFF@Player A._raop._tcp.local."
    raop_info.decoded_properties = {"et": "0,4", "md": "0,1,2", "cn": "0,1"}
    player.raop_discovery_info = raop_info

    prov = MagicMock()
    prov.dacp_id = "ABCDEF0123456789"
    prov.ptp_daemon_ready = True
    prov.logger = logging.getLogger("test.airplay.prov")
    # auto-detected publish ip: reachable address of this host, but not the interface
    # the stream to this device leaves from - so it is never handed to the binary
    prov.mass.streams.publish_ip = "192.168.1.99"
    prov.mass.streams.get_source_ip = AsyncMock(return_value="192.168.1.5")
    prov.mass.streams.get_publish_ip = MagicMock(return_value=None)
    prov.mass.runtime_path = "/ma-runtime"
    prov.mass.timeline_clock = TimelineClock()
    use_queue_id_binding(prov.mass.player_queues)
    prov.get_protocol = lambda pid: prov.mass.players.get_protocol(pid)
    player.provider = prov
    return player


async def _build_args(player: MagicMock) -> list[str]:
    """Build the CLI args for the given player with the externals patched out."""
    stream = AirPlayStream(player)
    with patch(
        "music_assistant.providers.airplay.stream.get_cli_binary",
        return_value="/fake/cliairplay",
    ):
        return await stream._build_cli_args()


def _arg_value(args: list[str], flag: str) -> Any:
    """Return the value following the given flag in the argument list."""
    return args[args.index(flag) + 1]


def _acking_write_cli_command(
    stream: AirPlayStream, at_unix_ms: int | None = None
) -> Callable[[str], Coroutine[Any, Any, bool]]:
    """
    Build a ``_write_cli_command`` replacement that acks a START and a STOP like the binary.

    :param stream: The stream whose START and STOP commands are answered.
    :param at_unix_ms: Scheduled audible instant to report back; defaults to the
        commanded instant, i.e. the binary found it feasible.
    """

    async def write_command(command: str) -> bool:
        # A START or STOP nothing acks otherwise pays the real ack timeout in wall
        # clock; feeding the ack here leaves the wait for it already released.
        if "ACTION=START" in command:
            requested = int(command.split("START_UNIX_MS=")[1].split("\n", 1)[0])
            stream._handle_status_line(
                f"[STATUS] started requested_unix_ms={requested} "
                f"at_unix_ms={requested if at_unix_ms is None else at_unix_ms}"
            )
        elif "ACTION=STOP" in command:
            stream._handle_status_line("[STATUS] stopped")
        return True

    return write_command


@pytest.mark.asyncio
async def test_cli_args_default_auto() -> None:
    """Default (no protocol override) passes --protocol auto with the full mDNS TXT."""
    player = _make_player()
    args = await _build_args(player)

    assert _arg_value(args, "--protocol") == "auto"
    assert "--start-unix-ms" not in args
    # legacy timing args are gone
    assert "--ntpstart" not in args
    assert "--wait" not in args
    # AirPlay 2 service is the connection target when it may be used
    assert _arg_value(args, "--port") == "7000"
    assert _arg_value(args, "--name") == "Player A"
    assert _arg_value(args, "--hostname") == "playera.local."
    assert _arg_value(args, "--client-name") == "Music Assistant"
    assert _arg_value(args, "--client-app-id") == "io.music-assistant.mobile-client"
    # RAOP mDNS props still passed for the RAOP-based flows
    assert _arg_value(args, "--udn") == "AABBCCDDEEFF@Player A._raop._tcp.local."
    assert _arg_value(args, "--et") == "0,4"
    assert _arg_value(args, "--cn") == "0,1"
    # full TXT for route selection; pairs containing whitespace are skipped
    txt = _arg_value(args, "--txt")
    assert "features=0x5A7FFFF7,0x1E" in txt
    assert "flags=0x4" in txt
    assert "manufacturer" not in txt
    # default format
    assert _arg_value(args, "--samplerate") == "44100"
    assert _arg_value(args, "--bitdepth") == "16"
    clock = player.provider.mass.timeline_clock
    assert _arg_value(args, "--clock-offset-ns") == str(clock.offset_ns + clock.unix_offset_ns)
    assert _arg_value(args, "--clock-rate-ppb") == str(clock.rate_ppb)
    # no explicit latency override configured
    assert "--latency" not in args
    # PTP daemon is running: stream attaches to the shared clock
    assert "--ptp-shared" in args
    # networking: the interface the timing packets leave from is pinned
    assert _arg_value(args, "--if") == "192.168.1.5"
    assert "--publish-ip" not in args
    # the target is the only positional argument; PREPARE selects stdin
    assert args[-1] == "192.168.1.50"
    assert "-" not in args
    assert "--cmdpipe" in args


@pytest.mark.asyncio
async def test_cli_args_auto_publish_ip_is_never_advertised() -> None:
    """
    An auto-detected publish IP must not reach --publish-ip.

    The binary treats it as authoritative for the PTP timing-peer list, while the
    timing packets leave from the resolved --if interface. A peer list naming any
    other address makes the receiver discard our clock and play silence.
    """
    player = _make_player()
    player.provider.mass.streams.publish_ip = "10.45.0.20"

    args = await _build_args(player)

    assert _arg_value(args, "--if") == "192.168.1.5"
    assert "--publish-ip" not in args
    assert "10.45.0.20" not in args


@pytest.mark.asyncio
async def test_cli_args_configured_publish_ip_is_advertised() -> None:
    """An explicitly configured publish IP is a reachability statement and is passed on."""
    player = _make_player()
    player.provider.mass.streams.get_publish_ip = MagicMock(return_value="10.45.0.20")

    args = await _build_args(player)

    assert _arg_value(args, "--publish-ip") == "10.45.0.20"
    player.provider.mass.streams.get_publish_ip.assert_called_once_with("192.168.1.50")


@pytest.mark.asyncio
async def test_cli_args_publish_ip_omitted_when_it_matches_the_interface() -> None:
    """A publish IP identical to the bound interface adds nothing to the peer list."""
    player = _make_player()
    player.provider.mass.streams.get_publish_ip = MagicMock(return_value="192.168.1.5")

    args = await _build_args(player)

    assert _arg_value(args, "--if") == "192.168.1.5"
    assert "--publish-ip" not in args


@pytest.mark.asyncio
async def test_cli_args_no_interface_pin_leaves_routing_to_the_binary() -> None:
    """With no interface to pin, --if is dropped so the routing table decides."""
    player = _make_player()
    player.provider.mass.streams.get_source_ip = AsyncMock(return_value=None)

    args = await _build_args(player)

    assert "--if" not in args


@pytest.mark.asyncio
async def test_cli_args_log_the_pinned_interface(caplog: pytest.LogCaptureFixture) -> None:
    """The resolved interface is stated outright, so a user's log shows what it bound to."""
    player = _make_player()

    with caplog.at_level(logging.DEBUG):
        await _build_args(player)

    assert (
        "cliairplay network binding for player apaabbccddeeff: "
        "if=192.168.1.5 publish_ip=<not configured>" in caplog.text
    )


@pytest.mark.asyncio
async def test_cli_args_log_the_unpinned_interface_and_publish_ip(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unpinned interface and a configured publish IP are named for what they are."""
    player = _make_player()
    player.provider.mass.streams.get_source_ip = AsyncMock(return_value=None)
    player.provider.mass.streams.get_publish_ip = MagicMock(return_value="10.45.0.20")

    with caplog.at_level(logging.DEBUG):
        await _build_args(player)

    assert (
        "cliairplay network binding for player apaabbccddeeff: "
        "if=<all interfaces> publish_ip=10.45.0.20" in caplog.text
    )


@pytest.mark.asyncio
async def test_cli_args_raop_override() -> None:
    """A forced RAOP protocol targets the RAOP service and skips AP2-only args."""
    player = _make_player()
    player.protocol_override = StreamingProtocol.RAOP
    args = await _build_args(player)

    assert _arg_value(args, "--protocol") == "raop"
    assert _arg_value(args, "--port") == "5000"
    assert "--name" not in args
    assert "--hostname" not in args
    assert "--ptp-shared" not in args
    assert "--encrypt" in args


@pytest.mark.asyncio
async def test_cli_args_pass_the_device_password() -> None:
    """The password the player connects with is handed to the binary."""
    player = _make_player()
    player.device_password = "s3cret"

    args = await _build_args(player)

    assert _arg_value(args, "--password") == "s3cret"


@pytest.mark.asyncio
async def test_cli_args_raop_encryption_can_be_disabled() -> None:
    """The legacy encryption preference remains available for incompatible receivers."""
    player = _make_player()
    player.protocol_override = StreamingProtocol.RAOP
    player.config.get_value = MagicMock(
        side_effect=lambda key, default=None: False if key == CONF_ENCRYPTION else default
    )

    args = await _build_args(player)

    assert "--encrypt" not in args


@pytest.mark.asyncio
async def test_cli_args_no_ptp_shared_when_daemon_alive_but_not_ready() -> None:
    """
    A daemon that is merely alive must not get --ptp-shared.

    Liveness does not mean the daemon is serving: until it publishes its clock
    there is nothing to attach to, and a stream that asks anyway silently takes
    its own timing instead - drifting away from the members that got the clock.
    """
    player = _make_player()
    player.provider.ptp_daemon_running = True
    player.provider.ptp_daemon_ready = False
    args = await _build_args(player)
    assert "--ptp-shared" not in args


@pytest.mark.asyncio
async def test_cli_args_no_family_buffer_defaults() -> None:
    """
    Every device family stays on Automatic depth: no --latency by default.

    The LinkPlay generations that used to get a deepened realtime queue from
    the family table manage their own buffer on the buffered stream, so the
    table ships empty and only the per-player setting adds the argument.
    """
    player = _make_player()
    player.device_info.manufacturer = "Linkplay Technology Inc."
    args = await _build_args(player)
    assert "--latency" not in args
    assert "--ptp-shared" in args

    player = _make_player()
    player.device_info.manufacturer = "Edifier Inc"
    player.airplay_discovery_info.decoded_properties["fv"] = "p20.Linkplay.4.6.430230"
    args = await _build_args(player)
    assert "--latency" not in args

    player = _make_player()
    args = await _build_args(player)
    assert "--latency" not in args


@pytest.mark.asyncio
async def test_cli_args_buffer_depth_config_overrides_auto() -> None:
    """A configured buffer depth wins over the device-family default."""
    player = _make_player()
    player.device_info.manufacturer = "Linkplay Technology Inc."
    player.config.get_value = MagicMock(
        side_effect=lambda key, default=None: 1500 if key == CONF_BUFFER_DEPTH else default
    )
    args = await _build_args(player)
    assert _arg_value(args, "--latency") == "1500"


@pytest.mark.asyncio
async def test_cli_args_no_latency_override() -> None:
    """The playback lead/buffer is binary-managed; MA never passes --latency."""
    player = _make_player()
    args = await _build_args(player)
    assert "--latency" not in args


@pytest.mark.asyncio
async def test_cli_args_hires_pcm_format() -> None:
    """A 24-bit stream passes --bitdepth 24 while the pipe carries s32le samples."""
    player = _make_player()
    hires_format = AudioFormat(content_type=ContentType.PCM_S32LE, sample_rate=48000, bit_depth=24)
    stream = AirPlayStream(player, pcm_format=hires_format)
    with patch(
        "music_assistant.providers.airplay.stream.get_cli_binary",
        return_value="/fake/cliairplay",
    ):
        args = await stream._build_cli_args()

    assert _arg_value(args, "--samplerate") == "48000"
    assert _arg_value(args, "--bitdepth") == "24"
    # the ffmpeg pipe format must be the 32-bit container (binary truncates to 24)
    assert stream.pcm_format.content_type == ContentType.PCM_S32LE


@pytest.mark.asyncio
async def test_cli_args_raop_only_device() -> None:
    """True legacy RAOP uses the command pipe and has no positional audio source."""
    player = _make_player()
    player.airplay_discovery_info = None
    player.protocol = StreamingProtocol.RAOP
    args = await _build_args(player)

    assert _arg_value(args, "--protocol") == "auto"
    assert _arg_value(args, "--port") == "5000"
    assert "--txt" not in args
    assert "--name" not in args
    assert "--encrypt" in args
    assert "--cmdpipe" in args
    assert args[-1] == "192.168.1.50"
    assert "-" not in args


@pytest.mark.asyncio
async def test_cli_args_pass_advertised_metadata_capabilities() -> None:
    """The receiver's advertised metadata capabilities are passed on as-is."""
    player = _make_player()
    player.protocol = StreamingProtocol.RAOP
    player.raop_discovery_info.decoded_properties["md"] = "0,2"

    args = await _build_args(player)

    assert _arg_value(args, "--md") == "0,2"


@pytest.mark.asyncio
async def test_cli_args_raop_without_md_disables_metadata() -> None:
    """A legacy RAOP receiver that advertises no md gets no metadata pushed."""
    player = _make_player()
    player.airplay_discovery_info = None
    player.protocol = StreamingProtocol.RAOP
    del player.raop_discovery_info.decoded_properties["md"]

    args = await _build_args(player)

    assert _arg_value(args, "--md") == ""


@pytest.mark.asyncio
async def test_cli_args_airplay2_without_md_keeps_binary_default() -> None:
    """AirPlay 2 flows keep the binary's metadata default when md is not advertised."""
    player = _make_player()
    del player.raop_discovery_info.decoded_properties["md"]

    args = await _build_args(player)

    assert "--md" not in args


@pytest.mark.asyncio
async def test_cli_args_auto_raop_uses_raop_service_port() -> None:
    """Auto-selected legacy RAOP targets the RAOP service rather than the AP2 service."""
    player = _make_player()
    player.protocol = StreamingProtocol.RAOP
    player.airplay_discovery_info.decoded_properties["features"] = "0x0"

    args = await _build_args(player)

    assert _arg_value(args, "--protocol") == "auto"
    assert _arg_value(args, "--port") == "5000"
    assert "--name" not in args


@pytest.mark.asyncio
@pytest.mark.parametrize("discovered_port", [0, None])
async def test_cli_args_unresolved_discovery_port_falls_back_to_default(
    discovered_port: int | None,
) -> None:
    """An unresolved service port must not make the binary dial port 0."""
    player = _make_player()
    player.airplay_discovery_info.port = discovered_port
    player.raop_discovery_info.port = discovered_port

    args = await _build_args(player)
    assert _arg_value(args, "--port") == "7000"

    player.protocol = StreamingProtocol.RAOP
    player.airplay_discovery_info = None
    args = await _build_args(player)
    assert _arg_value(args, "--port") == "5000"


@pytest.mark.asyncio
async def test_cli_args_pass_raop_feature_fallback_to_auto_router() -> None:
    """AP2 bits advertised only on _raop.ft still reach the binary route resolver."""
    player = _make_player()
    player.airplay_discovery_info.decoded_properties.pop("features")
    player.raop_discovery_info.decoded_properties["ft"] = AP2_FEATURES

    args = await _build_args(player)

    assert _arg_value(args, "--protocol") == "auto"
    assert _arg_value(args, "--port") == "7000"
    assert f"ft={AP2_FEATURES}" in _arg_value(args, "--txt")


@pytest.mark.asyncio
async def test_cli_args_featureless_ap2_only_device_forces_airplay2() -> None:
    """An AP2-only receiver without feature bits cannot fall through to legacy RAOP."""
    player = _make_player()
    player.raop_discovery_info = None
    player.airplay_discovery_info.decoded_properties = {}

    args = await _build_args(player)

    assert _arg_value(args, "--protocol") == "airplay2"
    assert _arg_value(args, "--port") == "7000"


@pytest.mark.parametrize(
    ("line", "buffered"),
    [
        ("[STATUS] route protocol=airplay2 flow=native timing=ptp buffered=1", True),
        ("[STATUS] route protocol=airplay2 flow=native timing=ptp buffered=0", False),
        ("[STATUS] route protocol=raop flow=realtime timing=ntp buffered=1", False),
    ],
)
def test_parse_route_status_records_the_buffered_route(line: str, buffered: bool) -> None:
    """Only an AirPlay 2 stream on the buffered route counts as buffered."""
    stream = AirPlayStream(_make_player())
    stream._parse_route_status(line)
    assert stream.buffered_route is buffered


@pytest.mark.parametrize("codec", [ContentType.ALAC, ContentType.AAC])
async def test_cli_args_ask_for_aac_only(codec: ContentType) -> None:
    """The binary is asked for AAC when the player is to be sent it, and for nothing otherwise."""
    player = _make_player()
    player.stream_codec = codec

    args = await _build_args(player)

    if codec == ContentType.AAC:
        assert _arg_value(args, "--codec") == "aac"
    else:
        assert "--codec" not in args


def test_an_aac_stream_runs_on_the_buffered_route(caplog: pytest.LogCaptureFixture) -> None:
    """A stream the binary sends as AAC is buffered and named so, also after another route line."""
    player = _make_player()
    player.stream_codec = ContentType.AAC
    stream = AirPlayStream(player)
    stream.session = MagicMock()

    with caplog.at_level(logging.INFO):
        stream._parse_route_status(ROUTE_NATIVE)
        assert caplog.text == ""
        stream._parse_capabilities_status(
            CAPABILITIES.format(requested="0x400000", aac_formats="0x400000")
        )

    assert stream.output_codec == ContentType.AAC
    assert stream.buffered_route is True
    assert stream.active_route == "AirPlay 2 (buffered, PTP, AAC)"
    assert "Streaming to Player A via AirPlay 2 (buffered, PTP, AAC)" in caplog.text
    stream.session.publish_output_plan.assert_not_called()


@pytest.mark.parametrize(
    ("route", "capabilities", "expected_route"),
    [
        (
            ROUTE_NATIVE,
            CAPABILITIES.format(requested="0x40000", aac_formats="0x0"),
            "AirPlay 2 (native, PTP)",
        ),
        # the compatibility flow, which reports no formats at all
        (
            "[STATUS] route protocol=airplay2 flow=raop-compat timing=ntp buffered=0",
            "[STATUS] capabilities requested=0x0 realtime_formats=0x0 realtime_known=0 "
            "buffered_formats=0x0 buffered_known=0 aac_formats=0x0",
            "AirPlay 2 (raop-compat, NTP)",
        ),
    ],
    ids=["native", "compat"],
)
def test_a_receiver_that_is_not_sent_aac_gets_alac(
    route: str, capabilities: str, expected_route: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A stream the binary sends as ALAC although AAC was asked for reads as the ALAC it is."""
    player = _make_player()
    player.stream_codec = ContentType.AAC
    stream = AirPlayStream(player)
    stream.session = MagicMock()

    with caplog.at_level(logging.INFO):
        stream._parse_route_status(route)
        stream._parse_capabilities_status(capabilities)

    assert stream.output_codec == ContentType.ALAC
    assert stream.buffered_route is False
    assert f"Streaming to Player A via {expected_route}" in caplog.text
    # the playback details were published for AAC, before the receiver was connected
    stream.session.publish_output_plan.assert_called_once_with(player, stream, stream.session.media)


@pytest.mark.parametrize(
    ("known", "line", "streaming_mode", "expected"),
    [
        (
            None,
            CAPABILITIES.format(requested="0x40000", aac_formats="0x400000"),
            STREAMING_MODE_AUTO,
            True,
        ),
        # listed for the buffered stream, but the binary knows it does not play it
        (
            True,
            CAPABILITIES.format(requested="0x40000", aac_formats="0x0"),
            STREAMING_MODE_AUTO,
            False,
        ),
        # NTP timing the user forced takes no AAC, whatever the receiver takes
        (
            True,
            CAPABILITIES.format(requested="0x40000", aac_formats="0x0"),
            STREAMING_MODE_AP2_NTP,
            True,
        ),
        # the compatibility flow reports nothing about the receiver
        (
            True,
            "[STATUS] capabilities requested=0x0 realtime_formats=0x0 realtime_known=0 "
            "buffered_formats=0x0 buffered_known=0 aac_formats=0x0",
            STREAMING_MODE_AUTO,
            True,
        ),
    ],
    ids=["learned", "corrected", "ntp", "compat"],
)
def test_the_binary_tells_whether_a_receiver_can_be_sent_aac(
    known: bool | None, line: str, streaming_mode: str, expected: bool
) -> None:
    """A native stream of either codec corrects what discovery told about AAC."""
    player = _make_player()
    player.streaming_mode = streaming_mode
    player.aac_supported = known

    AirPlayStream(player)._parse_capabilities_status(line)

    assert player.aac_supported is expected


def test_ntp_fallback_clears_the_buffered_route() -> None:
    """A buffered request that ends up on NTP timing streams realtime."""
    stream = AirPlayStream(_make_player())
    stream._parse_route_status("[STATUS] route protocol=airplay2 flow=native timing=ptp buffered=1")
    stream._parse_clock_ready(
        "[STATUS] clock_ready mode=ntp state=ready streak_ms=0 exchanges=0 ready_in_ms=0 "
        "ready_at_unix_ms=0"
    )
    assert stream.buffered_route is False


@pytest.mark.parametrize(
    ("line", "expected_route"),
    [
        (
            "[STATUS] route protocol=airplay2 flow=realtime timing=ptp buffered=0",
            "AirPlay 2 (realtime, PTP)",
        ),
        # a buffered stream is named by its delivery, whatever flow it was requested as
        (
            "[STATUS] route protocol=airplay2 flow=realtime timing=ntp buffered=1",
            "AirPlay 2 (buffered, NTP)",
        ),
        (
            "[STATUS] route protocol=raop flow=realtime timing=ntp buffered=0",
            "RAOP",
        ),
    ],
    ids=["airplay2-realtime", "airplay2-buffered", "raop"],
)
def test_parse_route_status(
    line: str, expected_route: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The [STATUS] route line resolves the route this stream took and reports it."""
    player = _make_player()
    stream = AirPlayStream(player)

    with caplog.at_level(logging.INFO):
        stream._parse_route_status(line)

    assert stream.active_route == expected_route
    assert f"Streaming to Player A via {expected_route}" in caplog.text


@pytest.mark.asyncio
async def test_stdout_reader_dispatches_the_route_line() -> None:
    """The CLI stdout reader hands the [STATUS] route line to the route parser."""
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock()
    process.read = AsyncMock(
        side_effect=[
            b"[STATUS] route protocol=airplay2 flow=realtime timing=ptp buffered=0\n",
            b"",
        ]
    )
    stream._cli_proc = process

    await stream._stdout_reader()

    assert stream.active_route == "AirPlay 2 (realtime, PTP)"


def test_parse_latency_status() -> None:
    """The [STATUS] latency line is parsed into the stream's latency attributes."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._parse_latency_status(
        "[STATUS] latency lead_ms=1750 device_min_frames=11025 device_max_frames=88200 "
        "warm_lead_ms=1200"
    )
    assert stream.latency_lead_ms == 1750
    assert stream.device_min_frames == 11025
    assert stream.device_max_frames == 88200
    assert stream.warm_lead_ms == 1200


def test_parse_latency_status_reads_every_field_on_its_own() -> None:
    """One unusable value must not leave the fields after it stale from the last report."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._parse_latency_status(
        "[STATUS] latency lead_ms=1750 device_min_frames=11025 device_max_frames=88200 "
        "warm_lead_ms=1200"
    )

    stream._parse_latency_status(
        "[STATUS] latency lead_ms=900 device_min_frames=garbage device_max_frames=44100 "
        "warm_lead_ms=300"
    )

    assert stream.latency_lead_ms == 900
    assert stream.device_min_frames == 0  # unusable, so unreported
    assert stream.device_max_frames == 44100
    assert stream.warm_lead_ms == 300


def test_parse_latency_status_logs_the_warm_lead(caplog: pytest.LogCaptureFixture) -> None:
    """The warm lead drives every warm group anchor, so it belongs in the line."""
    stream = AirPlayStream(_make_player())

    with caplog.at_level(logging.DEBUG):
        stream._parse_latency_status(
            "[STATUS] latency lead_ms=1750 device_min_frames=11025 device_max_frames=88200 "
            "warm_lead_ms=1200"
        )

    assert "warm lead=1200ms" in caplog.text


@pytest.mark.parametrize(
    ("route", "latency", "queue_depth_ms", "expected_ms"),
    [
        # plain RAOP reports nothing: the standard buffer, plus what libraop sends ahead
        (None, None, 0, 2250),
        # the RAOP flow of AirPlay 2 reports its lead, and sends as much ahead of it
        (
            "protocol=airplay2 flow=raop-compat timing=ntp buffered=0",
            "lead_ms=1500 device_min_frames=11025 device_max_frames=88200 warm_lead_ms=0",
            0,
            1750,
        ),
        # a native realtime stream keeps the receiver's queue at its warm lead
        (
            "protocol=airplay2 flow=native timing=ptp buffered=0",
            "lead_ms=2000 device_min_frames=11025 device_max_frames=88200 warm_lead_ms=600",
            0,
            600,
        ),
        # a buffered stream reports no warm lead: it fills the buffer its receiver
        # reported, up to the margin
        (
            "protocol=airplay2 flow=native timing=ptp buffered=1",
            "lead_ms=2000 device_min_frames=11025 device_max_frames=132300 warm_lead_ms=0",
            0,
            2750,
        ),
        # that buffer also bounds a deeper queue that was asked for
        (
            "protocol=airplay2 flow=native timing=ptp buffered=1",
            "lead_ms=2000 device_min_frames=11025 device_max_frames=88200 warm_lead_ms=0",
            3000,
            1750,
        ),
        # without a reported buffer it fills the standard one
        (
            "protocol=airplay2 flow=native timing=ptp buffered=1",
            "lead_ms=2000 device_min_frames=0 device_max_frames=0 warm_lead_ms=0",
            0,
            1750,
        ),
        # or a deeper queue that was asked for
        (
            "protocol=airplay2 flow=native timing=ptp buffered=1",
            "lead_ms=2000 device_min_frames=0 device_max_frames=0 warm_lead_ms=0",
            2500,
            2500,
        ),
        # a shallower one leaves the standard buffer
        (
            "protocol=airplay2 flow=native timing=ptp buffered=1",
            "lead_ms=2000 device_min_frames=0 device_max_frames=0 warm_lead_ms=0",
            500,
            1750,
        ),
    ],
    ids=[
        "raop",
        "raop-compat",
        "realtime",
        "buffered",
        "buffered-deep-within-reported",
        "buffered-unreported",
        "buffered-unreported-deep",
        "buffered-unreported-shallow",
    ],
)
def test_delivery_lead_follows_the_route(
    route: str | None, latency: str | None, queue_depth_ms: int, expected_ms: int
) -> None:
    """How far ahead of the audible position audio is sent depends on the route of the stream."""
    stream = AirPlayStream(_make_player())
    stream._queue_depth_ms = queue_depth_ms
    if route is not None:
        stream._parse_route_status(f"[STATUS] route {route}")
    if latency is not None:
        stream._parse_latency_status(f"[STATUS] latency {latency}")

    assert stream.delivery_lead_ms == expected_ms


@pytest.mark.asyncio
async def test_delivery_lead_knows_the_queue_depth_the_binary_was_started_with() -> None:
    """A buffered stream reports no depth, so the one handed to the binary is what counts."""
    player = _make_player()
    player.config.get_value = MagicMock(
        side_effect=lambda key, default=None: 2500 if key == CONF_BUFFER_DEPTH else default
    )
    stream = AirPlayStream(player)
    with patch(
        "music_assistant.providers.airplay.stream.get_cli_binary",
        return_value="/fake/cliairplay",
    ):
        args = await stream._build_cli_args()
    assert _arg_value(args, "--latency") == "2500"
    assert stream.queue_depth_ms == 2500
    stream._parse_route_status("[STATUS] route protocol=airplay2 flow=native timing=ptp buffered=1")
    stream._parse_latency_status(
        "[STATUS] latency lead_ms=2000 device_min_frames=0 device_max_frames=0 warm_lead_ms=0"
    )

    assert stream.delivery_lead_ms == 2500


def test_audio_bytes_written_reads_what_the_process_was_handed() -> None:
    """The count is that of the running process, and zero before there is one."""
    stream = AirPlayStream(_make_player())
    assert stream.audio_bytes_written == 0

    stream._cli_proc = MagicMock(stdin_bytes_written=176_400)

    assert stream.audio_bytes_written == 176_400


def test_mrp_push_accepted_is_not_logged_at_info(caplog: pytest.LogCaptureFixture) -> None:
    """A push the device accepted is bookkeeping, not something to act on."""
    stream = AirPlayStream(_make_player())

    with caplog.at_level(logging.INFO):
        stream._parse_mrp_status("[STATUS] mrp path=command status=200")

    assert caplog.text == ""


@pytest.mark.parametrize("status", [302, 403, 500], ids=["redirect", "forbidden", "server-error"])
def test_mrp_push_rejection_is_reported(status: int, caplog: pytest.LogCaptureFixture) -> None:
    """Anything but a 2xx is the device not taking the push, so it is reported."""
    stream = AirPlayStream(_make_player())

    with caplog.at_level(logging.WARNING):
        stream._parse_mrp_status(f"[STATUS] mrp path=command status={status}")

    assert "Player A" in caplog.text
    assert str(status) in caplog.text


def test_mrp_artwork_rejection_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    """An artwork rejection carries no path= or status=, and must not read as a plain push."""
    stream = AirPlayStream(_make_player())

    with caplog.at_level(logging.WARNING):
        stream._parse_mrp_status(
            "[STATUS] mrp artwork=rejected reason=progressive_jpeg bytes=48123 "
            "width=512 height=512 precision=8 sof=0xc2 components=3 progressive=1 "
            "clear_status=200 staging_max_bytes=131072"
        )

    assert "rejected the now-playing artwork" in caplog.text
    assert "progressive_jpeg" in caplog.text
    assert "HTTP ?" not in caplog.text


def test_mrp_artwork_rejection_reaches_the_parser_from_the_stderr_reader(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The binary reports artwork on stderr, so the status dispatcher must route it."""
    stream = AirPlayStream(_make_player())

    with caplog.at_level(logging.WARNING):
        ends_the_loop = stream._handle_status_line(
            "[STATUS] mrp artwork=rejected reason=progressive_jpeg bytes=48123 "
            "width=512 height=512 precision=8 sof=0xc2 components=3 progressive=1 "
            "clear_status=200 staging_max_bytes=131072"
        )

    assert ends_the_loop is False
    assert "rejected the now-playing artwork" in caplog.text


def test_mrp_channel_status_is_not_read_as_an_http_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The data-channel line reports 0/1, which must not be warned about as a failed push."""
    stream = AirPlayStream(_make_player())

    with caplog.at_level(logging.WARNING):
        stream._parse_mrp_status("[STATUS] mrp path=channel status=0")

    assert caplog.text == ""


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # both tables published: the union is kept
        (
            "[STATUS] capabilities requested=0x80000 realtime_formats=0x40000 "
            "realtime_known=1 buffered_formats=0x80000 buffered_known=1",
            0xC0000,
        ),
        # the Apple TV publishes 24-bit for its buffered stream only
        (
            "[STATUS] capabilities requested=0x80000 realtime_formats=0x1440800 "
            "realtime_known=1 buffered_formats=0xe80000 buffered_known=1",
            0x1EC0800,
        ),
        # a table the device did not publish is ignored, even when non-zero
        (
            "[STATUS] capabilities requested=0x40000 realtime_formats=0x40000 "
            "realtime_known=1 buffered_formats=0x80000 buffered_known=0",
            0x40000,
        ),
        # RAOP-compat routes report nothing: the probed value survives
        (
            "[STATUS] capabilities requested=0x40000 realtime_formats=0x0 "
            "realtime_known=0 buffered_formats=0x0 buffered_known=0",
            0x1234,
        ),
        # a malformed mask is ignored rather than raising
        (
            "[STATUS] capabilities realtime_formats=nonsense realtime_known=1",
            0x1234,
        ),
    ],
)
def test_parse_capabilities_status(line: str, expected: int) -> None:
    """The [STATUS] capabilities line refreshes the formats the player advertises."""
    player = _make_player()
    player.advertised_audio_formats = 0x1234
    stream = AirPlayStream(player)

    stream._parse_capabilities_status(line)

    assert player.advertised_audio_formats == expected


@pytest.mark.parametrize(
    ("value", "command"),
    [
        ("play", AirPlayRemoteCommand.PLAY),
        ("pause", AirPlayRemoteCommand.PAUSE),
        ("play_pause", AirPlayRemoteCommand.PLAY_PAUSE),
        ("stop", AirPlayRemoteCommand.STOP),
        ("next", AirPlayRemoteCommand.NEXT),
        ("previous", AirPlayRemoteCommand.PREVIOUS),
    ],
)
def test_parse_remote_event(value: str, command: AirPlayRemoteCommand) -> None:
    """A normalized CLI remote event is dispatched against its own player."""
    player = _make_player()
    stream = AirPlayStream(player)

    stream._parse_remote_event(f"[EVENT] remote command={value}")

    player.provider.handle_remote_command.assert_called_once_with(player, command)


def test_parse_remote_event_rejects_unknown_command(caplog: pytest.LogCaptureFixture) -> None:
    """An unknown CLI remote event is reported and ignored."""
    player = _make_player()
    stream = AirPlayStream(player)

    with caplog.at_level(logging.WARNING):
        stream._parse_remote_event("[EVENT] remote command=unsupported")

    player.provider.handle_remote_command.assert_not_called()
    assert "Ignoring unknown cliairplay remote command: unsupported" in caplog.text


@pytest.mark.asyncio
async def test_stdout_reader_dispatches_remote_events_once() -> None:
    """The CLI stdout reader dispatches each normalized remote event exactly once."""
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock()
    with_arguments = (
        AirPlayRemoteCommand.SEEK,
        AirPlayRemoteCommand.SKIP,
        AirPlayRemoteCommand.SHUFFLE,
        AirPlayRemoteCommand.REPEAT,
    )
    commands = [c for c in AirPlayRemoteCommand if c not in with_arguments]
    output = "".join(f"[EVENT] remote command={command}\n" for command in commands)
    output += "[EVENT] remote command=seek position_ms=305525\n"
    output += "[EVENT] remote command=skip interval_ms=30000\n"
    output += "[EVENT] remote command=shuffle enabled=1\n"
    output += "[EVENT] remote command=repeat mode=all\n"
    process.read = AsyncMock(side_effect=[output.encode(), b""])
    stream._cli_proc = process

    await stream._stdout_reader()

    assert player.provider.handle_remote_command.call_args_list == [
        *(call(player, command) for command in commands),
        call(player, AirPlayRemoteCommand.SEEK, position_ms=305525),
        call(player, AirPlayRemoteCommand.SKIP, interval_ms=30000),
        call(player, AirPlayRemoteCommand.SHUFFLE, shuffle_enabled=True),
        call(player, AirPlayRemoteCommand.REPEAT, repeat_mode=RepeatMode.ALL),
    ]


async def _connect_within_a_user_command(
    player: MagicMock, stream: AirPlayStream, stdout: bytes = b""
) -> None:
    """
    Connect the stream within the command of a user and run its readers until the process exits.

    :param player: The player the stream is for.
    :param stream: The stream to connect.
    :param stdout: What the process writes to stdout before it exits.
    """
    process = MagicMock(closed=False, start=AsyncMock())
    process.read = AsyncMock(side_effect=[stdout, b""])
    readers: list[asyncio.Task[None]] = []

    def create_task(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        # a real task, which keeps the context it is created in as the tasks of the server do
        readers.append(task := asyncio.create_task(coro))
        return task

    player.provider.mass.create_task.side_effect = create_task
    with (
        patch.object(stream, "_build_cli_args", new_callable=AsyncMock, return_value=["binary"]),
        patch("music_assistant.providers.airplay.stream.AsyncProcess", return_value=process),
        patch.object(stream.commands_pipe, "create", new_callable=AsyncMock),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
    ):
        with user_auth_context(User(user_id="user-a", username="a", role=UserRole.USER)):
            await stream.connect()
        await asyncio.gather(*readers)


@pytest.mark.asyncio
async def test_a_remote_command_does_not_carry_the_user_who_started_the_stream() -> None:
    """A command the receiver sends is handled as the server, not as the user who played to it."""
    player = _make_player()
    stream = AirPlayStream(player)
    senders: list[User | None] = []

    def handle_remote_command(*_args: Any) -> None:
        senders.append(get_current_user())

    player.provider.handle_remote_command.side_effect = handle_remote_command

    await _connect_within_a_user_command(player, stream, b"[EVENT] remote command=pause\n")

    assert senders == [None]


@pytest.mark.parametrize("interval_ms", [30000, -30000])
def test_parse_remote_skip(interval_ms: int) -> None:
    """A skip asked of the receiver is dispatched with its distance, negative for a skip back."""
    player = _make_player()
    stream = AirPlayStream(player)

    stream._parse_remote_event(f"[EVENT] remote command=skip interval_ms={interval_ms}")

    player.provider.handle_remote_command.assert_called_once_with(
        player, AirPlayRemoteCommand.SKIP, interval_ms=interval_ms
    )


@pytest.mark.parametrize("arguments", ["", " interval_ms=x", " interval_ms=0"])
def test_parse_remote_skip_without_an_interval_is_ignored(
    arguments: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A skip reported without a usable interval is ignored with a warning."""
    player = _make_player()
    stream = AirPlayStream(player)

    with caplog.at_level(logging.WARNING):
        stream._parse_remote_event(f"[EVENT] remote command=skip{arguments}")

    player.provider.handle_remote_command.assert_not_called()
    assert "Ignoring a remote skip without an interval" in caplog.text


def test_a_repeated_remote_skip_is_dispatched_each_time() -> None:
    """Two skips of the same length are two commands, however close together."""
    player = _make_player()
    stream = AirPlayStream(player)

    for _ in range(2):
        stream._parse_remote_event("[EVENT] remote command=skip interval_ms=30000")

    assert player.provider.handle_remote_command.call_args_list == [
        call(player, AirPlayRemoteCommand.SKIP, interval_ms=30000),
        call(player, AirPlayRemoteCommand.SKIP, interval_ms=30000),
    ]


@pytest.mark.parametrize("position_ms", [305525, 0])
def test_parse_remote_seek(position_ms: int) -> None:
    """A scrub on the receiver is dispatched with the position it goes to."""
    player = _make_player()
    stream = AirPlayStream(player)

    stream._parse_remote_event(f"[EVENT] remote command=seek position_ms={position_ms}")

    player.provider.handle_remote_command.assert_called_once_with(
        player, AirPlayRemoteCommand.SEEK, position_ms=position_ms
    )


@pytest.mark.parametrize("arguments", ["", " position_ms=x"])
def test_parse_remote_seek_without_a_position_is_ignored(
    arguments: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A seek reported without a usable position is ignored with a warning."""
    player = _make_player()
    stream = AirPlayStream(player)

    with caplog.at_level(logging.WARNING):
        stream._parse_remote_event(f"[EVENT] remote command=seek{arguments}")

    player.provider.handle_remote_command.assert_not_called()
    assert "Ignoring a remote seek without a position" in caplog.text


def test_a_repeated_remote_seek_is_dispatched_once() -> None:
    """A seek the receiver repeats is honored once, a seek to another position again."""
    player = _make_player()
    stream = AirPlayStream(player)

    for position_ms in (305525, 305525, 120000):
        stream._parse_remote_event(f"[EVENT] remote command=seek position_ms={position_ms}")

    assert player.provider.handle_remote_command.call_args_list == [
        call(player, AirPlayRemoteCommand.SEEK, position_ms=305525),
        call(player, AirPlayRemoteCommand.SEEK, position_ms=120000),
    ]


def test_a_stop_from_a_stream_being_stopped_is_dispatched() -> None:
    """A stop is never taken for an echo, also not while Music Assistant stops the stream."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._stopping = True

    stream._parse_remote_event("[EVENT] remote command=stop")

    player.provider.handle_remote_command.assert_called_once_with(player, AirPlayRemoteCommand.STOP)


def test_a_stop_the_receiver_repeats_counts_once(caplog: pytest.LogCaptureFixture) -> None:
    """
    A stop is acted on once while the receiver repeats it, and again after the window.

    A receiver repeats a stop about every 200 ms for as long as playback goes on, which is
    not reported as a storm.
    """
    player = _make_player()
    stream = AirPlayStream(player)

    with (
        patch("music_assistant.providers.airplay.stream.time.monotonic") as monotonic,
        caplog.at_level(logging.WARNING),
    ):
        for repeat in range(11):
            monotonic.return_value = 100 + repeat * 0.2
            stream._parse_remote_event("[EVENT] remote command=stop")

    assert player.provider.handle_remote_command.call_args_list == [
        call(player, AirPlayRemoteCommand.STOP),
        call(player, AirPlayRemoteCommand.STOP),
    ]
    assert "Storm guard" not in caplog.text


@pytest.mark.parametrize(("enabled", "shuffle_enabled"), [("1", True), ("0", False)])
def test_parse_remote_shuffle(enabled: str, shuffle_enabled: bool) -> None:
    """A tap on shuffle is dispatched with the state it asks for."""
    player = _make_player()
    stream = AirPlayStream(player)

    stream._parse_remote_event(f"[EVENT] remote command=shuffle enabled={enabled}")

    player.provider.handle_remote_command.assert_called_once_with(
        player, AirPlayRemoteCommand.SHUFFLE, shuffle_enabled=shuffle_enabled
    )


@pytest.mark.parametrize("mode", [RepeatMode.OFF, RepeatMode.ONE, RepeatMode.ALL])
def test_parse_remote_repeat(mode: RepeatMode) -> None:
    """A tap on repeat is dispatched with the mode it asks for."""
    player = _make_player()
    stream = AirPlayStream(player)

    stream._parse_remote_event(f"[EVENT] remote command=repeat mode={mode}")

    player.provider.handle_remote_command.assert_called_once_with(
        player, AirPlayRemoteCommand.REPEAT, repeat_mode=mode
    )


@pytest.mark.parametrize(
    ("event", "warning"),
    [
        ("shuffle", "Ignoring a remote shuffle without a state"),
        ("shuffle enabled=2", "Ignoring a remote shuffle without a state"),
        ("repeat", "Ignoring a remote repeat without a mode"),
        ("repeat mode=unknown", "Ignoring a remote repeat without a mode"),
    ],
)
def test_parse_remote_shuffle_or_repeat_without_a_state_is_ignored(
    event: str, warning: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A shuffle or repeat reported without a state it can ask for is ignored with a warning."""
    player = _make_player()
    stream = AirPlayStream(player)

    with caplog.at_level(logging.WARNING):
        stream._parse_remote_event(f"[EVENT] remote command={event}")

    player.provider.handle_remote_command.assert_not_called()
    assert warning in caplog.text


def test_a_shuffle_asking_another_state_is_a_new_command() -> None:
    """A shuffle asking the same state again counts once, one asking the other state again."""
    player = _make_player()
    stream = AirPlayStream(player)

    for enabled in ("1", "1", "0"):
        stream._parse_remote_event(f"[EVENT] remote command=shuffle enabled={enabled}")

    assert player.provider.handle_remote_command.call_args_list == [
        call(player, AirPlayRemoteCommand.SHUFFLE, shuffle_enabled=True),
        call(player, AirPlayRemoteCommand.SHUFFLE, shuffle_enabled=False),
    ]


def test_one_repeat_press_counts_once(caplog: pytest.LogCaptureFixture) -> None:
    """
    The burst one press of repeat arrives as counts once, and is not reported as a storm.

    An Apple TV sends one press as four of the same command, about 105 ms apart. The next press
    asks another mode, which is a new command.
    """
    player = _make_player()
    stream = AirPlayStream(player)

    with (
        patch("music_assistant.providers.airplay.stream.time.monotonic") as monotonic,
        caplog.at_level(logging.WARNING),
    ):
        for repeat in range(4):
            monotonic.return_value = 100 + repeat * 0.105
            stream._parse_remote_event("[EVENT] remote command=repeat mode=all")
        monotonic.return_value = 100.4
        stream._parse_remote_event("[EVENT] remote command=repeat mode=one")

    assert player.provider.handle_remote_command.call_args_list == [
        call(player, AirPlayRemoteCommand.REPEAT, repeat_mode=RepeatMode.ALL),
        call(player, AirPlayRemoteCommand.REPEAT, repeat_mode=RepeatMode.ONE),
    ]
    assert "Storm guard" not in caplog.text


@pytest.mark.asyncio
async def test_remote_controls_are_sent_when_they_change() -> None:
    """The receiver is told the commands to offer once, and again only after they changed."""
    player = _make_player()
    player.provider.get_remote_controls.return_value = RemoteControls(
        [
            AirPlayRemoteCommand.PLAY,
            AirPlayRemoteCommand.STOP,
        ]
    )
    stream = AirPlayStream(player)

    with patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command:
        await stream.send_remote_controls()
        await stream.send_remote_controls()
        player.provider.get_remote_controls.return_value = RemoteControls(
            [
                AirPlayRemoteCommand.PLAY,
                AirPlayRemoteCommand.PAUSE,
                AirPlayRemoteCommand.SEEK,
            ]
        )
        await stream.send_remote_controls()

    assert send_command.await_args_list == [
        call("CONTROLS=play,stop"),
        call("CONTROLS=play,pause,seek"),
    ]


@pytest.mark.asyncio
async def test_remote_controls_that_did_not_arrive_are_sent_again() -> None:
    """A list the binary did not take goes out again with the next update."""
    player = _make_player()
    player.provider.get_remote_controls.return_value = RemoteControls(
        [
            AirPlayRemoteCommand.PLAY,
            AirPlayRemoteCommand.STOP,
        ]
    )
    stream = AirPlayStream(player)

    with patch.object(
        stream, "send_cli_command", new_callable=AsyncMock, side_effect=[False, True, True]
    ) as send_command:
        for _ in range(3):
            await stream.send_remote_controls()

    assert send_command.await_args_list == [call("CONTROLS=play,stop")] * 2


@pytest.mark.asyncio
async def test_shuffle_and_repeat_state_is_sent_while_offered() -> None:
    """
    The state of shuffle and repeat goes ahead of the list that offers them, and on a change.

    While they are not offered, the binary is not told their state. Offered again, it is told
    what changed since it was last told.
    """
    player = _make_player()
    offered = [AirPlayRemoteCommand.PLAY, AirPlayRemoteCommand.SHUFFLE, AirPlayRemoteCommand.REPEAT]
    stream = AirPlayStream(player)

    with patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command:
        for controls in (
            RemoteControls(offered, shuffle_enabled=True, repeat_mode=RepeatMode.ALL),
            RemoteControls(offered, shuffle_enabled=False, repeat_mode=RepeatMode.ALL),
            RemoteControls([AirPlayRemoteCommand.PLAY], repeat_mode=RepeatMode.ONE),
            RemoteControls(offered, shuffle_enabled=False, repeat_mode=RepeatMode.ONE),
        ):
            player.provider.get_remote_controls.return_value = controls
            await stream.send_remote_controls()

    assert send_command.await_args_list == [
        call("SHUFFLE=1\nREPEAT=all\nCONTROLS=play,shuffle,repeat"),
        call("SHUFFLE=0"),
        call("CONTROLS=play"),
        call("REPEAT=one\nCONTROLS=play,shuffle,repeat"),
    ]


@pytest.mark.asyncio
async def test_a_state_that_did_not_arrive_is_sent_again() -> None:
    """What a failed write carried goes out again, but not a state told after it was taken."""
    player = _make_player()
    offered = [AirPlayRemoteCommand.PLAY, AirPlayRemoteCommand.SHUFFLE, AirPlayRemoteCommand.REPEAT]
    player.provider.get_remote_controls.return_value = RemoteControls(offered, shuffle_enabled=True)
    stream = AirPlayStream(player)
    commands: list[str] = []
    release_first_write = asyncio.Event()

    async def send_cli_command(command: str) -> bool:
        commands.append(command)
        if len(commands) > 1:
            return True
        await release_first_write.wait()
        return False

    with patch.object(stream, "send_cli_command", side_effect=send_cli_command):
        failing_write = asyncio.create_task(stream.send_remote_controls())
        await asyncio.sleep(0)
        player.provider.get_remote_controls.return_value = RemoteControls(offered)
        await stream.send_remote_controls()
        release_first_write.set()
        await failing_write
        await stream.send_remote_controls()

    assert commands == [
        "SHUFFLE=1\nREPEAT=off\nCONTROLS=play,shuffle,repeat",
        "SHUFFLE=0",
        "REPEAT=off\nCONTROLS=play,shuffle,repeat",
    ]


def test_command_pipe_paths_are_unique_per_stream() -> None:
    """A stopped stream cannot remove a replacement stream's command pipe."""
    player = _make_player()
    first_stream = AirPlayStream(player)
    second_stream = AirPlayStream(player)
    assert first_stream.commands_pipe.path != second_stream.commands_pipe.path


def test_command_pipe_lives_in_the_runtime_dir() -> None:
    """The command pipe is created in the server's runtime dir."""
    stream = AirPlayStream(_make_player())
    assert Path(stream.commands_pipe.path).parent == Path("/ma-runtime")


@pytest.mark.asyncio
async def test_command_pipe_write_returns_false_without_reader(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A command pipe write reports a missing reader without retrying or warning."""
    pipe_path = tmp_path / "commands"
    os.mkfifo(pipe_path)
    writer = AsyncNamedPipeWriter(str(pipe_path))

    with (
        caplog.at_level(logging.WARNING),
        patch("music_assistant.helpers.named_pipe.os.open", wraps=os.open) as open_pipe,
    ):
        assert await writer.write(b"ACTION=STANDBY\n") is False

    # the missing reader is reported once, without retrying or crying wolf
    open_pipe.assert_called_once()
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.asyncio
async def test_command_pipe_write_returns_true_for_complete_write() -> None:
    """A complete command pipe write reports successful delivery."""
    data = b"ACTION=STANDBY\n"
    writer = AsyncNamedPipeWriter("/tmp/commands")  # noqa: S108
    writer._write_fd = 42

    with patch("music_assistant.helpers.named_pipe.os.write", return_value=len(data)) as write:
        assert await writer.write(data) is True

    write.assert_called_once_with(42, data)


@pytest.mark.asyncio
async def test_command_pipe_write_completes_short_write() -> None:
    """A short command pipe write continues with the remaining data."""
    data = b"ACTION=STANDBY\n"
    writer = AsyncNamedPipeWriter("/tmp/commands")  # noqa: S108
    writer._write_fd = 42

    with patch(
        "music_assistant.helpers.named_pipe.os.write",
        side_effect=[5, len(data) - 5],
    ) as write:
        assert await writer.write(data) is True

    assert write.call_args_list == [call(42, memoryview(data)), call(42, memoryview(data)[5:])]


@pytest.mark.asyncio
async def test_command_pipe_write_returns_false_and_resets_fd_on_epipe() -> None:
    """A closed command pipe reader resets the writer for a later retry."""
    writer = AsyncNamedPipeWriter("/tmp/commands")  # noqa: S108
    writer._write_fd = 42

    with (
        patch(
            "music_assistant.helpers.named_pipe.os.write",
            side_effect=OSError(errno.EPIPE, "reader closed"),
        ),
        patch("music_assistant.helpers.named_pipe.os.close") as close_fd,
    ):
        assert await writer.write(b"ACTION=STANDBY\n") is False

    close_fd.assert_called_once_with(42)
    assert writer._write_fd is None


@pytest.mark.asyncio
async def test_command_pipe_write_resets_fd_when_epipe_follows_partial_write() -> None:
    """An EPIPE after a short write reports failure and resets the writer."""
    data = b"ACTION=STANDBY\n"
    writer = AsyncNamedPipeWriter("/tmp/commands")  # noqa: S108
    writer._write_fd = 42

    with (
        patch(
            "music_assistant.helpers.named_pipe.os.write",
            side_effect=[5, OSError(errno.EPIPE, "reader closed")],
        ) as write,
        patch("music_assistant.helpers.named_pipe.os.close") as close_fd,
    ):
        assert await writer.write(data) is False

    assert write.call_args_list == [call(42, memoryview(data)), call(42, memoryview(data)[5:])]
    close_fd.assert_called_once_with(42)
    assert writer._write_fd is None


@pytest.mark.asyncio
async def test_command_pipe_writes_are_serialized() -> None:
    """Concurrent command writes cannot interleave after a short write."""
    writer = AsyncNamedPipeWriter("/tmp/commands")  # noqa: S108
    writer._write_fd = 42
    written_chunks: list[bytes] = []
    first_chunk_written = threading.Event()
    release_first_write = threading.Event()

    def write_chunk(_fd: int, data: memoryview) -> int:
        chunk = bytes(data)
        if not written_chunks:
            written_chunks.append(chunk[:2])
            first_chunk_written.set()
            assert release_first_write.wait(timeout=1)
            return 2
        written_chunks.append(chunk)
        return len(chunk)

    with patch("music_assistant.helpers.named_pipe.os.write", side_effect=write_chunk):
        first_write = asyncio.create_task(writer.write(b"FIRST\n"))
        assert await asyncio.to_thread(first_chunk_written.wait, 1)
        second_write = asyncio.create_task(writer.write(b"SECOND\n"))
        await asyncio.sleep(0)
        release_first_write.set()
        assert all(await asyncio.gather(first_write, second_write))

    assert b"".join(written_chunks) == b"FIRST\nSECOND\n"


@pytest.mark.asyncio
async def test_command_pipe_write_propagates_non_epipe_errors() -> None:
    """An unexpected command pipe write error remains visible to the caller."""
    writer = AsyncNamedPipeWriter("/tmp/commands")  # noqa: S108
    writer._write_fd = 42

    with (
        patch(
            "music_assistant.helpers.named_pipe.os.write",
            side_effect=OSError(errno.EBADF, "bad file descriptor"),
        ),
        pytest.raises(OSError, match="bad file descriptor"),
    ):
        await writer.write(b"ACTION=STANDBY\n")


@pytest.mark.asyncio
async def test_pipe_write_reports_a_stalled_reader_without_raising(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A write bigger than the pipe buffer reports failure instead of raising."""
    pipe_path = tmp_path / "audio"
    os.mkfifo(pipe_path)
    writer = AsyncNamedPipeWriter(str(pipe_path))
    # a reader that never reads, so the pipe buffer fills up and stays full
    read_fd = os.open(pipe_path, os.O_RDONLY | os.O_NONBLOCK)

    try:
        with (
            caplog.at_level(logging.WARNING),
            patch("music_assistant.helpers.named_pipe.WRITE_STALL_TIMEOUT", 0.05),
        ):
            assert await writer.write(b"\x00" * 176400) is False

        # the reader is still attached, so the descriptor stays usable
        assert writer._write_fd is not None
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    finally:
        os.close(read_fd)
        await writer.remove()


@pytest.mark.asyncio
async def test_pipe_write_completes_a_large_write_while_the_reader_drains(
    tmp_path: Path,
) -> None:
    """A write bigger than the pipe buffer completes against a reader that keeps up."""
    pipe_path = tmp_path / "audio"
    os.mkfifo(pipe_path)
    writer = AsyncNamedPipeWriter(str(pipe_path))
    read_fd = os.open(pipe_path, os.O_RDONLY | os.O_NONBLOCK)
    payload = b"\x00" * 176400

    async def drain() -> bytes:
        received = bytearray()
        while len(received) < len(payload):
            try:
                chunk = os.read(read_fd, 65536)
            except BlockingIOError:
                chunk = b""
            if not chunk:
                # no writer attached yet or nothing buffered: yield instead of spinning
                await asyncio.sleep(0.001)
                continue
            received += chunk
        return bytes(received)

    reader = asyncio.create_task(drain())
    try:
        async with asyncio.timeout(10):
            assert await writer.write(payload) is True
            # every byte arrives exactly once, so a resumed write never repeats itself
            assert await reader == payload
    finally:
        reader.cancel()
        with suppress(asyncio.CancelledError):
            await reader
        os.close(read_fd)
        await writer.remove()


@pytest.mark.asyncio
async def test_pipe_write_outlasts_a_reader_slower_than_the_stall_timeout(
    tmp_path: Path,
) -> None:
    """The stall budget covers a lack of progress, not the total time a write takes."""
    pipe_path = tmp_path / "audio"
    os.mkfifo(pipe_path)
    writer = AsyncNamedPipeWriter(str(pipe_path))
    read_fd = os.open(pipe_path, os.O_RDONLY | os.O_NONBLOCK)
    payload = b"\x00" * 176400
    stall_timeout = 0.15

    async def drain_slowly() -> int:
        received = 0
        while received < len(payload):
            await asyncio.sleep(0.02)
            with suppress(BlockingIOError):
                received += len(os.read(read_fd, 8192))
        return received

    reader = asyncio.create_task(drain_slowly())
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        async with asyncio.timeout(30):
            with patch("music_assistant.helpers.named_pipe.WRITE_STALL_TIMEOUT", stall_timeout):
                assert await writer.write(payload) is True
            assert await reader == len(payload)
        # a reader this slow only completes because each pause resets the budget
        assert loop.time() - started > stall_timeout
    finally:
        reader.cancel()
        with suppress(asyncio.CancelledError):
            await reader
        os.close(read_fd)
        await writer.remove()


@pytest.mark.asyncio
async def test_pipe_write_resumes_after_the_buffer_drains() -> None:
    """A write that fills the pipe buffer continues once the reader catches up."""
    data = b"\x00" * 10
    writer = AsyncNamedPipeWriter("/tmp/audio")  # noqa: S108
    writer._write_fd = 42

    with (
        patch(
            "music_assistant.helpers.named_pipe.os.write",
            side_effect=[4, BlockingIOError(errno.EAGAIN, "buffer full"), 6],
        ) as write,
        patch("music_assistant.helpers.named_pipe.select.poll") as poll,
    ):
        assert await writer.write(data) is True

    # the retry picks up where the short write stopped, it never resends
    assert write.call_args_list == [
        call(42, memoryview(data)),
        call(42, memoryview(data)[4:]),
        call(42, memoryview(data)[4:]),
    ]
    poll.return_value.register.assert_called_once_with(42, select.POLLOUT)
    poll.return_value.poll.assert_called_once_with(WRITE_POLL_INTERVAL_MS)


@pytest.mark.asyncio
async def test_pipe_write_gives_up_when_the_pipe_goes_before_the_first_write() -> None:
    """A pipe removed the instant a write starts fails cleanly rather than blowing up."""
    writer = AsyncNamedPipeWriter("/tmp/audio")  # noqa: S108

    with (
        patch.object(AsyncNamedPipeWriter, "_ensure_write_fd", return_value=True),
        patch("music_assistant.helpers.named_pipe.os.write") as write,
    ):
        assert await writer.write(b"\x00" * 10) is False

    write.assert_not_called()


@pytest.mark.asyncio
async def test_pipe_write_stops_when_the_descriptor_is_taken_mid_stall() -> None:
    """A stalled write gives up once the pipe is removed out from under it."""
    writer = AsyncNamedPipeWriter("/tmp/audio")  # noqa: S108
    writer._write_fd = 42

    def take_descriptor(pipe_writer: AsyncNamedPipeWriter, _write_fd: int) -> None:
        pipe_writer._write_fd = None

    with (
        patch(
            "music_assistant.helpers.named_pipe.os.write",
            side_effect=[4, BlockingIOError(errno.EAGAIN, "buffer full")],
        ) as write,
        patch.object(AsyncNamedPipeWriter, "_wait_writable", take_descriptor),
    ):
        assert await writer.write(b"\x00" * 10) is False

    # writing on would land in whatever reopened that descriptor number
    assert write.call_count == 2


@pytest.mark.asyncio
async def test_pipe_write_resets_fd_when_the_reader_closes_during_a_stall(
    tmp_path: Path,
) -> None:
    """A reader that goes away while the buffer is full still resets the writer."""
    pipe_path = tmp_path / "audio"
    os.mkfifo(pipe_path)
    writer = AsyncNamedPipeWriter(str(pipe_path))
    read_fd = os.open(pipe_path, os.O_RDONLY | os.O_NONBLOCK)

    async def close_reader_mid_stall() -> None:
        await asyncio.sleep(0.05)
        os.close(read_fd)

    closer = asyncio.create_task(close_reader_mid_stall())
    try:
        async with asyncio.timeout(30):
            assert await writer.write(b"\x00" * 176400) is False
            await closer
        # the departed reader is what ends the write, so it must not be left mid-stall
        assert writer._write_fd is None
    finally:
        closer.cancel()
        with suppress(asyncio.CancelledError):
            await closer
        with suppress(OSError):
            os.close(read_fd)
        await writer.remove()


@pytest.mark.asyncio
async def test_command_pipe_wait_for_reader_resolves_when_the_reader_attaches(
    tmp_path: Path,
) -> None:
    """The reader wait ends as soon as the binary opens its end of the command pipe."""
    pipe_path = tmp_path / "commands"
    os.mkfifo(pipe_path)
    writer = AsyncNamedPipeWriter(str(pipe_path))
    read_fds: list[int] = []

    async def attach_reader() -> None:
        await asyncio.sleep(0.01)
        read_fds.append(os.open(pipe_path, os.O_RDONLY | os.O_NONBLOCK))

    reader = asyncio.create_task(attach_reader())
    try:
        assert await writer.wait_for_reader(timeout=1) is True
        assert read_fds  # resolved on the attach, not before it
    finally:
        await reader
        for read_fd in read_fds:
            os.close(read_fd)
        await writer.remove()


@pytest.mark.asyncio
async def test_command_pipe_wait_for_reader_gives_up_at_its_timeout(tmp_path: Path) -> None:
    """A command pipe nothing ever reads fails the wait within the requested window."""
    pipe_path = tmp_path / "commands"
    os.mkfifo(pipe_path)
    writer = AsyncNamedPipeWriter(str(pipe_path))
    loop = asyncio.get_running_loop()

    started = loop.time()
    assert await writer.wait_for_reader(timeout=0.1) is False

    assert 0.1 <= loop.time() - started < 1


@pytest.mark.asyncio
async def test_command_pipe_wait_for_reader_uses_no_worker_thread(tmp_path: Path) -> None:
    """Waiting for the binary's reader never strands a blocking worker thread."""
    pipe_path = tmp_path / "commands"
    os.mkfifo(pipe_path)
    writer = AsyncNamedPipeWriter(str(pipe_path))

    with (
        patch(
            "music_assistant.helpers.named_pipe.os.open",
            side_effect=OSError(errno.ENXIO, "no reader"),
        ),
        patch(
            "music_assistant.helpers.named_pipe.asyncio.to_thread",
            new_callable=AsyncMock,
        ) as to_thread,
    ):
        assert await writer.wait_for_reader(timeout=0.1) is False

    to_thread.assert_not_awaited()


@pytest.mark.asyncio
async def test_command_pipe_wait_for_reader_defers_to_an_in_flight_write(tmp_path: Path) -> None:
    """The reader wait leaves the descriptor to a write that is already under way."""
    pipe_path = tmp_path / "commands"
    os.mkfifo(pipe_path)
    writer = AsyncNamedPipeWriter(str(pipe_path))
    read_fd = os.open(pipe_path, os.O_RDONLY | os.O_NONBLOCK)

    try:
        await writer._write_lock.acquire()
        wait = asyncio.create_task(writer.wait_for_reader(timeout=1))
        await asyncio.sleep(0)

        # a reader is attached the whole time, so only the write lock holds this up
        assert not wait.done()

        writer._write_lock.release()
        assert await wait is True
    finally:
        os.close(read_fd)
        await writer.remove()


@pytest.mark.asyncio
async def test_command_pipe_write_reuses_the_fd_from_the_reader_wait(tmp_path: Path) -> None:
    """A command written after the reader wait rides the descriptor that wait opened."""
    pipe_path = tmp_path / "commands"
    os.mkfifo(pipe_path)
    writer = AsyncNamedPipeWriter(str(pipe_path))
    read_fd = os.open(pipe_path, os.O_RDONLY | os.O_NONBLOCK)

    try:
        assert await writer.wait_for_reader(timeout=1) is True

        with patch("music_assistant.helpers.named_pipe.os.open") as open_pipe:
            assert await writer.write(b"ACTION=STANDBY\n") is True

        open_pipe.assert_not_called()
        assert os.read(read_fd, 64) == b"ACTION=STANDBY\n"
    finally:
        os.close(read_fd)
        await writer.remove()


@pytest.mark.asyncio
async def test_cli_command_updates_timestamp_after_successful_delivery() -> None:
    """A delivered command updates the player's last command timestamp."""
    player = _make_player()
    player.last_command_sent = 10.0
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()

    with (
        patch.object(stream.commands_pipe, "write", new=AsyncMock(return_value=True)),
        patch("music_assistant.providers.airplay.stream.time.time", return_value=20.0),
    ):
        assert await stream.send_cli_command("ACTION=STANDBY") is True

    assert player.last_command_sent == 20.0


@pytest.mark.asyncio
async def test_cli_command_preserves_timestamp_when_delivery_fails() -> None:
    """A dropped command leaves the player's last command timestamp unchanged."""
    player = _make_player()
    player.last_command_sent = 10.0
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()

    with patch.object(stream.commands_pipe, "write", new=AsyncMock(return_value=False)):
        assert await stream.send_cli_command("ACTION=STANDBY") is False

    assert player.last_command_sent == 10.0


@pytest.mark.asyncio
async def test_cli_command_preserves_timestamp_when_delivery_raises() -> None:
    """A command write error leaves the player's last command timestamp unchanged."""
    player = _make_player()
    player.last_command_sent = 10.0
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()

    with (
        patch.object(
            stream.commands_pipe,
            "write",
            new=AsyncMock(side_effect=OSError("command pipe failed")),
        ),
        pytest.raises(OSError, match="command pipe failed"),
    ):
        await stream.send_cli_command("ACTION=STANDBY")

    assert player.last_command_sent == 10.0


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["VOLUME=40", "VOLUME_DB=-28.650000"])
async def test_delivered_volume_command_arms_the_echo_grace(command: str) -> None:
    """
    A delivered volume command makes the player ignore the echo of it.

    The receiver reports every level it is handed back over DACP; read at face value
    that echo is the user reaching for the volume and is written straight back out.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()

    with patch.object(stream.commands_pipe, "write", new=AsyncMock(return_value=True)):
        assert await stream.send_cli_command(command) is True

    player.suppress_volume_reports.assert_called_once_with()


@pytest.mark.asyncio
async def test_delivered_other_command_leaves_the_echo_grace_alone() -> None:
    """A command that is not a level cannot come back as one, so it blinds nothing."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()

    with patch.object(stream.commands_pipe, "write", new=AsyncMock(return_value=True)):
        assert await stream.send_cli_command("ACTION=STANDBY") is True

    player.suppress_volume_reports.assert_not_called()


@pytest.mark.asyncio
async def test_dropped_volume_command_leaves_the_echo_grace_alone() -> None:
    """A volume command the binary never got is never echoed, so the reports stay live."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()

    with patch.object(stream.commands_pipe, "write", new=AsyncMock(return_value=False)):
        assert await stream.send_cli_command("VOLUME=40") is False

    player.suppress_volume_reports.assert_not_called()


@pytest.mark.asyncio
async def test_connect_does_not_write_before_the_binary_can_read() -> None:
    """Connecting lays out the command pipe and starts cliairplay, pushing nothing into it."""
    player = _make_player()
    stream = AirPlayStream(player)
    # media is available, so a push that never happens is by design and not a missing source
    player.current_media = MagicMock(corrected_elapsed_time=12.5)
    process = MagicMock(closed=False)
    process.start = AsyncMock(return_value=None)
    operation_order: list[str] = []

    async def create_pipe() -> None:
        operation_order.append("pipe")

    async def start_process() -> None:
        operation_order.append("process")

    def consume_task(awaitable: Any) -> MagicMock:
        awaitable.close()
        task = MagicMock()
        task.done.return_value = True
        return task

    process.start.side_effect = start_process
    player.provider.mass.create_task.side_effect = consume_task
    with (
        patch.object(stream, "_build_cli_args", new_callable=AsyncMock, return_value=["binary"]),
        patch(
            "music_assistant.providers.airplay.stream.AsyncProcess",
            return_value=process,
        ),
        patch.object(stream.commands_pipe, "create", side_effect=create_pipe),
        patch.object(stream, "send_metadata", new_callable=AsyncMock) as send_metadata_mock,
    ):
        await stream.connect()

    assert operation_order == ["pipe", "process"]
    send_metadata_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_connect_failure_cleans_up_process_and_pipe() -> None:
    """A cliairplay process that fails to start cannot leave a live process or FIFO."""
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock(closed=False)
    process.start = AsyncMock(side_effect=OSError("process start failed"))
    process.kill = AsyncMock()

    with (
        patch.object(stream, "_build_cli_args", new_callable=AsyncMock, return_value=["binary"]),
        patch(
            "music_assistant.providers.airplay.stream.AsyncProcess",
            return_value=process,
        ),
        patch.object(stream.commands_pipe, "create", new_callable=AsyncMock),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock) as remove_pipe,
        pytest.raises(OSError, match="process start failed"),
    ):
        await stream.connect()

    process.kill.assert_awaited_once()
    remove_pipe.assert_awaited_once()
    assert stream._cli_proc is None
    assert stream._cleanup_complete is True


@pytest.mark.asyncio
async def test_start_sends_command_and_stamps_position() -> None:
    """START is delivered over the command pipe and stamps the media position."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with patch.object(
        stream,
        "_write_cli_command",
        new_callable=AsyncMock,
        side_effect=_acking_write_cli_command(stream),
    ) as write_command:
        assert await stream.start(START_UNIX_MS, 12_000) == START_UNIX_MS

    write_command.assert_awaited_once_with(f"START_UNIX_MS={START_UNIX_MS}\nACTION=START")
    assert stream._start_position == 12.0
    player.set_state_from_stream.assert_called_once_with(elapsed_time=12.0, stream=stream)


@pytest.mark.asyncio
async def test_raop_repeated_starts_anchor_progress_without_metadata() -> None:
    """Every RAOP start anchors progress even when a live input has no metadata."""
    player = _make_player()
    player.current_media = None
    player.player.current_media = None
    stream = AirPlayStream(player)
    stream.active_route = "RAOP"
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    tasks: list[asyncio.Task[None]] = []

    def create_task(coro: Coroutine[Any, Any, None], **_kwargs: Any) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    player.provider.mass.create_task.side_effect = create_task
    with (
        patch.object(
            stream,
            "_write_cli_command",
            new_callable=AsyncMock,
            side_effect=_acking_write_cli_command(stream, START_UNIX_MS + 3000),
        ) as write_command,
        patch(
            "music_assistant.providers.airplay.stream.cli_clock_time",
            return_value=START_UNIX_MS / 1000,
        ),
        patch(
            "music_assistant.providers.airplay.stream.asyncio.sleep", new_callable=AsyncMock
        ) as sleep,
    ):
        for _ in range(2):
            await stream.start(START_UNIX_MS, 0)
            await asyncio.gather(*tasks)
            tasks.clear()

    assert [args.args[0] for args in write_command.await_args_list].count("PROGRESS=0") == 2
    assert sleep.await_args_list == [call(3.1), call(3.1)]


@pytest.mark.asyncio
async def test_start_progress_anchor_uses_rebased_position() -> None:
    """The delayed anchor uses the settled position and actual audible start."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    stream._start_position = 12.0
    with (
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send,
        patch("music_assistant.providers.airplay.stream.asyncio.sleep", new_callable=AsyncMock),
        patch(
            "music_assistant.providers.airplay.stream.cli_clock_time",
            return_value=START_UNIX_MS / 1000 + 2,
        ),
    ):
        await stream._send_start_progress_anchor(START_UNIX_MS, 0)
    send.assert_awaited_once_with("PROGRESS=14")
    assert stream._last_progress_sent == 14


@pytest.mark.asyncio
async def test_start_progress_anchor_is_never_below_zero() -> None:
    """A source that jumped back to its start is not heard there yet."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    stream._start_position = -31.4
    with (
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send,
        patch("music_assistant.providers.airplay.stream.asyncio.sleep", new_callable=AsyncMock),
        patch(
            "music_assistant.providers.airplay.stream.cli_clock_time",
            return_value=START_UNIX_MS / 1000 + 30,
        ),
    ):
        await stream._send_start_progress_anchor(START_UNIX_MS, 0)
    send.assert_awaited_once_with("PROGRESS=0")


@pytest.mark.asyncio
async def test_announce_position_at_sends_the_position_of_the_current_start() -> None:
    """The receiver is sent its position once the announced instant is audible."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    stream._start_position = 62.0
    with (
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send,
        patch("music_assistant.providers.airplay.stream.asyncio.sleep", new_callable=AsyncMock),
        patch(
            "music_assistant.providers.airplay.stream.cli_clock_time",
            return_value=START_UNIX_MS / 1000 + 1,
        ),
    ):
        stream.announce_position_at(START_UNIX_MS)
        scheduled = player.provider.mass.create_task.call_args
        assert scheduled.kwargs == {
            "task_id": f"airplay_progress_after_start_{stream._stream_id}",
            "abort_existing": True,
        }
        await scheduled.args[0]
    send.assert_awaited_once_with("PROGRESS=63")


@pytest.mark.asyncio
async def test_start_progress_anchor_runs_on_the_cliairplay_timeline() -> None:
    """The anchor waits for and measures the audible start on the timeline, not the wall clock."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    stream._start_position = 12.0
    audible = START_UNIX_MS / 1000
    with (
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send,
        patch(
            "music_assistant.providers.airplay.stream.asyncio.sleep", new_callable=AsyncMock
        ) as sleep,
        # audible 1.5 s from now, and played for 3 s once the wait is over
        patch(
            "music_assistant.providers.airplay.stream.cli_clock_time",
            side_effect=[audible - 1.5, audible + 3],
        ),
        # a host clock off the true rate has put the wall clock minutes apart
        patch("music_assistant.providers.airplay.stream.time.time", return_value=audible + 239),
    ):
        await stream._send_start_progress_anchor(START_UNIX_MS, 0)
    sleep.assert_awaited_once_with(pytest.approx(1.6))
    send.assert_awaited_once_with("PROGRESS=15")


@pytest.mark.asyncio
async def test_start_progress_anchor_without_an_acked_instant() -> None:
    """An ASAP start without a usable ack anchors at the start position, not the epoch."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    stream._start_position = 12.0
    with (
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send,
        patch("music_assistant.providers.airplay.stream.asyncio.sleep", new_callable=AsyncMock),
        patch(
            "music_assistant.providers.airplay.stream.cli_clock_time",
            return_value=START_UNIX_MS / 1000,
        ),
    ):
        await stream._send_start_progress_anchor(0, 0)
    send.assert_awaited_once_with("PROGRESS=12")


@pytest.mark.asyncio
async def test_airplay2_start_does_not_schedule_raop_progress() -> None:
    """Native AirPlay 2 starts keep their existing metadata scheduling."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream.active_route = "AirPlay 2 (buffered, PTP)"
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    with patch.object(
        stream,
        "_write_cli_command",
        new_callable=AsyncMock,
        side_effect=_acking_write_cli_command(stream),
    ):
        await stream.start(START_UNIX_MS, 0)
    for scheduled in player.provider.mass.create_task.call_args_list:
        assert not scheduled.kwargs["task_id"].startswith("airplay_progress_after_start_")
        scheduled.args[0].close()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidated_by", ["restart", "flush", "stop"])
async def test_raop_progress_anchor_does_not_outlive_its_start(invalidated_by: str) -> None:
    """A deferred progress update cannot act on a stopped, flushed or newer start."""
    player = _make_player()
    player.current_media = None
    player.player.current_media = None
    stream = AirPlayStream(player)
    stream.active_route = "RAOP"
    stream._cli_proc = _make_cli_proc(quiesced=False)
    stream._connected.set()
    pending: list[Coroutine[Any, Any, None]] = []

    def create_task(coro: Coroutine[Any, Any, None], **_kwargs: Any) -> MagicMock:
        pending.append(coro)
        return MagicMock()

    player.provider.mass.create_task.side_effect = create_task
    with (
        patch.object(
            stream,
            "_write_cli_command",
            new_callable=AsyncMock,
            side_effect=_acking_write_cli_command(stream),
        ) as write_command,
        patch("music_assistant.providers.airplay.stream.asyncio.sleep", new_callable=AsyncMock),
    ):
        await stream.start(START_UNIX_MS, 0)
        old_progress = pending.pop()
        if invalidated_by == "restart":
            await stream.start(START_UNIX_MS + 1000, 12000)
        elif invalidated_by == "flush":
            await stream.flush()
        else:
            stream._cli_proc.kill = AsyncMock()
            with patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock):
                await stream.stop(force=True)
        await old_progress
        for coro in pending:
            coro.close()

    assert not any(args.args[0].startswith("PROGRESS=") for args in write_command.await_args_list)


@pytest.mark.asyncio
async def test_start_join_marks_the_command() -> None:
    """A late-join START carries START_JOIN=1 so the binary enforces clock readiness."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with patch.object(
        stream,
        "_write_cli_command",
        new_callable=AsyncMock,
        side_effect=_acking_write_cli_command(stream),
    ) as write_command:
        assert await stream.start(START_UNIX_MS, 0, join=True) == START_UNIX_MS

    write_command.assert_awaited_once_with(
        f"START_UNIX_MS={START_UNIX_MS}\nSTART_JOIN=1\nACTION=START"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "complete_before_start",
    [True, False],
    ids=["delivered", "rendering"],
)
async def test_start_transition_artwork_settled_or_retried(complete_before_start: bool) -> None:
    """START keeps already-delivered transition artwork settled and retries a superseded render."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    metadata = MagicMock(
        corrected_elapsed_time=0,
        queue_item_id="item-new",
        title="New track",
        artist="Artist",
        album="Album",
        duration=180,
        image_url="new-image",
    )
    stream.session = MagicMock(media=metadata)
    render_started = asyncio.Event()
    release_render = asyncio.Event()
    metadata_tasks: list[asyncio.Task[Any]] = []
    render_count = 0

    def create_task(target: Any, **_kwargs: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(target)
        metadata_tasks.append(task)
        return task

    async def prepare_artwork(_image_url: str, _generation: int) -> str:
        nonlocal render_count
        render_count += 1
        if render_count == 1:
            render_started.set()
            if not complete_before_start:
                await release_render.wait()
            return "/cache/pretransition.jpg"
        return "/cache/posttransition.jpg"

    player.provider.mass.create_task.side_effect = create_task
    with (
        patch.object(
            stream,
            "_write_cli_command",
            new_callable=AsyncMock,
            side_effect=_acking_write_cli_command(stream),
        ) as write_command,
        patch.object(
            stream,
            "_prepare_artwork",
            new_callable=AsyncMock,
            side_effect=prepare_artwork,
        ),
        patch("music_assistant.providers.airplay.stream.AIRPLAY_ARTWORK_RENDER_TIMEOUT", 0.05),
    ):
        pretransition_task = asyncio.create_task(stream.send_metadata(None, metadata))
        await render_started.wait()
        if complete_before_start:
            await pretransition_task
        assert await stream.start(START_UNIX_MS, 0) == START_UNIX_MS
        await asyncio.gather(*metadata_tasks)
        release_render.set()
        await pretransition_task

    commands = [args.args[0] for args in write_command.await_args_list]
    start_command = f"START_UNIX_MS={START_UNIX_MS}\nACTION=START"
    if complete_before_start:
        # artwork delivered inside the transition bundle stays settled;
        # re-pushing it around the START would make an Apple TV re-render
        # its screen
        assert commands[-1] == start_command
        assert any("ARTWORKFILE=/cache/pretransition.jpg" in command for command in commands)
        assert not any(command.startswith("ARTWORK=") for command in commands)
    else:
        # the anchor superseded the in-flight render; the post-anchor push
        # renders again and delivers the artwork once
        assert commands[-2:] == [start_command, "ARTWORK=/cache/posttransition.jpg"]
        assert "ARTWORK=/cache/pretransition.jpg" not in commands
    assert stream._metadata_generation == 2
    assert stream._metadata_artwork_checksum == "new-image"


@pytest.mark.asyncio
async def test_start_requires_connected_process() -> None:
    """START is rejected without a connected cliairplay process."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    # not connected: _connected event never set

    with (
        patch.object(stream, "_write_cli_command", new_callable=AsyncMock) as write_command,
        pytest.raises(RuntimeError, match="without a connected cliairplay process"),
    ):
        await stream.start(START_UNIX_MS, 0)

    write_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_flush_sends_command_and_awaits_ack() -> None:
    """FLUSH is delivered and resolves once the binary reports it flushed."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with patch.object(
        stream, "_write_cli_command", new_callable=AsyncMock, return_value=True
    ) as write_command:
        flush_task = asyncio.create_task(stream.flush())
        await asyncio.sleep(0)
        assert stream._handle_status_line("[STATUS] flushed") is False
        assert await flush_task is True

    write_command.assert_awaited_once_with("ACTION=FLUSH")


@pytest.mark.asyncio
async def test_flush_times_out_without_ack() -> None:
    """FLUSH returns False when the binary never acknowledges it."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=True):
        assert await stream.flush(timeout=0) is False


@pytest.mark.asyncio
async def test_flush_returns_false_when_command_not_delivered() -> None:
    """FLUSH reports failure when the command cannot be delivered."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=False):
        assert await stream.flush() is False


@pytest.mark.asyncio
async def test_start_raises_when_command_not_delivered() -> None:
    """A dropped START surfaces as an error so the caller can fall back cold."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with (
        patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=False),
        pytest.raises(PlayerCommandFailed, match="Could not deliver START"),
    ):
        await stream.start(1_750_000_000_000, 0)


@pytest.mark.asyncio
async def test_start_fails_fast_on_reported_start_failure() -> None:
    """A reported start failure ends the ack wait at once instead of timing out."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=True):
        start_task = asyncio.create_task(stream.start(START_UNIX_MS, 0, join=True))
        await asyncio.sleep(0)
        stream._handle_status_line(
            '[STATUS] error code=start_failed http=0 detail="no live session to start"'
        )
        with pytest.raises(PlayerCommandFailed, match="no live session to start"):
            await start_task

    # a command failure must not poison how a NEW connection is reported
    assert stream._connect_error is None


@pytest.mark.asyncio
async def test_flush_fails_fast_on_reported_flush_failure() -> None:
    """A reported flush failure resolves the ack wait as a failure, not a timeout."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=True):
        flush_task = asyncio.create_task(stream.flush())
        await asyncio.sleep(0)
        stream._handle_status_line(
            '[STATUS] error code=flush_failed http=0 detail="session rejected the flush"'
        )
        assert await flush_task is False

    assert stream._connect_error is None


@pytest.mark.asyncio
async def test_start_failure_does_not_outlive_its_command() -> None:
    """A failed START leaves no error behind that would fail the next one."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    stream._handle_status_line("[STATUS] error code=start_failed")

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=True):
        start_task = asyncio.create_task(stream.start(START_UNIX_MS, 0))
        await asyncio.sleep(0)
        stream._handle_status_line(
            f"[STATUS] started requested_unix_ms={START_UNIX_MS} at_unix_ms={START_UNIX_MS}"
        )
        assert await start_task == START_UNIX_MS


@pytest.mark.asyncio
async def test_stream_counts_as_started_once_its_start_is_answered() -> None:
    """A connected stream only counts as started when the binary answered its START."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._handle_status_line("[STATUS] connected")
    assert stream.connected
    assert not stream.started

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=True):
        start_task = asyncio.create_task(stream.start(START_UNIX_MS, 0))
        await asyncio.sleep(0)
        assert not stream.started
        stream._handle_status_line(
            f"[STATUS] started requested_unix_ms={START_UNIX_MS} at_unix_ms={START_UNIX_MS}"
        )
        await start_task

    assert stream.started


@pytest.mark.asyncio
async def test_start_returns_the_instant_the_binary_scheduled() -> None:
    """A corrected ack, not the commanded instant, is what the caller maps content onto."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    corrected = START_UNIX_MS + 700

    with patch.object(
        stream,
        "_write_cli_command",
        new_callable=AsyncMock,
        side_effect=_acking_write_cli_command(stream, corrected),
    ):
        assert await stream.start(START_UNIX_MS, 0) == corrected


@pytest.mark.asyncio
async def test_start_fails_when_the_ack_never_arrives() -> None:
    """An unacknowledged START fails: nothing may be mapped onto an unconfirmed instant."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with (
        patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=True),
        patch("music_assistant.providers.airplay.stream.AIRPLAY_START_ACK_TIMEOUT_MS", 10),
        pytest.raises(PlayerCommandFailed, match="did not acknowledge its start") as err,
    ):
        await stream.start(START_UNIX_MS, 0)

    # the player and the instant nothing confirmed are the whole diagnostic
    assert "Player A" in str(err.value)
    assert str(START_UNIX_MS) in str(err.value)


@pytest.mark.asyncio
async def test_start_accepts_a_malformed_ack_as_the_commanded_instant() -> None:
    """An ack that cannot be parsed still answered the START, so the commanded instant stands."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=True):
        start_task = asyncio.create_task(stream.start(START_UNIX_MS, 0))
        await asyncio.sleep(0)
        stream._handle_status_line("[STATUS] started requested_unix_ms=nonsense at_unix_ms=")
        assert await start_task == START_UNIX_MS


@pytest.mark.asyncio
async def test_start_treats_a_missing_scheduled_instant_as_malformed() -> None:
    """An ack without at_unix_ms parses cleanly to 0, which must never be returned."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=True):
        start_task = asyncio.create_task(stream.start(START_UNIX_MS, 0))
        await asyncio.sleep(0)
        stream._handle_status_line(f"[STATUS] started requested_unix_ms={START_UNIX_MS}")
        assert await start_task == START_UNIX_MS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("join", "expected_timeout"),
    [
        (True, AIRPLAY_JOIN_START_ACK_TIMEOUT_MS / 1000),
        (False, AIRPLAY_START_ACK_TIMEOUT_MS / 1000),
    ],
    ids=["join", "plain"],
)
async def test_start_ack_window_matches_the_arm(join: bool, expected_timeout: float) -> None:
    """Each START uses the acknowledgement window assigned to its contract."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    timeouts: list[float] = []

    async def record_timeout(awaitable: Any, timeout: float) -> None:
        timeouts.append(timeout)
        awaitable.close()
        raise TimeoutError

    with (
        patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=True),
        patch(
            "music_assistant.providers.airplay.stream.asyncio.wait_for",
            side_effect=record_timeout,
        ),
        pytest.raises(PlayerCommandFailed),
    ):
        await stream.start(START_UNIX_MS, 0, join=join)

    assert timeouts == [expected_timeout]


@pytest.mark.parametrize(
    "timeout_ms",
    [AIRPLAY_START_ACK_TIMEOUT_MS, AIRPLAY_JOIN_START_ACK_TIMEOUT_MS],
    ids=["plain", "join"],
)
def test_start_ack_window_covers_buffered_anchor_retries(timeout_ms: int) -> None:
    """The acknowledgement window outlives cliairplay's buffered anchor retry span."""
    assert timeout_ms > 5_500


@pytest.mark.asyncio
async def test_flush_returns_false_when_not_connected() -> None:
    """FLUSH is a no-op returning False before the device connects."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    # not connected

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock) as write_command:
        assert await stream.flush() is False

    write_command.assert_not_awaited()


def test_flushed_status_sets_flush_event() -> None:
    """The [STATUS] flushed line releases the flush acknowledgement event."""
    stream = AirPlayStream(_make_player())
    assert not stream._flushed.is_set()

    assert stream._handle_status_line("[STATUS] flushed") is False

    assert stream._flushed.is_set()


@pytest.mark.asyncio
async def test_flush_holds_stdin_quiet_before_commanding_the_flush() -> None:
    """
    Queued stdin audio is cleared before FLUSH, so the binary's drain removes it.

    The command travels on a pipe of its own, so audio still in flight when the
    binary drains would survive to be anchored as the next start's first sample.
    """
    calls: list[str] = []
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc(calls=calls)
    stream._connected.set()

    async def _record_command(command: str) -> bool:
        calls.append(command)
        return True

    with patch.object(stream, "_write_cli_command", side_effect=_record_command):
        flush_task = asyncio.create_task(stream.flush())
        await asyncio.sleep(0)
        assert stream._handle_status_line("[STATUS] flushed") is False
        assert await flush_task is True

    assert calls == ["quiesce", "ACTION=FLUSH"]


@pytest.mark.asyncio
async def test_flush_fails_when_queued_audio_cannot_be_cleared() -> None:
    """A drain that never completes fails the flush instead of anchoring stale audio."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc(quiesced=False)
    stream._connected.set()

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock) as write_command:
        assert await stream.flush() is False

    write_command.assert_not_awaited()


def test_audio_status_records_the_pending_stdin_depth() -> None:
    """The [STATUS] audio line reports how much audio is pending on the binary's stdin."""
    stream = AirPlayStream(_make_player())
    assert stream.audio_pending_ms == 0

    assert stream._handle_status_line("[STATUS] audio buffered_ms=92") is False

    assert stream.audio_pending_ms == 92


def test_unparsable_audio_status_reports_no_pending_audio() -> None:
    """A malformed depth reports none rather than carrying the previous value."""
    stream = AirPlayStream(_make_player())
    stream._handle_status_line("[STATUS] audio buffered_ms=92")

    assert stream._handle_status_line("[STATUS] audio buffered_ms=nonsense") is False

    assert stream.audio_pending_ms == 0


def test_audio_status_without_a_depth_reports_no_pending_audio() -> None:
    """A line omitting the depth reports none rather than carrying the previous value."""
    stream = AirPlayStream(_make_player())
    stream._handle_status_line("[STATUS] audio buffered_ms=92")

    assert stream._handle_status_line("[STATUS] audio ") is False

    assert stream.audio_pending_ms == 0


@pytest.mark.asyncio
async def test_flush_clears_the_pending_stdin_depth() -> None:
    """A flush drops the previous cycle's depth so the next report describes the new one."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    stream._handle_status_line("[STATUS] audio buffered_ms=92")

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=True):
        flush_task = asyncio.create_task(stream.flush())
        await asyncio.sleep(0)
        stream._handle_status_line("[STATUS] flushed")
        assert await flush_task is True

    assert stream.audio_pending_ms == 0


@pytest.mark.asyncio
async def test_standby_sees_written_audio_through_before_parking() -> None:
    """
    Audio already written reaches the binary before the standby parks it.

    A parked binary reads no stdin, so audio still on its way would wait in front
    of the flush of the resume, which can then not clear it.
    """
    calls: list[str] = []
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc(calls=calls)
    stream._connected.set()

    async def _record_command(command: str) -> bool:
        calls.append(command)
        return True

    with patch.object(stream, "_write_cli_command", side_effect=_record_command):
        assert await stream.standby(120_000) is True

    assert calls == ["quiesce", "STANDBY_TIMEOUT_MS=120000\nACTION=STANDBY"]


@pytest.mark.asyncio
async def test_standby_fails_when_written_audio_cannot_be_seen_through() -> None:
    """A binary that takes none of the written audio is not parked, so the caller can stop it."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc(quiesced=False)
    stream._connected.set()

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock) as write_command:
        assert await stream.standby(120_000) is False

    write_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_standby_returns_false_when_command_not_delivered() -> None:
    """A standby that does not reach the binary is reported, so the caller can stop the stream."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=False):
        assert await stream.standby(120_000) is False


@pytest.mark.asyncio
async def test_written_audio_waits_in_the_pipe_not_in_a_buffer_of_ours() -> None:
    """
    The stdin of the binary has no write buffer of ours.

    A write then returns once its audio is in the pipe, so a feed that stops for a
    standby or a flush leaves at most that one write to be seen through.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock(closed=False)
    process.start = AsyncMock(return_value=None)

    def consume_task(awaitable: Any) -> MagicMock:
        awaitable.close()
        return MagicMock()

    player.provider.mass.create_task.side_effect = consume_task
    with (
        patch.object(stream, "_build_cli_args", new_callable=AsyncMock, return_value=["binary"]),
        patch(
            "music_assistant.providers.airplay.stream.AsyncProcess", return_value=process
        ) as process_class,
        patch.object(stream.commands_pipe, "create", new_callable=AsyncMock),
    ):
        await stream.connect()

    assert process_class.call_args.kwargs["buffer_stdin"] is False


def test_announce_started_status_records_instant_and_duration() -> None:
    """The started report carries the ACTUAL audible instant and the clip duration."""
    stream = AirPlayStream(_make_player())
    assert not stream._announce_started.is_set()

    assert (
        stream._handle_status_line(
            f"[STATUS] announce_started at_unix_ms={START_UNIX_MS} duration_ms=1800"
        )
        is False
    )

    assert stream._announce_started.is_set()
    assert stream._announce_ack == (START_UNIX_MS, 1800)


def test_announce_started_status_with_unusable_values_reports_zeroes() -> None:
    """Unusable fields land on 0 (unreported) instead of failing the whole answer."""
    stream = AirPlayStream(_make_player())

    stream._handle_status_line("[STATUS] announce_started at_unix_ms=nonsense")

    assert stream._announce_started.is_set()
    assert stream._announce_ack == (0, 0)


@pytest.mark.parametrize(
    ("line", "cancelled"),
    [
        ("[STATUS] announce_done", False),
        ("[STATUS] announce_done cancelled=1", True),
    ],
    ids=["completed", "cancelled"],
)
def test_announce_done_status_sets_done_and_cancelled(line: str, cancelled: bool) -> None:
    """The done report releases the done wait, carrying whether the clip was cut short."""
    stream = AirPlayStream(_make_player())
    assert not stream._announce_done.is_set()

    assert stream._handle_status_line(line) is False

    assert stream._announce_done.is_set()
    assert stream._announce_done_cancelled is cancelled


def test_announce_failed_is_routed_to_the_announce_waiter() -> None:
    """A rejected arm answers both announce waits at once and stays off the connect error."""
    stream = AirPlayStream(_make_player())

    stream._handle_status_line('[STATUS] error code=announce_failed http=0 detail="not playing"')

    assert stream._announce_started.is_set()
    assert stream._announce_done.is_set()
    assert stream._announce_error is not None
    assert stream._announce_error.detail == "not playing"
    # a command failure must not poison how a NEW connection is reported
    assert stream._connect_error is None


def _replacing_stream(answer: str | None) -> tuple[AirPlayStream, AsyncMock]:
    """
    Build a connected stream whose binary answers a REPLACE with the given status line.

    The binary was written 8 s of audio, and acks a FLUSH and a START at once.

    :param answer: The status line the binary answers with, None when it stays silent.
    :return: The stream and the mock its commands are written to.
    """
    stream = AirPlayStream(_make_player())
    cli_proc = _make_cli_proc()
    cli_proc.stdin_bytes_written = 1_411_200
    stream._cli_proc = cli_proc
    stream._connected.set()

    async def write_command(command: str) -> bool:
        if "ACTION=FLUSH" in command:
            stream._handle_status_line("[STATUS] flushed")
        elif "ACTION=START" in command:
            stream._handle_status_line(
                f"[STATUS] started requested_unix_ms={START_UNIX_MS} at_unix_ms={START_UNIX_MS}"
            )
        elif answer is not None:
            stream._handle_status_line(answer)
        return True

    write = AsyncMock(side_effect=write_command)
    stream._write_cli_command = write  # type: ignore[method-assign]
    return stream, write


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "late_bytes"),
    [
        (
            f"[STATUS] replaced requested_bytes=176400 late_bytes=0 head_unix_ms={START_UNIX_MS}",
            0,
        ),
        ("[STATUS] replaced requested_bytes=176400 late_bytes=3528", 3528),
    ],
    ids=["all-of-it", "partly-sent-already"],
)
async def test_replace_sends_the_command_and_returns_what_was_late(
    answer: str, late_bytes: int
) -> None:
    """REPLACE carries the tail and the bytes written, and its answer how much was sent."""
    stream, write = _replacing_stream(answer)

    assert await stream.replace_written_audio(176_400) == late_bytes

    write.assert_awaited_once_with(
        "REPLACE_TAIL_BYTES=176400\nREPLACE_WRITTEN_BYTES=1411200\nACTION=REPLACE"
    )


@pytest.mark.asyncio
async def test_a_refused_replace_returns_none_and_stays_off_the_connect_error() -> None:
    """A refusal answers the command, and does not decide how a new connection is reported."""
    stream, _ = _replacing_stream(
        '[STATUS] error code=replace_failed http=0 detail="input is closed"'
    )

    assert await stream.replace_written_audio(176_400) is None

    assert stream._replace_error is not None
    assert stream._replace_error.detail == "input is closed"
    assert stream._connect_error is None


@pytest.mark.asyncio
async def test_a_replace_the_binary_does_not_answer_returns_none() -> None:
    """A binary without the command ignores it, which shows as no answer in time."""
    stream, write = _replacing_stream(None)

    assert await stream.replace_written_audio(176_400, timeout=0.01) is None

    write.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_replace_does_not_read_the_answer_to_an_earlier_one() -> None:
    """Each command waits for its own answer: what an earlier one left is cleared."""
    stream, _ = _replacing_stream(None)
    stream._handle_status_line("[STATUS] replaced requested_bytes=8 late_bytes=4")
    stream._handle_status_line("[STATUS] error code=replace_failed")

    assert await stream.replace_written_audio(176_400, timeout=0.01) is None

    assert stream._replace_error is None
    assert not stream._replaced.is_set()


@pytest.mark.asyncio
async def test_replace_requires_a_running_connected_stream() -> None:
    """Without a connected binary there is nothing to take audio back from."""
    stream, write = _replacing_stream("[STATUS] replaced requested_bytes=8 late_bytes=0")
    stream._connected.clear()

    assert await stream.replace_written_audio(8) is None

    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_replace_counts_the_audio_written_when_it_is_asked_for() -> None:
    """The tail ends where the audio ended at the call, whatever is written before it is sent."""
    stream, write = _replacing_stream("[STATUS] replaced requested_bytes=176400 late_bytes=0")

    take_back = stream.replace_written_audio(176_400)
    # the audio that replaces the tail is written right away
    cast("MagicMock", stream._cli_proc).stdin_bytes_written += 352_800

    assert await take_back == 0
    write.assert_awaited_once_with(
        "REPLACE_TAIL_BYTES=176400\nREPLACE_WRITTEN_BYTES=1411200\nACTION=REPLACE"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("anchored_again_by", ["flush", "start"])
async def test_a_replace_that_waited_out_a_flush_or_a_start_is_not_sent(
    anchored_again_by: str,
) -> None:
    """
    A REPLACE held up behind an earlier one is dropped when the stream was anchored anew.

    Its counts are of audio a FLUSH emptied: sent after it, the binary would take the
    tail for audio it sent already and drop as much from the audio of the new anchor.
    """
    stream, write = _replacing_stream(None)
    first = asyncio.create_task(stream.replace_written_audio(176_400))
    await asyncio.sleep(0)
    held_up = asyncio.create_task(stream.replace_written_audio(88_200))
    await asyncio.sleep(0)
    assert write.await_count == 1

    if anchored_again_by == "flush":
        assert await stream.flush() is True
    else:
        with patch.object(stream, "_send_current_metadata_without_progress", AsyncMock()):
            await stream.start(START_UNIX_MS, join=True)
    # only now the binary answers the first one
    stream._handle_status_line("[STATUS] replaced requested_bytes=176400 late_bytes=0")

    assert await first == 0
    assert await held_up == 0
    replaces = [call.args[0] for call in write.await_args_list if "REPLACE" in call.args[0]]
    assert replaces == ["REPLACE_TAIL_BYTES=176400\nREPLACE_WRITTEN_BYTES=1411200\nACTION=REPLACE"]


@pytest.mark.asyncio
async def test_a_replace_asked_for_after_a_flush_is_sent() -> None:
    """Audio written for the new anchor is taken back like any other."""
    stream, write = _replacing_stream("[STATUS] replaced requested_bytes=88200 late_bytes=0")
    assert await stream.flush() is True
    cast("MagicMock", stream._cli_proc).stdin_bytes_written += 352_800

    assert await stream.replace_written_audio(88_200) == 0

    assert write.await_args_list[-1].args[0] == (
        "REPLACE_TAIL_BYTES=88200\nREPLACE_WRITTEN_BYTES=1764000\nACTION=REPLACE"
    )


@pytest.mark.asyncio
async def test_announce_sends_the_arm_command() -> None:
    """ANNOUNCE is delivered as the four-line arm the binary expects."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()

    with patch.object(
        stream, "_write_cli_command", new_callable=AsyncMock, return_value=True
    ) as write_command:
        assert await stream.announce("/fake/clip.pcm", START_UNIX_MS, -12) is True

    write_command.assert_awaited_once_with(
        f"ANNOUNCE_FILE=/fake/clip.pcm\nANNOUNCE_AT_UNIX_MS={START_UNIX_MS}\n"
        "ANNOUNCE_DUCK_DB=-12\nACTION=ANNOUNCE"
    )


@pytest.mark.asyncio
async def test_announce_resets_the_previous_answer() -> None:
    """Arming clears every slot so only this arm's answer is read."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    stream._handle_status_line("[STATUS] announce_started at_unix_ms=5 duration_ms=6")
    stream._handle_status_line("[STATUS] announce_done cancelled=1")
    stream._handle_status_line("[STATUS] error code=announce_failed")

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock, return_value=True):
        assert await stream.announce("/fake/clip.pcm", 0, -12) is True

    assert not stream._announce_started.is_set()
    assert not stream._announce_done.is_set()
    assert stream._announce_ack is None
    assert stream._announce_error is None
    assert stream._announce_done_cancelled is False


@pytest.mark.asyncio
async def test_announce_requires_a_running_connected_stream() -> None:
    """An arm on a stream that is not up is refused without touching the pipe."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    # not connected

    with patch.object(stream, "_write_cli_command", new_callable=AsyncMock) as write_command:
        assert await stream.announce("/fake/clip.pcm", 0, -12) is False

    write_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_wait_announce_started_returns_the_ack() -> None:
    """The started wait hands back the acked instant and duration."""
    stream = AirPlayStream(_make_player())

    wait_task = asyncio.create_task(stream.wait_announce_started(1.0))
    await asyncio.sleep(0)
    stream._handle_status_line(
        f"[STATUS] announce_started at_unix_ms={START_UNIX_MS} duration_ms=900"
    )

    assert await wait_task == (START_UNIX_MS, 900)


@pytest.mark.asyncio
async def test_wait_announce_started_resolves_on_done_without_started() -> None:
    """A done (cancelled) without a start means the clip never played: None, right away."""
    stream = AirPlayStream(_make_player())

    wait_task = asyncio.create_task(stream.wait_announce_started(30.0))
    await asyncio.sleep(0)
    stream._handle_status_line("[STATUS] announce_done cancelled=1")

    assert await wait_task is None


@pytest.mark.asyncio
async def test_wait_announce_started_times_out_on_a_silent_binary() -> None:
    """An outdated binary ignores the arm entirely; the bounded wait returns None."""
    stream = AirPlayStream(_make_player())

    assert await stream.wait_announce_started(0) is None


@pytest.mark.asyncio
async def test_wait_announce_started_returns_none_on_reported_failure() -> None:
    """A reported announce failure answers the started wait as a failure, not a timeout."""
    stream = AirPlayStream(_make_player())

    wait_task = asyncio.create_task(stream.wait_announce_started(30.0))
    await asyncio.sleep(0)
    stream._handle_status_line("[STATUS] error code=announce_failed")

    assert await wait_task is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("[STATUS] announce_done", True),
        ("[STATUS] announce_done cancelled=1", False),
        ("[STATUS] error code=announce_failed", False),
    ],
    ids=["completed", "cancelled", "failed"],
)
async def test_wait_announce_done_outcomes(line: str, expected: bool) -> None:
    """Only a completed clip resolves the done wait as True."""
    stream = AirPlayStream(_make_player())

    wait_task = asyncio.create_task(stream.wait_announce_done(1.0))
    await asyncio.sleep(0)
    stream._handle_status_line(line)

    assert await wait_task is expected


@pytest.mark.asyncio
async def test_wait_announce_done_times_out() -> None:
    """The done wait stays bounded (eof can end the status stream mid-clip)."""
    stream = AirPlayStream(_make_player())

    assert await stream.wait_announce_done(0) is False


@pytest.mark.asyncio
async def test_cli_args_streaming_mode_lanes() -> None:
    """
    The streaming-mode pin maps onto the binary's protocol/timing arguments.

    The timing lanes ride --timing on a forced airplay2 protocol, the compat
    mode forces the auth-setup + RAOP flow, RAOP arrives through the protocol
    override exactly as before, and Automatic leaves the route to the binary.
    """
    player = _make_player()
    player.streaming_mode = STREAMING_MODE_AP2_NTP
    args = await _build_args(player)
    assert _arg_value(args, "--protocol") == "airplay2"
    assert _arg_value(args, "--timing") == "ntp"

    player = _make_player()
    player.streaming_mode = STREAMING_MODE_AP2_PTP
    args = await _build_args(player)
    assert _arg_value(args, "--protocol") == "airplay2"
    assert _arg_value(args, "--timing") == "ptp"

    player = _make_player()
    player.streaming_mode = STREAMING_MODE_AP2_COMPAT
    args = await _build_args(player)
    assert _arg_value(args, "--protocol") == "airplay2-compat"
    assert "--timing" not in args

    player = _make_player()
    args = await _build_args(player)
    assert _arg_value(args, "--protocol") == "auto"
    assert "--timing" not in args

    player = _make_player()
    player.streaming_mode = STREAMING_MODE_RAOP
    player.protocol_override = StreamingProtocol.RAOP
    player.protocol = StreamingProtocol.RAOP
    args = await _build_args(player)
    assert _arg_value(args, "--protocol") == "raop"
    assert "--timing" not in args


def test_clock_stall_warns_without_touching_config() -> None:
    """
    A measured PTP stall is reported; the streaming mode stays the user's.

    Even a solo Automatic player is only warned: an automatic switch would
    persist past whatever caused the stall.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    player.stream = stream
    stream._handle_status_line(
        "[STATUS] clock_ready mode=ptp state=stalled streak_ms=0 exchanges=0 "
        "ready_in_ms=0 ready_at_unix_ms=0"
    )
    assert stream._clock_stall_warned is True
    assert player.ptp_clock_stalled_mode == player.streaming_mode
    player.provider.mass.config.set_protocol_value.assert_not_called()
    player.provider.mass.create_task.assert_not_called()

    # a later clock that the receiver answers takes the stall back
    stream._handle_status_line(
        "[STATUS] clock_ready mode=ptp state=ready streak_ms=2000 exchanges=8 "
        "ready_in_ms=0 ready_at_unix_ms=1750000002300"
    )
    assert player.ptp_clock_stalled_mode is None

    # A superseded stream's stalled clock is the newer session resetting it on
    # the receiver, not a verdict about the device: it does not report a
    # speaker that is playing fine as silent.
    superseded_player = _make_player()
    superseded = AirPlayStream(superseded_player)
    superseded_player.stream = AirPlayStream(superseded_player)
    superseded._handle_status_line(
        "[STATUS] clock_ready mode=ptp state=stalled streak_ms=0 exchanges=0 "
        "ready_in_ms=0 ready_at_unix_ms=0"
    )
    assert superseded._clock_stall_warned is False
    assert superseded_player.ptp_clock_stalled_mode != superseded_player.streaming_mode


def test_native_control_failure_warns_once_and_never_touches_config(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A terminal native control failure warns the user once and changes no settings.

    The usual cause is the device dropping off the network, so a persisted
    streaming-mode switch would outlive the dropout; the user stays in control
    of the setting.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    player.stream = stream

    with caplog.at_level(logging.WARNING):
        stream._handle_status_line("[ERROR] AirPlay 2 control channel failed")
        stream._handle_status_line("[ERROR] AirPlay 2 control channel failed")

    assert caplog.text.count("stopped answering native AirPlay 2 control keepalives") == 1
    player.provider.mass.config.set_protocol_value.assert_not_called()
    player.provider.mass.create_task.assert_not_called()

    # a pinned native route gets the same warning, and equally no config write
    pinned_player = _make_player()
    pinned_player.streaming_mode = STREAMING_MODE_AP2_PTP
    pinned = AirPlayStream(pinned_player)
    pinned_player.stream = pinned
    with caplog.at_level(logging.WARNING):
        pinned._handle_status_line("[ERROR] AirPlay 2 control channel failed")
    assert pinned._native_control_failure_warned is True
    pinned_player.provider.mass.config.set_protocol_value.assert_not_called()


def test_compat_route_connection_loss_skips_the_native_keepalive_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The compatibility flow reports a lost connection with the same line, without native keepalives."""
    player = _make_player()
    stream = AirPlayStream(player)
    player.stream = stream
    stream._parse_route_status(
        "[STATUS] route protocol=airplay2 flow=raop-compat timing=ntp buffered=0"
    )

    with caplog.at_level(logging.WARNING):
        stream._handle_status_line("[ERROR] AirPlay 2 control channel failed")

    assert "native AirPlay 2 control keepalives" not in caplog.text


def test_native_control_failure_on_a_superseded_stream_stays_silent() -> None:
    """
    A superseded stream's lost control channel is not reported.

    A second session on the same receiver resets the first one's control
    channel, so the verdict describes the collision, not the device.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    player.stream = AirPlayStream(player)

    stream._handle_status_line("[ERROR] AirPlay 2 control channel failed")

    assert stream._native_control_failure_warned is False
    player.provider.mass.config.set_protocol_value.assert_not_called()


@pytest.mark.parametrize("teardown_flag", ["superseded", "_stopping"])
def test_clock_stall_on_a_stream_being_torn_down_stays_silent(teardown_flag: str) -> None:
    """
    A stream being torn down does not report its stalled clock.

    It stays published until the teardown has its process off the receiver, so a
    clock that stops answering there describes the session going away, not the
    device. Reporting it would send the user after a speaker that is fine.

    :param teardown_flag: How the stream is on its way out - handed to the
        bridge's teardown, or already inside its own stop().
    """
    player = _make_player()
    stream = AirPlayStream(player)
    player.stream = stream
    stream.session = MagicMock()
    stream._start_was_join = True
    setattr(stream, teardown_flag, True)

    stream._handle_status_line(
        "[STATUS] clock_ready mode=ptp state=stalled streak_ms=0 exchanges=0 "
        "ready_in_ms=0 ready_at_unix_ms=0"
    )

    # the one-shot is still there for a stall that does describe the device
    assert stream._clock_stall_warned is False
    stream.session.remove_stalled_joiner.assert_not_called()


@pytest.mark.parametrize("already_warned", [False, True], ids=["first-stall", "warned-before"])
def test_clock_stall_on_a_late_join_removes_the_joiner_from_its_session(
    already_warned: bool,
) -> None:
    """
    A late joiner whose clock stalls is handed to its session for removal.

    The binary reports the stall seconds after the join is in place, so this is
    where the joiner is taken out, also when the stall was warned about before.

    :param already_warned: Whether the stream already warned about a stall.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    player.stream = stream
    stream.session = MagicMock()
    stream._start_was_join = True
    stream._clock_stall_warned = already_warned

    stream._handle_status_line(
        "[STATUS] clock_ready mode=ptp state=stalled streak_ms=0 exchanges=0 "
        "ready_in_ms=0 ready_at_unix_ms=0"
    )

    stream.session.remove_stalled_joiner.assert_called_once_with(player)
    player.provider.mass.create_task.assert_called_once_with(
        stream.session.remove_stalled_joiner.return_value
    )


@pytest.mark.parametrize(
    ("join", "in_session", "state"),
    [
        (False, True, "stalled"),
        (True, False, "stalled"),
        (True, True, "probing"),
    ],
    ids=["origin-start", "sessionless-bridge", "probing"],
)
def test_clock_stall_keeps_anything_but_a_late_joiner_in_place(
    join: bool, in_session: bool, state: str
) -> None:
    """
    Only a stall on a session's late join removes the player.

    An origin member is only warned about, a Sendspin bridge stream has no
    session to leave, and a receiver that probes is not stalled.

    :param join: Whether the last START was a late join.
    :param in_session: Whether the stream belongs to a stream session.
    :param state: The clock_ready state the binary reports.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    player.stream = stream
    session = MagicMock()
    stream.session = session if in_session else None
    stream._start_was_join = join

    stream._handle_status_line(
        f"[STATUS] clock_ready mode=ptp state={state} streak_ms=0 exchanges=1 "
        "ready_in_ms=2000 ready_at_unix_ms=1750000002000"
    )

    session.remove_stalled_joiner.assert_not_called()
    player.provider.mass.create_task.assert_not_called()


@pytest.mark.parametrize("teardown_flag", ["superseded", "_stopping"])
def test_native_control_failure_on_a_stream_being_torn_down_stays_silent(
    teardown_flag: str,
) -> None:
    """
    A stream being torn down does not report its lost control channel.

    It stays published until the teardown has its process off the receiver, so
    owning the player no longer means the failure describes the device: the
    channel is going away because the session is.

    :param teardown_flag: How the stream is on its way out - handed to the
        bridge's teardown, or already inside its own stop().
    """
    player = _make_player()
    stream = AirPlayStream(player)
    player.stream = stream
    setattr(stream, teardown_flag, True)

    stream._handle_status_line("[ERROR] AirPlay 2 control channel failed")

    # the one-shot is still there for a failure that does describe the device
    assert stream._native_control_failure_warned is False


def test_native_control_failure_before_publication_stays_reportable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A failure reported before the stream owns the player does not spend the one-shot.

    A bridge stream is published only once its process has connected, so a
    verdict dropped during that window must not stop the same failure from
    being reported afterwards.
    """
    player = _make_player()
    stream = AirPlayStream(player)

    with caplog.at_level(logging.WARNING):
        stream._handle_status_line("[ERROR] AirPlay 2 control channel failed")
        assert "stopped answering native AirPlay 2 control keepalives" not in caplog.text

        player.stream = stream
        stream._handle_status_line("[ERROR] AirPlay 2 control channel failed")

    assert "stopped answering native AirPlay 2 control keepalives" in caplog.text
    player.provider.mass.config.set_protocol_value.assert_not_called()


def test_unrelated_cli_error_is_not_a_control_channel_verdict() -> None:
    """A different runtime failure does not diagnose the native control route."""
    player = _make_player()
    stream = AirPlayStream(player)
    player.stream = stream

    stream._handle_status_line("[ERROR] AirPlay 2 audio send failed")

    assert stream._native_control_failure_warned is False


@pytest.mark.asyncio
async def test_clock_ready_projection_resolves_the_wait() -> None:
    """A probing receiver reports when its clock becomes usable, from its first probe."""
    stream = AirPlayStream(_make_player())

    assert (
        stream._handle_status_line(
            "[STATUS] clock_ready mode=ptp state=probing streak_ms=0 exchanges=1 "
            f"ready_in_ms=2300 ready_at_unix_ms={START_UNIX_MS}"
        )
        is False
    )

    assert await stream.wait_clock_ready(timeout=0.01) == (
        ClockReadiness.PROJECTED,
        START_UNIX_MS,
    )


@pytest.mark.asyncio
async def test_clock_ready_cold_line_keeps_waiting_for_a_projection() -> None:
    """A receiver that has not probed yet carries no projection, so the wait goes on."""
    stream = AirPlayStream(_make_player())

    stream._handle_status_line(
        "[STATUS] clock_ready mode=ptp state=cold streak_ms=0 exchanges=0 "
        "ready_in_ms=0 ready_at_unix_ms=0"
    )

    assert await stream.wait_clock_ready(timeout=0.01) == (ClockReadiness.UNREPORTED, 0)
    assert not stream._clock_ready.is_set()

    stream._handle_status_line(
        "[STATUS] clock_ready mode=ptp state=ready streak_ms=2400 exchanges=9 "
        f"ready_in_ms=0 ready_at_unix_ms={START_UNIX_MS}"
    )

    assert await stream.wait_clock_ready(timeout=0.01) == (
        ClockReadiness.PROJECTED,
        START_UNIX_MS,
    )


@pytest.mark.asyncio
async def test_clock_ready_ntp_resolves_without_a_projection() -> None:
    """NTP timing has no receiver clock to wait for, so the wait ends with nothing."""
    stream = AirPlayStream(_make_player())

    stream._handle_status_line(
        "[STATUS] clock_ready mode=ntp state=ready streak_ms=0 exchanges=0 "
        f"ready_in_ms=0 ready_at_unix_ms={START_UNIX_MS}"
    )

    assert stream._clock_ready.is_set()
    assert await stream.wait_clock_ready(timeout=0.01) == (ClockReadiness.NOT_APPLICABLE, 0)


@pytest.mark.asyncio
async def test_wait_clock_ready_times_out_for_a_binary_that_never_reports() -> None:
    """A binary that does not report readiness is told apart from one that answered."""
    stream = AirPlayStream(_make_player())

    assert await stream.wait_clock_ready(timeout=0.01) == (ClockReadiness.UNREPORTED, 0)


@pytest.mark.asyncio
async def test_clock_ready_stalled_state_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    """
    A stalled receiver is reported loudly, once per stream session.

    The warning names the player and the PTP ports to check; repeats of the
    same verdict within the session stay quiet.
    """
    grouped_player = _make_player()
    grouped_player.synced_to = "apleader"
    stream = AirPlayStream(grouped_player)
    grouped_player.stream = stream

    with caplog.at_level(logging.DEBUG):
        ended = stream._handle_status_line(
            "[STATUS] clock_ready mode=ptp state=stalled streak_ms=0 exchanges=0 "
            "ready_in_ms=0 ready_at_unix_ms=0"
        )
        stream._handle_status_line(
            "[STATUS] clock_ready mode=ptp state=stalled streak_ms=0 exchanges=0 "
            "ready_in_ms=0 ready_at_unix_ms=0"
        )

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert ended is False
    assert len(warnings) == 1
    assert "Player A" in warnings[0].getMessage()
    assert "319/320" in warnings[0].getMessage()
    assert stream._clock_ready.is_set()
    assert await stream.wait_clock_ready(timeout=0.01) == (ClockReadiness.STALLED, 0)


def test_clock_ready_stall_warning_is_ptp_only(caplog: pytest.LogCaptureFixture) -> None:
    """An NTP-timed session has no clock of ours to answer, so it never reads as a stall."""
    stream = AirPlayStream(_make_player())

    with caplog.at_level(logging.DEBUG):
        stream._handle_status_line(
            "[STATUS] clock_ready mode=ntp state=stalled streak_ms=0 exchanges=0 "
            f"ready_in_ms=0 ready_at_unix_ms={START_UNIX_MS}"
        )

    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []
    assert stream._clock_ready_at_unix_ms == 0


@pytest.mark.parametrize("state", ["cold", "probing", "ready"])
def test_clock_ready_handshake_states_do_not_warn(
    state: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Any state but a stall is a normal step of the clock handshake and stays quiet."""
    stream = AirPlayStream(_make_player())

    with caplog.at_level(logging.DEBUG):
        ended = stream._handle_status_line(
            f"[STATUS] clock_ready mode=ptp state={state} streak_ms=900 exchanges=4 "
            f"ready_in_ms=940 ready_at_unix_ms={START_UNIX_MS}"
        )

    assert ended is False
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []


def test_elapsed_includes_start_position() -> None:
    """Reported progress is the current anchor's media base plus the binary delta."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._start_position = 12.0

    stream._update_elapsed(1.5)

    player.set_state_from_stream.assert_called_once_with(
        state=PlaybackState.PLAYING,
        elapsed_time=13.5,
        stream=stream,
    )


def test_reanchor_status_sets_the_cumulative_total() -> None:
    """Each [STATUS] REANCHOR line carries the authoritative total, so it SETS the shift."""
    stream = AirPlayStream(_make_player())
    assert stream.cumulative_shift_seconds == 0.0

    assert (
        stream._handle_status_line(
            "[STATUS] REANCHOR shifted_frames=67870 total_shifted_frames=67870 sample_rate=44100"
        )
        is False
    )
    assert stream.cumulative_shift_seconds == pytest.approx(67870 / 44100)

    # the second event reports the running total, never a delta to add
    stream._handle_status_line(
        "[STATUS] REANCHOR shifted_frames=67870 total_shifted_frames=135740 sample_rate=44100"
    )
    assert stream.cumulative_shift_seconds == pytest.approx(135740 / 44100)


def test_human_readable_reanchor_warn_is_not_counted() -> None:
    """The binary's warn line accompanies the status line; counting it would double it."""
    stream = AirPlayStream(_make_player())

    ended = stream._handle_status_line(
        "[AP2] Re-anchored after PCM starvation: shifted_frames=67870 lead_frames=77175 count=1"
    )

    assert ended is False
    assert stream.cumulative_shift_seconds == 0.0


def test_reanchor_status_prefers_line_sample_rate() -> None:
    """The sample rate carried on the [STATUS] REANCHOR line wins over the stream format."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream.pcm_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=48000, bit_depth=16
    )

    stream._handle_status_line(
        "[STATUS] REANCHOR shifted_frames=44100 total_shifted_frames=44100 sample_rate=44100"
    )

    # converts at 44100 (from the line), not 48000 (the stream format) -> exactly 1.0s
    assert stream.cumulative_shift_seconds == pytest.approx(1.0)


def test_reanchor_status_is_reported_to_the_session() -> None:
    """A shift reaches the stream session, which checks the group timeline after a stall."""
    stream = AirPlayStream(_make_player())
    stream.session = MagicMock()

    stream._handle_status_line(
        "[STATUS] REANCHOR shifted_frames=77534 total_shifted_frames=77534 sample_rate=44100"
    )

    stream.session.on_member_reanchored.assert_called_once_with()


def test_reanchor_status_ignores_line_without_total() -> None:
    """A [STATUS] REANCHOR line missing the total leaves the shift unchanged."""
    stream = AirPlayStream(_make_player())
    stream.cumulative_shift_seconds = 1.5

    stream._handle_status_line("[STATUS] REANCHOR shifted_frames=67870 sample_rate=44100")

    assert stream.cumulative_shift_seconds == 1.5


@pytest.mark.asyncio
async def test_start_resets_reanchor_shift() -> None:
    """A START re-anchors from scratch, clearing the accumulated shift."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    stream.cumulative_shift_seconds = 3.078

    with patch.object(
        stream,
        "_write_cli_command",
        new_callable=AsyncMock,
        side_effect=_acking_write_cli_command(stream),
    ):
        assert await stream.start(START_UNIX_MS, 0) == START_UNIX_MS

    assert stream.cumulative_shift_seconds == 0.0


@pytest.mark.asyncio
async def test_connect_resets_accumulated_shift() -> None:
    """A fresh cliairplay process starts from a zero playout shift."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream.cumulative_shift_seconds = 5.0
    process = MagicMock(closed=False)
    process.start = AsyncMock(return_value=None)

    def consume_task(awaitable: Any) -> MagicMock:
        awaitable.close()
        task = MagicMock()
        task.done.return_value = True
        return task

    player.provider.mass.create_task.side_effect = consume_task
    with (
        patch.object(stream, "_build_cli_args", new_callable=AsyncMock, return_value=["binary"]),
        patch("music_assistant.providers.airplay.stream.AsyncProcess", return_value=process),
        patch.object(stream.commands_pipe, "create", new_callable=AsyncMock),
    ):
        await stream.connect()

    assert stream.cumulative_shift_seconds == 0.0


@pytest.mark.asyncio
async def test_initial_metadata_skips_artwork() -> None:
    """The pre-connect metadata push cannot delay setup on artwork rendering."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()
    metadata = MagicMock(
        title="Track",
        artist="Artist",
        album="Album",
        duration=180,
        image_url="image",
    )

    with (
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command,
        patch.object(
            stream,
            "_render_and_send_artwork",
            new_callable=AsyncMock,
        ) as send_artwork,
    ):
        await stream.send_metadata(0, metadata, send_artwork=False)

    # the metadata push is followed by an explicit progress anchor, even at
    # zero (receivers like the WiiM Amp gate their rendering on it)
    assert send_command.await_count == 2
    assert "TITLE=Track" in send_command.await_args_list[0].args[0]
    assert send_command.await_args_list[1].args[0].endswith("PROGRESS=0")
    assert stream._last_progress_sent == 0
    send_artwork.assert_not_awaited()


@pytest.mark.asyncio
async def test_metadata_line_breaks_are_replaced() -> None:
    """Line breaks in the metadata text never add lines to the SENDMETA command."""
    player = _make_player()
    player.provider.get_remote_controls.return_value = RemoteControls(
        [
            AirPlayRemoteCommand.PLAY,
            AirPlayRemoteCommand.PAUSE,
        ]
    )
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()
    metadata = MagicMock(
        title="Track\nACTION=PAUSE",
        artist="Artist\r\nVOLUME=0",
        album="Album\r",
        duration=180,
        queue_item_id="item1",
        source_id=None,
        image_url=None,
    )

    with patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command:
        await stream.send_metadata(None, metadata, send_artwork=False)

    assert send_command.await_args_list[0].args[0].splitlines() == [
        "CONTROLS=play,pause",
        "TITLE=Track ACTION=PAUSE",
        "ARTIST=Artist  VOLUME=0",
        "ALBUM=Album",
        "DURATION=180",
        "ITEMID=item1",
        "ACTION=SENDMETA",
    ]


def _track(title: str, image_url: str | None = None) -> MagicMock:
    """Return media of a track of a queue, with the given title and artwork."""
    return MagicMock(
        title=title,
        artist="Artist",
        album="Album",
        duration=180,
        queue_item_id=title,
        source_id=None,
        image_url=image_url,
    )


@pytest.mark.asyncio
async def test_now_playing_carries_the_remote_controls_when_they_changed() -> None:
    """
    An identity push tells the commands to offer only when they changed since they were told.

    A push that does not arrive leaves them to the next one.
    """
    player = _make_player()
    player.provider.get_remote_controls.return_value = RemoteControls(
        [
            AirPlayRemoteCommand.PLAY,
            AirPlayRemoteCommand.STOP,
        ]
    )
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()

    with patch.object(
        stream, "send_cli_command", new_callable=AsyncMock, side_effect=[False, True, True, True]
    ) as send_command:
        for title in ("Lost", "First", "Second"):
            await stream.send_metadata(None, _track(title), send_artwork=False)
        player.provider.get_remote_controls.return_value = RemoteControls(
            [AirPlayRemoteCommand.PLAY]
        )
        await stream.send_metadata(None, _track("Third"), send_artwork=False)

    bundles = [call.args[0] for call in send_command.await_args_list]
    assert [bundle.startswith("CONTROLS=") for bundle in bundles] == [True, True, False, True]
    assert bundles[1].startswith("CONTROLS=play,stop\n")
    assert bundles[3].startswith("CONTROLS=play\n")


@pytest.mark.asyncio
async def test_now_playing_carries_the_shuffle_and_repeat_state() -> None:
    """The state of an offered shuffle or repeat rides along with a push, ahead of the list."""
    player = _make_player()
    player.provider.get_remote_controls.return_value = RemoteControls(
        [AirPlayRemoteCommand.PLAY, AirPlayRemoteCommand.REPEAT], repeat_mode=RepeatMode.ONE
    )
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()

    with patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command:
        await stream.send_metadata(None, _track("Track"), send_artwork=False)

    assert (
        send_command.await_args_list[0]
        .args[0]
        .startswith("REPEAT=one\nCONTROLS=play,repeat\nTITLE=Track\n")
    )


@pytest.mark.asyncio
async def test_a_push_in_flight_while_connecting_carries_the_remote_controls() -> None:
    """
    The first now-playing push the binary gets carries the commands to offer.

    A media update can start a push while the stream connects. It waits out the artwork render
    holding the metadata lock and reaches the binary before the connection path does.
    """
    player = _make_player()
    player.provider.get_remote_controls.return_value = RemoteControls(
        [
            AirPlayRemoteCommand.PLAY,
            AirPlayRemoteCommand.STOP,
        ]
    )
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()
    render_started, render_done = asyncio.Event(), asyncio.Event()
    commands: list[str] = []

    async def render_artwork(_image_url: str, _generation: int) -> tuple[str, None]:
        render_started.set()
        await render_done.wait()
        return "/ma-runtime/artwork.jpg", None

    async def send_cli_command(command: str) -> bool:
        commands.append(command)
        return True

    with (
        patch.object(stream, "_render_artwork_bounded", side_effect=render_artwork),
        patch.object(stream, "send_cli_command", side_effect=send_cli_command),
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=True)),
        patch.object(stream, "_send_current_metadata", new_callable=AsyncMock),
    ):
        push = asyncio.create_task(
            stream.send_metadata(None, _track("Track", "http://example.com/art.jpg"))
        )
        await render_started.wait()
        stream._connected.set()
        connecting = asyncio.create_task(stream.wait_for_connection())
        await asyncio.sleep(0)
        render_done.set()
        await asyncio.gather(push, connecting)

    first_push = next(command for command in commands if "ACTION=SENDMETA" in command)
    assert first_push.startswith("CONTROLS=play,stop\n")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("duration", "queue_item_duration", "told"),
    [(180, None, "180"), (180.0, None, "180"), (180.6, None, "180"), (60, 180.6, "180")],
    ids=["whole", "whole_as_float", "fraction", "fraction_of_the_queue_item"],
)
async def test_metadata_duration_is_sent_in_whole_seconds(
    duration: float, queue_item_duration: float | None, told: str
) -> None:
    """The receiver gets whole seconds, cut like the progress that is sent along with it."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()
    metadata = MagicMock(
        title="Track",
        artist="Artist",
        album="Album",
        duration=duration,
        queue_item_id="item1",
        source_id="queue1" if queue_item_duration else None,
        image_url=None,
    )
    player.provider.mass.player_queues.get_item.return_value = MagicMock(
        streamdetails=None, duration=queue_item_duration
    )

    with patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command:
        await stream.send_metadata(None, metadata, send_artwork=False)

    assert f"DURATION={told}" in send_command.await_args_list[0].args[0].splitlines()


@pytest.mark.asyncio
async def test_wait_for_connection_pushes_metadata_immediately() -> None:
    """
    Track metadata is pushed the instant the binary can receive it.

    Receivers that gate audio rendering on receiving timeline-anchored metadata
    (e.g. Sonos over native AirPlay 2) must not be left silent while a deferred
    push is pending, so the metadata callback runs synchronously on connect
    while only the volume resend stays on the delayed path.
    """
    player = _make_player()
    player.volume_muted = False
    stream = AirPlayStream(player)
    stream._connected.set()  # connection already established
    player.provider.mass.call_later = MagicMock()
    operation_order: list[str] = []

    async def wait_for_reader(_timeout: float) -> bool:
        operation_order.append("reader")
        return True

    metadata_push_kwargs: list[dict[str, Any]] = []

    async def send_current_metadata(**kwargs: Any) -> None:
        operation_order.append("metadata")
        metadata_push_kwargs.append(kwargs)

    with (
        patch.object(stream, "_cli_proc", MagicMock()),  # non-None so the method proceeds
        patch.object(stream.commands_pipe, "wait_for_reader", side_effect=wait_for_reader),
        patch.object(stream, "_send_current_metadata", side_effect=send_current_metadata),
        patch.object(stream, "send_cli_command", return_value=None),  # avoid a real coroutine
    ):
        await stream.wait_for_connection()

    # Nothing is written before the binary has a reader on the command pipe.
    assert operation_order == ["reader", "metadata"]
    # The connect push rides the budgeted artwork bundle (one now-playing
    # rewrite on the device) instead of a bare replace with the artwork
    # chasing it in a second replace moments later — while a render that
    # misses the budget delivers from a background task instead of holding
    # up the START behind this connect.
    assert metadata_push_kwargs == [{"defer_artwork_followup": True}]
    # Metadata pushed synchronously on connect...
    player.on_player_media_updated.assert_called_once_with()
    # ...and never routed through the delayed call_later path.
    deferred_callables = [call.args[1] for call in player.provider.mass.call_later.call_args_list]
    assert player.on_player_media_updated not in deferred_callables
    # The volume resend is still deferred (existing behavior preserved).
    assert player.provider.mass.call_later.call_count == 1
    assert player.provider.mass.call_later.call_args_list[0].args[0] == 2


@pytest.mark.asyncio
async def test_wait_for_connection_tells_the_remote_controls_ahead_of_the_metadata() -> None:
    """
    The receiver learns which commands to offer before the first metadata push.

    Also when they were written before the binary read its command pipe, where they were lost.
    """
    player = _make_player()
    player.provider.get_remote_controls.return_value = RemoteControls(
        [
            AirPlayRemoteCommand.PLAY,
            AirPlayRemoteCommand.STOP,
        ]
    )
    stream = AirPlayStream(player)
    stream._connected.set()
    stream._remote_controls = {"CONTROLS": "play,stop"}
    operation_order: list[str] = []

    async def send_cli_command(command: str) -> bool:
        operation_order.append(command)
        return True

    async def send_current_metadata(**_kwargs: Any) -> None:
        operation_order.append("metadata")

    with (
        patch.object(stream, "_cli_proc", MagicMock()),
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=True)),
        patch.object(stream, "_send_current_metadata", side_effect=send_current_metadata),
        patch.object(stream, "send_cli_command", side_effect=send_cli_command),
    ):
        await stream.wait_for_connection()

    assert operation_order[:2] == ["CONTROLS=play,stop", "metadata"]


@pytest.mark.asyncio
async def test_deferred_volume_resend_reads_the_state_when_it_fires() -> None:
    """The repeated volume push must carry the volume at fire time, not at connect time."""
    player = _make_player()
    player.volume_muted = False
    player.volume_level = 40
    stream = AirPlayStream(player)
    stream._connected.set()  # connection already established
    player.provider.mass.call_later = MagicMock()

    with (
        patch.object(stream, "_cli_proc", MagicMock()),  # non-None so the method proceeds
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=True)),
        patch.object(stream, "_send_current_metadata", new_callable=AsyncMock),
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command,
    ):
        await stream.wait_for_connection()
        send_command.assert_awaited_with("VOLUME=40")
        deferred = player.provider.mass.call_later.call_args_list[0].args[1]

        # a volume change between the connect and the resend firing must survive
        player.volume_level = 75
        await deferred()
        send_command.assert_awaited_with("VOLUME=75")

        # ...and so must a mute
        player.volume_muted = True
        await deferred()

    send_command.assert_awaited_with("VOLUME=0")


@pytest.mark.asyncio
async def test_wait_for_connection_sends_volume_when_player_owns_it() -> None:
    """The initial volume push is sent when this output owns its own volume."""
    player = _make_player()
    player.owns_volume = True
    player.volume_muted = False
    stream = AirPlayStream(player)
    stream._connected.set()

    with (
        patch.object(stream, "_cli_proc", MagicMock()),
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=True)),
        patch.object(stream, "_send_current_metadata", new_callable=AsyncMock),
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command,
    ):
        await stream.wait_for_connection()

    send_command.assert_awaited_with(f"VOLUME={player.volume_level}")


@pytest.mark.asyncio
async def test_wait_for_connection_skips_volume_when_another_control_owns_it() -> None:
    """No unsolicited volume push when another control owns this output's volume."""
    player = _make_player()
    player.owns_volume = False
    player.volume_muted = False
    stream = AirPlayStream(player)
    stream._connected.set()

    with (
        patch.object(stream, "_cli_proc", MagicMock()),
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=True)),
        patch.object(stream, "_send_current_metadata", new_callable=AsyncMock),
        patch.object(stream, "send_remote_controls", new_callable=AsyncMock),
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command,
    ):
        await stream.wait_for_connection()

    send_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_wait_for_connection_sends_volume_when_muted_without_ownership() -> None:
    """A latched mute is still pushed even when another control owns the volume."""
    player = _make_player()
    player.owns_volume = False
    player.volume_muted = True
    stream = AirPlayStream(player)
    stream._connected.set()

    with (
        patch.object(stream, "_cli_proc", MagicMock()),
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=True)),
        patch.object(stream, "_send_current_metadata", new_callable=AsyncMock),
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command,
    ):
        await stream.wait_for_connection()

    send_command.assert_awaited_with("VOLUME=0")


@pytest.mark.asyncio
async def test_wait_for_connection_sends_the_native_level_read_before_connecting() -> None:
    """
    A device that sets a level of its own when a session starts gets its native level.

    The level is the one read afresh before the device was reached, not an older one the
    native protocol held nor the one the device jumped to while the session was set up, and
    it goes out again 2 seconds later.
    """
    player = _make_player()
    player.owns_volume = False
    player.volume_muted = False
    # a level from before the device was turned down on the device itself
    player.native_start_volume = -15.0

    async def refresh_native_start_volume() -> None:
        # the native protocol reads the level of the device afresh before the session starts
        player.native_start_volume = -27.975

    player.refresh_native_start_volume = AsyncMock(side_effect=refresh_native_start_volume)
    stream = AirPlayStream(player)
    process = MagicMock(closed=False)

    async def start_process() -> None:
        # the device jumps to a level of its own as the session is set up
        player.native_start_volume = -12.0

    def consume_task(awaitable: Any) -> MagicMock:
        awaitable.close()
        return MagicMock()

    process.start = AsyncMock(side_effect=start_process)
    player.provider.mass.create_task.side_effect = consume_task
    player.provider.mass.call_later = MagicMock()
    with (
        patch.object(stream, "_build_cli_args", new_callable=AsyncMock, return_value=["binary"]),
        patch("music_assistant.providers.airplay.stream.AsyncProcess", return_value=process),
        patch.object(stream.commands_pipe, "create", new_callable=AsyncMock),
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=True)),
        patch.object(stream, "_send_current_metadata", new_callable=AsyncMock),
        patch.object(stream, "send_remote_controls", new_callable=AsyncMock),
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command,
    ):
        await stream.connect()
        stream._connected.set()
        await stream.wait_for_connection()

    send_command.assert_awaited_once_with("VOLUME_DB=-27.975000")
    player.provider.mass.call_later.assert_called_once_with(
        2, stream._resend_native_start_volume, -27.975, ANY
    )


@pytest.mark.asyncio
async def test_wait_for_connection_sends_no_native_level_once_the_player_was_muted() -> None:
    """A mute given through the native control while the session connects holds the level back."""
    player = _make_player()
    player.owns_volume = False
    player.volume_muted = False
    player.native_start_volume = -27.975
    stream = AirPlayStream(player)
    process = MagicMock(closed=False)

    async def start_process() -> None:
        # the player is muted through its native control as the session is set up
        player.native_start_volume = None

    def consume_task(awaitable: Any) -> MagicMock:
        awaitable.close()
        return MagicMock()

    process.start = AsyncMock(side_effect=start_process)
    player.provider.mass.create_task.side_effect = consume_task
    player.provider.mass.call_later = MagicMock()
    with (
        patch.object(stream, "_build_cli_args", new_callable=AsyncMock, return_value=["binary"]),
        patch("music_assistant.providers.airplay.stream.AsyncProcess", return_value=process),
        patch.object(stream.commands_pipe, "create", new_callable=AsyncMock),
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=True)),
        patch.object(stream, "_send_current_metadata", new_callable=AsyncMock),
        patch.object(stream, "send_remote_controls", new_callable=AsyncMock),
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command,
    ):
        await stream.connect()
        stream._connected.set()
        await stream.wait_for_connection()

    send_command.assert_not_awaited()
    player.provider.mass.call_later.assert_not_called()


@pytest.mark.asyncio
async def test_wait_for_connection_sends_a_level_commanded_since_the_native_level_was_read() -> (
    None
):
    """
    A volume command given through Music Assistant while the session connects wins.

    The native level read before connecting is older than the command, which the native
    protocol may not report yet, so the commanded level goes out, and its repeat is only
    overruled by a command given after it.
    """
    player = _make_player()
    player.owns_volume = False
    player.volume_muted = False
    # level 75, read before connecting
    player.native_start_volume = -7.575
    stream = AirPlayStream(player)
    process = MagicMock(closed=False)
    process.start = AsyncMock()

    def consume_task(awaitable: Any) -> MagicMock:
        awaitable.close()
        return MagicMock()

    player.provider.mass.create_task.side_effect = consume_task
    player.provider.mass.call_later = MagicMock()
    with (
        patch.object(stream, "_build_cli_args", new_callable=AsyncMock, return_value=["binary"]),
        patch("music_assistant.providers.airplay.stream.AsyncProcess", return_value=process),
        patch.object(stream.commands_pipe, "create", new_callable=AsyncMock),
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=True)),
        patch.object(stream, "_send_current_metadata", new_callable=AsyncMock),
        patch.object(stream, "send_remote_controls", new_callable=AsyncMock),
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command,
    ):
        await stream.connect()
        read_at = stream._native_start_volume_read_at
        # level 1, commanded while the session connected
        player.commanded_start_volume.return_value = (-29.775, read_at + 1.0)
        stream._connected.set()
        await stream.wait_for_connection()

    # a command given shortly before the read may still have been queued behind another
    player.commanded_start_volume.assert_called_once_with(read_at - AIRPLAY_QUEUED_VOLUME_COMMAND_S)
    send_command.assert_awaited_once_with("VOLUME_DB=-29.775000")
    player.provider.mass.call_later.assert_called_once_with(
        2, stream._resend_native_start_volume, -29.775, read_at + 1.0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("native_volume", "commanded", "resent"),
    [
        (-27.975, False, True),  # nothing changed
        (-12.0, False, True),  # the device set a level of its own after the first command
        (-22.5, True, False),  # a volume command went through Music Assistant meanwhile
        (None, False, False),  # the player was muted meanwhile
    ],
)
async def test_native_start_volume_goes_out_again_unless_overruled(
    native_volume: float | None, commanded: bool, resent: bool
) -> None:
    """The repeat corrects the device itself, but never undoes a volume set meanwhile."""
    player = _make_player()
    player.native_start_volume = native_volume
    player.volume_commanded_since = MagicMock(return_value=commanded)
    stream = AirPlayStream(player)

    with patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command:
        await stream._resend_native_start_volume(-27.975, 123.0)

    if resent:
        send_command.assert_awaited_once_with("VOLUME_DB=-27.975000")
    else:
        send_command.assert_not_awaited()
    if native_volume is not None:
        player.volume_commanded_since.assert_called_once_with(123.0)


@pytest.mark.asyncio
async def test_wait_for_connection_fails_on_an_unread_command_pipe() -> None:
    """A binary that never attaches to the command pipe can never be anchored: fail the connect."""
    player = _make_player()
    player.logger = MagicMock()
    player.volume_muted = False
    stream = AirPlayStream(player)
    stream._connected.set()
    stream._cli_proc = _make_cli_proc()

    with (
        patch.object(
            stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=False)
        ) as wait_for_reader,
        patch.object(stream, "_send_current_metadata", new_callable=AsyncMock),
        patch.object(stream, "send_cli_command", return_value=None),
        pytest.raises(PlayerCommandFailed, match="command pipe") as err,
    ):
        await stream.wait_for_connection()

    wait_for_reader.assert_awaited_once()
    assert player.display_name in str(err.value)


@pytest.mark.asyncio
async def test_wait_for_connection_stays_quiet_about_a_stopped_stream() -> None:
    """A stream torn down while connecting took its command pipe along, which is no fault."""
    player = _make_player()
    player.logger = MagicMock()
    player.volume_muted = False
    stream = AirPlayStream(player)
    stream._connected.set()
    stream._cli_proc = _make_cli_proc()
    stream._stopping = True

    with (
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=False)),
        patch.object(stream, "_send_current_metadata", new_callable=AsyncMock),
        patch.object(stream, "send_cli_command", return_value=None),
    ):
        await stream.wait_for_connection()

    player.logger.warning.assert_not_called()


@pytest.mark.asyncio
async def test_prepare_artwork_returns_cache_path() -> None:
    """Artwork preparation returns the shared cache path without a per-player copy."""
    player = _make_player()
    stream = AirPlayStream(player)
    image_url = "https://example.com/artwork.png"
    cached_path = "/cache/thumbnails/artwork_flat.jpg"

    with patch(
        "music_assistant.providers.airplay.stream.get_image_thumb_path",
        new=AsyncMock(return_value=cached_path),
    ) as get_thumb_path:
        result = await stream._prepare_artwork(image_url, 1)

    assert result == cached_path
    assert not hasattr(stream, "_artwork_paths")
    get_thumb_path.assert_awaited_once_with(
        stream.mass,
        image_url,
        AIRPLAY_ARTWORK_SIZE,
        "",
        image_format="JPEG",
        flatten_transparency=True,
    )


def _binary_confirms_stop(stream: AirPlayStream) -> AsyncMock:
    """Return a command-pipe write that answers STOP the way the binary does."""

    async def _write(data: bytes) -> bool:
        if data == b"ACTION=STOP\n":
            stream._handle_status_line("[STATUS] stopped")
        return True

    return AsyncMock(side_effect=_write)


@pytest.mark.asyncio
async def test_stop_cleans_up_when_stop_command_fails() -> None:
    """A command-pipe failure cannot skip process and stream cleanup."""
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock()
    process.closed = False
    process.kill = AsyncMock()
    stream._cli_proc = process

    with (
        patch.object(
            stream.commands_pipe,
            "write",
            new_callable=AsyncMock,
            side_effect=OSError("command pipe failed"),
        ),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock) as remove_pipe,
        pytest.raises(OSError, match="command pipe failed"),
    ):
        await stream.stop(force=True)

    assert stream._stopped is True
    assert stream._cleanup_complete is True
    remove_pipe.assert_awaited_once()
    process.kill.assert_awaited_once()
    player.set_state_from_stream.assert_called_once_with(
        state=PlaybackState.IDLE,
        elapsed_time=0,
        stream=stream,
    )


@pytest.mark.asyncio
async def test_stop_awaits_cancelled_stdout_reader() -> None:
    """Stream teardown waits for the stdout reader to release process resources."""
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock()
    process.closed = False
    process.kill = AsyncMock()
    stream._cli_proc = process
    reader_started = asyncio.Event()

    async def _stdout_reader() -> None:
        reader_started.set()
        await asyncio.Event().wait()

    reader_task = asyncio.create_task(_stdout_reader())
    stream._stdout_reader_task = reader_task
    await reader_started.wait()

    with (
        patch.object(stream.commands_pipe, "write", _binary_confirms_stop(stream)),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
    ):
        await stream.stop(force=True)

    assert reader_task.cancelled()
    process.kill.assert_awaited_once()


@pytest.mark.asyncio
async def test_force_stop_does_not_wait_for_artwork_render() -> None:
    """Force-stop tears down immediately while remote artwork rendering finishes."""
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock()
    process.closed = False
    process.kill = AsyncMock()
    stream._cli_proc = process
    metadata = MagicMock(
        title="Track",
        artist="Artist",
        album="Album",
        duration=180,
        image_url="slow-image",
    )
    artwork_started = asyncio.Event()
    release_artwork = asyncio.Event()

    async def _prepare_artwork(_image_url: str, _generation: int) -> str:
        artwork_started.set()
        await release_artwork.wait()
        return "late.jpg"

    with (
        patch.object(stream.commands_pipe, "write", _binary_confirms_stop(stream)),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
        patch.object(
            stream,
            "_prepare_artwork",
            new_callable=AsyncMock,
            side_effect=_prepare_artwork,
        ),
    ):
        metadata_task = asyncio.create_task(stream.send_metadata(0, metadata))
        await artwork_started.wait()
        await asyncio.wait_for(stream.stop(force=True), timeout=0.5)
        release_artwork.set()
        await metadata_task

    assert stream._cleanup_complete is True
    process.kill.assert_awaited_once()


@pytest.mark.asyncio
async def test_force_stop_kills_only_after_the_binary_confirmed_stop() -> None:
    """
    A forced stop leaves the binary time to release the receiver before killing it.

    The binary sends the RTSP TEARDOWN before it confirms STOP; some receivers
    (squeezelite-esp32) only free their output on that TEARDOWN.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    events: list[str] = []
    process = MagicMock()
    process.closed = False
    process.kill = AsyncMock(side_effect=lambda: events.append("kill"))
    stream._cli_proc = process

    async def _confirm_later() -> None:
        await asyncio.sleep(0.05)
        events.append("stopped")
        stream._handle_status_line("[STATUS] stopped")

    with (
        patch.object(stream.commands_pipe, "write", new_callable=AsyncMock, return_value=True),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
    ):
        confirm = asyncio.create_task(_confirm_later())
        # well within the stop ack timeout: the confirmation ends the wait
        await asyncio.wait_for(stream.stop(force=True), timeout=1)
        await confirm

    assert events == ["stopped", "kill"]


@pytest.mark.asyncio
async def test_force_stop_gives_up_on_a_binary_that_never_confirms() -> None:
    """A binary that never confirms STOP is killed once the stop ack timeout runs out."""
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock()
    process.closed = False
    process.kill = AsyncMock()
    stream._cli_proc = process

    with (
        patch("music_assistant.providers.airplay.stream.AIRPLAY_STOP_ACK_TIMEOUT", 0.05),
        patch.object(stream.commands_pipe, "write", new_callable=AsyncMock, return_value=True),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
    ):
        await asyncio.wait_for(stream.stop(force=True), timeout=1)

    process.kill.assert_awaited_once()
    assert stream._cleanup_complete is True


async def _run_stderr_reader_to(
    status_line: str,
) -> tuple[MagicMock, AirPlayStream, AsyncMock, list[Any]]:
    """
    Drive the stderr reader through one terminal status line.

    :param status_line: The line the binary ends the stream with.
    :return: The player, the stream, the mocked command pipe removal and the
        awaitables the stream handed to ``mass.create_task``.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock()
    stream._cli_proc = process
    scheduled: list[Any] = []

    def create_task(target: Any, **_kwargs: Any) -> MagicMock:
        scheduled.append(target)
        return MagicMock()

    player.provider.mass.create_task.side_effect = create_task

    async def _stderr_lines() -> AsyncGenerator[str]:
        yield status_line

    with (
        patch.object(process, "iter_stderr", return_value=_stderr_lines()),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock) as remove_pipe,
    ):
        await stream._stderr_reader()
    return player, stream, remove_pipe, scheduled


@pytest.mark.asyncio
async def test_process_eof_tells_the_binary_to_stop() -> None:
    """
    A stream whose input ended has the binary end the receiver session.

    The binary reports eof once its drain is done but keeps the session open
    awaiting a new START, so the stream stops it instead of only removing the
    command pipe, which would leave the session to the binary's idle timeout.
    """
    player, stream, remove_pipe, scheduled = await _run_stderr_reader_to("[STATUS] eof")

    assert stream._stopped is True
    remove_pipe.assert_not_awaited()
    assert len(scheduled) == 1
    process = cast("MagicMock", stream._cli_proc)
    process.closed = False
    process.write_eof = AsyncMock()
    process.close = AsyncMock()

    with (
        patch.object(
            stream.commands_pipe, "write", new_callable=AsyncMock, return_value=True
        ) as write_pipe,
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock) as remove_pipe,
    ):
        await scheduled[0]

    write_pipe.assert_awaited_once_with(b"ACTION=STOP\n")
    remove_pipe.assert_awaited_once()
    process.close.assert_awaited_once()
    player.schedule_group_rejoin.assert_not_called()


@pytest.mark.asyncio
async def test_process_idle_timeout_cleans_up_command_pipe() -> None:
    """A binary that ended the session on its idle timeout only leaves its pipe behind."""
    player, stream, remove_pipe, scheduled = await _run_stderr_reader_to("[STATUS] idle_timeout")

    assert stream._stopped is True
    remove_pipe.assert_awaited_once()
    assert not scheduled
    player.schedule_group_rejoin.assert_not_called()


async def _run_unexpected_process_death(
    player: MagicMock, *, still_owned: bool = True, connected: bool = True
) -> AirPlayStream:
    """
    Drive the stderr reader through an unexpected process exit.

    :param still_owned: Whether the dying stream is still the player's current
        one. False models a stream a newer session already superseded.
    :param connected: Whether the stream had connected to its device. False models
        a join that failed.
    """
    stream = AirPlayStream(player)
    stream._leave_group = MagicMock()  # type: ignore[method-assign]
    if connected:
        stream._connected.set()
    if still_owned:
        player.stream = stream
    process = MagicMock()
    stream._cli_proc = process

    async def _stderr_lines() -> AsyncGenerator[str]:
        yield "some final log line"

    with (
        patch.object(process, "iter_stderr", return_value=_stderr_lines()),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
    ):
        await stream._stderr_reader()
    return stream


@pytest.mark.asyncio
async def test_unexpected_death_of_synced_child_schedules_rejoin() -> None:
    """A grouped member whose process dies unexpectedly gets a re-join scheduled."""
    player = _make_player()
    player.synced_to = "leader"
    player.group_members = []
    # the leader's other members are captured as fallback candidates in case
    # leadership transfers while the re-join backoff runs
    leader = MagicMock()
    leader.group_members = ["leader", player.protocol_id, "sibling"]
    player.provider.mass.players.get_protocol.return_value = leader

    stream = await _run_unexpected_process_death(player)

    # the player leaves the group of its AirPlay sync leader only: cmd_ungroup
    # acts on the player at the group level, removing the member from its
    # (sync)group over one dead transport
    players_controller = player.provider.mass.players
    stream._leave_group.assert_called_once_with(leader.player, "plplayera0001")  # type: ignore[attr-defined]
    leader.set_members.assert_not_called()
    players_controller.cmd_set_members.assert_not_called()
    players_controller.cmd_ungroup.assert_not_called()
    player.schedule_group_rejoin.assert_called_once_with(["leader", "sibling"], None)
    player.set_state_from_stream.assert_called_once_with(
        state=PlaybackState.IDLE, elapsed_time=0, stream=stream
    )


@pytest.mark.asyncio
async def test_unexpected_death_of_leader_schedules_rejoin_to_members() -> None:
    """A dying leader re-joins towards its surviving members (leadership transfers)."""
    player = _make_player()
    player.synced_to = None
    player.group_members = [player.protocol_id, "child1", "child2"]

    stream = await _run_unexpected_process_death(player)

    # the controller transfers the leadership of the player, so it gets the player id
    stream._leave_group.assert_called_once_with(player.player, "plplayera0001")  # type: ignore[attr-defined]
    player.provider.mass.players.cmd_ungroup.assert_not_called()
    # it leads its members until the controller is done with it
    player.schedule_group_rejoin.assert_called_once_with(
        ["child1", "child2"], None, after=player.provider.mass.create_task.return_value
    )
    # the controller sets the leader's final state (transfer or dissolve)
    player.set_state_from_stream.assert_not_called()


@pytest.mark.asyncio
async def test_death_of_a_stream_that_never_connected_leaves_the_group_without_a_rejoin() -> None:
    """A member whose stream dies before it connected leaves its group, as a failed join."""
    player = _make_player()
    player.synced_to = "leader"
    player.group_members = []
    leader = MagicMock()
    leader.group_members = ["leader", player.protocol_id, "sibling"]
    player.provider.mass.players.get_protocol.return_value = leader

    stream = await _run_unexpected_process_death(player, connected=False)

    stream._leave_group.assert_called_once_with(leader.player, "plplayera0001")  # type: ignore[attr-defined]
    player.schedule_group_rejoin.assert_not_called()
    player.set_state_from_stream.assert_called_once_with(
        state=PlaybackState.IDLE, elapsed_time=0, stream=stream
    )


@pytest.mark.asyncio
async def test_receiver_taken_over_leaves_the_group_without_a_rejoin(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A member whose receiver another sender took over is dropped, not re-joined.

    Re-joining would take the receiver back from the other sender (an iPhone).
    """
    player = _make_player()
    player.synced_to = "leader"
    player.group_members = []
    leader = MagicMock()
    leader.group_members = ["leader", player.protocol_id]
    player.provider.mass.players.get_protocol.return_value = leader
    stream = AirPlayStream(player)
    stream._leave_group = MagicMock()  # type: ignore[method-assign]
    player.stream = stream
    process = MagicMock()
    stream._cli_proc = process

    async def _stderr_lines() -> AsyncGenerator[str]:
        yield "[STATUS] connected"
        yield "[STATUS] receiver_closed"

    with (
        caplog.at_level(logging.INFO),
        patch.object(process, "iter_stderr", return_value=_stderr_lines()),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
    ):
        await stream._stderr_reader()

    stream._leave_group.assert_called_once_with(leader.player, "plplayera0001")
    player.schedule_group_rejoin.assert_not_called()
    player.set_state_from_stream.assert_called_once_with(
        state=PlaybackState.IDLE, elapsed_time=0, stream=stream
    )
    assert "another sender took over" in caplog.text
    assert "stopped unexpectedly" not in caplog.text


@pytest.mark.asyncio
async def test_unexpected_death_of_solo_player_schedules_no_rejoin() -> None:
    """An ungrouped player's process death only marks the player idle."""
    player = _make_player()
    player.synced_to = None
    player.group_members = []

    stream = await _run_unexpected_process_death(player)

    stream._leave_group.assert_not_called()  # type: ignore[attr-defined]
    player.provider.mass.players.cmd_ungroup.assert_not_called()
    player.schedule_group_rejoin.assert_not_called()
    player.set_state_from_stream.assert_called_once_with(
        state=PlaybackState.IDLE, elapsed_time=0, stream=stream
    )


@pytest.mark.asyncio
async def test_unexpected_death_of_static_group_member_drops_member_only() -> None:
    """A static group member's death drops just that member, never the whole group."""
    player = _make_player()
    player.synced_to = "leader"
    player.group_members = []
    # the player is a static member of an actively playing group player, for
    # which cmd_ungroup would release (stop) the WHOLE group
    player.player.active_group = "syncgroup1"
    group_player = MagicMock()
    group_player.static_group_members = ["plplayera0001"]
    leader = MagicMock()
    leader.group_members = ["leader", player.protocol_id]
    player.provider.mass.players.get_player.side_effect = {"syncgroup1": group_player}.get
    player.provider.mass.players.get_protocol.side_effect = {"leader": leader}.get

    stream = await _run_unexpected_process_death(player)

    players_controller = player.provider.mass.players
    stream._leave_group.assert_called_once_with(leader.player, "plplayera0001")  # type: ignore[attr-defined]
    leader.set_members.assert_not_called()
    players_controller.cmd_set_members.assert_not_called()
    players_controller.cmd_ungroup.assert_not_called()
    player.schedule_group_rejoin.assert_called_once_with(["leader"], "syncgroup1")


@pytest.mark.asyncio
async def test_unexpected_death_of_superseded_stream_leaves_the_group_alone() -> None:
    """
    A superseded process dying does not ungroup the player or schedule a re-join.

    Its death is the newer session taking the receiver over, so acting on it
    would tear down the healthy session that replaced it.
    """
    player = _make_player()
    player.synced_to = "leader"
    player.group_members = []
    player.stream = AirPlayStream(player)

    stream = await _run_unexpected_process_death(player, still_owned=False)

    players_controller = player.provider.mass.players
    stream._leave_group.assert_not_called()  # type: ignore[attr-defined]
    players_controller.cmd_ungroup.assert_not_called()
    players_controller.cmd_set_members.assert_not_called()
    player.schedule_group_rejoin.assert_not_called()
    player.set_state_from_stream.assert_not_called()
    assert stream._stopped is True


def _queue_stream(player: MagicMock, source_id: str = "plplayera0001") -> AirPlayStream:
    """Build the published stream of a session that plays the queue of the given source."""
    stream = AirPlayStream(player)
    stream._leave_group = MagicMock()  # type: ignore[method-assign]
    stream._connected.set()
    stream.session = MagicMock()
    stream.session.media = PlayerMedia(uri="flow", source_id=source_id, queue_session_id="session1")
    player.stream = stream
    return stream


async def _end_process(stream: AirPlayStream, last_line: str = "some final log line") -> None:
    """Drive the stderr reader of the stream through the exit of its process."""
    process = MagicMock()
    stream._cli_proc = process

    async def _stderr_lines() -> AsyncGenerator[str]:
        yield last_line

    with (
        patch.object(process, "iter_stderr", return_value=_stderr_lines()),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
        patch.object(stream, "stop", MagicMock()),
    ):
        await stream._stderr_reader()


@pytest.mark.asyncio
async def test_unexpected_death_of_solo_player_restarts_its_queue() -> None:
    """A solo player that loses the stream of its queue asks the queue to restart once."""
    player = _make_player()
    queues = player.provider.mass.player_queues
    queues.restart_lost_flow_stream.return_value = True
    manager = MagicMock()
    manager.attach_mock(player.set_state_from_stream, "set_state_from_stream")
    manager.attach_mock(queues.restart_lost_flow_stream, "restart_lost_flow_stream")
    stream = _queue_stream(player)

    await _end_process(stream)

    player.schedule_group_rejoin.assert_not_called()
    assert manager.mock_calls == [
        call.set_state_from_stream(state=PlaybackState.IDLE, elapsed_time=0, stream=stream),
        call.restart_lost_flow_stream("plplayera0001", "session1"),
    ]


@pytest.mark.asyncio
async def test_takeover_of_solo_player_does_not_restart_its_queue() -> None:
    """A receiver another sender took over is not taken back by a restart."""
    player = _make_player()
    stream = _queue_stream(player)

    await _end_process(stream, "[STATUS] receiver_closed")

    assert stream._receiver_closed is True
    player.provider.mass.player_queues.restart_lost_flow_stream.assert_not_called()
    player.set_state_from_stream.assert_called_once_with(
        state=PlaybackState.IDLE, elapsed_time=0, stream=stream
    )


@pytest.mark.asyncio
async def test_prevent_playback_on_solo_player_does_not_restart_its_queue() -> None:
    """A device that switched to another source is not taken back by a restart."""
    player = _make_player()
    stream = _queue_stream(player)
    stream.prevent_playback = True

    await _end_process(stream)

    player.provider.mass.player_queues.restart_lost_flow_stream.assert_not_called()


@pytest.mark.asyncio
async def test_clean_end_of_solo_player_does_not_restart_its_queue() -> None:
    """A stream that played to its end is no lost stream."""
    player = _make_player()
    stream = _queue_stream(player)

    await _end_process(stream, "[STATUS] eof")

    assert stream.ended_cleanly is True
    player.provider.mass.player_queues.restart_lost_flow_stream.assert_not_called()


@pytest.mark.asyncio
async def test_superseded_stream_of_solo_player_does_not_restart_its_queue() -> None:
    """The death of a stream a newer one replaced says nothing about the queue."""
    player = _make_player()
    stream = _queue_stream(player)
    player.stream = AirPlayStream(player)

    await _end_process(stream)

    player.provider.mass.player_queues.restart_lost_flow_stream.assert_not_called()
    player.set_state_from_stream.assert_not_called()


@pytest.mark.asyncio
async def test_unexpected_death_of_group_member_does_not_restart_a_queue() -> None:
    """A group member that loses the stream of its group gets a re-join, not a restart."""
    player = _make_player()
    player.synced_to = "leader"
    leader = MagicMock()
    leader.group_members = ["leader", player.protocol_id]
    player.provider.mass.players.get_protocol.side_effect = {"leader": leader}.get
    stream = _queue_stream(player, source_id="plleader0001")

    await _end_process(stream)

    player.schedule_group_rejoin.assert_called_once_with(["leader"], None)
    player.provider.mass.player_queues.restart_lost_flow_stream.assert_not_called()


@pytest.mark.asyncio
async def test_unexpected_death_of_sendspin_bridge_stream_does_not_restart_a_queue() -> None:
    """A Sendspin bridge stream has no session of its own, so no queue restarts."""
    player = _make_player()

    await _run_unexpected_process_death(player)

    player.provider.mass.player_queues.restart_lost_flow_stream.assert_not_called()


@pytest.mark.asyncio
async def test_a_lost_stream_does_not_restart_its_queue_as_the_user_who_started_it() -> None:
    """The queue of a lost stream restarts as the server, not as the user who played to it."""
    player = _make_player()
    stream = _queue_stream(player)
    restarters: list[User | None] = []

    def restart_lost_flow_stream(*_args: Any) -> bool:
        restarters.append(get_current_user())
        return True

    player.provider.mass.player_queues.restart_lost_flow_stream.side_effect = (
        restart_lost_flow_stream
    )

    await _connect_within_a_user_command(player, stream)

    assert restarters == [None]


@pytest.mark.asyncio
async def test_process_eof_during_render_does_not_send_artwork() -> None:
    """A cache lookup finishing after EOF cannot send stale artwork."""
    player = _make_player()
    stream = AirPlayStream(player)
    render_started = asyncio.Event()
    release_render = asyncio.Event()

    async def _get_image_thumb_path(*_args: Any, **_kwargs: Any) -> str:
        render_started.set()
        await release_render.wait()
        return "/cache/thumbnails/artwork.jpg"

    with (
        patch(
            "music_assistant.providers.airplay.stream.get_image_thumb_path",
            new_callable=AsyncMock,
            side_effect=_get_image_thumb_path,
        ),
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command,
    ):
        render_task = asyncio.create_task(stream._render_and_send_artwork("image", 1))
        await render_started.wait()
        stream._stopped = True
        release_render.set()
        await render_task

    send_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_metadata_updates_only_send_latest_artwork() -> None:
    """An older slow artwork render cannot overwrite a newer track update."""
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock()
    process.closed = False
    stream._cli_proc = process
    first_render_started = asyncio.Event()
    release_first_render = asyncio.Event()

    old_metadata = MagicMock(
        title="Old track",
        artist="Artist",
        album="Album",
        duration=180,
        image_url="old-image",
    )
    new_metadata = MagicMock(
        title="New track",
        artist="Artist",
        album="Album",
        duration=180,
        image_url="new-image",
    )

    async def _prepare_artwork(image_url: str, _generation: int) -> str:
        if image_url == "old-image":
            first_render_started.set()
            await release_first_render.wait()
            return "old.jpg"
        return "new.jpg"

    with (
        patch.object(stream.commands_pipe, "write", new_callable=AsyncMock) as write_command,
        patch.object(
            stream,
            "_prepare_artwork",
            new_callable=AsyncMock,
            side_effect=_prepare_artwork,
        ),
        patch("music_assistant.providers.airplay.stream.AIRPLAY_ARTWORK_RENDER_TIMEOUT", 0.05),
    ):
        old_task = asyncio.create_task(stream.send_metadata(0, old_metadata))
        await first_render_started.wait()
        new_task = asyncio.create_task(stream.send_metadata(0, new_metadata))
        # the new update supersedes the old render once the old push's render
        # budget lapses and the metadata lock is released
        await new_task
        assert stream._metadata_generation == 2
        release_first_render.set()
        await old_task

    commands = [call.args[0].decode() for call in write_command.await_args_list]
    assert any("TITLE=New track" in command for command in commands)
    assert not any("ARTWORK=old.jpg" in command for command in commands)
    last_bundle = [command for command in commands if command.endswith("ACTION=SENDMETA\n")][-1]
    assert "ARTWORKFILE=new.jpg\n" in last_bundle


@pytest.mark.asyncio
async def test_artwork_url_form_change_does_not_resend_artwork() -> None:
    """Alternating URL forms of the same imageproxy image send artwork only once."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()

    def make_metadata(image_url: str) -> MagicMock:
        return MagicMock(
            corrected_elapsed_time=0,
            queue_item_id="item-1",
            title="Track",
            artist="Artist",
            album="Album",
            duration=180,
            image_url=image_url,
        )

    # the queue session builds the image URL on the stream server base, the
    # player state on the webserver base - same image id behind both forms
    image_id = "ab" * 32
    other_image_id = "cd" * 32
    session_media = make_metadata(
        f"http://192.168.1.5:8097/imageproxy/{image_id}?size=512&fmt=jpeg"
    )
    state_media = make_metadata(f"http://192.168.1.5:8095/imageproxy/{image_id}?size=512&fmt=png")
    other_image_media = make_metadata(
        f"http://192.168.1.5:8095/imageproxy/{other_image_id}?size=512&fmt=png"
    )

    with (
        patch.object(stream.commands_pipe, "write", new_callable=AsyncMock) as write_command,
        patch.object(
            stream,
            "_prepare_artwork",
            new_callable=AsyncMock,
            return_value="/cache/thumb.jpg",
        ) as prepare_artwork,
    ):
        await stream.send_metadata(None, session_media)
        generation_after_first_send = stream._metadata_generation
        # the post-START push (session media) and the media-updated push
        # (player state) alternate on every seek
        await stream.send_metadata(None, state_media)
        await stream.send_metadata(None, session_media)
        assert stream._metadata_generation == generation_after_first_send
        await stream.send_metadata(None, other_image_media)

    commands = [call.args[0].decode() for call in write_command.await_args_list]
    bundled = [command for command in commands if "ARTWORKFILE=" in command]
    resends = [command for command in commands if command.startswith("ARTWORK=")]
    assert len(bundled) == 1
    assert resends == ["ARTWORK=/cache/thumb.jpg\n"]
    assert prepare_artwork.await_count == 2
    assert stream._metadata_artwork_checksum == other_image_id


def test_current_metadata_prefers_state_composition_for_the_same_item() -> None:
    """
    The pushes use core's composed media when it describes the session's item.

    The session media carries the plain queue-item text while the media-updated
    pushes send the state composition (title with version, album fallbacks);
    sending one composition from every path keeps the metadata identity stable.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    session_media = MagicMock(queue_item_id="item-1", title="Track")
    state_media = MagicMock(queue_item_id="item-1", title="Track (Remastered)")
    stream.session = MagicMock(media=session_media)
    player.player.current_media = state_media

    assert stream._current_metadata() is state_media


def test_current_metadata_keeps_session_media_when_state_describes_another_item() -> None:
    """A player state that has not settled on the started item yet cannot leak stale text."""
    player = _make_player()
    stream = AirPlayStream(player)
    session_media = MagicMock(queue_item_id="item-2", title="Next track")
    stream.session = MagicMock(media=session_media)

    player.player.current_media = MagicMock(queue_item_id="item-1", title="Previous track")
    assert stream._current_metadata() is session_media

    player.player.current_media = None
    assert stream._current_metadata() is session_media


def test_current_metadata_without_queue_item_never_swaps_sources() -> None:
    """Media outside an MA queue (no queue item id) is pushed exactly as handed over."""
    player = _make_player()
    stream = AirPlayStream(player)
    session_media = MagicMock(queue_item_id=None, title="Announcement")
    stream.session = MagicMock(media=session_media)
    player.player.current_media = MagicMock(queue_item_id=None, title="Something else")

    assert stream._current_metadata() is session_media


def test_current_metadata_of_a_bridge_stream_is_what_its_player_plays() -> None:
    """
    A Sendspin bridge stream, which has no session, pushes the media its player plays.

    Only a playback of the protocol itself sets its own media, so while the bridge plays that
    media is empty or left over from before.
    """
    player = _make_player()
    player.current_media = MagicMock(queue_item_id="item-0", title="Played before")
    state_media = MagicMock(queue_item_id="item-1", title="Track")
    player.player.current_media = state_media
    stream = AirPlayStream(player)

    assert stream._current_metadata() is state_media


@pytest.mark.asyncio
async def test_a_bridge_stream_shows_what_its_player_plays_from_its_first_start() -> None:
    """
    A Sendspin bridge stream pushes what its player plays on connect, ahead of its first START.

    No media update follows for a track that already plays, so without that push the receiver
    shows the placeholder of the binary. The push after the START and the media updates send
    the same item, so the receiver gets it once.
    """
    player = _make_player()
    player.current_media = None
    media = MagicMock(
        corrected_elapsed_time=0,
        source_id=None,
        queue_item_id="item-1",
        title="Track",
        artist="Artist",
        album="Album",
        duration=180,
        image_url=None,
    )
    player.player.current_media = media
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    tasks: list[asyncio.Task[Any]] = []

    def create_task(target: Any, **_kwargs: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(target)
        tasks.append(task)
        return task

    player.provider.mass.create_task.side_effect = create_task
    with (
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=True)),
        patch.object(
            stream,
            "_write_cli_command",
            new_callable=AsyncMock,
            side_effect=_acking_write_cli_command(stream),
        ) as write_command,
    ):
        await stream.wait_for_connection()
        await stream.start(START_UNIX_MS, 0, join=True)
        await asyncio.gather(*tasks)
        # what the media updates of the player send for the same track
        await stream.send_metadata(0, media)

    commands = [call.args[0] for call in write_command.await_args_list]
    pushes = [index for index, command in enumerate(commands) if "ACTION=SENDMETA" in command]
    starts = [index for index, command in enumerate(commands) if "ACTION=START" in command]
    assert len(pushes) == 1
    assert pushes[0] < starts[0]
    assert "TITLE=Track\n" in commands[pushes[0]]
    assert "ITEMID=item-1\n" in commands[pushes[0]]


def test_current_metadata_of_a_live_source_is_what_it_plays() -> None:
    """A live source names only itself on the session media: the track playing is pushed."""
    player = _make_player()
    stream = AirPlayStream(player)
    session_media = MagicMock(
        queue_item_id=None, media_type=MediaType.AUDIO_SOURCE, title="Spotify Connect (Kitchen)"
    )
    stream.session = MagicMock(media=session_media)
    track = MagicMock(queue_item_id=None, title="The World Is Crowded")
    player.player.current_media = track

    assert stream._current_metadata() is track


@pytest.mark.asyncio
async def test_deferred_artwork_followup_does_not_block_the_metadata_push() -> None:
    """
    A render that misses the bundle budget cannot hold up the connect-time push.

    The identity goes out bare right after the budget, and the ARTWORK delivery
    continues on a background task — the START waiting behind the connect must
    never sit out a slow or stuck image fetch.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()
    release_render = asyncio.Event()

    async def _slow_prepare(*_args: Any, **_kwargs: Any) -> str:
        await release_render.wait()
        return "/cache/thumb.jpg"

    metadata = MagicMock(
        corrected_elapsed_time=0,
        queue_item_id="item-1",
        title="Track",
        artist="Artist",
        album="Album",
        duration=180,
        image_url=f"http://192.168.1.5:8095/imageproxy/{'ab' * 32}?size=512",
    )

    with (
        patch.object(
            stream.commands_pipe, "write", new_callable=AsyncMock, return_value=True
        ) as write_command,
        patch.object(stream, "_prepare_artwork", side_effect=_slow_prepare),
        patch("music_assistant.providers.airplay.stream.AIRPLAY_ARTWORK_RENDER_TIMEOUT", 0.05),
    ):
        async with asyncio.timeout(5):
            await stream.send_metadata(0, metadata, defer_artwork_followup=True)

        # the identity went out bare, without waiting for the render
        commands = [call.args[0].decode() for call in write_command.await_args_list]
        assert any("ACTION=SENDMETA" in command for command in commands)
        assert not any("ARTWORKFILE=" in command for command in commands)
        # the delivery was handed to a background task; run it to completion
        create_task_mock = cast("MagicMock", stream.mass.create_task)
        followup = create_task_mock.call_args.args[0]
        release_render.set()
        await followup
        commands = [call.args[0].decode() for call in write_command.await_args_list]
        assert "ARTWORK=/cache/thumb.jpg\n" in commands


@pytest.mark.asyncio
async def test_metadata_revert_resends_text_after_superseded_artwork() -> None:
    """Reverting while artwork renders restores the previously displayed track text."""
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock()
    process.closed = False
    stream._cli_proc = process
    first_metadata = MagicMock(
        title="First track",
        artist="Artist",
        album="Album",
        duration=180,
        image_url=None,
    )
    second_metadata = MagicMock(
        title="Second track",
        artist="Artist",
        album="Album",
        duration=180,
        image_url="second-image",
    )
    first_checksum = "First track|Artist|Album|180|None"
    stream._metadata_text_checksum = first_checksum
    stream._pending_metadata_checksum = first_checksum
    artwork_started = asyncio.Event()
    release_artwork = asyncio.Event()

    async def _prepare_artwork(_image_url: str, _generation: int) -> str:
        artwork_started.set()
        await release_artwork.wait()
        return "second.jpg"

    with (
        patch.object(stream.commands_pipe, "write", new_callable=AsyncMock) as write_command,
        patch.object(
            stream,
            "_prepare_artwork",
            new_callable=AsyncMock,
            side_effect=_prepare_artwork,
        ),
    ):
        second_task = asyncio.create_task(stream.send_metadata(0, second_metadata))
        await artwork_started.wait()
        revert_task = asyncio.create_task(stream.send_metadata(0, first_metadata))
        await asyncio.sleep(0)
        release_artwork.set()
        await asyncio.gather(second_task, revert_task)

    metadata_commands = [
        call.args[0].decode()
        for call in write_command.await_args_list
        if "ACTION=SENDMETA" in call.args[0].decode()
    ]
    assert "TITLE=Second track" in metadata_commands[0]
    assert "TITLE=First track" in metadata_commands[-1]


@pytest.mark.asyncio
async def test_repeated_metadata_retries_superseded_artwork() -> None:
    """A B-to-C-to-B update sequence still applies B artwork after supersession."""
    player = _make_player()
    stream = AirPlayStream(player)
    process = MagicMock()
    process.closed = False
    stream._cli_proc = process
    initial_text_checksum = "item-initial|Initial|Artist|Album"
    initial_checksum = f"{initial_text_checksum}|initial-image"
    stream._metadata_artwork_checksum = "initial-image"
    stream._metadata_text_checksum = initial_text_checksum
    stream._pending_metadata_checksum = initial_checksum
    metadata_b = MagicMock(
        queue_item_id="item-b",
        title="Track B",
        artist="Artist",
        album="Album",
        duration=180,
        image_url="b-image",
    )
    metadata_c = MagicMock(
        queue_item_id="item-c",
        title="Track C",
        artist="Artist",
        album="Album",
        duration=180,
        image_url="c-image",
    )
    first_artwork_started = asyncio.Event()
    release_first_artwork = asyncio.Event()
    c_artwork_started = asyncio.Event()
    release_c_artwork = asyncio.Event()
    b_render_count = 0

    async def _prepare_artwork(image_url: str, _generation: int) -> str:
        nonlocal b_render_count
        if image_url == "b-image":
            b_render_count += 1
            if b_render_count == 1:
                first_artwork_started.set()
                await release_first_artwork.wait()
                return "b-stale.jpg"
            return "b-final.jpg"
        c_artwork_started.set()
        await release_c_artwork.wait()
        return "c.jpg"

    with (
        patch.object(stream.commands_pipe, "write", new_callable=AsyncMock) as write_command,
        patch.object(
            stream,
            "_prepare_artwork",
            new_callable=AsyncMock,
            side_effect=_prepare_artwork,
        ) as prepare_artwork,
        patch("music_assistant.providers.airplay.stream.AIRPLAY_ARTWORK_RENDER_TIMEOUT", 0.05),
    ):
        first_b_task = asyncio.create_task(stream.send_metadata(0, metadata_b))
        await first_artwork_started.wait()
        c_task = asyncio.create_task(stream.send_metadata(0, metadata_c))
        await c_artwork_started.wait()
        final_b_task = asyncio.create_task(stream.send_metadata(0, metadata_b))
        await final_b_task
        release_first_artwork.set()
        release_c_artwork.set()
        await asyncio.gather(first_b_task, c_task)

    rendered_images = [args.args[0] for args in prepare_artwork.await_args_list]
    commands = [args.args[0].decode() for args in write_command.await_args_list]
    assert rendered_images == ["b-image", "c-image", "b-image"]
    assert "ARTWORK=b-stale.jpg\n" not in commands
    assert "ARTWORK=c.jpg\n" not in commands
    # the final B render completed within the budget, so it rides the bundle
    last_bundle = [command for command in commands if command.endswith("ACTION=SENDMETA\n")][-1]
    assert "ARTWORKFILE=b-final.jpg\n" in last_bundle
    assert stream._metadata_artwork_checksum == "b-image"


@pytest.mark.asyncio
async def test_send_metadata_passes_cached_artwork_path_to_binary() -> None:
    """The staged artwork carries the absolute cache path returned by preparation."""
    player = _make_player()
    stream = AirPlayStream(player)
    metadata = MagicMock(
        duration=180,
        title="Track",
        artist="Artist",
        album="Album",
        image_url="https://example.com/artwork.png",
    )
    cached_path = "/cache/thumbnails/artwork_flat.jpg"
    send_command = AsyncMock()

    with (
        patch.object(stream, "_prepare_artwork", new=AsyncMock(return_value=cached_path)),
        patch.object(stream, "send_cli_command", new=send_command),
    ):
        await stream.send_metadata(None, metadata)

    assert f"ARTWORKFILE={cached_path}\n" in send_command.await_args_list[-1].args[0]


@pytest.mark.asyncio
async def test_track_change_bundles_ready_artwork_into_a_single_push() -> None:
    """A track change whose artwork renders within budget lands as ONE bundled write."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    metadata = MagicMock(
        queue_item_id="item-1",
        duration=180,
        title="Track",
        artist="Artist",
        album="Album",
        image_url="image",
    )

    with (
        patch.object(stream.commands_pipe, "write", new_callable=AsyncMock) as write_command,
        patch.object(stream, "_prepare_artwork", new=AsyncMock(return_value="/cache/art.jpg")),
    ):
        await stream.send_metadata(0, metadata)

    assert write_command.await_count == 2
    lines = write_command.await_args_list[0].args[0].decode().splitlines()
    assert "TITLE=Track" in lines
    assert "ITEMID=item-1" in lines
    # the artwork is staged before the SENDMETA applies the whole bundle
    assert lines[-2:] == ["ARTWORKFILE=/cache/art.jpg", "ACTION=SENDMETA"]
    # the bundle is one write; the explicit progress anchor follows separately
    assert write_command.await_args_list[1].args[0].decode().endswith("PROGRESS=0\n")
    assert stream._last_progress_sent == 0
    assert stream._metadata_artwork_checksum == "image"


@pytest.mark.asyncio
async def test_track_change_artwork_missing_the_budget_follows_as_artwork_command() -> None:
    """A render missing the bundling budget still delivers via ARTWORK once it completes."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    metadata = MagicMock(
        queue_item_id="item-1",
        duration=180,
        title="Track",
        artist="Artist",
        album="Album",
        image_url="image",
    )
    release_render = asyncio.Event()

    async def _prepare_artwork(_image_url: str, _generation: int) -> str:
        await release_render.wait()
        return "/cache/late.jpg"

    with (
        patch.object(stream.commands_pipe, "write", new_callable=AsyncMock) as write_command,
        patch.object(
            stream, "_prepare_artwork", new_callable=AsyncMock, side_effect=_prepare_artwork
        ),
        patch("music_assistant.providers.airplay.stream.AIRPLAY_ARTWORK_RENDER_TIMEOUT", 0.01),
    ):
        push = asyncio.create_task(stream.send_metadata(0, metadata))
        async with asyncio.timeout(2):
            while write_command.await_count == 0:
                await asyncio.sleep(0)
        # the identity bundle went out without artwork once the budget lapsed
        assert stream._metadata_artwork_checksum == ""
        release_render.set()
        await push

    commands = [args.args[0].decode() for args in write_command.await_args_list]
    assert "ARTWORKFILE" not in commands[0]
    assert commands[0].endswith("ACTION=SENDMETA\n")
    assert [command for command in commands if command.startswith("ARTWORK=")] == [
        "ARTWORK=/cache/late.jpg\n"
    ]
    assert stream._metadata_artwork_checksum == "image"


@pytest.mark.asyncio
async def test_pending_start_interrupts_the_artwork_wait() -> None:
    """A pending START releases the bounded artwork wait instead of queueing behind it."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._cli_proc = _make_cli_proc()
    stream._connected.set()
    metadata = MagicMock(
        queue_item_id="item-1",
        duration=180,
        title="Track",
        artist="Artist",
        album="Album",
        image_url="image",
    )
    release_render = asyncio.Event()
    render_started = asyncio.Event()

    async def _prepare_artwork(_image_url: str, _generation: int) -> str:
        render_started.set()
        await release_render.wait()
        return "/cache/late.jpg"

    with (
        patch.object(
            stream,
            "_write_cli_command",
            new_callable=AsyncMock,
            side_effect=_acking_write_cli_command(stream),
        ) as write_command,
        patch.object(
            stream, "_prepare_artwork", new_callable=AsyncMock, side_effect=_prepare_artwork
        ),
    ):
        push = asyncio.create_task(stream.send_metadata(0, metadata))
        await render_started.wait()
        # the metadata push sits in its render budget holding the lock; the
        # START must release that wait instead of losing its anchor lead to it
        assert await stream.start(START_UNIX_MS, 0) == START_UNIX_MS
        release_render.set()
        await push

    commands = [args.args[0] for args in write_command.await_args_list]
    assert commands[0].endswith("ACTION=SENDMETA\n")
    assert "ARTWORKFILE" not in commands[0]
    # the START may only queue behind the push's quick pipe writes (the
    # progress anchor), never behind the artwork render itself
    start_index = next(
        index
        for index, command in enumerate(commands)
        if command.startswith(f"START_UNIX_MS={START_UNIX_MS}")
    )
    assert start_index <= 2
    assert not any("late.jpg" in command for command in commands[:start_index])


@pytest.mark.asyncio
async def test_track_change_starting_mid_track_sends_a_progress_correction() -> None:
    """A track change landing mid-position corrects the timeline after the bundle."""
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    metadata = MagicMock(
        queue_item_id="item-1",
        duration=180,
        title="Track",
        artist="Artist",
        album="Album",
        image_url="image",
    )

    with (
        patch.object(stream.commands_pipe, "write", new_callable=AsyncMock) as write_command,
        patch.object(stream, "_prepare_artwork", new=AsyncMock(return_value="/cache/art.jpg")),
    ):
        await stream.send_metadata(120, metadata)

    commands = [args.args[0].decode() for args in write_command.await_args_list]
    assert len(commands) == 2
    assert commands[0].endswith("ACTION=SENDMETA\n")
    # the push reset the device position to zero, so the mid-track start is
    # corrected right after
    assert commands[1].endswith("PROGRESS=120\n")
    assert stream._last_progress_sent == 120


@pytest.mark.asyncio
async def test_track_change_at_position_zero_still_sends_a_progress_anchor() -> None:
    """
    A track starting at zero still gets an explicit PROGRESS anchor.

    Some receivers gate their rendering on an explicit timeline anchor: a WiiM
    Amp mutes a flushed-and-restarted session a couple of minutes in when no
    PROGRESS ever follows the metadata push, and un-mutes the instant one
    arrives. Relying on SENDMETA's implicit reset to zero is not enough.
    """
    stream = AirPlayStream(_make_player())
    stream._cli_proc = _make_cli_proc()
    metadata = MagicMock(
        queue_item_id="item-1",
        duration=180,
        title="Track",
        artist="Artist",
        album="Album",
        image_url="image",
    )

    with (
        patch.object(stream.commands_pipe, "write", new_callable=AsyncMock) as write_command,
        patch.object(stream, "_prepare_artwork", new=AsyncMock(return_value="/cache/art.jpg")),
    ):
        await stream.send_metadata(0, metadata)

    commands = [args.args[0].decode() for args in write_command.await_args_list]
    assert len(commands) == 2
    assert commands[0].endswith("ACTION=SENDMETA\n")
    assert commands[1].endswith("PROGRESS=0\n")
    assert stream._last_progress_sent == 0


@pytest.mark.asyncio
async def test_failed_artwork_delivery_is_retried() -> None:
    """A dropped ARTWORK command remains pending for the next metadata update."""
    stream = AirPlayStream(_make_player())
    metadata = MagicMock(
        queue_item_id="item-1",
        duration=180,
        title="Track",
        artist="Artist",
        album="Album",
        image_url="image",
    )
    artwork_path = "/cache/thumbnails/artwork.jpg"
    release_render = asyncio.Event()

    async def _prepare_artwork(_image_url: str, _generation: int) -> str:
        # the first render misses the bundling budget, so the artwork goes
        # out through the stand-alone ARTWORK command
        if not release_render.is_set():
            await release_render.wait()
        return artwork_path

    with (
        patch.object(
            stream,
            "_prepare_artwork",
            new_callable=AsyncMock,
            side_effect=_prepare_artwork,
        ) as prepare_artwork,
        patch.object(
            stream,
            "send_cli_command",
            new_callable=AsyncMock,
            side_effect=[True, False, True],
        ) as send_command,
        patch("music_assistant.providers.airplay.stream.AIRPLAY_ARTWORK_RENDER_TIMEOUT", 0.01),
    ):
        first_push = asyncio.create_task(stream.send_metadata(None, metadata))
        async with asyncio.timeout(2):
            while send_command.await_count == 0:
                await asyncio.sleep(0)
        release_render.set()
        await first_push
        assert stream._metadata_artwork_checksum == ""
        await stream.send_metadata(None, metadata)

    assert prepare_artwork.await_count == 2
    assert [args.args[0] for args in send_command.await_args_list].count(
        f"ARTWORK={artwork_path}"
    ) == 2
    assert stream._metadata_artwork_checksum == "image"


@pytest.mark.asyncio
async def test_text_refinement_keeps_delivered_artwork_settled() -> None:
    """A text-only metadata update after delivery does not re-render unchanged art."""
    stream = AirPlayStream(_make_player())
    metadata = MagicMock(
        duration=180,
        title="Track",
        artist="Artist",
        album="Album",
        image_url="image",
    )
    refined = MagicMock(
        queue_item_id=metadata.queue_item_id,
        duration=180,
        title="Track (Remastered)",
        artist="Artist",
        album="Album",
        image_url="image",
    )
    artwork_path = "/cache/thumbnails/artwork.jpg"

    with (
        patch.object(
            stream,
            "_prepare_artwork",
            new_callable=AsyncMock,
            return_value=artwork_path,
        ) as prepare_artwork,
        patch.object(
            stream,
            "send_cli_command",
            new_callable=AsyncMock,
            return_value=True,
        ) as send_command,
    ):
        await stream.send_metadata(None, metadata)
        assert stream._metadata_artwork_checksum == "image"
        # the refinement bumps the metadata generation (pending identity
        # changed), which before the identity settle re-armed the artwork
        await stream.send_metadata(None, refined)

    prepare_artwork.assert_awaited_once()
    commands = [args.args[0] for args in send_command.await_args_list]
    assert sum(f"ARTWORKFILE={artwork_path}\n" in command for command in commands) == 1
    assert "ARTWORKFILE" not in commands[-1]
    assert "TITLE=Track (Remastered)" in commands[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "item_ids",
    [("item-1", "item-2"), (None, None)],
    ids=["queue-items", "audio-source"],
)
async def test_next_track_with_the_same_cover_resends_artwork(
    item_ids: tuple[str | None, str | None],
) -> None:
    """A new now-playing item re-sends a cover it shares with the previous track."""
    stream = AirPlayStream(_make_player())

    def make_metadata(item_id: str | None, title: str) -> MagicMock:
        return MagicMock(
            queue_item_id=item_id,
            duration=180,
            title=title,
            artist="Artist",
            album="Album",
            image_url="album-cover",
        )

    artwork_path = "/cache/thumbnails/album-cover.jpg"

    with (
        patch.object(stream, "_prepare_artwork", new=AsyncMock(return_value=artwork_path)),
        patch.object(
            stream, "send_cli_command", new_callable=AsyncMock, return_value=True
        ) as send_command,
    ):
        await stream.send_metadata(None, make_metadata(item_ids[0], "Track 1"))
        await stream.send_metadata(None, make_metadata(item_ids[1], "Track 2"))

    last_bundle = send_command.await_args_list[-1].args[0]
    assert "TITLE=Track 2\n" in last_bundle
    assert f"ARTWORKFILE={artwork_path}\n" in last_bundle


@pytest.mark.asyncio
async def test_new_item_retries_a_shared_cover_that_missed_its_bundle() -> None:
    """A shared cover whose delivery failed for a new item goes out on its next update."""
    stream = AirPlayStream(_make_player())
    first = MagicMock(
        queue_item_id="item-1",
        duration=180,
        title="Track 1",
        artist="Artist",
        album="Album",
        image_url="album-cover",
    )
    second = MagicMock(
        queue_item_id="item-2",
        duration=180,
        title="Track 2",
        artist="Artist",
        album="Album",
        image_url="album-cover",
    )
    artwork_path = "/cache/thumbnails/album-cover.jpg"

    with (
        patch.object(
            stream,
            "_prepare_artwork",
            new=AsyncMock(side_effect=[artwork_path, None, artwork_path]),
        ),
        patch.object(
            stream, "send_cli_command", new_callable=AsyncMock, return_value=True
        ) as send_command,
    ):
        await stream.send_metadata(None, first)
        await stream.send_metadata(None, second)
        assert "ARTWORK" not in send_command.await_args_list[-1].args[0]
        await stream.send_metadata(10, second)

    commands = [args.args[0] for args in send_command.await_args_list]
    assert f"ARTWORK={artwork_path}" in commands


# --- Structured connect failures reported by the binary ---


@pytest.mark.asyncio
async def test_connect_error_status_line_is_parsed() -> None:
    """The machine-readable failure line is captured with all of its fields."""
    stream = AirPlayStream(_make_player())

    stream._handle_status_line(
        '[STATUS] error code=auth_required http=401 detail="RTSP setup rejected"'
    )

    assert stream._connect_error == CliError("auth_required", 401, "RTSP setup rejected")


@pytest.mark.asyncio
async def test_started_ack_status_line_parsing() -> None:
    """A started ack releases the START wait; a malformed one carries no details."""
    stream = AirPlayStream(_make_player())

    stream._handle_status_line(
        "[STATUS] started requested_unix_ms=1750000000000 at_unix_ms=1750000000004"
    )
    assert stream._started.is_set()
    assert stream._start_ack == (1750000000000, 1750000000004)

    stream._started.clear()
    stream._start_ack = None
    stream._handle_status_line("[STATUS] started requested_unix_ms=garbage at_unix_ms=1")
    assert stream._started.is_set()
    assert stream._start_ack is None


# --- Post-commit anchor verification ---


def test_anchor_corrected_status_line_rebases_the_position() -> None:
    """A correction carrying a content cut moves the reported-position base by it."""
    stream = AirPlayStream(_make_player())
    stream._start_position = 12.0

    ended = stream._handle_status_line(
        "[STATUS] anchor_corrected requested_unix_ms=1750000000000 "
        "from_unix_ms=1750000000400 at_unix_ms=1750000000900 content_cut_ms=500"
    )

    assert ended is False
    assert stream._start_position == 12.5


def test_anchor_corrected_status_line_logs_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    """The correction is logged loudly, including the display name and the delta."""
    stream = AirPlayStream(_make_player())

    with caplog.at_level(logging.WARNING):
        stream._handle_status_line(
            "[STATUS] anchor_corrected requested_unix_ms=0 "
            "from_unix_ms=1750000000400 at_unix_ms=1750000000900 content_cut_ms=500"
        )

    assert "Player A" in caplog.text
    assert "+500 ms" in caplog.text


def test_anchor_corrected_status_line_tolerates_malformed_line() -> None:
    """A malformed anchor_corrected line is dropped instead of raising or rebasing."""
    stream = AirPlayStream(_make_player())
    stream._start_position = 12.0

    ended = stream._handle_status_line("[STATUS] anchor_corrected requested_unix_ms=garbage")

    assert ended is False
    assert stream._start_position == 12.0


def test_content_cut_short_rebases_the_position_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cut that ended early gives back the ms the correction over-advanced the base by."""
    stream = AirPlayStream(_make_player())
    stream._start_position = 12.0
    stream._handle_status_line(
        "[STATUS] anchor_corrected requested_unix_ms=1750000000000 "
        "from_unix_ms=1750000000400 at_unix_ms=1750000000900 content_cut_ms=500"
    )
    assert stream._start_position == 12.5

    with caplog.at_level(logging.WARNING):
        ended = stream._handle_status_line(
            "[STATUS] content_cut requested_ms=500 cut_ms=180 cut_bytes=31752 drain_ms=210"
        )

    assert ended is False
    assert stream._start_position == pytest.approx(12.18)
    assert "AirPlay content cut" in caplog.text
    assert "Player A" in caplog.text
    assert "320 ms short" in caplog.text


def test_content_cut_in_full_leaves_the_position_alone(caplog: pytest.LogCaptureFixture) -> None:
    """A cut that took what it asked for needs no correction and stays quiet."""
    stream = AirPlayStream(_make_player())
    stream._start_position = 12.0
    stream._handle_status_line(
        "[STATUS] anchor_corrected requested_unix_ms=1750000000000 "
        "from_unix_ms=1750000000400 at_unix_ms=1750000000900 content_cut_ms=500"
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        # a few ms below the request is byte quantization, not a short cut
        stream._handle_status_line(
            "[STATUS] content_cut requested_ms=500 cut_ms=498 cut_bytes=87887 drain_ms=505"
        )

    assert stream._start_position == 12.5
    assert caplog.text == ""


def test_content_cut_after_a_new_anchor_is_not_reconciled() -> None:
    """A cut settling after a START must not be taken off that START's absolute base."""
    stream = AirPlayStream(_make_player())
    stream._start_position = 12.0
    stream._handle_status_line(
        "[STATUS] anchor_corrected requested_unix_ms=1750000000000 "
        "from_unix_ms=1750000000400 at_unix_ms=1750000000900 content_cut_ms=500"
    )
    stream.rebase_position(30_000)

    stream._handle_status_line(
        "[STATUS] content_cut requested_ms=500 cut_ms=0 cut_bytes=0 drain_ms=12"
    )

    assert stream._start_position == 30.0


def test_a_moved_position_counts_from_the_start_of_the_stream_itself() -> None:
    """A member that joined later reports what it plays, and tells it to the receiver."""
    player = _make_player()
    player.corrected_elapsed_time = 42.0
    stream = AirPlayStream(player)
    # it joined 30 s into the source, and played 12 s since
    stream._start_position = 30.0
    stream._start_ack = (START_UNIX_MS, START_UNIX_MS + 5)

    with patch.object(stream, "announce_position_at") as announce:
        stream.move_position(100.5)

    assert player.set_state_from_stream.call_args.kwargs["elapsed_time"] == 142.5
    announce.assert_called_once_with(START_UNIX_MS + 5)
    stream._update_elapsed(13.0)
    assert player.set_state_from_stream.call_args.kwargs["elapsed_time"] == 143.5


def test_content_cut_status_line_tolerates_malformed_line() -> None:
    """A malformed content_cut line is dropped instead of raising or rebasing."""
    stream = AirPlayStream(_make_player())
    stream._start_position = 12.0
    stream._handle_status_line(
        "[STATUS] anchor_corrected requested_unix_ms=1750000000000 "
        "from_unix_ms=1750000000400 at_unix_ms=1750000000900 content_cut_ms=500"
    )

    ended = stream._handle_status_line("[STATUS] content_cut requested_ms=500 cut_ms=garbage")

    assert ended is False
    assert stream._start_position == 12.5


def test_clock_verified_status_line_is_debug_logged(caplog: pytest.LogCaptureFixture) -> None:
    """A clock_verified line needs no server action beyond a debug note of the margin."""
    stream = AirPlayStream(_make_player())

    with caplog.at_level(logging.DEBUG):
        ended = stream._handle_status_line("[STATUS] clock_verified margin_ms=42")

    assert ended is False
    assert "42" in caplog.text


@pytest.mark.asyncio
async def test_connect_error_status_line_tolerates_missing_fields() -> None:
    """A failure line without http/detail still yields the reported code."""
    stream = AirPlayStream(_make_player())

    stream._handle_status_line("[STATUS] error code=connect_failed")

    assert stream._connect_error == CliError("connect_failed", 0, "")


@pytest.mark.asyncio
async def test_auth_required_surfaces_password_required_error() -> None:
    """A device asking for a password produces an actionable, translated error."""
    stream = AirPlayStream(_make_player())
    stream._handle_status_line('[STATUS] error code=auth_required http=401 detail="no password"')
    stream._process_ended.set()

    with (
        patch.object(stream, "_cli_proc", MagicMock()),
        pytest.raises(PlayerCommandFailed) as err,
    ):
        await stream.wait_for_connection()

    assert err.value.translation_key == "password_required"


@pytest.mark.asyncio
async def test_auth_failed_surfaces_authentication_failed_error() -> None:
    """A rejected password is reported as an authentication failure, not a timeout."""
    stream = AirPlayStream(_make_player())
    stream._handle_status_line('[STATUS] error code=auth_failed http=401 detail="bad password"')
    stream._process_ended.set()

    with (
        patch.object(stream, "_cli_proc", MagicMock()),
        pytest.raises(PlayerCommandFailed) as err,
    ):
        await stream.wait_for_connection()

    assert err.value.translation_key == "authentication_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["auth_required", "auth_failed"])
async def test_refused_connection_is_not_reported_as_a_password_problem(code: str) -> None:
    """A device that refuses the connection points at its speaker access and pairing, not at a password."""
    stream = AirPlayStream(_make_player())
    stream._handle_status_line(f'[STATUS] error code={code} http=403 detail="refused"')
    stream._process_ended.set()

    with (
        patch.object(stream, "_cli_proc", MagicMock()),
        pytest.raises(PlayerCommandFailed) as err,
    ):
        await stream.wait_for_connection()

    assert err.value.translation_key == "connection_refused"
    assert "speaker access" in str(err.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["auth_required", "auth_failed"])
async def test_refused_connection_never_marks_the_password_invalid(code: str) -> None:
    """
    A refusal must not leave a player demanding a password it may not even have.

    tvOS 26 answers the pairing handshake with 403 for reasons unrelated to any
    secret, and the marker persists across restarts - so latching it there would
    strand the player in a setup flow no password can complete.
    """
    player = _make_player()
    stream = AirPlayStream(player)

    stream._handle_status_line(f'[STATUS] error code={code} http=403 detail="refused"')

    player.set_password_invalid.assert_not_called()


@pytest.mark.asyncio
async def test_pairing_refusal_asks_to_retry_without_marking_the_password() -> None:
    """A device that turns a pairing attempt away for now says nothing about a password."""
    player = _make_player()
    stream = AirPlayStream(player)
    stream._handle_status_line('[STATUS] error code=pairing_refused http=0 detail="backoff"')
    stream._process_ended.set()

    with (
        patch.object(stream, "_cli_proc", MagicMock()),
        pytest.raises(PlayerCommandFailed) as err,
    ):
        await stream.wait_for_connection()

    assert err.value.translation_key == "pairing_refused"
    player.set_password_invalid.assert_not_called()


@pytest.mark.asyncio
async def test_generic_connect_failure_keeps_the_timeout_semantics() -> None:
    """A non-auth failure keeps raising the plain timeout its callers already handle."""
    stream = AirPlayStream(_make_player())
    stream._handle_status_line('[STATUS] error code=connect_failed http=0 detail="no route"')
    stream._process_ended.set()

    with patch.object(stream, "_cli_proc", MagicMock()), pytest.raises(TimeoutError):
        await stream.wait_for_connection()


@pytest.mark.asyncio
async def test_dead_process_fails_the_connect_wait_immediately() -> None:
    """
    A binary that reports no reason at all leaves the wait its plain timeout error.

    It must still end the moment the process is gone instead of running out the
    full connect timeout.
    """
    stream = AirPlayStream(_make_player())
    stream._process_ended.set()  # process died without emitting a [STATUS] error line

    started = asyncio.get_running_loop().time()
    with patch.object(stream, "_cli_proc", MagicMock()), pytest.raises(TimeoutError):
        await stream.wait_for_connection()

    assert asyncio.get_running_loop().time() - started < 1


@pytest.mark.asyncio
async def test_auth_failed_marks_the_stored_password_invalid() -> None:
    """A rejected password is persisted so the player keeps offering its setup action."""
    player = _make_player()
    stream = AirPlayStream(player)

    stream._handle_status_line('[STATUS] error code=auth_failed http=401 detail="bad password"')

    player.set_password_invalid.assert_called_once_with(True)


@pytest.mark.asyncio
async def test_auth_required_also_marks_the_password_as_needed() -> None:
    """
    A device that demanded a password we could not supply flips into setup.

    Devices can enforce a password without announcing it (stale TXT records), so
    the runtime signal must set the marker too - it is the only reliable one.
    """
    player = _make_player()
    stream = AirPlayStream(player)

    stream._handle_status_line('[STATUS] error code=auth_required http=401 detail="no password"')

    player.set_password_invalid.assert_called_once_with(True)


@pytest.mark.asyncio
async def test_plain_connect_failures_leave_the_password_marker_alone() -> None:
    """A non-authentication failure says nothing about the stored password."""
    player = _make_player()
    stream = AirPlayStream(player)

    stream._handle_status_line('[STATUS] error code=connect_failed http=0 detail="no route"')

    player.set_password_invalid.assert_not_called()


@pytest.mark.asyncio
async def test_successful_connect_clears_the_password_marker() -> None:
    """Whatever the device accepted is a working password."""
    player = _make_player()
    stream = AirPlayStream(player)

    stream._handle_status_line("[STATUS] connected")

    assert stream.connected is True
    player.set_password_invalid.assert_called_once_with(False)


# --- Password preflight ---


@pytest.mark.asyncio
async def test_connect_refuses_password_device_without_password_or_credentials() -> None:
    """A password-protected AirPlay 2 device with nothing to authenticate never spawns a process."""
    player = _make_player()
    player.password_required = True
    player.get_setup_value = MagicMock(return_value=None)
    stream = AirPlayStream(player)

    with pytest.raises(PlayerCommandFailed) as err:
        await stream.connect()

    assert err.value.translation_key == "password_required"
    assert stream._cli_proc is None


@pytest.mark.asyncio
async def test_password_preflight_passes_with_password_or_credentials() -> None:
    """Either a configured password or stored credentials let the connect proceed."""
    player = _make_player()
    player.password_required = True
    player.get_setup_value = MagicMock(return_value=None)
    player.device_password = "s3cret"
    AirPlayStream(player)._check_password_preflight()

    # credentials alone are enough: the binary's pair-verify leg may still succeed
    player.device_password = None
    player.get_setup_value = MagicMock(
        side_effect=lambda key, default=None: (
            "ab" * 96 if key == CONF_AIRPLAY_CREDENTIALS else default
        )
    )
    AirPlayStream(player)._check_password_preflight()


@pytest.mark.asyncio
async def test_password_preflight_skipped_for_raop() -> None:
    """The preflight only guards the native AirPlay 2 flow; RAOP carries its own password."""
    player = _make_player()
    player.protocol = StreamingProtocol.RAOP
    player.password_required = True
    player.get_setup_value = MagicMock(return_value=None)

    AirPlayStream(player)._check_password_preflight()


@pytest.mark.asyncio
async def test_accepts_audio_ends_with_the_audio_eof() -> None:
    """
    A stream that was sent its audio EOF keeps running but takes no more audio.

    The EOF closes the binary's stdin for good while the process itself plays out
    and exits, so a warm refill has to read this rather than the process state.
    """
    player = _make_player()
    stream = AirPlayStream(player)
    cli_proc = AsyncProcess(["cat"], stdin=True, stdout=True)
    await cli_proc.start()
    stream._cli_proc = cli_proc
    try:
        assert stream.running
        assert stream.accepts_audio

        await stream.write_audio_eof()

        assert stream.running
        assert not stream.accepts_audio
    finally:
        await cli_proc.close()


@pytest.mark.asyncio
async def test_unexpected_death_of_a_speaker_takes_its_set_out_of_the_group() -> None:
    """A speaker whose process dies leaves the group with its set, which re-joins it."""
    speaker = _make_player()
    speaker.player = None
    airplay_set = MagicMock(protocol_id="apset", synced_to="leader", group_members=[])
    airplay_set.player.player_id = "plset"
    airplay_set.player.active_group = "syncgroup1"
    airplay_set.provider = speaker.provider
    speaker.owner = airplay_set
    leader = MagicMock()
    leader.group_members = ["leader", "apset", "sibling"]
    speaker.provider.mass.players.get_protocol.return_value = leader

    stream = await _run_unexpected_process_death(speaker)

    stream._leave_group.assert_called_once_with(leader.player, "plset")  # type: ignore[attr-defined]
    airplay_set.schedule_group_rejoin.assert_called_once_with(["leader", "sibling"], "syncgroup1")
    speaker.schedule_group_rejoin.assert_not_called()
    speaker.set_state_from_stream.assert_called_once_with(
        state=PlaybackState.IDLE, elapsed_time=0, stream=stream
    )


def test_current_metadata_of_a_speaker_prefers_the_composition_of_its_set() -> None:
    """A speaker pushes the media its set's player composed, as the media updates do."""
    speaker = _make_player()
    speaker.player = None
    airplay_set = MagicMock()
    state_media = MagicMock(queue_item_id="item-1", title="Track (Remastered)")
    airplay_set.player.current_media = state_media
    speaker.owner = airplay_set
    stream = AirPlayStream(speaker)
    stream.session = MagicMock(media=MagicMock(queue_item_id="item-1", title="Track"))

    assert stream._current_metadata() is state_media


@pytest.mark.asyncio
async def test_unexpected_death_of_a_speaker_ends_the_session_of_its_set() -> None:
    """A set that plays on its own and loses a speaker stops, as a player that lost its stream."""
    speaker = _make_player()
    speaker.player = None
    airplay_set = MagicMock(protocol_id="apset", synced_to=None, group_members=[])
    speaker.owner = airplay_set
    session = MagicMock()
    session.feeds_only = MagicMock(return_value=True)
    session.stop = MagicMock(return_value="stop-coro")
    speaker.provider.mass.create_task = MagicMock()

    stream = AirPlayStream(speaker)
    stream.session = session
    stream._leave_group = MagicMock()  # type: ignore[method-assign]
    speaker.stream = stream
    process = MagicMock()
    stream._cli_proc = process

    async def _stderr_lines() -> AsyncGenerator[str]:
        yield "some final log line"

    with (
        patch.object(process, "iter_stderr", return_value=_stderr_lines()),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
    ):
        await stream._stderr_reader()

    session.feeds_only.assert_called_once_with(airplay_set)
    speaker.provider.mass.create_task.assert_any_call("stop-coro")
    airplay_set.schedule_group_rejoin.assert_not_called()


@pytest.mark.asyncio
async def test_a_speaker_lost_without_a_rejoin_takes_its_set_out_of_its_group_for_good() -> None:
    """A speaker of a set lost in a group leaves it with its set, without a return lined up."""
    speaker = _make_player()
    speaker.player = None
    airplay_set = MagicMock(protocol_id="apset", synced_to="leader", group_members=[])
    airplay_set.provider.get_protocol.return_value = MagicMock(group_members=["leader", "apset"])
    speaker.owner = airplay_set
    speaker.provider.mass.create_task = MagicMock()
    stream = AirPlayStream(speaker)
    # the session plays for the other members of the group as well
    stream.session = MagicMock(feeds_only=MagicMock(return_value=False))
    stream._leave_group = MagicMock(return_value="leave-coro")  # type: ignore[method-assign]

    assert stream.handle_stream_loss(rejoin=False) is False

    speaker.provider.mass.create_task.assert_called_once_with("leave-coro")
    airplay_set.schedule_group_rejoin.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("receiver_closed", [False, True])
async def test_the_apple_tv_of_a_set_losing_its_stream_leaves_its_speakers_playing(
    receiver_closed: bool,
) -> None:
    """
    The Apple TV of a set leaves the music alone: no ungroup, no re-join, no state.

    The session decides whether it is added once more: whether another sender took it over.
    """
    apple_tv = _make_player()
    apple_tv.renders_audio = False
    apple_tv.synced_to = "leader"
    session = MagicMock()
    session.end_silent_member = MagicMock(return_value="leave")
    apple_tv.provider.mass.create_task = MagicMock()

    stream = AirPlayStream(apple_tv)
    stream.session = session
    stream._receiver_closed = receiver_closed
    stream._leave_group = MagicMock()  # type: ignore[method-assign]
    apple_tv.stream = stream
    process = MagicMock()
    stream._cli_proc = process

    async def _stderr_lines() -> AsyncGenerator[str]:
        yield "some final log line"

    with (
        patch.object(process, "iter_stderr", return_value=_stderr_lines()),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
    ):
        await stream._stderr_reader()

    session.end_silent_member.assert_called_once_with(apple_tv, taken_over=receiver_closed)
    apple_tv.provider.mass.create_task.assert_called_once_with("leave")
    stream._leave_group.assert_not_called()
    apple_tv.schedule_group_rejoin.assert_not_called()
    apple_tv.set_state_from_stream.assert_not_called()


@pytest.mark.asyncio
async def test_wait_for_connection_sends_no_volume_to_the_apple_tv_of_a_set() -> None:
    """An AirPlay volume writes the level of the Apple TV, which is not heard: none is sent."""
    player = _make_player()
    player.renders_audio = False
    player.owns_volume = True
    player.volume_muted = True
    stream = AirPlayStream(player)
    stream._connected.set()

    with (
        patch.object(stream, "_cli_proc", MagicMock()),
        patch.object(stream.commands_pipe, "wait_for_reader", new=AsyncMock(return_value=True)),
        patch.object(stream, "_send_current_metadata", new_callable=AsyncMock),
        patch.object(stream, "send_remote_controls", new_callable=AsyncMock),
        patch.object(stream, "send_cli_command", new_callable=AsyncMock) as send_command,
    ):
        await stream.wait_for_connection()

    send_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_stereo_pair_losing_the_stream_of_its_first_homepod_stops() -> None:
    """A pair plays on both of its HomePods or not at all, whichever one lost its stream."""
    pair = _make_player()
    pair.speakers = [MagicMock()]
    session = MagicMock()
    session.stop = MagicMock(return_value="stop-coro")
    pair.provider.mass.create_task = MagicMock()

    stream = AirPlayStream(pair)
    stream.session = session
    stream._leave_group = MagicMock()  # type: ignore[method-assign]
    pair.stream = stream
    process = MagicMock()
    stream._cli_proc = process

    async def _stderr_lines() -> AsyncGenerator[str]:
        yield "some final log line"

    with (
        patch.object(process, "iter_stderr", return_value=_stderr_lines()),
        patch.object(stream.commands_pipe, "remove", new_callable=AsyncMock),
    ):
        await stream._stderr_reader()

    pair.provider.mass.create_task.assert_any_call("stop-coro")
