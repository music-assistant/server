"""Tests for the AsyncProcess helper."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from signal import SIGKILL
from unittest.mock import AsyncMock, MagicMock

import psutil
import pytest

from music_assistant.helpers import process as process_module
from music_assistant.helpers.process import (
    AsyncProcess,
    check_output,
    collect_child_process_counts,
    get_subprocess_env,
    lowered_process_priority,
    open_in_thread,
    parse_child_process_name,
)
from tests.common import hold_loop_clock

# Comfortably beyond the OS pipe capacity plus asyncio's default high-water mark,
# so the bytes are guaranteed to still be queued in our own write buffer.
_MORE_THAN_THE_PIPE_HOLDS = b"\x00" * (4 * 1024 * 1024)

# Ignores SIGINT and keeps stdout open, so nothing but SIGKILL ends it and its
# pipe never reaches EOF. The marker tells the test the handler is installed.
_WEDGED_CHILD = (
    "import signal, sys, time; signal.signal(signal.SIGINT, signal.SIG_IGN); "
    "sys.stdout.write('ready\\n'); sys.stdout.flush(); time.sleep(30)"
)

# Writes more than a pipe buffer holds and never exits, so its output is still
# undelivered when the process is killed.
_NOISY_CHILD = (
    "import sys, time; sys.stdout.write('x' * 300000); sys.stdout.flush(); time.sleep(30)"
)

# Exits on SIGINT, but only after a pause, so it is still running when close() starts
# to wait for its exit, and then writes more than a pipe holds: unless something keeps
# reading, it blocks on the full pipe instead of exiting. The handler only flags the
# signal: SIGINT can land while "ready" is still being flushed, and a write from the
# handler would then fail as reentrant.
_SLOW_EXIT_LINE = "bye" * 21
_SLOW_EXIT_LINES = 5000
_SLOW_EXIT_CHILD = f"""
import signal, sys, time

interrupted = []
signal.signal(signal.SIGINT, lambda *_: interrupted.append(True))
sys.stdout.write("ready\\n")
sys.stdout.flush()
deadline = time.monotonic() + 30
while not interrupted and time.monotonic() < deadline:
    time.sleep(0.01)
if interrupted:
    time.sleep(0.5)
    sys.stdout.write("{_SLOW_EXIT_LINE}\\n" * {_SLOW_EXIT_LINES})
    sys.stdout.flush()
"""

# Exits once its stdin closes, like ffmpeg at the end of its input, but only after a
# pause and after writing more to stdout than the pipe and asyncio's read buffer hold
# together: unless something reads its stdout, it blocks on the full pipe instead of
# exiting.
_FLUSH_ON_EOF_CHILD = (
    "import sys, time; sys.stdin.read(); time.sleep(0.3); "
    "sys.stdout.write('x' * 2000000); sys.stdout.flush()"
)


@pytest.mark.parametrize("timeout", [False, True])
async def test_communicate_releases_streams(timeout: bool) -> None:
    """Communication releases its streams for cleanup, including on timeout."""
    proc = AsyncProcess(["ffprobe"], stdout=True, stderr=True)
    proc.proc = MagicMock(returncode=None)
    proc.proc.communicate = AsyncMock(
        side_effect=TimeoutError if timeout else None, return_value=(b"output", b"error")
    )
    if timeout:
        with pytest.raises(TimeoutError):
            await proc.communicate()
    else:
        assert await proc.communicate() == (b"output", b"error")
    assert proc.proc is not None
    proc.proc.stdout.read = AsyncMock(return_value=b"")
    proc.proc.stderr.readline = AsyncMock(return_value=b"")
    assert await asyncio.wait_for(proc.read(-1), 0.1) == b""
    assert await asyncio.wait_for(proc.read_stderr(), 0.1) == b""


@pytest.mark.asyncio
async def test_communicate_returns_the_output_of_a_process_that_already_exited() -> None:
    """
    A process that exited before it is asked for its output still hands it over.

    A short-lived process such as a tag probe can finish and be reaped while the event
    loop is busy, before its caller gets to communicate with it.
    """
    proc = AsyncProcess(["sh", "-c", "echo output; echo error >&2"], stdout=True, stderr=True)
    await proc.start()
    await proc.wait()

    assert await proc.communicate() == (b"output\n", b"error\n")
    await proc.close()


@pytest.mark.asyncio
async def test_communicate_refuses_a_closed_process() -> None:
    """A process that was closed has no output left to hand over."""
    proc = AsyncProcess(["sh", "-c", "sleep 30"], stdout=True, stderr=True)
    await proc.start()
    await proc.close()

    with pytest.raises(RuntimeError, match="closed process"):
        await proc.communicate()


@pytest.fixture(name="piped_process")
async def piped_process_fixture() -> AsyncGenerator[tuple[AsyncProcess, int]]:
    """
    Yield an AsyncProcess writing to a real pipe, plus its unread read end.

    The write side is a genuine asyncio pipe transport, so the flow control
    stdin_quiesced relies on behaves exactly as it does against a real process,
    while nothing consumes the read end until a test chooses to.
    """
    read_fd, write_fd = os.pipe()
    loop = asyncio.get_running_loop()
    transport, protocol = await loop.connect_write_pipe(
        asyncio.streams.FlowControlMixin, os.fdopen(write_fd, "wb", 0)
    )
    writer = asyncio.StreamWriter(transport, protocol, None, loop)
    proc = AsyncProcess(["cat"], stdin=True)
    proc.proc = MagicMock(stdin=writer)
    try:
        yield proc, read_fd
    finally:
        transport.abort()
        # abort() only schedules the callback that closes the write side, so let
        # it run before the loop goes away rather than relying on the ordering.
        await asyncio.sleep(0)
        os.close(read_fd)


def _queue_without_waiting(proc: AsyncProcess, data: bytes) -> None:
    """
    Hand data to stdin without awaiting it, leaving it in the write buffer.

    ``write`` would block on its own drain while the pipe is unread, which is the
    state these tests need to set up rather than something to wait through.
    """
    assert proc.proc is not None
    assert proc.proc.stdin is not None
    proc.proc.stdin.write(data)


async def _consume(read_fd: int, total: int) -> None:
    """Read `total` bytes off the pipe so the write buffer can empty."""
    remaining = total
    while remaining > 0:
        remaining -= len(await asyncio.to_thread(os.read, read_fd, 65536))


async def _collect_lines(
    lines: AsyncGenerator[str], into: list[str], first_seen: asyncio.Event
) -> None:
    """Collect every line of an output stream, flagging once the first one arrived."""
    async for line in lines:
        into.append(line)
        first_seen.set()


@pytest.mark.asyncio
async def test_stdin_quiesced_waits_for_the_write_buffer_to_empty(
    piped_process: tuple[AsyncProcess, int],
) -> None:
    """The block is entered only once every queued byte has reached the reader."""
    proc, read_fd = piped_process
    _queue_without_waiting(proc, _MORE_THAN_THE_PIPE_HOLDS)
    assert proc.proc is not None
    assert proc.proc.stdin is not None
    assert proc.proc.stdin.transport.get_write_buffer_size() > 0
    reader = asyncio.create_task(_consume(read_fd, len(_MORE_THAN_THE_PIPE_HOLDS)))

    async with proc.stdin_quiesced() as quiesced:
        assert quiesced is True
        assert proc.proc.stdin.transport.get_write_buffer_size() == 0

    await reader


@pytest.mark.asyncio
async def test_stdin_quiesced_reports_a_reader_that_never_catches_up(
    piped_process: tuple[AsyncProcess, int],
) -> None:
    """A reader that never consumes the pipe reports failure instead of hanging."""
    proc, _ = piped_process
    _queue_without_waiting(proc, _MORE_THAN_THE_PIPE_HOLDS)

    async with proc.stdin_quiesced(timeout=0.2) as quiesced:
        assert quiesced is False


@pytest.mark.asyncio
async def test_stdin_quiesced_keeps_writes_out_of_the_block(
    piped_process: tuple[AsyncProcess, int],
) -> None:
    """
    No write can land while the block runs, so nothing queues up behind a drain.

    This is the guarantee the block exists for: a caller telling the process
    something about the bytes it has been handed needs stdin to stay as it left it
    until the process has answered.
    """
    proc, read_fd = piped_process
    reader = asyncio.create_task(_consume(read_fd, len(b"late")))

    async with proc.stdin_quiesced() as quiesced:
        assert quiesced is True
        writing = asyncio.create_task(proc.write(b"late"))
        await asyncio.sleep(0)

        assert not writing.done()
        assert proc.proc is not None
        assert proc.proc.stdin is not None
        assert proc.proc.stdin.transport.get_write_buffer_size() == 0

    await writing
    await reader


@pytest.mark.asyncio
@pytest.mark.parametrize("buffer_stdin", [True, False])
async def test_buffer_stdin_decides_whether_a_write_can_return_before_the_pipe_took_it(
    buffer_stdin: bool,
) -> None:
    """Without a stdin buffer of ours, the drain of a write waits until all of it is in the pipe."""
    proc = AsyncProcess(["cat"], stdin=True, stdout=True, buffer_stdin=buffer_stdin)
    await proc.start()
    try:
        assert proc.proc is not None
        assert proc.proc.stdin is not None
        _, high = proc.proc.stdin.transport.get_write_buffer_limits()
        assert (high == 0) is not buffer_stdin
    finally:
        await proc.close()


@pytest.mark.asyncio
async def test_stdin_quiesced_restores_normal_writing(
    piped_process: tuple[AsyncProcess, int],
) -> None:
    """Writing carries on unaffected afterwards, on the restored buffer limits."""
    proc, read_fd = piped_process
    assert proc.proc is not None
    assert proc.proc.stdin is not None
    limits = proc.proc.stdin.transport.get_write_buffer_limits()
    reader = asyncio.create_task(_consume(read_fd, len(b"first") + len(b"second")))
    await proc.write(b"first")

    async with proc.stdin_quiesced() as quiesced:
        assert quiesced is True

    assert proc.proc.stdin.transport.get_write_buffer_limits() == limits
    await proc.write(b"second")
    await reader


@pytest.mark.asyncio
async def test_stdin_bytes_written_counts_what_was_handed_to_stdin(
    piped_process: tuple[AsyncProcess, int],
) -> None:
    """
    Bytes count as written once they were handed to stdin, however the write ends.

    A write that is cancelled while it waits for the pipe to take them still reaches
    the process.
    """
    proc, _ = piped_process
    assert proc.stdin_bytes_written == 0
    await proc.write(b"first")
    assert proc.stdin_bytes_written == len(b"first")

    writing = asyncio.create_task(proc.write(_MORE_THAN_THE_PIPE_HOLDS))
    await asyncio.sleep(0)
    assert not writing.done()
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing

    assert proc.stdin_bytes_written == len(b"first") + len(_MORE_THAN_THE_PIPE_HOLDS)


@pytest.mark.asyncio
async def test_stdin_bytes_written_leaves_out_a_write_after_end_of_file() -> None:
    """A write that came after end of file never reaches the process, so it is not counted."""
    proc = AsyncProcess(["cat"], stdin=True, stdout=True)
    await proc.start()
    await proc.write(b"hello\n")
    await proc.write_eof()

    await proc.write(b"more\n")

    assert proc.stdin_bytes_written == len(b"hello\n")
    await proc.close()


@pytest.mark.asyncio
async def test_stdin_quiesced_is_a_noop_without_a_process() -> None:
    """A process that was never started quiesces trivially rather than raising."""
    proc = AsyncProcess(["cat"], stdin=True)

    async with proc.stdin_quiesced() as quiesced:
        assert quiesced is True


@pytest.mark.asyncio
async def test_iter_stdout_drains_lines_buffered_after_exit() -> None:
    """
    Output written just before the process exits is still delivered.

    A short-lived process can write everything and be reaped before the reader
    runs, so keying the stdout reader off the returncode would drop exactly the
    output that explains why it exited.
    """
    proc = AsyncProcess(
        ["sh", "-c", "for i in $(seq 1 50); do echo line$i; done"],
        stdout=True,
        stderr=asyncio.subprocess.STDOUT,
    )
    await proc.start()
    await proc.wait()

    lines = [line async for line in proc.iter_stdout()]

    assert lines == [f"line{index}" for index in range(1, 51)]
    await proc.close()


@pytest.mark.asyncio
async def test_iter_stderr_drains_lines_buffered_after_exit() -> None:
    """Log lines written just before the process exits are still delivered."""
    proc = AsyncProcess(["sh", "-c", "for i in $(seq 1 50); do echo line$i >&2; done"], stderr=True)
    await proc.start()
    await proc.wait()

    lines = [line async for line in proc.iter_stderr()]

    assert lines == [f"line{index}" for index in range(1, 51)]
    await proc.close()


@pytest.mark.asyncio
async def test_wait_returns_once_the_attached_stderr_reader_has_every_line() -> None:
    """A caller reading the log after wait() sees the lines written just before the exit."""
    proc = AsyncProcess(["sh", "-c", "for i in $(seq 1 5); do echo line$i >&2; done"], stderr=True)
    await proc.start()
    lines: list[str] = []

    async def slow_reader() -> None:
        async for line in proc.iter_stderr():
            await asyncio.sleep(0.05)  # a busy event loop
            lines.append(line)

    proc.attach_stderr_reader(asyncio.create_task(slow_reader()))

    await proc.wait()

    assert lines == [f"line{index}" for index in range(1, 6)]
    await proc.close()


@pytest.mark.asyncio
async def test_a_timed_out_wait_leaves_the_attached_stderr_reader_running() -> None:
    """A wait that times out while the stderr reader catches up does not cut the log short."""
    proc = AsyncProcess(["sh", "-c", "echo line1 >&2; echo line2 >&2"], stderr=True)
    await proc.start()
    lines: list[str] = []

    async def slow_reader() -> None:
        async for line in proc.iter_stderr():
            await asyncio.sleep(0.2)
            lines.append(line)

    reader = asyncio.create_task(slow_reader())
    proc.attach_stderr_reader(reader)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(proc.wait(), 0.1)
    await asyncio.wait_for(reader, 5)

    assert lines == ["line1", "line2"]
    await proc.close()


@pytest.mark.asyncio
async def test_write_eof_marks_stdin_closed_while_the_process_lives() -> None:
    """
    A process that was sent EOF keeps running but can no longer be fed.

    Writing EOF closes the pipe for good, so a caller that hands the write end to
    someone else (or means to keep feeding it) has to be able to tell.
    """
    proc = AsyncProcess(["cat"], stdin=True, stdout=True)
    await proc.start()
    await proc.write(b"hello\n")

    await proc.write_eof()

    assert proc.stdin_closed
    assert not proc.closed
    assert proc.returncode is None
    # neither a further write nor a second EOF may reach the closed pipe
    await proc.write(b"more\n")
    await proc.write_eof()
    assert await proc.read_stdout() == b"hello\n"
    await proc.close()


@pytest.mark.asyncio
async def test_read_stdout_stops_once_the_process_is_closed() -> None:
    """A closed process reports EOF instead of waiting on a stream it no longer owns."""
    proc = AsyncProcess(["sh", "-c", "sleep 30"], stdout=True, stderr=asyncio.subprocess.STDOUT)
    await proc.start()
    await proc.close()

    assert await proc.read_stdout() == b""


@pytest.mark.asyncio
async def test_read_stderr_stops_once_the_process_is_closed() -> None:
    """A closed process reports EOF on stderr instead of waiting on the lock close() holds."""
    proc = AsyncProcess(["sh", "-c", "sleep 30"], stderr=True)
    await proc.start()
    await proc.close()

    assert await asyncio.wait_for(proc.read_stderr(), 1) == b""


@pytest.mark.asyncio
async def test_second_close_returns_without_waiting_out_the_stream_locks() -> None:
    """
    Closing an already-closed process is cheap.

    close() keeps the stdin/stdout locks it takes, so a second call used to sit
    through both 5s acquire timeouts - a delay paid on every supervised restart
    that closes the process before its own cleanup runs.
    """
    proc = AsyncProcess(["sh", "-c", "sleep 30"], stdout=True, stderr=asyncio.subprocess.STDOUT)
    await proc.start()
    await proc.close()

    started = time.monotonic()
    await proc.close()

    assert time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_kill_retrieves_the_exception_of_a_finished_stdin_feeder(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A stdin feeder that already failed is awaited and its failure logged.

    Awaiting only a still-pending task leaves the exception of one that already
    ended unretrieved, which asyncio reports as unhandled when it is collected;
    retrieving it without logging would drop the only trace of the failure.
    """

    async def _failing_feeder() -> None:
        raise RuntimeError("feeder blew up")

    proc = AsyncProcess(["sh", "-c", "sleep 30"], stdout=True, stderr=asyncio.subprocess.STDOUT)
    await proc.start()
    feeder = asyncio.create_task(_failing_feeder())
    await asyncio.wait([feeder])  # let it fail without retrieving the exception
    proc._stdin_feeder_task = feeder

    await proc.kill()

    # asyncio clears this flag once the exception has been retrieved; while it is
    # set the task is the one that triggers "Task exception was never retrieved"
    assert feeder._log_traceback is False
    assert "feeder blew up" in caplog.text


@pytest.mark.asyncio
async def test_kill_returns_promptly_with_output_left_in_the_pipes() -> None:
    """
    Killing a process whose pipes still hold output returns without delay.

    The reap only completes once every pipe has disconnected, and nothing reads
    them after a kill, so the pipes have to be drained for it to finish.
    """
    proc = AsyncProcess([sys.executable, "-c", _NOISY_CHILD], stdout=True, stderr=True)
    await proc.start()
    await asyncio.sleep(0.5)

    started = time.monotonic()
    await proc.kill()

    assert proc.returncode is not None
    assert time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_kill_leaves_a_live_reader_in_charge_of_stdout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A reader still on stdout when the process is killed keeps draining it until EOF.

    asyncio refuses a second concurrent read on a stream, so kill() must leave
    that pipe to the reader rather than attempt the drain itself and warn about
    the refused read; the kill closes the pipe, which is what ends the reader.
    """
    proc = AsyncProcess(
        [sys.executable, "-c", _WEDGED_CHILD], stdout=True, stderr=asyncio.subprocess.STDOUT
    )
    await proc.start()
    lines: list[str] = []
    ready = asyncio.Event()
    reader = asyncio.create_task(_collect_lines(proc.iter_stdout(), lines, ready))
    await asyncio.wait_for(ready.wait(), 5)

    started = time.monotonic()
    await proc.kill()

    assert proc.returncode == -SIGKILL
    assert time.monotonic() - started < 1
    await asyncio.wait_for(reader, 5)
    assert lines == ["ready"]
    assert "Failed to drain" not in caplog.text


@pytest.mark.asyncio
async def test_close_reaps_a_child_that_never_closes_its_pipes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A child holding its pipes open must not keep close() from reaping it.

    Draining stdout is what lets a healthy process flush before it is reaped, so
    an unbounded drain waits out a wedged child forever and the terminate/SIGKILL
    escalation is never reached.
    """
    monkeypatch.setattr(process_module, "PIPE_DRAIN_TIMEOUT", 0.2)
    proc = AsyncProcess(
        [sys.executable, "-c", _WEDGED_CHILD], stdout=True, stderr=asyncio.subprocess.STDOUT
    )
    await proc.start()
    assert await proc.read_stdout() == b"ready\n"

    async with asyncio.timeout(20):
        await proc.close()

    assert proc.returncode is not None


@pytest.mark.asyncio
async def test_close_reaps_a_child_when_cancelled_mid_drain() -> None:
    """
    Cancellation landing while a pipe is draining must not leave the child running.

    Walking away there skips the terminate/SIGKILL escalation, and nothing else
    ever comes back for the process.
    """
    proc = AsyncProcess(
        [sys.executable, "-c", _WEDGED_CHILD], stdout=True, stderr=asyncio.subprocess.STDOUT
    )
    await proc.start()
    assert await proc.read_stdout() == b"ready\n"

    # well inside PIPE_DRAIN_TIMEOUT, so the cancellation lands on the stdout drain
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            await proc.close()

    assert proc.returncode is not None


@pytest.mark.asyncio
async def test_close_reaps_a_child_when_cancelled_while_waiting_for_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Cancellation landing while waiting for the process to exit must still reap it.

    That wait is where close() spends most of its time, so it is the likeliest place
    for a cancellation to land, and giving up there skips the SIGKILL escalation.
    """
    # short enough that the drain is over well before the cancellation below
    monkeypatch.setattr(process_module, "PIPE_DRAIN_TIMEOUT", 0.2)
    proc = AsyncProcess(
        [sys.executable, "-c", _WEDGED_CHILD], stdout=True, stderr=asyncio.subprocess.STDOUT
    )
    await proc.start()
    assert await proc.read_stdout() == b"ready\n"

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            await proc.close()

    assert proc.returncode is not None


@pytest.mark.asyncio
async def test_close_leaves_a_live_reader_in_charge_of_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A reader kept on stdout across close() keeps draining it while the child is reaped.

    asyncio refuses a second concurrent read on a stream, so close() must leave
    that pipe to the reader and only wait for the exit: a child that exits on
    SIGINT by itself is then reaped as such rather than SIGKILLed, and the
    reader sees everything it wrote on the way out.
    """
    # close() leaves the pipe to the reader at once
    monkeypatch.setattr(process_module, "STREAM_RELEASE_TIMEOUT", 0)
    proc = AsyncProcess(
        [sys.executable, "-c", _SLOW_EXIT_CHILD], stdout=True, stderr=asyncio.subprocess.STDOUT
    )
    await proc.start()
    lines: list[str] = []
    ready = asyncio.Event()
    reader = asyncio.create_task(_collect_lines(proc.iter_stdout(), lines, ready))
    # the loop's clock stands still until the reader has read the child out, so close()
    # never gets to its SIGKILL of a child that is exiting, however slow the machine is
    hold_loop_clock(monkeypatch, until=reader.done)
    await asyncio.wait_for(ready.wait(), 5)

    async with asyncio.timeout(5):
        await proc.close()

    assert proc.returncode == 0
    await asyncio.wait_for(reader, 5)
    assert lines == ["ready", *[_SLOW_EXIT_LINE] * _SLOW_EXIT_LINES]


@pytest.mark.asyncio
async def test_close_reaps_a_child_while_a_reader_is_still_on_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A child ignoring SIGINT is still SIGKILLed while a reader is blocked on its stdout.

    Giving up on the pipe because of the concurrent read must not skip the
    escalation: the child would stay alive and unreaped, with nothing coming
    back for it.
    """
    monkeypatch.setattr(process_module, "STREAM_RELEASE_TIMEOUT", 0.2)
    proc = AsyncProcess(
        [sys.executable, "-c", _WEDGED_CHILD], stdout=True, stderr=asyncio.subprocess.STDOUT
    )
    await proc.start()
    ready = asyncio.Event()
    reader = asyncio.create_task(_collect_lines(proc.iter_stdout(), [], ready))
    await asyncio.wait_for(ready.wait(), 5)

    async with asyncio.timeout(10):
        await proc.close()

    assert proc.returncode == -SIGKILL
    # the kill closed the pipe, which is what ends the reader
    await asyncio.wait_for(reader, 5)


@pytest.mark.asyncio
async def test_close_reaps_a_child_while_its_attached_stderr_reader_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An attached stderr reader that never sees EOF does not keep close() from reaping.

    The reader is cancelled once the release budget is spent, and the child is
    escalated to SIGKILL like any other that holds its pipes open.
    """
    monkeypatch.setattr(process_module, "PIPE_DRAIN_TIMEOUT", 0.2)
    monkeypatch.setattr(process_module, "STREAM_RELEASE_TIMEOUT", 0.2)
    proc = AsyncProcess([sys.executable, "-c", _WEDGED_CHILD], stdout=True, stderr=True)
    await proc.start()
    assert await proc.read_stdout() == b"ready\n"
    reader = asyncio.create_task(_collect_lines(proc.iter_stderr(), [], asyncio.Event()))
    proc.attach_stderr_reader(reader)
    await asyncio.sleep(0)  # let the reader block on the (silent) stderr

    async with asyncio.timeout(10):
        await proc.close()

    assert proc.returncode == -SIGKILL
    assert reader.cancelled()


@pytest.mark.asyncio
async def test_close_lets_its_attached_stderr_reader_read_through_the_stdout_drain() -> None:
    """Log lines the child writes while close() drains stdout still reach the attached reader."""
    child = (
        "import sys, time; sys.stdin.read()\n"
        "for i in range(20):\n"
        "    sys.stderr.write(f'line{i}\\n'); sys.stderr.flush(); time.sleep(0.01)"
    )
    proc = AsyncProcess([sys.executable, "-c", child], stdin=True, stdout=True, stderr=True)
    await proc.start()
    lines: list[str] = []
    reader = asyncio.create_task(_collect_lines(proc.iter_stderr(), lines, asyncio.Event()))
    proc.attach_stderr_reader(reader)
    await asyncio.sleep(0)  # let the reader block on the (silent) stderr

    async with asyncio.timeout(10):
        await proc.close()

    assert lines == [f"line{index}" for index in range(20)]


@pytest.mark.asyncio
async def test_close_cancelled_mid_drain_does_not_wait_out_its_stderr_reader() -> None:
    """
    Cancellation landing on the stdout drain does not leave close() waiting on stderr.

    An attached stderr reader only ends once the child exits, which a child with
    output left to write cannot do while nothing reads its stdout: waiting for that
    reader first spends the whole release budget on a child the reap ends at once.
    """
    proc = AsyncProcess(
        [sys.executable, "-c", _FLUSH_ON_EOF_CHILD], stdin=True, stdout=True, stderr=True
    )
    await proc.start()
    reader = asyncio.create_task(_collect_lines(proc.iter_stderr(), [], asyncio.Event()))
    proc.attach_stderr_reader(reader)
    started = time.monotonic()

    # the child writes nothing before its pause is over, so the cancellation lands on
    # the stdout drain
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await proc.close()

    # far below STREAM_RELEASE_TIMEOUT, and with its output read the child exits by itself
    assert time.monotonic() - started < 2.5
    assert proc.returncode == 0


@pytest.mark.asyncio
async def test_a_concurrent_close_does_not_leave_stdout_to_a_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Two overlapping close() calls still leave stdout reporting EOF afterwards.

    The second call times out on the locks the first one holds, which must not
    pass for a reader keeping the stream: a later read would then wait forever
    on a lock no reader is going to release.
    """
    monkeypatch.setattr(process_module, "STREAM_RELEASE_TIMEOUT", 0.2)
    proc = AsyncProcess(["sleep", "30"], stdout=True)
    await proc.start()

    await asyncio.gather(proc.close(), proc.close())

    assert proc.returncode is not None
    assert await asyncio.wait_for(proc.read_stdout(), 1) == b""


def test_parse_child_process_name() -> None:
    """Test that a /proc stat line yields the process name only for a matching parent."""
    # comm may contain spaces and parentheses; ppid is the field after the state field
    stat = "4321 (ffmpeg (edit)) S 100 4321 4321 0 -1 4194304\n"
    assert parse_child_process_name(stat, parent_pid=100) == "ffmpeg (edit)"
    assert parse_child_process_name(stat, parent_pid=999) is None
    assert parse_child_process_name("garbage without fields", parent_pid=100) is None


def test_collect_child_process_counts(tmp_path: Path) -> None:
    """Test that children of the given pid are counted by name from a fake /proc."""

    def _write(pid: int, comm: str, ppid: int, state: str = "S") -> None:
        proc_dir = tmp_path / str(pid)
        proc_dir.mkdir()
        (proc_dir / "stat").write_text(f"{pid} ({comm}) {state} {ppid} {pid} {pid} 0 -1\n")

    _write(11, "ffmpeg", ppid=100)
    _write(12, "ffmpeg", ppid=100)
    _write(13, "librespot", ppid=100)
    _write(14, "ffmpeg", ppid=999)  # child of another process, not counted
    _write(15, "ffmpeg", ppid=100, state="Z")  # a defunct child is the leak signal, still counted
    (tmp_path / "self").mkdir()  # non-numeric entries are skipped
    (tmp_path / "42").mkdir()  # a process that exits mid-walk leaves no stat file
    assert collect_child_process_counts(tmp_path, parent_pid=100) == {"ffmpeg": 3, "librespot": 1}
    # no children of this pid
    assert collect_child_process_counts(tmp_path, parent_pid=555) == {}
    # /proc absent, for example on non-Linux platforms
    assert collect_child_process_counts(tmp_path / "nowhere", parent_pid=100) is None


def test_collect_child_process_counts_tolerates_non_utf8_comm(tmp_path: Path) -> None:
    """Test that a child whose name holds non-UTF-8 bytes is counted, not raised on."""
    proc_dir = tmp_path / "16"
    proc_dir.mkdir()
    (proc_dir / "stat").write_bytes(b"16 (odd\xff name) S 100 16 16 0 -1\n")
    counts = collect_child_process_counts(tmp_path, parent_pid=100)
    assert counts is not None
    assert sum(counts.values()) == 1


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
async def test_check_output_timeout_kills_child_processes(tmp_path: Path) -> None:
    """A command that does not finish in time is killed with everything it started."""
    pid_file = tmp_path / "child.pid"

    start = time.monotonic()
    with pytest.raises(TimeoutError):
        await check_output("sh", "-c", f"sleep 30 & echo $! > {pid_file}; wait", timeout=0.5)
    assert time.monotonic() - start < 10

    child_pid = int(pid_file.read_text())
    for _ in range(50):
        if not _is_running(child_pid):
            return
        await asyncio.sleep(0.05)
    pytest.fail("the child process outlived the timeout")


def test_get_subprocess_env_drops_supervisor_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Child processes do not inherit the Supervisor tokens but keep everything else."""
    monkeypatch.setenv("SUPERVISOR_TOKEN", "secret")
    monkeypatch.setenv("HASSIO_TOKEN", "secret")
    monkeypatch.setenv("MA_TEST_KEEP", "kept")

    env = get_subprocess_env({"MA_TEST_OVERRIDE": "1", "MA_TEST_KEEP": "overridden"})

    assert "SUPERVISOR_TOKEN" not in env
    assert "HASSIO_TOKEN" not in env
    assert env["MA_TEST_KEEP"] == "overridden"
    assert env["MA_TEST_OVERRIDE"] == "1"
    assert get_subprocess_env()["MA_TEST_KEEP"] == "kept"


def _is_running(pid: int) -> bool:
    """Return whether a process runs; a killed one nobody reaped yet (a zombie) does not."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    # the state follows the command name, which is wrapped in parentheses
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


async def test_open_in_thread_closes_a_descriptor_opened_after_cancellation(
    tmp_path: Path,
) -> None:
    """An open that only completes after its caller was cancelled leaves no descriptor behind."""
    path = tmp_path / "track.flac"
    path.write_bytes(b"x")
    started = threading.Event()
    release = threading.Event()
    opened: list[int] = []

    def _slow_open(file: str, flags: int) -> int:
        started.set()
        release.wait(5)
        opened.append(os.open(file, flags))
        return opened[0]

    task = asyncio.create_task(open_in_thread(_slow_open, str(path), os.O_RDONLY))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()

    async with asyncio.timeout(5):
        while not opened:
            await asyncio.sleep(0.01)
        # the late descriptor is closed on the event loop once the open completes
        while True:
            try:
                os.fstat(opened[0])
            except OSError:
                break
            await asyncio.sleep(0.01)


_PRINT_NICE = [sys.executable, "-c", "import os; print(os.nice(0))"]


async def _nice_of_new_process() -> int:
    """Return the OS nice value an AsyncProcess started here runs at."""
    async with AsyncProcess(_PRINT_NICE, stdout=True) as process:
        return int(await process.read(100))


async def test_lowered_process_priority_reaches_only_the_processes_of_the_block() -> None:
    """A process started in the block runs at a lower priority, one started elsewhere does not."""
    server_nice = psutil.Process().nice()
    lowered = asyncio.Event()

    async def _elsewhere() -> int:
        await lowered.wait()
        return await _nice_of_new_process()

    elsewhere = asyncio.create_task(_elsewhere())
    with lowered_process_priority(5):
        lowered.set()
        assert await _nice_of_new_process() == server_nice + 5
        assert await elsewhere == server_nice

    assert await _nice_of_new_process() == server_nice


async def test_lowered_process_priority_without_a_nice_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Where the OS has no command to lower a priority, the process starts all the same.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(process_module, "_get_nice_path", lambda: None)

    with lowered_process_priority(5):
        assert await _nice_of_new_process() == psutil.Process().nice()
