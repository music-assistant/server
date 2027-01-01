"""Tests for the pace of the background audio analysis scan at each analysis speed."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

import music_assistant.controllers.streams.audio_analysis as audio_analysis_mod
from music_assistant.constants import CONF_ANALYSIS_SPEED, AnalysisSpeed
from music_assistant.controllers.streams.audio_analysis import (
    BACKGROUND_PACE_INTERVAL_SECONDS_FLOOR,
    AudioAnalysisController,
)
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider

# the rest the fake budget asks for: shorter than the slow pace, so the two can be told apart
BUDGET_REST = 0.1
SLOW_REST = BACKGROUND_PACE_INTERVAL_SECONDS_FLOOR


class _Scan:
    """A scan of one track, with a clock that only moves while the scan rests or analyzes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """
        Initialize the scan.

        :param monkeypatch: Pytest monkeypatch fixture.
        """
        self.now = 500.0
        self.speed: str | None = None
        self.playing = False
        # seconds the analysis of each second of audio takes
        self.work = 0.0
        self.rests: list[float] = []
        self.budgets: list[MagicMock] = []
        self.budget_rest = BUDGET_REST
        monkeypatch.setattr(audio_analysis_mod, "time", SimpleNamespace(monotonic=lambda: self.now))
        monkeypatch.setattr(audio_analysis_mod, "ProcessorBudget", self._make_budget)
        monkeypatch.setattr(asyncio, "sleep", self._sleep)
        streams = MagicMock()
        streams.output_stream_active = lambda: self.playing
        streams.mass.streams.audio.get_media_stream = self._media_stream
        streams.mass.config.get_raw_core_config_value = self._get_config_value
        self.controller = AudioAnalysisController(streams)
        monkeypatch.setattr(self.controller, "_cpu_count", lambda: 4)
        self.provider = MagicMock(spec=AudioAnalysisProvider)
        self.provider.instance_id = "analysis"
        self.provider.available = True
        self.provider.unloading = False
        self.provider.media_types = frozenset({MediaType.TRACK})
        self.provider.start_analysis = AsyncMock(return_value=True)
        self.provider.feed_pcm_chunk = AsyncMock(side_effect=self._analyze)
        streams.mass.get_provider = MagicMock(return_value=self.provider)
        self._chunks: list[Callable[[], None] | None] = []

    async def run(self, chunks: list[Callable[[], None] | None]) -> list[float]:
        """
        Scan a track and return the rest before each of its seconds but the first.

        :param chunks: One entry per second of audio, called just before that second is read.
        """
        self.rests = []
        self._chunks = chunks
        await self.controller._run_background_streaming_for_track(
            StreamDetails(
                provider="filesystem_local",
                item_id="track",
                audio_format=AudioFormat(content_type=ContentType.FLAC),
                media_type=MediaType.TRACK,
                stream_type=StreamType.LOCAL_FILE,
                path="/music/track.flac",
            ),
            [cast("AudioAnalysisProvider", self.provider)],
        )
        assert self.provider.feed_pcm_chunk.await_count == len(chunks)
        return self.rests

    def start_playback(self) -> None:
        """Let a player start to stream."""
        self.playing = True

    def stop_playback(self) -> None:
        """Let the player stop."""
        self.playing = False

    def _get_config_value(self, core_module: str, key: str, default: Any) -> Any:
        assert (core_module, key) == ("streams", CONF_ANALYSIS_SPEED)
        return default if self.speed is None else self.speed

    def _make_budget(self, cores: float) -> MagicMock:
        budget = MagicMock(cores=cores)
        budget.get_rest_seconds = AsyncMock(side_effect=lambda: self.budget_rest)
        self.budgets.append(budget)
        return budget

    async def _media_stream(self, *_args: object, **_kwargs: object) -> AsyncGenerator[bytes]:
        for before_read in self._chunks:
            if before_read is not None:
                before_read()
            yield b"\x00" * 64

    async def _analyze(self, *_args: object) -> None:
        self.now += self.work

    async def _sleep(self, seconds: float) -> None:
        self.rests.append(seconds)
        self.now += seconds


@pytest.fixture
def scan(monkeypatch: pytest.MonkeyPatch) -> _Scan:
    """Return a scan of one track on a fake clock."""
    return _Scan(monkeypatch)


async def test_slow_keeps_the_slow_pace_throughout(scan: _Scan) -> None:
    """At Slow every second of audio waits out the slow pace, playing or not."""
    scan.speed = AnalysisSpeed.SLOW
    scan.work = 0.4

    rests = await scan.run([None, None, scan.start_playback, None, scan.stop_playback, None])

    assert rests == pytest.approx([SLOW_REST] * 5)
    assert scan.budgets == []


async def test_balanced_is_the_default_and_rests_for_half_the_cores(scan: _Scan) -> None:
    """Without a stored speed the scan rests as its budget of half the cores asks."""
    rests = await scan.run([None] * 4)

    assert rests == pytest.approx([BUDGET_REST] * 3)
    assert [budget.cores for budget in scan.budgets] == [2]


async def test_balanced_does_not_rest_within_the_budget(scan: _Scan) -> None:
    """At Balanced a scan that stays within its budget does not rest."""
    scan.speed = AnalysisSpeed.BALANCED
    scan.budget_rest = 0

    assert await scan.run([None] * 4) == []


@pytest.mark.parametrize(
    ("speed", "playing"), [(AnalysisSpeed.BALANCED, False), (AnalysisSpeed.FAST, True)]
)
async def test_a_budget_never_rests_longer_than_the_slow_pace(
    scan: _Scan, speed: AnalysisSpeed, playing: bool
) -> None:
    """
    A budget that other work of the server used up leaves the scan at the slow pace.

    :param scan: The scan of one track.
    :param speed: The analysis speed.
    :param playing: Whether a player streams.
    """
    scan.speed = speed
    scan.playing = playing
    scan.budget_rest = 60

    assert await scan.run([None] * 4) == pytest.approx([SLOW_REST] * 3)


async def test_fast_does_not_rest(scan: _Scan) -> None:
    """At Fast the scan does not rest while nothing plays."""
    scan.speed = AnalysisSpeed.FAST

    assert await scan.run([None] * 4) == []
    assert scan.budgets == []


async def test_playback_brings_balanced_to_the_slow_pace(scan: _Scan) -> None:
    """At Balanced a player that starts in the middle of a track slows the scan until it stops."""
    scan.speed = AnalysisSpeed.BALANCED

    rests = await scan.run([None, None, scan.start_playback, None, scan.stop_playback, None])

    assert rests == pytest.approx([BUDGET_REST, SLOW_REST, SLOW_REST, BUDGET_REST, BUDGET_REST])
    # the time the player held the scan back is not in the budget the scan goes on with
    assert [budget.cores for budget in scan.budgets] == [2, 2]
    assert scan.budgets[0].get_rest_seconds.await_count == 1
    assert scan.budgets[1].get_rest_seconds.await_count == 2


async def test_playback_brings_fast_to_a_quarter_of_the_cores(scan: _Scan) -> None:
    """At Fast a player that starts in the middle of a track gives the scan a small budget."""
    scan.speed = AnalysisSpeed.FAST

    rests = await scan.run([None, None, scan.start_playback, None, scan.stop_playback, None])

    assert rests == pytest.approx([BUDGET_REST, BUDGET_REST])
    assert [budget.cores for budget in scan.budgets] == [1]


async def test_fast_does_not_rest_within_its_budget_during_playback(scan: _Scan) -> None:
    """At Fast a scan that stays within its budget does not rest while a player streams."""
    scan.speed = AnalysisSpeed.FAST
    scan.playing = True
    scan.budget_rest = 0

    assert await scan.run([None] * 4) == []


async def test_changed_speed_applies_to_the_running_scan(scan: _Scan) -> None:
    """A speed picked during a scan applies from the next second of audio on."""
    scan.speed = AnalysisSpeed.FAST

    def _pick_slow() -> None:
        scan.speed = AnalysisSpeed.SLOW

    assert await scan.run([None, None, _pick_slow, None]) == pytest.approx([SLOW_REST] * 2)
