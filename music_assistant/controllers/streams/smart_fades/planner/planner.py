"""
Smart Fades - the candidate/policy transition planner.

``SmartCrossFadePlanner.plan()`` is a thin orchestration of the pipeline:
build the immutable ``TransitionContext``, let the generators propose
candidate specs, build each into a timed candidate, score them all with the
rejection/penalty policies, finalize the winner's EQ - or, when every
candidate is rejected, retry with late-anchored rescue candidates (the
ungated audible-end ladder, a modest rescue rung, the segue and the dressed
transitions), then ship a plain equal-power fallback crossfade - or, when
even that collides too severely, the click-free emergency handoff as a last
resort. Alternative strategies slot in as sibling ``TransitionPlanner``
subclasses.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING

from music_assistant.constants import VERBOSE_LOG_LEVEL
from music_assistant.controllers.streams.smart_fades.models import (
    DRESSED_STYLES,
    QuickFadeTrigger,
    SmartFadeNotApplicable,
    TransitionStyle,
    TransitionTier,
)
from music_assistant.controllers.streams.smart_fades.vocal import SHORT_FADE_SECONDS

from .assembly import EmergencyHandoffFactory, FallbackCrossfadeFactory, PlanAssembler
from .candidates import (
    _SINGS_DUTY,
    CandidateFactory,
    EchoOutGenerator,
    FilterOutGenerator,
    RescueAnchorGenerator,
    SegueGenerator,
    TrimClosingAnchorGenerator,
    _both_decks_kick,
    _covered_seconds,
    _window_duties,
    default_generators,
)
from .context import build_transition_context
from .policies import VOCAL_PICKUP_SECONDS, default_policies
from .selection import CandidateSelector

if TYPE_CHECKING:
    import logging
    from collections.abc import Iterable

    from music_assistant.controllers.streams.smart_fades.models import TransitionPlan
    from music_assistant.models.audio_analysis import AudioAnalysisData

    from .candidates import Candidate, CandidateSpec
    from .context import TransitionContext


class TransitionPlanner(ABC):
    """Abstract base class for transition planners."""

    def __init__(self, logger: logging.Logger) -> None:
        """Initialize the planner."""
        self.logger = logger

    @abstractmethod
    def plan(
        self,
        fade_out_analysis: AudioAnalysisData,
        fade_in_analysis: AudioAnalysisData,
        buffer_duration: float,
        *,
        fade_in_duration: float | None = None,
    ) -> TransitionPlan:
        """
        Build a ``TransitionPlan`` from the two tracks' analysis data.

        Pure over the analysis rows and the available holdback window — touches
        no audio bytes.  Raises ``SmartFadeNotApplicable`` when the tracks cannot
        yield this transition and the caller should fall back.

        :param fade_out_analysis: Analysis data for the outgoing track.
        :param fade_in_analysis: Analysis data for the incoming track.
        :param buffer_duration: Length in seconds of the available fade-out holdback.
        :param fade_in_duration: Available incoming seconds, including the entry trim.
        """


class SmartCrossFadePlanner(TransitionPlanner):
    """Plans a defensive, musically-aligned crossfade that never edits the music."""

    def plan(
        self,
        fade_out_analysis: AudioAnalysisData,
        fade_in_analysis: AudioAnalysisData,
        buffer_duration: float,
        *,
        fade_in_duration: float | None = None,
    ) -> TransitionPlan:
        """
        Build a smart-crossfade ``TransitionPlan`` from the two tracks' analysis.

        Vocal-aware protections engage per deck: each track with a validated
        FireRed vocal-activity timeline gets its vocals protected, while a
        track without one is planned on energy facts alone.

        :param fade_out_analysis: Analysis data for the outgoing track.
        :param fade_in_analysis: Analysis data for the incoming track.
        :param buffer_duration: Length in seconds of the available fade-out holdback.
        :param fade_in_duration: Available incoming seconds, including the entry trim.
        """
        ctx = build_transition_context(
            fade_out_analysis,
            fade_in_analysis,
            buffer_duration,
            self.logger,
            fade_in_duration=fade_in_duration,
        )
        factory = CandidateFactory(ctx, self.logger)
        specs = [spec for generator in default_generators() for spec in generator.generate(ctx)]
        built = [
            (spec, candidate) for spec in specs if (candidate := factory.build(spec)) is not None
        ]
        candidates = [candidate for _, candidate in built]
        if self.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            self.logger.log(
                VERBOSE_LOG_LEVEL,
                "generated %d specs (%s), %d built",
                len(specs),
                dict(Counter(spec.source for spec in specs)),
                len(candidates),
            )
        if not candidates:
            raise SmartFadeNotApplicable("no feasible transition candidate")
        # a segue never replaces a blend, and here neither a segue nor a dressed
        # transition wins on its own: when no blend or cut survives, the rescue pass
        # weighs them
        selector = CandidateSelector(default_policies(), self.logger, lone_replacement_wins=False)
        winner = selector.select(candidates, ctx)
        rescue_pass = winner is None
        if rescue_pass:
            # every candidate was rejected, or no blend or cut survived: retry with the
            # ungated audible-end ladder, a modest late-anchored rescue rung, a segue
            # (also for a beatmatchable pair) and the dressed transitions before
            # falling back to the handoff
            rescue_specs = [
                *TrimClosingAnchorGenerator(min_gap=0.0).generate(ctx),
                *RescueAnchorGenerator().generate(ctx),
                *SegueGenerator(allow_blend_context=True).generate(ctx),
                *FilterOutGenerator().generate(ctx),
                *EchoOutGenerator().generate(ctx),
            ]
            built = [
                (spec, candidate)
                for spec in rescue_specs
                if (candidate := factory.build(spec)) is not None
            ]
            rescue_candidates = [candidate for _, candidate in built]
            rescue_selector = CandidateSelector(default_policies(), self.logger)
            winner = rescue_selector.select(rescue_candidates, ctx) if rescue_candidates else None
        if winner is None:
            # a plain volume crossfade reads far less abrupt than the click-free
            # handoff, so it ships unless its vocal collision is too severe
            fallback = FallbackCrossfadeFactory(ctx, factory, self.logger).build()
            if fallback is not None:
                plan, source = fallback, "fallback-crossfade"
            else:
                plan = EmergencyHandoffFactory(ctx, factory, self.logger).build()
                source = "emergency-handoff"
            bars = None
            replaced_cut = None
        else:
            shipped = _drop_unneeded_stretch(winner.candidate, built, factory, ctx)
            plan = PlanAssembler(ctx, self.logger).finalize(shipped)
            source = shipped.spec.source
            # a segue and an echo out have no phrased bar count
            bars = (
                None
                if shipped.plan.style in (TransitionStyle.SEGUE, TransitionStyle.ECHO_OUT)
                else shipped.spec.bars
            )
            if rescue_pass:
                source += " (rescue pass)"
            replaced_cut = winner.replaced_cut
        if ctx.early_downbeat and (winner is None or not _has_clear_handover(ctx, plan)):
            raise SmartFadeNotApplicable("no clear handover after an early downbeat")
        self._log_plan(ctx, plan, source, bars, replaced_cut)
        # the caller reads the outgoing grid off the planner after a successful
        # plan and expects it masked to the plan's own anchor
        self.outgoing = replace(
            ctx.outgoing,
            beats=ctx.outgoing.beats[ctx.outgoing.beats <= plan.fade_out_window],
            downbeats=ctx.outgoing.downbeats[ctx.outgoing.downbeats <= plan.fade_out_window],
        )
        return plan

    def _log_plan(
        self,
        ctx: TransitionContext,
        plan: TransitionPlan,
        source: str,
        bars: int | None,
        replaced_cut: Candidate | None,
    ) -> None:
        """
        Log the one DEBUG line that sums up the shipped plan.

        :param ctx: The transition's context.
        :param plan: The plan that ships.
        :param source: The winning candidate's generator, or the fallback/handoff that shipped.
        :param bars: The winning candidate's bar count; None for an unphrased plan.
        :param replaced_cut: The clashing cut a dressed plan replaced, if any.
        """
        trigger = None
        if plan.tier is TransitionTier.QUICK_FADE:
            # meter, tempo and intro do not depend on the anchor, so a blend context whose
            # shipped candidate re-anchored into a quick fade lost its beat grid
            trigger = ctx.quick_fade_trigger or QuickFadeTrigger.BEAT_GRID
        reason = None
        if plan.style in (TransitionStyle.SEGUE, TransitionStyle.VOCAL_SEGUE):
            reason = _segue_reason(ctx, plan)
        elif plan.style in DRESSED_STYLES:
            reason = (
                f"cut kick clash {replaced_cut.metrics.rhythm_clash_bars:.2f} bars"
                if replaced_cut is not None
                else "no blend or cut survived"
            )
        self.logger.debug(
            "planned transition: style=%s tier=%s%s strategy=%s source=%s%s overlap=%.2fs "
            "bpm=%.1f->%.1f (%+.1f%%)%s%s",
            plan.style,
            plan.tier.value,
            f" trigger={trigger}" if trigger is not None else "",
            plan.metrics.strategy,
            source,
            f" bars={bars}" if bars is not None else "",
            plan.crossfade_duration,
            ctx.outgoing.bpm,
            ctx.incoming.bpm,
            (ctx.incoming.bpm / ctx.outgoing.bpm - 1.0) * 100,
            f" stretch={'on' if plan.tempo_plan else 'off'}"
            if plan.style in (TransitionStyle.BLEND, TransitionStyle.BASS_BLEND)
            else "",
            f' reason="{reason}"' if reason is not None else "",
        )


def _has_clear_handover(ctx: TransitionContext, plan: TransitionPlan) -> bool:
    """Without a usable mix-out downbeat, keep a short handover between intact phrases."""
    incoming = ctx.vocal_in_scoring
    outgoing = ctx.vocal_out_scoring
    duration = plan.crossfade_duration
    cue = plan.fadein_trim_start or 0.0
    if (
        plan.style not in (TransitionStyle.CUT, TransitionStyle.SEGUE)
        or duration > SHORT_FADE_SECONDS
        or plan.metrics.audible_outgoing_trim > 60.0 / ctx.outgoing.bpm
        or cue > 60.0 / ctx.incoming.bpm
        or ctx.segue is None
        or not ctx.vocal_collision_reliable
        or not incoming
        or not outgoing
        or ctx.kick_out is None
        or ctx.kick_in is None
        or plan.metrics.collision_seconds
        or plan.metrics.rhythm_clash_bars
    ):
        return False
    # Keep words out of the trims and the part of each curve below half gain.
    if _covered_seconds(incoming.windows, 0.0, cue + duration / 3) or _covered_seconds(
        outgoing.windows, plan.outgoing_end - duration / 3, ctx.audio_end
    ):
        return False
    # A snapped cue can shorten the quiet window but cannot make the music
    # rise sooner. Check the actual levels before trusting the handover.
    trim = plan.metrics.audible_outgoing_trim
    if max(ctx.segue.quiet_tail - trim, ctx.segue.quiet_head - cue) <= 0.0:
        return False
    if min(ctx.segue.measured_tail - trim, ctx.segue.measured_head - cue) >= duration:
        return False
    if plan.style is TransitionStyle.SEGUE:
        return (
            duration <= ctx.segue.overlap
            and plan.metrics.outgoing_vocal_fade_seconds <= VOCAL_PICKUP_SECONDS
        )
    return True


def _drop_unneeded_stretch(
    winner: Candidate,
    built: Iterable[tuple[CandidateSpec, Candidate]],
    factory: CandidateFactory,
    ctx: TransitionContext,
) -> Candidate:
    """
    Return the winner, unstretched when a deck has no kick for its tempo ramp to match.

    The unstretched build ships only when its own overlap still misses a kick on a deck
    and every policy accepts it; otherwise the ramped winner ships.

    :param winner: The selected candidate.
    :param built: Every spec of the winner's pass, with the candidate it built.
    :param factory: The transition's candidate factory.
    :param ctx: The transition's context.
    """
    plan = winner.plan
    if plan.style is not TransitionStyle.BLEND or not plan.tempo_plan:
        return winner
    if _both_decks_kick(ctx, plan):
        return winner
    spec = next(spec for spec, candidate in built if candidate is winner)
    unstretched = factory.build(spec, stretch=False)
    # the unstretched overlap can be longer and reach both kicks, which need the ramp
    if unstretched is None or _both_decks_kick(ctx, unstretched.plan):
        return winner
    if any(policy.evaluate(unstretched, ctx).rejected for policy in default_policies()):
        return winner
    return unstretched


def _segue_reason(ctx: TransitionContext, plan: TransitionPlan) -> str:
    """Describe what a segue overlaps: the quiet material, its curves, who sings, who kicks."""
    assert ctx.segue is not None  # a segue is only generated from its facts
    out_duty, in_duty = _window_duties(ctx, plan.crossfade_duration)
    vocals = _sides(
        None if out_duty is None else out_duty > _SINGS_DUTY,
        None if in_duty is None else in_duty > _SINGS_DUTY,
    )
    start = plan.fade_out_window - plan.crossfade_duration
    kick = _sides(
        None if ctx.kick_out is None else _overlaps(ctx.kick_out, start, plan.fade_out_window),
        None if ctx.kick_in is None else _overlaps(ctx.kick_in, 0.0, plan.crossfade_duration),
    )
    return (
        f"quiet tail {ctx.segue.quiet_tail:.1f}s + head {ctx.segue.quiet_head:.1f}s, "
        f"curves {plan.fadeout_curve}/{plan.fadein_curve}, vocals {vocals}, kick {kick}"
    )


def _sides(out: bool | None, inc: bool | None) -> str:
    """Name which deck has something: both, out-only, in-only, none, or unknown."""
    if out is None or inc is None:
        return "unknown"
    if out and inc:
        return "both"
    if out:
        return "out-only"
    return "in-only" if inc else "none"


def _overlaps(runs: tuple[tuple[float, float], ...], start: float, end: float) -> bool:
    """Whether any run overlaps the window."""
    return any(left < end and right > start for left, right in runs)
