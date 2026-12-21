"""Undo a speaker's own playback rate steering, as the pilot tones' phase traces it."""

from __future__ import annotations

import numpy as np
import scipy.sparse as sp
from numpy.lib.stride_tricks import sliding_window_view
from scipy.sparse.linalg import spsolve

from .checks import PILOT_NOISE_OFFSET_HZ, PilotTones
from .models import FloatArray, Schedule

HOP_S = 0.025
# The phase is unwrapped this many times per hop, so a rate step cannot skip a whole period.
UNWRAP_STEPS = 8
SETTLE_S = 0.15
LOW_SETTLE_S = 0.3
LOW_HZ = 500.0
FIRST_SETTLE_S = 0.05
END_GUARD_S = 0.04
PAD_S = 0.5
SIGMA_FLOOR_US = 1.0
# Weight of the rate change prior, which is an L1 norm so the rate stays flat between jumps.
SMOOTH_WEIGHT = 1.0
IRLS_STEPS = 8
IRLS_FLOOR_US = 0.5
SINC_HALF_TAPS = 32
KAISER_BETA = 8.0
CHUNK = 4096


def undo_rate_steering(rec: FloatArray, schedule: Schedule, offset: float) -> FloatArray:
    """
    Return `rec` with the speaker's own speed changes undone, so the pilots keep their phase.

    :param rec: Recording on the schedule's clock.
    :param schedule: The played schedule, with pilot segments.
    :param offset: Recording sample where schedule time 0 arrives.
    """
    fs = schedule.spec.fs
    knots, tau_us = _fit_delay(_pilot_delays(rec, schedule, offset), schedule.duration_s)
    shift = np.interp((np.arange(len(rec)) - offset) / fs, knots, tau_us) * 1e-6 * fs
    return _sinc_resample(rec, np.arange(len(rec)) + shift)


def _pilot_delays(
    rec: FloatArray, schedule: Schedule, offset: float
) -> list[tuple[FloatArray, FloatArray, FloatArray]]:
    """Return per pilot segment the schedule times, delays and their noise, in s and us."""
    fs = schedule.spec.fs
    # the phase is sampled every hop // UNWRAP_STEPS, so the hop is a multiple of it
    hop = int(HOP_S * fs) // UNWRAP_STEPS * UNWRAP_STEPS
    pad = int(PAD_S * fs)
    tracks: list[tuple[FloatArray, FloatArray, FloatArray]] = []
    for p in schedule.pilots:
        if p.start_s == 0:
            settle = FIRST_SETTLE_S
        else:
            settle = SETTLE_S if p.freq_hz > LOW_HZ else LOW_SETTLE_S
        a = max(int(offset + (p.start_s + settle) * fs), pad)
        b = min(int(offset + (p.end_s - END_GUARD_S) * fs), len(rec) - pad)
        if b - a < 2 * hop:
            continue
        tones = PilotTones(rec[a - pad : b + pad], fs, 1)
        tone = tones.lock_in(p.freq_hz)[pad:-pad]
        noise = np.mean(
            [
                np.abs(tones.lock_in(p.freq_hz + side)[pad:-pad]) ** 2
                for side in (-PILOT_NOISE_OFFSET_HZ, PILOT_NOISE_OFFSET_HZ)
            ],
            axis=0,
        )
        idx = np.arange(0, b - a, hop)
        phase = np.unwrap(np.angle(tone[:: hop // UNWRAP_STEPS]))[::UNWRAP_STEPS][: len(idx)]
        idx = idx[: len(phase)]
        # the mean over the hop around each index, as a running sum
        total = np.concatenate([[0.0], np.cumsum(noise)])
        ends = np.minimum(idx + (hop + 1) // 2, len(noise))
        noise_power = (total[ends] - total[np.maximum(idx - hop // 2, 0)]) / hop
        tone_power = np.abs(tone[idx]) ** 2
        sigma = np.sqrt(np.maximum(noise_power, 1e-30) / (2 * np.maximum(tone_power, 1e-30)))
        to_us = 1e6 / (2 * np.pi * p.freq_hz)
        tracks.append(((a + idx - offset) / fs, -phase.astype(np.float64) * to_us, sigma * to_us))
    return tracks


def _fit_delay(
    tracks: list[tuple[FloatArray, FloatArray, FloatArray]], duration_s: float
) -> tuple[FloatArray, FloatArray]:
    """Return knot times and the playback delay at each, in us from the first knot."""
    # The delay is linear between knots. Each pilot segment adds a free phase constant, and an
    # L1 prior on the delay's second difference keeps the rate flat between jumps.
    knots = np.arange(0.0, duration_s + HOP_S, HOP_S, dtype=np.float64)
    n_knots = len(knots)
    rows, cols, vals, rhs = [], [], [], []
    n_obs = 0
    for j, (t, delay, sigma) in enumerate(tracks):
        w = 1 / np.maximum(sigma, SIGMA_FLOOR_US)
        pos = np.clip(t / HOP_S, 0, n_knots - 1.000001)
        k0 = np.floor(pos).astype(np.int64)
        frac = pos - k0
        r = n_obs + np.arange(len(t))
        rows += [r, r, r]
        cols += [k0, k0 + 1, np.full(len(t), n_knots + j)]
        vals += [w * (1 - frac), w * frac, w]
        rhs.append(w * delay)
        n_obs += len(t)
    n_cols = n_knots + len(tracks)
    data = sp.csr_matrix(
        (np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
        shape=(n_obs, n_cols),
    )
    second = sp.diags([1.0, -2.0, 1.0], [0, 1, 2], shape=(n_knots - 2, n_cols))
    anchor = sp.csr_matrix(([1.0], ([0], [0])), shape=(1, n_cols))
    b = np.concatenate([*rhs, np.zeros(n_knots - 1)])
    weights = np.full(n_knots - 2, SMOOTH_WEIGHT)
    tau: FloatArray = np.zeros(n_knots)
    for _ in range(IRLS_STEPS + 1):
        m = sp.vstack([data, sp.diags(weights) @ second, anchor]).tocsc()
        tau = spsolve((m.T @ m).tocsc(), m.T @ b)[:n_knots]
        # Reweighted so that each squared second difference counts as its absolute value.
        weights = np.sqrt(SMOOTH_WEIGHT / np.maximum(np.abs(np.diff(tau, 2)), IRLS_FLOOR_US))
    return knots, tau


def _sinc_resample(x: FloatArray, pos: FloatArray) -> FloatArray:
    """Return `x` at the fractional sample spots `pos`, by windowed sinc interpolation."""
    taps = np.arange(-SINC_HALF_TAPS + 1, SINC_HALF_TAPS + 1)
    window = np.kaiser(2 * SINC_HALF_TAPS, KAISER_BETA)
    # sin(pi * (k - frac)) is -(-1)^k * sin(pi * frac) at every integer tap k
    signed_window = np.where(taps % 2, 1.0, -1.0) * window
    pad = 2 * SINC_HALF_TAPS
    frames = sliding_window_view(np.concatenate([np.zeros(pad), x, np.zeros(pad + 2)]), pad)
    out = np.empty(len(pos))
    for c in range(0, len(pos), CHUNK):
        p = pos[c : c + CHUNK]
        i0 = np.floor(p).astype(np.int64)
        frac = p - i0
        on_sample = frac == 0
        with np.errstate(invalid="ignore"):
            kernel = (
                (np.sin(np.pi * frac) / np.pi)[:, None] / (taps - frac[:, None]) * signed_window
            )
        kernel[on_sample] = 0.0
        kernel[on_sample, SINC_HALF_TAPS - 1] = window[SINC_HALF_TAPS - 1]
        start = np.clip(i0 + 1 + SINC_HALF_TAPS, 0, len(frames) - 1)
        out[c : c + CHUNK] = np.einsum("ij,ij->i", frames[start], kernel)
    return out
