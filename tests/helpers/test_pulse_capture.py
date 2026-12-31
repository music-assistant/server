"""
Tests for the pulse_capture helper.

No real PulseAudio is involved: the daemon process and the libpulse controller
are replaced by fakes patched into the pulse_capture module namespace. The fake
daemon creates the native socket file on start so readiness polling completes,
and the fake controller records every load_module/unload_module/volume call.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import sys
import threading
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, Mock

import pytest

from music_assistant.helpers import pulse_capture
from music_assistant.helpers.pulse_capture import (
    MAX_RAW_VOLUME_PCT,
    PA_VOLUME_NORM,
    PipeSink,
    PulseCaptureServer,
)


class FakeAsyncProcess:
    """Fake AsyncProcess that mimics the pulseaudio daemon."""

    instances: ClassVar[list[FakeAsyncProcess]] = []

    def __init__(
        self,
        args: list[str],
        stdin: bool | int | None = None,
        stdout: bool | int | None = None,
        stderr: bool | int | None = False,
        name: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        """Record the launch parameters."""
        self.args = args
        self.name = name
        self.env = env or {}
        self.returncode: int | None = None
        self.closed = False
        self._exited = asyncio.Event()
        FakeAsyncProcess.instances.append(self)

    async def start(self) -> None:
        """Create the native socket file, like the real daemon would."""
        runtime_dir = Path(self.env["PULSE_RUNTIME_PATH"])
        runtime_dir.mkdir(parents=True, exist_ok=True)
        (runtime_dir / "native").touch()

    async def iter_stderr(self) -> AsyncGenerator[str]:
        """Yield nothing and block until the daemon exits."""
        await self._exited.wait()
        lines: list[str] = []
        for line in lines:
            yield line

    async def close(self) -> None:
        """Terminate the fake daemon."""
        self.closed = True
        if self.returncode is None:
            self.returncode = 0
        self._exited.set()

    def crash(self) -> None:
        """Simulate an unexpected daemon exit."""
        self.returncode = 1
        self._exited.set()


class FakeVolumeController:
    """Fake PAVolumeController recording all calls."""

    instances: ClassVar[list[FakeVolumeController]] = []

    def __init__(self, server: str) -> None:
        """Record the server address used to connect."""
        self.server = server
        self.load_module_calls: list[tuple[str, str]] = []
        self.unload_module_calls: list[int] = []
        self.volume_calls: list[tuple[str, float]] = []
        self.closed = False
        self._next_module_index = 1
        FakeVolumeController.instances.append(self)

    def load_module(self, module_name: str, argument: str) -> int | None:
        """Record the call and hand out a unique module index."""
        self.load_module_calls.append((module_name, argument))
        index = self._next_module_index
        self._next_module_index += 1
        return index

    def unload_module(self, module_index: int) -> bool:
        """Record the call."""
        self.unload_module_calls.append(module_index)
        return True

    def set_sink_volume_raw(self, sink_name: str, volume_pct: float, channels: int = 2) -> bool:
        """Record the call."""
        self.volume_calls.append((sink_name, volume_pct))
        return True

    def close(self) -> None:
        """Mark the controller closed."""
        self.closed = True


class StartupFailingProcess(FakeAsyncProcess):
    """Fake daemon that never creates its socket and exits right away."""

    async def start(self) -> None:
        """Exit without creating the native socket."""
        self.returncode = 1


class HangingProcess(FakeAsyncProcess):
    """Fake daemon that never creates its socket but keeps running."""

    async def start(self) -> None:
        """Start without creating the native socket."""


class FailingVolumeController(FakeVolumeController):
    """Fake controller that cannot connect to the daemon."""

    def __init__(self, server: str) -> None:
        """Fail like a daemon that refuses connections."""
        raise OSError("pa_context_connect failed")


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> PulseCaptureServer:
    """Return a PulseCaptureServer wired to the fakes, on a tmp cache dir."""
    FakeAsyncProcess.instances = []
    FakeVolumeController.instances = []
    monkeypatch.setattr(pulse_capture, "AsyncProcess", FakeAsyncProcess)
    monkeypatch.setattr(pulse_capture, "PAVolumeController", FakeVolumeController)
    monkeypatch.setattr(pulse_capture, "_READY_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(pulse_capture, "_RESTART_BACKOFF_INITIAL", 0.01)
    mass = Mock()
    mass.runtime_path = str(tmp_path)
    return PulseCaptureServer(mass)


async def _wait_for(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    """Poll until condition holds or the timeout expires."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


async def test_refcounted_lifecycle(server: PulseCaptureServer) -> None:
    """First acquire starts the daemon, last release stops it, double release is safe."""
    assert not FakeAsyncProcess.instances

    await server.acquire()
    assert len(FakeAsyncProcess.instances) == 1
    proc = FakeAsyncProcess.instances[0]
    assert not proc.closed
    assert proc.args[0] == "pulseaudio"
    assert "--daemonize=no" in proc.args
    assert "-n" in proc.args
    assert "--exit-idle-time=-1" in proc.args
    assert server.generation == 1
    # connectivity was verified against the private socket
    assert FakeVolumeController.instances[0].server == server.server_address

    # second acquire does not start another daemon
    await server.acquire()
    assert len(FakeAsyncProcess.instances) == 1

    # first release keeps the daemon running
    await server.release()
    assert not proc.closed

    # last release stops the daemon and removes the private dir
    # (read via the class list: mypy would consider a re-read of the earlier
    # `assert not proc.closed`-narrowed expression unreachable)
    await server.release()
    assert FakeAsyncProcess.instances[0].closed
    assert FakeVolumeController.instances[0].closed
    assert not Path(server.server_address.removeprefix("unix:")).parent.exists()

    # extra release is a no-op
    await server.release()
    assert len(FakeAsyncProcess.instances) == 1


async def test_daemon_env_isolation(server: PulseCaptureServer, tmp_path: Path) -> None:
    """The daemon env is private and os.environ is never mutated."""
    environ_before = dict(os.environ)
    await server.acquire()
    try:
        assert dict(os.environ) == environ_before

        private_dir = str(tmp_path / "pulse_capture")
        proc = FakeAsyncProcess.instances[0]
        assert proc.env["XDG_RUNTIME_DIR"] == private_dir
        assert proc.env["PULSE_RUNTIME_PATH"] == private_dir
        assert proc.env["PULSE_STATE_PATH"] == private_dir
        # PA writes an auth cookie under HOME and refuses to start when it is
        # unwritable, as it is when the container runs as a uid with no passwd entry
        assert proc.env["HOME"] == private_dir
        # the generated config loads only the native protocol on the private socket
        config_text = (Path(private_dir) / "pulse_capture.pa").read_text(encoding="utf-8")
        assert config_text.startswith("load-module module-native-protocol-unix ")
        assert f"socket={private_dir}/native" in config_text
        assert "auth-anonymous=1" in config_text

        child_env = server.child_env("my_sink")
        assert child_env["PULSE_SERVER"] == f"unix:{private_dir}/native"
        assert child_env["PULSE_SINK"] == "my_sink"
        # merged over the regular subprocess env, not replacing it
        assert child_env["PATH"] == os.environ["PATH"]
        assert dict(os.environ) == environ_before
    finally:
        await server.release()


async def test_unique_sinks_and_module_args(server: PulseCaptureServer) -> None:
    """Each sink gets a unique name/FIFO and correct module-pipe-sink args."""
    await server.acquire()
    try:
        sink1 = await PipeSink.create(server, "soloist")
        sink2 = await PipeSink.create(server, "soloist")
        assert sink1.sink_name != sink2.sink_name
        assert sink1.fifo_path != sink2.fifo_path
        assert sink1.sink_name.startswith("soloist_")
        assert sink1.fifo_path.parent == Path(server.server_address.removeprefix("unix:")).parent

        controller = FakeVolumeController.instances[-1]
        module_name, argument = controller.load_module_calls[0]
        assert module_name == "module-pipe-sink"
        assert f"sink_name={sink1.sink_name}" in argument
        assert f"file={sink1.fifo_path}" in argument
        assert "format=s32le" in argument
        assert "rate=44100" in argument
        assert "channels=2" in argument
    finally:
        await server.release()


async def test_fifo_capacity_is_the_same_on_every_host(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sink's FIFO holds no more on a host with large memory pages than on any other."""
    if sys.platform != "linux":
        pytest.skip("the capacity of a pipe can only be set on Linux")
    fds: list[int] = []

    def load_module(_self: FakeVolumeController, _name: str, argument: str) -> int:
        """Create the FIFO like the module does, as large as with 16 KB memory pages."""
        fifo_path = dict(part.split("=", 1) for part in argument.split())["file"]
        os.mkfifo(fifo_path)
        fds.append(os.open(fifo_path, os.O_RDWR | os.O_NONBLOCK))
        fcntl.fcntl(fds[0], fcntl.F_SETPIPE_SZ, 262144)
        return 1

    monkeypatch.setattr(FakeVolumeController, "load_module", load_module)
    await server.acquire()
    try:
        await PipeSink.create(server, "soloist")

        assert fcntl.fcntl(fds[0], fcntl.F_GETPIPE_SZ) == 65536
    finally:
        for fd in fds:
            os.close(fd)
        await server.release()


async def test_set_volume_forwards_raw_percentage(server: PulseCaptureServer) -> None:
    """set_volume passes the raw percentage (also above 100) to the controller."""
    await server.acquire()
    try:
        sink = await PipeSink.create(server, "soloist")
        await sink.set_volume(400.0)
        await sink.set_volume(85.5)
        controller = FakeVolumeController.instances[-1]
        assert controller.volume_calls == [(sink.sink_name, 400.0), (sink.sink_name, 85.5)]
    finally:
        await server.release()


def test_set_sink_volume_raw_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    """The raw setter maps percentage linearly onto PA_VOLUME_NORM, with clamping."""
    controller = pulse_capture.PAVolumeController.__new__(pulse_capture.PAVolumeController)
    applied: list[tuple[str, int, int]] = []

    def fake_apply(sink_name: str, pa_volume: int, channels: int) -> bool:
        applied.append((sink_name, pa_volume, channels))
        return True

    monkeypatch.setattr(controller, "_apply_sink_volume", fake_apply)

    assert controller.set_sink_volume_raw("sink", 100.0) is True
    assert applied[-1] == ("sink", PA_VOLUME_NORM, 2)
    # linear (no taper): 50% is exactly half of PA_VOLUME_NORM
    controller.set_sink_volume_raw("sink", 50.0)
    assert applied[-1][1] == PA_VOLUME_NORM // 2
    # values above 100% amplify linearly (reciprocal cubic compensation)
    controller.set_sink_volume_raw("sink", 400.0)
    assert applied[-1][1] == PA_VOLUME_NORM * 4
    # clamped to the sane maximum and to zero
    controller.set_sink_volume_raw("sink", 1_000_000.0)
    assert applied[-1][1] == round(PA_VOLUME_NORM * MAX_RAW_VOLUME_PCT / 100.0)
    controller.set_sink_volume_raw("sink", -5.0)
    assert applied[-1][1] == 0


async def test_suspend_resume_use_pactl(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """suspend/resume invoke pactl against the private server."""
    calls: list[tuple[tuple[str, ...], dict[str, str] | None, float | None]] = []

    async def fake_check_output(
        *args: str, env: dict[str, str] | None = None, timeout: float | None = None
    ) -> tuple[int, bytes]:
        calls.append((args, env, timeout))
        return 0, b""

    monkeypatch.setattr(pulse_capture, "check_output", fake_check_output)
    await server.acquire()
    try:
        sink = await PipeSink.create(server, "soloist")
        await sink.suspend()
        await sink.resume()
        assert calls[0][0] == (
            "pactl",
            "--server",
            server.server_address,
            "suspend-sink",
            sink.sink_name,
            "1",
        )
        assert calls[1][0][-1] == "0"
        assert calls[0][1] is not None
        assert calls[0][1]["PULSE_SERVER"] == server.server_address
    finally:
        await server.release()


@pytest.mark.parametrize("unload_succeeds", [True, False])
async def test_unload_idempotent_and_fifo_cleanup(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch, unload_succeeds: bool
) -> None:
    """Unload removes the module once and cleans up the FIFO file, also when the unload fails."""
    record_unload = FakeVolumeController.unload_module

    def unload_module(self: FakeVolumeController, module_index: int) -> bool:
        record_unload(self, module_index)
        return unload_succeeds

    monkeypatch.setattr(FakeVolumeController, "unload_module", unload_module)
    await server.acquire()
    try:
        sink = await PipeSink.create(server, "soloist")
        # the real pipe-sink module creates the FIFO; simulate that
        sink.fifo_path.touch()

        await sink.unload()
        controller = FakeVolumeController.instances[-1]
        assert controller.unload_module_calls == [1]
        assert not sink.fifo_path.exists()

        await sink.unload()
        assert controller.unload_module_calls == [1]
    finally:
        await server.release()


async def test_discard_unread_audio_empties_the_fifo(server: PulseCaptureServer) -> None:
    """Audio left unread in the FIFO is thrown away, without waiting for more."""
    await server.acquire()
    try:
        sink = await PipeSink.create(server, "soloist")
        os.mkfifo(sink.fifo_path)
        # the pipe-sink module holds the FIFO open for writing, like this
        writer = os.open(sink.fifo_path, os.O_RDWR | os.O_NONBLOCK)
        try:
            os.write(writer, b"\x01" * 5000)

            assert await sink.discard_unread_audio() == 5000
            assert await sink.discard_unread_audio() == 0
        finally:
            os.close(writer)
    finally:
        await server.release()


async def test_discard_unread_audio_without_a_fifo(server: PulseCaptureServer) -> None:
    """A sink whose FIFO is gone has nothing to throw away."""
    await server.acquire()
    try:
        sink = await PipeSink.create(server, "soloist")

        assert await sink.discard_unread_audio() == 0
    finally:
        await server.release()


async def test_crash_restart_bumps_generation(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unexpected daemon exit triggers a restart with a new generation."""
    pactl = AsyncMock(return_value=(0, b""))
    monkeypatch.setattr(pulse_capture, "check_output", pactl)
    await server.acquire()
    try:
        stale_sink = await PipeSink.create(server, "soloist")
        assert server.generation == 1
        old_controller = FakeVolumeController.instances[-1]

        FakeAsyncProcess.instances[0].crash()
        await _wait_for(lambda: server.generation == 2)

        # a fresh daemon and controller are in place, the old controller is gone
        assert len(FakeAsyncProcess.instances) == 2
        assert not FakeAsyncProcess.instances[1].closed
        assert old_controller.closed
        new_controller = FakeVolumeController.instances[-1]
        assert new_controller is not old_controller

        # a sink from before the crash leaves the volume and suspend state alone
        await stale_sink.set_volume(50.0)
        await stale_sink.suspend()
        assert not new_controller.volume_calls
        pactl.assert_not_awaited()

        # a sink from before the crash skips the module unload (module died
        # with the old daemon; the index would target the wrong module now)
        await stale_sink.unload()
        assert not new_controller.unload_module_calls

        # creating a sink against the restarted daemon works
        sink = await PipeSink.create(server, "soloist")
        assert new_controller.load_module_calls
        assert sink.sink_name.startswith("soloist_")
    finally:
        await server.release()


async def test_release_during_restart_backoff(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Releasing while the supervisor waits to restart stops cleanly."""
    monkeypatch.setattr(pulse_capture, "_RESTART_BACKOFF_INITIAL", 60.0)
    await server.acquire()
    proc = FakeAsyncProcess.instances[0]
    proc.crash()
    # give the supervisor a chance to enter its backoff sleep
    await asyncio.sleep(0.05)
    await server.release()
    assert server.generation == 1
    assert len(FakeAsyncProcess.instances) == 1


def test_get_pulse_capture_server_is_shared(tmp_path: Path) -> None:
    """The accessor returns one shared instance per mass object."""
    mass = Mock()
    mass.runtime_path = str(tmp_path)
    first = pulse_capture.get_pulse_capture_server(mass)
    assert pulse_capture.get_pulse_capture_server(mass) is first
    other_mass = Mock()
    other_mass.runtime_path = str(tmp_path)
    assert pulse_capture.get_pulse_capture_server(other_mass) is not first
    # a second mass must not evict the first mass's server (it may hold a
    # running daemon that would otherwise leak unreferenced)
    assert pulse_capture.get_pulse_capture_server(mass) is first


async def test_leftovers_of_a_hard_shutdown_are_cleared_on_start(
    server: PulseCaptureServer, tmp_path: Path
) -> None:
    """A stale pid file and FIFOs from a previous run are removed before the daemon starts."""
    private_dir = tmp_path / "pulse_capture"
    private_dir.mkdir()
    (private_dir / "pid").write_text("1234", encoding="utf-8")
    (private_dir / "soloist_old.pcm").touch()

    await server.acquire()
    try:
        assert not (private_dir / "pid").exists()
        assert not (private_dir / "soloist_old.pcm").exists()
    finally:
        await server.release()


@pytest.mark.usefixtures("server")
async def test_runtime_path_with_spaces_is_refused(tmp_path: Path) -> None:
    """A runtime path with a space is refused before anything is created or started."""
    mass = Mock()
    mass.runtime_path = str(tmp_path / "Music Assistant")
    spaced_server = PulseCaptureServer(mass)

    with pytest.raises(RuntimeError, match="may not contain spaces"):
        await spaced_server.acquire()
    assert not FakeAsyncProcess.instances
    assert not (tmp_path / "Music Assistant").exists()


@pytest.mark.parametrize(
    ("patched_name", "failing_fake", "error", "match"),
    [
        ("PAVolumeController", FailingVolumeController, OSError, "pa_context_connect failed"),
        ("AsyncProcess", StartupFailingProcess, RuntimeError, r"exited during startup \(code 1\)"),
        ("AsyncProcess", HangingProcess, RuntimeError, "Timeout waiting"),
    ],
    ids=["refuses_connections", "exits_during_startup", "never_ready"],
)
async def test_failed_start_stops_the_daemon_and_can_start_again(
    server: PulseCaptureServer,
    monkeypatch: pytest.MonkeyPatch,
    patched_name: str,
    failing_fake: type,
    error: type[Exception],
    match: str,
) -> None:
    """A daemon that refuses connections, exits during startup or never gets ready is stopped."""
    with monkeypatch.context() as failing_patch:
        failing_patch.setattr(pulse_capture, "_READY_TIMEOUT", 0.05)
        failing_patch.setattr(pulse_capture, patched_name, failing_fake)
        with pytest.raises(error, match=match):
            await server.acquire()

    assert FakeAsyncProcess.instances[0].closed
    assert server.generation == 0
    # nothing was registered, so a later acquire starts afresh
    await server.acquire()
    await server.release()
    assert len(FakeAsyncProcess.instances) == 2


async def test_failed_restart_is_retried(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a restart after a crash fails, the supervisor keeps trying until one succeeds."""
    await server.acquire()
    try:
        monkeypatch.setattr(pulse_capture, "PAVolumeController", FailingVolumeController)
        FakeAsyncProcess.instances[0].crash()
        # the first restart attempt fails to connect and its daemon is stopped
        await _wait_for(
            lambda: len(FakeAsyncProcess.instances) >= 2 and FakeAsyncProcess.instances[1].closed
        )
        assert server.generation == 1

        monkeypatch.setattr(pulse_capture, "PAVolumeController", FakeVolumeController)
        await _wait_for(lambda: server.generation == 2)
        assert len(FakeAsyncProcess.instances) >= 3
        assert not FakeAsyncProcess.instances[-1].closed
    finally:
        await server.release()


async def test_cancelled_last_release_still_stops_the_daemon(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A last release that is cancelled midway still stops the daemon completely."""
    close_started = asyncio.Event()
    finish_close = asyncio.Event()

    class SlowClosingProcess(FakeAsyncProcess):
        async def close(self) -> None:
            close_started.set()
            await finish_close.wait()
            await super().close()

    monkeypatch.setattr(pulse_capture, "AsyncProcess", SlowClosingProcess)
    await server.acquire()

    release = asyncio.create_task(server.release())
    await close_started.wait()
    release.cancel()
    await asyncio.sleep(0)
    finish_close.set()
    with pytest.raises(asyncio.CancelledError):
        await release

    assert FakeAsyncProcess.instances[0].closed
    # the server counts as stopped, so the next acquire starts a new daemon
    monkeypatch.setattr(pulse_capture, "AsyncProcess", FakeAsyncProcess)
    await server.acquire()
    try:
        assert len(FakeAsyncProcess.instances) == 2
    finally:
        await server.release()


async def test_sink_needs_a_running_server(server: PulseCaptureServer) -> None:
    """A sink cannot be created before the server was acquired."""
    with pytest.raises(RuntimeError, match="not running"):
        await PipeSink.create(server, "soloist")


async def test_sink_creation_fails_when_the_module_does_not_load(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pipe sink module the daemon refuses to load fails the sink creation."""
    await server.acquire()
    try:
        monkeypatch.setattr(FakeVolumeController, "load_module", lambda *_: None)
        with pytest.raises(RuntimeError, match="Failed to load module-pipe-sink"):
            await PipeSink.create(server, "soloist")
    finally:
        await server.release()


async def test_sink_creation_fails_when_the_daemon_restarts_meanwhile(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sink whose module was loaded on a daemon that has since restarted is not handed out."""
    loading = threading.Event()
    finish_load = threading.Event()

    def load_during_restart(*_: object) -> int:
        loading.set()
        finish_load.wait(timeout=2.0)
        return 1

    monkeypatch.setattr(FakeVolumeController, "load_module", load_during_restart)
    await server.acquire()
    try:
        create = asyncio.create_task(PipeSink.create(server, "soloist"))
        assert await asyncio.to_thread(loading.wait, 2.0)
        FakeAsyncProcess.instances[0].crash()
        await _wait_for(lambda: server.generation == 2)
        finish_load.set()
        with pytest.raises(RuntimeError, match="restarted while creating sink"):
            await create
    finally:
        finish_load.set()
        await server.release()


async def test_volume_the_daemon_refuses_raises(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A volume change the daemon refuses is reported to the caller."""
    await server.acquire()
    try:
        sink = await PipeSink.create(server, "soloist")
        monkeypatch.setattr(FakeVolumeController, "set_sink_volume_raw", lambda *_: False)
        with pytest.raises(RuntimeError, match="Failed to set volume"):
            await sink.set_volume(50.0)
    finally:
        await server.release()


async def test_start_cancelled_while_connecting_closes_the_connection(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start cancelled while connecting closes the connection once it is made, and the daemon."""
    connecting = threading.Event()
    finish_connect = threading.Event()

    class SlowVolumeController(FakeVolumeController):
        def __init__(self, server: str) -> None:
            connecting.set()
            finish_connect.wait(timeout=2.0)
            super().__init__(server)

    monkeypatch.setattr(pulse_capture, "PAVolumeController", SlowVolumeController)
    acquire = asyncio.create_task(server.acquire())
    assert await asyncio.to_thread(connecting.wait, 2.0)
    acquire.cancel()
    with pytest.raises(asyncio.CancelledError):
        await acquire
    finish_connect.set()

    await _wait_for(lambda: bool(FakeVolumeController.instances))
    await _wait_for(lambda: FakeVolumeController.instances[0].closed)
    assert FakeAsyncProcess.instances[0].closed


async def test_restart_backoff_doubles_up_to_the_cap_and_resets(
    server: PulseCaptureServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed restarts double the backoff up to its cap, a successful restart resets it."""
    monkeypatch.setattr(pulse_capture, "_RESTART_BACKOFF_INITIAL", 1.0)
    backoffs: list[float] = []

    async def record_backoff(delay: float) -> None:
        backoffs.append(delay)
        if len(backoffs) == 7:
            # the restart after the second capped backoff connects
            monkeypatch.setattr(pulse_capture, "PAVolumeController", FakeVolumeController)
        await asyncio.sleep(0)

    # fake the sleep for pulse_capture only, the test's own waits stay real
    fake_asyncio = SimpleNamespace(**{**vars(asyncio), "sleep": record_backoff})
    monkeypatch.setattr(pulse_capture, "asyncio", fake_asyncio)
    await server.acquire()
    try:
        monkeypatch.setattr(pulse_capture, "PAVolumeController", FailingVolumeController)
        FakeAsyncProcess.instances[0].crash()
        await _wait_for(lambda: server.generation == 2)

        FakeAsyncProcess.instances[-1].crash()
        await _wait_for(lambda: server.generation == 3)
        assert backoffs == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 1.0]
    finally:
        await server.release()


async def test_concurrent_first_acquires_start_one_daemon(server: PulseCaptureServer) -> None:
    """Two consumers acquiring at the same time share a single daemon."""
    await asyncio.gather(server.acquire(), server.acquire())
    try:
        assert len(FakeAsyncProcess.instances) == 1
        await server.release()
        assert not FakeAsyncProcess.instances[0].closed
    finally:
        await server.release()
    assert FakeAsyncProcess.instances[0].closed
