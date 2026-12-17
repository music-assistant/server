"""Tests for the watchdog that names the code holding the event loop."""

from __future__ import annotations

import asyncio
import importlib
import logging
import re
import sys
import threading
import time
from importlib.util import module_from_spec, spec_from_file_location
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from music_assistant.helpers import loop_watchdog as loop_watchdog_module
from music_assistant.helpers.loop_watchdog import LOGGER, LoopWatchdog

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator
    from pathlib import Path
    from types import FrameType

# Small values keep the tests fast. The samples of a hold span up to two intervals less than it
# lasts, so a hold is that much past the threshold with room to spare.
INTERVAL = 0.03
THRESHOLD = 0.15
HOLD_SECONDS = 0.3
# well below the threshold, while 20 of them back to back are far above it
SHORT_HOLD_SECONDS = 0.04

PROVIDER_PACKAGE = "music_assistant.providers.fake_stall"
OTHER_PROVIDER_PACKAGE = "music_assistant.providers.fake_stall_other"
CORE_MODULE = "music_assistant.fake_stall_core"
REQUIREMENT_MODULE = "fake_stall_requirement"
# a requirement does the actual work, the provider and core modules call it
REQUIREMENT_SOURCE = """\
import time


def crunch(seconds):
    time.sleep(seconds)
"""
CALLER_SOURCE = """\
def hold_loop(work, seconds):
    work(seconds)


def hold_loop_elsewhere(work, seconds):
    work(seconds)


def hold_then_hand_over(work, seconds, hand_over, hand_over_seconds):
    work(seconds)
    hand_over(work, hand_over_seconds)
"""
MESSAGE = re.compile(
    r"(?P<who>.+) held the event loop for at least (?P<ms>\d+) ms at (?P<location>.+), which can make"
)
# where the requirement the fake provider and core module call holds the loop
INSIDE_REQUIREMENT = f"inside {REQUIREMENT_MODULE}:5 in crunch"


@pytest.fixture
def fake_modules(tmp_path: Path) -> Iterator[SimpleNamespace]:
    """
    Import two fake providers, a fake core module and a fake requirement they all call.

    :param tmp_path: Temporary directory for the source files.
    """
    for package in (PROVIDER_PACKAGE, OTHER_PROVIDER_PACKAGE):
        provider_dir = tmp_path / package.rsplit(".", 1)[1]
        (provider_dir / "sub").mkdir(parents=True)
        (provider_dir / "__init__.py").write_text("")
        (provider_dir / "sub" / "__init__.py").write_text("")
        (provider_dir / "sub" / "work.py").write_text(CALLER_SOURCE)
        _import_from(package, provider_dir / "__init__.py", package=True)
    (tmp_path / "core_work.py").write_text(CALLER_SOURCE)
    (tmp_path / "requirement.py").write_text(REQUIREMENT_SOURCE)
    try:
        yield SimpleNamespace(
            provider=importlib.import_module(f"{PROVIDER_PACKAGE}.sub.work"),
            other_provider=importlib.import_module(f"{OTHER_PROVIDER_PACKAGE}.sub.work"),
            core=_import_from(CORE_MODULE, tmp_path / "core_work.py"),
            requirement=_import_from(REQUIREMENT_MODULE, tmp_path / "requirement.py"),
        )
    finally:
        for name in list(sys.modules):
            if name in (CORE_MODULE, REQUIREMENT_MODULE) or name.startswith(
                (PROVIDER_PACKAGE, OTHER_PROVIDER_PACKAGE)
            ):
                del sys.modules[name]


@pytest.fixture
async def fake_mass() -> MagicMock:
    """Return a server on the event loop of the test, which knows the fake providers."""
    mass = MagicMock()
    mass.loop = asyncio.get_running_loop()
    mass.loop_thread_id = threading.get_ident()
    mass.get_provider_manifest.side_effect = {
        "fake_stall": SimpleNamespace(name="Fake Stall"),
        "fake_stall_other": SimpleNamespace(name="Other Stall"),
    }.__getitem__
    return mass


@pytest.fixture
async def watchdog(fake_mass: MagicMock) -> AsyncIterator[LoopWatchdog]:
    """
    Run a watchdog on the event loop of the test.

    :param fake_mass: The server the watchdog runs for.
    """
    loop_watchdog = LoopWatchdog(fake_mass, interval=INTERVAL, threshold=THRESHOLD)
    loop_watchdog.start()
    try:
        yield loop_watchdog
    finally:
        loop_watchdog.stop()


@pytest.mark.parametrize(
    ("work", "location"),
    [
        # the work of a requirement it calls is named as well
        ("requirement", f"sub/work.py:2 in hold_loop, {INSIDE_REQUIREMENT}"),
        # time.sleep runs no Python code, so its own code is the innermost frame
        ("sleep", "sub/work.py:2 in hold_loop"),
    ],
)
async def test_names_the_provider_that_holds_the_loop(
    watchdog: LoopWatchdog,
    fake_modules: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    work: str,
    location: str,
) -> None:
    """A provider is named for the work of the code it calls, at its own file and line."""
    crunch = fake_modules.requirement.crunch if work == "requirement" else time.sleep
    await _hold(watchdog, lambda: fake_modules.provider.hold_loop(crunch, HOLD_SECONDS))

    (record,) = _stall_records(caplog, location)
    assert record.levelno == logging.WARNING
    assert re.fullmatch(
        rf"Fake Stall held the event loop for at least \d+ ms at {re.escape(location)}, which can make "
        r"playback stutter\. Please report this to its maintainer\.",
        record.getMessage(),
    )


@pytest.mark.parametrize(
    ("caller", "module", "location"),
    [
        # the server's own code is named for the work of a requirement it calls
        ("core", CORE_MODULE, "core_work.py:2 in hold_loop"),
        # without code of the server on the stack, the code that does the work is named
        ("requirement", REQUIREMENT_MODULE, "requirement.py:5 in crunch"),
    ],
)
async def test_names_the_module_outside_providers(
    watchdog: LoopWatchdog,
    fake_modules: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    caller: str,
    module: str,
    location: str,
) -> None:
    """Code outside the providers is named by its module, without a call to report it."""
    if caller == "core":
        await _hold(
            watchdog,
            lambda: fake_modules.core.hold_loop(fake_modules.requirement.crunch, HOLD_SECONDS),
        )
    else:
        await _hold(watchdog, lambda: fake_modules.requirement.crunch(HOLD_SECONDS))

    (record,) = _stall_records(caplog, location)
    assert record.levelno == logging.WARNING
    assert re.fullmatch(
        rf"{re.escape(module)} held the event loop for at least \d+ ms at {re.escape(location)}, which "
        r"can make playback stutter\.",
        record.getMessage(),
    )


async def test_warns_once_per_location(
    watchdog: LoopWatchdog,
    fake_modules: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A repeat at the same location is logged at debug level, another location warns again."""
    caplog.set_level(logging.DEBUG, logger=LOGGER.name)
    provider, crunch = fake_modules.provider, fake_modules.requirement.crunch
    await _hold(watchdog, lambda: provider.hold_loop(crunch, HOLD_SECONDS))
    await _hold(watchdog, lambda: provider.hold_loop(crunch, HOLD_SECONDS))
    await _hold(watchdog, lambda: provider.hold_loop_elsewhere(crunch, HOLD_SECONDS))

    assert [
        record.levelno
        for record in _stall_records(caplog, f"sub/work.py:2 in hold_loop, {INSIDE_REQUIREMENT}")
    ] == [
        logging.WARNING,
        logging.DEBUG,
    ]
    assert [
        record.levelno
        for record in _stall_records(
            caplog, f"sub/work.py:6 in hold_loop_elsewhere, {INSIDE_REQUIREMENT}"
        )
    ] == [logging.WARNING]


async def test_diagnostics_count_the_stalls(
    watchdog: LoopWatchdog,
    fake_modules: SimpleNamespace,
    fake_mass: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The diagnostics count the stalls per provider or module, with the longest and the locations."""
    caplog.set_level(logging.DEBUG, logger=LOGGER.name)
    provider, crunch = fake_modules.provider, fake_modules.requirement.crunch
    await _hold(watchdog, lambda: provider.hold_loop(crunch, HOLD_SECONDS))
    await _hold(watchdog, lambda: provider.hold_loop(crunch, HOLD_SECONDS))
    await _hold(watchdog, lambda: provider.hold_loop_elsewhere(crunch, HOLD_SECONDS))
    await _hold(watchdog, lambda: fake_modules.core.hold_loop(crunch, HOLD_SECONDS))

    name, get_diagnostics = fake_mass.diagnostics.register_section.call_args.args
    assert name == "core.loop_watchdog"
    diagnostics = get_diagnostics()
    assert diagnostics["threshold_ms"] == round(THRESHOLD * 1000)
    provider_stalls = [
        int(match["ms"])
        for record in caplog.records
        if record.name == LOGGER.name
        and (match := MESSAGE.match(record.getMessage()))
        and match["who"] == "Fake Stall"
    ]
    assert diagnostics["stalls"][PROVIDER_PACKAGE] == {
        "count": 3,
        "longest_ms": max(provider_stalls),
        "locations": {
            f"sub/work.py:2 in hold_loop, {INSIDE_REQUIREMENT}": 2,
            f"sub/work.py:6 in hold_loop_elsewhere, {INSIDE_REQUIREMENT}": 1,
        },
    }
    assert diagnostics["stalls"][CORE_MODULE]["count"] == 1
    assert diagnostics["stalls"][CORE_MODULE]["locations"] == {"core_work.py:2 in hold_loop": 1}
    # the module with the most stalls comes first
    assert next(iter(diagnostics["stalls"])) == PROVIDER_PACKAGE


async def test_reports_a_hold_past_the_threshold_that_starts_right_after_a_sample(
    fake_mass: MagicMock,
    fake_modules: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the default interval and threshold, a hold just past the threshold is reported."""
    loop = asyncio.get_running_loop()
    find_callback = loop_watchdog_module._find_callback
    hold_started = threading.Event()

    def _find_callback_then_hold(frame: FrameType | None, seen_at: float) -> Any:
        callback = find_callback(frame, seen_at)
        if callback is None and not hold_started.is_set():
            # the loop is free at this sample: hold it right after, the worst start for a hold
            hold_started.set()
            loop.call_soon_threadsafe(
                fake_modules.provider.hold_loop, fake_modules.requirement.crunch, 0.55
            )
        return callback

    monkeypatch.setattr(loop_watchdog_module, "_find_callback", _find_callback_then_hold)
    loop_watchdog = LoopWatchdog(fake_mass)
    loop_watchdog.start()
    try:
        await _wait_for_stalls(loop_watchdog, 1)
    finally:
        loop_watchdog.stop()

    assert _stall_records(caplog, f"sub/work.py:2 in hold_loop, {INSIDE_REQUIREMENT}")


async def test_blames_each_provider_for_its_own_part_of_a_callback(
    watchdog: LoopWatchdog,
    fake_modules: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A callback that runs code of one provider and then of another blames each for its part."""
    caplog.set_level(logging.DEBUG, logger=LOGGER.name)
    crunch, other_provider = fake_modules.requirement.crunch, fake_modules.other_provider
    await _hold(
        watchdog,
        lambda: fake_modules.provider.hold_then_hand_over(
            crunch, HOLD_SECONDS, other_provider.hold_loop, HOLD_SECONDS
        ),
        stalls=2,
    )

    (own_part,) = _stall_records(
        caplog, f"sub/work.py:10 in hold_then_hand_over, {INSIDE_REQUIREMENT}"
    )
    (handed_over,) = _stall_records(caplog, f"sub/work.py:2 in hold_loop, {INSIDE_REQUIREMENT}")
    own_match = MESSAGE.match(own_part.getMessage())
    handed_over_match = MESSAGE.match(handed_over.getMessage())
    assert own_match is not None
    assert handed_over_match is not None
    assert own_match["who"] == "Fake Stall"
    assert handed_over_match["who"] == "Other Stall"
    # each is blamed for its own part, not for both
    assert int(own_match["ms"]) < 1.5 * HOLD_SECONDS * 1000
    assert int(handed_over_match["ms"]) < 1.5 * HOLD_SECONDS * 1000


@pytest.mark.usefixtures("watchdog")
async def test_blames_nobody_for_many_short_callbacks(
    fake_modules: SimpleNamespace,
    fake_mass: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A delay that many short callbacks of different providers add up to is put on none of them."""
    loop = asyncio.get_running_loop()
    providers = (fake_modules.provider, fake_modules.other_provider)
    for index in range(20):
        loop.call_soon(
            providers[index % 2].hold_loop, fake_modules.requirement.crunch, SHORT_HOLD_SECONDS
        )
    # the callbacks run back to back before this task resumes, so the heartbeat waits for all
    await asyncio.sleep(0)
    await asyncio.sleep(INTERVAL * 5)

    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == LOGGER.name and record.levelno > logging.DEBUG
    ] == []
    _, get_diagnostics = fake_mass.diagnostics.register_section.call_args.args
    assert get_diagnostics()["stalls"] == {}


async def test_stop_ends_the_thread(watchdog: LoopWatchdog, fake_mass: MagicMock) -> None:
    """Stopping ends the watchdog thread, which never keeps the process alive meanwhile."""
    thread = watchdog._thread
    assert thread is not None
    assert thread.is_alive()
    assert thread.daemon

    watchdog.stop()

    assert not thread.is_alive()
    fake_mass.diagnostics.register_section.return_value.assert_called_once_with()
    # a second stop does nothing
    watchdog.stop()


async def _hold(watchdog: LoopWatchdog, hold_loop: Callable[[], Any], stalls: int = 1) -> None:
    """
    Hold the event loop with a call, and wait until the watchdog recorded that.

    :param watchdog: The watchdog that watches the event loop.
    :param hold_loop: The call that holds the event loop.
    :param stalls: The number of stalls the call makes.
    """
    recorded = _count_stalls(watchdog)
    hold_loop()
    await _wait_for_stalls(watchdog, recorded + stalls)


async def _wait_for_stalls(watchdog: LoopWatchdog, count: int) -> None:
    """
    Wait until the watchdog recorded a number of stalls in all.

    :param watchdog: The watchdog that watches the event loop.
    :param count: The number of stalls.
    """
    # the thread records a hold once it sees the callback end
    async with asyncio.timeout(5):
        while _count_stalls(watchdog) < count:
            await asyncio.sleep(INTERVAL)


def _count_stalls(watchdog: LoopWatchdog) -> int:
    """
    Return how many stalls the watchdog recorded.

    :param watchdog: The watchdog.
    """
    return sum(stalls.count for stalls in watchdog._stalls.values())


def _stall_records(caplog: pytest.LogCaptureFixture, location: str) -> list[logging.LogRecord]:
    """
    Return the stalls the watchdog logged at a location.

    :param caplog: The captured log records.
    :param location: The file, line and function of the stalls.
    """
    return [
        record
        for record in caplog.records
        if record.name == LOGGER.name
        and (match := MESSAGE.match(record.getMessage()))
        and match["location"] == location
    ]


def _import_from(name: str, path: Path, *, package: bool = False) -> ModuleType:
    """
    Import a source file under a module name of choice.

    :param name: The module name.
    :param path: The source file, the __init__.py of a package.
    :param package: Whether the module is a package, whose submodules are in its folder.
    """
    spec = spec_from_file_location(
        name, path, submodule_search_locations=[str(path.parent)] if package else None
    )
    assert spec is not None
    assert spec.loader is not None
    module = module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
