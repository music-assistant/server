"""Tests for the Profiler plugin provider."""

from __future__ import annotations

import gc
import logging
import time
import tracemalloc
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

import psutil
import pytest
import yappi
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import ProviderSharing
from music_assistant_models.media_items import Artist, ProviderMapping

from music_assistant.providers.profiler import provider as provider_module
from music_assistant.providers.profiler.helpers import (
    GC_LONG_PAUSE_MS,
    RECORDER_FIELDS,
    GarbageCollectionTimer,
    LogErrorCounter,
    collect_object_census,
    finalize_recorder_entry,
    render_markdown,
    sanitize_code_path,
)
from music_assistant.providers.profiler.provider import (
    CONF_CPU_PROFILE_ENABLED,
    CONF_TRACEMALLOC_ENABLED,
    ProfilerProvider,
)
from tests.common import set_music_source_access

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


@pytest.fixture
async def profiler(mass: MusicAssistant) -> ProfilerProvider:
    """Load the profiler provider into a running Music Assistant instance."""
    await mass.config._create_provider_instance("profiler", {})
    provider = mass.get_provider("profiler", provider_type=ProfilerProvider)
    assert provider is not None
    await provider.initialized.wait()
    return provider


async def test_library_counts_ignore_requesting_user_music_sources(
    profiler: ProfilerProvider,
    mass: MusicAssistant,
) -> None:
    """Test that the report's library counts are true totals, not the admin's filtered view."""
    await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name="Census Artist",
            provider_mappings={
                ProviderMapping(
                    item_id="census_artist",
                    provider_domain="prov_a",
                    provider_instance="prov_a_inst",
                    in_library=True,
                )
            },
        )
    )
    # the seeded artist lives on another member's private source, which the requesting
    # admin may not see; the admin's own source keeps its visible set non-empty
    set_music_source_access(
        mass,
        {
            "prov_a_inst": ProviderAccess(owner="user-b", sharing=ProviderSharing.PRIVATE),
            "prov_b_inst": ProviderAccess(owner="admin", sharing=ProviderSharing.PRIVATE),
        },
    )
    with mock.patch(
        "music_assistant.controllers.music.media.base.get_current_user",
        return_value=User(user_id="admin", username="admin", role=UserRole.ADMIN),
    ):
        counts = await profiler._get_library_counts()
        # a user-scoped count really does report 0 for the seeded artist
        assert await mass.music.artists.library_count() == 0
    assert counts == {
        "artist": 1,
        "album": 0,
        "track": 0,
        "playlist": 0,
        "radio": 0,
        "audiobook": 0,
        "podcast": 0,
    }


async def test_report_shape(profiler: ProfilerProvider) -> None:
    """Test that the report contains all sections with sane, bounded content."""
    report = await profiler.get_report()
    assert isinstance(report, dict)
    for section in (
        "server",
        "config_summary",
        "memory",
        "event_loop",
        "asyncio_tasks",
        "events",
        "log_errors",
        "garbage_collection",
        "flight_recorder",
    ):
        assert section in report, f"missing section: {section}"
    assert report["report_format_version"] == 3
    assert report["server"]["uptime_s"] >= 0
    assert report["memory"]["rss_mb"] > 0
    assert isinstance(report["memory"]["gc_frozen_objects"], int)
    generations = report["garbage_collection"]["per_generation"]
    assert [entry["generation"] for entry in generations] == list(range(len(gc.get_count())))
    # the split and cgroup figures are always present, None where the platform lacks them
    for key in ("rss_anon_mb", "rss_file_mb", "rss_shmem_mb", "cgroup_reported_mb"):
        assert key in report["memory"]
    assert report["memory"]["asyncio_tasks"] > 0
    assert "library_counts" in report["config_summary"]
    assert report["asyncio_tasks"]["total"] > 0
    assert len(report["asyncio_tasks"]["top_by_location"]) <= 50
    assert len(report["events"]["per_type_top"]) <= 30
    assert report["flight_recorder"]["window_minutes"] == 30
    # no CPU profile window has completed yet
    assert report["cpu_profile"] is None
    # report files are persisted in the profiler storage dir
    out_files = {path.name for path in Path(profiler._out_dir).iterdir()}
    assert {"report.json", "report.md"} <= out_files


async def test_diagnostics_dump_carries_report(profiler: ProfilerProvider) -> None:
    """Test that the diagnostics dump embeds the full report while the provider is loaded."""
    dump = await profiler.mass.diagnostics.get_report()
    section = dump["sections"]["provider.profiler.profiler"]
    assert section["report_format_version"] == 3
    assert "object_census_top" in section["memory"]
    assert section["asyncio_tasks"]["total"] > 0
    recorder = section["flight_recorder"]
    assert recorder["window_minutes"] == 1440
    assert recorder["sample_interval_s"] == 300
    await profiler.mass.unload_provider(profiler.instance_id)
    dump = await profiler.mass.diagnostics.get_report()
    assert "provider.profiler.profiler" not in dump["sections"]


async def test_report_markdown(profiler: ProfilerProvider) -> None:
    """Test that the markdown rendering of the report is returned as text."""
    report_md = await profiler.get_report(markdown=True)
    assert isinstance(report_md, str)
    assert report_md.startswith("# Music Assistant profiler report")
    assert "## memory" in report_md


async def test_object_census(profiler: ProfilerProvider) -> None:
    """Test that the object census is only included on request and bounded."""
    report = await profiler.get_report()
    assert isinstance(report, dict)
    assert "object_census_top" not in report["memory"]
    report = await profiler.get_report(include_object_census=True)
    assert isinstance(report, dict)
    census = report["memory"]["object_census_top"]
    assert 0 < len(census) <= 30
    assert set(census[0]) == {"type", "count"}


async def test_cpu_profile_window(
    profiler: ProfilerProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that a CPU profile window captures results and stops yappi."""
    monkeypatch.setattr(provider_module, "CPU_PROFILE_MIN_DURATION", 1)
    with mock.patch.object(profiler, "get_config_value", return_value=1):
        await profiler._run_cpu_profile_window()
    assert not yappi.is_running()
    result = profiler._last_cpu_profile
    assert result is not None
    assert result["clock_type"] == "cpu"
    assert result["top_functions"]
    assert len(result["top_functions"]) <= 40
    assert {"name", "location", "ncall", "tsub_s", "ttot_s", "tavg_ms"} == set(
        result["top_functions"][0]
    )
    # the pstats file was written for offline analysis
    out_files = {path.name for path in Path(profiler._out_dir).iterdir()}
    assert result["pstats_file"] in out_files
    report = await profiler.get_report()
    assert isinstance(report, dict)
    assert report["cpu_profile"] == result


async def test_measurement_tasks_running(profiler: ProfilerProvider) -> None:
    """Test that the continuous measurement tasks are tracked in mass."""
    mass = profiler.mass
    assert "profiler_lag_monitor" in mass._tracked_tasks
    assert "profiler_flight_recorder" in mass._tracked_tasks
    # periodic CPU windows are opt-in
    assert "profiler_cpu_scheduler" not in mass._tracked_tasks
    assert "profiler/report" in mass.command_handlers


async def test_garbage_collections_are_timed(profiler: ProfilerProvider) -> None:
    """A collection while the provider is loaded shows up in its generation."""
    gc.collect()
    full = profiler._gc_timer.summarize()["per_generation"][-1]
    assert full["collections"] >= 1
    assert full["max_ms"] > 0


async def test_periodic_cpu_profile_opt_in(mass: MusicAssistant) -> None:
    """Test that the periodic CPU profile scheduler runs once the option is enabled."""
    await mass.config._create_provider_instance("profiler", {CONF_CPU_PROFILE_ENABLED: True})
    provider = mass.get_provider("profiler", provider_type=ProfilerProvider)
    assert provider is not None
    await provider.initialized.wait()
    assert "profiler_cpu_scheduler" in mass._tracked_tasks
    await mass.unload_provider(provider.instance_id)
    assert "profiler_cpu_scheduler" not in mass._tracked_tasks


async def test_unload_cleans_up(profiler: ProfilerProvider) -> None:
    """Test that unload cancels all tasks and removes all hooks."""
    mass = profiler.mass
    log_counter = profiler._log_counter
    gc_timer = profiler._gc_timer
    await mass.unload_provider(profiler.instance_id)
    assert not any(task_id.startswith("profiler_") for task_id in mass._tracked_tasks)
    assert "profiler/report" not in mass.command_handlers
    assert log_counter not in logging.getLogger().handlers
    assert gc_timer.on_collection not in gc.callbacks
    assert not yappi.is_running()


async def test_tracemalloc_lifecycle(mass: MusicAssistant) -> None:
    """Test that tracemalloc is started/stopped with the provider when enabled."""
    was_tracing = tracemalloc.is_tracing()
    await mass.config._create_provider_instance("profiler", {CONF_TRACEMALLOC_ENABLED: True})
    provider = mass.get_provider("profiler", provider_type=ProfilerProvider)
    assert provider is not None
    await provider.initialized.wait()
    assert tracemalloc.is_tracing()
    report = await provider.get_report()
    assert isinstance(report, dict)
    tm_stats = report["memory"]["tracemalloc"]
    assert tm_stats["top_allocation_sites"]
    assert len(tm_stats["top_allocation_sites"]) <= 30
    await mass.unload_provider(provider.instance_id)
    assert tracemalloc.is_tracing() == was_tracing


def test_sanitize_code_path() -> None:
    """Test that code paths are stripped of user-specific parts."""
    assert (
        sanitize_code_path("/home/user/.venv/lib/python3.14/site-packages/aiohttp/web.py")
        == "aiohttp/web.py"
    )
    assert (
        sanitize_code_path("/Users/someone/repo/music_assistant/mass.py")
        == "music_assistant/mass.py"
    )
    assert sanitize_code_path("/usr/local/lib/python3.14/asyncio/tasks.py").startswith("python3.14")
    assert sanitize_code_path("<frozen importlib._bootstrap>") == "<frozen importlib._bootstrap>"


def test_log_error_counter() -> None:
    """Test that the log counter aggregates without storing message content."""
    counter = LogErrorCounter()
    logger = logging.getLogger("test.profiler.dummy")
    record = logger.makeRecord(
        "test.profiler.dummy",
        logging.ERROR,
        "/app/music_assistant/mass.py",
        1,
        "secret %s",
        ("arg",),
        None,
    )
    counter.emit(record)
    counter.emit(record)
    # records are keyed by code location: logger names may embed user-set names or device ids
    record_with_id = logger.makeRecord(
        "music_assistant.Kitchen Sonos",
        logging.WARNING,
        "/app/music_assistant/providers/sonos/player.py",
        42,
        "msg",
        (),
        None,
    )
    counter.emit(record_with_id)
    summary = counter.summarize()
    assert summary["total_since_load"] == 3
    assert summary["top"][0]["source"] == "music_assistant/mass.py:1"
    assert summary["top"][0]["count"] == 2
    assert summary["top"][1]["source"] == "music_assistant/providers/sonos/player.py:42"
    assert "secret" not in str(summary)
    assert "Kitchen" not in str(summary)


def test_garbage_collection_timer() -> None:
    """Pauses add up per generation, and only a long one is listed with its time."""
    timer = GarbageCollectionTimer()
    timer.on_collection("start", {"generation": 0})
    timer.on_collection("stop", {"generation": 0, "collected": 0, "uncollectable": 0})
    timer.on_collection("start", {"generation": 2})
    time.sleep(GC_LONG_PAUSE_MS / 1000)
    timer.on_collection("stop", {"generation": 2, "collected": 7, "uncollectable": 0})
    summary = timer.summarize()
    young, _, full = summary["per_generation"]
    assert young["collections"] == 1
    assert young["max_ms"] < GC_LONG_PAUSE_MS
    assert full["collections"] == 1
    assert full["max_ms"] >= GC_LONG_PAUSE_MS
    assert [(pause["generation"], pause["collected"]) for pause in summary["long_pauses"]] == [
        (2, 7)
    ]
    assert timer.take_window_max_ms() == full["max_ms"]
    assert timer.take_window_max_ms() == 0.0


def test_render_markdown() -> None:
    """Test the markdown renderer with nested sections and tables."""
    report = {
        "report_format_version": 2,
        "server": {"version": "x", "nested": {"a": 1}},
        "memory": {"rss_mb": 1.0, "sites": [{"location": "a.py:1", "size_kb": 2}]},
    }
    text = render_markdown(report)
    assert "# Music Assistant profiler report" in text
    assert "## server" in text
    assert "| location | size_kb |" in text


def test_object_census_bounds() -> None:
    """Test the census helper directly for bounds."""
    census = collect_object_census(top_n=5)
    assert len(census) == 5
    assert all(entry["count"] > 0 for entry in census)


def test_recorder_csv_restarts_on_column_change(tmp_path: Path) -> None:
    """Test that a stats.csv written with older columns is replaced instead of appended to."""
    csv_path = tmp_path / "stats.csv"
    csv_path.write_text("ts_unix,rss_mb,cpu_pct\n1,100.0,1.0\n2,101.0,1.0\n")
    finalize_recorder_entry(psutil.Process(), {"ts_unix": 3}, str(csv_path))
    lines = csv_path.read_text().splitlines()
    assert lines[0] == ",".join(RECORDER_FIELDS)
    assert len(lines) == 2
    assert len(lines[1].split(",")) == len(RECORDER_FIELDS)
    assert lines[1].startswith("3,")
