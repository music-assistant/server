"""
Channel layouts for a player that plays more than stereo.

A stream is stereo, 4.0, 5.1 or 7.1. Six channels are 5.1 and eight are 7.1,
which is the layout FFmpeg uses for raw audio of that width. Four channels are
quad: front left, front right, back left, back right. The order inside the
server is the FLAC and WAVE order. A player setting can put that order into
the order of an ALSA surround device as the last step before the audio leaves.
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterable
from typing import Any

import numpy as np
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import (
    CHANNEL_ORDER_ALSA,
    CONF_SURROUND_OUTPUT,
    STEREO_UPMIX_LFE_HZ_RANGE,
    SURROUND_OFF,
)

# Widths the server stores and sends.
STEREO_CHANNELS = 2
QUAD_CHANNELS = 4
SURROUND_51_CHANNELS = 6
SURROUND_71_CHANNELS = 8

# The setting value, and the number of channels it asks the player to play.
LAYOUT_CHANNELS: dict[str, int] = {
    SURROUND_OFF: STEREO_CHANNELS,
    "4.0": QUAD_CHANNELS,
    "5.1": SURROUND_51_CHANNELS,
    "7.1": SURROUND_71_CHANNELS,
}

# FFmpeg layout name for a width. A named layout is FLAC order.
FFMPEG_LAYOUT: dict[int, str] = {
    QUAD_CHANNELS: "quad",
    SURROUND_51_CHANNELS: "5.1",
    SURROUND_71_CHANNELS: "7.1",
}

# FLAC order, one name per channel, used when a filter addresses channels by name.
FLAC_CHANNEL_NAMES: dict[int, tuple[str, ...]] = {
    QUAD_CHANNELS: ("FL", "FR", "BL", "BR"),
    SURROUND_51_CHANNELS: ("FL", "FR", "FC", "LFE", "BL", "BR"),
    SURROUND_71_CHANNELS: ("FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR"),
}

# For each ALSA wire position, the FLAC index that belongs there.
# ALSA surround51 is front left, front right, rear left, rear right, centre, LFE.
# ALSA surround71 adds side left and side right after those.
ALSA_SOURCE_INDEX: dict[int, tuple[int, ...]] = {
    SURROUND_51_CHANNELS: (0, 1, 4, 5, 2, 3),
    SURROUND_71_CHANNELS: (0, 1, 4, 5, 2, 3, 6, 7),
}


def output_channel_count(setting: str, offered: Iterable[int]) -> int:
    """
    Return the channel count a player plays for a surround setting.

    The count is the widest layout the player offers that does not exceed the
    setting. A stored 7.1 on a player that offers six channels plays 5.1. Off,
    an unknown setting, and a player that offers no surround layout return stereo.

    :param setting: The stored surround output value.
    :param offered: The channel counts the player can take.
    """
    wanted = LAYOUT_CHANNELS.get(setting, STEREO_CHANNELS)
    offered_counts = set(offered)
    for width in (SURROUND_71_CHANNELS, SURROUND_51_CHANNELS, QUAD_CHANNELS):
        if wanted >= width and width in offered_counts:
            return width
    return STEREO_CHANNELS


def offered_channel_counts(formats: Iterable[Any]) -> set[int]:
    """
    Return the channel counts the lossless formats of a player list.

    A codec that is not lossless stays stereo: MP3 and AAC do not carry a
    surround layout. Counts other than 2, 4, 6 and 8 are ignored.

    :param formats: The playable formats of the player.
    """
    counts: set[int] = set()
    for fmt in formats:
        if not fmt.codec.is_lossless():
            continue
        counts.update(channel for channel in fmt.channels if channel in LAYOUT_CHANNELS.values())
    return counts or {STEREO_CHANNELS}


def codec_channel_count(mass: Any, player: Any, codec: Any) -> int:
    """
    Return the channel count a protocol plays a codec in.

    A codec whose formats do not list the layout plays stereo, which is how
    MP3 and AAC stay stereo on a player that takes surround in FLAC. Grouping
    does not change the count: the player still plays the layout it is set to.

    :param mass: The running server, which holds the protocol config.
    :param player: The protocol that renders the audio.
    :param codec: The codec the stream goes out in.
    """
    setting = mass.config.get_protocol_value(player.protocol_id, CONF_SURROUND_OUTPUT, SURROUND_OFF)
    offered = {
        channel for fmt in player.playable_formats if fmt.codec == codec for channel in fmt.channels
    }
    return output_channel_count(setting, offered)


def protocol_channel_count(mass: Any, player: Any) -> int:
    """
    Return the channel count a protocol plays now.

    The count follows the codec the player is streamed in. A lossless codec that
    lists the layout plays it. Opus and the other compressed codecs stay stereo,
    even when the same player lists surround in FLAC. A grouped player keeps
    that count.

    :param mass: The running server, which holds the protocol config.
    :param player: The protocol that renders the audio.
    """
    return codec_channel_count(mass, player, player.output_codec)


def group_channel_count(mass: Any, player: Any) -> int:
    """
    Return the widest layout any member of this player's group plays.

    The shared stream is opened at that width. A member that plays fewer
    channels converts from it, and a stereo member receives the downmix.

    :param mass: The running server, which holds the players and their config.
    :param player: The protocol that renders the audio.
    """
    widest = protocol_channel_count(mass, player)
    owner = getattr(player, "player", None)
    member_ids = list(getattr(owner, "group_members", None) or player.group_members or ())
    for member_id in member_ids:
        protocol = mass.players.get_output_protocol(member_id)
        if protocol is None or protocol is player:
            continue
        widest = max(widest, protocol_channel_count(mass, protocol))
    return widest


def stream_channels(source_channels: int, player_channels: int) -> int:
    """
    Return the width a stream to this player is opened at.

    A player that takes surround is given that width for every source, so the
    stream does not change between a mono source and a surround one. A stereo
    player keeps one channel for a mono source and two otherwise.

    :param source_channels: The channel count of the arriving audio.
    :param player_channels: The channel count the player plays.
    """
    if player_channels > STEREO_CHANNELS:
        return player_channels
    return min(max(source_channels, 1), STEREO_CHANNELS)


def buffer_channels(source_channels: int, output_channels: int) -> int:
    """
    Return the width a buffer stores for a source played to a player.

    Mono and stereo stay as they are, and are widened when the stream is read.
    A wider source is stored at the player's layout, so a quad file in a 5.1
    stream occupies a 5.1 buffer and a 5.1 file in a 7.1 stream occupies a 7.1
    buffer. A source wider than the player is stored at the player's width.
    A player that takes stereo stores at most two channels.

    :param source_channels: The channel count of the arriving audio.
    :param output_channels: The channel count the player plays.
    """
    if source_channels <= STEREO_CHANNELS or output_channels <= STEREO_CHANNELS:
        return min(max(source_channels, 1), STEREO_CHANNELS)
    if output_channels >= SURROUND_71_CHANNELS:
        return SURROUND_71_CHANNELS
    if output_channels >= SURROUND_51_CHANNELS:
        return SURROUND_51_CHANNELS
    if output_channels >= QUAD_CHANNELS:
        return QUAD_CHANNELS
    return STEREO_CHANNELS


def conform_filter(input_channels: int, output_channels: int) -> str | None:
    """
    Return the filter that maps one width onto another, or None when they match.

    A fold to stereo or mono goes to stereo first. The mono, left and right
    pans that follow name the front pair, and a direct fold to mono would leave
    them with nothing to read. The fold uses explicit clip-safe coefficients,
    so a float output is scaled the way an integer output already is. A wider
    output places a mono or stereo source on the front pair and leaves the
    other speakers silent. Quad lands on the front and back pairs.

    :param input_channels: Channel count entering FFmpeg.
    :param output_channels: Channel count the output is encoded at.
    """
    if input_channels == output_channels or input_channels < 1 or output_channels < 1:
        return None
    if input_channels > STEREO_CHANNELS and output_channels <= STEREO_CHANNELS:
        return "aresample=ochl=stereo:rematrix_maxval=1"
    if input_channels == 1 and output_channels == STEREO_CHANNELS:
        return "pan=stereo|c0=c0|c1=c0"
    layout = FFMPEG_LAYOUT.get(output_channels)
    if layout is None:
        return None
    if input_channels == 1:
        return f"pan=stereo|c0=c0|c1=c0,aresample=ochl={layout}:rematrix_maxval=1"
    return f"aresample=ochl={layout}:rematrix_maxval=1"


def stereo_upmix_filters(
    input_channels: int,
    output_channels: int,
    *,
    centre: bool = False,
    lfe: bool = True,
    lfe_hz: int = 80,
) -> list[str]:
    """
    Return the filters that place a mono or stereo source in a surround layout.

    Left speakers copy front left and right speakers copy front right. The
    centre, when asked for, is the average of left and right. The subwoofer,
    when asked for, takes that same average through a low-pass. A source of
    three or more channels, and an output of stereo or mono, get no filters.

    :param input_channels: Channel count of the source being read.
    :param output_channels: Channel count of the surround layout.
    :param centre: Mix left and right onto the centre channel.
    :param lfe: Send the low-passed average of left and right to the subwoofer.
    :param lfe_hz: Low-pass cutoff of the subwoofer, in hertz.
    """
    layout = FFMPEG_LAYOUT.get(output_channels)
    names = FLAC_CHANNEL_NAMES.get(output_channels)
    if layout is None or names is None or input_channels < 1 or input_channels > STEREO_CHANNELS:
        return []
    filters: list[str] = []
    if input_channels == 1:
        # a mono pan names the one channel FC, which the layout pan below does not read
        filters.append("pan=stereo|c0=c0|c1=c0")
    parts: list[str] = []
    for name in names:
        if name in ("FL", "BL", "SL"):
            parts.append(f"{name}=FL")
        elif name in ("FR", "BR", "SR"):
            parts.append(f"{name}=FR")
        elif name == "FC":
            parts.append("FC=0.5*FL+0.5*FR" if centre else "FC=0*FL")
        elif name == "LFE":
            parts.append("LFE=0.5*FL+0.5*FR" if lfe else "LFE=0*FL")
    filters.append(f"pan={layout}|" + "|".join(parts))
    if lfe and "LFE" in names:
        cutoff = min(max(int(lfe_hz), STEREO_UPMIX_LFE_HZ_RANGE[0]), STEREO_UPMIX_LFE_HZ_RANGE[1])
        filters.append(f"lowpass=f={cutoff}:c=LFE")
    return filters


def channel_order_filter(channels: int, order: str) -> str | None:
    """
    Return the pan that puts FLAC order into a device order, or None for FLAC order.

    The pan names output positions, not a layout. A layout name would put the
    channels back into FLAC order as FFmpeg writes them.

    :param channels: The channel count of the stream.
    :param order: The stored channel order value.
    """
    if order != CHANNEL_ORDER_ALSA:
        return None
    sources = ALSA_SOURCE_INDEX.get(channels)
    if sources is None:
        return None
    parts = [f"c{index}=c{source}" for index, source in enumerate(sources)]
    return f"pan={channels}c|" + "|".join(parts)


def wide_preamp_pan(channels: int, gains: dict[str, str]) -> str | None:
    """
    Return a pan that applies a gain per named channel and copies any channel with no gain.

    :param channels: The channel count of the stream.
    :param gains: FFmpeg gain expression per channel name, such as ``0.5*FL``.
    """
    names = FLAC_CHANNEL_NAMES.get(channels)
    layout = FFMPEG_LAYOUT.get(channels)
    if names is None or layout is None:
        return None
    parts = [f"{name}={gains.get(name, name)}" for name in names]
    return f"pan={layout}|" + "|".join(parts)


# A locating burst, not a steady sine: a room null hides a sine, and an onset
# is what the ear places. The subwoofer can only reproduce the low band.
TONE_SECONDS = 2.0
TONE_AMPLITUDE = 0.2
TONE_BURST_ON = 0.14
TONE_BURST_OFF = 0.10
TONE_FADE = 0.004
TONE_NOISE_LOW = 300.0
TONE_NOISE_HIGH = 3500.0
TONE_LFE_HZ = 60.0
PLAY_CHANNEL_TONE_PREFIX = "play_channel_tone_"

TONE_LABELS: dict[str, str] = {
    "FL": "front left",
    "FR": "front right",
    "FC": "centre",
    "LFE": "subwoofer",
    "BL": "back left",
    "BR": "back right",
    "SL": "side left",
    "SR": "side right",
}


def mapped_wire_index(channels: int, flac_index: int, order: str) -> int:
    """
    Return the output position a FLAC channel is written to for a channel order.

    FLAC order leaves the index alone. ALSA order is the same permutation the
    output pan applies, so a tone played here sounds where that channel sounds
    during playback. Quad has no ALSA permutation.

    :param channels: The channel count of the layout.
    :param flac_index: The index of the channel in FLAC order.
    :param order: The stored channel order value.
    """
    sources = ALSA_SOURCE_INDEX.get(channels) if order == CHANNEL_ORDER_ALSA else None
    if sources is None:
        return flac_index
    return sources.index(flac_index)


def channel_tone_entries(channels: int) -> list[ConfigEntry]:
    """
    Return a play button for each channel of a surround layout.

    Two channels, and any width this server does not name, get no buttons.
    The buttons stay disabled while surround output is off.

    :param channels: The channel count the player is set to play.
    """
    names = FLAC_CHANNEL_NAMES.get(channels)
    if not names:
        return []
    return [
        ConfigEntry(
            key=f"{PLAY_CHANNEL_TONE_PREFIX}{name}",
            type=ConfigEntryType.ACTION,
            action=f"{PLAY_CHANNEL_TONE_PREFIX}{name}",
            category="protocol_generic",
            depends_on=CONF_SURROUND_OUTPUT,
            depends_on_value_not=SURROUND_OFF,
            required=False,
        )
        for name in names
    ]


def tone_pcm(
    channels: int,
    position: int,
    sample_rate: int,
    sample_bytes: int,
    *,
    bass: bool = False,
    seconds: float = TONE_SECONDS,
    amplitude: float = TONE_AMPLITUDE,
) -> bytes:
    """
    Return interleaved PCM with a locating sound on one output and silence elsewhere.

    A full-range speaker plays short bursts of noise from 300 Hz to 3.5 kHz.
    Each burst ends in a gap, so the ear has an onset to place. The subwoofer
    plays the same bursts as a 60 Hz sine, which is the band that channel can
    reproduce.

    :param channels: The channel count of the PCM.
    :param position: The output position that sounds, counting from zero.
    :param sample_rate: Samples per second.
    :param sample_bytes: Bytes per sample, 2, 3 or 4.
    :param bass: Play the subwoofer burst instead of the noise burst.
    :param seconds: Length of the tone.
    :param amplitude: Peak level as a fraction of full scale.
    """
    if position < 0 or position >= channels:
        msg = "tone position is outside the layout"
        raise ValueError(msg)
    frames = int(sample_rate * seconds)
    on = max(int(sample_rate * TONE_BURST_ON), 1)
    off = max(int(sample_rate * TONE_BURST_OFF), 1)
    fade = int(sample_rate * TONE_FADE)
    cycle = on + off
    peak = int((2 ** (sample_bytes * 8 - 1) - 1) * amplitude)
    burst = _bass_burst(on, sample_rate, fade) if bass else _noise_burst(on, sample_rate, fade)
    frame_bytes = channels * sample_bytes
    out = bytearray(frames * frame_bytes)
    for frame in range(frames):
        slot = frame % cycle
        if slot >= on:
            continue
        sample = int(peak * burst[slot])
        raw = sample.to_bytes(sample_bytes, "little", signed=True)
        start = frame * frame_bytes + position * sample_bytes
        out[start : start + sample_bytes] = raw
    return bytes(out)


def _burst_envelope(index: int, on: int, fade: int) -> float:
    """Rise and fall at the ends of a burst. The middle stays at full level."""
    if fade <= 0 or on <= 2 * fade:
        return 1.0
    if index < fade:
        return 0.5 - 0.5 * math.cos(math.pi * index / fade)
    tail = on - 1 - index
    if tail < fade:
        return 0.5 - 0.5 * math.cos(math.pi * max(tail, 0) / fade)
    return 1.0


def _noise_burst(on: int, sample_rate: int, fade: int) -> list[float]:
    """Return one burst of speech-band noise, peaking at 1."""
    rng = random.Random(1)  # noqa: S311 - a fixed seed, so the burst is the same every time
    low = 0.0
    high = 0.0
    low_mix = 1 - math.exp(-2 * math.pi * TONE_NOISE_LOW / sample_rate)
    high_mix = 1 - math.exp(-2 * math.pi * TONE_NOISE_HIGH / sample_rate)
    samples: list[float] = []
    for index in range(on):
        white = rng.uniform(-1.0, 1.0)
        high += high_mix * (white - high)
        low += low_mix * (white - low)
        samples.append((high - low) * _burst_envelope(index, on, fade))
    return _normalise(samples)


def _bass_burst(on: int, sample_rate: int, fade: int) -> list[float]:
    """Return one burst of a 60 Hz sine, peaking at 1."""
    samples = [
        math.sin(2 * math.pi * TONE_LFE_HZ * index / sample_rate) * _burst_envelope(index, on, fade)
        for index in range(on)
    ]
    return _normalise(samples)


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


def _normalise(samples: list[float]) -> list[float]:
    peak = max((abs(sample) for sample in samples), default=0.0)
    if peak == 0:
        return samples
    return [sample / peak for sample in samples]
