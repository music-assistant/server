"""
AsyncProcess.

Wrapper around asyncio subprocess to help with using pipe streams and
taking care of properly closing the process in case of exit (on both success and failures),
without deadlocking.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys

# if TYPE_CHECKING:
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from functools import cache
from pathlib import Path
from signal import SIGINT, SIGKILL
from types import TracebackType
from typing import Any, Self

from music_assistant.constants import MASS_LOGGER_NAME, VERBOSE_LOG_LEVEL

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.helpers.process")

DEFAULT_CHUNKSIZE = 64000

# Ceiling on draining a pipe while closing. A child wedged in a read syscall never
# closes its pipes, so an unbounded drain would keep close() from ever reaching the
# terminate/SIGKILL escalation that actually reaps it.
PIPE_DRAIN_TIMEOUT = 5

# Ceiling on waiting for a caller's reader or writer to let go of a stream while
# closing. A reader still on a pipe past it keeps that pipe: asyncio refuses a second
# concurrent read, so the drain is left to the reader and the process is only waited for.
STREAM_RELEASE_TIMEOUT = 5

_PROC_ROOT = Path("/proc")

# OS nice value of the processes started in the current context, see lowered_process_priority()
_PROCESS_NICE: ContextVar[int] = ContextVar("PROCESS_NICE", default=0)


def get_subprocess_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Get environment for subprocess, without LD_PRELOAD or the Supervisor tokens."""
    result = dict(os.environ)
    for key in ("LD_PRELOAD", "SUPERVISOR_TOKEN", "HASSIO_TOKEN"):
        result.pop(key, None)
    if env:
        result.update(env)
    return result


@contextmanager
def lowered_process_priority(nice: int) -> Iterator[None]:
    """
    Start every :class:`AsyncProcess` of the block at a lower OS scheduling priority.

    Holds for the calling task and the tasks it creates in the block; processes started
    anywhere else keep the priority of the server. A no-op where the OS has no such priority.

    :param nice: The OS nice value to add to that of the server.
    """
    token = _PROCESS_NICE.set(nice)
    try:
        yield
    finally:
        _PROCESS_NICE.reset(token)


def descriptor_path(fd: int) -> str:
    """
    Return a path that opens the file of an open descriptor.

    Opening it reaches that same file wherever its path leads by now, also from a child
    process the descriptor is passed to (``pass_fds``).

    :param fd: The open descriptor.
    """
    # on Linux every open gets a file position of its own; on macOS it shares the descriptor's
    return f"/proc/self/fd/{fd}" if sys.platform == "linux" else f"/dev/fd/{fd}"


async def open_in_thread(opener: Callable[[str, int], int], path: str, flags: int) -> int:
    """
    Open a path in a worker thread with an opener like that of open() and return the descriptor.

    A descriptor the opener only returns after the caller was cancelled is closed.

    :param opener: Called with the path and the os.open flags, returns the descriptor.
    :param path: The path to open.
    :param flags: The flags for os.open.
    """
    task = asyncio.ensure_future(asyncio.to_thread(opener, path, flags))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(_close_late_descriptor)
        raise


def collect_child_process_counts(
    proc_root: Path = _PROC_ROOT, parent_pid: int | None = None
) -> dict[str, int] | None:
    """
    Return the server's direct child processes grouped by process name.

    Reads Linux /proc so stranded children, such as ffmpeg left behind by an interrupted
    stream, show up in the always-on diagnostics dump without a psutil dependency. Returns
    None where /proc is unavailable, for example on non-Linux platforms.

    :param proc_root: Mount point of the proc filesystem (overridable for tests).
    :param parent_pid: Pid whose children are counted (defaults to this process).
    """
    if parent_pid is None:
        parent_pid = os.getpid()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return None
    counts: Counter[str] = Counter()
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            # a comm may hold non-UTF-8 bytes, so decode leniently rather than raise
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            # the process may exit between listing /proc and reading its stat file
            continue
        name = parse_child_process_name(stat, parent_pid)
        if name is not None:
            counts[name] += 1
    return dict(sorted(counts.items()))


def parse_child_process_name(stat: str, parent_pid: int) -> str | None:
    """
    Return the process name from a /proc/<pid>/stat line, or None if it is not a child.

    :param stat: Contents of a /proc/<pid>/stat file.
    :param parent_pid: Only a line whose parent pid equals this value returns a name.
    """
    # the comm field is parenthesized and may itself contain spaces or ')', so anchor on
    # the last ')': the fields after it start at state, with ppid the second of those.
    name_start = stat.find("(")
    name_end = stat.rfind(")")
    if name_start == -1 or name_end < name_start:
        return None
    fields = stat[name_end + 1 :].split()
    if len(fields) < 2 or not fields[1].isdigit():
        return None
    if int(fields[1]) != parent_pid:
        return None
    return stat[name_start + 1 : name_end]


class AsyncProcess:
    """
    AsyncProcess.

    Wrapper around asyncio subprocess to help with using pipe streams and
    taking care of properly closing the process in case of exit (on both success and failures),
    without deadlocking.
    """

    _stdin_feeder_task: asyncio.Task[None] | None = None  # used for ffmpeg
    _stderr_reader_task: asyncio.Task[None] | None = None  # used for ffmpeg

    def __init__(
        self,
        args: list[str],
        stdin: bool | int | None = None,
        stdout: bool | int | None = None,
        stderr: bool | int | None = False,
        name: str | None = None,
        env: dict[str, str] | None = None,
        pass_fds: tuple[int, ...] = (),
        buffer_stdin: bool = True,
    ) -> None:
        """
        Initialize AsyncProcess.

        :param args: Command and arguments to execute.
        :param stdin: Stdin configuration (True for PIPE, False for None, or custom).
        :param stdout: Stdout configuration (True for PIPE, False for None, or custom).
        :param stderr: Stderr configuration (True for PIPE, False for DEVNULL, or custom).
        :param name: Process name for logging.
        :param env: Environment variables for the subprocess (None inherits parent env).
        :param pass_fds: Extra file descriptors kept open in the child (e.g. an
            input pipe the command reads as ``pipe:<fd>``); the caller owns them.
        :param buffer_stdin: Let :meth:`write` return while part of what it wrote still
            waits in a buffer of ours (up to 64 KiB); False returns only once all of it
            is in the pipe to the process.
        """
        self.proc: asyncio.subprocess.Process | None = None
        if name is None:
            name = Path(args[0]).name
        self.name = name
        self.logger = LOGGER.getChild(name)
        self._args = args
        self._stdin = None if stdin is False else stdin
        self._stdout = None if stdout is False else stdout
        self._stderr = asyncio.subprocess.DEVNULL if stderr is False else stderr
        self._env = get_subprocess_env(env)
        self._pass_fds = pass_fds
        self._buffer_stdin = buffer_stdin
        self._stderr_lock = asyncio.Lock()
        self._stdout_lock = asyncio.Lock()
        self._stdin_lock = asyncio.Lock()
        self._close_called = False
        self._stdin_eof = False
        self._stdin_bytes_written = 0
        # set by close() or kill() when a reader still held stdout: that reader then
        # stays in charge of the stream until EOF
        self._stdout_left_to_reader = False
        # the same for stderr, where close() also leaves the stream to an attached reader task
        self._stderr_left_to_reader = False
        self._returncode: int | None = None

    @property
    def closed(self) -> bool:
        """Return if the process was closed."""
        return self._close_called or self.returncode is not None

    @property
    def stdin_closed(self) -> bool:
        """
        Return if stdin can no longer be written to.

        True once end of file was written: that closes the pipe for good while the
        process itself lives on, so a caller that means to keep feeding it has to
        read this rather than :attr:`closed`.
        """
        return self._stdin_eof or self.closed

    @property
    def stdin_bytes_written(self) -> int:
        """Return how many bytes were handed to stdin since the process was created."""
        return self._stdin_bytes_written

    @property
    def returncode(self) -> int | None:
        """Return the erturncode of the process."""
        if self._returncode is not None:
            return self._returncode
        if self.proc is None:
            return None
        if (ret_code := self.proc.returncode) is not None:
            self._returncode = ret_code
        return ret_code

    async def __aenter__(self) -> Self:
        """Enter context manager."""
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        """Exit context manager."""
        # make sure we close and cleanup the process
        await self.close()
        self._returncode = self.returncode
        return None

    async def start(self) -> None:
        """Perform Async init of process."""
        self.proc = await asyncio.create_subprocess_exec(
            *_get_nice_args(),
            *self._args,
            stdin=asyncio.subprocess.PIPE if self._stdin is True else self._stdin,
            stdout=asyncio.subprocess.PIPE if self._stdout is True else self._stdout,
            stderr=asyncio.subprocess.PIPE if self._stderr is True else self._stderr,
            env=self._env,
            bufsize=0,
            pass_fds=self._pass_fds,
        )
        if not self._buffer_stdin and self.proc.stdin is not None:
            # a zero high-water mark pauses the transport whenever anything is buffered,
            # so the drain in write() waits until all of it reached the pipe
            self.proc.stdin.transport.set_write_buffer_limits(high=0)
        self.logger.log(
            VERBOSE_LOG_LEVEL, "Process %s started with PID %s", self.name, self.proc.pid
        )

    async def iter_chunked(self, n: int = DEFAULT_CHUNKSIZE) -> AsyncGenerator[bytes]:
        """Yield chunks of n size from the process stdout."""
        while True:
            chunk = await self.readexactly(n)
            if len(chunk) == 0:
                break
            yield chunk

    async def iter_any(self, n: int = DEFAULT_CHUNKSIZE) -> AsyncGenerator[bytes]:
        """Yield chunks as they come in from process stdout."""
        while True:
            chunk = await self.read(n)
            if len(chunk) == 0:
                break
            yield chunk

    async def readexactly(self, n: int) -> bytes:
        """Read exactly n bytes from the process stdout (or less if eof)."""
        if self._close_called and not self._stdout_left_to_reader:
            return b""
        assert self.proc is not None  # for type checking
        assert self.proc.stdout is not None  # for type checking
        async with self._stdout_lock:
            try:
                return await self.proc.stdout.readexactly(n)
            except asyncio.IncompleteReadError as err:
                return err.partial

    async def read(self, n: int) -> bytes:
        """
        Read up to n bytes from the stdout stream.

        If n is positive, this function try to read n bytes,
        and may return less or equal bytes than requested, but at least one byte.
        If EOF was received before any byte is read, this function returns empty byte object.
        """
        if self._close_called and not self._stdout_left_to_reader:
            return b""
        assert self.proc is not None  # for type checking
        assert self.proc.stdout is not None  # for type checking
        async with self._stdout_lock:
            return await self.proc.stdout.read(n)

    async def write(self, data: bytes) -> None:
        """
        Write data to process stdin.

        Data handed over after :meth:`write_eof` is dropped rather than queued:
        the transport closed the pipe behind that eof and it cannot be reopened.

        :param data: Bytes to write.
        """
        if self._close_called or self.proc is None:
            return
        if self.proc.stdin is None:
            return
        async with self._stdin_lock:
            # checked under the lock: a write that waited here while end of file
            # was written has missed its pipe, which the transport closed behind it
            if self._stdin_eof:
                return
            self.proc.stdin.write(data)
            # counted before the drain: the bytes reach the process also when that wait is cancelled
            self._stdin_bytes_written += len(data)
            await self.proc.stdin.drain()

    @asynccontextmanager
    async def stdin_quiesced(self, timeout: float = 5.0) -> AsyncIterator[bool]:
        """
        Hold stdin quiet for a block, with what was already written seen through to the pipe.

        :meth:`write` only waits while the transport is paused, which it is only
        above the high-water mark, so it returns with up to that much still queued
        locally (64 KiB by default). This first sees those bytes through to the
        kernel pipe -- as far as it can guarantee; whether the process has read
        them is its own business -- and then keeps the write lock for the body, so
        no :meth:`write` or :meth:`write_eof` can interleave. For a caller telling
        the process something about the bytes it has been handed -- out of band,
        and in a sequence the process must not see a write inside -- that turns
        "we happen to have stopped writing" into something the block enforces.

        Yields True when stdin was emptied, False when it could not be: the
        process is then still owed bytes, so a caller whose message depends on it
        having received everything must give up rather than send it.

        :param timeout: Seconds to wait for the buffer to empty.
        """
        if self._close_called or self._stdin_eof or self.proc is None or self.proc.stdin is None:
            yield True
            return
        async with self._stdin_lock:
            yield await self._drain_stdin_locked(timeout)

    async def write_eof(self) -> None:
        """Write end of file to to process stdin."""
        if self._close_called or self.proc is None or self.proc.stdin is None:
            return
        async with self._stdin_lock:
            # checked under the lock, like write(): a second end of file that
            # waited here has nothing left to close
            if self._stdin_eof or not self.proc.stdin.can_write_eof():
                return
            # whatever the write below does, stdin is spent: the transport closes
            # the pipe on eof, and every error it raises is a pipe already gone
            self._stdin_eof = True
            try:
                self.proc.stdin.write_eof()
                await self.proc.stdin.drain()
            except (
                AttributeError,
                AssertionError,
                BrokenPipeError,
                RuntimeError,
                ConnectionResetError,
            ):
                # already exited, race condition
                pass

    async def read_stderr(self) -> bytes:
        """Read line from stderr."""
        # keyed on the close flag rather than the returncode, like read_stdout()
        if self._close_called and not self._stderr_left_to_reader:
            return b""
        assert self.proc is not None  # for type checking
        assert self.proc.stderr is not None  # for type checking
        return await self._readline(self.proc.stderr, self._stderr_lock)

    async def read_stdout(self) -> bytes:
        """Read line from stdout."""
        # keyed on the close flag rather than the returncode (like read() and
        # readexactly()): a process that already exited still has its last
        # lines sitting in the stream buffer, and those must still be readable.
        # A reader close() or kill() left the stream to reads on until EOF.
        if self._close_called and not self._stdout_left_to_reader:
            return b""
        assert self.proc is not None  # for type checking
        assert self.proc.stdout is not None  # for type checking
        return await self._readline(self.proc.stdout, self._stdout_lock)

    async def iter_stderr(self) -> AsyncGenerator[str]:
        """Iterate lines from the stderr stream as string."""
        async for line in self._iter_lines(self.read_stderr):
            yield line

    async def iter_stdout(self) -> AsyncGenerator[str]:
        """Iterate lines from the stdout stream as string."""
        async for line in self._iter_lines(self.read_stdout):
            yield line

    async def communicate(
        self,
        input: bytes | None = None,  # noqa: A002
        timeout: float | None = None,
    ) -> tuple[bytes, bytes]:
        """Communicate with the process and return stdout and stderr."""
        # keyed on the close flag rather than the returncode (like the reads): a process
        # that already exited still has its output sitting in the stream buffers
        if self._close_called:
            raise RuntimeError("communicate called on a closed process")
        # abort existing readers on stderr/stdout first before we send communicate
        async with self._stderr_lock, self._stdout_lock:
            assert self.proc is not None  # for type checking
            stdout, stderr = await asyncio.wait_for(self.proc.communicate(input), timeout)
        return (stdout, stderr)

    async def close(self) -> None:  # noqa: PLR0915
        """
        Close/terminate the process and wait for exit.

        An enclosing timeout is not a reliable bound on this call: the cleanup may
        swallow the cancellation and run to completion, and a cancellation that does
        land is only re-raised after the terminate/SIGKILL escalation has run.

        A reader the caller keeps on stdout or stderr past the release budget is
        left in place: it keeps draining its stream while the process is waited
        for and, if need be, killed.
        """
        if self._close_called and self.returncode is not None:
            # Already closed and reaped, so there is nothing left to signal or
            # drain. The stream locks below are still held by that first call
            # (or were left to a reader) and would only be waited out again.
            return
        # a concurrent second close() times out on the locks the first one holds,
        # so only the first call may leave stdout to a reader
        first_close = not self._close_called
        self._close_called = True
        if first_close and self._stderr_reader_task:
            # set before the first await, so the attached reader reads on until it is waited for
            self._stderr_left_to_reader = True
        if not self.proc:
            return

        if self._stdin_feeder_task:
            await self._cancel_and_await(self._stdin_feeder_task, "stdin feeder")

        # close stdin to signal we're done sending data
        with suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(self._stdin_lock.acquire(), STREAM_RELEASE_TIMEOUT)
        if self.proc.stdin and not self.proc.stdin.is_closing():
            self.proc.stdin.close()
        elif not self.proc.stdin and self.proc.returncode is None:
            # the process may exit between the returncode check and the signal; guard the
            # race the same way the SIGKILL delivery below does
            with suppress(ProcessLookupError, OSError):
                self.proc.send_signal(SIGINT)

        # Cancellation landing on the drains or the reap below must not walk away from a
        # child that is still running, so it is held here and re-raised at the very end.
        cancelled: asyncio.CancelledError | None = None

        # ensure we have no more readers active and stdout is drained; a reader that
        # keeps the stream past the release budget drains it itself
        stdout_left_to_reader = not await self._acquire_stream_lock(self._stdout_lock)
        if first_close:
            self._stdout_left_to_reader = stdout_left_to_reader
        if self.proc.stdout and not stdout_left_to_reader and not self.proc.stdout.at_eof():
            cancelled = await self._drain_pipe(self.proc.stdout, cancelled)
        stderr_left_to_reader = False
        # if we have a stderr task active, allow it to finish
        if self._stderr_reader_task:
            # a cancellation that cut the stdout drain short can leave the process blocked
            # on its output, where this reader would wait in vain for it to exit: the
            # reader is then stopped right away, and the reap below reads both pipes
            release_timeout = STREAM_RELEASE_TIMEOUT if cancelled is None else 0
            with suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(self._stderr_reader_task, release_timeout)
        elif self.proc.stderr and not self.proc.stderr.at_eof():
            stderr_left_to_reader = not await self._acquire_stream_lock(self._stderr_lock)
            if first_close:
                self._stderr_left_to_reader = stderr_left_to_reader
            if not stderr_left_to_reader:
                # drain stderr
                cancelled = await self._drain_pipe(self.proc.stderr, cancelled)

        # make sure the process is really cleaned up.
        # especially with pipes this can cause deadlocks if not properly guarded
        # we need to ensure stdout and stderr are flushed and stdin closed
        pid = self.proc.pid
        terminate_attempts = 0
        while self.returncode is None:
            try:
                if stdout_left_to_reader or stderr_left_to_reader:
                    # a pipe with a reader still on it cannot be read here as well
                    # (asyncio refuses the concurrent read), so only wait for the exit
                    await asyncio.wait_for(self.proc.wait(), 2)
                else:
                    # use communicate to flush all pipe buffers
                    await asyncio.wait_for(self.proc.communicate(), 2)
            except (TimeoutError, asyncio.CancelledError) as err:
                if isinstance(err, asyncio.CancelledError):
                    cancelled = cancelled or err
                terminate_attempts += 1
                self.logger.debug(
                    "Process %s with PID %s is still running (attempt %d). Sending SIGKILL...",
                    self.name,
                    pid,
                    terminate_attempts,
                )
                # Use os.kill for more direct signal delivery
                with suppress(ProcessLookupError, OSError):
                    os.kill(pid, 9)  # SIGKILL = 9
                # Give up after 5 attempts - process may be zombie
                if terminate_attempts >= 5:
                    self.logger.warning(
                        "Process %s (PID %s) did not terminate after %d SIGKILL attempts",
                        self.name,
                        pid,
                        terminate_attempts,
                    )
                    break
        self.logger.log(
            VERBOSE_LOG_LEVEL,
            "Process %s with PID %s stopped with returncode %s",
            self.name,
            self.proc.pid,
            self.returncode,
        )
        if cancelled is not None:
            raise cancelled

    async def kill(self) -> None:
        """
        Immediately kill the process with SIGKILL.

        Use this for forceful termination when the process doesn't respond to
        normal termination signals. Unlike close(), this doesn't attempt graceful
        shutdown - it immediately sends SIGKILL.

        A reader the caller still has on stdout or stderr is left in place: it
        keeps draining its stream until the kill closes the pipe.
        """
        # only the first close() or kill() may leave stdout to a reader: a lock a
        # concurrent close() holds is not a reader's
        first_close = not self._close_called
        self._close_called = True
        if not self.proc or self.returncode is not None:
            return

        pid = self.proc.pid

        if self._stdin_feeder_task:
            await self._cancel_and_await(self._stdin_feeder_task, "stdin feeder")
        if self._stderr_reader_task:
            await self._cancel_and_await(self._stderr_reader_task, "stderr reader")

        # Close stdin to signal we're done sending data
        # Note: Don't manually call feed_eof() on stdout/stderr - this causes
        # "feed_data after feed_eof" assertion errors when the subprocess transport
        # still has buffered data to deliver. Let the process termination naturally
        # close the streams.
        if self.proc.stdin and not self.proc.stdin.is_closing():
            self.proc.stdin.close()

        # Send SIGKILL immediately using os.kill for more direct signal delivery
        self.logger.debug("Killing process %s with PID %s", self.name, pid)
        with suppress(ProcessLookupError, OSError):
            os.kill(pid, 9)  # SIGKILL = 9

        # SIGKILL leaves whatever the child already wrote in the pipes, and the reap
        # below only completes once they disconnect - so drain them here rather than
        # waiting that out for output nobody is going to read. A pipe with a reader
        # still on it cannot be read here as well (asyncio refuses the concurrent
        # read), so it is left to that reader, which reads on through EOF
        if first_close:
            self._stdout_left_to_reader = self._stdout_lock.locked()
            self._stderr_left_to_reader = self._stderr_lock.locked()
        drains = [
            self._drain_under_lock(stream, lock)
            for stream, lock in (
                (self.proc.stdout, self._stdout_lock),
                (self.proc.stderr, self._stderr_lock),
            )
            if stream is not None and not lock.locked()
        ]
        try:
            await asyncio.wait_for(asyncio.gather(*drains), 2)
        except TimeoutError:
            pass  # the escalation below takes over
        except Exception as err:  # noqa: BLE001 - cleanup must not abort, the kill below still runs
            self.logger.warning("Failed to drain the pipes of PID %s: %s", pid, err)

        # Wait for process to actually terminate
        try:
            await asyncio.wait_for(self.proc.wait(), 2)
        except TimeoutError:
            # Try one more time with os.kill
            with suppress(ProcessLookupError, OSError):
                os.kill(pid, 9)
            try:
                await asyncio.wait_for(self.proc.wait(), 2)
            except TimeoutError:
                self.logger.warning(
                    "Process %s with PID %s did not terminate after SIGKILL - may be zombie",
                    self.name,
                    pid,
                )

        self.logger.log(
            VERBOSE_LOG_LEVEL,
            "Process %s with PID %s killed with returncode %s",
            self.name,
            pid,
            self.returncode,
        )

    async def wait(self) -> int:
        """Wait for the process and its stderr reader to finish and return the returncode."""
        if self._returncode is None:
            assert self.proc is not None
            self._returncode = await self.proc.wait()
        if self._stderr_reader_task:
            # asyncio.wait leaves the reader running when this wait is cancelled
            await asyncio.wait([self._stderr_reader_task], timeout=STREAM_RELEASE_TIMEOUT)
        return self._returncode

    async def wait_with_timeout(self, timeout: int) -> int:
        """Wait for the process and return the returncode with a timeout."""
        return await asyncio.wait_for(self.wait(), timeout)

    def attach_stderr_reader(self, task: asyncio.Task[None]) -> None:
        """Attach a stderr reader task to this process."""
        self._stderr_reader_task = task

    async def _readline(self, stream: asyncio.StreamReader, lock: asyncio.Lock) -> bytes:
        """
        Read a single line from one of the process' output streams.

        :param stream: The stream to read the line from.
        :param lock: The lock guarding that stream's readers.
        """
        async with lock:
            try:
                return await stream.readline()
            except ValueError as err:
                # we're waiting for a line (separator found), but the line was too big
                # this may happen with ffmpeg during a long (radio) stream where progress
                # gets outputted to the stderr but no newline
                # https://stackoverflow.com/questions/55457370/how-to-avoid-valueerror-separator-is-not-found-and-chunk-exceed-the-limit
                # NOTE: this consumes the line that was too big
                if "chunk exceed the limit" in str(err):
                    return await stream.readline()
                # raise for all other (value) errors
                raise

    async def _iter_lines(
        self, read_line: Callable[[], Coroutine[Any, Any, bytes]]
    ) -> AsyncGenerator[str]:
        """
        Yield decoded, non-empty lines until the underlying stream reaches EOF.

        :param read_line: Coroutine function returning the next raw line.
        """
        while True:
            raw = await read_line()
            if raw == b"":
                break
            if line := raw.decode("utf-8", errors="ignore").strip():
                yield line

    async def _acquire_stream_lock(self, lock: asyncio.Lock) -> bool:
        """
        Take one of the stream locks for closing, within the stream release budget.

        :param lock: The lock guarding the stream's readers.
        :return: True once the lock is held, False when a reader kept it past the budget.
        """
        try:
            await asyncio.wait_for(lock.acquire(), STREAM_RELEASE_TIMEOUT)
        except TimeoutError, asyncio.CancelledError:
            return False
        return True

    async def _drain_pipe(
        self, stream: asyncio.StreamReader, cancelled: asyncio.CancelledError | None
    ) -> asyncio.CancelledError | None:
        """
        Read whatever is left in one of the process' pipes, bounded by the drain timeout.

        :param stream: The stream to drain.
        :param cancelled: A cancellation the caller already recorded, if any.
        :return: The first cancellation seen, so the caller can re-raise it once the
            process is reaped, or None when none has landed yet.
        """
        try:
            with suppress(Exception):
                await asyncio.wait_for(stream.read(-1), PIPE_DRAIN_TIMEOUT)
        except asyncio.CancelledError as err:
            return cancelled or err
        return cancelled

    async def _drain_under_lock(self, stream: asyncio.StreamReader, lock: asyncio.Lock) -> None:
        """
        Read one of the process' pipes through to EOF, with no reader joining in meanwhile.

        :param stream: The stream to drain.
        :param lock: The lock guarding that stream's readers.
        """
        async with lock:
            await stream.read(-1)

    async def _drain_stdin_locked(self, timeout: float) -> bool:
        """
        Empty the stdin write buffer, with the write lock already held.

        :param timeout: Seconds to wait for the buffer to empty.
        :return: True once the buffer is empty, False when the wait timed out.
        """
        assert self.proc is not None  # for type checking
        assert self.proc.stdin is not None  # for type checking
        transport = self.proc.stdin.transport
        low, high = transport.get_write_buffer_limits()
        try:
            # Pausing the transport at a zero high-water mark is what makes
            # drain() resolve only once the buffer is completely empty: it
            # otherwise resolves as soon as the transport is not paused.
            transport.set_write_buffer_limits(high=0)
            await asyncio.wait_for(self.proc.stdin.drain(), timeout)
        except TimeoutError:
            return False
        except BrokenPipeError, RuntimeError, ConnectionResetError:
            # already exited, race condition: nothing is left to arrive
            return True
        finally:
            # Restore what this process was configured with rather than the
            # asyncio defaults a bare call would reinstate.
            with suppress(RuntimeError):
                transport.set_write_buffer_limits(high=high, low=low)
        return True

    async def _cancel_and_await(self, task: asyncio.Task[None], description: str) -> None:
        """
        Cancel one of this process' helper tasks and wait for it to end.

        A task that already finished is awaited too, so it is never left with an
        unretrieved exception. An unexpected error is logged rather than raised.

        :param task: The task to cancel and await.
        :param description: How the task is named when logging an unexpected error.
        """
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass  # expected when we cancel the task
        except Exception as err:  # noqa: BLE001 - the task can fail in any way, logged here
            # retrieving the failure is what keeps asyncio from reporting it as
            # unhandled once the task is collected, so log it here rather than
            # dropping the only trace of it
            level = logging.DEBUG if self._is_expected_task_error(err) else logging.WARNING
            self.logger.log(level, "The %s task ended with error: %s", description, err)

    def _is_expected_task_error(self, err: BaseException) -> bool:
        """
        Return whether a helper task error is an expected outcome rather than a failure.

        Subclasses override this to keep known-benign errors out of the warning
        log; such errors are still logged, at debug level.
        """
        return False


async def check_output(
    *args: str, env: dict[str, str] | None = None, timeout: float | None = None
) -> tuple[int, bytes]:
    """
    Run subprocess and return returncode and output.

    :param env: Optional environment overrides for the subprocess.
    :param timeout: Maximum seconds to wait for the process to exit. On expiry the
        process and everything it started are killed and TimeoutError is raised;
        None (default) waits forever.
    """
    proc = await asyncio.create_subprocess_exec(
        *args,
        stderr=asyncio.subprocess.STDOUT,
        stdout=asyncio.subprocess.PIPE,
        env=get_subprocess_env(env),
        start_new_session=timeout is not None,
    )
    try:
        async with asyncio.timeout(timeout):
            stdout, _ = await proc.communicate()
    except TimeoutError:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, SIGKILL)
        # a process stuck in I/O (e.g. on an unresponsive network share) is reaped later
        with suppress(TimeoutError):
            async with asyncio.timeout(PIPE_DRAIN_TIMEOUT):
                await proc.wait()
        raise
    assert proc.returncode is not None  # for type checking
    return (proc.returncode, stdout)


async def communicate(
    args: list[str],
    input: bytes | None = None,  # noqa: A002
) -> tuple[int, bytes, bytes]:
    """Communicate with subprocess and return returncode, stdout and stderr output."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stderr=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.PIPE if input is not None else None,
        env=get_subprocess_env(),
    )
    stdout, stderr = await proc.communicate(input)
    assert proc.returncode is not None  # for type checking
    return (proc.returncode, stdout, stderr)


def _close_late_descriptor(task: asyncio.Future[int]) -> None:
    """Close the descriptor of an open whose caller was cancelled."""
    if not task.cancelled() and task.exception() is None:
        os.close(task.result())


def _get_nice_args() -> tuple[str, ...]:
    """Return what to put before a command to start it at the priority of the current context."""
    nice = _PROCESS_NICE.get()
    if not nice or (nice_path := _get_nice_path()) is None:
        return ()
    # set by the nice command, which becomes the process itself, and not once it runs: on
    # Linux the threads a process has started by then would keep their priority
    return (nice_path, "-n", str(nice))


@cache
def _get_nice_path() -> str | None:
    """Return the path of the nice command, None where there is none."""
    return shutil.which("nice")
