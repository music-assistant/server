"""
Smart Fades - candidate selection.

A ``CandidateSelector`` scores every built candidate against the full policy
set, folding each policy's ``Verdict`` into one ``ScoredCandidate`` scoreboard
entry, then picks the lowest-penalty, non-rejected survivor; a segue only when
it lasts at least as long as the best other survivor, and a dressed transition
only in place of a winning cut that stacks the decks' kicks for more than a
beat, or when nothing else survives. The overlap preference then compares
only timings in the winning style and tier. Every policy runs
on every candidate - no short-circuit on the first rejection - so the debug
log always shows the complete scoreboard, not just whichever rule fired first.
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from statistics import fmean

from music_assistant.constants import VERBOSE_LOG_LEVEL
from music_assistant.controllers.streams.smart_fades.bands import window_duty, window_fraction
from music_assistant.controllers.streams.smart_fades.helpers import (
    MIX_OUT_ENERGY_FRACTION,
    detect_rise_point,
    sustained_energy_floor,
)
from music_assistant.controllers.streams.smart_fades.models import (
    BAND_RMS_BANDS,
    DRESSED_STYLES,
    BandProfile,
    TransitionPlan,
    TransitionStyle,
)
from music_assistant.controllers.streams.smart_fades.vocal import SHORT_FADE_SECONDS

from .candidates import Candidate, CandidateFactory, _both_decks_kick, _covered_seconds, _quiet_over
from .context import TransitionContext
from .policies import (
    VOCAL_PICKUP_SECONDS,
    Policy,
    Verdict,
    VocalTruncationPolicy,
    overlap_penalty,
    skipped_opening_vocals,
)

# A winning cut gives way to a dressed transition once both decks' kicks overlap, weighted
# by the fade's gain, for more than this many outgoing beats
_DRESSING_CLASH_BEATS: float = 1.0

# A ringing note can carry the intro. Treat a whole bar below -12 dB
# relative to the track's sustained level as a pause.
_PAUSE_FRACTION = 10 ** (-12 / 20)

# An eight-bar exception to the key clash penalty needs a bass-led rhythm
# on both decks, a clear drum part in every bar and no prominent lead.
_BASS_LED_FRACTION = 0.5
_DRUM_BASS_FRACTION = 0.75
_PROMINENT_MID_FRACTION = 0.25


@dataclass(frozen=True, slots=True)
class ScoredCandidate:
    """One candidate's full scoreboard entry: every policy's verdict and its resulting rank."""

    candidate: Candidate
    total_penalty: float
    verdicts: tuple[Verdict, ...]
    rejected: bool
    # the clashing cut a dressed winner replaced
    replaced_cut: Candidate | None = None


class CandidateSelector:
    """Scores every candidate against a fixed policy set and picks the best survivor."""

    def __init__(
        self,
        policies: Sequence[Policy],
        logger: logging.Logger,
        *,
        lone_replacement_wins: bool = True,
    ) -> None:
        """
        Initialize the selector with the policy set to score every candidate against.

        :param policies: The policies every candidate is judged by, in evaluation order.
        :param logger: Logger for the scoreboard and the selection.
        :param lone_replacement_wins: Let a segue or a dressed transition win when no
            blend or cut survives; False for a pass that a rescue pass follows, which then
            weighs them.
        """
        self._policies = tuple(policies)
        self._logger = logger
        self._lone_replacement_wins = lone_replacement_wins

    def select(
        self, candidates: Sequence[Candidate], ctx: TransitionContext
    ) -> ScoredCandidate | None:
        """
        Score every candidate and choose a survivor, or return None when none may ship.

        None means every candidate was rejected, or no blend or cut survived a selector
        that doesn't let a lone segue or dressed transition win. A segue never replaces a surviving blend,
        and replaces a cut only when it lasts at least as long, so it never shortens
        the transition that would ship without it. A dressed transition replaces a
        winning cut that stacks the decks' kicks for more than one outgoing beat, never
        a cut within that, a blend or a segue, and wins on its own only where nothing
        else survives; the best one of the style that suits the pair wins, else the best
        of the other style. A crowded overlap can give way to a clearer timing of
        that same transition. Ties keep the original winner.

        :param candidates: Built candidates to score, in generator-declared order.
        :param ctx: The shared per-transition facts every policy judges against.
        """
        scored = [self._score(candidate, ctx) for candidate in candidates]
        survivors = [entry for entry in scored if not entry.rejected]
        if not survivors:
            # the planner logs which fallback actually ships after this pass
            self._logger.debug(
                "all %d candidates rejected (%s)",
                len(scored),
                _rejection_reasons(scored),
            )
            return None
        dressed = [e for e in survivors if e.candidate.plan.style in DRESSED_STYLES]
        survivors = [e for e in survivors if e.candidate.plan.style not in DRESSED_STYLES]
        others = [e for e in survivors if e.candidate.plan.style is not TransitionStyle.SEGUE]
        replaced = min(others, key=lambda entry: entry.total_penalty) if others else None
        if replaced is None:
            if not self._lone_replacement_wins:
                self._logger.debug(
                    "no blend or cut survives (segues=%d dressed=%d of %d candidates; "
                    "rejected: %s); none wins on its own",
                    len(survivors),
                    len(dressed),
                    len(scored),
                    _rejection_reasons(scored),
                )
                return None
            # nothing but segues and dressed transitions survives
            survivors = survivors or _suited(dressed, ctx)
        elif any(entry.candidate.plan.style is TransitionStyle.BLEND for entry in others):
            # a beatmatchable pair keeps its blend
            survivors = others
        else:
            survivors = [
                entry
                for entry in survivors
                if entry.candidate.plan.style is not TransitionStyle.SEGUE
                or entry.candidate.plan.crossfade_duration
                >= replaced.candidate.plan.crossfade_duration
            ]
        winner = min(survivors, key=lambda entry: entry.total_penalty)
        if (
            dressed
            and winner.candidate.plan.style is TransitionStyle.CUT
            and winner.candidate.metrics.rhythm_clash_bars * ctx.outgoing.beats_per_bar
            > _DRESSING_CLASH_BEATS
        ):
            survivors = _suited(dressed, ctx)
            dressed_winner = min(survivors, key=lambda entry: entry.total_penalty)
            winner = replace(dressed_winner, replaced_cut=winner.candidate)
        if self._logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            ranked = sorted(survivors, key=lambda entry: entry.total_penalty)
            runner_up = ranked[1] if len(ranked) > 1 else None
            self._logger.log(
                VERBOSE_LOG_LEVEL,
                "selection: scored=%d survivors=%d initial winner source=%s style=%s tier=%s bars=%d "
                "total=%.2f runner_up=%s runner_up_total=%s",
                len(scored),
                len(survivors),
                winner.candidate.spec.source,
                winner.candidate.plan.style,
                winner.candidate.spec.tier,
                winner.candidate.spec.bars,
                winner.total_penalty,
                runner_up.candidate.spec.source if runner_up is not None else None,
                runner_up.total_penalty if runner_up is not None else None,
            )
        return self._choose_overlap(winner, survivors, ctx)

    def _choose_overlap(
        self, winner: ScoredCandidate, survivors: list[ScoredCandidate], ctx: TransitionContext
    ) -> ScoredCandidate:
        """Prefer a clearer handover when it outweighs the original length advantage."""
        original = winner.candidate
        if ctx.segue is None:
            return winner
        pickup = self._opening_pickup(original, ctx)
        if pickup is not None:
            survivors = [*survivors, pickup]
        elif len(survivors) == 1:
            return winner
        # A later rise can only reduce the penalty. Skip smoothing the whole
        # track when even an immediate start would leave the winner alone.
        if not overlap_penalty(original, ctx, rise=0.0):
            return winner
        # A ramp with no beat to match can still be rebuilt with different timings.
        if original.plan.tempo_plan and not _both_decks_kick(ctx, original.plan):
            return winner
        incoming = ctx.incoming
        rise = detect_rise_point(
            incoming.analysis.rms_energy,
            incoming.analysis.duration,
            incoming.bpm,
            MIX_OUT_ENERGY_FRACTION,
            incoming.beats_per_bar,
        )
        penalty = overlap_penalty(original, ctx, rise)
        if not penalty:
            return winner
        entry = ctx.natural_entry
        if not entry and original.plan.style is TransitionStyle.SEGUE:
            # Without a groove, keep the outgoing track until the intro builds
            # or its quiet part fits before the midpoint of the fade.
            entry = 2 * ctx.segue.quiet_head
        entry = min(rise, entry)
        if ctx.natural_entry and original.plan.style is TransitionStyle.SEGUE:
            # The outgoing song needs to carry the intro before its own quiet tail.
            entry += ctx.segue.quiet_tail
        best = winner
        best_cost = winner.total_penalty + penalty
        for other in survivors:
            if other.candidate is original or other.total_penalty >= best_cost:
                continue
            arrival, required_entry = rise, entry
            if other is pickup and _line_carries_entry(other.candidate.plan, ctx):
                # The singing can arrive before the first full groove.
                arrival = min(rise, other.candidate.plan.crossfade_duration)
                required_entry = min(entry, arrival)
            if not _comparable_overlap(original, other.candidate, ctx, required_entry):
                continue
            cost = other.total_penalty + overlap_penalty(other.candidate, ctx, rise)
            if cost < best_cost and _supports_handover(
                original.plan, other.candidate.plan, ctx, arrival
            ):
                best, best_cost = other, cost
        if best is winner or _keep_instrumental_overlap(original, best.candidate, ctx, rise):
            return winner
        self._logger.log(
            VERBOSE_LOG_LEVEL,
            "overlap: source=%s duration %.2f -> %.2f entry %.2f -> %.2f "
            "end %.2f -> %.2f adjusted total %.2f -> %.2f",
            best.candidate.spec.source,
            original.plan.crossfade_duration,
            best.candidate.plan.crossfade_duration,
            original.plan.fadein_trim_start or 0.0,
            best.candidate.plan.fadein_trim_start or 0.0,
            original.plan.outgoing_end,
            best.candidate.plan.outgoing_end,
            winner.total_penalty + penalty,
            best_cost,
        )
        return replace(best, replaced_cut=winner.replaced_cut)

    def _opening_pickup(
        self, original: Candidate, ctx: TransitionContext
    ) -> ScoredCandidate | None:
        """Try the uncut opening at the winning cue when a downbeat skips a sung line."""
        plan = original.plan
        cue = plan.fadein_trim_start or 0.0
        if (
            plan.style not in (TransitionStyle.CUT, TransitionStyle.FILTER_OUT)
            or cue <= VOCAL_PICKUP_SECONDS
            or not ctx.vocal_collision_reliable
            or not ctx.vocal_in_scoring
            or not ctx.vocal_out_scoring
            or ctx.kick_in is None
            or ctx.kick_out is None
            or skipped_opening_vocals(ctx, 0.0, cue) <= VOCAL_PICKUP_SECONDS
        ):
            return None
        # A phrase lost entirely under the first, low-gain third of the
        # fade would still be inaudible after moving the cue.
        audible = plan.crossfade_duration / 3
        if not any(
            start < cue and end - max(start, audible) > VOCAL_PICKUP_SECONDS
            for start, end in ctx.vocal_in_scoring.windows
        ):
            return None
        candidate = CandidateFactory(ctx, self._logger).build(replace(original.spec, entry_s=0.0))
        if (
            candidate is None
            or candidate.plan.crossfade_duration != plan.crossfade_duration
            or candidate.plan.outgoing_end != plan.outgoing_end
        ):
            return None
        scored = self._score(candidate, ctx)
        return None if scored.rejected else scored

    def _score(self, candidate: Candidate, ctx: TransitionContext) -> ScoredCandidate:
        """Evaluate every policy on one candidate and log its full scoreboard entry."""
        verdicts = tuple(policy.evaluate(candidate, ctx) for policy in self._policies)
        total_penalty = sum(verdict.penalty for verdict in verdicts)
        rejected = any(verdict.rejected for verdict in verdicts)
        if self._logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            # per-policy breakdown so a tuning pass can see which penalty (or
            # rejection) each policy contributed, not just the aggregate total
            breakdown_entries = []
            for policy, verdict in zip(self._policies, verdicts, strict=True):
                name = type(policy).__name__.removesuffix("Policy")
                value = (
                    f"REJECTED({verdict.reason})" if verdict.rejected else f"{verdict.penalty:.2f}"
                )
                breakdown_entries.append(f"{name}={value}")
            plan, metrics = candidate.plan, candidate.metrics
            self._logger.log(
                VERBOSE_LOG_LEVEL,
                "candidate source=%s style=%s tier=%s bars=%d duration=%.2f anchor=%.2f "
                "fadein_trim=%s total=%.2f rejected=%s trim=%.2f collision=%.2f "
                "weighted_collision=%.2f rhythm_clash=%.2f on_downbeat=%s %s",
                candidate.spec.source,
                plan.style,
                candidate.spec.tier,
                candidate.spec.bars,
                plan.crossfade_duration,
                plan.fade_out_window,
                plan.fadein_trim_start,
                total_penalty,
                rejected,
                metrics.audible_outgoing_trim,
                metrics.collision_seconds,
                metrics.weighted_collision_seconds,
                metrics.rhythm_clash_bars,
                metrics.anchor_on_downbeat,
                " ".join(breakdown_entries),
            )
        return ScoredCandidate(
            candidate=candidate,
            total_penalty=total_penalty,
            verdicts=verdicts,
            rejected=rejected,
        )


def _line_carries_entry(plan: TransitionPlan, ctx: TransitionContext) -> bool:
    """Require a full beat of audible singing across the handover."""
    finish = plan.crossfade_duration
    half = 30.0 / ctx.incoming.bpm
    analysis = ctx.incoming.analysis
    return bool(
        analysis.rms_energy
        and analysis.duration
        and ctx.vocal_in_scoring
        and any(
            start <= finish - half and end >= finish + half
            for start, end in ctx.vocal_in_scoring.windows
        )
        and not _quiet_over(analysis, finish - half, finish + half)
    )


def _keep_instrumental_overlap(
    winner: Candidate, shorter: Candidate, ctx: TransitionContext, rise: float
) -> bool:
    """Keep a supporting bass or drum part when the songs' overall keys disagree."""
    plan, other = winner.plan, shorter.plan
    if (
        plan.style not in (TransitionStyle.BLEND, TransitionStyle.SEGUE)
        or plan.tempo_plan
        or other.crossfade_duration >= plan.crossfade_duration
        or plan.outgoing_end != other.outgoing_end
        or plan.fadein_trim_start != other.fadein_trim_start
        or not ctx.vocal_collision_reliable
        or not ctx.vocal_out_scoring
        or not ctx.vocal_in_scoring
        or ctx.kick_out is None
        or ctx.kick_in is None
    ):
        return False
    duration = plan.crossfade_duration
    start = plan.outgoing_end - duration
    cue = plan.fadein_trim_start or 0.0
    if _covered_seconds(
        ctx.vocal_out_scoring.windows, start, plan.outgoing_end
    ) or _covered_seconds(ctx.vocal_in_scoring.windows, cue, cue + duration):
        return False

    if plan.style is TransitionStyle.SEGUE:
        # A shorter fade can miss the last sustained beat. Keep that beat
        # under the intro only when the two full-level passages stay apart.
        anchor = ctx.mix_out_anchor
        beat = 60.0 / ctx.outgoing.bpm
        if (
            anchor is None
            or not start + beat <= anchor <= other.outgoing_end - other.crossfade_duration + beat
            or ctx.full_band_end is None
            or ctx.full_band_end > start + rise
            or not (ctx.out_kickless or ctx.in_kickless)
            or winner.metrics.rhythm_clash_bars
            or ctx.segue is None
            or duration <= ctx.segue.overlap
            or plan.fadeout_curve != "qsin"
            or plan.fadein_curve != "qsin"
            or ctx.outgoing_profile is None
            or ctx.incoming_profile is None
            or ctx.incoming_profile.bar_starts[0] >= cue + duration
        ):
            return False
        tail, end = ctx.buffer_offset + start, ctx.buffer_offset + plan.outgoing_end
        # Require more than an equal share of the bands and a stronger
        # bass part than either song's lead range.
        return window_fraction(ctx.outgoing_profile, "low", tail, end) > max(
            1 / len(BAND_RMS_BANDS),
            window_fraction(ctx.outgoing_profile, "mid", tail, end),
            window_fraction(ctx.incoming_profile, "mid", cue, cue + duration),
        )

    bars = winner.spec.bars
    if bars != 8 or not _both_decks_kick(ctx, plan):
        return False

    import numpy as np  # noqa: PLC0415

    # Check each pair of bars as it will play. Averaging a whole intro can
    # hide a lead phrase or a beat grid that drifts away from the other deck.
    offsets = np.arange(bars) * (duration / bars)
    bass = np.zeros(bars, dtype=bool)
    tolerance = (60.0 / max(ctx.outgoing.bpm, ctx.incoming.bpm)) / 8
    outgoing_grid = None
    for profile, position in (
        (ctx.outgoing_profile, ctx.buffer_offset + start),
        (ctx.incoming_profile, cue),
    ):
        if profile is None:
            return False
        first = profile.bar_starts.searchsorted(position - tolerance)
        span = slice(first, first + bars)
        starts = profile.bar_starts[span] - position
        if (
            len(starts) != bars
            or not profile.active[span].all()
            or np.any(np.abs(starts - offsets) > tolerance)
            or (outgoing_grid is not None and np.any(np.abs(starts - outgoing_grid) > tolerance))
        ):
            return False
        outgoing_grid = starts
        power = profile.total_power[span]
        low = profile.bar_power["low"][span] / power
        if low.mean() < _BASS_LED_FRACTION or np.any(
            profile.bar_power["mid"][span] >= _PROMINENT_MID_FRACTION * power
        ):
            return False
        bass |= low >= _DRUM_BASS_FRACTION
    return bool(bass.all())


def _comparable_overlap(
    winner: Candidate, other: Candidate, ctx: TransitionContext, entry: float
) -> bool:
    """Keep the same transition without trimming more music or adding a clash."""
    plan, alt = winner.plan, other.plan
    if (
        alt.style is not plan.style
        or alt.tier is not plan.tier
        or alt.outgoing_end < plan.outgoing_end
        or alt.crossfade_duration > plan.crossfade_duration
        or bool(alt.tempo_plan) != bool(plan.tempo_plan)
        or (alt.tempo_plan and not _both_decks_kick(ctx, alt))
    ):
        return False
    old, new = winner.metrics, other.metrics
    if (
        new.collision_seconds > old.collision_seconds
        or new.weighted_collision_seconds > old.weighted_collision_seconds
        or new.rhythm_clash_bars > old.rhythm_clash_bars
    ):
        return False
    assert ctx.segue is not None
    # Leave room to fade a ringing note when the mix already cuts away its release.
    release = min(old.audible_outgoing_trim, ctx.segue.quiet_tail)
    if plan.style is TransitionStyle.BLEND and alt.crossfade_duration < 2 * release:
        return False
    cue, start = plan.fadein_trim_start or 0.0, alt.fadein_trim_start or 0.0
    # Keep the music going until the intro builds or its groove arrives.
    required = max(ctx.segue.quiet_head, entry)
    if start + alt.crossfade_duration < min(required, cue + plan.crossfade_duration):
        return False
    if alt.outgoing_end > plan.outgoing_end:
        # A nearby downbeat can save the last bar of music. Allow a beat of
        # drift on the local grid and keep the incoming phrase in place.
        beat = 60.0 / ctx.outgoing.bpm
        return (
            plan.style in (TransitionStyle.BLEND, TransitionStyle.CUT)
            and old.anchor_on_downbeat
            and new.anchor_on_downbeat
            and start == cue
            and other.spec.bars * 2 >= winner.spec.bars
            and alt.outgoing_end - plan.outgoing_end <= (ctx.outgoing.beats_per_bar + 1) * beat
        )
    if start == cue:
        return True
    # Move a cue only to restore a missed opening phrase on an unmatched transition.
    if start > cue or plan.style is TransitionStyle.BLEND or not ctx.vocal_collision_reliable:
        return False
    vocals = ctx.vocal_in_scoring
    return (
        vocals is not None
        and skipped_opening_vocals(ctx, start, cue) > VOCAL_PICKUP_SECONDS
        and _covered_seconds(vocals.windows, 0.0, start)
        <= VocalTruncationPolicy.max_truncated_vocal
    )


def _supports_handover(
    plan: TransitionPlan, alt: TransitionPlan, ctx: TransitionContext, rise: float
) -> bool:
    """Check what would carry the music at an earlier handover."""
    import numpy as np  # noqa: PLC0415

    duration = alt.crossfade_duration
    cue = plan.fadein_trim_start or 0.0
    start = alt.fadein_trim_start or 0.0
    original = cue + plan.crossfade_duration
    finish = start + duration
    if finish >= original:
        return True

    incoming = ctx.incoming
    bar = incoming.beats_per_bar * 60.0 / incoming.bpm
    # A loud opening can precede the groove by several bars.
    if (
        plan.style in (TransitionStyle.BLEND, TransitionStyle.CUT)
        and finish + bar < ctx.natural_entry <= original + bar
    ):
        return False
    if (
        plan.style is TransitionStyle.FILTER_OUT
        and start == cue
        and _supports_last_line(plan, ctx, duration)
    ):
        return False
    rms = incoming.analysis.rms_energy
    length = incoming.analysis.duration
    if not rms or not length:
        return True
    step = length / len(rms)
    sustained = sustained_energy_floor(np.asarray(rms, dtype=np.float32))
    exposed = rms[math.ceil((finish - duration / 3) / step) : int(original / step)]
    if _exposes_quiet_bar(exposed, step, bar, sustained):
        return False
    # A loud pickup can be followed by a pause. Check the last third, when
    # the outgoing gain is low, and the bar around the handover itself.
    if _quiet_over(incoming.analysis, finish - duration / 3, finish):
        assert ctx.segue is not None
        tail = ctx.segue.quiet_tail if plan.style is TransitionStyle.SEGUE else 0.0
        if finish - tail < rise:
            return False
        if _quiet_over(incoming.analysis, finish - bar / 2, finish + bar / 2) and not _quiet_over(
            incoming.analysis, original - bar / 2, original + bar / 2
        ):
            return False
    if plan.style is not TransitionStyle.BLEND:
        return True

    # Compare the same song at full gain, including the first beats it plays alone.
    def level(at: float) -> float:
        first = max(0, int((at - bar / 2) / step))
        last = max(first + 1, int((at + bar / 2) / step))
        return fmean(rms[first:last]) if first < len(rms) else 0.0

    # A peak at the original handover need not hold up an already full-level intro.
    return level(finish) >= min(sustained, MIX_OUT_ENERGY_FRACTION * level(original))


def _exposes_quiet_bar(exposed: list[float], step: float, bar: float, sustained: float) -> bool:
    """Look for a pause from half outgoing gain through the original handover."""
    if len(exposed) * step < bar:
        return False
    floor = _PAUSE_FRACTION * sustained
    run = 0
    for level in exposed:
        run = run + 1 if level < floor else 0
        if run * step >= bar:
            return True
    return False


def _supports_last_line(plan: TransitionPlan, ctx: TransitionContext, duration: float) -> bool:
    """Keep a short filter sweep under a lone closing phrase that has room to finish."""
    assert ctx.segue is not None
    out, inc = ctx.vocal_out_scoring, ctx.vocal_in_scoring
    if (
        not ctx.vocal_collision_reliable
        or not out
        or not inc
        or plan.crossfade_duration > SHORT_FADE_SECONDS
    ):
        return False
    end = plan.outgoing_end
    cue = plan.fadein_trim_start or 0.0
    # A line that ends before the shorter sweep plays in full either way.
    # When both tracks stay busy across the spectrum, let the clash score decide.
    span = plan.crossfade_duration
    tail = ctx.buffer_offset + end
    return (
        _covered_seconds(out.windows, end - duration, end) > VOCAL_PICKUP_SECONDS
        and _covered_seconds(inc.windows, cue, cue + span) <= VOCAL_PICKUP_SECONDS
        and (
            out.last_end() <= end - VOCAL_PICKUP_SECONDS
            or cue + duration / 3 < ctx.segue.quiet_head
        )
        and not (
            _busy_across_bands(ctx.outgoing_profile, tail - span, tail)
            and _busy_across_bands(ctx.incoming_profile, cue, cue + span)
        )
    )


def _busy_across_bands(profile: BandProfile | None, start: float, end: float) -> bool:
    """Check for sustained bass and treble across a sweep in media time."""
    return (
        profile is not None
        and profile.reference["low"] > 0
        and profile.reference["high"] > 0
        and window_duty(profile, "low", start, end) > 0.5
        and window_duty(profile, "high", start, end) >= 0.5
    )


def _suited(dressed: list[ScoredCandidate], ctx: TransitionContext) -> list[ScoredCandidate]:
    """Return the dressed survivors of the style that suits the pair, else all of them."""
    suited = [entry for entry in dressed if entry.candidate.plan.style is ctx.dressed_style]
    return suited or dressed


def _rejection_reasons(scored: list[ScoredCandidate]) -> str:
    """Return how often each rejection reason fired, most frequent first."""
    histogram = Counter(
        verdict.reason for entry in scored for verdict in entry.verdicts if verdict.rejected
    )
    return ", ".join(f"{reason} x{count}" for reason, count in histogram.most_common())
