"""
Smart Fades - band-power signal module.

Turns the analyzer-v2 ``band_rms`` envelopes into bar-level power statistics on
a track's own downbeat grid.  All planner gates read these fractions — power
fractions cancel the per-track peak normalization, so they are the only
cross-track-comparable quantity the stored data supports.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from music_assistant.controllers.streams.smart_fades.models import BAND_RMS_BANDS, BandProfile
from music_assistant.controllers.streams.smart_fades.structure import point_in_mask

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

    from music_assistant.controllers.streams.smart_fades.vocal import VocalMask
    from music_assistant.models.audio_analysis import AudioAnalysisData

# bars quieter than 1/16th of the track's p95 power carry no usable signal
_ACTIVE_FLOOR_FRACTION = 0.0625
_MIN_BASS_PULSE = 0.2
_MIN_ATTACK_PULSE = 0.05
_PULSE_SECTIONS = 4


def build_band_profile(analysis: AudioAnalysisData) -> BandProfile | None:
    """
    Build the bar-level band-power profile for one track.

    Returns ``None`` when the stored analysis lacks usable v2 band envelopes or
    a usable downbeat grid, or the track has no active bars (all-silent
    envelopes) — callers must treat that as "bypass this policy".

    :param analysis: Stored analysis row (any version).
    """
    # numpy is imported here to keep it off the server startup path
    import numpy as np  # noqa: PLC0415

    band_rms = {name: getattr(analysis, f"band_rms_{name}") for name in BAND_RMS_BANDS}
    if (
        any(v is None or len(v) != 1800 for v in band_rms.values())
        or analysis.downbeats is None
        or len(analysis.downbeats) < 8
        or not analysis.duration
    ):
        return None
    downbeats = np.asarray(analysis.downbeats, dtype=np.float64)
    median_bar = float(np.median(np.diff(downbeats)))
    edges = np.concatenate([downbeats, [downbeats[-1] + median_bar]])
    bin_duration = analysis.duration / 1800
    idx = np.clip((edges / bin_duration).astype(int), 0, 1800)
    n_bars = len(downbeats)
    bar_power: dict[str, npt.NDArray[np.float64]] = {}
    for name, env in band_rms.items():
        power = np.asarray(env, dtype=np.float64) ** 2
        cum = np.concatenate([[0.0], np.cumsum(power)])
        widths = np.maximum(idx[1:] - idx[:-1], 1)
        bar_power[name] = (cum[idx[1:]] - cum[idx[:-1]]) / widths
    total: npt.NDArray[np.float64] = np.sum(list(bar_power.values()), axis=0)
    # the > 0 term keeps all-silent tracks bar-less (0 >= 0 would mark every bar active)
    active: npt.NDArray[np.bool_] = (
        total >= _ACTIVE_FLOOR_FRACTION * float(np.percentile(total, 95))
    ) & (total > 0.0)
    if not active.any():
        return None
    reference = {name: float(np.median(p[active])) for name, p in bar_power.items()}
    return BandProfile(
        bar_starts=downbeats[:n_bars],
        bar_power=bar_power,
        total_power=total,
        active=active,
        reference=reference,
    )


def has_drum_pulse(analysis: AudioAnalysisData, start: float, end: float, beat: float) -> bool:
    """Check for a kick whose bass and attack recur together at the beat rate."""
    import numpy as np  # noqa: PLC0415

    low, body, mid = analysis.band_rms_low, analysis.band_rms_low_mid, analysis.band_rms_mid
    if not low or not body or not mid or not analysis.duration:
        return False
    step = analysis.duration / len(low)
    if step >= beat / 2:
        # Fewer than two samples per beat cannot resolve the pulse.
        return False
    if start < 0 or end > analysis.duration or start >= end:
        return False
    span = slice(math.ceil(start / step), min(len(low), math.ceil(end / step)))
    if span.stop - span.start < _PULSE_SECTIONS:
        return False
    power = np.square([low[span], body[span], mid[span]])
    # Remove the steady level before folding power onto one beat. A partial
    # cycle at either edge can otherwise make a constant note look pulsed.
    times = (np.arange(span.start, span.stop) + 0.5) * step - start
    phase = np.exp(times * (2j * np.pi / beat))
    bass, *attack = (power - power.mean(axis=1, keepdims=True)) @ phase
    # A pulse closer to the offbeat than the beat may fight the other deck.
    if bass.real <= 0 or abs(bass) <= _MIN_BASS_PULSE * power[0].sum():
        return False
    # One accent can dominate the projection, even across a section boundary.
    # Require the bass to pulse in all but one of the four two-bar sections.
    strong = 0
    for part in np.array_split(np.arange(len(times)), _PULSE_SECTIONS):
        low_power = power[0, part]
        pulse = (low_power - low_power.mean()) @ phase[part]
        if abs(pulse) > _MIN_BASS_PULSE * low_power.sum():
            strong += 1
    if strong < _PULSE_SECTIONS - 1:
        return False
    # Measure just the part of each attack band that peaks with the bass.
    return all(
        (part * bass.conjugate()).real > _MIN_ATTACK_PULSE * abs(bass) * band.sum()
        for part, band in zip(attack, power[1:], strict=True)
    )


def window_fraction(profile: BandProfile, band: str, start_s: float, end_s: float) -> float:
    """
    Power fraction of one band over a media-time window (0.0 on an empty window).

    :param profile: The track's band profile.
    :param band: One of the ``BAND_RMS_BANDS`` names.
    :param start_s: Window start in media seconds (inclusive).
    :param end_s: Window end in media seconds (exclusive).
    """
    mask = (profile.bar_starts >= start_s) & (profile.bar_starts < end_s)
    if not mask.any():
        return 0.0
    total = float(profile.total_power[mask].sum())
    return float(profile.bar_power[band][mask].sum()) / total if total > 0 else 0.0


def window_level(profile: BandProfile, band: str, start_s: float, end_s: float) -> float:
    """
    Mean bar power of one band over a media-time window (0.0 on an empty window).

    :param profile: The track's band profile.
    :param band: One of the ``BAND_RMS_BANDS`` names.
    :param start_s: Window start in media seconds (inclusive).
    :param end_s: Window end in media seconds (exclusive).
    """
    mask = (profile.bar_starts >= start_s) & (profile.bar_starts < end_s)
    return float(profile.bar_power[band][mask].mean()) if mask.any() else 0.0


def window_duty(
    profile: BandProfile, band: str, start_s: float, end_s: float, k: float = 0.5
) -> float:
    """
    Fraction of window bars whose band power reaches ``k`` x the track's reference.

    :param profile: The track's band profile.
    :param band: One of the ``BAND_RMS_BANDS`` names.
    :param start_s: Window start in media seconds (inclusive).
    :param end_s: Window end in media seconds (exclusive).
    :param k: Reference multiplier a bar must reach to count.
    """
    mask = (profile.bar_starts >= start_s) & (profile.bar_starts < end_s)
    if not mask.any():
        return 0.0
    threshold = k * profile.reference[band]
    return float((profile.bar_power[band][mask] >= threshold).mean())


def smoothstep(x: float, lo: float, hi: float) -> float:
    """
    Hermite ramp: 0 at/below ``lo``, 1 at/above ``hi``, smooth in between.

    :param x: Input value.
    :param lo: Threshold below which the result is exactly 0.
    :param hi: Value at/above which the result is exactly 1.
    """
    if x <= lo:
        return 0.0
    if x >= hi:
        return 1.0
    t = (x - lo) / (hi - lo)
    return t * t * (3.0 - 2.0 * t)


def loudness_referenced_level(
    profile: BandProfile, band: str, start_s: float, end_s: float
) -> float:
    """
    Window level scaled by the track's own active-bar total power.

    Cancels per-track peak normalization; cross-deck comparable only when
    playback loudness normalization is active for both tracks.

    :param profile: The track's band profile.
    :param band: One of the ``BAND_RMS_BANDS`` names.
    :param start_s: Window start in media seconds (inclusive).
    :param end_s: Window end in media seconds (exclusive).
    """
    reference = float(profile.total_power[profile.active].mean())
    return window_level(profile, band, start_s, end_s) / reference if reference > 0 else 0.0


def detect_low_mix_out(profile: BandProfile, k: float) -> float | None:
    """
    Media time of the last bar whose kick (low band) is still present.

    Scans backward from the track end for the last downbeat whose low-band bar
    power reaches ``k`` x the track's reference low power. Returns ``None``
    when no bar qualifies, so callers fall back to the full-band anchor.

    :param profile: The track's band profile.
    :param k: Reference multiplier a bar's low power must reach to qualify.
    """
    import numpy as np  # noqa: PLC0415

    threshold = k * profile.reference["low"]
    qualifying = np.nonzero(profile.bar_power["low"] >= threshold)[0]
    if len(qualifying) == 0:
        return None
    return float(profile.bar_starts[qualifying[-1]])


def kick_runs(
    profile: BandProfile, k: float, start_s: float, end_s: float
) -> list[tuple[float, float]]:
    """
    Media-time runs of consecutive bars that carry a kick (low band), clipped to a window.

    A bar carries a kick when its low-band power reaches ``k`` x the track's
    reference low power.

    :param profile: The track's band profile.
    :param k: Reference multiplier a bar's low power must reach to count.
    :param start_s: Window start in media seconds.
    :param end_s: Window end in media seconds.
    """
    import numpy as np  # noqa: PLC0415

    starts = profile.bar_starts
    # the last bar ends one median bar after its downbeat, as in build_band_profile
    ends = np.append(starts[1:], starts[-1] + float(np.median(np.diff(starts))))
    kick = profile.bar_power["low"] >= k * profile.reference["low"]
    runs: list[tuple[float, float]] = []
    for bar_start, bar_end in zip(starts[kick], ends[kick], strict=True):
        left, right = max(float(bar_start), start_s), min(float(bar_end), end_s)
        if right <= left:
            continue
        if runs and left <= runs[-1][1]:
            runs[-1] = (runs[-1][0], right)
        else:
            runs.append((left, right))
    return runs


def first_kick_bar(profile: BandProfile, k: float) -> int | None:
    """
    Index of the track's first bar that carries a kick (low band), or None when none does.

    A bar carries a kick when its low-band power reaches ``k`` x the track's
    reference low power.

    :param profile: The track's band profile.
    :param k: Reference multiplier a bar's low power must reach to count.
    """
    import numpy as np  # noqa: PLC0415

    kick = np.nonzero(profile.bar_power["low"] >= k * profile.reference["low"])[0]
    return int(kick[0]) if len(kick) else None


def detect_low_groove_entry(profile: BandProfile, k: float) -> float | None:
    """
    Media time where the kick (low band) enters and holds.

    First downbeat whose low-band bar power reaches ``k`` x the track's
    reference low power AND at least 4x the mean of the preceding 4 bars,
    sustained for the following 2 bars. Returns ``None`` when absent, so
    callers fall back to the full-band detector.

    :param profile: The track's band profile.
    :param k: Reference multiplier a bar's low power must reach to qualify.
    """
    import numpy as np  # noqa: PLC0415

    low = profile.bar_power["low"]
    threshold = k * profile.reference["low"]
    n = len(low)
    for i in range(4, n - 1):
        prior_mean = float(low[i - 4 : i].mean())
        if low[i] < threshold or low[i] < 4.0 * prior_mean:
            continue
        hold_end = min(i + 2, n)
        if np.all(low[i:hold_end] >= threshold):
            return float(profile.bar_starts[i])
    return None


def instrumental_claim_confirmed(
    profile: BandProfile,
    vocal_mask: VocalMask,
    start_s: float,
    end_s: float,
    *,
    elevated_ratio: float = 0.5,
) -> bool:
    """
    Whether a VAD-silent region's mid band is quiet enough to trust the instrumental claim.

    True when no VAD-silent bar in ``[start_s, end_s)`` holds mid-band power at
    or above ``elevated_ratio`` of the track's own mid reference. A bar inside
    ``vocal_mask`` is exempt (it is not VAD-silent, so it carries no evidence
    against the claim).

    :param profile: The claimed-instrumental deck's band profile.
    :param vocal_mask: That deck's own vocal-activity mask, in the same time
        origin as ``profile.bar_starts``.
    :param start_s: Blend region start in media seconds (inclusive).
    :param end_s: Blend region end in media seconds (exclusive).
    :param elevated_ratio: Reference multiplier a VAD-silent bar's mid power
        must reach to disconfirm the instrumental claim.
    """
    import numpy as np  # noqa: PLC0415

    in_range = (profile.bar_starts >= start_s) & (profile.bar_starts < end_s)
    if not in_range.any():
        return True
    vad_silent = np.array(
        [
            not point_in_mask(vocal_mask, float(bar_start))
            for bar_start in profile.bar_starts[in_range]
        ]
    )
    threshold = elevated_ratio * profile.reference["mid"]
    elevated = profile.bar_power["mid"][in_range][vad_silent] >= threshold
    return not bool(elevated.any())
