"""Pure-NumPy PCM conversion, loudness analysis, transition planning, and gain curves."""

from __future__ import annotations

import math
import sys
from typing import TYPE_CHECKING, Final

from music_assistant.controllers.streams.smart_fades.level_crossfade.config import (
    LevelCrossfadeConfig,
    LevelTransitionPlan,
)

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

# Lower bound to prevent math.log10(0) when converting digital silence to decibels.
_MIN_LINEAR: Final[float] = 1e-12

# Sliding RMS loudness envelope geometry (200 ms window advancing in 10 ms hops) and
# percentile used as each outgoing tail's peak-relative reference loudness.
ENVELOPE_WINDOW_MS: Final[float] = 200.0
ENVELOPE_HOP_MS: Final[float] = 10.0
TAIL_REFERENCE_PERCENTILE: Final[float] = 95.0

# Dead-silence trimming thresholds (peak-relative) and anti-click edge ramp length.
TRIM_FALL_DB: Final[float] = -46.0
TRIM_RISE_DB: Final[float] = -24.0
MAX_IN_TRIM_SEC: Final[float] = 4.0
SMOOTH_MS: Final[float] = 20.0

# Quiet-intro protection: if incoming audio stays continuously above -50 dBFS for at
# least 250 ms before the first loud beat, treat it as a musical intro (acoustic guitar,
# piano, ambient pad) and stop trimming leading silence there.
_INTRO_GUARD_FLOOR_DB: Final[float] = -50.0
_INTRO_GUARD_MIN_MS: Final[float] = 250.0

# Transparent soft-clipper parameters keeping summed overlap peaks below full scale.
SOFT_LIMIT_KNEE: Final[float] = 0.95
SOFT_LIMIT_CEILING: Final[float] = 0.999

# Integer PCM full-scale denominators (2^(bits - 1)) used to normalize to [-1.0, 1.0].
_SCALE_S16: Final[float] = float(1 << 15)
_SCALE_S24: Final[float] = float(1 << 23)
_SCALE_S32: Final[float] = float(1 << 31)
_NATIVE_F32_SPEC: Final[str] = "<f4" if sys.byteorder == "little" else ">f4"

# Little-endian PCM formats used by Music Assistant's internal audio pipeline.
_PCM_FORMAT_TABLE: Final[dict[str, tuple[str, int]]] = {
    "f32le": ("<f4", 4),
    "pcm_f32le": ("<f4", 4),
    "s32le": ("<i4", 4),
    "pcm_s32le": ("<i4", 4),
    "s24le": ("s24le", 3),
    "pcm_s24le": ("s24le", 3),
    "s16le": ("<i2", 2),
    "pcm_s16le": ("<i2", 2),
}


def db_to_linear(db: float) -> float:
    """
    Convert decibels to linear amplitude.

    :param db: Level in decibels (0 dB = 1.0 full scale, -6 dB ~= 0.5, -20 dB = 0.1).
    """
    return float(10.0 ** (db / 20.0))


def linear_to_db(linear: float) -> float:
    """
    Convert linear amplitude to decibels.

    :param linear: Non-negative linear amplitude.
    """
    return 20.0 * math.log10(max(float(linear), _MIN_LINEAR))


def pcm_bytes_per_sample(fmt: str) -> int:
    """
    Return the byte width of one PCM sample for a format token.

    :param fmt: Normalized PCM content-type token (e.g. ``pcm_f32le``).
    """
    key = fmt.strip().lower()
    if key not in _PCM_FORMAT_TABLE:
        raise ValueError(f"Unsupported PCM format: {fmt!r}")
    return _PCM_FORMAT_TABLE[key][1]


def decode_pcm(
    data: bytes | bytearray | memoryview,
    fmt: str,
    channels: int,
    *,
    copy: bool = True,
) -> npt.NDArray[np.float32]:
    """
    Decode raw interleaved PCM bytes into a float32 ``(frames, channels)`` array in ``[-1, 1]``.

    :param data: Raw PCM bytes. Trailing partial frames are dropped safely.
    :param fmt: PCM content-type token (``pcm_f32le``, ``pcm_s32le``, ``pcm_s24le``, ``pcm_s16le``).
    :param channels: Channel count of the interleaved audio.
    :param copy: When ``False``, allow returning a read-only zero-copy view for native float32.
    """
    import numpy as np  # noqa: PLC0415

    key = fmt.strip().lower()
    if key not in _PCM_FORMAT_TABLE:
        raise ValueError(f"Unsupported PCM format: {fmt!r}")
    dtype_spec, bps = _PCM_FORMAT_TABLE[key]
    frame_bytes = bps * channels
    usable = (len(data) // frame_bytes) * frame_bytes
    if usable == 0:
        return np.empty((0, channels), dtype=np.float32)

    buf = memoryview(data)[:usable]

    if dtype_spec == "s24le":
        return _decode_s24le(buf, channels)

    # Fast zero-copy path for read-only analysis of native float32 (Music Assistant's
    # default internal pipeline format): avoids allocating a duplicate 20-second array.
    if not copy and dtype_spec == _NATIVE_F32_SPEC:
        return np.frombuffer(buf, dtype=np.float32).reshape(-1, channels)

    arr = np.frombuffer(buf, dtype=np.dtype(dtype_spec))
    if dtype_spec == "<f4":
        out = arr.astype(np.float32, copy=True)
    elif dtype_spec == "<i4":
        out = arr.astype(np.float32)
        out *= np.float32(1.0 / _SCALE_S32)
    elif dtype_spec == "<i2":
        out = arr.astype(np.float32)
        out *= np.float32(1.0 / _SCALE_S16)
    else:
        raise ValueError(f"Unhandled PCM dtype: {dtype_spec}")

    return out.reshape(-1, channels)


def encode_pcm(samples: npt.NDArray[np.float32], fmt: str) -> bytes:
    """
    Encode a float32 ``(frames, channels)`` array back into raw interleaved PCM bytes.

    :param samples: Float32 samples in ``[-1, 1]``.
    :param fmt: Target PCM content-type token.
    """
    import numpy as np  # noqa: PLC0415

    key = fmt.strip().lower()
    if key not in _PCM_FORMAT_TABLE:
        raise ValueError(f"Unsupported PCM format: {fmt!r}")
    if samples.size == 0:
        return b""

    dtype_spec, _ = _PCM_FORMAT_TABLE[key]

    if dtype_spec == _NATIVE_F32_SPEC:
        if samples.dtype == np.float32 and samples.flags.c_contiguous:
            return samples.tobytes()
        return np.ascontiguousarray(samples, dtype=np.float32).tobytes()
    if dtype_spec == "<f4":
        return np.ascontiguousarray(samples, dtype=np.dtype("<f4")).tobytes()

    # Clamp floating-point samples into [-1, 1] before quantizing to integer PCM so
    # values cannot wrap around from +max to -max (digital wrap distortion).
    flat = np.ascontiguousarray(samples, dtype=np.float32).reshape(-1)
    clipped = np.clip(flat, np.float32(-1.0), np.float32(1.0))

    if dtype_spec == "s24le":
        return _encode_s24le(clipped)

    if dtype_spec == "<i4":
        # Use float64 here because float32 only has 24 bits of mantissa precision.
        scaled = np.multiply(clipped, _SCALE_S32 - 1.0, dtype=np.float64)
        np.rint(scaled, out=scaled)
        np.clip(scaled, -2147483648.0, 2147483647.0, out=scaled)
        return scaled.astype(np.dtype("<i4")).tobytes()

    if dtype_spec == "<i2":
        clipped *= np.float32(_SCALE_S16 - 1.0)
        np.rint(clipped, out=clipped)
        np.clip(clipped, -32768.0, 32767.0, out=clipped)
        return clipped.astype(np.dtype("<i2")).tobytes()

    raise ValueError(f"Unhandled PCM dtype: {dtype_spec}")


def detect_trailing_silence_cut(
    tail_samples: npt.NDArray[np.float32],
    sample_rate: int,
) -> int:
    """
    Return the frame index where audible outgoing audio ends.

    :param tail_samples: Outgoing track tail array of shape ``(frames, channels)``.
    :param sample_rate: Sample rate in Hz.
    """
    import numpy as np  # noqa: PLC0415

    n_frames = int(tail_samples.shape[0])
    if n_frames == 0:
        return 0

    threshold = _resolve_silence_threshold(
        TRIM_FALL_DB, peak_amp=_array_peak(tail_samples), floor_db=-64.0
    )

    # Walk backward from the end in 100 ms chunks so we stop immediately on the last audible
    # sound without allocating a full-tail copy. Keep a small SMOOTH_MS safety pad so the
    # cut does not clip the very last decay samples.
    block = max(1, round(sample_rate * 0.100))
    n_blocks = math.ceil(n_frames / block)
    for block_idx in range(n_blocks - 1, -1, -1):
        start = block_idx * block
        end = min(n_frames, start + block)
        chunk = tail_samples[start:end]
        if _array_peak(chunk) >= threshold:
            above = np.flatnonzero(_mono_abs_peak(chunk) >= threshold)
            last_audible = start + int(above[-1]) + 1
            pad = round(sample_rate * (SMOOTH_MS / 1000.0))
            return min(n_frames, last_audible + pad)

    return 0


def analyze_incoming_head(
    head_samples: npt.NDArray[np.float32],
    sample_rate: int,
) -> tuple[float, float]:
    """
    Measure leading silence duration in seconds and peak level on the incoming track.

    :param head_samples: Incoming track prefix array of shape ``(frames, channels)``.
    :param sample_rate: Sample rate in Hz.
    :return: ``(trim_seconds, head_peak_db)``.
    """
    import numpy as np  # noqa: PLC0415

    n_frames = head_samples.shape[0]
    if n_frames == 0:
        return 0.0, -120.0

    head_peak = _array_peak(head_samples)
    head_peak_db = linear_to_db(head_peak)

    # Lower the silence floor proportionally for quiet or ReplayGain-normalized intros
    # (clamped at -52 dBFS) while never raising it above TRIM_RISE_DB.
    threshold = _resolve_silence_threshold(TRIM_RISE_DB, peak_amp=head_peak, floor_db=-52.0)

    max_trim_frames = min(n_frames, round(sample_rate * MAX_IN_TRIM_SEC))
    block = max(1, round(sample_rate * 0.100))
    first_audible: int | None = None
    for start in range(0, max_trim_frames, block):
        end = min(max_trim_frames, start + block)
        chunk = head_samples[start:end]
        if _array_peak(chunk) >= threshold:
            above = np.flatnonzero(_mono_abs_peak(chunk) >= threshold)
            first_audible = start + int(above[0])
            break

    # Nothing exceeded the threshold within MAX_IN_TRIM_SEC: only trim if that trim window
    # itself is genuinely near digital silence (<-55 dBFS), otherwise keep the quiet opening.
    if first_audible is None:
        if _array_peak(head_samples[:max_trim_frames]) < db_to_linear(-55.0):
            return max_trim_frames / sample_rate, head_peak_db
        return 0.0, head_peak_db

    # Intro guard: a delicate opening (solo acoustic guitar, soft piano) can sit below
    # `threshold` when a loud first drum hit sets `head_peak` high. Before trimming up to
    # `first_audible`, check for any continuous >=250 ms audio above -50 dBFS and stop there.
    guard_frames = max(1, round(sample_rate * (_INTRO_GUARD_MIN_MS / 1000.0)))
    if first_audible >= guard_frames:
        sustained = _first_sustained_frame(
            head_samples[:first_audible],
            db_to_linear(_INTRO_GUARD_FLOOR_DB),
            guard_frames,
        )
        if sustained is not None:
            first_audible = sustained

    # Back off by SMOOTH_MS pre-roll so the attack transient of the first note stays intact.
    pre_roll = round(sample_rate * (SMOOTH_MS / 1000.0))
    cut_frame = max(0, first_audible - pre_roll)
    return cut_frame / sample_rate, head_peak_db


def plan_transition(
    tail_samples: npt.NDArray[np.float32],
    sample_rate: int,
    cfg: LevelCrossfadeConfig,
    *,
    max_fade_in_frames: int,
    fadein_trim_seconds: float = 0.0,
    in_peak_db: float = 0.0,
    out_track_duration_sec: float | None = None,
    in_track_duration_sec: float | None = None,
) -> LevelTransitionPlan:
    """
    Compute level-triggered transition cue points for one track boundary.

    :param tail_samples: Outgoing track tail array of shape ``(frames, channels)``.
    :param sample_rate: Sample rate in Hz.
    :param cfg: Level crossfade configuration.
    :param max_fade_in_frames: Available incoming track frames.
    :param fadein_trim_seconds: Leading silence trimmed off the incoming track.
    :param in_peak_db: Peak level of the inspected incoming prefix in dBFS.
    :param out_track_duration_sec: Full outgoing track duration in seconds, if known.
    :param in_track_duration_sec: Full incoming track duration in seconds, if known.
    """
    total_out = tail_samples.shape[0]
    usable_out = detect_trailing_silence_cut(tail_samples, sample_rate)
    trailing_silence = total_out - usable_out
    fadein_trim_frames = min(
        max(0, round(fadein_trim_seconds * sample_rate)),
        max(0, max_fade_in_frames),
    )

    short_track = _is_short_track(cfg, out_track_duration_sec, in_track_duration_sec)
    if usable_out == 0 or not cfg.auto_mix or short_track or cfg.max_overlap_sec <= 0.0:
        return _zero_overlap_plan(
            sample_rate=sample_rate,
            total_out=total_out,
            usable_out=usable_out,
            trailing_silence=trailing_silence,
            fadein_trim_frames=fadein_trim_frames,
            trigger_db=cfg.trigger_db,
            in_peak_db=in_peak_db,
            short_track_bypass=short_track,
        )

    # Measure the outgoing tail's loudness envelope with a sliding RMS window (200 ms wide,
    # advancing every 10 ms) to smooth out individual waveform cycles.
    win_frames = max(1, round(sample_rate * (ENVELOPE_WINDOW_MS / 1000.0)))
    hop_frames = max(1, round(sample_rate * (ENVELOPE_HOP_MS / 1000.0)))
    rms, centers = _windowed_rms(tail_samples[:usable_out], win_frames, hop_frames)
    if rms.size == 0:
        return _zero_overlap_plan(
            sample_rate=sample_rate,
            total_out=total_out,
            usable_out=usable_out,
            trailing_silence=trailing_silence,
            fadein_trim_frames=fadein_trim_frames,
            trigger_db=cfg.trigger_db,
            in_peak_db=in_peak_db,
        )

    # Measure `trigger_db` relative to this song's tail loudness so loud pop songs and
    # quiet acoustic/normalized tracks trigger at the same musical drop-off point.
    tail_ref_db = _compute_tail_reference_db(rms)
    effective_floor_db = max(-64.0, min(TRIM_FALL_DB, tail_ref_db + TRIM_FALL_DB))
    effective_trigger_db = max(effective_floor_db, tail_ref_db + cfg.trigger_db)

    # Find the last moment the outgoing track stays louder than the trigger threshold;
    # everything from that cue point to the trimmed end becomes the overlap window,
    # clamped to [min_overlap, max_overlap] and the audio actually available on both sides.
    cue_frame = _find_level_cue_frame(
        rms, centers, win_frames, usable_out, db_to_linear(effective_trigger_db)
    )
    raw_overlap = usable_out - cue_frame
    min_ov = round(cfg.min_overlap_sec * sample_rate)
    max_ov = round(cfg.max_overlap_sec * sample_rate)
    avail_in = max(0, max_fade_in_frames - fadein_trim_frames)
    overlap_frames = max(0, min(max(min_ov, raw_overlap), max_ov, usable_out, avail_in))

    return LevelTransitionPlan(
        sample_rate=sample_rate,
        total_out_frames=total_out,
        pre_frames=usable_out - overlap_frames,
        overlap_frames=overlap_frames,
        usable_out_frames=usable_out,
        trailing_silence_frames=trailing_silence,
        fadein_trim_frames=fadein_trim_frames,
        tail_ref_db=tail_ref_db,
        effective_trigger_db=effective_trigger_db,
        in_peak_db=in_peak_db,
        short_track_bypass=False,
    )


def build_fade_out_curve(
    num_frames: int,
    cfg: LevelCrossfadeConfig,
) -> npt.NDArray[np.float32]:
    """
    Build the per-frame outgoing gain envelope across the overlap window.

    :param num_frames: Overlap length in PCM frames.
    :param cfg: Level crossfade configuration.
    """
    import numpy as np  # noqa: PLC0415

    if num_frames <= 0:
        return np.empty(0, dtype=np.float32)

    curve_exp = max(1.0, cfg.fade_out_curve)
    ramp = np.linspace(1.0, 0.0, num_frames, dtype=np.float32)
    if curve_exp == 1.0:
        return ramp
    if curve_exp == 2.0:
        ramp *= ramp
        return ramp
    np.power(ramp, np.float32(curve_exp), out=ramp)
    return ramp


def build_fade_in_curve(
    num_frames: int,
    cfg: LevelCrossfadeConfig,
    sample_rate: int,
    *,
    apply_cut_smoothing: bool = False,
) -> npt.NDArray[np.float32]:
    """
    Build the per-frame incoming gain envelope across the overlap window.

    :param num_frames: Overlap length in PCM frames.
    :param cfg: Level crossfade configuration.
    :param sample_rate: Sample rate in Hz.
    :param apply_cut_smoothing: Apply an anti-click ramp when leading silence was trimmed.
    """
    import numpy as np  # noqa: PLC0415

    if num_frames <= 0:
        return np.empty(0, dtype=np.float32)

    frac = min(1.0, max(0.0, cfg.fade_in_time_pct / 100.0))
    fade_frames = round(num_frames * frac)
    if fade_frames <= 1:
        # Default radio/asymmetric behavior: start incoming track immediately at 100%,
        # with only a tiny micro-ramp if leading silence was cut mid-waveform.
        gain = np.ones(num_frames, dtype=np.float32)
        if apply_cut_smoothing:
            smooth_n = min(num_frames, max(1, round(sample_rate * (SMOOTH_MS / 1000.0))))
            gain[:smooth_n] = np.linspace(0.0, 1.0, smooth_n, dtype=np.float32)
        return gain

    ramp = np.linspace(0.0, 1.0, fade_frames, dtype=np.float32)
    if fade_frames < num_frames:
        out = np.empty(num_frames, dtype=np.float32)
        out[:fade_frames] = ramp
        out[fade_frames:] = 1.0
        return out
    return ramp


def soft_limit(
    samples: npt.NDArray[np.float32],
    knee: float = SOFT_LIMIT_KNEE,
    ceiling: float = SOFT_LIMIT_CEILING,
    *,
    in_place: bool = False,
) -> npt.NDArray[np.float32]:
    """
    Apply a transparent soft-clipper that is identity below ``knee`` and bounded by ``ceiling``.

    :param samples: Float32 audio array.
    :param knee: Linear amplitude threshold where soft saturation starts.
    :param ceiling: Asymptotic upper amplitude ceiling.
    :param in_place: Mutate ``samples`` in place when peaks exceed ``knee``.
    """
    import numpy as np  # noqa: PLC0415

    # When two loud tracks sum above 0 dBFS during an overlap, a smooth tanh knee above
    # 0.95 prevents harsh digital flat-top clipping while leaving quieter audio untouched.
    if samples.size == 0 or _array_peak(samples) <= knee:
        return samples
    out = samples if in_place else samples.copy()
    mask = (out > knee) | (out < -knee)
    hot = out[mask]
    knee32 = np.float32(knee)
    headroom32 = np.float32(ceiling - knee)
    limited = knee32 + headroom32 * np.tanh((np.abs(hot) - knee32) / headroom32)
    out[mask] = np.copysign(limited, hot)
    return out


def apply_edge_ramp(
    samples: npt.NDArray[np.float32],
    sample_rate: int,
    *,
    fade_in: bool,
) -> npt.NDArray[np.float32]:
    """
    Apply a short linear anti-click ramp to the start or end of a trimmed audio slice.

    :param samples: Audio array of shape ``(frames, channels)``.
    :param sample_rate: Sample rate in Hz.
    :param fade_in: ``True`` ramps the start up (0 -> 1); ``False`` ramps the end down (1 -> 0).
    """
    import numpy as np  # noqa: PLC0415

    n_frames = samples.shape[0]
    if n_frames == 0:
        return samples
    smooth_n = min(n_frames, max(1, round(sample_rate * (SMOOTH_MS / 1000.0))))
    out = samples.copy()
    ramp = np.linspace(0.0 if fade_in else 1.0, 1.0 if fade_in else 0.0, smooth_n, dtype=np.float32)
    if fade_in:
        out[:smooth_n] *= ramp[:, np.newaxis]
    else:
        out[-smooth_n:] *= ramp[:, np.newaxis]
    return out


def _decode_s24le(buf: memoryview, channels: int) -> npt.NDArray[np.float32]:
    """Unpack little-endian 24-bit signed PCM bytes into float32 samples."""
    import numpy as np  # noqa: PLC0415

    # NumPy has no native 3-byte int24 type. Placing the 3 bytes into the upper 3 bytes of
    # a zero-initialized int32 makes bit 31 the sign bit automatically; scaling by
    # 2^-31 (= 1 / (256 * 2^23)) yields exact signed float32 samples.
    n_samples = len(buf) // 3
    raw = np.frombuffer(buf, dtype=np.uint8).reshape(n_samples, 3)
    padded = np.zeros((n_samples, 4), dtype=np.uint8)
    padded[:, 1:] = raw
    out = padded.view("<i4").ravel().astype(np.float32)
    out *= np.float32(1.0 / (256.0 * _SCALE_S24))
    return out.reshape(-1, channels)


def _encode_s24le(clipped: npt.NDArray[np.float32]) -> bytes:
    """Pack clipped float32 samples into 3-byte little-endian signed 24-bit PCM."""
    import numpy as np  # noqa: PLC0415

    scaled = np.multiply(clipped, _SCALE_S24 - 1.0, dtype=np.float64)
    np.rint(scaled, out=scaled)
    np.clip(scaled, -0x800000, 0x7FFFFF, out=scaled)
    return scaled.astype("<i4").view(np.uint8).reshape(-1, 4)[:, :3].tobytes()


def _resolve_silence_threshold(
    threshold_db: float,
    *,
    peak_amp: float,
    floor_db: float,
) -> float:
    """Translate a peak-relative silence threshold into linear amplitude."""
    abs_thresh = db_to_linear(threshold_db)
    if peak_amp > _MIN_LINEAR:
        return max(db_to_linear(floor_db), min(abs_thresh, peak_amp * abs_thresh))
    return abs_thresh


def _is_short_track(
    cfg: LevelCrossfadeConfig,
    out_dur: float | None,
    in_dur: float | None,
) -> bool:
    """Return True when either track is shorter than the configured minimum duration."""
    if cfg.min_track_duration_sec <= 0.0:
        return False
    return (out_dur is not None and out_dur < cfg.min_track_duration_sec) or (
        in_dur is not None and in_dur < cfg.min_track_duration_sec
    )


def _zero_overlap_plan(
    *,
    sample_rate: int,
    total_out: int,
    usable_out: int,
    trailing_silence: int,
    fadein_trim_frames: int,
    trigger_db: float,
    in_peak_db: float,
    short_track_bypass: bool = False,
) -> LevelTransitionPlan:
    """Construct a gap-trimmed plan with zero overlap."""
    return LevelTransitionPlan(
        sample_rate=sample_rate,
        total_out_frames=total_out,
        pre_frames=usable_out,
        overlap_frames=0,
        usable_out_frames=usable_out,
        trailing_silence_frames=trailing_silence,
        fadein_trim_frames=fadein_trim_frames,
        tail_ref_db=-120.0,
        effective_trigger_db=trigger_db,
        in_peak_db=in_peak_db,
        short_track_bypass=short_track_bypass,
    )


def _compute_tail_reference_db(rms: npt.NDArray[np.float32]) -> float:
    """Estimate the representative loudness of the outgoing tail in dBFS."""
    import numpy as np  # noqa: PLC0415

    # Using the 95th percentile of audible RMS windows (rather than the single loudest
    # sample) ignores isolated drum spikes while accurately reflecting the song's body.
    noise_floor = db_to_linear(TRIM_FALL_DB)
    audible_rms = rms[rms >= noise_floor]
    if audible_rms.size == 0:
        tail_ref_lin = float(np.max(rms))
    else:
        tail_ref_lin = float(np.percentile(audible_rms, TAIL_REFERENCE_PERCENTILE))
    return linear_to_db(tail_ref_lin)


def _find_level_cue_frame(
    rms: npt.NDArray[np.float32],
    centers: npt.NDArray[np.int64],
    win_frames: int,
    usable_out: int,
    trigger_lin: float,
) -> int:
    """Return the outgoing frame where audio last stays at or above ``trigger_lin``."""
    import numpy as np  # noqa: PLC0415

    # Scanning backward from the trimmed end guarantees that a dramatic quiet pause
    # followed by a loud final chord is NOT mistaken for the end of the song.
    above = np.flatnonzero(rms >= trigger_lin)
    if above.size == 0:
        return 0
    last_idx = int(above[-1])
    return min(usable_out, int(centers[last_idx]) + (win_frames // 2))


def _array_peak(samples: npt.NDArray[np.float32]) -> float:
    """Return global maximum absolute amplitude with zero temporary allocations."""
    if samples.size == 0:
        return 0.0
    return max(-float(samples.min()), float(samples.max()))


def _mono_abs_peak(samples: npt.NDArray[np.float32]) -> npt.NDArray[np.float32]:
    """Return per-frame maximum absolute amplitude across channels."""
    import numpy as np  # noqa: PLC0415

    if samples.ndim == 1:
        return np.abs(samples)
    return np.asarray(np.max(np.abs(samples), axis=1), dtype=np.float32)


def _windowed_rms(
    samples: npt.NDArray[np.float32],
    window_frames: int,
    hop_frames: int,
) -> tuple[npt.NDArray[np.float32], npt.NDArray[np.int64]]:
    """Compute sliding RMS envelope in O(N) time using a single prefix sum of squared energy."""
    import numpy as np  # noqa: PLC0415

    n_frames = int(samples.shape[0])
    if n_frames == 0:
        return np.empty(0, dtype=np.float32), np.empty(0, dtype=np.int64)

    win = max(1, min(window_frames, n_frames))
    hop = max(1, hop_frames)
    sq = (
        np.square(samples).astype(np.float64)
        if samples.ndim == 1
        else np.mean(np.square(samples), axis=1, dtype=np.float64)
    )
    csum = np.empty(n_frames + 1, dtype=np.float64)
    csum[0] = 0.0
    np.cumsum(sq, out=csum[1:])

    starts = np.arange(0, n_frames - win + 1, hop, dtype=np.int64)
    if starts.size == 0:
        starts = np.array([0], dtype=np.int64)
    mean_sq = np.maximum(0.0, (csum[starts + win] - csum[starts]) / float(win))
    rms = np.sqrt(mean_sq).astype(np.float32)
    centers = starts + (win // 2)
    return rms, centers


def _first_sustained_frame(
    samples: npt.NDArray[np.float32],
    floor: float,
    min_frames: int,
) -> int | None:
    """Return the first frame index where 10 ms peak blocks stay above ``floor`` for ``min_frames``."""
    import numpy as np  # noqa: PLC0415

    # Group into ~10 ms blocks (min_frames // 25 for 250 ms) and look for a contiguous
    # run of loud blocks. A single 50 ms click resets `run` back to 0, while a real
    # quiet guitar/piano intro sustains above -50 dBFS and triggers the guard.
    block = max(1, min_frames // 25)
    n_blocks = int(samples.shape[0]) // block
    if n_blocks == 0:
        return None
    channels = 1 if samples.ndim == 1 else int(samples.shape[1])
    blocks = samples[: n_blocks * block].reshape(n_blocks, block * channels)
    block_peaks = np.maximum(-blocks.min(axis=1), blocks.max(axis=1))
    need = max(1, math.ceil(min_frames / block))
    run = 0
    for idx, loud in enumerate((block_peaks >= floor).tolist()):
        run = run + 1 if loud else 0
        if run >= need:
            return (idx - need + 1) * block
    return None
