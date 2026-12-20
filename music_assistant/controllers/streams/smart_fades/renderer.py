"""
Smart Fades - Transition renderer.

The renderer is the DJ's hands: it picks the tools from the filter toolset
(``filters.py``) that realize a ``TransitionPlan``, and produces the
``CrossfadeTimingInfo`` breakdown.  This is the only place where bytes
re-enter: the plan is sized in seconds, the renderer reconciles it with the
actual buffer lengths and drives both the blend overlap and the timing
bookkeeping from that one reconciled value.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from music_assistant.controllers.streams.smart_fades.filters import (
    MIX_CEILING_DB,
    EchoOutFilter,
    FadeInTrimFilter,
    FadeOutTrimFilter,
    Filter,
    GradualTimeStretchFilter,
    HighPassSweepFilter,
    PeakFilter,
    ShelfFilter,
    ShelfType,
    StreamingCrossfadeFilter,
)
from music_assistant.controllers.streams.smart_fades.models import (
    CrossfadeTimingInfo,
    ShelfSchedule,
    SmartFadeNotApplicable,
    TransitionPlan,
    TransitionStyle,
)

if TYPE_CHECKING:
    from music_assistant_models.media_items import AudioFormat

# Commands take effect at a frame boundary (up to 93 ms at 44.1 kHz).
# Leave room for that frame and the limiter's 50 ms release before the
# outgoing input ends. amix can stop advancing timestamps at that point.
_LIMITER_MARGIN_SECONDS = 0.15


class TransitionRenderer:
    """Renders a ``TransitionPlan`` into an FFmpeg filter chain and timing info."""

    def __init__(self, logger: logging.Logger) -> None:
        """Initialize the renderer."""
        self.logger = logger

    def render(
        self,
        plan: TransitionPlan,
        pcm_format: AudioFormat,
        fade_in_bytes_len: int,
    ) -> tuple[list[Filter], CrossfadeTimingInfo]:
        """
        Build the filter chain and timing info for a transition plan.

        :param plan: The transition plan to render.
        :param pcm_format: PCM format of both input buffers and the output.
        :param fade_in_bytes_len: Length in bytes of the incoming track's head buffer.
        :raises SmartFadeNotApplicable: When the buffers leave no samples to crossfade.
        """
        fade_out_seconds = plan.fade_out_window - plan.tempo_plan.savings_until(
            plan.fade_out_window
        )
        fade_in_seconds = fade_in_bytes_len / pcm_format.pcm_sample_size
        fadein_trimmed = plan.fadein_trim_start or 0.0
        # A short head can end at or before the planned cue. FFmpeg needs at
        # least one sample, so fall back while both input buffers are intact.
        crossfade_samples = int(
            min(
                plan.crossfade_duration,
                fade_out_seconds,
                fade_in_seconds - fadein_trimmed,
            )
            * pcm_format.sample_rate
        )
        if crossfade_samples <= 0:
            raise SmartFadeNotApplicable("No overlap left after trimming the buffers")
        crossfade_seconds = crossfade_samples / pcm_format.sample_rate
        pre_crossfade_samples = int(
            max(0.0, fade_out_seconds - crossfade_seconds) * pcm_format.sample_rate
        )
        filters = self._build_filters(
            plan, crossfade_samples, pre_crossfade_samples, pcm_format.sample_rate
        )
        timing = CrossfadeTimingInfo(
            pre_crossfade_duration=max(0.0, fade_out_seconds - crossfade_seconds),
            crossfade_duration=crossfade_seconds,
            fadein_trimmed_duration=fadein_trimmed,
            post_crossfade_duration=max(0.0, fade_in_seconds - fadein_trimmed - crossfade_seconds),
        )
        return filters, timing

    def _build_filters(
        self,
        plan: TransitionPlan,
        crossfade_samples: int,
        pre_crossfade_samples: int,
        sample_rate: int,
    ) -> list[Filter]:
        """Assemble the ordered filter chain from the plan."""
        filters: list[Filter] = []
        # FadeOutTrim first: its cut point is on the untrimmed input timeline
        if plan.fadeout_trim is not None:
            filters.append(
                FadeOutTrimFilter(
                    logger=self.logger,
                    fadeout_end_pos=plan.fadeout_trim.end_pos,
                    trimmed_seconds=plan.fadeout_trim.trimmed_seconds,
                )
            )
        # outgoing shelves and effects before the stretch keep their schedules in
        # musical input time
        self._append_shelf(filters, plan.eq_plan.low_out, "fadeout")
        self._append_shelf(filters, plan.eq_plan.high_out, "fadeout")
        self._append_shelf(filters, plan.eq_plan.mid_out, "fadeout")
        if plan.highpass is not None:
            filters.append(
                HighPassSweepFilter(
                    self.logger,
                    plan.highpass.start_s,
                    plan.highpass.end_s,
                    start_hz=plan.highpass.start_hz,
                    end_hz=plan.highpass.end_hz,
                )
            )
        if plan.echo is not None:
            filters.append(EchoOutFilter(self.logger, plan.echo.cut_s, plan.echo.beat_s))
        if plan.tempo_plan:
            filters.append(GradualTimeStretchFilter(self.logger, plan.tempo_plan.steps))
        if plan.fadein_trim_start is not None:
            filters.append(
                FadeInTrimFilter(logger=self.logger, fadein_start_pos=plan.fadein_trim_start)
            )
        self._append_shelf(filters, plan.eq_plan.low_in, "fadein")
        self._append_shelf(filters, plan.eq_plan.high_in, "fadein")
        self._append_shelf(filters, plan.eq_plan.mid_in, "fadein")
        # the streaming blend is positioned at the planned pre-point, so it can
        # emit while the incoming window is still arriving; the hard cut at the
        # planned end keeps any time-stretch drift out of the incoming audio.
        # Even two equal-power curves can sum above full scale on aligned
        # kicks. Leave extra headroom during the overlap, but release the
        # limiter before rejoining the rest of the incoming track.
        limit_db = MIX_CEILING_DB if plan.echo is not None else None
        limit_window = None
        if plan.style in (
            TransitionStyle.BLEND,
            TransitionStyle.SEGUE,
            TransitionStyle.VOCAL_SEGUE,
            TransitionStyle.BASS_BLEND,
        ):
            start = pre_crossfade_samples / sample_rate
            end = start + crossfade_samples / sample_rate
            limit_db = MIX_CEILING_DB
            limit_window = (max(start, _LIMITER_MARGIN_SECONDS), end - _LIMITER_MARGIN_SECONDS)
        filters.append(
            StreamingCrossfadeFilter(
                logger=self.logger,
                crossfade_samples=crossfade_samples,
                pre_crossfade_samples=pre_crossfade_samples,
                fadeout_curve=plan.fadeout_curve,
                fadein_curve=plan.fadein_curve,
                limit_db=limit_db,
                limit_window=limit_window,
            )
        )
        return filters

    def _append_shelf(
        self, filters: list[Filter], schedule: ShelfSchedule | None, stream_type: str
    ) -> None:
        """Append the matching filter for ``schedule``, or nothing when bypassed (None)."""
        if schedule is None:
            return
        if schedule.shelf_type is ShelfType.PEAK:
            filters.append(
                PeakFilter(
                    logger=self.logger,
                    frequency=schedule.frequency,
                    width_oct=schedule.width_oct,
                    gain_steps=schedule.steps,
                    stream_type=stream_type,
                )
            )
            return
        filters.append(
            ShelfFilter(
                logger=self.logger,
                shelf_type=schedule.shelf_type,
                frequency=schedule.frequency,
                gain_steps=schedule.steps,
                stream_type=stream_type,
            )
        )
