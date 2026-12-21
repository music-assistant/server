"""Tests for the candidate selector: scoring, rejection filtering, and tie-breaking."""

from __future__ import annotations

import dataclasses
import logging

import numpy as np
import pytest

from music_assistant.controllers.streams.smart_fades.bands import build_band_profile
from music_assistant.controllers.streams.smart_fades.models import (
    Deck,
    TempoPlan,
    TransitionStyle,
    TransitionTier,
)
from music_assistant.controllers.streams.smart_fades.planner.candidates import (
    Candidate,
    CandidateFactory,
    CandidateSpec,
)
from music_assistant.controllers.streams.smart_fades.planner.context import (
    TransitionContext,
    build_transition_context,
)
from music_assistant.controllers.streams.smart_fades.planner.policies import (
    Policy,
    Verdict,
    default_policies,
)
from music_assistant.controllers.streams.smart_fades.planner.selection import (
    CandidateSelector,
    ScoredCandidate,
)
from music_assistant.controllers.streams.smart_fades.vocal import VocalMask
from music_assistant.models.audio_analysis import AudioAnalysisData
from tests.controllers.streams.smart_fades.planner_rig import (
    analysis_with_bands,
    build_test_candidate,
    segue_facts,
)


class _FixedPenaltyPolicy(Policy):
    """A stub policy that returns one fixed, deterministic verdict for every candidate."""

    def __init__(self, penalty: float = 0.0, rejected: bool = False, reason: str = "") -> None:
        self._verdict = Verdict(penalty=penalty, rejected=rejected, reason=reason)

    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Return this instance's fixed verdict, regardless of the candidate."""
        return self._verdict


class _BySourcePenaltyPolicy(Policy):
    """A stub policy that maps ``spec.source`` to a fixed per-candidate penalty."""

    def __init__(self, penalties: dict[str, float]) -> None:
        self._penalties = penalties

    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Return the configured penalty for this candidate's ``spec.source``."""
        return Verdict.ok(self._penalties[candidate.spec.source])


def _ctx() -> TransitionContext:
    """Build a minimal TransitionContext; stub policies never read its fields."""
    deck = Deck(
        analysis=AudioAnalysisData(),
        bpm=120.0,
        beats=np.array([], dtype=np.float32),
        downbeats=np.array([], dtype=np.float32),
    )
    return TransitionContext(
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


def _named(
    source: str,
    style: TransitionStyle | None = None,
    duration: float = 20.0,
    rhythm_clash: float = 0.0,
) -> Candidate:
    """Build a test candidate distinguishable by its ``spec.source``."""
    candidate = build_test_candidate(style=style, duration=duration, rhythm_clash=rhythm_clash)
    return dataclasses.replace(candidate, spec=dataclasses.replace(candidate.spec, source=source))


class TestCandidateSelector:
    """CandidateSelector.select: full scoring, rejection filtering, tie-breaking."""

    def test_lowest_penalty_wins(self) -> None:
        """The survivor with the smallest total penalty is selected."""
        low = _named("low")
        high = _named("high")
        selector = CandidateSelector(
            policies=[_BySourcePenaltyPolicy({"low": 1.0, "high": 5.0})],
            logger=logging.getLogger(__name__),
        )

        result = selector.select([high, low], _ctx())

        assert result is not None
        assert result.candidate is low
        assert result.total_penalty == 1.0

    def test_tie_breaks_to_first_in_input_order(self) -> None:
        """Equal-penalty survivors resolve to whichever came first in the input sequence."""
        first = _named("first")
        second = _named("second")
        selector = CandidateSelector(
            policies=[_FixedPenaltyPolicy(penalty=3.0)],
            logger=logging.getLogger(__name__),
        )

        result = selector.select([first, second], _ctx())

        assert result is not None
        assert result.candidate is first

    def test_all_rejected_returns_none(self) -> None:
        """When every candidate is rejected by some policy, select returns None."""
        selector = CandidateSelector(
            policies=[_FixedPenaltyPolicy(rejected=True, reason="always rejected")],
            logger=logging.getLogger(__name__),
        )

        result = selector.select([_named("a"), _named("b")], _ctx())

        assert result is None

    def test_rejected_candidate_never_wins_even_with_lowest_penalty(self) -> None:
        """A rejected candidate is excluded from ranking even if its penalty sum is lowest."""
        rejected = _named("rejected")
        survivor = _named("survivor")
        penalty_policy = _BySourcePenaltyPolicy({"rejected": 0.0, "survivor": 100.0})

        class _RejectByName(Policy):
            def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
                if candidate.spec.source == "rejected":
                    return Verdict.reject("rejected by name")
                return Verdict.ok()

        selector = CandidateSelector(
            policies=[penalty_policy, _RejectByName()],
            logger=logging.getLogger(__name__),
        )

        result = selector.select([rejected, survivor], _ctx())

        assert result is not None
        assert result.candidate is survivor

    def test_empty_input_returns_none(self) -> None:
        """An empty candidate sequence yields None."""
        selector = CandidateSelector(
            policies=[_FixedPenaltyPolicy()], logger=logging.getLogger(__name__)
        )

        result = selector.select([], _ctx())

        assert result is None

    def test_scored_candidate_carries_all_verdicts(self) -> None:
        """The returned ScoredCandidate carries one verdict per policy, in evaluation order."""
        policies = [_FixedPenaltyPolicy(penalty=1.0), _FixedPenaltyPolicy(penalty=2.0)]
        selector = CandidateSelector(policies=policies, logger=logging.getLogger(__name__))

        result = selector.select([_named("only")], _ctx())

        assert result is not None
        assert isinstance(result, ScoredCandidate)
        assert len(result.verdicts) == len(policies)
        assert result.total_penalty == 3.0

    def test_a_segue_shorter_than_the_best_other_survivor_never_wins(self) -> None:
        """A cheaper segue that would shorten the transition drops out of the ranking."""
        segue = _named("segue", style=TransitionStyle.SEGUE, duration=6.0)
        cut = _named("cut", style=TransitionStyle.CUT, duration=8.0)
        selector = CandidateSelector(
            policies=[_BySourcePenaltyPolicy({"segue": 0.0, "cut": 15.0})],
            logger=logging.getLogger(__name__),
        )

        result = selector.select([segue, cut], _ctx())

        assert result is not None
        assert result.candidate is cut

    def test_a_segue_at_least_as_long_as_the_best_other_survivor_competes(self) -> None:
        """A segue as long as the cut it replaces wins on its lower penalty."""
        segue = _named("segue", style=TransitionStyle.SEGUE, duration=8.0)
        cut = _named("cut", style=TransitionStyle.CUT, duration=8.0)
        selector = CandidateSelector(
            policies=[_BySourcePenaltyPolicy({"segue": 0.0, "cut": 15.0})],
            logger=logging.getLogger(__name__),
        )

        result = selector.select([cut, segue], _ctx())

        assert result is not None
        assert result.candidate is segue

    def test_segues_alone_compete_on_penalty(self) -> None:
        """Without any other survivor, the cheapest segue wins whatever its length."""
        long_segue = _named("long", style=TransitionStyle.SEGUE, duration=12.0)
        short_segue = _named("short", style=TransitionStyle.SEGUE, duration=4.0)
        selector = CandidateSelector(
            policies=[_BySourcePenaltyPolicy({"long": 3.0, "short": 1.0})],
            logger=logging.getLogger(__name__),
        )

        result = selector.select([long_segue, short_segue], _ctx())

        assert result is not None
        assert result.candidate is short_segue

    def test_a_lone_segue_waits_when_it_may_not_win_alone(self) -> None:
        """A selector told so ships no segue without another survivor to replace."""
        segue = _named("segue", style=TransitionStyle.SEGUE, duration=8.0)
        policies = [_FixedPenaltyPolicy()]
        logger = logging.getLogger(__name__)

        strict = CandidateSelector(policies, logger, lone_replacement_wins=False)
        waiting = strict.select([segue], _ctx())
        alone = CandidateSelector(policies, logger).select([segue], _ctx())

        assert waiting is None
        assert alone is not None
        assert alone.candidate is segue

    @pytest.mark.parametrize("lone_replacement_wins", [False, True])
    def test_a_segue_never_replaces_a_blend(self, lone_replacement_wins: bool) -> None:
        """A longer, cheaper segue leaves a surviving blend in place, but replaces a cut."""
        segue = _named("segue", style=TransitionStyle.SEGUE, duration=15.0)
        blend = _named("blend", style=TransitionStyle.BLEND, duration=8.0)
        cut = _named("cut", style=TransitionStyle.CUT, duration=8.0)
        selector = CandidateSelector(
            policies=[_BySourcePenaltyPolicy({"segue": 0.0, "blend": 15.0, "cut": 15.0})],
            logger=logging.getLogger(__name__),
            lone_replacement_wins=lone_replacement_wins,
        )

        over_blend = selector.select([blend, segue], _ctx())
        over_cut = selector.select([cut, segue], _ctx())

        assert over_blend is not None
        assert over_blend.candidate is blend
        assert over_cut is not None
        assert over_cut.candidate is segue

    def test_a_segue_leaves_a_blend_in_place_also_behind_a_cheaper_cut(self) -> None:
        """Any surviving blend keeps the segue out, even when a cut scores below it."""
        segue = _named("segue", style=TransitionStyle.SEGUE, duration=15.0)
        blend = _named("blend", style=TransitionStyle.BLEND, duration=8.0)
        cut = _named("cut", style=TransitionStyle.CUT, duration=8.0)
        selector = CandidateSelector(
            policies=[_BySourcePenaltyPolicy({"segue": 0.0, "cut": 5.0, "blend": 15.0})],
            logger=logging.getLogger(__name__),
        )

        result = selector.select([blend, cut, segue], _ctx())

        assert result is not None
        assert result.candidate is cut


class TestDressedSelection:
    """A dressed transition of the style that suits the pair replaces a cut that stacks kicks."""

    def _select(
        self,
        candidates: list[Candidate],
        penalties: dict[str, float],
        ctx: TransitionContext | None = None,
    ) -> ScoredCandidate | None:
        selector = CandidateSelector(
            policies=[_BySourcePenaltyPolicy(penalties)],
            logger=logging.getLogger(__name__),
            lone_replacement_wins=False,
        )
        return selector.select(candidates, ctx or _ctx())

    def test_a_cut_stacking_kicks_for_more_than_a_beat_gives_way(self) -> None:
        """Past one outgoing beat of kick clash the best filter out replaces the cut."""
        cut = _named("cut", style=TransitionStyle.CUT, duration=8.0, rhythm_clash=0.26)
        long_filter = _named("long", style=TransitionStyle.FILTER_OUT, duration=8.0)
        short_filter = _named("short", style=TransitionStyle.FILTER_OUT, duration=4.0)

        result = self._select(
            [cut, long_filter, short_filter], {"cut": 5.0, "long": 20.0, "short": 25.0}
        )

        assert result is not None
        assert result.candidate is long_filter
        assert result.replaced_cut is cut

    def test_a_cut_within_one_beat_of_kick_clash_stays_a_cut(self) -> None:
        """A clean cut, or one stacking kicks for a beat at most, ships though it scores worse."""
        for clash in (0.0, 0.25):
            cut = _named("cut", style=TransitionStyle.CUT, rhythm_clash=clash)
            dressed = _named("filter", style=TransitionStyle.FILTER_OUT)

            result = self._select([cut, dressed], {"cut": 15.0, "filter": 0.0})

            assert result is not None
            assert result.candidate is cut

    def test_the_style_that_suits_the_pair_wins_over_a_cheaper_other(self) -> None:
        """Up to a 20% gap a filter out replaces the cut, though an echo out scores lower."""
        cut = _named("cut", style=TransitionStyle.CUT, rhythm_clash=2.67)
        echo = _named("echo", style=TransitionStyle.ECHO_OUT, duration=2.0)
        filter_out = _named("filter", style=TransitionStyle.FILTER_OUT, duration=8.0)
        penalties = {"cut": 15.0, "echo": 0.0, "filter": 30.0}

        filtered = self._select([cut, echo, filter_out], penalties)
        echoed = self._select(
            [cut, echo, filter_out], penalties, dataclasses.replace(_ctx(), bpm_diff_percent=25.0)
        )

        assert filtered is not None
        assert filtered.candidate is filter_out
        assert echoed is not None
        assert echoed.candidate is echo

    def test_the_other_style_stands_in_when_the_suited_one_is_rejected(self) -> None:
        """Without a surviving filter out, the best echo out replaces the clashing cut."""
        cut = _named("cut", style=TransitionStyle.CUT, rhythm_clash=2.67)
        echo = _named("echo", style=TransitionStyle.ECHO_OUT, duration=2.0)
        filter_out = _named("filter", style=TransitionStyle.FILTER_OUT)
        selector = CandidateSelector(
            policies=[_BySourcePenaltyPolicy({"cut": 15.0, "echo": 9.0, "filter": 0.0}), _Reject()],
            logger=logging.getLogger(__name__),
            lone_replacement_wins=False,
        )

        result = selector.select([cut, echo, filter_out], _ctx())

        assert result is not None
        assert result.candidate is echo

    def test_a_clashing_cut_without_a_dressed_survivor_ships(self) -> None:
        """No dressed alternative leaves the clashing cut as it is."""
        cut = _named("cut", style=TransitionStyle.CUT, rhythm_clash=2.67)

        result = self._select([cut], {"cut": 15.0})

        assert result is not None
        assert result.candidate is cut

    def test_a_dressed_transition_never_replaces_a_blend_or_a_segue(self) -> None:
        """Against a winning blend or segue the cheapest dressed transition stays out."""
        blend = _named("blend", style=TransitionStyle.BLEND, duration=8.0, rhythm_clash=3.0)
        segue = _named("segue", style=TransitionStyle.SEGUE, duration=10.0)
        cut = _named("cut", style=TransitionStyle.CUT, duration=8.0, rhythm_clash=2.67)
        dressed = _named("filter", style=TransitionStyle.FILTER_OUT, duration=2.0)
        penalties = {"blend": 10.0, "segue": 5.0, "cut": 15.0, "filter": 0.0}

        over_blend = self._select([blend, cut, dressed], penalties)
        over_segue = self._select([cut, segue, dressed], penalties)

        assert over_blend is not None
        assert over_blend.candidate is blend
        assert over_segue is not None
        assert over_segue.candidate is segue

    def test_dressed_transitions_alone_win_only_the_rescue_pass(self) -> None:
        """Without a surviving blend or cut, a dressed transition wins the rescue pass only."""
        echo = _named("echo", style=TransitionStyle.ECHO_OUT)
        filter_out = _named("filter", style=TransitionStyle.FILTER_OUT)
        rescue = CandidateSelector(
            [_BySourcePenaltyPolicy({"echo": 0.0, "filter": 5.0})], logging.getLogger(__name__)
        )

        alone = rescue.select([echo, filter_out], _ctx())

        assert self._select([echo], {"echo": 0.0}) is None
        assert alone is not None
        assert alone.candidate is filter_out


class _Reject(Policy):
    """A stub policy that rejects every filter out."""

    def evaluate(self, candidate: Candidate, ctx: TransitionContext) -> Verdict:
        """Reject a filter out, accept anything else."""
        if candidate.plan.style is TransitionStyle.FILTER_OUT:
            return Verdict.reject("filter out rejected")
        return Verdict.ok()


def _overlap_context(key: str | None = "C") -> TransitionContext:
    """Build two 120 BPM decks that play at a steady level across the boundary."""
    ctx = _ctx()
    return dataclasses.replace(
        ctx,
        outgoing=dataclasses.replace(
            ctx.outgoing, analysis=AudioAnalysisData(key="C", mode="major")
        ),
        incoming=dataclasses.replace(
            ctx.incoming, analysis=AudioAnalysisData(key=key, mode="major")
        ),
        segue=segue_facts(0.0, 0.0),
    )


def _segue(seconds: float) -> Candidate:
    candidate = build_test_candidate(
        duration=seconds,
        fade_end=45.0,
        tier=TransitionTier.QUICK_FADE,
        style=TransitionStyle.SEGUE,
        bars=1,
        ideal=1,
    )
    return dataclasses.replace(
        candidate,
        spec=dataclasses.replace(candidate.spec, ideal_overlap_s=15.0, overlap_s=seconds),
    )


def _filter_pair() -> tuple[Candidate, Candidate]:
    long = build_test_candidate(
        duration=8.0,
        fade_end=45.0,
        bars=4,
        ideal=4,
        tier=TransitionTier.QUICK_FADE,
        style=TransitionStyle.FILTER_OUT,
        rhythm_clash=1.3,
    )
    short = build_test_candidate(
        duration=4.0,
        fade_end=45.0,
        bars=2,
        ideal=4,
        tier=TransitionTier.QUICK_FADE,
        style=TransitionStyle.FILTER_OUT,
        rhythm_clash=0.6,
    )
    return long, short


def _pick(ctx: TransitionContext, *choices: Candidate) -> ScoredCandidate:
    result = CandidateSelector(default_policies(), logging.getLogger(__name__)).select(choices, ctx)
    assert result is not None
    return result


class TestOverlapChoice:
    """Choose a less crowded overlap within the winning style."""

    @pytest.mark.parametrize(("key", "shorten"), [("F#", True), ("G", False), (None, False)])
    def test_long_instrumental_blend(self, key: str | None, shorten: bool) -> None:
        """Only distant keys should shorten a blend with no other conflicts."""
        long = build_test_candidate(duration=16.0, fade_end=45.0)
        short = build_test_candidate(duration=8.0, fade_end=45.0, bars=4)

        result = _pick(_overlap_context(key), long, short)

        assert result.candidate is (short if shorten else long)

    @pytest.mark.parametrize(
        "change",
        [
            "none",
            "line",
            "drift",
            "opposite",
            "missing",
            "quiet",
            "later",
            "both-melodic",
            "staggered",
        ],
    )
    def test_keep_eight_bars_under_a_steady_drum_part(self, change: str) -> None:
        """One deck can carry the rhythm while the other changes, even in distant keys."""
        times = np.arange(1800) * 240.0 / 1800
        # A low-mid phrase on the outgoing deck in bar four leaves the other
        # deck carrying the bass. The incoming phrase may take the next bar.
        ending = np.where((times >= 228) & (times < 230), 0.4, 0.1)
        opening = (
            np.where((times >= 6) & (times < 8), 0.4, 0.1) if change == "both-melodic" else 0.1
        )
        if change == "staggered":
            opening = np.where((times >= 8) & (times < 10), 0.4, 0.1)
        profile = build_band_profile(analysis_with_bands(0.6, opening, 0.1, 0.1))
        assert profile is not None
        if change == "drift":
            profile.bar_starts[5:] += 0.2
        if change == "quiet":
            profile.active[3] = False
        out_profile = build_band_profile(analysis_with_bands(0.6, ending, 0.1, 0.1))
        assert out_profile is not None
        if change == "opposite":
            # Each grid stays within an eighth of a beat of the ideal tempo,
            # but the two kicks land almost a quarter beat apart.
            out_profile.bar_starts[-3] += 0.06
            profile.bar_starts[6] -= 0.06
        ctx = dataclasses.replace(
            _overlap_context("F#"),
            buffer_offset=195.0,
            outgoing_profile=out_profile,
            incoming_profile=None if change == "missing" else profile,
            kick_out=((27.0, 45.0),),
            kick_in=((0.0, 16.0),),
            vocal_out_scoring=VocalMask([]),
            vocal_in_scoring=VocalMask([(3.0, 6.0)] if change == "line" else []),
        )
        long = build_test_candidate(duration=16.0, fade_end=43.0)
        short = build_test_candidate(
            duration=8.0, fade_end=45.0 if change == "later" else 43.0, bars=4
        )

        assert _pick(ctx, long, short).candidate is (
            long if change in ("none", "staggered") else short
        )

    @pytest.mark.parametrize(
        ("change", "keep"),
        [
            ("intro", True),
            ("outro", True),
            ("sustained", False),
            ("offbeat", False),
            ("single_accent", False),
            ("split_accent", False),
            ("between_beats", False),
            ("short_bar", False),
            ("flat", False),
            ("no_bass", False),
            ("break", False),
            ("coarse", False),
            ("phrase", False),
            ("no_hats", False),
            ("lead", False),
            ("voice", False),
            ("unreliable", False),
            ("drift", False),
            ("no_profile", False),
            ("trim", False),
        ],
    )
    def test_tempo_blend_over_a_drum_part(self, change: str, keep: bool) -> None:
        """Only waive the key cost for a clear beat in the actual, speed-adjusted overlap."""
        ratio = 1.04
        length = 241 if change == "flat" else 240
        times = np.arange(1800) * length / 1800
        kick = 0.6 + 0.35 * np.cos(2 * np.pi * times / 0.5)
        tail = 0.6 + 0.35 * np.cos(2 * np.pi * times / (0.5 * ratio))
        # The last eight outgoing bars span 16.64 seconds of source time.
        # Taking 16 seconds instead misses the first downbeat by more than a beat.
        outro = change in ("outro", "short_bar")
        outgoing = analysis_with_bands(
            0.0 if change == "no_bass" else tail,
            tail * 0.2 if outro else 0.45,
            tail * 0.15,
            0.1,
            bpm=120 / ratio,
            key="C",
        )
        high = np.full_like(kick, 0.0 if change == "no_hats" else 0.1)
        if change in ("single_accent", "split_accent"):
            # A sustained note with one loud attack, possibly across a section boundary.
            kick.fill(0.13)
            if change == "single_accent":
                kick[15] = 0.94
            else:
                kick[59:61] = 0.94
            high = kick * 0.1
        if change == "between_beats":
            kick = 1.2 - kick
        mid = kick * 0.15
        body = kick * 0.2
        if change == "flat":
            # A fractional number of cycles leaves a residual even at a constant level.
            body.fill(0.12)
            mid.fill(0.09)
        if change == "offbeat":
            mid = (1.2 - kick) * 0.15
        if change in ("lead", "phrase"):
            mid[(times >= 6) & (times < 8)] = 0.8 if change == "lead" else 0.32
        if change == "short_bar":
            mid[(times >= 15.5) & (times < 16)] = 0.95
        incoming = analysis_with_bands(
            0.6 if change == "sustained" else kick,
            0.45 if outro else body,
            mid,
            high,
            duration=600 if change == "coarse" else length,
            key="F#",
        )
        if change == "short_bar":
            assert incoming.downbeats
            incoming.downbeats[8:] = [t - 0.5 for t in incoming.downbeats[8:]]
        profile = build_band_profile(incoming)
        assert profile is not None
        if change == "drift":
            profile.bar_starts[5:] += 0.2
        if change == "break":
            profile.active[3:6] = False
        ctx = _overlap_context()
        ctx = dataclasses.replace(
            ctx,
            outgoing=dataclasses.replace(ctx.outgoing, analysis=outgoing, bpm=120 / ratio),
            incoming=dataclasses.replace(ctx.incoming, analysis=incoming),
            buffer_offset=195.0,
            outgoing_profile=build_band_profile(outgoing),
            incoming_profile=None if change == "no_profile" else profile,
            kick_out=((20.0, 45.0),),
            kick_in=((0.0, 20.0),),
            vocal_out_scoring=VocalMask([]),
            vocal_in_scoring=VocalMask([(3.0, 6.0)] if change == "voice" else []),
            vocal_collision_reliable=change != "unreliable",
        )
        ramp = TempoPlan([(0.0, 1.0), (12.0, ratio)])
        end = 115 * 2 * ratio - ctx.buffer_offset
        long = build_test_candidate(
            duration=16.0, fade_end=end, trim=5.0 if change == "trim" else 0.0
        )
        short = build_test_candidate(duration=8.0, fade_end=end, bars=4)
        long.plan.tempo_plan = short.plan.tempo_plan = ramp
        assert _pick(ctx, long, short).candidate is (long if keep else short)

    def test_a_sparse_bass_intro_can_still_carry_a_clashing_phrase(self) -> None:
        """A prominent bar in the middle of the intro needs room even when both kicks match."""
        times = np.arange(1800) * 240.0 / 1800
        ending = np.where(times >= 224.0, 0.6, 0.0)
        opening = np.where(times < 16.0, 0.6, 0.0)
        mids = np.where(times < 16.0, 0.02, 0.2)
        mids[(times >= 6.0) & (times < 8.0)] = 0.5
        ctx = dataclasses.replace(
            _overlap_context("F#"),
            tier=TransitionTier.TEMPO_BLEND,
            buffer_offset=195.0,
            outgoing_profile=build_band_profile(analysis_with_bands(ending, 0.2, 0.1, 0.1)),
            incoming_profile=build_band_profile(analysis_with_bands(opening, 0.2, mids, 0.1)),
            kick_out=((29.0, 45.0),),
            kick_in=((0.0, 16.0),),
            vocal_out_scoring=VocalMask([]),
            vocal_in_scoring=VocalMask([]),
        )
        long = build_test_candidate(duration=16.0, fade_end=45.0, tier=ctx.tier)
        short = build_test_candidate(duration=8.0, fade_end=45.0, bars=4, tier=ctx.tier)

        assert _pick(ctx, long, short).candidate is short

    def test_keep_a_quiet_prelude_until_the_music_builds(self) -> None:
        """The first strong notes need support even after the initial quiet head."""
        ctx = _overlap_context("F#")
        ctx.incoming.analysis.rms_energy = [0.45] * 12 + [1.0] * 48
        ctx.incoming.analysis.duration = 60.0
        ctx = dataclasses.replace(ctx, natural_entry=14.0)
        long = build_test_candidate(duration=16.0, fade_end=45.0)
        short = build_test_candidate(duration=8.0, fade_end=45.0, bars=4)

        assert _pick(ctx, long, short).candidate is long

    def test_keep_a_delayed_groove_after_an_early_rise(self) -> None:
        """A loud pickup can land several bars before the drums arrive."""
        ctx = dataclasses.replace(_overlap_context("F#"), natural_entry=14.0)
        ctx.incoming.analysis.rms_energy = [0.2] + [1.0] * 59
        ctx.incoming.analysis.duration = 60.0
        long = build_test_candidate(duration=16.0, fade_end=45.0)
        short = build_test_candidate(duration=8.0, fade_end=45.0, bars=4)

        assert _pick(ctx, long, short).candidate is long
        assert _pick(dataclasses.replace(ctx, natural_entry=10.0), long, short).candidate is short

    def test_blend_hands_over_in_a_break(self) -> None:
        """Measure the bar at full incoming gain relative to the original handover."""
        ctx = _overlap_context("F#")
        ctx.incoming.analysis.duration = 60.0
        ctx.incoming.analysis.rms_energy = [1.0] * 10 + [0.3] * 2 + [1.0] * 48
        long = build_test_candidate(duration=16.0, fade_end=45.0, fadein_trim=3.0)
        short = build_test_candidate(duration=8.0, fade_end=45.0, bars=4, fadein_trim=3.0)

        assert _pick(ctx, long, short).candidate is long
        ctx.incoming.analysis.rms_energy = [0.3] * 60
        assert _pick(ctx, long, short).candidate is short

    def test_blend_can_land_at_the_sustained_level_before_a_peak(self) -> None:
        """A loud accent at the original handover need not bury a full-level opening."""
        ctx = _overlap_context("F#")
        ctx.incoming.analysis.duration = 60.0
        ctx.incoming.analysis.rms_energy = [0.5] * 15 + [1.0] * 2 + [0.5] * 43
        long = build_test_candidate(duration=16.0, fade_end=45.0)
        short = build_test_candidate(duration=8.0, fade_end=45.0, bars=4)

        assert _pick(ctx, long, short).candidate is short

        ctx.incoming.analysis.rms_energy[7:9] = [0.35, 0.35]
        assert _pick(ctx, long, short).candidate is long

    def test_count_only_the_loud_part_of_a_distant_key_overlap(self) -> None:
        """Either track can be quiet for much of the overlap."""
        ctx = dataclasses.replace(
            _overlap_context("F#"),
            segue=segue_facts(5.0, 3.0, snapped=True),
        )
        long = build_test_candidate(duration=16.0, fade_end=45.0)
        short = build_test_candidate(duration=8.0, fade_end=45.0, bars=4)

        assert _pick(ctx, long, short).candidate is long

    def test_keep_room_for_an_outgoing_release(self) -> None:
        """A long quiet ending already trimmed away needs room to fade."""
        ctx = dataclasses.replace(
            _overlap_context("F#"),
            segue=segue_facts(4.5, 0.0, snapped=True),
        )
        long = build_test_candidate(duration=16.0, fade_end=38.5, trim=6.5)
        short = build_test_candidate(duration=8.0, fade_end=38.5, trim=6.5, bars=4)

        assert _pick(ctx, long, short).candidate is long

    def test_distinguish_a_quiet_release_from_a_loud_trim(self) -> None:
        """Trimming loud bars alone should not force a long overlap of clashing keys."""
        ctx = _overlap_context("F#")
        long = build_test_candidate(duration=16.0, fade_end=38.5, trim=6.5)
        short = build_test_candidate(duration=8.0, fade_end=38.5, trim=6.5, bars=4)

        assert _pick(ctx, long, short).candidate is short

    def test_keep_an_extra_bar_of_the_ending(self) -> None:
        """Only the nearby, aligned ending restores music without increasing the clash."""
        ctx = _overlap_context()
        long = build_test_candidate(duration=16.0, fade_end=40.0, trim=5.0)
        later = build_test_candidate(duration=8.0, fade_end=42.2, trim=2.8, bars=4)
        far = build_test_candidate(duration=8.0, fade_end=44.0, trim=1.0, bars=4)
        clash = build_test_candidate(duration=8.0, fade_end=42.2, trim=2.8, bars=4, collision=0.1)
        offbeat = build_test_candidate(
            duration=8.0, fade_end=42.2, trim=2.8, bars=4, on_downbeat=False
        )

        assert _pick(ctx, long, far, clash, offbeat).candidate is long
        assert _pick(ctx, long, far, later).candidate is later

    def test_leave_an_already_fading_last_phrase_alone(self) -> None:
        """A mastered fade already carries the singer to the end."""
        ctx = dataclasses.replace(_overlap_context(), vocal_out_scoring=VocalMask([(39.0, 42.0)]))
        long = build_test_candidate(duration=16.0, fade_end=45.0)
        short = build_test_candidate(duration=8.0, fade_end=45.0, bars=4)

        assert _pick(ctx, long, short).candidate is short
        assert _pick(dataclasses.replace(ctx, fade_onset=27.0), long, short).candidate is long

    def test_a_quiet_intro_leaves_room_for_the_last_line(self) -> None:
        """An exposed line needs no shorter fade when the incoming sound is still quiet."""
        ctx = dataclasses.replace(_overlap_context(), vocal_out_scoring=VocalMask([(39.0, 42.0)]))
        ctx.incoming.analysis.duration = 60.0
        ctx.incoming.analysis.rms_energy = [0.4] * 15 + [1.0] * 45
        long = build_test_candidate(duration=16.0, fade_end=45.0)
        short = build_test_candidate(duration=8.0, fade_end=45.0, bars=4)

        assert _pick(ctx, long, short).candidate is long

    def test_a_quiet_outro_leaves_room_for_the_opening_line(self) -> None:
        """Only the part sung against the energetic outro risks being buried."""
        ctx = dataclasses.replace(_overlap_context(), vocal_in_scoring=VocalMask([(2.0, 5.0)]))
        long = build_test_candidate(duration=16.0, fade_end=45.0)
        short = build_test_candidate(duration=8.0, fade_end=45.0, bars=4)

        assert _pick(ctx, long, short).candidate is short
        assert _pick(dataclasses.replace(ctx, mix_out_anchor=31.0), long, short).candidate is long

    def test_preserve_an_opening_phrase_on_an_unmatched_cut(self) -> None:
        """A reliable opening vocal can justify an earlier entry."""
        ctx = dataclasses.replace(
            _overlap_context(),
            tier=TransitionTier.QUICK_FADE,
            vocal_in_scoring=VocalMask([(0.1, 2.3)]),
        )
        late = build_test_candidate(
            duration=4.0,
            fade_end=45.0,
            fadein_trim=2.5,
            tier=TransitionTier.QUICK_FADE,
        )
        early = dataclasses.replace(
            late,
            spec=dataclasses.replace(late.spec, entry_s=0.0),
            plan=dataclasses.replace(late.plan, fadein_trim_start=0.0),
        )

        assert _pick(ctx, late, early).candidate is early
        assert (
            _pick(dataclasses.replace(ctx, vocal_collision_reliable=False), late, early).candidate
            is late
        )

    @pytest.mark.parametrize("style", [TransitionStyle.CUT, TransitionStyle.FILTER_OUT])
    @pytest.mark.parametrize(
        "case", ["singing", "late-band", "pause", "kicks", "collision", "unknown", "fleeting"]
    )
    def test_restore_the_first_line_before_the_only_entry(
        self, style: TransitionStyle, case: str
    ) -> None:
        """A missing entry option should not force a cut through the opening words."""
        outgoing = analysis_with_bands(0.5, 0.1, 0.1, 0.1)
        incoming = analysis_with_bands(0.5, 0.1, 0.1, 0.1, bpm=153.0)
        incoming.beats = [t + 1.25 for t in incoming.beats or ()]
        incoming.downbeats = [t + 1.25 for t in incoming.downbeats or ()]
        logger = logging.getLogger(__name__)
        ctx = build_transition_context(outgoing, incoming, 45.0, logger)
        ctx = dataclasses.replace(
            ctx,
            kick_out=((0.0, 45.0),),
            kick_in=((0.0, 1.1),) if case == "kicks" else (),
            vocal_out_scoring=VocalMask([(41.2, 42.0)] if case == "collision" else []),
            vocal_in_scoring=VocalMask([(0.1, 1.3 if case == "collision" else 6.0)]),
        )
        if case == "unknown":
            ctx = dataclasses.replace(ctx, vocal_out_scoring=None)
        if case == "fleeting":
            ctx = dataclasses.replace(ctx, vocal_in_scoring=VocalMask([(0.0, 0.8)]))
        if case == "pause":
            incoming.rms_energy = [0.5] * 8 + [0.0] * 16 + [0.5] * 1776
        if case == "late-band":
            # The singer is already audible while the backing is still building.
            incoming.rms_energy = [0.25] * 45 + [0.5] * 1755
            ctx = dataclasses.replace(ctx, natural_entry=6.0)
        spec = CandidateSpec(ctx.tier, 1, None, None, style=style, ideal_bars=1)
        only = CandidateFactory(ctx, logger).build(spec)
        assert only is not None
        assert only.plan.fadein_trim_start == 1.25

        chosen = _pick(ctx, only).candidate

        assert chosen.plan.fadein_trim_start == (0.0 if case in ("singing", "late-band") else 1.25)
        assert chosen.plan.style is style
        assert chosen.plan.crossfade_duration == only.plan.crossfade_duration
        assert chosen.plan.outgoing_end == only.plan.outgoing_end

    def test_recovering_a_pickup_cannot_leave_the_cut_in_a_pause(self) -> None:
        """An earlier cue can expose silence even when the fade length stays the same."""
        ctx = dataclasses.replace(
            _overlap_context(),
            tier=TransitionTier.QUICK_FADE,
            vocal_in_scoring=VocalMask([(0.1, 2.0)]),
            natural_entry=7.0,
        )
        ctx.incoming.analysis.duration = 60.0
        ctx.incoming.analysis.rms_energy = [1.0] * 2 + [0.0] * 5 + [1.0] * 53
        late = build_test_candidate(duration=4.0, fade_end=45.0, fadein_trim=3.5, tier=ctx.tier)
        early = build_test_candidate(duration=4.0, fade_end=45.0, fadein_trim=0.0, tier=ctx.tier)

        assert _pick(ctx, late, early).candidate is late

    @pytest.mark.parametrize(
        ("phrase", "cue", "restore"),
        [((1.85, 5.0), 2.6, True), ((0.1, 1.9), 2.6, False), ((0.1, 5.0), 1.8, False)],
    )
    def test_an_opening_phrase_can_start_under_the_quiet_intro(
        self, phrase: tuple[float, float], cue: float, restore: bool
    ) -> None:
        """Recover the pickup to the first line but leave quiet background voices alone."""
        ctx = dataclasses.replace(
            _overlap_context(),
            tier=TransitionTier.QUICK_FADE,
            segue=segue_facts(0.0, 2.34),
            vocal_in_scoring=VocalMask([phrase]),
        )
        late = build_test_candidate(
            bars=2, ideal=2, duration=4.0, fade_end=45.0, fadein_trim=cue, tier=ctx.tier
        )
        early = dataclasses.replace(
            late,
            spec=dataclasses.replace(late.spec, entry_s=0.0),
            plan=dataclasses.replace(late.plan, fadein_trim_start=0.0),
        )

        assert _pick(ctx, late, early).candidate is (early if restore else late)

    def test_preserve_the_cut_a_shorter_filter_replaced(self) -> None:
        """The dressed transition still reports the cut that lost on kick clash."""
        ctx = dataclasses.replace(
            _overlap_context(),
            tier=TransitionTier.QUICK_FADE,
            kick_in=((0.0, 8.0),),
            kick_out=((37.0, 45.0),),
        )
        cut = build_test_candidate(duration=8.0, fade_end=45.0, tier=ctx.tier, rhythm_clash=1.5)
        long, short = _filter_pair()

        result = _pick(ctx, cut, long, short)

        assert result.candidate is short
        assert result.replaced_cut is cut

    @pytest.mark.parametrize(
        ("end", "quiet_head", "shorten"),
        [(41.0, 0.0, True), (44.0, 0.0, False), (45.0, 0.0, True), (45.0, 1.5, False)],
    )
    def test_short_filter_under_a_lone_closing_line(
        self, end: float, quiet_head: float, shorten: bool
    ) -> None:
        """Only a vocal that reaches the shorter sweep needs room to finish."""
        ctx = dataclasses.replace(
            _overlap_context(),
            tier=TransitionTier.QUICK_FADE,
            vocal_out_scoring=VocalMask([(37.0, end)]),
            vocal_in_scoring=VocalMask([]),
            kick_out=((37.0, 45.0),),
            kick_in=((0.0, 8.0),),
            segue=segue_facts(0.0, quiet_head),
        )
        long, short = _filter_pair()

        assert _pick(ctx, long, short).candidate is (short if shorten else long)

    def test_a_lone_line_does_not_extend_two_busy_rhythms(self) -> None:
        """Use the outgoing tail in media time and require evidence from both tracks."""
        times = np.arange(1800) * 240.0 / 1800
        ending = np.where(times >= 232.0, 0.5, np.where(times < 60.0, 0.0, 0.2))
        opening = np.where(times < 8.0, 0.5, 0.1)
        ctx = dataclasses.replace(
            _overlap_context(),
            buffer_offset=195.0,
            tier=TransitionTier.QUICK_FADE,
            vocal_out_scoring=VocalMask([(38.0, 44.0)]),
            vocal_in_scoring=VocalMask([]),
            kick_out=((37.0, 45.0),),
            kick_in=((0.0, 8.0),),
            outgoing_profile=build_band_profile(analysis_with_bands(ending, 0.1, 0.1, ending)),
            incoming_profile=build_band_profile(analysis_with_bands(opening, 0.1, 0.1, opening)),
        )
        long, short = _filter_pair()

        assert _pick(ctx, long, short).candidate is short

        for low, high in (
            (0.0, opening),
            (opening, 0.0),
            (opening, np.where(times < 8.0, 0.0, 0.1)),
        ):
            sparse = build_band_profile(analysis_with_bands(low, 0.1, 0.1, high))
            assert (
                _pick(dataclasses.replace(ctx, incoming_profile=sparse), long, short).candidate
                is long
            )

    def test_a_shorter_segue_must_still_cover_the_cut(self) -> None:
        """A clashing key cannot reopen a segue below the replacement floor."""
        ctx = dataclasses.replace(_overlap_context("F#"), tier=TransitionTier.QUICK_FADE)
        cut = build_test_candidate(duration=8.0, fade_end=45.0, tier=ctx.tier)

        long, medium, short = _segue(15.0), _segue(9.0), _segue(5.0)

        assert _pick(ctx, cut, long, medium, short).candidate is medium

    @pytest.mark.parametrize(
        "change",
        ["none", "rises", "voice", "lead", "late", "snapped", "missing", "unmeasured", "both-kick"],
    )
    def test_segue_can_begin_under_the_last_bass_phrase(self, change: str) -> None:
        """A longer intro can start before the outgoing bass fades without doubling the leads."""
        mid = 0.9 if change == "lead" else 0.1
        ctx = dataclasses.replace(
            _overlap_context("F#"),
            tier=TransitionTier.QUICK_FADE,
            buffer_offset=195.0,
            mix_out_anchor=40.0 if change == "late" else 34.0,
            full_band_end=37.5 if change == "snapped" else 34.0,
            outgoing_profile=build_band_profile(analysis_with_bands(0.5, 0.4, 0.1, 0.1)),
            incoming_profile=None
            if change == "missing"
            else build_band_profile(analysis_with_bands(0.1, 0.4, mid, 0.1)),
            kick_out=((15.0, 34.0),),
            kick_in=((6.0, 15.0),) if change == "both-kick" else (),
            in_kickless=change != "both-kick",
            out_kickless=False,
            vocal_out_scoring=VocalMask([(30.0, 32.0)] if change == "voice" else []),
            vocal_in_scoring=VocalMask([]),
        )
        if change == "unmeasured":
            assert ctx.incoming_profile is not None
            ctx.incoming_profile.bar_starts += 16.0
        build = 2 if change == "rises" else 7
        ctx.incoming.analysis.rms_energy = [0.5] * build + [1.0] * (60 - build)
        ctx.incoming.analysis.duration = 60.0
        long, short = _segue(15.0), _segue(10.0)

        assert _pick(ctx, long, short).candidate is (long if change == "none" else short)

    def test_keep_a_quiet_piano_intro_under_the_segue_until_it_builds(self) -> None:
        """Without a groove, the quiet opening needs the outgoing track's support."""
        ctx = dataclasses.replace(
            _overlap_context("F#"),
            tier=TransitionTier.QUICK_FADE,
            segue=segue_facts(0.0, 8.0),
        )
        ctx.incoming.analysis.rms_energy = [0.1] * 8 + [0.45] * 12 + [1.0] * 40
        ctx.incoming.analysis.duration = 60.0
        long, short = _segue(15.0), _segue(11.0)

        assert _pick(ctx, long, short).candidate is long
        assert _pick(dataclasses.replace(ctx, natural_entry=9.0), long, short).candidate is short

    def test_segue_leaves_room_for_the_quiet_tail_after_the_groove(self) -> None:
        """The outgoing music can fade away before a nominally long enough segue ends."""
        ctx = dataclasses.replace(
            _overlap_context("F#"),
            tier=TransitionTier.QUICK_FADE,
            natural_entry=7.0,
            segue=segue_facts(4.5, 0.0, snapped=True),
        )
        ctx.incoming.analysis.duration = 60.0
        ctx.incoming.analysis.rms_energy = [0.5] * 8 + [1.0] * 52
        long, medium, short = _segue(15.0), _segue(12.0), _segue(10.0)

        assert _pick(ctx, long, medium, short).candidate is medium

    def test_segue_ends_in_a_quiet_passage_after_a_pickup(self) -> None:
        """A few early notes can put the quiet head well before the sustained rise."""
        ctx = dataclasses.replace(
            _overlap_context("F#"),
            tier=TransitionTier.QUICK_FADE,
            segue=segue_facts(0.0, 2.0),
        )
        ctx.incoming.analysis.duration = 60.0
        ctx.incoming.analysis.rms_energy = [0.2] * 2 + [0.5] * 3 + [0.2] * 8 + [1.0] * 47
        long, short = _segue(15.0), _segue(9.0)

        assert _pick(ctx, long, short).candidate is long

    def test_segue_keeps_its_support_through_a_break_with_no_groove(self) -> None:
        """The first few notes and a later rise can both fall inside the shorter segue."""
        ctx = dataclasses.replace(
            _overlap_context("F#"),
            tier=TransitionTier.QUICK_FADE,
            segue=segue_facts(4.0, 2.0, snapped=True),
        )
        ctx.incoming.analysis.duration = 60.0
        ctx.incoming.analysis.rms_energy = [0.1] * 2 + [0.5] * 2 + [0.02] * 6 + [1.0] * 50
        long, short = _segue(15.0), _segue(11.0)

        assert _pick(ctx, long, short).candidate is long

    def test_preserve_the_tempo_match_and_the_original_ending(self) -> None:
        """Neither a different anchor nor a ramp that would lose a kick is comparable."""
        ctx = dataclasses.replace(_overlap_context("F#"), kick_out=((29.0, 34.0),))
        long = build_test_candidate(duration=16.0, fade_end=45.0)
        short = build_test_candidate(duration=8.0, fade_end=45.0, bars=4)
        long.plan.tempo_plan = short.plan.tempo_plan = TempoPlan([(0.0, 1.01)])
        earlier = dataclasses.replace(
            short, plan=dataclasses.replace(short.plan, fade_out_window=36.0)
        )

        assert _pick(ctx, long, short, earlier).candidate is long
