"""Shared test helpers for the smart_fades test suite."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import numpy as np

from music_assistant.controllers.streams.smart_fades.models import (
    PlanMetrics,
    TransitionPlan,
    TransitionStyle,
    TransitionTier,
)
from music_assistant.controllers.streams.smart_fades.planner.candidates import (
    Candidate,
    CandidateSpec,
    EchoOutGenerator,
    FilterOutGenerator,
)
from music_assistant.controllers.streams.smart_fades.planner.context import (
    SEGUE_MAX_SECONDS,
    SegueFacts,
)
from music_assistant.models.audio_analysis import AudioAnalysisData

if TYPE_CHECKING:
    import pytest


def segue_facts(tail: float, head: float = 0.0, *, snapped: bool = False) -> SegueFacts:
    """Build quiet windows with no gap between measured and grid-aligned edges."""
    return SegueFacts(
        measured_tail=tail,
        measured_head=head,
        quiet_tail=tail,
        quiet_head=head,
        snapped_out=snapped,
        overlap=min(tail + head, SEGUE_MAX_SECONDS),
    )


def build_test_candidate(  # noqa: PLR0913
    *,
    bars: int = 8,
    ideal: int = 8,
    collision: float = 0.0,
    weighted: float = 0.0,
    trim: float = 0.0,
    vocal_fade: float = 0.0,
    on_downbeat: bool = True,
    duration: float = 20.0,
    tier: TransitionTier = TransitionTier.FULL_BLEND,
    fadein_trim: float | None = None,
    fade_end: float | None = None,
    style: TransitionStyle | None = None,
    rhythm_clash: float = 0.0,
) -> Candidate:
    """Build a minimal ``Candidate`` with only the fields a policy under test reads."""
    if style is None:
        style = TransitionStyle.CUT if tier is TransitionTier.QUICK_FADE else TransitionStyle.BLEND
    spec = CandidateSpec(tier=tier, bars=bars, anchor_s=None, entry_s=None, style=style)
    plan = TransitionPlan(
        tier=tier,
        fade_out_window=fade_end if fade_end is not None else duration,
        crossfade_duration=duration,
        style=style,
        fadein_trim_start=fadein_trim,
    )
    metrics = PlanMetrics(
        audible_outgoing_trim=trim,
        outgoing_vocal_fade_seconds=vocal_fade,
        anchor_on_downbeat=on_downbeat,
        collision_seconds=collision,
        weighted_collision_seconds=weighted,
        rhythm_clash_bars=rhythm_clash,
    )
    return Candidate(spec=spec, plan=plan, metrics=metrics, ideal_bars=ideal)


def disable_dressed_transitions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan as before the dressed transitions existed: neither generator emits a spec."""
    for generator in (FilterOutGenerator, EchoOutGenerator):
        monkeypatch.setattr(generator, "generate", lambda _self, _ctx: iter(()))


def analysis_with_bands(
    low: float | list[float] | np.ndarray,
    low_mid: float | list[float] | np.ndarray,
    mid: float | list[float] | np.ndarray,
    high: float | list[float] | np.ndarray,
    duration: float = 240.0,
    key: str | None = "A",
    mode: str | None = "minor",
    bpm: float = 120.0,
) -> AudioAnalysisData:
    """
    Build an analysis row with v2 ``band_rms`` envelopes for band-profile tests.

    Each band accepts either a constant level or a 1800-bin array, so callers
    can vary a band's envelope over time (e.g. a kick that drops out midway).
    Defaults to a self-compatible key so a clean pair earns the full-blend tier.

    :param low: Low-band envelope, constant level or 1800-bin array.
    :param low_mid: Low-mid-band envelope, constant level or 1800-bin array.
    :param mid: Mid-band envelope, constant level or 1800-bin array.
    :param high: High-band envelope, constant level or 1800-bin array.
    :param duration: Track duration in seconds.
    :param key: Detected key pitch class (Camelot key gating).
    :param mode: Detected mode, "major" or "minor".
    :param bpm: Tempo of the 4/4 beat grid.
    """
    beats = np.arange(0.0, duration, 60.0 / bpm, dtype=np.float32)
    return AudioAnalysisData(
        duration=duration,
        bpm=bpm,
        beats=beats.tolist(),
        downbeats=beats[::4].tolist(),
        rms_energy=np.full(1800, 0.5, dtype=np.float32).tolist(),
        key=key,
        mode=mode,
        band_rms_low=_envelope(low),
        band_rms_low_mid=_envelope(low_mid),
        band_rms_mid=_envelope(mid),
        band_rms_high=_envelope(high),
    )


def _envelope(value: float | list[float] | np.ndarray) -> list[float]:
    """Broadcast a scalar to a flat 1800-bin envelope, or pass an array through."""
    if isinstance(value, (list, np.ndarray)):
        arr = np.asarray(value, dtype=np.float32)
        if len(arr) != 1800:
            raise ValueError(f"band envelope arrays must have 1800 bins, got {len(arr)}")
        return cast("list[float]", arr.tolist())
    return np.full(1800, value, dtype=np.float32).tolist()
