"""Streaming ``LevelCrossFade`` implementation and ``SmartFadesMixer`` builder."""

from __future__ import annotations

import asyncio
import math
from dataclasses import replace
from typing import TYPE_CHECKING, cast

from music_assistant.controllers.streams.audio_buffer import (
    AudioBuffer,
    AudioBufferDiscarded,
    AudioBufferEOF,
)
from music_assistant.controllers.streams.smart_fades.fades import SmartFade
from music_assistant.controllers.streams.smart_fades.level_crossfade.dsp import (
    MAX_IN_TRIM_SEC,
    SMOOTH_MS,
    analyze_incoming_head,
    apply_edge_ramp,
    build_fade_in_curve,
    build_fade_out_curve,
    decode_pcm,
    encode_pcm,
    pcm_bytes_per_sample,
    plan_transition,
    soft_limit,
)
from music_assistant.controllers.streams.smart_fades.models import CrossfadeTimingInfo
from music_assistant.helpers.audio import iter_pcm_slices

if TYPE_CHECKING:
    import logging
    from collections.abc import AsyncGenerator

    import numpy as np
    import numpy.typing as npt
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.controllers.streams.smart_fades.level_crossfade.config import (
        LevelCrossfadeConfig,
        LevelTransitionPlan,
    )


class LevelCrossFade(SmartFade):
    """
    Pure-NumPy level-triggered asymmetric crossfade requiring no FFmpeg subprocess.

    At playback time, ``apply()`` streams audio in three consecutive phases:
      1. **PRE**: untouched outgoing tail bytes before the level cue point.
      2. **OVERLAP**: blended outgoing + incoming chunks (offloaded to a worker thread so
         NumPy math never blocks Music Assistant's asyncio event loop).
      3. **POST**: zero-copy passthrough of remaining incoming track chunks.
    """

    def __init__(
        self,
        logger: logging.Logger,
        config: LevelCrossfadeConfig,
        plan: LevelTransitionPlan,
        pcm_format: AudioFormat,
        fade_in_bytes_len: int,
    ) -> None:
        """
        Initialize a planned level-triggered crossfade.

        :param logger: Logger instance for transition diagnostics.
        :param config: Effective crossfade parameters.
        :param plan: Frame-exact transition plan for this boundary.
        :param pcm_format: Shared PCM format of both input buffers and output.
        :param fade_in_bytes_len: Expected incoming buffer length in bytes.
        """
        super().__init__(logger=logger)
        fmt_token, _, _, frame_size = _pcm_format_info(pcm_format)
        self.config = config
        self.plan = plan
        self.pcm_format = pcm_format
        self.fmt_token = fmt_token
        self.frame_size = frame_size
        self.crossfade_size = plan.overlap_frames * frame_size

        fade_in_seconds = fade_in_bytes_len / pcm_format.pcm_sample_size
        post_seconds = max(0.0, fade_in_seconds - plan.fadein_trim_seconds - plan.overlap_seconds)
        self.timing_info = CrossfadeTimingInfo(
            pre_crossfade_duration=plan.pre_seconds,
            crossfade_duration=plan.overlap_seconds,
            fadein_trimmed_duration=plan.fadein_trim_seconds,
            post_crossfade_duration=post_seconds,
        )

    @property
    def incoming_crossfade_bytes(self) -> int:
        """
        Return exact incoming PCM bytes needed for trim, overlap, and any zero-overlap ramp.

        In flow mode, audio after this window plays untouched from the incoming stream.
        When overlap is zero and leading silence was trimmed, include ``SMOOTH_MS`` of
        audible frames so ``_apply_zero_overlap`` can apply its anti-click fade-in ramp.
        """
        ramp_frames = (
            _fadein_ramp_frames(self.plan, self.pcm_format.sample_rate)
            if self.plan.overlap_frames == 0
            else 0
        )
        return (self.plan.fadein_trim_frames + self.plan.overlap_frames + ramp_frames) * (
            self.frame_size
        )

    def build(
        self,
        fade_out_bytes_len: int,
        fade_in_bytes_len: int,
        pcm_format: AudioFormat,
    ) -> None:
        """No-op: plan and timing_info are already computed during construction."""

    def __repr__(self) -> str:
        """Return compact diagnostic representation of the planned transition."""
        p = self.plan
        return (
            f"<LevelCrossFade[{self.config.preset}]: "
            f"pre={p.pre_seconds:.2f}s overlap={p.overlap_seconds:.2f}s "
            f"out_trim={p.trailing_silence_seconds:.2f}s in_trim={p.fadein_trim_seconds:.2f}s "
            f"trigger={self.config.trigger_db:.0f}dB curve={self.config.fade_out_curve:.1f}>"
        )

    async def apply(
        self,
        fade_out_part: bytes,
        fade_in_part: bytes | AsyncGenerator[bytes],
        pcm_format: AudioFormat,
    ) -> AsyncGenerator[bytes]:
        """
        Stream PRE, blended overlap, and POST PCM chunks in pure NumPy.

        :param fade_out_part: Raw PCM bytes for the outgoing track's tail.
        :param fade_in_part: Raw PCM bytes or async generator for the incoming track's head.
        :param pcm_format: Audio format of both inputs and the output.
        """
        plan = self.plan
        _, _, _, frame_size = _pcm_format_info(pcm_format)

        pre_bytes = _align_down(min(len(fade_out_part), plan.pre_frames * frame_size), frame_size)
        overlap_bytes = _align_down(
            min(len(fade_out_part) - pre_bytes, plan.overlap_frames * frame_size), frame_size
        )
        trim_in_bytes = plan.fadein_trim_frames * frame_size

        if overlap_bytes == 0:
            async for chunk in self._apply_zero_overlap(
                fade_out_part[:pre_bytes],
                fade_in_part,
                trim_in_bytes=trim_in_bytes,
                pcm_format=pcm_format,
            ):
                yield chunk
            return

        # Phase 1 (PRE): emit untouched outgoing audio lazily in ~1 s slices.
        if pre_bytes > 0:
            for pcm_slice in iter_pcm_slices(fade_out_part[:pre_bytes], pcm_format, 1000):
                yield pcm_slice

        # Phases 2 & 3 (OVERLAP + POST): blend overlap chunks, then stream incoming audio.
        fade_out_view = memoryview(fade_out_part)
        async for chunk in self._apply_overlap(
            fade_out_view[pre_bytes : pre_bytes + overlap_bytes],
            fade_in_part,
            trim_in_bytes=trim_in_bytes,
            pcm_format=pcm_format,
        ):
            yield chunk

    async def _apply_overlap(
        self,
        overlap_bytes: bytes | memoryview,
        fade_in_part: bytes | AsyncGenerator[bytes],
        *,
        trim_in_bytes: int,
        pcm_format: AudioFormat,
    ) -> AsyncGenerator[bytes]:
        """Blend overlapping outgoing and incoming PCM chunks and stream trailing POST audio."""
        fmt_token, channels, sample_rate, frame_size = _pcm_format_info(pcm_format)

        # Pre-apply the outgoing fade-out curve once up front; each incoming chunk then only
        # needs a single in-place add (plus optional fade-in prefix) before re-encoding.
        out_overlap, g_in_prefix = await asyncio.to_thread(
            _prepare_overlap_arrays,
            overlap_bytes,
            fmt_token,
            channels,
            sample_rate,
            self.config,
            self.plan.fadein_trim_frames > 0,
        )
        total_overlap_frames = int(out_overlap.shape[0])
        g_in_len = 0 if g_in_prefix is None else int(g_in_prefix.shape[0])

        trim_remaining = trim_in_bytes
        ov_pos = 0
        # Holds leftover sub-frame bytes when incoming chunks do not land on frame boundaries.
        pending = bytearray()

        async for chunk in _iter_incoming(fade_in_part, pcm_format, slice_bytes=False):
            data, trim_remaining = _consume_trim(memoryview(chunk), trim_remaining)
            if len(data) == 0:
                continue

            if ov_pos < total_overlap_frames:
                in_view, take_frames, trailing = _take_overlap_slice(
                    data, pending, frame_size, total_overlap_frames - ov_pos
                )
                if take_frames == 0:
                    continue

                g_in_slice = (
                    g_in_prefix[ov_pos : min(g_in_len, ov_pos + take_frames)]
                    if g_in_prefix is not None and ov_pos < g_in_len
                    else None
                )
                yield await asyncio.to_thread(
                    _blend_chunk_bytes,
                    out_overlap[ov_pos : ov_pos + take_frames],
                    in_view,
                    g_in_slice,
                    fmt_token,
                    channels,
                )
                ov_pos += take_frames

                post_chunk = _flush_post_remainder(
                    trailing, pending, frame_size, done=ov_pos >= total_overlap_frames
                )
                if post_chunk:
                    yield post_chunk
            elif pending:
                pending.extend(data)
                if flushed := _flush_aligned_pending(pending, frame_size):
                    yield flushed
            elif len(data) == len(chunk):
                # Phase 3 (POST): full-chunk zero-copy passthrough.
                yield chunk
            else:
                yield bytes(data)

        # If the incoming track ended before the planned overlap finished, emit the rest of
        # the already-faded outgoing tail so audio does not cut off abruptly.
        if ov_pos < total_overlap_frames:
            yield await asyncio.to_thread(encode_pcm, out_overlap[ov_pos:], fmt_token)

        if flushed := _flush_aligned_pending(pending, frame_size):
            yield flushed

    async def _apply_zero_overlap(
        self,
        pre_chunk: bytes,
        fade_in_part: bytes | AsyncGenerator[bytes],
        *,
        trim_in_bytes: int,
        pcm_format: AudioFormat,
    ) -> AsyncGenerator[bytes]:
        """Yield gap-trimmed outgoing and incoming audio when overlap is zero."""
        fmt_token, channels, sample_rate, frame_size = _pcm_format_info(pcm_format)

        async for chunk in self._yield_zero_overlap_outgoing(
            pre_chunk,
            fmt_token=fmt_token,
            channels=channels,
            sample_rate=sample_rate,
            frame_size=frame_size,
            pcm_format=pcm_format,
        ):
            yield chunk

        # Apply a short fade-in ramp on the first SMOOTH_MS of incoming audio only when
        # leading silence was actually trimmed, avoiding a click at the splice point.
        trim_remaining = trim_in_bytes
        smooth_bytes_needed = _fadein_ramp_frames(self.plan, sample_rate) * frame_size
        smooth_buf = bytearray()

        async for chunk in _iter_incoming(fade_in_part, pcm_format, slice_bytes=True):
            data, trim_remaining = _consume_trim(memoryview(chunk), trim_remaining)
            if len(data) == 0:
                continue

            if smooth_bytes_needed > 0:
                smooth_buf.extend(data)
                if len(smooth_buf) < smooth_bytes_needed:
                    continue
                ramp_bytes = bytes(smooth_buf[:smooth_bytes_needed])
                yield await asyncio.to_thread(
                    _ramp_bytes,
                    ramp_bytes,
                    fmt_token,
                    channels,
                    sample_rate,
                    fade_in=True,
                )
                rest = bytes(smooth_buf[smooth_bytes_needed:])
                smooth_buf.clear()
                smooth_bytes_needed = 0
                if rest:
                    yield rest
            elif len(data) == len(chunk):
                yield chunk
            else:
                yield bytes(data)

        if usable := _align_down(len(smooth_buf), frame_size):
            yield await asyncio.to_thread(
                _ramp_bytes,
                bytes(smooth_buf[:usable]),
                fmt_token,
                channels,
                sample_rate,
                fade_in=True,
            )

    async def _yield_zero_overlap_outgoing(
        self,
        pre_chunk: bytes,
        *,
        fmt_token: str,
        channels: int,
        sample_rate: int,
        frame_size: int,
        pcm_format: AudioFormat,
    ) -> AsyncGenerator[bytes]:
        """Emit outgoing PRE bytes with an optional anti-click fade-out ramp at the cut."""
        if not pre_chunk:
            return
        if self.plan.trailing_silence_frames > 0:
            smooth_frames = min(
                len(pre_chunk) // frame_size,
                max(1, round(sample_rate * (SMOOTH_MS / 1000.0))),
            )
            head_end = len(pre_chunk) - (smooth_frames * frame_size)
            for pcm_slice in iter_pcm_slices(pre_chunk[:head_end], pcm_format, 1000):
                yield pcm_slice
            yield await asyncio.to_thread(
                _ramp_bytes,
                pre_chunk[head_end:],
                fmt_token,
                channels,
                sample_rate,
                fade_in=False,
            )
            return

        for pcm_slice in iter_pcm_slices(pre_chunk, pcm_format, 1000):
            yield pcm_slice


async def build_level_crossfade(
    *,
    logger: logging.Logger,
    fade_in_streamdetails: StreamDetails,
    fade_out_streamdetails: StreamDetails,
    fade_out_data: bytes,
    fade_in_bytes_len: int,
    pcm_format: AudioFormat,
    config: LevelCrossfadeConfig,
) -> LevelCrossFade | None:
    """
    Build a ``LevelCrossFade`` for ``SmartFadesMixer``, or return ``None`` on error.

    :param logger: Logger instance for transition diagnostics.
    :param fade_in_streamdetails: Stream details for the incoming track.
    :param fade_out_streamdetails: Stream details for the outgoing track.
    :param fade_out_data: PCM buffer of the outgoing track's tail.
    :param fade_in_bytes_len: Expected incoming buffer length in bytes.
    :param pcm_format: Shared PCM format of both input buffers.
    :param config: Effective level-triggered crossfade configuration.
    """
    try:
        fadein_trim_sec, in_peak_db = await _peek_incoming_head(fade_in_streamdetails, logger)
        out_dur = (
            float(fade_out_streamdetails.duration) if fade_out_streamdetails.duration else None
        )
        in_dur = float(fade_in_streamdetails.duration) if fade_in_streamdetails.duration else None

        effective_cfg, plan = await asyncio.to_thread(
            _plan_from_tail_bytes,
            fade_out_data,
            pcm_format,
            fade_in_bytes_len,
            config,
            fadein_trim_sec,
            in_peak_db,
            out_dur,
            in_dur,
        )

        fade = LevelCrossFade(
            logger=logger,
            config=effective_cfg,
            plan=plan,
            pcm_format=pcm_format,
            fade_in_bytes_len=fade_in_bytes_len,
        )
        logger.debug(
            "Built level crossfade [%s]: out_trim=%.2fs in_trim=%.2fs "
            "ref=%.1fdB trig=%.1fdB -> overlap=%.2fs (pre=%.2fs, in_fade=%.0f%%, out_curve=%.1f%s)",
            effective_cfg.preset,
            plan.trailing_silence_seconds,
            plan.fadein_trim_seconds,
            plan.tail_ref_db,
            plan.effective_trigger_db,
            plan.overlap_seconds,
            plan.pre_seconds,
            effective_cfg.fade_in_time_pct,
            effective_cfg.fade_out_curve,
            ", short-track-bypass" if plan.short_track_bypass else "",
        )
    except Exception as err:  # noqa: BLE001 - falls back cleanly to StandardCrossFade
        logger.warning(
            "Level crossfade build failed: %s, falling back to standard crossfade",
            err,
        )
        return None
    return fade


def _fadein_ramp_frames(plan: LevelTransitionPlan, sample_rate: int) -> int:
    """Return anti-click fade-in ramp length in frames after a leading silence cut."""
    if plan.fadein_trim_frames <= 0:
        return 0
    return max(1, round(sample_rate * (SMOOTH_MS / 1000.0)))


def _pcm_format_info(pcm_format: AudioFormat) -> tuple[str, int, int, int]:
    """Return ``(fmt_token, channels, sample_rate, frame_size_bytes)`` for ``pcm_format``."""
    fmt_token = pcm_format.content_type.value.lower()
    channels = int(pcm_format.channels)
    sample_rate = int(pcm_format.sample_rate)
    frame_size = pcm_bytes_per_sample(fmt_token) * channels
    return fmt_token, channels, sample_rate, frame_size


def _align_down(byte_count: int, frame_size: int) -> int:
    """Round ``byte_count`` down to the nearest complete PCM frame boundary."""
    return (byte_count // frame_size) * frame_size


def _consume_trim(data: memoryview, trim_remaining: int) -> tuple[memoryview, int]:
    """Drop up to ``trim_remaining`` leading bytes from ``data``."""
    if trim_remaining <= 0:
        return data, 0
    if len(data) <= trim_remaining:
        return data[len(data) :], trim_remaining - len(data)
    return data[trim_remaining:], 0


def _flush_aligned_pending(pending: bytearray, frame_size: int) -> bytes:
    """Remove and return all complete PCM frames currently buffered in ``pending``."""
    rem_bytes = _align_down(len(pending), frame_size)
    if rem_bytes == 0:
        return b""
    out = bytes(pending[:rem_bytes])
    del pending[:rem_bytes]
    return out


async def _peek_incoming_head(
    fade_in_streamdetails: StreamDetails,
    logger: logging.Logger,
) -> tuple[float, float]:
    """Non-destructively inspect the incoming ``AudioBuffer`` for leading silence."""
    # Never trim leading silence when playback started mid-track via an explicit seek.
    if fade_in_streamdetails.seek_position:
        return 0.0, 0.0

    audio_buffer = cast("AudioBuffer | None", fade_in_streamdetails.buffer)
    if audio_buffer is None:
        return 0.0, 0.0

    try:
        fmt_token, channels, sample_rate, _ = _pcm_format_info(audio_buffer.pcm_format)
    except ValueError as err:
        logger.debug("Level crossfade cannot inspect incoming format: %s", err)
        return 0.0, 0.0

    # Read only already-buffered prefix chunks (plus a short bounded wait) so inspecting
    # incoming silence never stalls track playback on slow remote streams.
    max_chunks = max(1, math.ceil(MAX_IN_TRIM_SEC) + 1)
    resident = audio_buffer.seconds_available
    chunks_to_read = max(1, min(max_chunks, resident if resident > 0 else 2))

    raw_chunks = bytearray()
    for idx in range(chunks_to_read):
        timeout = 0.35 if idx >= resident else 0.1
        try:
            chunk = await asyncio.wait_for(
                audio_buffer.read_chunk_for_analysis(idx), timeout=timeout
            )
        except AudioBufferEOF, AudioBufferDiscarded, TimeoutError:
            break
        if not chunk:
            break
        raw_chunks.extend(chunk)

    if not raw_chunks:
        return 0.0, 0.0

    try:
        return await asyncio.to_thread(
            _analyze_incoming_bytes, raw_chunks, fmt_token, channels, sample_rate
        )
    except ValueError as err:
        logger.debug("Level crossfade incoming head analysis failed: %s", err)
        return 0.0, 0.0


def _analyze_incoming_bytes(
    raw_bytes: bytes | bytearray,
    fmt_token: str,
    channels: int,
    sample_rate: int,
) -> tuple[float, float]:
    """Decode incoming PCM bytes and analyze leading silence (worker-thread helper)."""
    head_arr = decode_pcm(raw_bytes, fmt_token, channels, copy=False)
    return analyze_incoming_head(head_arr, sample_rate)


def _plan_from_tail_bytes(
    fade_out_data: bytes,
    pcm_format: AudioFormat,
    fade_in_bytes_len: int,
    config: LevelCrossfadeConfig,
    fadein_trim_sec: float,
    in_peak_db: float,
    out_dur: float | None,
    in_dur: float | None,
) -> tuple[LevelCrossfadeConfig, LevelTransitionPlan]:
    """Decode outgoing tail bytes and compute the transition plan (worker-thread helper)."""
    fmt_token, channels, sample_rate, frame_size = _pcm_format_info(pcm_format)
    tail_samples = decode_pcm(fade_out_data, fmt_token, channels, copy=False)
    tail_seconds = tail_samples.shape[0] / float(sample_rate) if sample_rate > 0 else 0.0

    effective_cfg = (
        replace(config, max_overlap_sec=tail_seconds)
        if tail_seconds > 0.0 and config.max_overlap_sec > tail_seconds
        else config
    )
    plan = plan_transition(
        tail_samples,
        sample_rate,
        effective_cfg,
        max_fade_in_frames=fade_in_bytes_len // frame_size,
        fadein_trim_seconds=fadein_trim_sec,
        in_peak_db=in_peak_db,
        out_track_duration_sec=out_dur,
        in_track_duration_sec=in_dur,
    )
    return effective_cfg, plan


def _prepare_overlap_arrays(
    overlap_bytes: bytes | memoryview,
    fmt_token: str,
    channels: int,
    sample_rate: int,
    cfg: LevelCrossfadeConfig,
    apply_cut_smoothing: bool,
) -> tuple[npt.NDArray[np.float32], npt.NDArray[np.float32] | None]:
    """Pre-fade outgoing overlap audio in place and compute only the non-unity incoming gain prefix."""
    import numpy as np  # noqa: PLC0415

    out_overlap = decode_pcm(overlap_bytes, fmt_token, channels, copy=True)
    n_frames = int(out_overlap.shape[0])
    if n_frames == 0:
        return out_overlap, None
    g_out = build_fade_out_curve(n_frames, cfg)
    out_overlap *= g_out[:, np.newaxis]

    # When incoming fade-in is 0% (radio default), gain is 1.0 across the entire overlap
    # except for an optional anti-click ramp at the start; returning only the non-unity
    # prefix skips multiplying by 1.0 on every subsequent incoming chunk.
    frac = min(1.0, max(0.0, cfg.fade_in_time_pct / 100.0))
    fade_frames = round(n_frames * frac)
    if fade_frames <= 1:
        if apply_cut_smoothing:
            smooth_n = min(n_frames, max(1, round(sample_rate * (SMOOTH_MS / 1000.0))))
            return out_overlap, np.linspace(0.0, 1.0, smooth_n, dtype=np.float32)
        return out_overlap, None

    g_in = build_fade_in_curve(n_frames, cfg, sample_rate, apply_cut_smoothing=apply_cut_smoothing)
    return out_overlap, g_in[:fade_frames]


def _blend_chunk_bytes(
    out_slice: npt.NDArray[np.float32],
    in_bytes: bytes | memoryview,
    g_in_slice: npt.NDArray[np.float32] | None,
    fmt_token: str,
    channels: int,
) -> bytes:
    """Decode incoming chunk, blend in place into pre-faded outgoing slice, and re-encode."""
    import numpy as np  # noqa: PLC0415

    in_slice = decode_pcm(in_bytes, fmt_token, channels, copy=False)
    if g_in_slice is None or g_in_slice.size == 0:
        out_slice += in_slice
    elif g_in_slice.shape[0] < in_slice.shape[0]:
        k = int(g_in_slice.shape[0])
        out_slice[:k] += in_slice[:k] * g_in_slice[:, np.newaxis]
        out_slice[k:] += in_slice[k:]
    else:
        out_slice += in_slice * g_in_slice[:, np.newaxis]
    soft_limit(out_slice, in_place=True)
    return encode_pcm(out_slice, fmt_token)


def _ramp_bytes(
    raw: bytes | memoryview,
    fmt_token: str,
    channels: int,
    sample_rate: int,
    *,
    fade_in: bool,
) -> bytes:
    """Apply an anti-click fade-in or fade-out ramp to raw PCM bytes (worker-thread helper)."""
    arr = decode_pcm(raw, fmt_token, channels, copy=False)
    return encode_pcm(apply_edge_ramp(arr, sample_rate, fade_in=fade_in), fmt_token)


def _take_overlap_slice(
    data: memoryview,
    pending: bytearray,
    frame_size: int,
    remaining_frames: int,
) -> tuple[bytes | memoryview, int, memoryview | None]:
    """Slice frame-aligned incoming overlap bytes without copying when ``pending`` is empty."""
    if pending:
        pending.extend(data)
        avail_frames = len(pending) // frame_size
        if avail_frames == 0:
            return b"", 0, None
        take_frames = min(avail_frames, remaining_frames)
        take_bytes = take_frames * frame_size
        in_view: bytes | memoryview = bytes(pending[:take_bytes])
        del pending[:take_bytes]
        return in_view, take_frames, None

    avail_frames = len(data) // frame_size
    if avail_frames == 0:
        pending.extend(data)
        return b"", 0, None
    take_frames = min(avail_frames, remaining_frames)
    take_bytes = take_frames * frame_size
    trailing = data[take_bytes:] if take_bytes < len(data) else None
    return data[:take_bytes], take_frames, trailing


def _flush_post_remainder(
    trailing: memoryview | None,
    pending: bytearray,
    frame_size: int,
    *,
    done: bool,
) -> bytes:
    """Stash unaligned overlap remainder or flush aligned POST bytes once overlap finishes."""
    if trailing is not None:
        if not done:
            pending.extend(trailing)
            return b""
        rem_bytes = _align_down(len(trailing), frame_size)
        if rem_bytes < len(trailing):
            pending.extend(trailing[rem_bytes:])
        return bytes(trailing[:rem_bytes]) if rem_bytes > 0 else b""

    if done and pending:
        return _flush_aligned_pending(pending, frame_size)
    return b""


async def _iter_incoming(
    fade_in_part: bytes | AsyncGenerator[bytes],
    pcm_format: AudioFormat,
    *,
    slice_bytes: bool,
) -> AsyncGenerator[bytes]:
    """Iterate incoming PCM chunks uniformly whether supplied as bytes or an async generator."""
    if isinstance(fade_in_part, (bytes, bytearray, memoryview)):
        raw = bytes(fade_in_part)
        if slice_bytes:
            for pcm_slice in iter_pcm_slices(raw, pcm_format, 1000):
                yield pcm_slice
        else:
            yield raw
    else:
        async for chunk in fade_in_part:
            if chunk:
                yield chunk
