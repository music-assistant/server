"""Tests for the room correction test signals."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from music_assistant.helpers.room_correction.stimulus import build_level_step, build_live_noise

from .common import FS


def test_level_step_plays_the_same_noise_at_every_level() -> None:
    """Every step plays the same stretch of pink noise at its own level."""
    level_step = build_level_step(FS)
    stretches = [
        level_step.audio[round(e.start_s * FS) + FS // 10 : round(e.start_s * FS) + FS, 0]
        / 10 ** (e.level_db / 20)
        for e in level_step.events
        if e.kind == "noise_step"
    ]

    for stretch in stretches[1:]:
        assert stretch == pytest.approx(stretches[0], abs=1e-5)


@pytest.mark.parametrize(
    "noise",
    [lambda: build_level_step(FS).audio, lambda: build_live_noise(FS, 30.0)],
    ids=["level_step", "live_noise"],
)
def test_noise_plays_at_the_level_of_a_sweep_below_full_scale(noise: Any) -> None:
    """Pink noise as loud as a sweep keeps every sample below full scale."""
    assert np.max(np.abs(noise())) < 1.0
