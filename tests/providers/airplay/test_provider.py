"""Unit tests for the AirPlay provider."""

import asyncio
import logging
import time
from collections.abc import Coroutine
from contextlib import AbstractContextManager
from functools import partial
from ipaddress import ip_address
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import EventType, MediaType, PlaybackState, RepeatMode
from music_assistant_models.event import MassEvent
from music_assistant_models.player import PlayerMedia, PlayerSource
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.constants import VERBOSE_LOG_LEVEL
from music_assistant.controllers.players import PlayerController
from music_assistant.helpers.timeline_clock import TimelineClock
from music_assistant.providers.airplay.constants import (
    AIRPLAY_COLD_GROUP_START_LEAD_MS,
    PTP_DAEMON_WARN_BURST,
    PTP_DAEMON_WARN_WINDOW,
    AirPlayRemoteCommand,
    ClockReadiness,
    StreamingProtocol,
)
from music_assistant.providers.airplay.helpers import RemoteControls
from music_assistant.providers.airplay.player import AirPlayPlayer
from music_assistant.providers.airplay.provider import ENV_PYATV_DEBUG, AirPlayProvider
from music_assistant.providers.airplay.stream import AirPlayStream
from music_assistant.providers.airplay.stream_session import AirPlayStreamSession
from music_assistant.providers.airplay_receiver import (
    airplay_receiver_mdns_host,
    airplay_receiver_ports,
)

INSTANCE_ID = "airplay"
START_UNIX_MS = 1_750_000_000_000

# A representative readiness line emitted by `cliairplay --ptp-daemon` on the
# real device (from a live DEBUG log) once it has bound 319/320 and opened its
# control channel.
DAEMON_UP_LINE = (
    "[15:44:56.101] ap2_ptp_run_daemon:1467 [PTP] daemon up: engine on 319/320, "
    "clock in /cliairplay-ptp, control on 127.0.0.1:9010"
)


def _make_provider() -> AirPlayProvider:
    """Build a bare provider wired to a mocked Music Assistant instance."""
    prov = AirPlayProvider.__new__(AirPlayProvider)
    prov.mass = MagicMock()
    prov.logger = logging.getLogger("test.airplay.provider")
    prov.config = MagicMock()
    prov.config.instance_id = INSTANCE_ID
    return prov


def _remote_command_player(bridge_target: str | None) -> tuple[AirPlayProvider, MagicMock]:
    """Build a provider and a playing AirPlay protocol attached to a player."""
    prov = _make_provider()
    players = cast("MagicMock", prov.mass).players
    players.get_playback_owner.side_effect = partial(PlayerController.get_playback_owner, players)
    prov._bridge_manager = MagicMock()
    prov._bridge_manager.get_transport_command_target.return_value = bridge_target
    airplay_player = MagicMock()
    airplay_player.protocol_id = "apc43875e9e53a"
    airplay_player.player.player_id = "plc43875e9e53a"
    airplay_player.playback_state = PlaybackState.PLAYING
    airplay_player.owner = airplay_player
    return prov, airplay_player


def test_remote_pause_routes_to_sendspin_session() -> None:
    """A bridged device pause targets the player the Sendspin bridge names."""
    prov, airplay_player = _remote_command_player("sendspin-session")

    prov.handle_remote_command(airplay_player, AirPlayRemoteCommand.PAUSE)

    bridge_manager = cast("MagicMock", prov._bridge_manager)
    bridge_manager.get_transport_command_target.assert_called_once_with("apc43875e9e53a")
    cast("MagicMock", prov.mass.players).cmd_pause.assert_called_once_with("sendspin-session")


def test_remote_pause_keeps_normal_airplay_routing() -> None:
    """Without a bridge owning the stream, the pause targets the player of the protocol."""
    prov, airplay_player = _remote_command_player(None)

    prov.handle_remote_command(airplay_player, AirPlayRemoteCommand.PAUSE)

    cast("MagicMock", prov.mass.players).cmd_pause.assert_called_once_with("plc43875e9e53a")


def test_remote_command_of_an_unattached_protocol_is_dropped() -> None:
    """A protocol without a player has nothing a command could address."""
    prov, airplay_player = _remote_command_player(None)
    airplay_player.player = None

    prov.handle_remote_command(airplay_player, AirPlayRemoteCommand.PAUSE)

    cast("MagicMock", prov.mass.players).cmd_pause.assert_not_called()


async def test_unload_awaits_cancelled_ptp_stdout_reader() -> None:
    """Provider unload waits for its cancelled PTP stdout reader before process cleanup."""
    prov = AirPlayProvider.__new__(AirPlayProvider)
    prov.mass = MagicMock()
    prov._ptp_daemon_ready = None
    prov._ptp_daemon = None
    prov._dacp_server = MagicMock()
    prov._dacp_server.__bool__.return_value = False
    prov._dacp_info = MagicMock()
    prov._dacp_info.__bool__.return_value = False
    reader_started = asyncio.Event()

    async def _stdout_reader() -> None:
        reader_started.set()
        await asyncio.Event().wait()

    reader_task = asyncio.create_task(_stdout_reader())
    prov._ptp_daemon_stdout_task = reader_task
    await reader_started.wait()

    await prov.unload()

    assert reader_task.cancelled()


# --- DACP service ----------------------------------------------------------------


def _dacp_provider() -> AirPlayProvider:
    """Build a bare provider with a DACP id and a publish IP."""
    prov = _make_provider()
    prov.dacp_id = "AABBCCDD11223344"
    prov.mass.streams.publish_ip = "192.168.1.10"
    return prov


async def test_dacp_service_is_announced_under_a_host_name_of_its_own() -> None:
    """The DACP service points at a host name only MA answers for, carrying the publish IP."""
    prov = _dacp_provider()

    info = await prov._create_dacp_service_info(39831)

    assert info.server == "ma-dacp-aabbccdd11223344.local."
    assert info.parsed_addresses() == ["192.168.1.10"]
    assert {record.name for record in info.dns_addresses()} == {info.server}


async def test_dacp_service_keeps_its_name_port_and_txt_record() -> None:
    """The DACP service is named after the DACP id and announces the DACP server port."""
    prov = _dacp_provider()

    info = await prov._create_dacp_service_info(39831)

    assert info.name == "iTunes_Ctrl_AABBCCDD11223344._dacp._tcp.local."
    assert info.port == 39831
    assert info.decoded_properties == {
        "txtvers": "1",
        "Ver": "63B5E5C0C201542E",
        "DbId": "63B5E5C0C201542E",
        "OSsi": "0x1F5",
    }


# --- Shared PTP clock daemon: readiness signal ---------------------------------


def _ptp_provider() -> AirPlayProvider:
    """Build a bare provider with just a logger for PTP readiness tests."""
    prov = AirPlayProvider.__new__(AirPlayProvider)
    prov.logger = logging.getLogger("test.airplay.provider")
    prov._ptp_daemon = None
    prov._ptp_daemon_ready = None
    prov._speakers = {}
    return prov


def _live_ptp_daemon() -> MagicMock:
    """Build a process mock that remains alive until its wait task is cancelled."""
    daemon = MagicMock()
    daemon.closed = False
    daemon.returncode = None

    async def _wait_forever() -> int:
        await asyncio.Event().wait()
        return 0

    daemon.wait = AsyncMock(side_effect=_wait_forever)
    return daemon


async def test_ptp_daemon_spawn_advertises_dacp_identity() -> None:
    """The spawned PTP daemon is handed the provider's DACP id as its clock identity."""
    prov = _ptp_provider()
    prov.dacp_id = "AABBCCDD11223344"
    prov.mass = MagicMock()
    prov.mass.streams.get_source_ip = AsyncMock(return_value=None)
    prov.mass.timeline_clock = clock = TimelineClock()
    clock.set_rate(857_000)
    # The spawn mirrors the live logger level into --debug flags; pin the
    # level so suite ordering (other tests raising verbosity) cannot leak
    # extra args into this assertion.
    prov.logger.setLevel(logging.INFO)

    def _consume_task(coro: object) -> MagicMock:
        if asyncio.iscoroutine(coro):
            coro.close()
        return MagicMock()

    prov.mass.create_task.side_effect = _consume_task

    with (
        patch(
            "music_assistant.providers.airplay.provider.get_cli_binary",
            AsyncMock(return_value="/bin/cliairplay"),
        ),
        patch("music_assistant.providers.airplay.provider.AsyncProcess") as process_cls,
    ):
        process_cls.return_value.start = AsyncMock(return_value=None)
        await prov._start_ptp_daemon()

    assert process_cls.call_args.args[0] == [
        "/bin/cliairplay",
        "--ptp-daemon",
        "--dacp",
        "AABBCCDD11223344",
        "--clock-offset-ns",
        str(clock.offset_ns + clock.unix_offset_ns),
        "--clock-rate-ppb",
        "857000",
    ]


async def test_ptp_daemon_spawn_pins_operator_configured_interface() -> None:
    """One daemon serves every player, so only an explicit operator pin narrows it."""
    prov = _ptp_provider()
    prov.dacp_id = "AABBCCDD11223344"
    prov.mass = MagicMock()
    prov.mass.streams.get_source_ip = AsyncMock(return_value="192.168.1.5")
    prov.logger.setLevel(logging.INFO)

    def _consume_task(coro: object) -> MagicMock:
        if asyncio.iscoroutine(coro):
            coro.close()
        return MagicMock()

    prov.mass.create_task.side_effect = _consume_task

    with (
        patch(
            "music_assistant.providers.airplay.provider.get_cli_binary",
            AsyncMock(return_value="/bin/cliairplay"),
        ),
        patch("music_assistant.providers.airplay.provider.AsyncProcess") as process_cls,
    ):
        process_cls.return_value.start = AsyncMock(return_value=None)
        await prov._start_ptp_daemon()

    args = process_cls.call_args.args[0]
    assert args[args.index("--if") + 1] == "192.168.1.5"
    prov.mass.streams.get_source_ip.assert_awaited_once_with()


async def test_ptp_daemon_spawn_quiet_at_debug_level() -> None:
    """A normal debug session keeps the daemon quiet (no per-packet tracing)."""
    prov = _ptp_provider()
    prov.dacp_id = "AABBCCDD11223344"
    prov.mass = MagicMock()
    prov.mass.streams.get_source_ip = AsyncMock(return_value=None)
    prov.logger.setLevel(logging.DEBUG)

    def _consume_task(coro: object) -> MagicMock:
        if asyncio.iscoroutine(coro):
            coro.close()
        return MagicMock()

    prov.mass.create_task.side_effect = _consume_task

    with (
        patch(
            "music_assistant.providers.airplay.provider.get_cli_binary",
            AsyncMock(return_value="/bin/cliairplay"),
        ),
        patch("music_assistant.providers.airplay.provider.AsyncProcess") as process_cls,
    ):
        process_cls.return_value.start = AsyncMock(return_value=None)
        await prov._start_ptp_daemon()

    assert "--debug" not in process_cls.call_args.args[0]


async def test_ptp_daemon_spawn_traces_at_verbose_level() -> None:
    """The daemon's per-packet trace needs verbose logging AND the opt-in toggle."""
    prov = _ptp_provider()
    prov.dacp_id = "AABBCCDD11223344"
    prov.mass = MagicMock()
    prov.mass.streams.get_source_ip = AsyncMock(return_value=None)
    prov.logger.setLevel(VERBOSE_LOG_LEVEL)
    prov.config = MagicMock()
    prov.config.get_value = MagicMock(return_value=True)

    def _consume_task(coro: object) -> MagicMock:
        if asyncio.iscoroutine(coro):
            coro.close()
        return MagicMock()

    prov.mass.create_task.side_effect = _consume_task

    with (
        patch(
            "music_assistant.providers.airplay.provider.get_cli_binary",
            AsyncMock(return_value="/bin/cliairplay"),
        ),
        patch("music_assistant.providers.airplay.provider.AsyncProcess") as process_cls,
    ):
        process_cls.return_value.start = AsyncMock(return_value=None)
        await prov._start_ptp_daemon()

    assert process_cls.call_args.args[0][-2:] == ["--debug", "10"]

    # Without the opt-in the daemon stays quiet even on a verbose session
    # (its ~10 lines/s timing trace would otherwise flood every verbose log).
    prov.config.get_value = MagicMock(return_value=False)
    with (
        patch(
            "music_assistant.providers.airplay.provider.get_cli_binary",
            AsyncMock(return_value="/bin/cliairplay"),
        ),
        patch("music_assistant.providers.airplay.provider.AsyncProcess") as process_cls,
    ):
        process_cls.return_value.start = AsyncMock(return_value=None)
        await prov._start_ptp_daemon()
    assert "--debug" not in process_cls.call_args.args[0]


def test_pyatv_logging_quiet_at_debug_level() -> None:
    """A normal debug session keeps pyatv's own (very chatty) logging quiet."""
    prov = _ptp_provider()
    prov.logger.setLevel(logging.DEBUG)

    prov._set_pyatv_log_level()

    # pyatv debug output is dropped; only INFO and above pass through
    assert logging.getLogger("pyatv").level == logging.INFO


def test_pyatv_logging_quiet_at_verbose_level() -> None:
    """A verbose session keeps pyatv's protocol chatter out of the log too."""
    prov = _ptp_provider()
    prov.logger.setLevel(VERBOSE_LOG_LEVEL)

    prov._set_pyatv_log_level()

    # verbose is there to surface our own diagnostics, not pyatv's protocol dumps
    assert logging.getLogger("pyatv").level == logging.INFO


def test_pyatv_logging_traces_with_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dedicated opt-in releases pyatv's own debug logging."""
    prov = _ptp_provider()
    prov.logger.setLevel(VERBOSE_LOG_LEVEL)
    monkeypatch.setenv(ENV_PYATV_DEBUG, "1")

    prov._set_pyatv_log_level()

    assert logging.getLogger("pyatv").level == logging.DEBUG


def test_ptp_daemon_ready_event_set_on_daemon_up_line() -> None:
    """The readiness event is set when the daemon prints its 'daemon up' line."""
    prov = _ptp_provider()
    prov._ptp_daemon_ready = asyncio.Event()

    prov._handle_ptp_daemon_line(DAEMON_UP_LINE)

    assert prov._ptp_daemon_ready.is_set()


def test_ptp_daemon_line_without_marker_leaves_event_clear() -> None:
    """A normal daemon log line does not trip the readiness event."""
    prov = _ptp_provider()
    prov._ptp_daemon_ready = asyncio.Event()

    prov._handle_ptp_daemon_line(
        "[15:44:56.101] ap2_ptp_engine_start:1173 [PTP] Engine started on UDP 319/320"
    )

    assert not prov._ptp_daemon_ready.is_set()


def test_ptp_daemon_line_handler_tolerates_no_event() -> None:
    """The line handler is a no-op for readiness before any daemon has started."""
    prov = _ptp_provider()  # _ptp_daemon_ready is None
    # Must not raise even when the readiness gate does not exist yet.
    prov._handle_ptp_daemon_line(DAEMON_UP_LINE)


def test_ptp_daemon_problem_lines_are_rate_limited(caplog: pytest.LogCaptureFixture) -> None:
    """A repeating trace line matching a marker must not fill the log at WARNING."""
    prov = _ptp_provider()
    trace = "[15:44:56.101] [PTP] slave offset seq=7 error=0.000012"

    with caplog.at_level(logging.WARNING):
        for _ in range(PTP_DAEMON_WARN_BURST + 20):
            prov._handle_ptp_daemon_line(trace)

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == PTP_DAEMON_WARN_BURST


def test_ptp_daemon_reports_what_it_suppressed(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count of suppressed lines is reported once the window rolls over."""
    prov = _ptp_provider()
    trace = "[15:44:56.101] [PTP] slave offset seq=7 error=0.000012"
    clock = 1000.0
    monkeypatch.setattr("music_assistant.providers.airplay.provider.time.monotonic", lambda: clock)

    with caplog.at_level(logging.WARNING):
        for _ in range(PTP_DAEMON_WARN_BURST + 3):
            prov._handle_ptp_daemon_line(trace)
        caplog.clear()
        clock += PTP_DAEMON_WARN_WINDOW + 1
        prov._handle_ptp_daemon_line(trace)

    messages = [record.getMessage() for record in caplog.records]
    assert any("3 further problem line(s) were suppressed" in message for message in messages)
    # and the window reopens for real problems
    assert any(message.endswith(trace) for message in messages)


def test_ptp_daemon_warn_window_runs_from_its_first_line(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """time.monotonic() counts from boot, so a server started early must still get a full window."""
    prov = _ptp_provider()
    trace = "[15:44:56.101] [PTP] slave offset seq=7 error=0.000012"
    clock = 5.0  # five seconds of uptime
    monkeypatch.setattr("music_assistant.providers.airplay.provider.time.monotonic", lambda: clock)
    for _ in range(PTP_DAEMON_WARN_BURST + 2):
        prov._handle_ptp_daemon_line(trace)

    # 56s into the window, so it must not have rolled over yet
    clock += PTP_DAEMON_WARN_WINDOW - 4
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        prov._handle_ptp_daemon_line(trace)

    assert caplog.text == ""


def test_ptp_daemon_restart_gets_a_fresh_warning_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A replacement daemon's startup failure must not be eaten by the old one's budget."""
    prov = _ptp_provider()
    for _ in range(PTP_DAEMON_WARN_BURST + 2):
        prov._handle_ptp_daemon_line("[15:44:56.101] [PTP] slave offset seq=7 error=0.000012")

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        prov._reset_ptp_daemon_warn_budget()
        prov._handle_ptp_daemon_line("[15:44:57.002] [PTP] Cannot bind UDP 319: Permission denied")

    messages = [record.getMessage() for record in caplog.records]
    assert any("2 further problem line(s) from the previous daemon" in m for m in messages)
    assert any("Cannot bind UDP 319" in m for m in messages)


async def test_diagnostics_report_daemon_readiness_and_per_stream_route() -> None:
    """A live daemon that never bound its ports must not read as healthy timing."""
    prov = _ptp_provider()
    prov._dacp_server = MagicMock(is_serving=MagicMock(return_value=True))
    prov._ptp_daemon = _live_ptp_daemon()
    prov._ptp_daemon_ready = asyncio.Event()  # spawned, never reported ready
    ntp_player = MagicMock(protocol=StreamingProtocol.AIRPLAY2)
    ntp_player.stream = MagicMock(running=True, active_route="AirPlay 2 (buffered, NTP)")
    raop_player = MagicMock(protocol=StreamingProtocol.RAOP)
    raop_player.stream = MagicMock(running=True, active_route="RAOP")

    with patch.object(prov, "get_players", return_value=[ntp_player, raop_player]):
        diagnostics = await prov.get_diagnostics()

    assert diagnostics["ptp_daemon_running"] is True
    assert diagnostics["ptp_daemon_ready"] is False
    assert diagnostics["streams_by_route"] == {"AirPlay 2 (buffered, NTP)": 1, "RAOP": 1}


async def test_ptp_daemon_bind_failure_degrades_without_restart() -> None:
    """
    Verify a privileged-port bind failure leaves streams on NTP timing.

    The provider must clear readiness without restarting an immediate bind failure.
    """
    prov = _ptp_provider()
    daemon = MagicMock()
    daemon.wait = AsyncMock(return_value=2)
    ready = asyncio.Event()
    ready.set()
    prov.logger = MagicMock()
    prov._ptp_daemon = daemon
    prov._ptp_daemon_ready = ready
    prov._ptp_daemon_stop_requested = False
    prov._ptp_daemon_started = time.monotonic()
    prov._ptp_daemon_restarted = False

    with patch.object(prov, "_start_ptp_daemon", new_callable=AsyncMock) as restart:
        await prov._ptp_daemon_monitor(daemon)

    restart.assert_not_awaited()
    assert not await prov.wait_ptp_daemon_ready(timeout=0)
    warning = prov.logger.warning
    warning.assert_called_once()
    assert warning.call_args.args[1] == 2
    assert "CAP_NET_BIND_SERVICE" in warning.call_args.args[0]


def _timeline_provider() -> tuple[AirPlayProvider, TimelineClock, list[asyncio.Task[None]]]:
    """Build a bare provider registered on a timeline clock as its init does."""
    prov = _ptp_provider()
    prov.mass = MagicMock()
    tasks: list[asyncio.Task[None]] = []

    def _create_task(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        # eagerly started, as the server does
        tasks.append(task := asyncio.Task(coro, eager_start=True))
        return task

    prov.mass.create_task.side_effect = _create_task
    prov.get_players = MagicMock(return_value=[])  # type: ignore[method-assign]
    prov._ptp_daemon_stop_requested = False
    prov._ptp_daemon_stdout_task = None
    prov.mass.timeline_clock = clock = TimelineClock()
    prov._unsub_timeline_rate = clock.add_rate_listener(
        prov._on_timeline_rate_changed, pinned=prov._has_running_streams
    )
    return prov, clock, tasks


async def test_new_timeline_rate_restarts_the_running_ptp_daemon() -> None:
    """A new rate of the timeline brings up a fresh daemon, which takes it on."""
    prov, clock, tasks = _timeline_provider()
    prov._ptp_daemon = daemon = _live_ptp_daemon()
    daemon.close = AsyncMock()
    prov._ptp_daemon_ready = ready = asyncio.Event()
    ready.set()

    with patch.object(prov, "_start_ptp_daemon", new_callable=AsyncMock) as start:
        clock.set_rate(857_000)
        # no stream may attach to the daemon on its way out
        assert not ready.is_set()
        await asyncio.gather(*tasks)

    daemon.close.assert_awaited_once()
    start.assert_awaited_once_with()
    # the old daemon's monitor takes its exit for a wanted one
    assert prov._ptp_daemon is None


async def test_new_timeline_rate_leaves_a_stopped_ptp_daemon_alone() -> None:
    """A daemon that is not running starts on the current timeline whenever it starts."""
    prov, clock, tasks = _timeline_provider()

    with patch.object(prov, "_start_ptp_daemon", new_callable=AsyncMock) as start:
        clock.set_rate(857_000)
        await asyncio.gather(*tasks)

    start.assert_not_awaited()


async def test_ptp_daemon_restart_stops_at_unload() -> None:
    """A restart that the unload of the provider overtakes leaves no daemon behind."""
    prov, _, _ = _timeline_provider()
    prov._ptp_daemon = daemon = _live_ptp_daemon()

    async def _close() -> None:
        prov._ptp_daemon_stop_requested = True

    daemon.close = AsyncMock(side_effect=_close)

    with patch.object(prov, "_start_ptp_daemon", new_callable=AsyncMock) as start:
        await prov._restart_ptp_daemon()

    start.assert_not_awaited()


async def test_unload_waits_for_a_running_ptp_daemon_restart() -> None:
    """Unload returns only once a restart in flight is done, so no daemon outlives it."""
    prov, clock, _ = _timeline_provider()
    prov._dacp_server = MagicMock()
    prov._dacp_server.__bool__.return_value = False
    prov._dacp_info = MagicMock()
    prov._dacp_info.__bool__.return_value = False
    prov._ptp_daemon = daemon = _live_ptp_daemon()
    release = asyncio.Event()
    daemon.close = AsyncMock(side_effect=release.wait)

    with patch.object(prov, "_start_ptp_daemon", new_callable=AsyncMock) as start:
        # the restart runs up to closing the old daemon
        clock.set_rate(857_000)
        unload = asyncio.create_task(prov.unload())
        await asyncio.sleep(0)
        unloaded_early = unload.done()
        release.set()
        await unload

    assert not unloaded_early
    start.assert_not_awaited()


def _spawning_provider() -> tuple[AirPlayProvider, TimelineClock]:
    """Build a bare provider that spawns its PTP daemon on a timeline clock."""
    prov = _ptp_provider()
    prov.dacp_id = "AABBCCDD11223344"
    prov.mass = MagicMock()
    prov.mass.streams.get_source_ip = AsyncMock(return_value=None)
    prov.mass.timeline_clock = clock = TimelineClock()
    prov.logger.setLevel(logging.INFO)

    def _consume_task(coro: object) -> MagicMock:
        if asyncio.iscoroutine(coro):
            coro.close()
        return MagicMock()

    prov.mass.create_task.side_effect = _consume_task
    return prov, clock


def _spawned_ptp_daemon() -> MagicMock:
    """Build a process mock for a daemon the provider spawns."""
    daemon = _live_ptp_daemon()
    daemon.start = AsyncMock(return_value=None)
    daemon.close = AsyncMock(return_value=None)
    return daemon


async def test_ptp_daemon_spawned_on_an_old_rate_starts_over() -> None:
    """A new rate while the daemon spawns, with no daemon yet to restart, starts it over."""
    prov, clock = _spawning_provider()
    first, second = _spawned_ptp_daemon(), _spawned_ptp_daemon()

    async def _keeper_applies_a_rate() -> None:
        clock.set_rate(857_000)

    first.start = AsyncMock(side_effect=_keeper_applies_a_rate)

    with (
        patch(
            "music_assistant.providers.airplay.provider.get_cli_binary",
            AsyncMock(return_value="/bin/cliairplay"),
        ),
        patch(
            "music_assistant.providers.airplay.provider.AsyncProcess", side_effect=[first, second]
        ) as process_cls,
    ):
        await prov._start_ptp_daemon()

    first_args, second_args = (call.args[0] for call in process_cls.call_args_list)
    assert first_args[first_args.index("--clock-rate-ppb") + 1] == "0"
    assert second_args[second_args.index("--clock-rate-ppb") + 1] == "857000"
    first.close.assert_awaited_once()
    assert prov._ptp_daemon is second


async def test_ptp_daemon_spawned_during_unload_is_closed() -> None:
    """A daemon that the unload of the provider overtakes while it spawns is closed again."""
    prov, _ = _spawning_provider()
    daemon = _spawned_ptp_daemon()

    async def _provider_unloads() -> None:
        prov._ptp_daemon_stop_requested = True

    daemon.start = AsyncMock(side_effect=_provider_unloads)

    with (
        patch(
            "music_assistant.providers.airplay.provider.get_cli_binary",
            AsyncMock(return_value="/bin/cliairplay"),
        ),
        patch("music_assistant.providers.airplay.provider.AsyncProcess", return_value=daemon),
    ):
        await prov._start_ptp_daemon()

    daemon.close.assert_awaited_once()
    assert prov._ptp_daemon is None
    cast("MagicMock", prov.mass.create_task).assert_not_called()


def test_running_stream_pins_the_timeline_rate() -> None:
    """The rate of the timeline waits while a cliairplay stream process runs."""
    prov, clock, _ = _timeline_provider()
    player = MagicMock()
    player.stream = MagicMock(running=True)
    speaker = MagicMock()
    speaker.stream = None
    prov.get_players.return_value = [player]  # type: ignore[attr-defined]
    prov._speakers = {"speaker": speaker}

    pinned = [clock.rate_pinned]
    player.stream.running = False
    pinned.append(clock.rate_pinned)
    speaker.stream = MagicMock(running=True)
    pinned.append(clock.rate_pinned)

    assert pinned == [True, False, True]


async def test_unload_unregisters_from_the_timeline_clock() -> None:
    """An unloaded provider no longer acts on, or holds back, a new rate."""
    prov, clock, _ = _timeline_provider()
    prov._dacp_server = MagicMock()
    prov._dacp_server.__bool__.return_value = False
    prov._dacp_info = MagicMock()
    prov._dacp_info.__bool__.return_value = False
    prov._speakers = {"speaker": MagicMock(stream=MagicMock(running=True))}

    await prov.unload()

    assert not clock.rate_pinned
    clock.set_rate(857_000)
    cast("MagicMock", prov.mass.create_task).assert_not_called()


async def test_wait_ptp_daemon_ready_true_when_signalled() -> None:
    """wait_ptp_daemon_ready returns True once readiness has been signalled."""
    prov = _ptp_provider()
    prov._ptp_daemon = _live_ptp_daemon()
    prov._ptp_daemon_ready = asyncio.Event()
    prov._ptp_daemon_ready.set()

    assert await prov.wait_ptp_daemon_ready(timeout=0.1) is True


async def test_wait_ptp_daemon_ready_false_without_daemon() -> None:
    """With no daemon ever started (event is None), readiness is False."""
    prov = _ptp_provider()

    assert await prov.wait_ptp_daemon_ready(timeout=0.1) is False


async def test_wait_ptp_daemon_ready_times_out_when_never_ready() -> None:
    """A spawned-but-not-ready daemon yields False after the bounded wait."""
    prov = _ptp_provider()
    prov._ptp_daemon = _live_ptp_daemon()
    prov._ptp_daemon_ready = asyncio.Event()  # but readiness never signalled

    assert await prov.wait_ptp_daemon_ready(timeout=0.05) is False


async def test_wait_ptp_daemon_ready_false_fast_when_daemon_gone() -> None:
    """A daemon that has exited short-circuits to False without burning the timeout."""
    prov = _ptp_provider()
    prov._ptp_daemon = None  # process has exited
    prov._ptp_daemon_ready = asyncio.Event()  # stale gate left un-set

    started = time.monotonic()
    assert await prov.wait_ptp_daemon_ready(timeout=5.0) is False
    assert time.monotonic() - started < 1.0


async def test_wait_ptp_daemon_ready_false_fast_when_process_exited() -> None:
    """An exited process object cannot keep readiness waiting on a stale event."""
    prov = _ptp_provider()
    prov._ptp_daemon = MagicMock(closed=True, returncode=1)
    prov._ptp_daemon_ready = asyncio.Event()

    started = time.monotonic()
    assert await prov.wait_ptp_daemon_ready(timeout=5.0) is False
    assert time.monotonic() - started < 1.0


async def test_wait_ptp_daemon_ready_rejects_stale_ready_event() -> None:
    """A stale readiness signal cannot make an exited daemon appear usable."""
    prov = _ptp_provider()
    prov._ptp_daemon = MagicMock(closed=True, returncode=1)
    prov._ptp_daemon_ready = asyncio.Event()
    prov._ptp_daemon_ready.set()

    assert await prov.wait_ptp_daemon_ready(timeout=0.1) is False


async def test_wait_ptp_daemon_ready_signalled_during_wait() -> None:
    """A readiness signal that arrives while waiting resolves the wait to True."""
    prov = _ptp_provider()
    prov._ptp_daemon = _live_ptp_daemon()
    prov._ptp_daemon_ready = asyncio.Event()

    async def _signal_soon() -> None:
        await asyncio.sleep(0.02)
        prov._handle_ptp_daemon_line(DAEMON_UP_LINE)

    signaller = asyncio.create_task(_signal_soon())
    try:
        assert await prov.wait_ptp_daemon_ready(timeout=1.0) is True
    finally:
        await signaller


# --- Session-wide PTP timing decision ------------------------------------------


def _ap2_player() -> MagicMock:
    """Return a mock player that resolves to native AirPlay 2."""
    player = MagicMock()
    player.protocol = StreamingProtocol.AIRPLAY2
    player.sync_offset_ms = 0
    return player


def _raop_player() -> MagicMock:
    """Return a mock player that resolves to legacy RAOP."""
    player = MagicMock()
    player.protocol = StreamingProtocol.RAOP
    player.sync_offset_ms = 0
    return player


async def _ack_commanded_instant(start_unix_ms: int = 0, *_args: object, **_kwargs: object) -> int:
    """Ack a START at exactly the instant it was commanded, as a feasible one is."""
    return start_unix_ms


def _make_ptp_session(prov: MagicMock, sync_clients: list[MagicMock]) -> AirPlayStreamSession:
    """Build a stream session wired to a mock provider for PTP-decision tests."""
    pcm_format = MagicMock()
    return AirPlayStreamSession(
        prov, cast("list[AirPlayPlayer]", sync_clients), pcm_format, MagicMock()
    )


async def test_session_resolves_shared_ptp_when_daemon_ready() -> None:
    """A ready daemon makes the whole session opt into shared PTP, no warning."""
    prov = MagicMock()
    prov.wait_ptp_daemon_ready = AsyncMock(return_value=True)
    session = _make_ptp_session(prov, [_ap2_player(), _ap2_player()])

    assert await session._resolve_shared_ptp() is True
    prov.logger.warning.assert_not_called()


async def test_session_degrades_and_warns_for_group_when_not_ready() -> None:
    """A not-ready daemon degrades a group to no shared PTP and warns once."""
    prov = MagicMock()
    prov.wait_ptp_daemon_ready = AsyncMock(return_value=False)
    session = _make_ptp_session(prov, [_ap2_player(), _ap2_player()])

    assert await session._resolve_shared_ptp() is False
    prov.logger.warning.assert_called_once()


async def test_session_single_ap2_player_not_ready_does_not_warn() -> None:
    """A lone native AP2 player degrades silently: self-bind is fine with no partner."""
    prov = MagicMock()
    prov.wait_ptp_daemon_ready = AsyncMock(return_value=False)
    session = _make_ptp_session(prov, [_ap2_player()])

    assert await session._resolve_shared_ptp() is False
    prov.logger.warning.assert_not_called()


async def test_session_skips_ptp_wait_for_raop_members() -> None:
    """A RAOP-only session does not spend playback lead waiting for PTP."""
    prov = MagicMock()
    prov.wait_ptp_daemon_ready = AsyncMock(return_value=True)
    session = _make_ptp_session(prov, [_raop_player(), _raop_player()])

    assert await session._resolve_shared_ptp() is False
    prov.wait_ptp_daemon_ready.assert_not_awaited()


async def test_raop_session_resolves_ptp_for_first_ap2_late_joiner() -> None:
    """A deferred AP2 join still commits the session to the shared PTP clock."""
    prov = MagicMock()
    raop_player = _raop_player()
    raop_player.protocol_id = "raop"
    raop_player.playback_state = PlaybackState.PLAYING
    raop_player.stream = MagicMock()
    raop_player.stream.running = True
    raop_player.stream.cumulative_shift_seconds = 0.0
    ap2_player = _ap2_player()
    ap2_player.protocol_id = "airplay2"
    ap2_player.stream = None
    session = _make_ptp_session(prov, [raop_player])
    pcm_format = cast("MagicMock", session.pcm_format)
    pcm_format.pcm_sample_size = 176_400
    pcm_format.bit_depth = 16
    pcm_format.channels = 2
    session.start_time = time.time() - 5
    session.seconds_streamed = 5

    async def _wait_ptp_daemon_ready() -> bool:
        assert not session._lock.locked()
        return True

    prov.wait_ptp_daemon_ready = AsyncMock(side_effect=_wait_ptp_daemon_ready)

    async def _start_client(player: MagicMock, _use_shared_ptp: bool) -> None:
        player.stream = MagicMock(running=True, connected=True)
        player.stream.wait_for_connection = AsyncMock()
        player.stream.flush = AsyncMock(return_value=True)
        # Verified-start API defaults: every START is acked at the commanded
        # instant, with no warm-lead constraint and no receiver clock
        # projection, so the test asserts the commanded values directly.
        player.stream.start = AsyncMock(side_effect=_ack_commanded_instant)
        player.stream.wait_clock_ready = AsyncMock(return_value=(ClockReadiness.UNREPORTED, 0))
        player.stream.warm_lead_ms = 0
        player.stream.flushed_head_unix_ms = 0

    with patch.object(
        session, "_start_client", new_callable=AsyncMock, side_effect=_start_client
    ) as mock_start:
        await session.add_client(cast("AirPlayPlayer", ap2_player))

    prov.wait_ptp_daemon_ready.assert_awaited_once()
    assert session.use_shared_ptp is True
    assert session._shared_ptp_resolved is True
    await_args = mock_start.await_args
    assert await_args is not None
    assert await_args.args[1] is True


async def test_session_start_applies_uniform_ptp_decision_to_all_members() -> None:
    """start() resolves the timing source once and passes it identically to every member."""
    prov = MagicMock()
    prov.wait_ptp_daemon_ready = AsyncMock(return_value=True)
    players = [_ap2_player(), _ap2_player(), _ap2_player()]
    for player in players:
        player.stream = MagicMock()
        player.stream.wait_for_connection = AsyncMock()
        player.stream.wait_audio_present = AsyncMock(return_value=True)
        player.stream.wait_clock_ready = AsyncMock(return_value=(ClockReadiness.UNREPORTED, 0))
        player.stream.start = AsyncMock(side_effect=_ack_commanded_instant)
    session = _make_ptp_session(prov, players)

    with (
        patch.object(session, "_start_client", new_callable=AsyncMock) as mock_start,
        patch.object(session, "_audio_streamer", new_callable=AsyncMock),
    ):
        await session.start(MagicMock())

    # One start per member, and every member received the same resolved decision.
    assert mock_start.call_count == len(players)
    ptp_decisions = {call.args[1] for call in mock_start.call_args_list}
    assert ptp_decisions == {True}
    assert session.use_shared_ptp is True


async def test_session_start_calculates_anchor_after_ptp_resolution() -> None:
    """PTP startup time cannot consume the audible setup lead."""
    prov = MagicMock()
    players = [_ap2_player(), _ap2_player()]
    for player in players:
        player.stream = MagicMock()
        player.stream.wait_for_connection = AsyncMock()
        player.stream.wait_audio_present = AsyncMock(return_value=True)
        player.stream.wait_clock_ready = AsyncMock(return_value=(ClockReadiness.UNREPORTED, 0))
        player.stream.start = AsyncMock(side_effect=_ack_commanded_instant)
        player.stream.buffered_route = False
    session = _make_ptp_session(prov, players)
    now = 100.0

    async def _resolve_shared_ptp(_ap2_members: int | None = None) -> bool:
        nonlocal now
        now = 103.0
        return True

    with (
        patch.object(session, "_resolve_shared_ptp", new=_resolve_shared_ptp),
        patch(
            "music_assistant.providers.airplay.stream_session.cli_clock_time",
            side_effect=lambda _clock: now,
        ),
        patch.object(session, "_start_client", new_callable=AsyncMock),
        patch.object(session, "_audio_streamer", new_callable=AsyncMock),
    ):
        await session.start(MagicMock())

    # anchor = now (103_000 ms) + the COLD group start lead: a cold group
    # start covers the members' receiver-side clock acquisition, unlike the
    # short event-confirmed warm leads.
    expected = 103_000 + AIRPLAY_COLD_GROUP_START_LEAD_MS
    assert session.start_unix_ms == expected
    for player in players:
        player.stream.start.assert_awaited_once()
        assert player.stream.start.await_args.args[0] == expected


# --- Session decision reaches the CLI args (overrides bare readiness) ----------


def _stream_player(*, ptp_daemon_ready: bool) -> MagicMock:
    """Build a minimal AirPlay player mock sufficient for _build_cli_args."""
    player = MagicMock()
    player.protocol_id = "apaabbccddeeff"
    player.name = "Player A"
    player.address = "192.168.1.50"
    player.protocol = StreamingProtocol.AIRPLAY2
    player.protocol_override = None
    player.volume_level = 40
    player.device_info.mac_address = "AA:BB:CC:DD:EE:FF"
    player.device_info.ip_address = "192.168.1.50"
    player.device_info.manufacturer = "Acme, Inc."
    player.device_info.model = "Test1,1"
    player.logger = logging.getLogger("test.airplay.player")
    player.config.get_value = MagicMock(return_value=None)
    player.device_password = None
    # Keep the arg build on its shortest path: no discovery records to expand.
    player.airplay_discovery_info = None
    player.raop_discovery_info = None

    prov = MagicMock()
    prov.dacp_id = "ABCDEF0123456789"
    prov.ptp_daemon_ready = ptp_daemon_ready
    prov.logger = logging.getLogger("test.airplay.prov")
    prov.mass.streams.publish_ip = "192.168.1.99"
    prov.mass.streams.get_source_ip = AsyncMock(return_value="192.168.1.5")
    prov.mass.streams.get_publish_ip = MagicMock(return_value=None)
    player.provider = prov
    return player


async def _build_args(player: MagicMock, use_shared_ptp: bool | None) -> list[str]:
    """Assemble CLI args for the player with the externals patched out."""
    stream = AirPlayStream(player)
    with patch(
        "music_assistant.providers.airplay.stream.get_cli_binary",
        return_value="/fake/cliairplay",
    ):
        return await stream._build_cli_args(use_shared_ptp)


async def test_build_cli_args_explicit_shared_ptp_overrides_unready_daemon() -> None:
    """An explicit True adds --ptp-shared even when the daemon reads as not-ready."""
    player = _stream_player(ptp_daemon_ready=False)

    args = await _build_args(player, use_shared_ptp=True)

    assert "--ptp-shared" in args


async def test_build_cli_args_explicit_no_shared_ptp_overrides_ready_daemon() -> None:
    """An explicit False omits --ptp-shared even while the daemon is ready."""
    player = _stream_player(ptp_daemon_ready=True)

    args = await _build_args(player, use_shared_ptp=False)

    assert "--ptp-shared" not in args


async def test_build_cli_args_none_falls_back_to_daemon_readiness() -> None:
    """Callers without a group-wide decision (None) gate --ptp-shared on daemon readiness."""
    assert "--ptp-shared" in await _build_args(
        _stream_player(ptp_daemon_ready=True), use_shared_ptp=None
    )
    assert "--ptp-shared" not in await _build_args(
        _stream_player(ptp_daemon_ready=False), use_shared_ptp=None
    )


# --- Own AirPlay Receiver filtering in discovery -------------------------------

RECEIVER_INSTANCE_ID = "airplay_receiver"
RECEIVER_PLAYER_ID = "player_garage"
HOST_IPS = ("192.168.1.10", "172.30.32.1")
SERVER_ID = "85f3f4b7c0ffee00"


def _receiver_filter_provider(
    provider_configs: dict[str, dict[str, object]],
    receiver_instances: tuple[MagicMock, ...] = (),
    stored_player_names: dict[str, str] | None = None,
    live_player_names: dict[str, str] | None = None,
) -> AirPlayProvider:
    """Build a bare provider wired to raw provider/player configs and running instances."""
    if stored_player_names is None:
        stored_player_names = {RECEIVER_PLAYER_ID: "Garage"}
    live_player_names = live_player_names or {}

    def get_player_value(player_id: str, key: str, default: object | None = None) -> object | None:
        if key == "name":
            return stored_player_names.get(player_id, default)
        return default

    def get_player(player_id: str) -> MagicMock | None:
        if player_id not in live_player_names:
            return None
        player = MagicMock()
        player.name = live_player_names[player_id]
        return player

    prov = AirPlayProvider.__new__(AirPlayProvider)
    prov.mass = MagicMock()
    prov.mass.server_id = SERVER_ID
    prov.logger = logging.getLogger("test.airplay.provider")
    prov.mass.config.get.return_value = provider_configs
    prov.mass.config.get_player_value.side_effect = get_player_value
    prov.mass.players.get_player.side_effect = get_player
    prov.mass.get_provider_instances.return_value = list(receiver_instances)
    return prov


def _receiver_config(
    player_ids: tuple[str, ...] = (RECEIVER_PLAYER_ID,),
    template: str | None = None,
    enabled: bool = True,
) -> dict[str, dict[str, object]]:
    """Build the raw provider config store with a single AirPlay Receiver instance."""
    values: dict[str, object] = {"connected_players": list(player_ids)}
    if template is not None:
        values["publish_name_template"] = template
    return {
        RECEIVER_INSTANCE_ID: {
            "domain": "airplay_receiver",
            "instance_id": RECEIVER_INSTANCE_ID,
            "enabled": enabled,
            "values": values,
        },
        "spotify": {"domain": "spotify", "instance_id": "spotify", "values": {}},
    }


def _receiver_player_port() -> int:
    """Return the derived AirPlay port of the default connected player."""
    return airplay_receiver_ports(RECEIVER_INSTANCE_ID, [RECEIVER_PLAYER_ID])[RECEIVER_PLAYER_ID]


def _discovery_info(
    addresses: list[str],
    port: int | None = 7123,
    properties: dict[str, str] | None = None,
    server: str | None = None,
) -> MagicMock:
    """Build a minimal mdns service info stand-in for the receiver filter."""
    info = MagicMock()
    info.server = server
    info.parsed_addresses.return_value = addresses
    info.port = port
    info.decoded_properties = properties or {}
    return info


def _patch_host_ips() -> AbstractContextManager[AsyncMock]:
    """Patch the host IP enumeration used by the receiver filter."""
    return patch(
        "music_assistant.providers.airplay.provider.get_ip_addresses",
        AsyncMock(return_value=HOST_IPS),
    )


async def test_own_receiver_filtered_by_name_without_txt_record() -> None:
    """A host-local advertisement matching a receiver name is ours, even without TXT data."""
    prov = _receiver_filter_provider(_receiver_config())
    # advertised via a secondary host interface (e.g. a docker bridge) and
    # with an unresolved TXT record - both must not defeat the filter
    info = _discovery_info(["172.30.32.1"], port=9999)

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Garage | Music Assistant", info) is True


async def test_own_receiver_filtered_with_plain_player_name_template() -> None:
    """The advertised name follows the configured publish-name template."""
    prov = _receiver_filter_provider(_receiver_config(template="player"))
    info = _discovery_info(["192.168.1.10"])

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Garage", info) is True


async def test_own_receiver_filtered_with_live_player_name() -> None:
    """A registered player's live name wins over its stored config name."""
    prov = _receiver_filter_provider(
        _receiver_config(), live_player_names={RECEIVER_PLAYER_ID: "Garage Live"}
    )
    info = _discovery_info(["192.168.1.10"], port=9999)

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Garage Live | Music Assistant", info) is True


async def test_own_receiver_filtered_on_loopback() -> None:
    """A loopback advertisement matching a receiver name is filtered without host IP probing."""
    prov = _receiver_filter_provider(_receiver_config())
    info = _discovery_info(["127.0.0.1"])

    assert await prov._is_own_airplay_receiver("Garage | Music Assistant", info) is True


async def test_own_receiver_filtered_by_port_and_model() -> None:
    """A host-local ShairportSync advertisement on a receiver port is ours, any name."""
    prov = _receiver_filter_provider(_receiver_config())
    info = _discovery_info(
        ["192.168.1.10"],
        port=_receiver_player_port(),
        properties={"am": "ShairportSync"},
    )

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Renamed Receiver", info) is True


async def test_own_receiver_with_unknown_player_name_still_filtered_by_port() -> None:
    """Without any resolvable player name the port match remains the strong signal."""
    prov = _receiver_filter_provider(_receiver_config(), stored_player_names={})
    info = _discovery_info(
        ["192.168.1.10"],
        port=_receiver_player_port(),
        properties={"am": "ShairportSync"},
    )

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Garage | Music Assistant", info) is True


async def test_own_receiver_filtered_by_running_instance_port() -> None:
    """The ports of a running receiver instance are honoured next to the derived ports."""
    receiver = MagicMock()
    receiver.airplay_ports = {7555}
    prov = _receiver_filter_provider(_receiver_config(), receiver_instances=(receiver,))
    info = _discovery_info(["192.168.1.10"], port=7555, properties={"am": "ShairportSync"})

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Renamed Receiver", info) is True


async def test_own_receiver_filtered_by_host_name_while_host_addresses_change() -> None:
    """A receiver announced under this server's host name is ours, whatever the host IPs."""
    prov = _receiver_filter_provider(_receiver_config())
    # the address enumeration misses the advertised address, e.g. right after a link flap
    info = _discovery_info(
        ["192.168.1.187"],
        properties={"model": "ShairportSync"},
        server=airplay_receiver_mdns_host(SERVER_ID).upper(),
    )

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Garage | Music Assistant", info) is True


async def test_receiver_of_another_server_not_filtered_by_host_name() -> None:
    """The receiver of another Music Assistant server on the network stays usable."""
    prov = _receiver_filter_provider(_receiver_config())
    info = _discovery_info(
        ["192.168.1.55"],
        properties={"model": "ShairportSync"},
        server=airplay_receiver_mdns_host("0123456789abcdef"),
    )

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Garage | Music Assistant", info) is False


async def test_same_name_receiver_on_other_host_not_filtered() -> None:
    """A device with a matching name on another host must not be filtered."""
    prov = _receiver_filter_provider(_receiver_config())
    info = _discovery_info(["192.168.1.55"], properties={"am": "ShairportSync"})

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Garage | Music Assistant", info) is False


async def test_user_shairport_on_same_host_not_filtered() -> None:
    """A user-run shairport-sync on this host with its own name and port stays usable."""
    prov = _receiver_filter_provider(_receiver_config())
    info = _discovery_info(["192.168.1.10"], port=5000, properties={"am": "ShairportSync"})

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("My Shairport", info) is False


async def test_local_receiver_with_other_model_not_filtered_on_port_collision() -> None:
    """A non-shairport local receiver is kept even when its port collides (e.g. macOS on 7000)."""
    receiver = MagicMock()
    receiver.airplay_ports = {7000}
    prov = _receiver_filter_provider(_receiver_config(), receiver_instances=(receiver,))
    info = _discovery_info(["192.168.1.10"], port=7000, properties={"am": "MacBookAir10,1"})

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Marcel's MacBook Air", info) is False


async def test_disabled_receiver_config_not_filtered() -> None:
    """A disabled receiver instance cannot be advertising, so its identity is ignored."""
    prov = _receiver_filter_provider(_receiver_config(enabled=False))
    info = _discovery_info(["192.168.1.10"])

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Garage | Music Assistant", info) is False


async def test_receiver_without_connected_players_not_filtered() -> None:
    """A receiver instance without connected players runs no daemons, so nothing is ours."""
    prov = _receiver_filter_provider(_receiver_config(player_ids=()))
    info = _discovery_info(["192.168.1.10"], properties={"am": "ShairportSync"})

    with _patch_host_ips():
        assert await prov._is_own_airplay_receiver("Garage | Music Assistant", info) is False


async def test_no_receiver_configs_never_filters() -> None:
    """Without any configured receiver instance the filter is a no-op."""
    prov = _receiver_filter_provider(
        {"spotify": {"domain": "spotify", "instance_id": "spotify", "values": {}}}
    )
    info = _discovery_info(["192.168.1.10"], properties={"am": "ShairportSync"})

    assert await prov._is_own_airplay_receiver("Garage [AirPlay]", info) is False


async def test_setup_player_skips_own_receiver_before_service_lookup() -> None:
    """Discovery setup bails out on own receivers before any counterpart service lookup."""
    prov = AirPlayProvider.__new__(AirPlayProvider)
    prov.mass = MagicMock()
    prov.logger = logging.getLogger("test.airplay.provider")
    prov.mass.players.wants_protocol.return_value = True
    prov._is_own_airplay_receiver = AsyncMock(return_value=True)  # type: ignore[method-assign]
    info = _discovery_info(["192.168.1.10"])
    info.type = "_raop._tcp.local."

    await prov._setup_player("apdb1ff0aae80e", "Garage [AirPlay]", info)

    prov.mass.discovery.async_find_mdns_service.assert_not_called()
    prov.mass.players.register.assert_not_called()


@pytest.mark.parametrize(
    ("address", "model", "expected"),
    [
        ("192.168.1.10", "ShairportSync", True),
        ("192.168.1.55", "ShairportSync", False),
        ("192.168.1.10", "MacBookAir10,1", False),
    ],
)
async def test_setup_player_flags_shairport_on_this_host(
    address: str, model: str, expected: bool
) -> None:
    """Only a shairport-sync receiver advertised from this host is flagged as local."""
    prov = AirPlayProvider.__new__(AirPlayProvider)
    prov.mass = MagicMock()
    prov.logger = logging.getLogger("test.airplay.provider")
    prov.mass.config.get_protocol_value.side_effect = lambda _player_id, _key, default=None: default
    prov.mass.discovery.async_find_mdns_service = AsyncMock(return_value=None)
    prov.mass.players.wants_protocol.return_value = True
    prov.mass.players.get_protocol.return_value = None
    prov.mass.players.register = AsyncMock()
    prov._is_own_airplay_receiver = AsyncMock(return_value=False)  # type: ignore[method-assign]
    prov._drop_receiver_restarted_under = AsyncMock()  # type: ignore[method-assign]
    prov._bridge_manager = MagicMock(evaluate_bridge=AsyncMock())
    prov._pair_records = {}
    prov._pair_carriers = {}
    info = _discovery_info([address], properties={"am": model})
    info.type = "_airplay._tcp.local."
    info.ip_addresses_by_version.return_value = [ip_address(address)]

    with (
        _patch_host_ips(),
        patch("music_assistant.providers.airplay.provider.GenericAirPlayPlayer") as player_cls,
    ):
        await prov._setup_player("apdb1ff0aae80e", "Shairport", info)

    assert player_cls.call_args.kwargs["is_local_shairport"] is expected


HOMEPOD_RAOP_NAME = "AA11BB22CC33@Office._raop._tcp.local."
HOMEPOD_AIRPLAY_NAME = "Office (2)._airplay._tcp.local."
SONOS_AIRPLAY_NAME = "Office._airplay._tcp.local."


def _record(name: str, properties: dict[str, str]) -> MagicMock:
    """
    Build an mdns record of a device on 192.168.1.40.

    :param name: The full service name of the record.
    :param properties: The TXT properties of the record.
    """
    info = _discovery_info(["192.168.1.40"], properties=properties)
    info.name = name
    info.type = name.split(".", 1)[1]
    info.async_request = AsyncMock(return_value=True)
    return info


@pytest.mark.parametrize(
    ("by_name", "cached", "expected"),
    [
        # the name lookup finds the record of the device itself
        ("homepod", ["sonos", "homepod"], "homepod"),
        # the name lookup finds another device that took the name
        ("sonos", ["sonos", "homepod"], "homepod"),
        ("sonos", ["sonos"], None),
        (None, ["sonos", "homepod"], "homepod"),
    ],
    ids=["own-record", "foreign-record", "foreign-record-own-missing", "nothing-by-name"],
)
async def test_raop_first_setup_takes_the_airplay_record_of_the_device_itself(
    by_name: str | None, cached: list[str], expected: str | None
) -> None:
    """A device set up from its RAOP record never takes the _airplay record of another device."""
    records = {
        "homepod": _record(
            HOMEPOD_AIRPLAY_NAME,
            {"deviceid": "AA:11:BB:22:CC:33", "model": "AudioAccessory5,1"},
        ),
        "sonos": _record(
            SONOS_AIRPLAY_NAME,
            {"deviceid": "54:2A:1B:00:11:22", "manufacturer": "Sonos", "model": "Era 100"},
        ),
    }
    raop_info = _record(HOMEPOD_RAOP_NAME, {"am": "AudioAccessory5,1"})
    prov = AirPlayProvider.__new__(AirPlayProvider)
    prov.mass = MagicMock()
    prov.logger = logging.getLogger("test.airplay.provider")
    prov.mass.config.get_protocol_value.side_effect = lambda _player_id, _key, default=None: default
    prov.mass.discovery.async_find_mdns_service = AsyncMock(
        return_value=records[by_name] if by_name else None
    )
    prov.mass.discovery.aiozc.zeroconf.cache.cache = {
        "_airplay._tcp.local.": {},
        **{records[key].name.lower(): {} for key in cached},
    }
    prov.mass.players.wants_protocol.return_value = True
    prov.mass.players.get_protocol.return_value = None
    prov.mass.players.register = AsyncMock()
    prov._is_own_airplay_receiver = AsyncMock(return_value=False)  # type: ignore[method-assign]
    prov._drop_receiver_restarted_under = AsyncMock()  # type: ignore[method-assign]
    prov._get_related_discovery_info = AsyncMock(return_value=None)  # type: ignore[method-assign]
    prov._companion_info_by_address = {}
    prov._mrp_info_by_address = {}
    prov._set_carriers = {}
    prov._pair_records = {}
    prov._pair_carriers = {}
    prov._bridge_manager = MagicMock(evaluate_bridge=AsyncMock())
    prov.dashboards = MagicMock()
    cached_by_name = {record.name.lower(): record for record in records.values()}

    with (
        patch(
            "music_assistant.providers.airplay.provider.AsyncServiceInfo",
            side_effect=lambda _type, name: cached_by_name[name],
        ),
        patch(
            "music_assistant.providers.airplay.provider.get_ip_addresses_from_zeroconf",
            return_value=["192.168.1.40"],
        ),
        patch("music_assistant.providers.airplay.provider.AirPlayControlPlayer") as control_cls,
        patch("music_assistant.providers.airplay.provider.GenericAirPlayPlayer") as generic_cls,
    ):
        await prov._setup_player("apaa11bb22cc33", "Office", raop_info)

    generic_cls.assert_not_called()
    kwargs = control_cls.call_args.kwargs
    assert kwargs["airplay_discovery_info"] is (records[expected] if expected else None)
    assert kwargs["raop_discovery_info"] is raop_info
    assert (kwargs["manufacturer"], kwargs["model"]) == ("Apple", "HomePod Mini")


def _password_marker_provider(
    reviewed: bool, markers: dict[str, bool], role: str = "audio"
) -> tuple[AirPlayProvider, MagicMock]:
    """Build a provider whose stored protocol configs hold the given password markers."""
    prov = _make_provider()
    config = cast("MagicMock", prov.mass.config)
    config.get_raw_provider_config_value.return_value = reviewed
    config.get.return_value = {
        protocol_id: {"player_id": f"pl_{protocol_id}", "provider": INSTANCE_ID, "role": role}
        for protocol_id in markers
    } | {"other": {"player_id": "pl_other", "provider": "sonos", "role": "native"}}
    config.get_protocol_value.side_effect = lambda protocol_id, _key, _default: markers[protocol_id]
    return prov, config


def test_stale_password_markers_are_dropped_once() -> None:
    """Verdicts from releases that could not tell a refusal apart are not trusted."""
    prov, config = _password_marker_provider(
        reviewed=False, markers={"ap_latched": True, "ap_clean": False}
    )

    prov._drop_unverified_password_markers()

    config.set_protocol_value.assert_called_once_with("ap_latched", "password_invalid", False)
    config.set_raw_provider_config_value.assert_called_once_with(
        INSTANCE_ID, "password_markers_reviewed_v2", True
    )


def test_native_protocols_are_reviewed_too() -> None:
    """The review covers every stored AirPlay protocol, an Apple TV's native one included."""
    prov, config = _password_marker_provider(
        reviewed=False, markers={"spb_latched": True}, role="native"
    )

    prov._drop_unverified_password_markers()

    config.set_protocol_value.assert_called_once_with("spb_latched", "password_invalid", False)


def test_password_markers_are_reviewed_only_on_the_first_load() -> None:
    """
    A later restart must leave a fresh verdict alone.

    Once the review has run, a stored marker was written by code that separates a
    password challenge from a refusal, so it is real and has to survive.
    """
    prov, config = _password_marker_provider(reviewed=True, markers={"ap_latched": True})

    prov._drop_unverified_password_markers()

    config.set_protocol_value.assert_not_called()
    config.get.assert_not_called()


def test_markers_reviewed_by_an_earlier_release_are_reviewed_again() -> None:
    """Markers written for a pairing refusal after the first review are dropped once more."""
    prov, config = _password_marker_provider(reviewed=False, markers={"ap_latched": True})
    config.get_raw_provider_config_value.side_effect = lambda _instance_id, key, _default: (
        key == "password_markers_reviewed"
    )

    prov._drop_unverified_password_markers()

    config.set_protocol_value.assert_called_once_with("ap_latched", "password_invalid", False)


def test_a_failed_review_is_retried_on_the_next_load() -> None:
    """
    A review that dies part-way leaves nothing behind claiming it ran.

    Marking it done regardless would strand exactly the players it never reached,
    which is the state this review exists to undo.
    """
    prov, config = _password_marker_provider(reviewed=False, markers={"ap_latched": True})
    config.set_protocol_value.side_effect = RuntimeError("config write failed")

    with pytest.raises(RuntimeError):
        prov._drop_unverified_password_markers()

    config.set_raw_provider_config_value.assert_not_called()


def _compat_pin_provider(
    reviewed: bool, modes: dict[str, str]
) -> tuple[AirPlayProvider, MagicMock]:
    """Build a provider whose stored configs hold the given streaming modes."""
    prov = _make_provider()
    config = cast("MagicMock", prov.mass.config)
    config.get_raw_provider_config_value.return_value = reviewed
    config.get.return_value = {
        protocol_id: {"player_id": f"pl_{protocol_id}", "provider": INSTANCE_ID, "role": "audio"}
        for protocol_id in modes
    } | {"other": {"player_id": "pl_other", "provider": "sonos", "role": "native"}}
    config.get_protocol_value.side_effect = lambda protocol_id, _key, _default=None: modes[
        protocol_id
    ]
    return prov, config


def test_stale_compat_pins_are_reset_once() -> None:
    """
    Machine-written compatibility pins go back to Automatic on the first load.

    Only the compatibility mode was ever pinned by the removed control-channel
    auto-downgrade; any other stored mode is the user's own choice and survives.
    """
    prov, config = _compat_pin_provider(
        reviewed=False,
        modes={"ap_pinned": "ap2_compat", "ap_auto": "auto", "ap_ntp": "ap2_ntp"},
    )

    prov._reset_auto_pinned_compat_modes()

    config.set_protocol_value.assert_called_once_with("ap_pinned", "streaming_mode", "auto")
    config.set_raw_provider_config_value.assert_called_once_with(
        INSTANCE_ID, "compat_pins_reviewed", True
    )


def test_compat_pins_are_reset_only_on_the_first_load() -> None:
    """A compatibility mode pinned after the reset ran is the user's choice and survives."""
    prov, config = _compat_pin_provider(reviewed=True, modes={"ap_pinned": "ap2_compat"})

    prov._reset_auto_pinned_compat_modes()

    config.set_protocol_value.assert_not_called()
    config.get.assert_not_called()


def test_a_failed_compat_pin_reset_is_retried_on_the_next_load() -> None:
    """A reset that dies part-way leaves nothing behind claiming it ran."""
    prov, config = _compat_pin_provider(reviewed=False, modes={"ap_pinned": "ap2_compat"})
    config.set_protocol_value.side_effect = RuntimeError("config write failed")

    with pytest.raises(RuntimeError):
        prov._reset_auto_pinned_compat_modes()

    config.set_raw_provider_config_value.assert_not_called()


def test_a_remote_command_of_a_speaker_controls_its_set() -> None:
    """A command a HomePod of a set reports acts on the player of the set."""
    prov, airplay_set = _remote_command_player(None)
    speaker = MagicMock(owner=airplay_set)
    speaker.player = None

    prov.handle_remote_command(speaker, AirPlayRemoteCommand.PAUSE)

    bridge_manager = cast("MagicMock", prov._bridge_manager)
    bridge_manager.get_transport_command_target.assert_called_once_with("apc43875e9e53a")
    cast("MagicMock", prov.mass).players.cmd_pause.assert_called_once_with("plc43875e9e53a")


@pytest.mark.parametrize(("interval_ms", "seconds"), [(30_000, 30), (-15_000, -15)])
def test_remote_skip_skips_within_what_plays(interval_ms: int, seconds: int) -> None:
    """A skip asked of the receiver skips on its player, in whole seconds."""
    prov, airplay_player = _remote_command_player(None)

    prov.handle_remote_command(airplay_player, AirPlayRemoteCommand.SKIP, interval_ms=interval_ms)

    cast("MagicMock", prov.mass).players.cmd_skip.assert_called_once_with("plc43875e9e53a", seconds)


@pytest.mark.parametrize(("position_ms", "seconds"), [(305_525, 306), (0, 0)])
def test_remote_seek_goes_to_the_position_in_whole_seconds(position_ms: int, seconds: int) -> None:
    """A scrub on the receiver seeks its player to that position, in whole seconds."""
    prov, airplay_player = _remote_command_player(None)

    prov.handle_remote_command(airplay_player, AirPlayRemoteCommand.SEEK, position_ms=position_ms)

    cast("MagicMock", prov.mass).players.cmd_seek.assert_called_once_with("plc43875e9e53a", seconds)


def test_remote_stop_stops_the_player() -> None:
    """The stop button of the receiver stops its player."""
    prov, airplay_player = _remote_command_player(None)
    airplay_player.stream.start_pending = False

    prov.handle_remote_command(airplay_player, AirPlayRemoteCommand.STOP)

    cast("MagicMock", prov.mass).players.cmd_stop.assert_called_once_with("plc43875e9e53a")


def test_remote_stop_is_acted_on_while_the_own_stream_starts() -> None:
    """A stop is never taken for an echo, also not while the stream of Music Assistant starts."""
    prov, airplay_player = _remote_command_player(None)
    airplay_player.stream.running = True
    airplay_player.stream.start_pending = True

    prov.handle_remote_command(airplay_player, AirPlayRemoteCommand.STOP)

    cast("MagicMock", prov.mass).players.cmd_stop.assert_called_once_with("plc43875e9e53a")


def test_remote_shuffle_and_repeat_set_what_they_ask_for() -> None:
    """A tap on shuffle or repeat sets the state it asks for on the player."""
    prov, airplay_player = _remote_command_player(None)

    prov.handle_remote_command(airplay_player, AirPlayRemoteCommand.SHUFFLE, shuffle_enabled=True)
    prov.handle_remote_command(
        airplay_player, AirPlayRemoteCommand.REPEAT, repeat_mode=RepeatMode.ONE
    )

    players = cast("MagicMock", prov.mass).players
    players.cmd_shuffle.assert_called_once_with("plc43875e9e53a", shuffle_enabled=True)
    players.cmd_repeat.assert_called_once_with("plc43875e9e53a", RepeatMode.ONE)


def _playing_player(
    player_id: str, source: PlayerSource | None = None, current_media: PlayerMedia | None = None
) -> Any:
    """Return a player that plays on its own: the given source, else its queue."""
    return SimpleNamespace(
        player_id=player_id,
        synced_to=None,
        active_group=None,
        active_source=source.id if source else player_id,
        source_list=[source] if source else [],
        current_media=current_media,
    )


def _queue(items: int = 3, **state: Any) -> PlayerQueue:
    """Return a queue that plays, holding the given number of items, in the given state."""
    return PlayerQueue(
        queue_id="queue", active=True, display_name="Queue", available=True, items=items, **state
    )


def test_receiver_offers_the_commands_of_the_sendspin_session() -> None:
    """A bridged device offers what the player its Sendspin session acts on can do."""
    prov, airplay_player = _remote_command_player("sendspin-session")
    turntable = PlayerSource(id="source://turntable", name="Turntable")
    players = cast("MagicMock", prov.mass).players
    players.get_player.side_effect = {
        "sendspin-session": _playing_player("sendspin-session", turntable)
    }.get
    players.get_active_queue.return_value = None

    assert prov.get_remote_controls(airplay_player) == RemoteControls(
        [AirPlayRemoteCommand.PLAY, AirPlayRemoteCommand.STOP]
    )


def test_a_speaker_offers_the_commands_of_its_set() -> None:
    """A HomePod of a set offers the commands of what its set plays."""
    prov, airplay_set = _remote_command_player(None)
    speaker = MagicMock(owner=airplay_set)
    radio = PlayerMedia(uri="library://radio/1", media_type=MediaType.RADIO)
    players = cast("MagicMock", prov.mass).players
    players.get_player.side_effect = {
        "plc43875e9e53a": _playing_player("plc43875e9e53a", current_media=radio)
    }.get
    players.get_active_queue.return_value = _queue()

    assert prov.get_remote_controls(speaker) == RemoteControls(
        [
            AirPlayRemoteCommand.PLAY,
            AirPlayRemoteCommand.STOP,
            AirPlayRemoteCommand.NEXT,
            AirPlayRemoteCommand.PREVIOUS,
        ]
    )


def test_a_group_member_offers_the_commands_of_what_its_group_plays() -> None:
    """A member offers the commands of the media of its group, which its own follows later."""
    prov, airplay_player = _remote_command_player(None)
    radio = PlayerMedia(uri="library://radio/1", media_type=MediaType.RADIO)
    member = _playing_player("plc43875e9e53a")
    member.active_group = "group"
    players = cast("MagicMock", prov.mass).players
    players.get_player.side_effect = {
        "plc43875e9e53a": member,
        "group": _playing_player("group", current_media=radio),
    }.get
    players.get_active_queue.return_value = _queue()

    assert prov.get_remote_controls(airplay_player) == RemoteControls(
        [
            AirPlayRemoteCommand.PLAY,
            AirPlayRemoteCommand.STOP,
            AirPlayRemoteCommand.NEXT,
            AirPlayRemoteCommand.PREVIOUS,
        ]
    )


@pytest.mark.parametrize(
    ("model", "commands"),
    [
        (
            "Apple TV 4K",
            [
                AirPlayRemoteCommand.PLAY,
                AirPlayRemoteCommand.STOP,
                AirPlayRemoteCommand.NEXT,
                AirPlayRemoteCommand.PREVIOUS,
            ],
        ),
        ("HomeView", [AirPlayRemoteCommand.PLAY, AirPlayRemoteCommand.STOP]),
    ],
)
def test_an_apple_tv_offers_next_and_previous_for_a_single_item(
    model: str, commands: list[AirPlayRemoteCommand]
) -> None:
    """
    An Apple TV offers next and previous also while its queue holds a single item.

    Its own Now Playing panel keeps the first list for the whole session, also for what plays
    later in it, while other receivers follow a change.
    """
    prov, airplay_player = _remote_command_player(None)
    airplay_player.device_info.manufacturer = "Apple Inc."
    airplay_player.device_info.model = model
    radio = PlayerMedia(uri="library://radio/1", media_type=MediaType.RADIO)
    players = cast("MagicMock", prov.mass).players
    players.get_player.side_effect = {
        "plc43875e9e53a": _playing_player("plc43875e9e53a", current_media=radio)
    }.get
    players.get_active_queue.return_value = _queue(items=1)

    assert prov.get_remote_controls(airplay_player).commands == commands


def test_a_receiver_shows_the_shuffle_and_repeat_of_the_queue() -> None:
    """The shuffle and repeat buttons of a receiver show the state of the queue that plays."""
    prov, airplay_player = _remote_command_player(None)
    track = PlayerMedia(uri="library://track/1", media_type=MediaType.TRACK, duration=180)
    players = cast("MagicMock", prov.mass).players
    players.get_player.side_effect = {
        "plc43875e9e53a": _playing_player("plc43875e9e53a", current_media=track)
    }.get
    players.get_active_queue.return_value = _queue(shuffle_enabled=True, repeat_mode=RepeatMode.ALL)

    controls = prov.get_remote_controls(airplay_player)

    assert controls.shuffle_enabled is True
    assert controls.repeat_mode == RepeatMode.ALL


@pytest.mark.parametrize("repeat_mode", [None, RepeatMode("sometimes")])
def test_a_repeat_mode_a_source_does_not_name_shows_as_off(repeat_mode: RepeatMode | None) -> None:
    """A state a source has not told, or a repeat mode Music Assistant cannot name, shows as off."""
    prov, airplay_player = _remote_command_player(None)
    app = PlayerSource(
        id="source://app", name="App", can_shuffle=True, can_repeat=True, repeat_mode=repeat_mode
    )
    players = cast("MagicMock", prov.mass).players
    players.get_player.side_effect = {"plc43875e9e53a": _playing_player("plc43875e9e53a", app)}.get
    players.get_active_queue.return_value = None

    assert prov.get_remote_controls(airplay_player) == RemoteControls(
        [
            AirPlayRemoteCommand.PLAY,
            AirPlayRemoteCommand.STOP,
            AirPlayRemoteCommand.SHUFFLE,
            AirPlayRemoteCommand.REPEAT,
        ],
        shuffle_enabled=False,
        repeat_mode=RepeatMode.OFF,
    )


@pytest.mark.parametrize("event_type", [EventType.PLAYER_UPDATED, EventType.QUEUE_UPDATED])
async def test_a_player_or_queue_update_refreshes_the_controls_of_receivers_that_play(
    event_type: EventType,
) -> None:
    """After any player or queue update, every receiver that plays is told its controls."""
    prov = _make_provider()
    playing, idle, speaker = MagicMock(), MagicMock(), MagicMock()
    for player, running in ((playing, True), (idle, False), (speaker, True)):
        player.stream.running = running
        player.stream.send_remote_controls = AsyncMock()
    prov._speakers = {"speaker": speaker}

    with patch.object(prov, "get_players", return_value=[playing, idle]):
        await prov._on_player_or_queue_updated(MassEvent(event_type, object_id="other"))

    playing.stream.send_remote_controls.assert_awaited_once_with()
    speaker.stream.send_remote_controls.assert_awaited_once_with()
    idle.stream.send_remote_controls.assert_not_awaited()
