"""
Smart Fades - candidate scoring policies.

Each ``Policy`` independently judges one built ``Candidate`` against the
shared ``TransitionContext``, returning a ``Verdict``: either an outright
rejection (the candidate is disqualified) or a soft penalty folded into
ranking against other surviving candidates. Keeping each rule its own class lets selection
compose/reorder/disable them without touching the scoring math itself.
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass

from music_assistant.controllers.streams.smart_fades.bands import has_drum_pulse
from music_assistant.controllers.streams.smart_fades.helpers import CLASH_AFFINITY, camelot_affinity
from music_assistant.controllers.streams.smart_fades.models import (
    DRESSED_STYLES,
    BandProfile,
    TransitionPlan,
    TransitionStyle,
    TransitionTier,
)
from music_assistant.controllers.streams.smart_fades.vocal import (
    COLLISION_SECONDS_LIMIT,
    SHORT_FADE_SECONDS,
    WEIGHTED_COLLISION_LIMIT,
)

from .candidates import (
    RUNG_LADDER,
    Candidate,
    VocalOnsetEntryGenerator,
    _choose_fadeout_curve,
    _covered_seconds,
)
from .context import _LOW_ANCHOR_BAR_FRACTION, TransitionContext

# Ambition ordering of the transition tiers, most ambitious first
_TIER_ORDER: tuple[TransitionTier, ...] = (
    TransitionTier.FULL_BLEND,
    TransitionTier.TEMPO_BLEND,
    TransitionTier.QUICK_FADE,
)

# A step down the blend ladder costs 10 points. A couple of loud, clashing
# bars can outweigh that step, while a brief pickup still fits in the fade.
_BLEND_CLASH_BARS = 4
_BLEND_PENALTY_PER_BAR = 6.0
# Allow two bars for a pickup or a tail, but require one consistent drum
# part across the rest of the phrase. Fractions are of each bar's power.
PHRASE_BARS = 8
_DRUM_BARS = 6
DRUM_BASS_FRACTION = 0.75
_DRUM_HIGH_FRACTION = 0.005
PROMINENT_MID_FRACTION = 0.25
_SEGUE_CLASH_BARS = 2
_SEGUE_PENALTY_PER_BAR = 4.0
_FILTER_CLASH_BARS = 0.5
_FILTER_PENALTY_PER_BAR = 8.0
_TRIM_GRACE_S = 1.0
_TRIM_PENALTY_PER_SECOND = 4.0
_VOCAL_PENALTY_PER_SECOND = 6.0
_SKIPPED_VOCAL_PENALTY_PER_SECOND = 2 * _VOCAL_PENALTY_PER_SECOND
VOCAL_PICKUP_SECONDS = 0.5


@dataclass(frozen=True, slots=True)
class Verdict:
    """One policy's judgment on a candidate: a rejection, or an accept with an optional penalty."""

    penalty: float = 0.0
    rejected: bool = False
    reason: str = ""

    @classmethod
    def reject(cls, reason: str) -> Verdict:
        """Disqualify a candidate outright, with a human-readable reason."""
        return cls(rejected=True, reason=reason)

    @classmethod
    def ok(cls, penalty: float = 0.0, reason: str = "") -> Verdict:
        """Accept a candidate, optionally carrying a soft penalty."""
        return cls(penalty=penalty, reason=reason)


class Policy(ABC):
    """One independent scoring rule applied to a built candidate."""

    @abstractmethod
    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Judge one candidate against the shared per-transition context."""


class IncomingWindowPolicy(Policy):
    """Keep the rendered overlap in sync with the scored vocals, downbeats and EQ."""

    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Reject timings that the renderer would have to shorten after selection."""
        plan = candidate.plan
        end = (plan.fadein_trim_start or 0.0) + plan.crossfade_duration
        if end > ctx.incoming_limit:
            return Verdict.reject("entry and overlap exceed the incoming window")
        return Verdict.ok()


class VocalCollisionPolicy(Policy):
    """Reject or penalize simultaneous outgoing/incoming vocal overlap inside the crossfade."""

    collision_seconds_limit: float = COLLISION_SECONDS_LIMIT
    weighted_collision_limit: float = WEIGHTED_COLLISION_LIMIT
    weighted_penalty_scale: float = 20.0

    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Judge one candidate against the shared per-transition context."""
        if ctx.vocal_out_scoring is None or ctx.vocal_in_scoring is None:
            return Verdict.ok()
        if not ctx.vocal_collision_reliable:
            # saturated masks on both decks leave nothing to discriminate on
            return Verdict.ok()
        metrics = candidate.metrics
        if (
            metrics.collision_seconds >= self.collision_seconds_limit
            or metrics.weighted_collision_seconds >= self.weighted_collision_limit
        ):
            return Verdict.reject("vocal collision exceeds the guard limit")
        # quadratic in the normalized residue: overlap is a threshold percept,
        # so near-inaudible low-gain residue stays cheap while the cost climbs
        # steeply toward the rejection boundary
        normalized = metrics.weighted_collision_seconds / self.weighted_collision_limit
        return Verdict.ok(normalized**2 * self.weighted_penalty_scale)


class RhythmClashPolicy(Policy):
    """Reject or penalize a segue or a dressed transition that plays both decks' kicks together."""

    clash_bars_limit: float = 2.0
    penalty_scale: float = 20.0

    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Judge one candidate against the shared per-transition context."""
        # a blend beatmatches its kicks, and a cut keeps the quick fade it always was: a
        # clashing cut gives way to a dressed transition at selection instead
        style = candidate.plan.style
        if style is not TransitionStyle.SEGUE and style not in DRESSED_STYLES:
            return Verdict.ok()
        if ctx.kick_out is None or ctx.kick_in is None:
            return Verdict.ok()
        clash = candidate.metrics.rhythm_clash_bars
        if clash > self.clash_bars_limit:
            return Verdict.reject("kick clash exceeds the guard limit")
        return Verdict.ok((clash / self.clash_bars_limit) ** 2 * self.penalty_scale)


class VocalTruncationPolicy(Policy):
    """Reject a candidate that cuts off an audible outgoing vocal phrase."""

    # An audible outgoing phrase cut by more than this many seconds reads as a
    # truncation rather than an inaudible tail sliver
    max_truncated_vocal: float = 0.25

    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Judge one candidate against the shared per-transition context."""
        if ctx.vocal_out_scoring is None:
            return Verdict.ok()
        # truncation = audible vocal BEYOND the candidate's anchor (cut off by the
        # trim), not vocal inside the fade - a phrase riding the fade is normal; an
        # echo out stops the phrase at its cut
        anchor = candidate.plan.outgoing_end
        truncated = _covered_seconds(ctx.vocal_out_scoring.windows, anchor, ctx.audio_end)
        if truncated > self.max_truncated_vocal:
            return Verdict.reject("truncates an audible outgoing vocal phrase")
        return Verdict.ok()


class AudibleTrimPolicy(Policy):
    """Reject a short fade that trims more audible outgoing material than it spans, else penalize."""

    short_fade_seconds: float = SHORT_FADE_SECONDS
    trim_penalty_per_second: float = 1.0

    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Judge one candidate against the shared per-transition context."""
        plan = candidate.plan
        trim = candidate.metrics.audible_outgoing_trim
        # missing vocal data must never disable this guard: a stale
        # pre-vocal-analysis row would otherwise ship a huge, unprotected cut
        if plan.crossfade_duration <= self.short_fade_seconds and trim > plan.crossfade_duration:
            return Verdict.reject("audible trim exceeds a short fade's own duration")
        return Verdict.ok(trim * self.trim_penalty_per_second)


class DeadAirPolicy(Policy):
    """Penalize a handover that strands the listener in silence before B's groove entry."""

    grace_seconds: float = 4.0
    dead_air_penalty_per_second: float = 1.0
    # pre-fade outgoing level (relative to its own track peak) below which the
    # outgoing is already a whisper and a slow incoming intro is welcome
    hot_outgoing_floor: float = 0.178  # -15 dB
    lookback_seconds: float = 8.0

    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Judge one candidate against the shared per-transition context."""
        plan = candidate.plan
        gap = (
            ctx.natural_entry
            - (plan.fadein_trim_start or 0.0)
            - plan.crossfade_duration
            - self.grace_seconds
        )
        if gap <= 0.0 or not self._outgoing_is_hot(plan, ctx):
            return Verdict.ok()
        return Verdict.ok(gap * self.dead_air_penalty_per_second)

    def _outgoing_is_hot(self, plan: TransitionPlan, ctx: TransitionContext) -> bool:
        """Whether the outgoing still plays at level just before the candidate's fade."""
        analysis = ctx.outgoing.analysis
        rms = analysis.rms_energy
        duration = analysis.duration
        if rms is None or len(rms) == 0 or not duration:
            # without energy data the gate cannot clear the penalty; dead air
            # after an unknown outgoing is worse than a trimmed intro
            return True
        peak = max(rms)
        if peak <= 0.0:
            return False
        bin_seconds = duration / len(rms)
        # sample the source RMS over the last lookback window ending at the cut
        # anchor; the stored energy is unfaded, so this reads the outgoing's own
        # level right before the cut with no crossfade-ramp or tempo-stretch mixed in
        anchor = ctx.buffer_offset + plan.fade_out_window
        low = max(0, int((anchor - self.lookback_seconds) / bin_seconds))
        high = max(low + 1, min(len(rms), int(anchor / bin_seconds)))
        window = rms[low:high]
        return sum(window) / len(window) >= peak * self.hot_outgoing_floor


class OverlapPreferencePolicy(Policy):
    """Prefer the context's preferred style, the longest overlap and the context's chosen tier."""

    rung_penalty_per_step: float = 10.0
    tier_penalty_per_step: float = 15.0
    # per halving of a segue's overlap below its longest step
    segue_halving_penalty: float = 4.0
    # a candidate of another style than the context prefers
    style_penalty: float = 15.0

    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Judge one candidate against the shared per-transition context."""
        spec = candidate.spec
        if candidate.plan.style is TransitionStyle.SEGUE:
            assert spec.ideal_overlap_s is not None  # every segue spec carries its longest step
            penalty = self.segue_halving_penalty * math.log2(
                spec.ideal_overlap_s / candidate.plan.crossfade_duration
            )
            if ctx.preferred_style is TransitionStyle.BLEND:
                penalty += self.style_penalty
            return Verdict.ok(penalty)
        rung_gap = RUNG_LADDER.index(spec.bars) - RUNG_LADDER.index(candidate.ideal_bars)
        tier_steps = max(0, _TIER_ORDER.index(spec.tier) - _TIER_ORDER.index(ctx.tier))
        penalty = self.rung_penalty_per_step * rung_gap
        penalty += self.tier_penalty_per_step * tier_steps
        if ctx.preferred_style is TransitionStyle.SEGUE:
            penalty += self.style_penalty
        return Verdict.ok(penalty)


class AnchorAlignmentPolicy(Policy):
    """Prefer downbeat-anchored fades and groove-aligned incoming entries."""

    downbeat_penalty: float = 4.0
    entry_misalignment_penalty: float = 2.0

    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Judge one candidate against the shared per-transition context."""
        if candidate.plan.style is TransitionStyle.SEGUE:
            return Verdict.ok()  # an unsynced segue doesn't pretend beat alignment
        penalty = 0.0
        if not candidate.metrics.anchor_on_downbeat:
            penalty += self.downbeat_penalty
        spec = candidate.spec
        # a generator-pinned entry counts as groove-aligned only when the
        # generator itself already lands it on the vocal onset
        if spec.entry_s is not None and spec.source != VocalOnsetEntryGenerator.name:
            penalty += self.entry_misalignment_penalty
        return Verdict.ok(penalty)


def default_policies() -> tuple[Policy, ...]:
    """Return the standard policy set applied to every candidate, in evaluation order."""
    return (
        IncomingWindowPolicy(),
        VocalCollisionPolicy(),
        RhythmClashPolicy(),
        VocalTruncationPolicy(),
        AudibleTrimPolicy(),
        DeadAirPolicy(),
        OverlapPreferencePolicy(),
        AnchorAlignmentPolicy(),
    )


def aligned_blend_bars(
    ctx: TransitionContext, plan: TransitionPlan, bar: float
) -> list[tuple[BandProfile, slice]]:
    """Locate the eight bars on both grids in playback time, or return no match."""
    import numpy as np  # noqa: PLC0415

    ratio = plan.tempo_plan.steps[-1][1] if plan.tempo_plan else 1.0
    start = ctx.buffer_offset + plan.outgoing_end - plan.crossfade_duration * ratio
    tolerance = (60.0 / max(ctx.outgoing.bpm * ratio, ctx.incoming.bpm)) / 8
    offsets = np.arange(PHRASE_BARS) * bar
    outgoing_grid = None
    spans = []
    for profile, position, speed in (
        (ctx.outgoing_profile, start, ratio),
        (ctx.incoming_profile, plan.fadein_trim_start or 0.0, 1.0),
    ):
        if profile is None:
            return []
        first = profile.bar_starts.searchsorted(position - tolerance * speed)
        span = slice(first, first + PHRASE_BARS)
        starts = (profile.bar_starts[span] - position) / speed
        if (
            len(starts) != PHRASE_BARS
            or np.any(np.abs(starts - offsets) > tolerance)
            or (outgoing_grid is not None and np.any(np.abs(starts - outgoing_grid) > tolerance))
        ):
            return []
        outgoing_grid = starts
        spans.append((profile, span))
    return spans


def _drum_blend(candidate: Candidate, ctx: TransitionContext, ratio: float) -> bool:
    """Check for a steady drum part before shortening a mix for key alone."""
    plan = candidate.plan
    cue = plan.fadein_trim_start or 0.0
    duration = plan.crossfade_duration
    bar = ctx.incoming.beats_per_bar * 60.0 / ctx.incoming.bpm
    if (
        candidate.spec.bars != PHRASE_BARS
        or ctx.cross_meter
        or not ctx.vocal_collision_reliable
        or not ctx.vocal_in_scoring
        or not ctx.vocal_out_scoring
        or candidate.metrics.collision_seconds
        or abs(duration - PHRASE_BARS * bar) > bar / 2
        or _covered_seconds(ctx.vocal_in_scoring.windows, cue, cue + duration)
    ):
        return False
    spans = aligned_blend_bars(ctx, plan, bar)
    if not spans:
        return False
    start = plan.outgoing_end - duration * ratio
    drums = []
    ends = (ctx.buffer_offset + plan.outgoing_end, cue + duration)
    for (profile, span), end in zip(spans, ends, strict=True):
        power = profile.total_power[span]
        low = profile.bar_power["low"][span]
        active = profile.active[span]
        # Allow a closing accent as the next song fades in. After the
        # first bar hold the mids to half the usual limit on both decks.
        # A short last bar or an extended fade can expose the next phrase.
        rest = slice(span.start + 1, profile.bar_starts.searchsorted(end))
        mid = profile.bar_power["mid"]
        if (active[0] and mid[span.start] >= PROMINENT_MID_FRACTION * power[0]) or (
            profile.active[rest]
            & (mid[rest] >= PROMINENT_MID_FRACTION / 2 * profile.total_power[rest])
        ).any():
            return False
        kicks = active & (low > 0) & (low >= _LOW_ANCHOR_BAR_FRACTION * profile.reference["low"])
        if kicks.sum() < _DRUM_BARS:
            return False
        hats = profile.bar_power["high"][span] >= _DRUM_HIGH_FRACTION * power
        drums.append((kicks & hats & (low >= DRUM_BASS_FRACTION * power)).sum() >= _DRUM_BARS)

    outro, intro = drums
    if intro and has_drum_pulse(
        ctx.incoming.analysis, cue, cue + duration, 60.0 / ctx.incoming.bpm
    ):
        return True
    return (
        bool(outro)
        and not _covered_seconds(ctx.vocal_out_scoring.windows, start, plan.outgoing_end)
        and has_drum_pulse(
            ctx.outgoing.analysis,
            ctx.buffer_offset + start,
            ctx.buffer_offset + plan.outgoing_end,
            60.0 / ctx.outgoing.bpm,
        )
    )


def overlap_penalty(candidate: Candidate, ctx: TransitionContext, rise: float) -> float:
    """Weigh lost phrases and crowded overlaps against length within the winning style."""
    plan = candidate.plan
    if ctx.segue is None or plan.style is TransitionStyle.ECHO_OUT:
        return 0.0
    duration = plan.crossfade_duration
    entry = plan.fadein_trim_start or 0.0
    ratio = plan.tempo_plan.steps[-1][1] if plan.tempo_plan else 1.0
    trim = candidate.metrics.audible_outgoing_trim - ctx.segue.quiet_tail
    penalty = 0.0
    if plan.style in (TransitionStyle.BLEND, TransitionStyle.SEGUE):
        outgoing, incoming = ctx.outgoing.analysis, ctx.incoming.analysis
        affinity = camelot_affinity(outgoing.key, outgoing.mode, incoming.key, incoming.mode)
        if affinity == CLASH_AFFINITY:
            tail = max(0.0, -trim)
            head = max(0.0, ctx.segue.quiet_head - entry)
            bar = ctx.outgoing.beats_per_bar * 60.0 / ctx.outgoing.bpm
            loud_bars = ((duration - head) * ratio - tail) / bar
            if plan.style is TransitionStyle.SEGUE:
                return _SEGUE_PENALTY_PER_BAR * max(0.0, loud_bars - _SEGUE_CLASH_BARS)
            if loud_bars > _BLEND_CLASH_BARS and not _drum_blend(candidate, ctx, ratio):
                penalty = _BLEND_PENALTY_PER_BAR * (loud_bars - _BLEND_CLASH_BARS)
    elif plan.style is TransitionStyle.FILTER_OUT:
        penalty = _FILTER_PENALTY_PER_BAR * max(
            0.0, candidate.metrics.rhythm_clash_bars - _FILTER_CLASH_BARS
        )
    if plan.style is TransitionStyle.SEGUE:
        return 0.0
    # A clash and a vocal at low gain can be the same phrase. Count missing
    # music separately so a shared trim cannot hide a difference in the mix.
    if ctx.vocal_collision_reliable:
        penalty = max(penalty, _vocal_penalty(plan, ctx, ratio, entry, rise))
        penalty += _SKIPPED_VOCAL_PENALTY_PER_SECOND * skipped_opening_vocals(ctx, 0.0, entry)
    if plan.style in (TransitionStyle.BLEND, TransitionStyle.CUT):
        penalty += _TRIM_PENALTY_PER_SECOND * max(0.0, trim - _TRIM_GRACE_S)
    return penalty


def skipped_opening_vocals(ctx: TransitionContext, start: float, cue: float) -> float:
    """Count skipped vocal seconds in phrases that reach beyond the quiet intro."""
    assert ctx.segue is not None
    quiet = ctx.segue.quiet_head
    if cue <= quiet or not ctx.vocal_in_scoring:
        return 0.0
    phrases = (run for run in ctx.vocal_in_scoring.windows if run[1] > quiet)
    return _covered_seconds(phrases, start, cue)


def _vocal_penalty(
    plan: TransitionPlan, ctx: TransitionContext, ratio: float, entry: float, rise: float
) -> float:
    """Count low-gain vocals only while the other track can mask them."""
    assert ctx.segue is not None
    duration = plan.crossfade_duration
    end = plan.outgoing_end
    # Equal power puts the incoming first third and outgoing last third below
    # half gain. The outgoing deck crosses its source bins at the matched tempo.
    masked = 0.0
    if ctx.vocal_out_scoring and _choose_fadeout_curve(ctx, plan) != "nofade":
        span = min(duration / 3, max(0.0, entry + duration - rise))
        masked += _covered_seconds(ctx.vocal_out_scoring.windows, end - span * ratio, end) / ratio
    if ctx.vocal_in_scoring:
        until = entry + duration / 3
        if ctx.mix_out_anchor is not None:
            until = min(until, entry + duration - (end - ctx.mix_out_anchor) / ratio)
        masked += _covered_seconds(
            ctx.vocal_in_scoring.windows, max(ctx.segue.quiet_head, entry), until
        )
    return _VOCAL_PENALTY_PER_SECOND * max(0.0, masked - VOCAL_PICKUP_SECONDS)
