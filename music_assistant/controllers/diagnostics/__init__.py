"""
Diagnostics controller: on-demand, privacy-safe troubleshooting reports and logs.

Builds a single report combining the always-on exception/log capture (see
helpers/diagnostics.py) with system info, an install census and pluggable
sections contributed by core controllers, providers and external registrants.
The report is returned on request via the `diagnostics/get` API command. All
report building happens on request only; every string that ends up in the
report is sanitized so it can safely be attached to a public GitHub issue, and so is
the log file that the `diagnostics/get_log` API command returns.
"""

from __future__ import annotations

import asyncio
import inspect
import platform
import re
import resource
import shutil
import sys
import threading
import time
from collections import Counter
from typing import TYPE_CHECKING, Any

from music_assistant_models.auth import Scope

from music_assistant.controllers.diagnostics.personal_data import get_personal_data
from music_assistant.helpers.api import api_command
from music_assistant.helpers.app_vars import has_bundled_app_vars
from music_assistant.helpers.datetime import from_utc_timestamp, utc
from music_assistant.helpers.diagnostics import (
    REDACTION_NOTICE,
    install_diagnostics_log_handler,
    sanitize_data,
    sanitize_log,
    sanitize_text,
)
from music_assistant.helpers.json import json_dumps, json_loads
from music_assistant.helpers.memory import collect_cgroup_memory, parse_proc_status_rss
from music_assistant.helpers.process import collect_child_process_counts
from music_assistant.models.core_controller import CoreController
from music_assistant.models.provider import Provider

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from music_assistant_models.config_entries import CoreConfig

    from music_assistant.helpers.diagnostics import (
        CapturedException,
        CapturedLogRecord,
        PersonalData,
    )
    from music_assistant.helpers.json import SerializableType
    from music_assistant.mass import MusicAssistant

SCHEMA_VERSION = 10
# maximum time one section contributor may take before it is dropped from the report
SECTION_TIMEOUT = 2.0

# the name of a player, or of the entity that controls one, in the log record of its arrival
# or removal, as a rotated log may only hold the last one
_RE_LOGGED_PLAYER_NAME = re.compile(
    r"\] (?:(?:Player \(type \w+\) added|PlayerControl registered): [^/\r\n]+/|"
    r"Player(?:Control)? removed: )"
    r"([^\r\n]+?)(?: \(\w+\.\w+\))?$",
    re.MULTILINE,
)

# core controller attributes on MusicAssistant that may implement get_diagnostics
CORE_CONTROLLER_ATTRS = (
    "cache",
    "discovery",
    "metadata",
    "music",
    "player_queues",
    "players",
    "provider_proxy",
    "storage",
    "streams",
    "tasks",
    "translations",
    "webserver",
)

type DiagnosticsSectionCallback = Callable[
    [], dict[str, SerializableType] | Awaitable[dict[str, SerializableType] | None] | None
]


class DiagnosticsController(CoreController):
    """Core controller that assembles privacy-safe diagnostics reports on demand."""

    domain: str = "diagnostics"

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize the diagnostics controller."""
        super().__init__(mass)
        self.manifest.name = "Diagnostics"
        self.manifest.description = (
            "Provides a downloadable, privacy-safe diagnostics report for troubleshooting."
        )
        self.manifest.icon = "stethoscope"
        # adopt the always-on capture handler (installed even earlier when booted
        # through __main__, otherwise installed right here)
        self._log_handler = install_diagnostics_log_handler()
        self._sections: dict[str, tuple[DiagnosticsSectionCallback, float | None]] = {}
        self._started_at = time.monotonic()

    async def setup(self, config: CoreConfig) -> None:
        """Async initialize of module."""

    async def close(self) -> None:
        """Handle logic on server stop."""
        self._sections.clear()

    def register_section(
        self,
        name: str,
        callback: DiagnosticsSectionCallback,
        timeout: float | None = None,
    ) -> Callable[[], None]:
        """
        Register a callback that contributes a named section to the diagnostics report.

        The callback is invoked whenever a report is requested and may be sync or
        async. Async callbacks run with a timeout; sync callbacks run on the event
        loop and must return quickly without blocking I/O. Returns a function to
        unregister the section again.

        :param name: Unique name for the section within the report.
        :param callback: Callable returning the section data as a (JSON-safe) dict.
        :param timeout: Seconds the callback may take before the section is dropped
            (defaults to the regular section timeout).
        """
        if name in self._sections:
            raise ValueError(f"A diagnostics section named '{name}' is already registered")
        self._sections[name] = (callback, timeout)

        def unregister() -> None:
            # only remove if this exact registration still owns the name
            registered = self._sections.get(name)
            if registered is not None and registered[0] is callback:
                self._sections.pop(name)

        return unregister

    @api_command("diagnostics/get", required_scope=Scope.SYSTEM_MANAGE)
    async def get_report(self, include_log_tail: bool = False) -> dict[str, Any]:
        """
        Return a full (sanitized) diagnostics report.

        :param include_log_tail: Include the recent warning/error log excerpt.
        """
        return await self._build_report(include_log_tail=include_log_tail)

    @api_command("diagnostics/get_log", required_scope=Scope.SYSTEM_MANAGE)
    async def get_log(self) -> str:
        """Return the (sanitized) content of the current log file."""
        log = await self.mass.get_application_log()
        # a player that is gone, such as that of a web browser, only has its name in the log
        player_names = set(_RE_LOGGED_PLAYER_NAME.findall(log))
        personal_data = await get_personal_data(self.mass, player_names)
        return await asyncio.to_thread(sanitize_log, log, personal_data)

    async def get_personal_data(self) -> PersonalData:
        """Return the personal data to sanitize a text with before it leaves this server."""
        return await get_personal_data(self.mass)

    async def get_recent_exceptions(
        self, logger_names: Iterable[str], limit: int
    ) -> list[dict[str, str | int]]:
        """
        Return the (sanitized) exceptions that the given loggers logged, most recent first.

        Each holds its type, how often it was logged, where it was raised and its message,
        without a traceback.

        :param logger_names: The names of the loggers, whose children count as well.
        :param limit: The most exceptions to return.
        """
        names = tuple(logger_names)
        _, exceptions = self._log_handler.snapshot()
        matching = [
            entry
            for entry in exceptions
            if any(
                entry.logger_name == name or entry.logger_name.startswith(f"{name}.")
                for name in names
            )
        ]
        matching.sort(key=lambda entry: entry.last_seen, reverse=True)
        personal_data = await self.get_personal_data()
        return [
            {
                "type": entry.exc_type,
                "count": entry.count,
                "origin": sanitize_text(entry.origin, personal_data),
                "message": sanitize_text(entry.message, personal_data),
            }
            for entry in matching[:limit]
        ]

    async def _build_report(self, include_log_tail: bool = False) -> dict[str, Any]:
        """Assemble the full report, in which a failing part does not fail the other parts."""
        # not isolated: without the personal data a report would not be fit to share
        personal_data = await self.get_personal_data()
        report: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "generated_at": utc().isoformat(timespec="seconds"),
            "redaction_notice": REDACTION_NOTICE,
        }
        for key, builder in (
            ("system", self._build_system_info),
            ("install", self._build_install_census),
            ("exceptions", self._build_exception_summary),
            ("sections", self._collect_sections),
        ):
            try:
                report[key] = await builder(personal_data)
            except Exception as err:  # noqa: BLE001 - a failing part must not fail the whole report
                report[key] = {
                    "error": sanitize_text(f"{type(err).__name__}: {err}", personal_data)
                }
        if include_log_tail:
            records, _ = self._log_handler.snapshot()
            report["log_tail"] = await asyncio.to_thread(_render_log_tail, records, personal_data)
        return report

    async def _build_system_info(self, personal_data: PersonalData) -> dict[str, Any]:
        """Collect a point-in-time snapshot of system/runtime info."""
        disk_info, memory_info, child_processes = await asyncio.to_thread(
            self._probe_system_blocking
        )
        return {
            "version": self.mass.version,
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "machine": platform.machine(),
            "hass_addon": self.mass.running_as_hass_addon,
            "unsupported_install": self.mass.unsupported_install,
            "bundled_app_vars": has_bundled_app_vars(),
            "build_info": self.mass.build_info,
            "safe_mode": self.mass.safe_mode,
            "uptime_seconds": round(time.monotonic() - self._started_at),
            "event_loop_lag_ms": await self._measure_loop_lag(),
            "memory": memory_info,
            "data_dir_disk": disk_info,
            "counts": {
                "threads": threading.active_count(),
                "asyncio_tasks": len(asyncio.all_tasks()),
                "tracked_tasks": len(self.mass._tracked_tasks),
                "tracked_timers": len(self.mass._tracked_timers),
                "event_subscribers": len(self.mass._subscribers),
                "websocket_clients": len(self.mass.webserver.clients),
                # process names come from /proc and are sanitized like every report string
                "child_processes": sanitize_data(child_processes, personal_data),
            },
        }

    async def _build_install_census(self, personal_data: PersonalData) -> dict[str, Any]:
        """Collect install structure (never configuration values or credentials)."""
        census: dict[str, Any] = {}
        for key, builder in (
            ("providers", lambda: self._census_providers(personal_data)),
            ("players", self._census_players),
            ("library", self._census_library),
            ("core_config_non_default", self._census_core_config),
        ):
            try:
                result = builder()
                census[key] = await result if inspect.isawaitable(result) else result
            except Exception as err:  # noqa: BLE001 - a failing part must not fail the whole report
                census[key] = {
                    "error": sanitize_text(f"{type(err).__name__}: {err}", personal_data)
                }
        return census

    async def _census_providers(self, personal_data: PersonalData) -> list[dict[str, Any]]:
        """Return the configured providers with their load/availability state."""
        providers: list[dict[str, Any]] = []
        for prov_conf in await self.mass.config.get_provider_configs():
            loaded = self.mass.get_provider(prov_conf.instance_id, return_unavailable=True)
            entry: dict[str, Any] = {
                "domain": prov_conf.domain,
                "instance_id": prov_conf.instance_id,
                "type": prov_conf.type.value,
                "enabled": prov_conf.enabled,
                "loaded": loaded is not None,
                "available": loaded.available if loaded else False,
            }
            if prov_conf.last_error is not None:
                entry["last_error"] = sanitize_text(prov_conf.last_error.message, personal_data)
            providers.append(entry)
        providers.sort(key=lambda entry: (entry["domain"], entry["instance_id"]))
        return providers

    def _census_players(self) -> dict[str, Any]:
        """Return player counts grouped by provider and type."""
        by_provider: Counter[str] = Counter()
        by_type: Counter[str] = Counter()
        total = available = 0
        for player in self.mass.players.iter_players(return_unavailable=True):
            total += 1
            available += int(player.available)
            by_provider[player.provider_id.split("--", maxsplit=1)[0]] += 1
            by_type[player.type.value] += 1
        return {
            "total": total,
            "available": available,
            "by_provider": dict(sorted(by_provider.items())),
            "by_type": dict(sorted(by_type.items())),
        }

    async def _census_library(self) -> dict[str, int]:
        """Return the library item counts per media type."""
        music = self.mass.music
        # raw table sizes: a support report needs true totals, not the filtered
        # subset visible to the (admin) user who requested it
        return {
            name: await music.database.get_count(controller.db_table)
            for name, controller in (
                ("albums", music.albums),
                ("artists", music.artists),
                ("audiobooks", music.audiobooks),
                ("genres", music.genres),
                ("playlists", music.playlists),
                ("podcasts", music.podcasts),
                ("radio", music.radio),
                ("tracks", music.tracks),
            )
        }

    async def _census_core_config(self) -> dict[str, list[str]]:
        """Return per core module which config keys differ from default (key names only)."""
        result: dict[str, list[str]] = {}
        for core_conf in await self.mass.config.get_core_configs(include_values=True):
            changed_keys = [
                key
                for key, entry in core_conf.values.items()
                if entry.value is not None and entry.value != entry.default_value
            ]
            if changed_keys:
                result[core_conf.domain] = sorted(changed_keys)
        return result

    async def _build_exception_summary(self, personal_data: PersonalData) -> list[dict[str, Any]]:
        """Return the aggregated (sanitized) exceptions, most recent first."""
        _, exceptions = self._log_handler.snapshot()
        exceptions.sort(key=lambda entry: entry.last_seen, reverse=True)
        # rendering traceback text may read source files (linecache), so run off-loop
        return await asyncio.to_thread(_render_exceptions, exceptions, personal_data)

    async def _collect_sections(self, personal_data: PersonalData) -> dict[str, Any]:
        """Collect all pluggable sections (isolated, each bounded by a timeout)."""
        producers: list[tuple[str, DiagnosticsSectionCallback, float]] = []
        for attr_name in CORE_CONTROLLER_ATTRS:
            controller = getattr(self.mass, attr_name, None)
            if controller is None:
                continue
            # skip controllers that don't implement the optional hook
            if type(controller).get_diagnostics is CoreController.get_diagnostics:
                continue
            producers.append((f"core.{attr_name}", controller.get_diagnostics, SECTION_TIMEOUT))
        for provider in sorted(self.mass.providers, key=lambda prov: prov.instance_id):
            if type(provider).get_diagnostics is Provider.get_diagnostics:
                continue
            # the domain makes a source readable whose id comes from another provider
            name = f"provider.{provider.domain}.{provider.instance_id}"
            producers.append((name, provider.get_diagnostics, SECTION_TIMEOUT))
        producers.extend(
            (name, callback, SECTION_TIMEOUT if timeout is None else timeout)
            for name, (callback, timeout) in self._sections.items()
        )
        results = await asyncio.gather(
            *(
                self._collect_section(name, producer, timeout, personal_data)
                for name, producer, timeout in producers
            )
        )
        return {name: data for name, data in results if data is not None}

    async def _collect_section(
        self,
        name: str,
        producer: DiagnosticsSectionCallback,
        timeout: float,
        personal_data: PersonalData,
    ) -> tuple[str, Any]:
        """Run one section contributor with timeout/failure isolation and sanitize it."""
        try:
            async with asyncio.timeout(timeout):
                raw_result = producer()
                result = await raw_result if inspect.isawaitable(raw_result) else raw_result
            if result is None:
                return name, None
            # roundtrip through JSON to normalize (and validate) the data,
            # then sanitize all string values in the result, off-loop as a section can be large
            data = json_loads(json_dumps(result))
            return name, await asyncio.to_thread(sanitize_data, data, personal_data)
        except Exception as err:  # noqa: BLE001 - contributor code, a failing section must not fail the report
            return name, {"error": sanitize_text(f"{type(err).__name__}: {err}", personal_data)}

    async def _measure_loop_lag(self) -> float:
        """Spot-sample the event loop lag in milliseconds."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        await asyncio.sleep(0.1)
        return max(0.0, round((loop.time() - start - 0.1) * 1000, 1))

    def _probe_system_blocking(
        self,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, int] | None]:
        """Collect disk, memory and child-process info (blocking, run in executor)."""
        usage = shutil.disk_usage(self.mass.storage_path)
        disk_info = {
            "free_mb": usage.free // (1024 * 1024),
            "total_mb": usage.total // (1024 * 1024),
        }
        return disk_info, _get_memory_info(), collect_child_process_counts()


def _render_exceptions(
    exceptions: list[CapturedException], personal_data: PersonalData
) -> list[dict[str, Any]]:
    """Return the sanitized details of captured exceptions (blocking, run in a thread)."""
    return [
        {
            "type": entry.exc_type,
            "fingerprint": entry.fingerprint,
            "count": entry.count,
            "first_seen": _format_timestamp(entry.first_seen),
            "last_seen": _format_timestamp(entry.last_seen),
            "logger": sanitize_text(entry.logger_name, personal_data),
            "level": entry.level,
            "origin": sanitize_text(entry.origin, personal_data),
            "message": sanitize_text(entry.message, personal_data),
            "traceback": sanitize_text(entry.render_traceback(), personal_data),
        }
        for entry in exceptions
    ]


def _render_log_tail(
    records: list[CapturedLogRecord], personal_data: PersonalData
) -> list[dict[str, str]]:
    """Return the sanitized recent warning/error log excerpt."""
    return [
        {
            "time": _format_timestamp(record.created),
            "level": record.level,
            "logger": sanitize_text(record.logger_name, personal_data),
            "message": sanitize_text(record.message, personal_data),
        }
        for record in records
    ]


def _format_timestamp(timestamp: float) -> str:
    """Format a unix timestamp as a compact UTC ISO string."""
    return from_utc_timestamp(timestamp).isoformat(timespec="seconds")


def _get_memory_info() -> dict[str, Any]:
    """
    Return the process memory usage.

    On Linux this is rss with its anonymous/file/shared split plus the cgroup's accounting,
    elsewhere only the peak rss is available.
    """
    try:
        with open("/proc/self/status", encoding="utf-8") as status_file:
            status = status_file.read()
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                return {
                    "rss_mb": round(int(line.split()[1]) / 1024, 1),
                    **parse_proc_status_rss(status),
                    **collect_cgroup_memory(),
                }
    except OSError, ValueError, IndexError:
        pass
    # ru_maxrss is in bytes on macOS, kilobytes on other platforms
    divisor = 1024 * 1024 if sys.platform == "darwin" else 1024
    return {"peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / divisor, 1)}
