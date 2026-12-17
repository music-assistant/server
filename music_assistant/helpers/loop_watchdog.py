"""Name the code that holds the event loop long enough to make playback stutter."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import TYPE_CHECKING, Final

from music_assistant.constants import MASS_LOGGER_NAME

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType

    from music_assistant.helpers.json import SerializableType
    from music_assistant.mass import MusicAssistant

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.helpers.loop_watchdog")

_CORE_PACKAGE: Final[str] = "music_assistant"
_PROVIDERS_PACKAGE: Final[str] = f"{_CORE_PACKAGE}.providers"
# Every callback of the event loop runs inside this code; the frames that call it are the loop's own.
_CALLBACK_RUNNER: Final = asyncio.Handle._run.__code__
_MAX_REPORTED_LOCATIONS: Final[int] = 10


class LoopWatchdog:
    """
    Name the provider or module whose callback holds the event loop longer than a threshold.

    A hold counts only when the samples of the stack, an interval apart, see one callback in one
    provider or module for it; a delay that several callbacks add up to is put on none of them.
    Every hold of the threshold is reported, a shorter one can be, always with the time it was
    seen. The first stall at a location is logged as a warning, a repeat at debug level. The
    diagnostics report counts the stalls per provider or module.
    """

    def __init__(self, mass: MusicAssistant, interval: float = 0.1, threshold: float = 0.5) -> None:
        """
        Initialize the watchdog.

        :param mass: The Music Assistant server, whose event loop it watches.
        :param interval: Seconds between two samples of the stack of the event loop thread.
        :param threshold: Seconds of a hold of the event loop by one callback that is always
            reported as a stall.
        """
        self._mass = mass
        self._interval = interval
        self._threshold = threshold
        self._stalls: dict[str, _ModuleStalls] = {}
        self._thread: threading.Thread | None = None
        self._stopped = threading.Event()
        self._unregister_diagnostics: Callable[[], None] | None = None

    def start(self) -> None:
        """Start watching the event loop; call this from the event loop."""
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="loop_watchdog", daemon=True)
        self._thread.start()
        self._unregister_diagnostics = self._mass.diagnostics.register_section(
            "core.loop_watchdog", self._get_diagnostics
        )

    def stop(self) -> None:
        """Stop watching the event loop and end the watchdog thread."""
        if self._thread is None:
            return
        self._stopped.set()
        self._thread.join()
        self._thread = None
        if self._unregister_diagnostics is not None:
            self._unregister_diagnostics()

    def _watch(self) -> None:
        """Sample the stack of the event loop thread every interval and follow its callbacks."""
        # The samples come an interval apart, so a hold of the threshold (a multiple of the
        # interval) gets at least threshold / interval of them, which span one interval less.
        # Spans come in whole intervals: cut halfway, so a wake up to half an interval late is fine.
        reported_span = self._threshold - 1.5 * self._interval
        held: _HeldCallback | None = None
        wake_at = time.monotonic()
        while True:
            # a fixed cadence, so the time a sample takes does not stretch the interval
            wake_at += self._interval
            if self._stopped.wait(max(0.0, wake_at - time.monotonic())):
                return
            now = time.monotonic()
            if now - wake_at > self._interval:
                # the thread could not run for a while: skip the wakes it missed
                wake_at = now
            seen = _find_callback(sys._current_frames().get(self._mass.loop_thread_id), now)
            if (
                held is not None
                and seen is not None
                and seen.runner is held.runner
                and seen.site.module == held.site.module
            ):
                held.last_seen = now
                continue
            # The callback ended, another one runs, or the same one runs code of another provider
            # or module (an eagerly started task, say): only a proven hold of the loop counts.
            if held is not None and (held_for := held.last_seen - held.first_seen) >= reported_span:
                self._mass.loop.call_soon_threadsafe(
                    self._record, round(held_for * 1000), held.site
                )
            held = seen

    def _record(self, stall_ms: int, site: _StallSite) -> None:
        """Count a stall of the event loop and log it, as a warning the first time at its location."""
        stalls = self._stalls.setdefault(site.module, _ModuleStalls())
        level = logging.DEBUG if site.location in stalls.locations else logging.WARNING
        stalls.count += 1
        stalls.longest_ms = max(stalls.longest_ms, stall_ms)
        stalls.locations[site.location] += 1
        if site.provider_domain is None:
            LOGGER.log(
                level,
                "%s held the event loop for at least %s ms at %s, which can make playback stutter.",
                site.module,
                stall_ms,
                site.location,
            )
        else:
            LOGGER.log(
                level,
                "%s held the event loop for at least %s ms at %s, which can make playback stutter. "
                "Please report this to its maintainer.",
                self._provider_name(site.provider_domain),
                stall_ms,
                site.location,
            )

    def _provider_name(self, domain: str) -> str:
        """Return the name of a provider for the log, its domain when it has no manifest."""
        try:
            return self._mass.get_provider_manifest(domain).name
        except KeyError:
            return domain

    def _get_diagnostics(self) -> dict[str, SerializableType]:
        """Return the stalls of the event loop per provider or module, most frequent first."""
        return {
            "threshold_ms": round(self._threshold * 1000),
            "stalls": {
                module: {
                    "count": stalls.count,
                    "longest_ms": stalls.longest_ms,
                    "locations": dict(stalls.locations.most_common(_MAX_REPORTED_LOCATIONS)),
                }
                for module, stalls in sorted(
                    self._stalls.items(), key=lambda item: item[1].count, reverse=True
                )
            },
        }


@dataclass(frozen=True, slots=True)
class _StallSite:
    """Where the event loop was held, as found in a sample of its stack."""

    # the provider package for code of a provider, otherwise the module of the code
    module: str
    provider_domain: str | None
    # relative to the provider folder for code of a provider
    file: str
    line: int
    function: str
    # the innermost frame, when the code of a provider called other code that held the loop
    inside: str | None = None

    @property
    def location(self) -> str:
        """Return the file, line and function of the site, and of the code it called."""
        location = f"{self.file}:{self.line} in {self.function}"
        return f"{location}, inside {self.inside}" if self.inside else location


@dataclass(slots=True)
class _HeldCallback:
    """A stretch of a run of a callback in which the samples blame one provider or module."""

    # The frame in which the loop runs the callback, which identifies this run: held here, it
    # cannot be freed and its memory reused for the frame of a later run.
    runner: FrameType
    site: _StallSite
    first_seen: float
    last_seen: float


@dataclass(slots=True)
class _ModuleStalls:
    """The stalls of the event loop put on one provider or module."""

    count: int = 0
    longest_ms: int = 0
    # the number of stalls at each location
    locations: Counter[str] = field(default_factory=Counter)


def _find_callback(frame: FrameType | None, seen_at: float) -> _HeldCallback | None:
    """
    Return the callback the event loop runs, from the current frame of its thread.

    :param frame: The current frame of the event loop thread, None when it has none.
    :param seen_at: When the frame was taken, by the monotonic clock.
    :return: The callback, None when the loop runs none, such as while it waits for events.
    """
    callback_frames: list[FrameType] = []
    while frame is not None and frame.f_code is not _CALLBACK_RUNNER:
        callback_frames.append(frame)
        frame = frame.f_back
    if frame is None or not callback_frames:
        return None
    return _HeldCallback(frame, _find_stall_site(callback_frames), seen_at, seen_at)


def _find_stall_site(callback_frames: list[FrameType]) -> _StallSite:
    """
    Return where a callback holds the event loop.

    That is the innermost frame of a provider, so a provider is held to account for the
    requirements it calls; the innermost frame is added when it is not the provider's code.
    Without one it is the innermost frame of the server's own code, and without that the
    innermost frame of the callback.

    :param callback_frames: The frames of the callback, the innermost first.
    """
    for callback_frame in callback_frames:
        module = _module_name(callback_frame)
        if module.startswith(f"{_PROVIDERS_PACKAGE}."):
            domain = module.split(".")[2]
            package = f"{_PROVIDERS_PACKAGE}.{domain}"
            filename = callback_frame.f_code.co_filename
            # an update or removal of the provider can purge it while its code still runs
            if (package_module := sys.modules.get(package)) is not None:
                file = os.path.relpath(filename, package_module.__path__[0])
            else:
                file = PurePath(filename).name
            innermost = callback_frames[0]
            innermost_module = _module_name(innermost)
            return _StallSite(
                module=package,
                provider_domain=domain,
                file=file,
                line=callback_frame.f_lineno,
                function=callback_frame.f_code.co_name,
                inside=None
                if innermost_module == package or innermost_module.startswith(f"{package}.")
                else f"{innermost_module}:{innermost.f_lineno} in {innermost.f_code.co_name}",
            )
    site_frame = next(
        (
            callback_frame
            for callback_frame in callback_frames
            if _module_name(callback_frame).partition(".")[0] == _CORE_PACKAGE
        ),
        callback_frames[0],
    )
    return _StallSite(
        module=_module_name(site_frame),
        provider_domain=None,
        file=PurePath(site_frame.f_code.co_filename).name,
        line=site_frame.f_lineno,
        function=site_frame.f_code.co_name,
    )


def _module_name(frame: FrameType) -> str:
    """Return the name of the module the code of a frame belongs to."""
    return str(frame.f_globals.get("__name__") or "<unknown>")
