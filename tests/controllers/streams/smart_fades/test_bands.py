"""Tests for the band-power signal module (bar fractions on the deck's own grid)."""

from __future__ import annotations

import numpy as np
import pytest

from music_assistant.controllers.streams.smart_fades.bands import (
    build_band_profile,
    has_drum_pulse,
    instrumental_claim_confirmed,
    kick_runs,
    loudness_referenced_level,
    smoothstep,
    window_duty,
    window_fraction,
)
from music_assistant.controllers.streams.smart_fades.models import BandProfile
from music_assistant.controllers.streams.smart_fades.vocal import VocalMask
from music_assistant.models.audio_analysis import AudioAnalysisData
from tests.controllers.streams.smart_fades.planner_rig import analysis_with_bands


def test_drum_pulse_through_final_bin() -> None:
    """Rounding the track end up to bin 1801 must not create an extra phase sample."""
    duration = 240.09
    times = (np.arange(1800) + 0.5) * duration / 1800
    pulse = 0.6 + 0.35 * np.cos(2 * np.pi * (times - duration) / 0.5)
    analysis = analysis_with_bands(pulse, 0.2 * pulse, 0.15 * pulse, 0.1, duration=duration)

    assert has_drum_pulse(analysis, duration - 16, duration, 0.5)


class TestBandProfile:
    """Power fractions on the bar grid, invariant to the peak normalization."""

    def test_fractions_are_power_not_amplitude(self) -> None:
        """Equal amplitudes in two bands give 0.5 power fraction each."""
        a = analysis_with_bands(0.3, 0.3, 0.0, 0.0)
        p = build_band_profile(a)
        assert p is not None
        assert window_fraction(p, "low", 0.0, 60.0) == pytest.approx(0.5, abs=1e-6)

    def test_normalization_cancels(self) -> None:
        """Scaling all envelopes by a constant leaves fractions unchanged."""
        a1 = analysis_with_bands(0.4, 0.1, 0.2, 0.05)
        a2 = analysis_with_bands(0.2, 0.05, 0.1, 0.025)
        p1, p2 = build_band_profile(a1), build_band_profile(a2)
        assert p1 is not None
        assert p2 is not None
        f1 = window_fraction(p1, "mid", 0.0, 60.0)
        f2 = window_fraction(p2, "mid", 0.0, 60.0)
        assert f1 == pytest.approx(f2, abs=1e-6)

    def test_missing_band_rms_returns_none(self) -> None:
        """v1 rows (no band envelopes) yield None so policies bypass."""
        a = analysis_with_bands(0.3, 0.1, 0.1, 0.05)
        a.band_rms_low = None
        a.band_rms_low_mid = None
        a.band_rms_mid = None
        a.band_rms_high = None
        assert build_band_profile(a) is None

    def test_all_silent_track_returns_none(self) -> None:
        """All-zero envelopes have no active bars, so the profile is None."""
        assert build_band_profile(analysis_with_bands(0.0, 0.0, 0.0, 0.0)) is None

    def test_too_few_downbeats_returns_none(self) -> None:
        """Fewer than 8 downbeats leaves no usable bar grid, so the profile is None."""
        a = analysis_with_bands(0.3, 0.1, 0.1, 0.05)
        assert a.downbeats is not None
        a.downbeats = a.downbeats[:7]
        assert build_band_profile(a) is None

    def test_falsy_duration_returns_none(self) -> None:
        """A zero/missing duration leaves no bin-to-second mapping, so the profile is None."""
        a = analysis_with_bands(0.3, 0.1, 0.1, 0.05)
        a.duration = 0.0
        assert build_band_profile(a) is None

    def test_empty_window_is_zero(self) -> None:
        """A window past the track end returns 0.0, never NaN."""
        p = build_band_profile(analysis_with_bands(0.3, 0.1, 0.1, 0.05))
        assert p is not None
        assert window_fraction(p, "low", 500.0, 600.0) == 0.0
        assert window_duty(p, "low", 500.0, 600.0) == 0.0

    def test_duty_counts_bars_above_reference_fraction(self) -> None:
        """Duty = share of window bars at >= k x the track's sustained band power."""
        a = analysis_with_bands(0.3, 0.1, 0.1, 0.05)
        a.band_rms_mid = ([0.0] * 900) + ([0.4] * 900)  # mid silent first half
        p = build_band_profile(a)
        assert p is not None
        assert window_duty(p, "mid", 0.0, 120.0) == pytest.approx(0.0, abs=0.05)
        assert window_duty(p, "mid", 120.0, 240.0) == pytest.approx(1.0, abs=0.05)

    def test_legacy_extra_data_row_lifts_into_the_same_profile(self) -> None:
        """A pre-typed-field row shaped as extra_data["band_rms"] lifts to the same profile."""
        modern = analysis_with_bands(0.3, 0.1, 0.1, 0.05)
        legacy = AudioAnalysisData.from_dict(
            {
                "duration": modern.duration,
                "bpm": modern.bpm,
                "beats": modern.beats,
                "downbeats": modern.downbeats,
                "rms_energy": modern.rms_energy,
                "key": modern.key,
                "mode": modern.mode,
                "extra_data": {
                    "band_rms": {
                        "low": modern.band_rms_low,
                        "low_mid": modern.band_rms_low_mid,
                        "mid": modern.band_rms_mid,
                        "high": modern.band_rms_high,
                    }
                },
            }
        )
        assert legacy.extra_data is None
        p_modern = build_band_profile(modern)
        p_legacy = build_band_profile(legacy)
        assert p_modern is not None
        assert p_legacy is not None
        assert window_fraction(p_legacy, "low", 0.0, 60.0) == pytest.approx(
            window_fraction(p_modern, "low", 0.0, 60.0), abs=1e-9
        )


class TestKickRuns:
    """Kick runs merge consecutive kick bars and clip to the asked window."""

    def test_runs_merge_consecutive_bars_and_clip_to_the_window(self) -> None:
        """Kick bars outside two quiet gaps form three runs, clipped at the window edges."""
        low = np.full(1800, 0.5, dtype=np.float32)
        t = np.arange(1800) * (240.0 / 1800)
        low[((t >= 10.0) & (t < 20.0)) | ((t >= 30.0) & (t < 40.0))] = 0.01
        profile = build_band_profile(analysis_with_bands(low, 0.1, 0.1, 0.1))
        assert profile is not None

        runs = kick_runs(profile, 0.5, 5.0, 45.0)

        assert runs == [
            pytest.approx((5.0, 10.0)),
            pytest.approx((20.0, 30.0)),
            pytest.approx((40.0, 45.0)),
        ]

    def test_a_kickless_window_has_no_runs(self) -> None:
        """A window without a kick bar yields no run."""
        low = np.full(1800, 0.5, dtype=np.float32)
        low[np.arange(1800) * (240.0 / 1800) >= 200.0] = 0.01
        profile = build_band_profile(analysis_with_bands(low, 0.1, 0.1, 0.1))
        assert profile is not None

        assert kick_runs(profile, 0.5, 200.0, 240.0) == []


class TestSmoothstep:
    """The only depth-shaping primitive: zero at threshold, saturating, continuous."""

    def test_endpoints_and_midpoint(self) -> None:
        """Exactly 0 below lo, 1 above hi, 0.5 at the midpoint."""
        assert smoothstep(0.09, 0.10, 0.25) == 0.0
        assert smoothstep(0.30, 0.10, 0.25) == 1.0
        assert smoothstep(0.175, 0.10, 0.25) == pytest.approx(0.5)


class TestLoudnessReferencedLevel:
    """Level normalized by the track's own active-bar total power."""

    def test_normalization_cancels(self) -> None:
        """Scaling all envelopes by a constant leaves the referenced level unchanged."""
        a1 = analysis_with_bands(0.4, 0.1, 0.2, 0.05)
        a2 = analysis_with_bands(0.2, 0.05, 0.1, 0.025)
        p1, p2 = build_band_profile(a1), build_band_profile(a2)
        assert p1 is not None
        assert p2 is not None
        r1 = loudness_referenced_level(p1, "mid", 0.0, 60.0)
        r2 = loudness_referenced_level(p2, "mid", 0.0, 60.0)
        assert r1 == pytest.approx(r2, abs=1e-6)

    def test_louder_window_scores_higher(self) -> None:
        """A window with more low-band power than the track average scores > 1."""
        a = analysis_with_bands(0.1, 0.1, 0.1, 0.1)
        a.band_rms_low = ([0.1] * 900) + ([0.5] * 900)  # louder low band, second half
        p = build_band_profile(a)
        assert p is not None
        quiet = loudness_referenced_level(p, "low", 0.0, 120.0)
        loud = loudness_referenced_level(p, "low", 120.0, 240.0)
        assert loud > quiet


class TestInstrumentalClaimConfirmed:
    """The MIR cross-check: no VAD-silent bar in the claimed region carries elevated mid power."""

    def _profile(self, *, elevated_spike: bool) -> BandProfile:
        """Build a profile whose mid band is loud before 120s, quiet from 120s (the region)."""
        t = np.linspace(0.0, 240.0, 1800)
        mid = np.where(t < 120.0, 0.5, 0.02).astype(np.float32)
        if elevated_spike:
            mid[(t >= 140.0) & (t < 142.0)] = 0.5
        low = np.full(1800, 0.05, dtype=np.float32)
        profile = build_band_profile(analysis_with_bands(low, low, mid, low, duration=240.0))
        assert profile is not None
        return profile

    def test_quiet_vad_silent_region_confirms(self) -> None:
        """A genuinely quiet mid band across the region confirms the instrumental claim."""
        profile = self._profile(elevated_spike=False)
        assert instrumental_claim_confirmed(profile, VocalMask(windows=[]), 120.0, 240.0)

    def test_elevated_bar_inside_vad_silent_region_denies(self) -> None:
        """One elevated mid bar inside the VAD-silent region denies the instrumental claim."""
        profile = self._profile(elevated_spike=True)
        assert not instrumental_claim_confirmed(profile, VocalMask(windows=[]), 120.0, 240.0)

    def test_elevated_bar_inside_a_vocal_window_is_exempt(self) -> None:
        """An elevated bar that IS vocal-active carries no evidence against the claim."""
        profile = self._profile(elevated_spike=True)
        mask = VocalMask(windows=[(140.0, 142.0)])
        assert instrumental_claim_confirmed(profile, mask, 120.0, 240.0)

    def test_empty_range_confirms(self) -> None:
        """A region with no bars at all vacuously confirms the claim."""
        profile = self._profile(elevated_spike=False)
        assert instrumental_claim_confirmed(profile, VocalMask(windows=[]), 500.0, 600.0)
