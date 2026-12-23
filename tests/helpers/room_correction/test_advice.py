"""Tests for the room acoustics advice."""

from __future__ import annotations

import numpy as np
import scipy.signal as sig

from music_assistant.helpers.room_correction.advice import early_sound, room_advice
from music_assistant.helpers.room_correction.models import (
    FREQ_HZ,
    ChannelResult,
    PilotGate,
    SpotResult,
)

FS = 48000
ONSET = 480
IR_LEN = 24000


def test_ringing_mode_is_reported() -> None:
    """A strong bass mode that decays slowly gets ringing advice at its frequency."""
    spots = [_spot(_room_ir(seed, mode_hz=130.0)) for seed in range(3)]

    advice = room_advice(spots, "android")

    assert [a["code"] for a in advice] == ["ringing"]
    assert abs(advice[0]["freq_hz"] - 130.0) <= 5.0
    assert advice[0]["ratio"] >= 1.5
    half_wave_m = 343.0 / (2 * advice[0]["freq_hz"])
    assert advice[0]["spacing_m"] == [round(n * half_wave_m, 1) for n in (1, 2, 3)]


def test_ringing_needs_three_spots() -> None:
    """One or two spots cannot tell a room mode from the place the phone was held."""
    spots = [_spot(_room_ir(seed, mode_hz=130.0)) for seed in range(2)]

    assert room_advice(spots[:1], "android") == []
    assert room_advice(spots, "android") == []


def test_room_without_mode_gets_no_advice() -> None:
    """An even bass decay gets no advice."""
    spots = [_spot(_room_ir(seed)) for seed in range(3)]

    assert room_advice(spots, "android") == []


def test_dip_is_not_ringing() -> None:
    """A dip whose own level decays slowly stays below the bass, so it is not a ringing mode."""
    sos = sig.butter(2, [70.0, 90.0], "bandstop", fs=FS, output="sos")
    t = np.arange(IR_LEN - ONSET - 1) / FS
    spots = []
    for seed in range(3):
        ir = _room_ir(seed)
        ir[ONSET + 1 :] = sig.sosfiltfilt(sos, ir[ONSET + 1 :])
        ir[ONSET + 1 :] += 0.001 * np.sin(2 * np.pi * 80.0 * t) * 10 ** (-3 * t / 0.8)
        spots.append(_spot(ir))

    assert room_advice(spots, "android") == []


def test_echo_that_shifts_between_hand_held_spots_is_one_surface() -> None:
    """A surface's echo moves with the phone, so delays a few tenths of a ms apart are one echo."""
    spots = [
        _spot(_room_ir(seed, reflection_ms=delay), PilotGate(unsteady=True))
        for seed, delay in enumerate((1.6, 2.0, 2.4))
    ]

    advice = room_advice(spots, "android")

    assert advice == [
        {
            "code": "reflection",
            "extra_cm": 69,
            "where": "both",
            "level_db": advice[0]["level_db"],
            "spots": 3,
            "spots_total": 3,
        }
    ]
    assert -8.0 < advice[0]["level_db"] < -4.0


def test_echoes_are_listed_strongest_first_up_to_four() -> None:
    """Only the four strongest echoes are reported, the strongest first."""
    delays = (1.0, 3.0, 5.0, 7.0, 9.0)
    gains = (0.35, 0.5, 0.3, 0.45, 0.4)
    spots = [
        _spot(_room_ir(seed, reflections=list(zip(delays, gains, strict=True))))
        for seed in range(3)
    ]

    advice = room_advice(spots, "desktop")

    assert [a["extra_cm"] for a in advice] == [103, 240, 309, 34]


def test_early_sound_starts_at_the_direct_sound() -> None:
    """The early sound is relative to the direct sound and shows a reflection at its delay."""
    curve = early_sound(_spot(_room_ir(0, reflection_ms=2.0)))["FL"]

    assert curve["ms"][0] == 0.0
    assert curve["ms"][-1] == 25.0
    assert curve["db"][0] == 0.0
    peak = max(range(10, len(curve["db"])), key=lambda i: curve["db"][i])
    assert curve["ms"][peak] == 2.0


def _room_ir(
    seed: int,
    mode_hz: float | None = None,
    reflection_ms: float | None = None,
    reflections: list[tuple[float, float]] | None = None,
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    t = np.arange(IR_LEN - ONSET) / FS
    lowpass = sig.butter(2, 400.0, "lowpass", fs=FS, output="sos")
    tail = sig.sosfilt(lowpass, rng.normal(0, 1, len(t))) * 10 ** (-3 * t / 0.3)
    tail += rng.normal(0, 1e-3, len(t)) * 10 ** (-3 * t / 0.05)
    ir = np.zeros(IR_LEN)
    ir[ONSET] = 1.0
    ir[ONSET:] += 0.05 * tail / np.max(np.abs(tail))
    if mode_hz is not None:
        ir[ONSET:] += 0.05 * np.sin(2 * np.pi * mode_hz * t) * 10 ** (-3 * t / 0.8)
    if reflection_ms is not None:
        ir[ONSET + round(reflection_ms * FS / 1000)] += 0.5
    for delay_ms, gain in reflections or []:
        ir[ONSET + round(delay_ms * FS / 1000)] += gain
    return ir


def _spot(ir: np.ndarray, pilot_gate: PilotGate | None = None) -> SpotResult:
    channels = {
        ch: ChannelResult(
            ir.copy(),
            ONSET,
            FREQ_HZ,
            np.zeros(len(FREQ_HZ)),
            np.full(len(FREQ_HZ), 40.0),
            0.0,
            0.0,
        )
        for ch in ("FL", "FR")
    }
    return SpotResult(channels, FS, 0.0, [], True, pilot_gate or PilotGate())
