"""
Smart Fades - immutable per-transition context.

A ``TransitionContext`` is every PER-TRANSITION FACT a planner needs: the two
decks, their band profiles, the outgoing tail's energy/kick anchors and audible
boundary, the chosen tier, the vocal-activity masks and the coda/fade-onset
detections. None of it depends on a candidate's chosen overlap length or
re-anchor - those anchor-DEPENDENT derivations (re-anchored grids, trims) are
a candidate factory's job. It is built once, frozen: a value every candidate
build reads from but never mutates.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from music_assistant.constants import VERBOSE_LOG_LEVEL
from music_assistant.controllers.streams.smart_fades.bands import (
    build_band_profile,
    detect_low_groove_entry,
    detect_low_mix_out,
    first_kick_bar,
    kick_runs,
    window_duty,
)
from music_assistant.controllers.streams.smart_fades.helpers import (
    MIN_EFFECTIVE_FADE_BUFFER,
    SEGUE_ENERGY_FRACTION,
    SMART_CROSSFADE_DURATION,
    detect_effective_audio_end,
    detect_groove_entry,
    detect_mix_out_point,
    detect_rise_point,
    extrapolate_downbeats,
    keys_compatible,
    local_bpm,
)
from music_assistant.controllers.streams.smart_fades.models import (
    Deck,
    QuickFadeTrigger,
    SmartFadeNotApplicable,
    TransitionStyle,
    TransitionTier,
)
from music_assistant.controllers.streams.smart_fades.structure import (
    detect_coda_zone,
    detect_mastered_fadeout,
)
from music_assistant.controllers.streams.smart_fades.vocal import (
    DEFAULT_VOCAL_CONFIG,
    VocalMask,
    build_vocal_windows,
    mask_saturated,
    parse_vocal_probabilities,
)

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

    from music_assistant.controllers.streams.smart_fades.models import BandProfile
    from music_assistant.controllers.streams.smart_fades.structure import CodaZone
    from music_assistant.controllers.streams.smart_fades.vocal import (
        VocalHysteresisConfig,
        VocalTimeline,
    )
    from music_assistant.models.audio_analysis import AudioAnalysisData

# Only apply time stretching if BPM difference is < this %
# (a larger tempo change on the outgoing track is clearly audible)
TIME_STRETCH_BPM_PERCENTAGE_THRESHOLD: float = 6.0
# Above this tempo gap (percent) the ramp is audible, so a blend needs the incoming beat to match
_OPENING_BEAT_GAP_PERCENT: float = 3.0
# The incoming track opens on its beat when its kick plays in one of its first this many bars
_OPENING_BEAT_BARS: int = 2

# A track qualifies for kick-following anchors when its median active-bar
# low-band power fraction reaches this share of its total power
_LOW_TIMING_ELIGIBILITY: float = 0.10
# Reference multiplier a bar's low power must reach to count as "kick present"
_LOW_ANCHOR_BAR_FRACTION: float = 0.5
# Beyond this many outgoing bars of disagreement with the full-band anchor,
# the low anchor is untrustworthy and the full-band anchor wins
_LOW_ANCHOR_DIVERGENCE_BARS: int = 16

# Mastered-fadeout gates: engineered fades run 5-15s past -10dB with a
# frozen spectrum (a post-mix gain ramp); musical decrescendos rarely
# exceed ~6dB and re-orchestrate (band fractions move)
_FADE_MIN_BARS: int = 4
_FADE_DROP_DB: float = 10.0
_FADE_MONOTONE_SHARE: float = 0.8
_FADE_JITTER_DB: float = 0.5
_FADE_FRAC_DRIFT: float = 0.15
_FADE_AUDIBLE_FLOOR: float = 0.01
_FADE_FRAC_FLOOR: float = 0.10
# Coda gates: the bed must still carry audible program under an
# equal-power fade; one musical gesture minimum; designed outros sustain
# while any fade halves across the zone
_CODA_TOTAL_FLOOR: float = 0.15
_CODA_MIN_SECONDS: float = 4.0
_CODA_MIN_BARS: int = 2
_CODA_LEVEL_HOLD: float = 0.5

# Longest segue overlap; also the edge window the kickless check reads
SEGUE_MAX_SECONDS: float = 15.0
# A deck's edge is kickless when at most this share of its bars carries a kick
_KICKLESS_DUTY_MAX: float = 0.125
# A segue point snaps to a downbeat only when the 4 downbeats before it are this regular
_SNAP_GRID_STD_MAX: float = 0.1
# a downbeat this close to a segue point sits on it (RMS bins are ~0.1 s wide)
_SNAP_SLACK_S: float = 0.05
# Past this tempo gap (percent) an echo out suits a short transition better than a filter out
_ECHO_OUT_MIN_GAP_PERCENT: float = 20.0


@dataclass(frozen=True, slots=True)
class SegueFacts:
    """Where the outgoing tail and the incoming head are quiet enough to overlap."""

    # Measured lengths before snapping the cue points inside the quiet material.
    measured_tail: float
    measured_head: float
    # seconds below the segue level before the audible end; the whole room when
    # the buffer is quiet throughout
    quiet_tail: float
    # seconds of the incoming head below the segue level
    quiet_head: float
    # the quiet tail starts on a downbeat of a regular grid
    snapped_out: bool
    # quiet tail plus quiet head, capped to the segue maximum and the room
    overlap: float


@dataclass(frozen=True, slots=True)
class TransitionContext:
    """
    Every per-transition fact a planner needs, computed once and never mutated.

    All buffer-local times share one origin: the outgoing track's
    ``buffer_offset`` media position. ``outgoing``/``incoming`` carry the
    unmasked (only dropped-before-buffer beats removed) beat grids; a
    candidate factory masks them to whichever anchor it is building.
    """

    outgoing: Deck
    incoming: Deck
    outgoing_profile: BandProfile | None
    incoming_profile: BandProfile | None
    buffer_duration: float
    buffer_offset: float
    audio_end: float
    # The kick-aware anchor sets the tier and cues candidates without an explicit anchor.
    default_anchor: float
    # The full-band anchor estimates when the outgoing music stops masking a
    # new vocal. Generators still use the kick-aware default anchor.
    mix_out_anchor: float | None
    kick_anchor: float | None
    fade_onset: float | None
    coda_zone: CodaZone | None
    tier: TransitionTier
    cross_meter: bool
    bpm_diff_percent: float
    vocal_out_placement: VocalMask | None
    vocal_in_placement: VocalMask | None
    vocal_out_scoring: VocalMask | None
    vocal_in_scoring: VocalMask | None
    natural_entry: float
    protective_downbeats: tuple[float, ...]
    # False when both decks read near-continuous vocal over the boundary: such
    # masks carry no structure to plan around (every candidate would collide),
    # so collision-based decisions must abstain rather than veto everything
    vocal_collision_reliable: bool = True
    # what made ``tier`` a quick fade; None when the tier is a blend
    quick_fade_trigger: QuickFadeTrigger | None = None
    # runs of kick bars: outgoing buffer-local up to audio_end, incoming head-local;
    # None without a band profile
    kick_out: tuple[tuple[float, float], ...] | None = None
    kick_in: tuple[tuple[float, float], ...] | None = None
    # the outgoing last / incoming first SEGUE_MAX_SECONDS carry (almost) no kick
    out_kickless: bool = False
    in_kickless: bool = False
    # the incoming kick plays in one of its first bars; True without a band profile
    incoming_opens_on_beat: bool = True
    # None without RMS energy on both decks
    segue: SegueFacts | None = None
    # Snapping the mix-out to the preceding downbeat would leave too little music.
    early_downbeat: bool = False
    # End of sustained full-band energy before aligning to the beat grid.
    full_band_end: float | None = None
    # Seconds available for the incoming cue and overlap together.
    fade_in_duration: float = float(SMART_CROSSFADE_DURATION)

    @property
    def incoming_limit(self) -> float:
        """Allow for float32 downbeat rounding when fitting a cue and its overlap."""
        return self.fade_in_duration + 1e-6

    @property
    def preferred_style(self) -> TransitionStyle:
        """The style this pair should ship: a beatmatchable tier blends, any other pair segues."""
        if self.tier is TransitionTier.QUICK_FADE:
            return TransitionStyle.SEGUE
        return TransitionStyle.BLEND

    @property
    def dressed_style(self) -> TransitionStyle:
        """The dressed style that suits the pair: an echo out across meters or past 20 %."""
        # an echo out overlaps no second meter: the outgoing dry signal stops at its cut
        if self.cross_meter or self.bpm_diff_percent > _ECHO_OUT_MIN_GAP_PERCENT:
            return TransitionStyle.ECHO_OUT
        return TransitionStyle.FILTER_OUT


def build_transition_context(
    fade_out_analysis: AudioAnalysisData,
    fade_in_analysis: AudioAnalysisData,
    buffer_duration: float,
    logger: logging.Logger,
    *,
    fade_in_duration: float | None = None,
) -> TransitionContext:
    """
    Build the immutable per-transition context from the two tracks' analysis.

    Raises ``SmartFadeNotApplicable`` when the outgoing tail has too little audible music.

    :param fade_out_analysis: Analysis data for the outgoing track.
    :param fade_in_analysis: Analysis data for the incoming track.
    :param buffer_duration: Length in seconds of the available fade-out holdback.
    :param logger: Logger for verbose per-transition diagnostics.
    :param fade_in_duration: Available incoming seconds, estimated from the tracks for replays.
    """
    # numpy is imported inside the function to keep it off the server startup path
    import numpy as np  # noqa: PLC0415

    if (
        fade_out_analysis.bpm is None
        or fade_in_analysis.bpm is None
        or fade_out_analysis.beats is None
        or fade_in_analysis.beats is None
    ):
        raise ValueError("AudioAnalysisData must have bpm and beats set for smart crossfade")

    # AudioAnalysisData stores the grids as plain float lists (numpy-free model);
    # the planner works in numpy, so convert once here.
    incoming_beats = np.asarray(fade_in_analysis.beats, dtype=np.float64)
    incoming_downbeats = (
        np.asarray(fade_in_analysis.downbeats, dtype=np.float64)
        if fade_in_analysis.downbeats is not None
        else incoming_beats
    )
    # Only beats within the buffered head are usable for alignment decisions
    head_beats = incoming_beats[incoming_beats <= SMART_CROSSFADE_DURATION]
    incoming = Deck(
        analysis=fade_in_analysis,
        bpm=local_bpm(head_beats, fade_in_analysis.bpm),
        beats=head_beats,
        downbeats=incoming_downbeats[incoming_downbeats <= SMART_CROSSFADE_DURATION],
        beats_per_bar=fade_in_analysis.beats_per_bar or 4,
    )
    outgoing = Deck(
        analysis=fade_out_analysis,
        bpm=fade_out_analysis.bpm,
        # Raw full-track grids; the shift to buffer-local coordinates happens
        # in _cue_outgoing_tail where the actual buffer length is known
        beats=np.asarray(fade_out_analysis.beats, dtype=np.float64),
        downbeats=(
            np.asarray(fade_out_analysis.downbeats, dtype=np.float64)
            if fade_out_analysis.downbeats is not None
            else np.array([], dtype=np.float64)
        ),
        beats_per_bar=fade_out_analysis.beats_per_bar or 4,
    )
    outgoing_profile = build_band_profile(fade_out_analysis)
    incoming_profile = build_band_profile(fade_in_analysis)

    (
        buffer_offset,
        audio_end,
        anchor,
        full_band_anchor,
        kick_anchor,
        grid_beats,
        grid_downbeats,
    ) = _cue_outgoing_tail(outgoing, outgoing_profile, buffer_duration, logger)
    tier_anchor = _snap_anchor(anchor, buffer_duration, grid_downbeats, outgoing)
    early_downbeat = tier_anchor < MIN_EFFECTIVE_FADE_BUFFER
    if early_downbeat:
        # Keep the measured cue. Snapping back can turn a usable tail into
        # a short one, even when the song plays on for several more bars.
        tier_anchor = anchor
    mix_out_anchor = (
        tier_anchor
        if kick_anchor is None
        else _snap_anchor(full_band_anchor, buffer_duration, grid_downbeats, outgoing)
    )
    outgoing = replace(
        outgoing,
        # the outro past the mix-out point is trimmed, so its beats do not set the tempo
        bpm=local_bpm(grid_beats[grid_beats <= tier_anchor], fade_out_analysis.bpm),
        beats=grid_beats,
        downbeats=grid_downbeats,
    )

    # Extrapolated up to the true RMS-audible boundary rather than the (possibly
    # downbeat-snapped) mix_out_anchor, so a later vocal re-anchor can always
    # find a real downbeat between the two
    protective_downbeats = extrapolate_downbeats(
        grid_downbeats,
        buffer_size=audio_end,
        bpm=outgoing.bpm,
        beats_per_bar=outgoing.beats_per_bar,
    )
    # Computed once so every candidate's swap point and reciprocal decision windows agree
    natural_entry = _detect_incoming_entry(incoming, incoming_profile)

    vocal_out_placement, vocal_in_placement, vocal_out_scoring, vocal_in_scoring = (
        _build_vocal_masks(
            fade_out_analysis, fade_in_analysis, outgoing, incoming, buffer_offset, audio_end
        )
    )
    # a saturated pair is either a detector false positive or material where no
    # placement avoids the overlap anyway; either way the guard has nothing to
    # discriminate on and vetoing every candidate would only degrade the fade.
    # The head span follows the incoming track when it is shorter than the
    # buffered head, so a short track's wall-to-wall mask still reads saturated
    head_span = min(
        float(SMART_CROSSFADE_DURATION),
        fade_in_analysis.duration or float(SMART_CROSSFADE_DURATION),
    )
    vocal_collision_reliable = not (
        vocal_out_placement is not None
        and vocal_in_placement is not None
        and mask_saturated(vocal_out_placement, audio_end)
        and mask_saturated(vocal_in_placement, head_span)
    )
    if not vocal_collision_reliable:
        logger.debug("both decks read near-continuous vocal; the collision guard abstains")

    incoming_opens_on_beat = _opens_on_beat(incoming_profile)
    # the tier reads the kick-folded anchor, never the pure full-band
    # mix_out_anchor: a kick-timed track's blendability window ends where its
    # kick dies
    cross_meter, tier, quick_fade_trigger = _choose_tier_with_trigger(
        outgoing, incoming, tier_anchor, incoming_opens_on_beat
    )
    bpm_diff_percent = _bpm_diff_percent(outgoing.bpm, incoming.bpm)

    # fade detection is a per-transition fact regardless of which anchor a
    # candidate later picks; it never touches candidate state
    fade_onset_media = (
        detect_mastered_fadeout(
            outgoing_profile,
            buffer_offset,
            fade_out_analysis.duration or 0.0,
            min_bars=_FADE_MIN_BARS,
            drop_db=_FADE_DROP_DB,
            monotone_share=_FADE_MONOTONE_SHARE,
            jitter_db=_FADE_JITTER_DB,
            frac_drift=_FADE_FRAC_DRIFT,
            audible_floor=_FADE_AUDIBLE_FLOOR,
            frac_floor=_FADE_FRAC_FLOOR,
        )
        if outgoing_profile is not None
        else None
    )
    fade_onset = fade_onset_media - buffer_offset if fade_onset_media is not None else None

    coda_zone = _detect_coda_zone(
        outgoing,
        outgoing_profile,
        vocal_out_placement,
        fade_onset_media,
        buffer_offset,
        tier_anchor,
        fade_out_analysis.duration or 0.0,
    )

    kick_out, kick_in, out_kickless, in_kickless = _kick_facts(
        outgoing_profile, incoming_profile, buffer_offset, audio_end
    )
    segue = _segue_facts(outgoing, incoming, buffer_duration, audio_end)

    if vocal_out_scoring is not None and vocal_in_scoring is not None:
        vocal_coverage = "both"
    elif vocal_out_scoring is not None:
        vocal_coverage = "out"
    elif vocal_in_scoring is not None:
        vocal_coverage = "in"
    else:
        vocal_coverage = "none"
    logger.log(
        VERBOSE_LOG_LEVEL,
        "transition context: tier=%s bpm=%.1f->%.1f (diff=%.1f%%) cross_meter=%s buffer=%.1fs "
        "offset=%.1fs audio_end=%.1fs anchor=%.2f mix_out=%.2f kick=%s fade_onset=%s coda=%s "
        "natural_entry=%.2f vocals=%s kickless=%s/%s quiet_tail=%s quiet_head=%s",
        tier,
        outgoing.bpm,
        incoming.bpm,
        bpm_diff_percent,
        cross_meter,
        buffer_duration,
        buffer_offset,
        audio_end,
        tier_anchor,
        mix_out_anchor,
        kick_anchor,
        fade_onset,
        coda_zone,
        natural_entry,
        vocal_coverage,
        out_kickless,
        in_kickless,
        f"{segue.quiet_tail:.2f}" if segue is not None else None,
        f"{segue.quiet_head:.2f}" if segue is not None else None,
    )

    if fade_in_duration is None:
        # Offline callers lack the stream's exact head. Playback reserves
        # at most the held tail and half of the incoming track.
        fade_in_duration = buffer_duration
        if fade_in_analysis.duration:
            fade_in_duration = min(fade_in_duration, fade_in_analysis.duration / 2)
    return TransitionContext(
        outgoing=outgoing,
        incoming=incoming,
        outgoing_profile=outgoing_profile,
        incoming_profile=incoming_profile,
        buffer_duration=buffer_duration,
        buffer_offset=buffer_offset,
        audio_end=audio_end,
        default_anchor=tier_anchor,
        mix_out_anchor=mix_out_anchor,
        kick_anchor=kick_anchor,
        fade_onset=fade_onset,
        coda_zone=coda_zone,
        tier=tier,
        cross_meter=cross_meter,
        bpm_diff_percent=bpm_diff_percent,
        vocal_out_placement=vocal_out_placement,
        vocal_in_placement=vocal_in_placement,
        vocal_out_scoring=vocal_out_scoring,
        vocal_in_scoring=vocal_in_scoring,
        natural_entry=natural_entry,
        protective_downbeats=tuple(float(x) for x in protective_downbeats),
        vocal_collision_reliable=vocal_collision_reliable,
        quick_fade_trigger=quick_fade_trigger,
        kick_out=kick_out,
        kick_in=kick_in,
        out_kickless=out_kickless,
        in_kickless=in_kickless,
        incoming_opens_on_beat=incoming_opens_on_beat,
        segue=segue,
        early_downbeat=early_downbeat,
        full_band_end=full_band_anchor,
        fade_in_duration=fade_in_duration,
    )


def _cue_outgoing_tail(
    outgoing: Deck,
    outgoing_profile: BandProfile | None,
    buffer_duration: float,
    logger: logging.Logger,
) -> tuple[
    float, float, float, float, float | None, npt.NDArray[np.float64], npt.NDArray[np.float64]
]:
    """
    Find the outgoing energy mix-out points before snapping to a downbeat.

    Returns ``(buffer_offset, audio_end, tier_anchor, mix_out_anchor,
    kick_anchor, grid_beats, grid_downbeats)``. ``tier_anchor`` is the
    kick-FOLDED anchor: applicability and the tier decision key on it, so a
    kick-timed track keeps its (shorter) blendability window.
    ``mix_out_anchor`` (pure full-band) and ``kick_anchor`` (low-band, ``None``
    if ineligible) stay separate facts -
    which one a candidate should start from is a candidate-factory decision.
    ``grid_beats``/``grid_downbeats`` are the unmasked (only dropping
    pre-buffer beats) buffer-local grids, for a later candidate to mask to
    whichever anchor it picks. A tail that mixes out too early to anchor there
    is anchored at its audible end.
    """
    # ACTUAL buffer length, not the constant 45s: the holdback yield loop leaves
    # up to ~1s less depending on chunk boundaries, and every buffer-local
    # coordinate below (mix-out detection, grid shift) must agree on it
    buffer_offset = max(0.0, (outgoing.analysis.duration or 0.0) - buffer_duration)
    silence_end = detect_effective_audio_end(
        outgoing.analysis.rms_energy, outgoing.analysis.duration, buffer_duration
    )
    raw_mix_out = detect_mix_out_point(
        outgoing.analysis.rms_energy,
        outgoing.analysis.duration,
        buffer_duration,
        outgoing.bpm,
        beats_per_bar=outgoing.beats_per_bar,
    )
    kick_anchor = _apply_low_mix_out(outgoing, outgoing_profile, raw_mix_out, buffer_offset)

    # the kick anchor is folded in BEFORE snapping and masking the grids, so
    # applicability and the blendability window (and thus the tier) are
    # kick-aware; the fold stays tier-decision-local
    folded_mix_out = kick_anchor if kick_anchor is not None else raw_mix_out
    if silence_end < MIN_EFFECTIVE_FADE_BUFFER:
        raise SmartFadeNotApplicable(f"outgoing tail is mostly silent ({silence_end:.1f}s audible)")
    if folded_mix_out < MIN_EFFECTIVE_FADE_BUFFER:
        # a quiet but audible musical outro: anchor it at its audible end and plan
        # it like any other tail
        logger.log(
            VERBOSE_LOG_LEVEL,
            "quiet outro: energy mix-out at %.1fs of %.1fs audible; anchoring at the audible end",
            folded_mix_out,
            silence_end,
        )
        tier_anchor = silence_end
    else:
        tier_anchor = min(silence_end, folded_mix_out)

    # Shift fade-out beats from full-track to buffer-local coordinates
    beats = outgoing.beats - buffer_offset
    downbeats = outgoing.downbeats - buffer_offset

    # Unmasked (only dropping pre-buffer beats) grids: a later vocal/coda
    # re-anchor reads from these rather than re-deriving buffer-local coordinates
    grid_beats = beats[beats >= 0.0]
    grid_downbeats = downbeats[downbeats >= 0.0]

    # the RMS-audible boundary: a hard upper bound a later vocal/coda re-anchor
    # may extend the (about to be downbeat-snapped) anchor back up to, never past
    audio_end = min(silence_end, buffer_duration)

    return (
        buffer_offset,
        audio_end,
        tier_anchor,
        min(silence_end, raw_mix_out),
        kick_anchor,
        grid_beats,
        grid_downbeats,
    )


def _snap_anchor(
    anchor: float,
    buffer_duration: float,
    grid_downbeats: npt.NDArray[np.float64],
    outgoing: Deck,
) -> float:
    """Snap a tail anchor back to the last real downbeat within ~2 bars, or to the buffer end."""
    # Sub-half-second slack is not worth trimming: RMS bin granularity is
    # ~0.1-0.2s for typical track lengths, so finer precision is illusory
    if anchor >= buffer_duration - 0.5:
        # Without the trim the rendered stream still ends at buffer_duration,
        # so the anchor must follow it or every schedule lands early
        return buffer_duration
    # Snap the anchor back to the last real downbeat within ~2 bars so the
    # crossfade ends cleanly on the 1 rather than at an arbitrary RMS bin edge
    bar_seconds = outgoing.beats_per_bar * 60.0 / outgoing.bpm
    in_window = grid_downbeats[grid_downbeats <= anchor]
    if len(in_window) and anchor - float(in_window[-1]) < 2 * bar_seconds:
        return float(in_window[-1])
    return anchor


def _apply_low_mix_out(
    outgoing: Deck,
    outgoing_profile: BandProfile | None,
    full_band_mix_out: float,
    buffer_offset: float,
) -> float | None:
    """Return the low-band (kick) mix-out anchor when eligible and trustworthy, else None."""
    if not _is_low_timing_eligible(outgoing_profile):
        return None
    assert outgoing_profile is not None  # narrowed by the eligibility check
    low_mix_out = detect_low_mix_out(outgoing_profile, _LOW_ANCHOR_BAR_FRACTION)
    if low_mix_out is None:
        return None
    low_mix_out_local = low_mix_out - buffer_offset
    bar_seconds = outgoing.beats_per_bar * 60.0 / outgoing.bpm
    divergence_bars = abs(low_mix_out_local - full_band_mix_out) / bar_seconds
    if divergence_bars > _LOW_ANCHOR_DIVERGENCE_BARS:
        return None
    if low_mix_out_local < MIN_EFFECTIVE_FADE_BUFFER:
        return None
    return low_mix_out_local


def _is_low_timing_eligible(profile: BandProfile | None) -> bool:
    """Return True when a track's low band carries enough of its power to time off."""
    import numpy as np  # noqa: PLC0415

    if profile is None:
        return False
    f_low = profile.bar_power["low"][profile.active] / profile.total_power[profile.active]
    return float(np.median(f_low)) >= _LOW_TIMING_ELIGIBILITY


def _detect_incoming_entry(incoming: Deck, incoming_profile: BandProfile | None) -> float:
    """Detect B's groove entry, preferring the kick when B is low-timing eligible."""
    if _is_low_timing_eligible(incoming_profile):
        assert incoming_profile is not None  # narrowed by the eligibility check
        low_entry = detect_low_groove_entry(incoming_profile, _LOW_ANCHOR_BAR_FRACTION)
        if low_entry is not None and low_entry < SMART_CROSSFADE_DURATION:
            return low_entry
    return detect_groove_entry(
        incoming.analysis.rms_energy, incoming.analysis.duration, incoming.downbeats
    )


def _kick_facts(
    outgoing_profile: BandProfile | None,
    incoming_profile: BandProfile | None,
    buffer_offset: float,
    audio_end: float,
) -> tuple[
    tuple[tuple[float, float], ...] | None, tuple[tuple[float, float], ...] | None, bool, bool
]:
    """
    Return ``(kick_out, kick_in, out_kickless, in_kickless)`` for the two decks.

    :param outgoing_profile: The outgoing deck's band profile, if any.
    :param incoming_profile: The incoming deck's band profile, if any.
    :param buffer_offset: Media time where the outgoing buffer starts.
    :param audio_end: Buffer-local RMS-audible boundary.
    """
    kick_out = kick_in = None
    out_kickless = in_kickless = False
    if outgoing_profile is not None:
        end = buffer_offset + audio_end
        kick_out = tuple(
            (left - buffer_offset, right - buffer_offset)
            for left, right in kick_runs(
                outgoing_profile, _LOW_ANCHOR_BAR_FRACTION, buffer_offset, end
            )
        )
        out_duty = window_duty(
            outgoing_profile, "low", end - SEGUE_MAX_SECONDS, end, k=_LOW_ANCHOR_BAR_FRACTION
        )
        out_kickless = out_duty <= _KICKLESS_DUTY_MAX
    if incoming_profile is not None:
        kick_in = tuple(
            kick_runs(
                incoming_profile, _LOW_ANCHOR_BAR_FRACTION, 0.0, float(SMART_CROSSFADE_DURATION)
            )
        )
        in_duty = window_duty(
            incoming_profile, "low", 0.0, SEGUE_MAX_SECONDS, k=_LOW_ANCHOR_BAR_FRACTION
        )
        in_kickless = in_duty <= _KICKLESS_DUTY_MAX
    return kick_out, kick_in, out_kickless, in_kickless


def _opens_on_beat(profile: BandProfile | None) -> bool:
    """Whether a deck's kick plays in its opening bars; True for a deck without band data."""
    if profile is None:
        return True
    first = first_kick_bar(profile, _LOW_ANCHOR_BAR_FRACTION)
    return first is not None and first < _OPENING_BEAT_BARS


def _segue_facts(
    outgoing: Deck, incoming: Deck, buffer_duration: float, audio_end: float
) -> SegueFacts | None:
    """
    Measure the outgoing quiet tail and the incoming quiet head, or None without RMS energy.

    :param outgoing: The outgoing deck, with buffer-local grids.
    :param incoming: The incoming deck, with head-local grids.
    :param buffer_duration: Length in seconds of the fade-out holdback.
    :param audio_end: Buffer-local RMS-audible boundary.
    """
    out_a, in_a = outgoing.analysis, incoming.analysis
    if not (out_a.rms_energy and in_a.rms_energy and out_a.duration and in_a.duration):
        return None
    raw_point = detect_mix_out_point(
        out_a.rms_energy,
        out_a.duration,
        buffer_duration,
        outgoing.bpm,
        fraction=SEGUE_ENERGY_FRACTION,
        beats_per_bar=outgoing.beats_per_bar,
    )
    raw_rise = detect_rise_point(
        in_a.rms_energy,
        in_a.duration,
        incoming.bpm,
        SEGUE_ENERGY_FRACTION,
        beats_per_bar=incoming.beats_per_bar,
    )
    # each point snaps into its own quiet side only, so no loud bar counts as quiet,
    # and only to a detected downbeat: an extrapolated grid is regular by construction
    point, snapped_out = _snap_segue_point(
        min(raw_point, audio_end),
        outgoing.downbeats[outgoing.downbeats <= audio_end],
        outgoing.beats_per_bar * 60.0 / outgoing.bpm,
        later=True,
    )
    quiet_head, _ = _snap_segue_point(
        raw_rise, incoming.downbeats, incoming.beats_per_bar * 60.0 / incoming.bpm, later=False
    )
    quiet_tail = audio_end - point
    return SegueFacts(
        measured_tail=max(0.0, audio_end - raw_point),
        measured_head=raw_rise,
        quiet_tail=quiet_tail,
        quiet_head=quiet_head,
        snapped_out=snapped_out,
        overlap=min(quiet_tail + quiet_head, SEGUE_MAX_SECONDS, audio_end),
    )


def _snap_segue_point(
    point: float, downbeats: npt.NDArray[np.float64], bar_seconds: float, *, later: bool
) -> tuple[float, bool]:
    """
    Snap a segue point to the nearest downbeat on one side within one bar, on a regular grid only.

    Returns the (possibly snapped) point and whether it snapped.

    :param point: The measured point.
    :param downbeats: The deck's downbeats, in the point's time base.
    :param bar_seconds: Length of one bar of the deck.
    :param later: Snap to a downbeat at or after the point, else at or before it.
    """
    import numpy as np  # noqa: PLC0415

    before = downbeats[downbeats <= point + _SNAP_SLACK_S][-4:]
    if len(before) < 4 or float(np.std(np.diff(before))) >= _SNAP_GRID_STD_MAX:
        return point, False
    if later:
        side = downbeats[(downbeats >= point - _SNAP_SLACK_S) & (downbeats <= point + bar_seconds)]
    else:
        side = downbeats[(downbeats <= point + _SNAP_SLACK_S) & (downbeats >= point - bar_seconds)]
    if not len(side):
        return point, False
    return float(side[np.argmin(np.abs(side - point))]), True


def _build_vocal_masks(
    fade_out_analysis: AudioAnalysisData,
    fade_in_analysis: AudioAnalysisData,
    outgoing: Deck,
    incoming: Deck,
    buffer_offset: float,
    audio_end: float,
) -> tuple[VocalMask | None, VocalMask | None, VocalMask | None, VocalMask | None]:
    """
    Build each deck's placement and scoring vocal masks, per deck.

    :param fade_out_analysis: Analysis row for the outgoing track.
    :param fade_in_analysis: Analysis row for the incoming track.
    :param outgoing: The outgoing deck, for its BPM.
    :param incoming: The incoming deck, for its BPM.
    :param buffer_offset: Media time where the outgoing buffer starts.
    :param audio_end: Buffer-local RMS-audible boundary.

    Returns ``(out_placement, in_placement, out_scoring, in_scoring)``; a deck
    without a validated FireRed timeline yields ``None`` for its two masks.
    """
    out_timeline = parse_vocal_probabilities(fade_out_analysis)
    in_timeline = parse_vocal_probabilities(fade_in_analysis)
    duration = fade_out_analysis.duration or buffer_offset
    config = DEFAULT_VOCAL_CONFIG
    # the scoring variant differs only in padding: padded edges are silence,
    # so they place cuts and anchors but never count as collision
    scoring_config = replace(config, left_padding=0.0, right_padding=0.0)
    return (
        _build_outgoing_mask(out_timeline, duration, config, outgoing, buffer_offset, audio_end),
        _build_incoming_mask(in_timeline, config, incoming),
        _build_outgoing_mask(
            out_timeline, duration, scoring_config, outgoing, buffer_offset, audio_end
        ),
        _build_incoming_mask(in_timeline, scoring_config, incoming),
    )


def _build_outgoing_mask(
    timeline: VocalTimeline | None,
    duration: float,
    config: VocalHysteresisConfig,
    outgoing: Deck,
    buffer_offset: float,
    audio_end: float,
) -> VocalMask | None:
    """
    Build the outgoing deck's buffer-local vocal mask for one config.

    :param timeline: The outgoing deck's validated FireRed timeline, or ``None``.
    :param duration: The outgoing track's media duration in seconds.
    :param config: Hysteresis/padding thresholds for the mask.
    :param outgoing: The outgoing deck, for its BPM.
    :param buffer_offset: Media time where the buffer starts.
    :param audio_end: Buffer-local RMS-audible boundary.
    """
    if timeline is None:
        return None
    media_time_mask = build_vocal_windows(
        timeline.probabilities,
        timeline.frame_duration,
        buffer_offset,
        duration,
        beat_duration=60.0 / outgoing.bpm,
        config=config,
    )
    # shift media time to buffer-local time, then clamp to the RMS-audible
    # boundary: FireRed may never be trusted to extend it, so any window
    # (or trailing sliver of one) past it is simply dropped
    buffer_local = VocalMask(
        windows=[
            (left - buffer_offset, right - buffer_offset) for left, right in media_time_mask.windows
        ]
    )
    return buffer_local.clamped_to(audio_end)


def _build_incoming_mask(
    timeline: VocalTimeline | None, config: VocalHysteresisConfig, incoming: Deck
) -> VocalMask | None:
    """
    Build the incoming deck's head vocal mask for one config.

    :param timeline: The incoming deck's validated FireRed timeline, or ``None``.
    :param config: Hysteresis/padding thresholds for the mask.
    :param incoming: The incoming deck, for its BPM.
    """
    if timeline is None:
        return None
    return build_vocal_windows(
        timeline.probabilities,
        timeline.frame_duration,
        0.0,
        float(SMART_CROSSFADE_DURATION),
        beat_duration=60.0 / incoming.bpm,
        config=config,
    )


def choose_tier(
    outgoing: Deck,
    incoming: Deck,
    tier_anchor: float,
    incoming_opens_on_beat: bool,
) -> tuple[bool, TransitionTier]:
    """
    Pick the transition tier; anything that casts doubt on a long blend picks a shorter one.

    Returns whether the decks' meters differ, and the tier.

    :param outgoing: The outgoing deck, with buffer-local grids.
    :param incoming: The incoming deck, with head-local grids.
    :param tier_anchor: Buffer-local point where the outgoing tail is cued to end.
    :param incoming_opens_on_beat: The incoming kick plays in its opening bars.
    """
    cross_meter, tier, _ = _choose_tier_with_trigger(
        outgoing, incoming, tier_anchor, incoming_opens_on_beat
    )
    return cross_meter, tier


def _choose_tier_with_trigger(
    outgoing: Deck,
    incoming: Deck,
    tier_anchor: float,
    incoming_opens_on_beat: bool,
) -> tuple[bool, TransitionTier, QuickFadeTrigger | None]:
    """Pick the transition tier, plus what made it a quick fade (None for a blend)."""
    cross_meter = outgoing.beats_per_bar != incoming.beats_per_bar
    if cross_meter:
        # no shared bar grid to beatmatch or blend across
        return cross_meter, TransitionTier.QUICK_FADE, QuickFadeTrigger.METER
    bpm_diff_percent = _bpm_diff_percent(outgoing.bpm, incoming.bpm)
    if bpm_diff_percent > TIME_STRETCH_BPM_PERCENTAGE_THRESHOLD:
        return cross_meter, TransitionTier.QUICK_FADE, QuickFadeTrigger.TEMPO
    anchored_downbeats = outgoing.downbeats[outgoing.downbeats <= tier_anchor]
    if not _tail_is_blendable(anchored_downbeats):
        return cross_meter, TransitionTier.QUICK_FADE, QuickFadeTrigger.BEAT_GRID
    if bpm_diff_percent > _OPENING_BEAT_GAP_PERCENT and not incoming_opens_on_beat:
        return cross_meter, TransitionTier.QUICK_FADE, QuickFadeTrigger.INTRO
    out_a, in_a = outgoing.analysis, incoming.analysis
    # the full-blend tier is earned by a verifiable energy anchor: without RMS data
    # the blend could land on a mastered fade-out unnoticed
    if out_a.rms_energy is not None and keys_compatible(out_a.key, out_a.mode, in_a.key, in_a.mode):
        # a non-4/4 meter has no corpus evidence to support a full blend
        if outgoing.beats_per_bar != 4:
            return cross_meter, TransitionTier.TEMPO_BLEND, None
        return cross_meter, TransitionTier.FULL_BLEND, None
    return cross_meter, TransitionTier.TEMPO_BLEND, None


def _tail_is_blendable(downbeats: npt.NDArray[np.float64]) -> bool:
    """Return True when the anchored tail has enough regular downbeats for a blend."""
    import numpy as np  # noqa: PLC0415

    if len(downbeats) < 8:
        return False
    # metronomic grid: research measured 74% of library tails under 0.1s interval std
    return float(np.std(np.diff(downbeats))) < 0.1


def _bpm_diff_percent(outgoing_bpm: float, incoming_bpm: float) -> float:
    """Tempo difference between the two decks as a percentage."""
    return abs(1.0 - incoming_bpm / outgoing_bpm) * 100


def _detect_coda_zone(
    outgoing: Deck,
    outgoing_profile: BandProfile | None,
    vocal_out_placement: VocalMask | None,
    fade_onset_media: float | None,
    buffer_offset: float,
    tier_anchor: float,
    duration: float,
) -> CodaZone | None:
    """Detect a validated outro/coda zone over the buffered tail, if any."""
    if outgoing_profile is None:
        return None
    media_out = _vocal_out_media_mask(vocal_out_placement, buffer_offset)
    tail_start = buffer_offset
    out_saturated = mask_saturated(media_out, max(0.001, duration - tail_start))
    if out_saturated:
        # a saturated (near-continuous vocal) outro supplies no fine structure
        # to distinguish a coda from the rest of the track
        return None
    earliest = _coda_earliest(outgoing, outgoing_profile, media_out, buffer_offset, tier_anchor)
    return detect_coda_zone(
        outgoing_profile,
        media_out,
        earliest,
        fade_onset_media,
        tail_start,
        duration,
        total_floor=_CODA_TOTAL_FLOOR,
        min_seconds=_CODA_MIN_SECONDS,
        min_bars=_CODA_MIN_BARS,
        level_hold=_CODA_LEVEL_HOLD,
    )


def _coda_earliest(
    outgoing: Deck,
    outgoing_profile: BandProfile | None,
    media_out: VocalMask,
    buffer_offset: float,
    tier_anchor: float,
) -> float:
    """Media time before which no coda bar may start: past A's vocal and its kick."""
    lead_end = media_out.last_end()
    kick_end: float | None = None
    if _is_low_timing_eligible(outgoing_profile):
        assert outgoing_profile is not None  # narrowed by the eligibility check
        kick_end = detect_low_mix_out(outgoing_profile, _LOW_ANCHOR_BAR_FRACTION)
        if kick_end is not None:
            # detect_low_mix_out returns the last kick bar's START; the coda
            # begins after that bar rings out
            kick_end += outgoing.beats_per_bar * 60.0 / outgoing.bpm
    if kick_end is None:
        kick_end = buffer_offset + tier_anchor
    return max(lead_end, kick_end)


def _vocal_out_media_mask(vocal_out_placement: VocalMask | None, buffer_offset: float) -> VocalMask:
    """Return the outgoing vocal mask shifted from buffer-local back to media time (coda scope)."""
    if vocal_out_placement is None:
        return VocalMask(windows=[])
    return VocalMask(
        windows=[
            (left + buffer_offset, right + buffer_offset)
            for left, right in vocal_out_placement.windows
        ]
    )
