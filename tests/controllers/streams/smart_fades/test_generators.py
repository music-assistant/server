"""Tests for the smart fades candidate generators."""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

import numpy as np
import pytest

from music_assistant.controllers.streams.smart_fades.bands import build_band_profile
from music_assistant.controllers.streams.smart_fades.models import (
    Deck,
    TransitionStyle,
    TransitionTier,
)
from music_assistant.controllers.streams.smart_fades.planner.candidates import (
    _INSTRUMENTAL_BLEND_BARS,
    CodaAnchorGenerator,
    EchoOutGenerator,
    EnergyLadderGenerator,
    FilterOutGenerator,
    ProtectiveAnchorGenerator,
    RescueAnchorGenerator,
    SegueGenerator,
    VocalOnsetEntryGenerator,
    _entry_options,
    default_generators,
)
from music_assistant.controllers.streams.smart_fades.planner.context import (
    SegueFacts,
    TransitionContext,
    build_transition_context,
)
from music_assistant.controllers.streams.smart_fades.structure import CodaZone
from music_assistant.controllers.streams.smart_fades.vocal import VocalMask
from music_assistant.models.audio_analysis import AudioAnalysisData
from tests.controllers.streams.smart_fades.planner_rig import analysis_with_bands

LOGGER = logging.getLogger(__name__)


def _analysis(
    bpm: float, duration: float = 240.0, key: str | None = "A", mode: str | None = "minor"
) -> AudioAnalysisData:
    """Build a plain (no band_rms) analysis row for a track."""
    interval = 60.0 / bpm
    beats = np.arange(0.0, duration, interval, dtype=np.float32)
    return AudioAnalysisData(
        duration=duration,
        bpm=bpm,
        beats=beats.tolist(),
        downbeats=beats[::4].tolist(),
        rms_energy=np.full(1800, 0.5, dtype=np.float32).tolist(),
        key=key,
        mode=mode,
    )


def _vocal_probabilities(duration: float, active_windows: list[tuple[float, float]]) -> list[float]:
    """Build a probability timeline that is quiet except inside ``active_windows``."""
    n_frames = 1800
    frame_duration = duration / n_frames
    probabilities = [0.05] * n_frames
    for start, end in active_windows:
        start_index = max(0, int(start / frame_duration))
        end_index = min(n_frames, int(end / frame_duration) + 1)
        for i in range(start_index, end_index):
            probabilities[i] = 0.9
    return probabilities


def _with_vocal_activity(
    analysis: AudioAnalysisData, active_windows: list[tuple[float, float]]
) -> AudioAnalysisData:
    """Attach a valid vocal_activity list."""
    assert analysis.duration is not None
    analysis.vocal_activity = _vocal_probabilities(analysis.duration, active_windows)
    return analysis


def _base_ctx(**overrides: Any) -> TransitionContext:
    """Build a manually-controlled TransitionContext; only the fields under test vary."""
    deck = Deck(
        analysis=AudioAnalysisData(),
        bpm=120.0,
        beats=np.array([], dtype=np.float32),
        downbeats=np.array([], dtype=np.float32),
    )
    base = TransitionContext(
        outgoing=deck,
        incoming=deck,
        outgoing_profile=None,
        incoming_profile=None,
        buffer_duration=45.0,
        buffer_offset=0.0,
        audio_end=45.0,
        default_anchor=45.0,
        mix_out_anchor=None,
        kick_anchor=None,
        fade_onset=None,
        coda_zone=None,
        tier=TransitionTier.FULL_BLEND,
        cross_meter=False,
        bpm_diff_percent=0.0,
        vocal_out_placement=None,
        vocal_in_placement=None,
        vocal_out_scoring=None,
        vocal_in_scoring=None,
        natural_entry=0.0,
        protective_downbeats=(),
    )
    return dataclasses.replace(base, **overrides)


def _out_analysis_with_quiet_tail() -> AudioAnalysisData:
    """Outgoing analysis: loud mid before media 195s, quiet mid after (the blend region)."""
    t = np.linspace(0.0, 240.0, 1800)
    mid = np.where(t < 195.0, 0.5, 0.02).astype(np.float32)
    low = np.full(1800, 0.05, dtype=np.float32)
    analysis = analysis_with_bands(low, low, mid, low, duration=240.0)
    return _with_vocal_activity(analysis, [])


class TestEnergyLadderGenerator:
    """The primary energy ladder: default/kick anchor selection and the instrumental 16-bar rung."""

    def test_emits_full_ladder_at_default_anchor_when_energy_only(self) -> None:
        """Without vocal data, every rung is emitted once at the default anchor."""
        ctx = build_transition_context(
            _analysis(120.0, duration=240.0), _analysis(120.0, duration=240.0), 45.0, LOGGER
        )
        specs = list(EnergyLadderGenerator().generate(ctx))

        assert {s.bars for s in specs} == {8, 4, 2, 1}
        assert {s.anchor_s for s in specs} == {None}

    def test_no_full_band_anchor_variant_on_a_kick_timed_track(self) -> None:
        """The kick-folded default anchor is authoritative: no pure full-band variant is emitted."""
        ctx = _base_ctx(kick_anchor=10.0, default_anchor=10.0, mix_out_anchor=30.0)
        specs = list(EnergyLadderGenerator().generate(ctx))

        # a full-band variant would let a longer blend win past the kick
        # die-out, defeating the researched kick handover
        assert {s.anchor_s for s in specs} == {None}
        assert {s.bars for s in specs} == {8, 4, 2, 1}
        assert all(s.source == "energy-ladder" for s in specs)

    def test_no_full_band_variant_when_it_equals_the_default_anchor(self) -> None:
        """A full-band anchor equal to the (kick-folded) default emits no duplicate rungs."""
        ctx = _base_ctx(kick_anchor=45.0, default_anchor=45.0, mix_out_anchor=45.0)
        specs = list(EnergyLadderGenerator().generate(ctx))

        assert {s.anchor_s for s in specs} == {None}

    def test_no_full_band_variant_without_a_kick_anchor(self) -> None:
        """A track with no kick anchor keeps the single (default) anchor."""
        ctx = _base_ctx(kick_anchor=None, default_anchor=45.0, mix_out_anchor=45.0)
        specs = list(EnergyLadderGenerator().generate(ctx))

        assert {s.anchor_s for s in specs} == {None}

    def test_both_instrumental_decks_earn_16_bars(self) -> None:
        """Near-zero vocal duty on both decks earns the 16-bar instrumental-blend rung."""
        out = _with_vocal_activity(_analysis(120.0, duration=240.0), [])
        inc = _with_vocal_activity(_analysis(120.0, duration=240.0), [])
        ctx = build_transition_context(out, inc, 45.0, LOGGER)

        specs = list(EnergyLadderGenerator().generate(ctx))
        sixteens = [s for s in specs if s.bars == _INSTRUMENTAL_BLEND_BARS]

        assert sixteens
        assert all(s.ideal_bars == _INSTRUMENTAL_BLEND_BARS for s in sixteens)

    def test_mixed_vocal_instrumental_pair_never_earns_16_bars(self) -> None:
        """A near-instrumental deck paired with a clearly vocal one earns no 16-bar rung."""
        out = _out_analysis_with_quiet_tail()
        inc = _with_vocal_activity(_analysis(120.0, duration=240.0), [(5.0, 25.0)])
        ctx = build_transition_context(out, inc, 45.0, LOGGER)

        specs = list(EnergyLadderGenerator().generate(ctx))

        assert not [s for s in specs if s.bars == _INSTRUMENTAL_BLEND_BARS]


class TestFadeOnsetPin:
    """The mastered-fade pin: the ladder is also emitted just ahead of a detected fade."""

    def test_ladder_also_emitted_at_the_fade_onset_pin(self) -> None:
        """A fade onset ahead of the default anchor pins a second full rung set there."""
        ctx = _base_ctx(fade_onset=20.0, default_anchor=45.0)
        specs = list(EnergyLadderGenerator().generate(ctx))

        assert {s.anchor_s for s in specs} == {None, 20.0}
        assert {s.bars for s in specs if s.anchor_s == 20.0} == {8, 4, 2, 1}

    def test_pin_is_floored_at_the_outgoing_vocal_end(self) -> None:
        """A fade onset inside A's own vocal window pins at the vocal end instead."""
        ctx = _base_ctx(
            fade_onset=20.0,
            default_anchor=45.0,
            vocal_out_placement=VocalMask(windows=[(0.0, 30.0)]),
        )
        specs = list(EnergyLadderGenerator().generate(ctx))

        assert {s.anchor_s for s in specs} == {None, 30.0}

    def test_no_pin_when_onset_leaves_too_little_tail(self) -> None:
        """A fade onset under the minimum effective buffer emits no pinned rungs."""
        ctx = _base_ctx(fade_onset=5.0, default_anchor=45.0)
        specs = list(EnergyLadderGenerator().generate(ctx))

        assert {s.anchor_s for s in specs} == {None}

    def test_vocal_onset_entry_is_built_at_the_pin(self) -> None:
        """With a detected fade, the vocal-onset entry spec anchors at the pin, not the default."""
        ctx = _base_ctx(
            fade_onset=20.0,
            default_anchor=45.0,
            vocal_in_placement=VocalMask(windows=[(20.0, 25.0)]),
        )
        specs = list(VocalOnsetEntryGenerator().generate(ctx))

        assert len(specs) == 1
        assert specs[0].anchor_s == 20.0

    def test_real_mastered_fade_fixture_produces_the_pin(self) -> None:
        """An end-to-end mastered-fade fixture yields ctx.fade_onset and the pinned rung set."""
        t = np.linspace(0.0, 240.0, 1800)
        # a -14dB monotone ramp from media 210s with a frozen spectrum:
        # the D2 mastered-fadeout signature (>=10dB drop, still audible)
        gain_db = np.where(t < 210.0, 0.0, -(t - 210.0) / 30.0 * 14.0)
        band = (0.3 * 10.0 ** (gain_db / 20.0)).astype(np.float32)
        out = analysis_with_bands(band, band, band, band, duration=240.0)
        inc = _analysis(120.0, duration=240.0)

        ctx = build_transition_context(out, inc, 45.0, LOGGER)
        assert ctx.fade_onset is not None, "fixture must trigger the mastered-fade detector"
        assert ctx.fade_onset < ctx.default_anchor

        specs = list(EnergyLadderGenerator().generate(ctx))
        pinned = [s for s in specs if s.anchor_s == ctx.fade_onset]
        assert {s.bars for s in pinned} == {8, 4, 2, 1}


class TestCodaAnchorGenerator:
    """Anchors and rungs derived from the outgoing track's validated coda zone."""

    def _profile_ctx(self, zone: CodaZone, **overrides: Any) -> TransitionContext:
        """Build a context with a real outgoing band profile and the given coda zone."""
        profile = analysis_with_bands(0.3, 0.3, 0.3, 0.3, duration=240.0)
        merged: dict[str, object] = {
            "coda_zone": zone,
            "outgoing_profile": build_band_profile(profile),
            "buffer_offset": 195.0,
            # coda shifting is vocal-remediation-scoped: it needs a timeline
            "vocal_out_placement": VocalMask(windows=[(1.0, 2.0)]),
            **overrides,
        }
        return _base_ctx(**merged)

    def test_emits_nothing_without_a_vocal_timeline(self) -> None:
        """Coda shifting is a vocal remediation: the energy-only path never coda-shifts."""
        zone = CodaZone(start_s=200.0, end_s=216.0)
        ctx = self._profile_ctx(zone, vocal_out_placement=None)
        assert list(CodaAnchorGenerator().generate(ctx)) == []

    def test_emits_nothing_when_zone_is_none(self) -> None:
        """No coda zone means no coda-anchored candidates at all."""
        ctx = _base_ctx(coda_zone=None)
        assert list(CodaAnchorGenerator().generate(ctx)) == []

    def test_emits_nothing_when_outgoing_profile_missing(self) -> None:
        """A zone without a band profile to derive bar starts from emits nothing."""
        zone = CodaZone(start_s=200.0, end_s=216.0)
        ctx = _base_ctx(coda_zone=zone, outgoing_profile=None)
        assert list(CodaAnchorGenerator().generate(ctx)) == []

    def test_emits_top_rung_and_2_bar_floor_anchored_inside_the_zone(self) -> None:
        """An 8-bar-wide zone emits the 8-bar and 2-bar rungs, anchored at the zone's last bar."""
        zone = CodaZone(start_s=200.0, end_s=216.0)
        ctx = self._profile_ctx(zone)

        specs = list(CodaAnchorGenerator().generate(ctx))

        assert {s.bars for s in specs} == {8, 2}
        assert {s.anchor_s for s in specs} == {216.0 - 195.0}
        assert all(s.ideal_bars == 8 for s in specs)
        assert all(s.source == "coda-anchor" for s in specs)

    def test_emits_nothing_when_zone_shorter_than_smallest_rung(self) -> None:
        """A zone narrower than 2 bars fits no rung, so nothing is emitted."""
        zone = CodaZone(start_s=200.0, end_s=201.0)
        ctx = self._profile_ctx(zone)
        assert list(CodaAnchorGenerator().generate(ctx)) == []

    def test_emits_nothing_when_anchor_below_min_effective_buffer(self) -> None:
        """An anchor too close to the buffer offset leaves no usable overlap room."""
        zone = CodaZone(start_s=200.0, end_s=216.0)
        ctx = self._profile_ctx(zone, buffer_offset=210.0)
        assert list(CodaAnchorGenerator().generate(ctx)) == []


class TestProtectiveAnchorGenerator:
    """Anchors chosen to keep A's last outgoing vocal phrase intact."""

    def test_emits_nothing_when_out_placement_is_none(self) -> None:
        """No outgoing placement mask at all emits nothing."""
        ctx = _base_ctx(vocal_out_placement=None)
        assert list(ProtectiveAnchorGenerator().generate(ctx)) == []

    def test_emits_nothing_when_out_placement_has_no_windows(self) -> None:
        """An empty (no-vocal) outgoing placement mask emits nothing."""
        ctx = _base_ctx(vocal_out_placement=VocalMask(windows=[]))
        assert list(ProtectiveAnchorGenerator().generate(ctx)) == []

    def test_emits_ladder_at_earliest_qualifying_protective_downbeat(self) -> None:
        """Every ladder rung is anchored at the earliest protective downbeat past the phrase."""
        ctx = _base_ctx(
            vocal_out_placement=VocalMask(windows=[(0.0, 30.0)]),
            protective_downbeats=(10.0, 20.0, 32.0, 35.0, 40.0),
            audio_end=45.0,
        )
        specs = list(ProtectiveAnchorGenerator().generate(ctx))

        assert {s.bars for s in specs} == {8, 4, 2, 1}
        # every rung anchors at the vocal-end downbeat; short rungs add a
        # trim-closing anchor near audio_end (asserted separately)
        assert all(
            any(s.anchor_s == 32.0 for s in specs if s.bars == bars) for bars in (8, 4, 2, 1)
        )
        # entry options mirror the energy ladder EXACTLY, so a protected anchor
        # can keep an aligned entry instead of forcing the natural one
        for bars in (8, 4, 2, 1):
            emitted = {s.entry_s for s in specs if s.bars == bars}
            assert emitted == {None, *_entry_options(ctx, bars)}
        assert all(s.ideal_bars == 8 for s in specs)

    def test_factory_chosen_entry_is_first_among_protective_entries(self) -> None:
        """Each protective rung leads with entry_s=None so beat alignment stays reachable."""
        ctx = _base_ctx(
            vocal_out_placement=VocalMask(windows=[(0.0, 30.0)]),
            protective_downbeats=(10.0, 20.0, 32.0, 35.0, 40.0),
            audio_end=45.0,
        )
        specs = list(ProtectiveAnchorGenerator().generate(ctx))

        for bars in (8, 4, 2, 1):
            entries = [s.entry_s for s in specs if s.bars == bars]
            # None (factory beat alignment) comes first: with equal penalties
            # the selector tie-breaks by emission order
            assert entries[0] is None
            assert len(entries) > 1

    def test_emits_trim_closing_anchor_for_short_rungs(self) -> None:
        """Short rungs also anchor near audio_end to close the audible-trim gap."""
        ctx = _base_ctx(
            vocal_out_placement=VocalMask(windows=[(0.0, 18.0)]),
            protective_downbeats=(10.0, 20.0, 32.0, 40.0, 42.0, 44.0),
            audio_end=45.0,
        )
        specs = list(ProtectiveAnchorGenerator().generate(ctx))

        # 120 BPM 4/4 -> a 1-bar (2s) rung's trim-closing target is 43.0; the
        # LAST qualifying downbeat closes the gap as tightly as possible
        one_bar_anchors = {s.anchor_s for s in specs if s.bars == 1}
        assert 44.0 in one_bar_anchors
        # the vocal-end anchor stays available too
        assert 20.0 in one_bar_anchors

    def test_falls_back_to_target_when_no_downbeat_qualifies(self) -> None:
        """No qualifying protective downbeat falls back to the (clamped) target itself."""
        ctx = _base_ctx(
            vocal_out_placement=VocalMask(windows=[(0.0, 30.0)]),
            protective_downbeats=(5.0, 10.0),
            audio_end=45.0,
        )
        specs = list(ProtectiveAnchorGenerator().generate(ctx))

        assert 30.0 in {s.anchor_s for s in specs}


class TestVocalOnsetEntryGenerator:
    """An entry that lands B's first vocal onset exactly at the overlap end."""

    def test_emits_nothing_when_in_placement_is_none(self) -> None:
        """No incoming placement mask at all emits nothing."""
        ctx = _base_ctx(vocal_in_placement=None)
        assert list(VocalOnsetEntryGenerator().generate(ctx)) == []

    def test_emits_nothing_when_in_placement_has_no_windows(self) -> None:
        """An empty (no-vocal) incoming placement mask emits nothing."""
        ctx = _base_ctx(vocal_in_placement=VocalMask(windows=[]))
        assert list(VocalOnsetEntryGenerator().generate(ctx)) == []

    def test_emits_nothing_when_placement_mask_is_saturated(self) -> None:
        """A near-continuous incoming vocal mask supplies no legal onset entry."""
        ctx = _base_ctx(vocal_in_placement=VocalMask(windows=[(0.0, 44.0)]))
        assert list(VocalOnsetEntryGenerator().generate(ctx)) == []

    def test_emits_onset_aligned_entry_at_the_ideal_rung(self) -> None:
        """The entry lands B's first onset exactly ``ideal_bars`` bars before the overlap end."""
        ctx = _base_ctx(vocal_in_placement=VocalMask(windows=[(20.0, 25.0)]))
        specs = list(VocalOnsetEntryGenerator().generate(ctx))

        assert len(specs) == 1
        (spec,) = specs
        assert spec.bars == 8
        assert spec.ideal_bars == 8
        assert spec.anchor_s is None
        assert spec.entry_s == 20.0 - 8 * (4 * 60.0 / 120.0)
        assert spec.source == "vocal-onset-entry"

    def test_emits_nothing_when_the_derived_entry_is_negative(self) -> None:
        """An onset too early in the buffer leaves no legal (non-negative) entry."""
        ctx = _base_ctx(vocal_in_placement=VocalMask(windows=[(5.0, 10.0)]))
        assert list(VocalOnsetEntryGenerator().generate(ctx)) == []

    def test_emits_nothing_when_the_derived_entry_falls_inside_another_window(self) -> None:
        """An onset-aligned entry landing inside a vocal window is not a legal cut."""
        ctx = _base_ctx(vocal_in_placement=VocalMask(windows=[(20.0, 25.0), (2.0, 5.0)]))
        assert list(VocalOnsetEntryGenerator().generate(ctx)) == []


class TestRescueAnchorGenerator:
    """The last-resort rescue rung: a modest (<=2-bar) late-anchored candidate."""

    def test_emits_only_rungs_of_two_bars_or_fewer(self) -> None:
        """The rescue ladder never proposes more than a 2-bar overlap."""
        ctx = _base_ctx(
            protective_downbeats=(20.0, 30.0, 39.0, 41.0),
            audio_end=45.0,
            vocal_out_placement=VocalMask(windows=[(0.0, 10.0)]),
        )
        specs = list(RescueAnchorGenerator().generate(ctx))

        assert {s.bars for s in specs} == {2, 1}
        assert all(s.source == "rescue-anchor" for s in specs)

    def test_anchor_lands_near_audio_end_minus_bars_times_bar_seconds(self) -> None:
        """Each rung's anchor snaps to the protective downbeat nearest its own late target."""
        ctx = _base_ctx(
            protective_downbeats=(20.0, 30.0, 39.0, 41.0),
            audio_end=45.0,
            vocal_out_placement=VocalMask(windows=[(0.0, 10.0)]),
        )
        specs = list(RescueAnchorGenerator().generate(ctx))

        bar_seconds = 2.0
        anchors_by_bars = {s.bars: s.anchor_s for s in specs}
        assert anchors_by_bars[2] == pytest.approx(45.0 - 2 * bar_seconds)
        assert anchors_by_bars[1] == pytest.approx(45.0 - 1 * bar_seconds)

    def test_anchor_never_falls_below_the_outgoing_vocal_end(self) -> None:
        """A late outgoing vocal floors every rung's target, so it is never truncated."""
        ctx = _base_ctx(
            protective_downbeats=(20.0, 30.0, 39.0, 41.0, 44.0),
            audio_end=45.0,
            vocal_out_placement=VocalMask(windows=[(0.0, 43.5)]),
        )
        specs = list(RescueAnchorGenerator().generate(ctx))

        for spec in specs:
            assert spec.anchor_s is not None
            assert spec.anchor_s >= 43.5 - 1e-9

    def test_not_part_of_default_generators(self) -> None:
        """The rescue generator is a planner-only fallback, never part of the default set."""
        assert RescueAnchorGenerator not in [type(g) for g in default_generators()]


def _segue(tail: float, head: float = 0.0, *, snapped: bool = False) -> SegueFacts:
    """Segue facts for a quiet tail and head, with the overlap capped at 15s."""
    return SegueFacts(
        quiet_tail=tail, quiet_head=head, snapped_out=snapped, overlap=min(tail + head, 15.0)
    )


def _segue_ctx(**overrides: Any) -> TransitionContext:
    """Build a quick fade context 25% apart (a 1-bar, 2s top rung) for the segue generator."""
    return _base_ctx(**{"tier": TransitionTier.QUICK_FADE, "bpm_diff_percent": 25.0, **overrides})


_SILENT = VocalMask(windows=[])
_SUNG = VocalMask(windows=[(0.0, 45.0)])


class TestSegueGenerator:
    """The segue steps down from the quiet material to the quick fade it replaces."""

    def test_steps_of_two_seconds_from_the_material_down_to_the_floor(self) -> None:
        """An unsnapped 9s tail + 1s head steps 10, 8, 6, 4, then the 2s floor."""
        specs = list(SegueGenerator().generate(_segue_ctx(segue=_segue(9.0, 1.0))))

        assert [spec.overlap_s for spec in specs] == pytest.approx([10.0, 8.0, 6.0, 4.0, 2.0])
        assert all(spec.style is TransitionStyle.SEGUE for spec in specs)
        assert all(spec.anchor_s == 45.0 and spec.entry_s is None for spec in specs)
        assert all(spec.ideal_overlap_s == pytest.approx(10.0) for spec in specs)

    def test_a_snapped_point_steps_two_bars_at_most_seven_times(self) -> None:
        """A snapped 15s tail steps 2 bars (4s) at a time and ends on the floor."""
        specs = list(SegueGenerator().generate(_segue_ctx(segue=_segue(15.0, snapped=True))))

        assert [spec.overlap_s for spec in specs] == pytest.approx([15.0, 11.0, 7.0, 3.0, 2.0])

    def test_never_more_than_seven_steps(self) -> None:
        """A 15s overlap in 2s steps is cut to six steps plus the floor."""
        specs = list(SegueGenerator().generate(_segue_ctx(segue=_segue(15.0))))

        assert len(specs) == 7
        assert specs[-1].overlap_s == pytest.approx(2.0)

    def test_the_floor_is_the_quick_fade_top_rung(self) -> None:
        """12% apart the quick fade is 4 bars (8s): no segue step goes shorter."""
        ctx = _segue_ctx(bpm_diff_percent=12.0, segue=_segue(9.0))

        assert [spec.overlap_s for spec in SegueGenerator().generate(ctx)] == pytest.approx(
            [9.0, 8.0]
        )

    def test_material_below_the_floor_emits_nothing(self) -> None:
        """A quiet tail shorter than the quick fade it would replace is no segue material."""
        ctx = _segue_ctx(bpm_diff_percent=12.0, segue=_segue(6.0))

        assert list(SegueGenerator().generate(ctx)) == []

    def test_without_segue_facts_nothing_is_emitted(self) -> None:
        """A context without RMS energy has no segue."""
        assert list(SegueGenerator().generate(_segue_ctx())) == []

    def test_a_blend_context_emits_only_when_asked(self) -> None:
        """A beatmatchable pair keeps its blend; the rescue pass asks for the segue anyway."""
        ctx = _base_ctx(tier=TransitionTier.FULL_BLEND, segue=_segue(9.0))

        assert list(SegueGenerator().generate(ctx)) == []
        assert list(SegueGenerator(allow_blend_context=True).generate(ctx))

    def test_a_kickless_side_rides_a_long_segue_over_loud_ends(self) -> None:
        """Loud ends with a kickless head and two instrumental decks get the full 15s."""
        ctx = _segue_ctx(
            segue=_segue(0.0),
            in_kickless=True,
            vocal_out_scoring=_SILENT,
            vocal_in_scoring=_SILENT,
        )

        specs = list(SegueGenerator().generate(ctx))

        assert specs[0].overlap_s == pytest.approx(15.0)
        assert specs[0].ideal_overlap_s == pytest.approx(15.0)

    def test_a_long_segue_keeps_the_quiet_material_as_a_step(self) -> None:
        """A kickless side with 8s of quiet material steps down from 15s and through 8s."""
        ctx = _segue_ctx(
            segue=_segue(6.0, 2.0),
            in_kickless=True,
            vocal_out_scoring=_SILENT,
            vocal_in_scoring=_SILENT,
        )

        specs = list(SegueGenerator().generate(ctx))

        assert [spec.overlap_s for spec in specs] == pytest.approx(
            [15.0, 13.0, 11.0, 9.0, 8.0, 7.0, 5.0, 2.0]
        )
        assert all(spec.ideal_overlap_s == pytest.approx(15.0) for spec in specs)

    @pytest.mark.parametrize(
        ("out_mask", "in_mask"), [(_SUNG, _SILENT), (_SILENT, _SUNG), (_SUNG, _SUNG)]
    )
    def test_a_singing_deck_never_rides_a_long_segue(
        self, out_mask: VocalMask, in_mask: VocalMask
    ) -> None:
        """Loud ends where either deck sings get no long segue, kickless or not."""
        ctx = _segue_ctx(
            segue=_segue(0.0),
            in_kickless=True,
            vocal_out_scoring=out_mask,
            vocal_in_scoring=in_mask,
        )

        assert list(SegueGenerator().generate(ctx)) == []

    def test_a_singing_deck_keeps_the_quiet_material_segue(self) -> None:
        """With one deck singing, a kickless side steps from its quiet material, not from 15s."""
        ctx = _segue_ctx(
            segue=_segue(6.0, 2.0),
            in_kickless=True,
            vocal_out_scoring=_SUNG,
            vocal_in_scoring=_SILENT,
        )

        specs = list(SegueGenerator().generate(ctx))

        assert specs[0].overlap_s == pytest.approx(8.0)
        assert specs[0].ideal_overlap_s == pytest.approx(8.0)

    def test_missing_vocal_data_counts_as_singing(self) -> None:
        """A deck without vocal data sings, so it never rides a long segue."""
        both_silent = _segue_ctx(
            segue=_segue(0.0),
            out_kickless=True,
            vocal_out_scoring=_SILENT,
            vocal_in_scoring=_SILENT,
        )
        out_unknown = _segue_ctx(segue=_segue(0.0), out_kickless=True, vocal_in_scoring=_SILENT)
        no_data = _segue_ctx(segue=_segue(0.0), out_kickless=True)

        assert list(SegueGenerator().generate(both_silent))
        assert list(SegueGenerator().generate(out_unknown)) == []
        assert list(SegueGenerator().generate(no_data)) == []

    def test_saturated_vocals_on_both_decks_emit_nothing(self) -> None:
        """When the vocal guard abstains, no segue is offered, also not in the rescue pass."""
        ctx = _segue_ctx(segue=_segue(9.0), vocal_collision_reliable=False)

        assert list(SegueGenerator().generate(ctx)) == []
        assert list(SegueGenerator(allow_blend_context=True).generate(ctx)) == []

    def test_loud_kicked_ends_emit_nothing(self) -> None:
        """Without quiet material and with a kick on both sides there is no segue."""
        ctx = _segue_ctx(segue=_segue(0.0), vocal_out_scoring=_SILENT, vocal_in_scoring=_SILENT)

        assert list(SegueGenerator().generate(ctx)) == []


_DOWNBEATS = (35.0, 37.0, 39.0, 41.0, 43.0, 45.0)


class TestDressedGenerators:
    """A pair that can't be beatmatched gets a filter out and an echo out at its energy anchor."""

    @pytest.mark.parametrize("tier", [TransitionTier.FULL_BLEND, TransitionTier.TEMPO_BLEND])
    def test_a_beatmatchable_pair_gets_none(self, tier: TransitionTier) -> None:
        """A blend tier keeps its blend: neither dressed style is emitted."""
        ctx = _base_ctx(tier=tier, protective_downbeats=_DOWNBEATS)

        assert list(FilterOutGenerator().generate(ctx)) == []
        assert list(EchoOutGenerator().generate(ctx)) == []

    def test_a_filter_out_runs_four_then_two_bars_where_a_cut_ends(self) -> None:
        """Each rung ends on the downbeat nearest the energy anchor and nearest the audible end."""
        ctx = _base_ctx(
            tier=TransitionTier.QUICK_FADE, default_anchor=40.2, protective_downbeats=_DOWNBEATS
        )

        specs = list(FilterOutGenerator().generate(ctx))

        # the cut's own anchor also tries the explicit entry options (here only 0.0)
        shape = [(41.0, None), (45.0, None), (45.0, 0.0)]
        assert [(s.bars, s.anchor_s, s.entry_s) for s in specs] == [
            *((4, anchor, entry) for anchor, entry in shape),
            *((2, anchor, entry) for anchor, entry in shape),
        ]
        assert all(spec.ideal_bars == 4 for spec in specs)
        assert all(spec.style is TransitionStyle.FILTER_OUT for spec in specs)
        assert all(spec.source == "filter-out" for spec in specs)

    def test_a_cross_meter_filter_out_stays_as_short_as_the_cut(self) -> None:
        """Two meters share no bar grid, so the filter out keeps to the cut's 2 bars."""
        ctx = _base_ctx(
            tier=TransitionTier.QUICK_FADE, cross_meter=True, protective_downbeats=_DOWNBEATS
        )

        specs = list(FilterOutGenerator().generate(ctx))

        assert {(spec.bars, spec.ideal_bars) for spec in specs} == {(2, 2)}

    def test_an_echo_out_ends_where_a_cut_ends(self) -> None:
        """The echo ends on the downbeat nearest the energy anchor and nearest the audible end."""
        ctx = _base_ctx(
            tier=TransitionTier.QUICK_FADE, default_anchor=38.4, protective_downbeats=_DOWNBEATS
        )

        specs = list(EchoOutGenerator().generate(ctx))

        assert [(s.bars, s.ideal_bars, s.anchor_s, s.entry_s) for s in specs] == [
            (1, 1, 39.0, None),
            (1, 1, 45.0, None),
        ]
        assert all(spec.style is TransitionStyle.ECHO_OUT for spec in specs)
        assert all(spec.source == "echo-out" for spec in specs)

    def test_both_also_end_past_the_last_outgoing_vocal(self) -> None:
        """A filter out ends on the first downbeat after the vocal, an echo cuts after it."""
        ctx = _base_ctx(
            tier=TransitionTier.QUICK_FADE,
            default_anchor=38.4,
            protective_downbeats=_DOWNBEATS,
            vocal_out_placement=VocalMask(windows=[(10.0, 35.5)]),
        )

        filter_anchors = {spec.anchor_s for spec in FilterOutGenerator().generate(ctx)}
        echo_anchors = [spec.anchor_s for spec in EchoOutGenerator().generate(ctx)]

        assert filter_anchors == {39.0, 37.0, 45.0}
        # the 2s echo has to end 2s past the vocal for its cut to clear it
        assert echo_anchors == [39.0, 45.0]


class TestDefaultGenerators:
    """The standard generator set and its preference order."""

    def test_default_generators_preference_order(self) -> None:
        """
        Generators run best-first.

        Order: energy ladder, coda anchor, protective anchor, onset entry,
        segue, trim closing, filter out, echo out.
        """
        names = [g.name for g in default_generators()]
        assert names == [
            "energy-ladder",
            "coda-anchor",
            "protective-anchor",
            "vocal-onset-entry",
            "segue",
            "trim-closing-anchor",
            "filter-out",
            "echo-out",
        ]
