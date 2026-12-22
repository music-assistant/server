"""
Channel layouts for a player that plays more than stereo.

A stream is stereo, 4.0, 5.1 or 7.1. Six channels are 5.1 and eight are 7.1,
which is the layout FFmpeg uses for raw audio of that width. Four channels are
quad: front left, front right, back left, back right.
"""

from __future__ import annotations

import numpy as np

# Widths the server stores and sends.
STEREO_CHANNELS = 2
QUAD_CHANNELS = 4
SURROUND_51_CHANNELS = 6
SURROUND_71_CHANNELS = 8


def conform_filter(input_channels: int, output_channels: int) -> str | None:
    """
    Return the filter that maps one width onto another, or None when they match.

    A fold to stereo or mono goes to stereo first. The mono, left and right
    pans that follow name the front pair, and a direct fold to mono would leave
    them with nothing to read. The fold uses explicit clip-safe coefficients,
    so a float output is scaled the way an integer output already is.

    :param input_channels: Channel count entering FFmpeg.
    :param output_channels: Channel count the output is encoded at.
    """
    if input_channels == output_channels or input_channels < 1 or output_channels < 1:
        return None
    if input_channels > STEREO_CHANNELS and output_channels <= STEREO_CHANNELS:
        return "aresample=ochl=stereo:rematrix_maxval=1"
    if input_channels == 1 and output_channels > 1:
        # duplicate rather than leaving the widening to ffmpeg, whose rematrix
        # spreads the source at 1/sqrt(2) per channel and so costs 3 dB
        return "pan=stereo|c0=c0|c1=c0"
    return None


# FFmpeg's clip-safe stereo fold, measured with rematrix_maxval=1.
# Each row is the gain of one source channel into left and right.
_STEREO_FOLD: dict[int, tuple[tuple[float, float], ...]] = {
    QUAD_CHANNELS: (
        (0.58578646, 0.0),
        (0.0, 0.58578646),
        (0.41421357, 0.0),
        (0.0, 0.41421357),
    ),
    SURROUND_51_CHANNELS: (
        (0.41421357, 0.0),
        (0.0, 0.41421357),
        (0.29289323, 0.29289323),
        (0.0, 0.0),
        (0.29289323, 0.0),
        (0.0, 0.29289323),
    ),
    SURROUND_71_CHANNELS: (
        (0.32037723, 0.0),
        (0.0, 0.32037723),
        (0.22654092, 0.22654092),
        (0.0, 0.0),
        (0.22654092, 0.0),
        (0.0, 0.22654092),
        (0.22654092, 0.0),
        (0.0, 0.22654092),
    ),
}


def analysis_channels(channels: int) -> int:
    """
    Return the channel count analysis providers are given.

    A surround buffer is folded to stereo once, so every provider measures the
    same mix a stereo player hears.

    :param channels: The channel count of the audio being analysed.
    """
    return STEREO_CHANNELS if channels > STEREO_CHANNELS else max(channels, 1)


def fold_to_stereo_pcm(
    pcm: bytes, channels: int, sample_width: int, *, float_samples: bool = False
) -> bytes:
    """
    Return interleaved PCM folded to stereo with the clip-safe coefficients.

    Audio that is already mono or stereo is returned unchanged. The sample
    width is 2, 3 or 4 bytes.

    :param pcm: Interleaved PCM of the source.
    :param channels: Channel count of that PCM.
    :param sample_width: Bytes per sample.
    :param float_samples: The 4-byte samples are float, not 32-bit integers.
    """
    gains = _STEREO_FOLD.get(channels)
    if gains is None or channels <= STEREO_CHANNELS:
        return pcm
    frames = _pcm_frames(pcm, channels, sample_width, float_samples=float_samples)
    if frames.size == 0:
        return b""
    mixed = frames @ np.asarray(gains, dtype=np.float32)
    return _pack_frames(mixed, sample_width, float_samples=float_samples)


def _pcm_frames(pcm: bytes, channels: int, sample_width: int, *, float_samples: bool) -> np.ndarray:
    """Return float frames in the range of the integer or float samples."""
    usable = len(pcm) - (len(pcm) % (channels * sample_width))
    raw = pcm[:usable]
    if sample_width == 4 and float_samples:
        frames = np.frombuffer(raw, dtype="<f4").astype(np.float32, copy=False)
    elif sample_width == 4:
        frames = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    elif sample_width == 2:
        frames = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sample_width == 3:
        packed = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        values = (
            packed[:, 0].astype(np.int32)
            | (packed[:, 1].astype(np.int32) << 8)
            | (packed[:, 2].astype(np.int32) << 16)
        )
        values = np.where(values >= 1 << 23, values - (1 << 24), values)
        frames = values.astype(np.float32) / 8388608.0
    else:
        msg = f"unsupported sample width {sample_width}"
        raise ValueError(msg)
    return frames.reshape(-1, channels)


def _pack_frames(frames: np.ndarray, sample_width: int, *, float_samples: bool) -> bytes:
    """Pack stereo float frames back to the sample width of the source."""
    clipped = np.clip(frames, -1.0, 1.0)
    if sample_width == 4 and float_samples:
        return clipped.astype("<f4").tobytes()
    if sample_width == 4:
        scaled = np.clip(np.rint(clipped * 2147483647.0), -2147483648, 2147483647).astype("<i4")
        return scaled.tobytes()
    if sample_width == 2:
        scaled = np.clip(np.rint(clipped * 32767.0), -32768, 32767).astype("<i2")
        return scaled.tobytes()
    scaled = np.clip(np.rint(clipped * 8388607.0), -8388608, 8388607).astype(np.int32)
    packed = np.empty((scaled.size, 3), dtype=np.uint8)
    flat = scaled.reshape(-1)
    packed[:, 0] = flat & 0xFF
    packed[:, 1] = (flat >> 8) & 0xFF
    packed[:, 2] = (flat >> 16) & 0xFF
    return packed.tobytes()
