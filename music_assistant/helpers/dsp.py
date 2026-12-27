"""Helper functions for DSP filters."""

import math
import os
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.dsp import (
    AudioChannel,
    BalanceFilter,
    CompressorFilter,
    ConvolutionFilter,
    CrossfeedFilter,
    DSPConfig,
    DSPFilter,
    GainFilter,
    HighLowPassFilter,
    HighLowPassMode,
    ParametricEQBandType,
    ParametricEQFilter,
    SafetyLimiterFilter,
    SpeakerDistanceFilter,
    StereoWidthFilter,
    ToneControlFilter,
    TransposeFilter,
)
from music_assistant_models.enums import SpeakerChannel
from music_assistant_models.helpers import get_global_cache_value

from music_assistant.constants import (
    CACHE_ATTR_LIBSOXR_PRESENT,
    DSP_IR_ID_RE,
    MULTI_CHANNEL_LAYOUTS,
)

if TYPE_CHECKING:
    from music_assistant_models.enums import ChannelLayout
    from music_assistant_models.media_items.audio_format import AudioFormat

# a true stereo impulse response holds the paths L to L, R to R, R to L and L to R
TRUE_STEREO_IR_CHANNELS: Final = 4
# the speakers of a stream by its channel count, in the order of its channels. The surround
# pair is SL/SR in 5.1 and 7.1, the rear pair BL/BR exists in 7.1 only
STREAM_SPEAKERS: Final[dict[int, tuple[str, ...]]] = {
    2: ("FL", "FR"),
    6: ("FL", "FR", "FC", "LFE", "SL", "SR"),
    8: ("FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR"),
}
# FFmpeg names the surround pair of its 5.1 layout BL/BR
_FFMPEG_CHANNEL_NAMES: Final[dict[int, dict[str, str]]] = {6: {"SL": "BL", "SR": "BR"}}
# the speaker that plays a channel of a multi-channel player, as a DSP config names it
SPEAKER_CHANNEL_SPEAKERS: Final[dict[SpeakerChannel, str]] = {
    SpeakerChannel.FRONT_LEFT: "FL",
    SpeakerChannel.FRONT_RIGHT: "FR",
    SpeakerChannel.FRONT_CENTER: "FC",
    SpeakerChannel.LFE: "LFE",
    SpeakerChannel.SIDE_LEFT: "SL",
    SpeakerChannel.SIDE_RIGHT: "SR",
    SpeakerChannel.BACK_LEFT: "BL",
    SpeakerChannel.BACK_RIGHT: "BR",
}
# turns the distance of a speaker into the time its sound takes to the listener
SPEED_OF_SOUND_M_S: Final = 343.0
# An amplifier or receiver plays the LFE channel 10 dB louder than a main channel, the playback
# convention of that channel, so the bass of a main speaker goes to the LFE channel 10 dB lower.
BASS_MANAGEMENT_GAIN: Final = 0.316
# The subwoofer of a multi-channel player plays the bass of each main speaker at half its
# level: left and right at full scale together then stay within full scale. The LFE channel
# of the audio plays 10 dB louder than that, by the playback convention of the channel.
SUBWOOFER_BASS_GAIN: Final = 0.5
SUBWOOFER_LFE_GAIN: Final = 1.58

COOKBOOK_BAND_TYPES: Final = (
    ParametricEQBandType.PEAK,
    ParametricEQBandType.LOW_SHELF,
    ParametricEQBandType.HIGH_SHELF,
    ParametricEQBandType.NOTCH,
)

# Virtual bass. The overtones reach up to this many times the cutoff.
VIRTUAL_BASS_TOP_RATIO: Final = 3.7
# time the filters hold the overtones back, in periods of the cutoff
VIRTUAL_BASS_LAG_PERIODS: Final = 1.482
# gain of the overtones, louder ones sounded worse in a listening test
VIRTUAL_BASS_GAIN: Final = 1.716
# peak of the bass at which the overtones play at their plain level
VIRTUAL_BASS_REFERENCE_PEAK: Final = 0.38
VIRTUAL_BASS_RELEASE_SECONDS: Final = 0.1
# The bass is split at half the cutoff, and each half gets overtones of its own: a sum of Chebyshev
# polynomials turns a sine with a peak of 1 into chosen multiples of its frequency. With each goes
# how much faster than the bass its overtones get louder, as an exponent, since the ear hears a
# change of level more strongly in low notes.
VIRTUAL_BASS_BANDS: Final = (
    # multiples 3 to 6
    ("ld(1)*ld(1)*(0.636+ld(1)*(-1.692+ld(1)*(-3.816+ld(1)*(2.032+ld(1)*3.392))))", 0.4),
    # multiples 2 to 5
    ("ld(1)*ld(1)*(-0.424+ld(1)*(-1.136+ld(1)*(0.848+ld(1)*1.36)))", 0.2),
)

# ruff: noqa: PLR0915


@dataclass(slots=True)
class ComplexFilterInput:
    """
    An extra audio source feeding a ComplexFilter.

    :param path: Audio source to read, either a file path or a URL.
    :param filters: Optional chain applied to the input before the body consumes
        it (e.g. "aresample=48000").
    :param input_args: Optional FFmpeg options for reading this input, placed
        before its ``-i`` on top of the ones every input already gets
        (e.g. ["-stream_loop", "-1"]).
    """

    path: str
    filters: str = ""
    input_args: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ComplexFilter:
    """
    A DSP filter fragment that pulls in extra audio inputs or splits the audio into branches.

    Represents a chain entry that cannot be expressed as a plain single-input
    filter string, such as an FFmpeg ``afir`` convolution that needs an
    impulse-response input.

    :param body: The filter consuming the main input followed by each extra
        input in order (e.g. "afir=irnorm=1"). The labels of a body with branches
        must differ from those of every other body in the chain. A body that holds
        ``{in}`` and ``{out}`` names its pads itself: ``{in}`` is the main input,
        ``{in0}``, ``{in1}`` and so on the extra inputs and ``{out}`` its output. Each
        is a label unique in the chain, so ``{out}`` also prefixes its inner labels.
    :param inputs: Extra audio sources for ``body``, in the order it consumes them.
    """

    body: str
    inputs: list[ComplexFilterInput] = field(default_factory=list)


def get_dsp_filter[T: DSPFilter](dsp: DSPConfig, filter_type: type[T]) -> T | None:
    """Return the first filter of a type in a DSP config, None when it holds none."""
    return next((f for f in dsp.filters if isinstance(f, filter_type)), None)


@dataclass(slots=True)
class VirtualBass:
    """
    Overtones of the notes a small speaker cannot play, which play on top of the music.

    :param cutoff: Frequency in Hz, the notes below it get overtones.
    """

    cutoff: float


@dataclass(slots=True)
class RoomCorrectionStage:
    """
    A room correction that plays ahead of a player's own DSP filters.

    :param ir_path: WAV file with the correction taps.
    :param sample_rate: Sample rate of the taps, the stream is convolved at this rate.
    :param channels: 1 for every channel, 2 for one per channel, or 4 true stereo paths.
    :param delay: Samples the taps hold the sound back, at their own rate.
    :param gain_db: Gain after the convolution.
    :param virtual_bass: Virtual bass that plays ahead of the convolution, None for none.
    """

    ir_path: str
    sample_rate: int
    channels: int
    delay: int = 0
    gain_db: float = 0.0
    virtual_bass: VirtualBass | None = None


@dataclass(slots=True)
class RoomCorrectionPreview:
    """
    The room correction a preview plays in place of a stored profile.

    :param stage: The correction to play, None for the version without correction.
    :param gain_db: The gain it plays at.
    :param stereo_only: The corrections it is compared with play on two channel streams only,
        any other stream then plays without this one too.
    """

    stage: RoomCorrectionStage | None = None
    gain_db: float = 0.0
    stereo_only: bool = False


def has_subwoofer(layout: ChannelLayout | None) -> bool:
    """
    Return whether a speaker set has a subwoofer.

    :param layout: Channel layout of the set, None for a single speaker or an unknown set.
    """
    return layout is not None and layout.value.endswith(".1")


def room_correction_params(
    stage: RoomCorrectionStage, input_format: AudioFormat
) -> list[str | ComplexFilter]:
    """
    Convert a room correction stage to FFmpeg filter parameters.

    The stage keeps the timing and the length of the stream: the delay of the taps is taken
    out at the start, and as much silence is fed at the end to play out the last sound.
    A stream the correction can not play on gets no parameters: one of more than two
    channels, and one that is not stereo for a correction with taps per channel.

    :param stage: The room correction to play.
    :param input_format: Input audio format (sample rate/channels).
    """
    # the taps are made for one or two speakers: afir leaves a wider stream with as many
    # channels as the taps have
    if input_format.channels > 2 or (stage.channels > 1 and input_format.channels != 2):
        return []
    true_stereo = stage.channels == TRUE_STEREO_IR_CHANNELS
    rate = stage.sample_rate
    params: list[str | ComplexFilter] = []
    if rate != input_format.sample_rate:
        params.append(f"{get_resampler_filter()}:osr={rate}")
    if stage.virtual_bass is not None:
        params += virtual_bass_params(stage.virtual_bass, rate, input_format.channels)
    if stage.delay:
        params.append(f"apad=pad_len={stage.delay}")
    if true_stereo:
        # afir convolves channel n with IR channel n, so feed it L, R, R, L
        params.append("pan=4c|c0=c0|c1=c1|c2=c1|c3=c0")
    # afir plays a single channel of taps quieter and can narrow the stream to mono
    ir_filters = (
        "pan=stereo|c0=c0|c1=c0" if stage.channels == 1 and input_format.channels == 2 else ""
    )
    # the taps carry their own gain, which irnorm would scale away
    params.append(
        ComplexFilter(
            body="afir=irnorm=-1",
            inputs=[ComplexFilterInput(path=stage.ir_path, filters=ir_filters)],
        )
    )
    if true_stereo:
        params.append("pan=stereo|c0=c0+c2|c1=c1+c3")
    if stage.delay:
        params += [f"atrim=start_sample={stage.delay}", "asetpts=PTS-STARTPTS"]
    if stage.gain_db:
        params.append(f"volume={stage.gain_db}dB")
    if rate != input_format.sample_rate:
        params.append(f"{get_resampler_filter()}:osr={input_format.sample_rate}")
    return params


def virtual_bass_params(
    virtual_bass: VirtualBass, sample_rate: int, channels: int
) -> list[str | ComplexFilter]:
    """
    Convert virtual bass to FFmpeg filter parameters.

    The stream keeps its timing and its length. A stream with more than two channels gets no
    virtual bass.

    :param virtual_bass: The virtual bass, at most one per filter chain.
    :param sample_rate: Sample rate it plays at.
    :param channels: Channels of the stream.
    """
    if channels > 2:
        return []
    cutoff = virtual_bass.cutoff
    top = cutoff * VIRTUAL_BASS_TOP_RATIO
    lag = round(VIRTUAL_BASS_LAG_PERIODS / cutoff * sample_rate)
    decay = math.exp(-1 / (VIRTUAL_BASS_RELEASE_SECONDS * sample_rate))
    to_mono, from_mono = "", ""
    if channels == 2:
        to_mono, from_mono = "pan=mono|c0=0.5*c0+0.5*c1,", ",pan=stereo|c0=c0|c1=c0"
    # the music waits for the overtones, and as much silence plays out the last of them
    graph = [
        "asplit[vb_in][vb_side]",
        f"[vb_in]adelay=delays={lag}S:all=1[vb_music]",
        f"[vb_side]{to_mono}apad=pad_len={lag},"
        f"acrossover=split={cutoff / 2} {cutoff}:order=4th[vb_low0][vb_low1][vb_rest]",
        "[vb_rest]anullsink",
    ]
    for band, (overtones, growth) in enumerate(VIRTUAL_BASS_BANDS):
        # ld(0) follows the peak of the bass and never reaches 0, ld(1) is the bass at a peak of 1
        expression = (
            f"st(0,max(0.0001,max(abs(val(0)),ld(0)*{decay})));st(1,val(0)/ld(0));"
            f"{overtones}*ld(0)*pow(ld(0)/{VIRTUAL_BASS_REFERENCE_PEAK},{growth})"
        )
        graph.append(f"[vb_low{band}]aeval='{expression}':c=same[vb_tones{band}]")
    graph += [
        "[vb_tones0][vb_tones1]amix=inputs=2:normalize=0,"
        f"highpass=f={cutoff},highpass=f={cutoff},lowpass=f={top},lowpass=f={top},"
        f"volume={VIRTUAL_BASS_GAIN}{from_mono}[vb_tones]",
        "[vb_music][vb_tones]amix=inputs=2:normalize=0",
    ]
    return [
        ComplexFilter(body=";".join(graph)),
        f"atrim=start_sample={lag}",
        "asetpts=PTS-STARTPTS",
    ]


def biquad_coefficients(
    band_type: str, frequency: float, gain_db: float, q: float, sample_rate: int
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """
    Return the numerator and denominator of a parametric EQ band as the DSP chain plays it.

    :param band_type: One of `COOKBOOK_BAND_TYPES`.
    :param frequency: Center or corner frequency in Hz.
    :param gain_db: Gain of the band in dB, unused for a notch.
    :param q: Q factor of the band.
    :param sample_rate: Sample rate the band runs at.
    """
    # From https://webaudio.github.io/Audio-EQ-Cookbook/audio-eq-cookbook.html
    a = math.sqrt(10 ** (gain_db / 20))
    w_0 = 2 * math.pi * frequency / sample_rate
    alpha = math.sin(w_0) / (2 * q)
    if band_type == ParametricEQBandType.PEAK:
        return (
            (1 + alpha * a, -2 * math.cos(w_0), 1 - alpha * a),
            (1 + alpha / a, -2 * math.cos(w_0), 1 - alpha / a),
        )
    if band_type == ParametricEQBandType.LOW_SHELF:
        return (
            (
                a * ((a + 1) - (a - 1) * math.cos(w_0) + 2 * math.sqrt(a) * alpha),
                2 * a * ((a - 1) - (a + 1) * math.cos(w_0)),
                a * ((a + 1) - (a - 1) * math.cos(w_0) - 2 * math.sqrt(a) * alpha),
            ),
            (
                (a + 1) + (a - 1) * math.cos(w_0) + 2 * math.sqrt(a) * alpha,
                -2 * ((a - 1) + (a + 1) * math.cos(w_0)),
                (a + 1) + (a - 1) * math.cos(w_0) - 2 * math.sqrt(a) * alpha,
            ),
        )
    if band_type == ParametricEQBandType.HIGH_SHELF:
        return (
            (
                a * ((a + 1) + (a - 1) * math.cos(w_0) + 2 * math.sqrt(a) * alpha),
                -2 * a * ((a - 1) + (a + 1) * math.cos(w_0)),
                a * ((a + 1) + (a - 1) * math.cos(w_0) - 2 * math.sqrt(a) * alpha),
            ),
            (
                (a + 1) - (a - 1) * math.cos(w_0) + 2 * math.sqrt(a) * alpha,
                2 * ((a - 1) - (a + 1) * math.cos(w_0)),
                (a + 1) - (a - 1) * math.cos(w_0) - 2 * math.sqrt(a) * alpha,
            ),
        )
    if band_type == ParametricEQBandType.NOTCH:
        return (1, -2 * math.cos(w_0), 1), (1 + alpha, -2 * math.cos(w_0), 1 - alpha)
    raise ValueError(f"Unsupported band type: {band_type}")


def filter_to_ffmpeg_params(  # noqa: C901, PLR0912
    dsp_filter: DSPFilter,
    input_format: AudioFormat,
    *,
    ir_dir: str,
    irs: Mapping[str, Mapping[str, Any]],
    mono_widened: bool = True,
) -> list[str | ComplexFilter]:
    """
    Convert a DSP filter model to FFmpeg filter parameters.

    :param dsp_filter: DSP filter configuration.
    :param input_format: Input audio format (sample rate/channels).
    :param ir_dir: Directory holding convolution impulse responses, used to resolve a
        ConvolutionFilter's ir_id to a file path.
    :param irs: The stored impulse response records by id, which give a ConvolutionFilter
        the sample rate of its impulse response.
    :param mono_widened: Whether a mono stream reaches the filter widened to the front pair,
        False when it goes out in one channel.
    :return: Ordered chain of FFmpeg filter strings and/or ComplexFilter fragments.
    """
    filter_params: list[str | ComplexFilter] = []

    if isinstance(dsp_filter, ParametricEQFilter):
        speakers = _stream_speakers(input_format.channels, mono_widened)
        # a trim of a speaker the stream does not have needs no pan
        has_per_channel_preamp = any(
            dsp_filter.per_channel_preamp.get(AudioChannel(name), 0) != 0 for name in speakers
        )
        if dsp_filter.preamp and dsp_filter.preamp != 0 and not has_per_channel_preamp:
            filter_params.append(f"volume={dsp_filter.preamp}dB")
        # "volume" is handled for the whole audio stream only, so we'll use the pan filter instead
        elif has_per_channel_preamp:
            channel_config = []
            for name in speakers:
                channel_id = AudioChannel(name)
                ffmpeg_channel = _ffmpeg_channel(name, input_format.channels)
                # Get gain for this channel, default to 0 if not specified
                gain_db = dsp_filter.per_channel_preamp.get(channel_id, 0)
                # Apply both the overall preamp and the per-channel preamp
                total_gain_db = (
                    dsp_filter.preamp + gain_db if dsp_filter.preamp is not None else gain_db
                )
                if total_gain_db != 0:
                    # Convert dB to linear gain
                    gain = 10 ** (total_gain_db / 20)
                    channel_config.append(f"{ffmpeg_channel}={gain}*{ffmpeg_channel}")
                else:
                    channel_config.append(f"{ffmpeg_channel}={ffmpeg_channel}")
            # a pan in the layout of a 5.1 or 7.1 stream keeps its channels
            layout = MULTI_CHANNEL_LAYOUTS.get(input_format.channels, "stereo")
            filter_params.append(f"pan={layout}|" + "|".join(channel_config))
        for b in dsp_filter.bands:
            if not b.enabled:
                continue
            channel_option = (
                _high_low_pass_channel_option
                if b.type in (ParametricEQBandType.HIGH_PASS, ParametricEQBandType.LOW_PASS)
                else _channel_option
            )
            if (channels := channel_option(b.channel, input_format.channels, mono_widened)) is None:
                continue
            if b.type in COOKBOOK_BAND_TYPES:
                (b0, b1, b2), (a0, a1, a2) = biquad_coefficients(
                    b.type, b.frequency, b.gain, b.q, input_format.sample_rate
                )
                filter_params.append(
                    f"biquad=b0={b0}:b1={b1}:b2={b2}:a0={a0}:a1={a1}:a2={a2}{channels}"
                )
            elif b.type in (ParametricEQBandType.HIGH_PASS, ParametricEQBandType.LOW_PASS):
                # From https://webaudio.github.io/Audio-EQ-Cookbook/audio-eq-cookbook.html
                w_0 = 2 * math.pi * b.frequency / input_format.sample_rate
                alpha = math.sin(w_0) / (2 * b.q)
                filter_params.append(
                    _pass_biquad_params(
                        high_pass=b.type == ParametricEQBandType.HIGH_PASS,
                        w_0=w_0,
                        alpha=alpha,
                        channels=channels,
                    )
                )
    if isinstance(dsp_filter, ToneControlFilter):
        # A basic 3-band equalizer
        if dsp_filter.bass_level != 0:
            filter_params.append(
                f"equalizer=frequency=100:width=200:width_type=h:gain={dsp_filter.bass_level}"
            )
        if dsp_filter.mid_level != 0:
            filter_params.append(
                f"equalizer=frequency=900:width=1800:width_type=h:gain={dsp_filter.mid_level}"
            )
        if dsp_filter.treble_level != 0:
            filter_params.append(
                f"equalizer=frequency=9000:width=18000:width_type=h:gain={dsp_filter.treble_level}"
            )
    if isinstance(dsp_filter, GainFilter) and dsp_filter.gain != 0:
        filter_params.append(f"volume={dsp_filter.gain}dB")
    if isinstance(dsp_filter, BalanceFilter) and dsp_filter.balance != 0:
        # attenuate only the channel opposite the slider direction, so there is
        # no positive gain and thus no clipping risk
        attenuation = (100 - abs(dsp_filter.balance)) / 100
        if input_format.channels == 2:
            if dsp_filter.balance > 0:
                filter_params.append(f"pan=stereo|FL={attenuation}*FL|FR=FR")
            else:
                filter_params.append(f"pan=stereo|FL=FL|FR={attenuation}*FR")
        elif input_format.channels == 1:
            # a mono source has no FL/FR to pan between, so widen it here by position.
            # the output stage widens mono at unity, so the favoured channel stays there
            # too, otherwise leaving the centre would drop the level by 3 dB
            if dsp_filter.balance > 0:
                filter_params.append(f"pan=stereo|FL={attenuation}*c0|FR=c0")
            else:
                filter_params.append(f"pan=stereo|FL=c0|FR={attenuation}*c0")
    if isinstance(dsp_filter, TransposeFilter) and dsp_filter.semitones != 0:
        # rubberband expects a frequency ratio rather than a number of semitones
        pitch = 2 ** (dsp_filter.semitones / 12)
        # preserving formants keeps voices natural instead of chipmunk-like; revisit
        # these quality options if they prove too costly on low powered hardware
        filter_params.append(
            f"rubberband=pitch={pitch}:formant=preserved:pitchq=quality:window=long"
        )
    if isinstance(dsp_filter, SafetyLimiterFilter):
        # user placed safety limiter; level=false keeps it a transparent
        # ceiling (no auto make-up), latency=true realigns the lookahead buffer
        filter_params.append(
            f"alimiter=limit={dsp_filter.ceiling}dB:level=false:asc=true:latency=true"
        )
    # a unity ratio compresses nothing, leaving the make-up gain as the only effect
    if isinstance(dsp_filter, CompressorFilter) and (
        dsp_filter.ratio != 1.0 or dsp_filter.makeup != 0
    ):
        # acompressor knee is threshold/sqrt(knee)..threshold*sqrt(knee), so a knee
        # width of N dB maps to a linear knee factor of 10**(N/20)
        knee = 10 ** (dsp_filter.knee / 20)
        filter_params.append(
            f"acompressor=threshold={dsp_filter.threshold}dB:ratio={dsp_filter.ratio}"
            f":attack={dsp_filter.attack}:release={dsp_filter.release}"
            f":knee={knee}:makeup={dsp_filter.makeup}dB"
        )

    if isinstance(dsp_filter, HighLowPassFilter):
        # A high/low-pass of a given slope is a cascade of second-order Butterworth
        # sections, each adding 12 dB/octave, at the same cutoff but different Q.
        # slope is validated to 12, 24 or 48 dB/octave, so order is 2, 4 or 8.
        high_pass = dsp_filter.mode == HighLowPassMode.HIGH_PASS
        order = dsp_filter.slope // 6
        w_0 = 2 * math.pi * dsp_filter.frequency / input_format.sample_rate
        sin_w0 = math.sin(w_0)
        channels = _high_low_pass_channel_option(
            dsp_filter.channel, input_format.channels, mono_widened
        )
        for section in range(order // 2 if channels is not None else 0):
            # Butterworth pole Q for this section
            q = 1 / (2 * math.cos(math.pi * (2 * section + 1) / (2 * order)))
            alpha = sin_w0 / (2 * q)
            filter_params.append(
                _pass_biquad_params(
                    high_pass=high_pass, w_0=w_0, alpha=alpha, channels=channels or ""
                )
            )

    if isinstance(dsp_filter, StereoWidthFilter) and dsp_filter.width != 1.0:
        # width scales the side (L-R) signal; a non-stereo source has no side
        # component, so only apply it to stereo streams
        if input_format.channels == 2:
            # c=0 disables the internal hard clipping extrastereo applies by default,
            # which would clamp a widened signal before any later filter or the output
            # gain can bring it down. The float internal format exists for that headroom
            filter_params.append(f"extrastereo=m={dsp_filter.width}:c=0")

    if isinstance(dsp_filter, CrossfeedFilter):
        # crossfeed blends the left and right channels for headphone listening
        # and is only meaningful on stereo streams
        if input_format.channels == 2:
            # crossfeed is turned off by disabling the filter, never by a zero strength
            # level_in defaults to 0.9, which would attenuate every crossfed stream
            filter_params.append(
                f"crossfeed=strength={dsp_filter.strength}:range={dsp_filter.soundstage}:level_in=1"
            )

    if isinstance(dsp_filter, SpeakerDistanceFilter) and (
        delays := speaker_delays(dsp_filter, input_format)
    ):
        # one delay per channel, in the order of the channels
        filter_params.append(
            "adelay=delays="
            + "|".join(
                f"{delays.get(name, 0)}S" for name in _stream_speakers(input_format.channels)
            )
        )

    # afir with a stereo impulse response drops every channel past the front pair, so a 5.1
    # or 7.1 stream convolves each speaker on its own
    if isinstance(dsp_filter, ConvolutionFilter) and input_format.channels > 2:
        if speaker_convolution := _speaker_convolution(dsp_filter, input_format, ir_dir, irs):
            filter_params.append(speaker_convolution)
    # the id rule also rejects the empty "no impulse response selected" value
    elif isinstance(dsp_filter, ConvolutionFilter) and DSP_IR_ID_RE.match(dsp_filter.ir_id):
        ir_rate = irs.get(dsp_filter.ir_id, {}).get("sample_rate", 0)
        # resampling the IR changes the norm irnorm divides by, so the stream is convolved at
        # the IR's own rate
        conv_rate = ir_rate or input_format.sample_rate
        # afir takes the impulse response as its second input; irnorm holds it at
        # unity gain, which afir's deprecated gtype no longer does
        ir_input = ComplexFilterInput(
            path=os.path.join(ir_dir, f"{dsp_filter.ir_id}.wav"),
            filters=f"{get_resampler_filter()}:osr={conv_rate}",
        )
        if conv_rate != input_format.sample_rate:
            filter_params.append(f"{get_resampler_filter()}:osr={conv_rate}")
        filter_params.append(ComplexFilter(body="afir=irnorm=1", inputs=[ir_input]))
        if conv_rate != input_format.sample_rate:
            filter_params.append(f"{get_resampler_filter()}:osr={input_format.sample_rate}")
        if dsp_filter.gain != 0:
            filter_params.append(f"volume={dsp_filter.gain}dB")

    return filter_params


def convolution_ir_ids(dsp_filter: ConvolutionFilter, channels: int) -> tuple[str, ...]:
    """
    Return the ids of the impulse responses a convolution filter opens on a stream.

    :param dsp_filter: The convolution filter.
    :param channels: Channel count of the stream it runs on.
    """
    if channels > 2:
        return tuple(
            ir_id
            for name in _stream_speakers(channels)
            if (ir_id := dsp_filter.per_channel_irs.get(AudioChannel(name), ""))
        )
    return (dsp_filter.ir_id,) if dsp_filter.ir_id else ()


def speaker_delays(dsp_filter: SpeakerDistanceFilter, input_format: AudioFormat) -> dict[str, int]:
    """
    Return the delay in samples that the speaker distances give the speakers of a stream.

    The sound of each speaker then reaches the listener at the moment the sound of the
    farthest one does. The distances play on a 5.1 or 7.1 stream only, a mono or stereo
    stream gets no delay. Only a speaker of the stream with a distance counts; a speaker
    without one is not delayed and a speaker without delay is left out.

    :param dsp_filter: The speaker distance filter.
    :param input_format: Format of the stream it runs on.
    """
    # a room correction measured at the seat already holds the arrival times of a stereo pair
    if input_format.channels <= 2:
        return {}
    distances = {
        name: distance
        for name in _stream_speakers(input_format.channels)
        if (distance := dsp_filter.distances.get(AudioChannel(name))) is not None
    }
    if not distances:
        return {}
    farthest = max(distances.values())
    delays = {
        name: round((farthest - distance) / SPEED_OF_SOUND_M_S * input_format.sample_rate)
        for name, distance in distances.items()
    }
    return {name: samples for name, samples in delays.items() if samples}


def speaker_distances(
    dsp_filter: SpeakerDistanceFilter, speaker_channels: Collection[SpeakerChannel]
) -> dict[AudioChannel, float]:
    """
    Return the speaker distances of the speakers a multi-channel player has.

    :param dsp_filter: The speaker distance filter.
    :param speaker_channels: Every channel the player has a speaker for.
    """
    speakers = {SPEAKER_CHANNEL_SPEAKERS.get(channel) for channel in speaker_channels}
    return {
        channel: distance
        for channel, distance in dsp_filter.distances.items()
        if channel.value in speakers
    }


def bass_to_lfe_filter(
    input_format: AudioFormat,
    frequency: float,
    *,
    bass_gain: float = BASS_MANAGEMENT_GAIN,
    lfe_gain: float = 1.0,
    sections: int = 2,
    front_pair_only: bool = False,
) -> ComplexFilter:
    """
    Return the fragment that adds the bass of the main speakers of a stream to its LFE channel.

    The LFE channel keeps its own audio and gets the sum of the other channels below the
    crossover frequency on top, each of them 10 dB lower unless another gain is given. Every
    other channel passes as it is and the stream keeps its length. The fragment puts out
    float, whatever the format of the stream. The LFE channel can pass full scale behind it
    (see `lfe_limiter_filter`).

    :param input_format: Format of the 5.1 or 7.1 stream it runs on.
    :param frequency: The crossover frequency in Hz.
    :param bass_gain: The gain of each main speaker in the sum.
    :param lfe_gain: The gain of the audio the LFE channel holds itself.
    :param sections: How many low-pass sections of 12 dB per octave the sum passes. Two sum
        flat with two high-pass sections on the main speakers, none leaves the sum at its
        full range.
    :param front_pair_only: True to add the front pair alone, for a stream that holds a mono
        or stereo source: however such a source is placed, its bass is on the front pair.
    """
    channels = input_format.channels
    layout = MULTI_CHANNEL_LAYOUTS[channels]
    names = [_ffmpeg_channel(name, channels) for name in _stream_speakers(channels)]
    mains = ("FL", "FR") if front_pair_only else [name for name in names if name != "LFE"]
    bass = "+".join(f"{bass_gain}*{name}" for name in mains)
    # two 12 dB/oct Butterworth sections make the Linkwitz-Riley low-pass, which sums flat with
    # the same two sections as the high-pass of the main speakers
    w_0 = 2 * math.pi * frequency / input_format.sample_rate
    q = 1 / (2 * math.cos(math.pi / 4))
    low_pass = _pass_biquad_params(high_pass=False, w_0=w_0, alpha=math.sin(w_0) / (2 * q))
    # the bass is added from a branch of its own, so every main speaker passes bit for bit.
    # amix takes its length from the main path. The sum of the main speakers passes full scale
    # where they play loud bass together, which integer samples would clip
    graph = ["[{in}]aformat=sample_fmts=fltp,asplit=2[{out}main][{out}mains]"]
    main = "[{out}main]"
    if lfe_gain != 1.0:
        own = "|".join(
            f"{name}={lfe_gain}*{name}" if name == "LFE" else f"{name}={name}" for name in names
        )
        graph.append(f"{main}pan={layout}|{own}[{{out}}own]")
        main = "[{out}own]"
    bass_chain = [f"pan=mono|c0={bass}", *[low_pass] * sections, f"pan={layout}|LFE=c0"]
    graph.append("[{out}mains]" + ",".join(bass_chain) + "[{out}bass]")
    graph.append(main + "[{out}bass]amix=inputs=2:normalize=0:duration=first[{out}]")
    return ComplexFilter(body=";".join(graph))


def lfe_limiter_filter(input_format: AudioFormat) -> ComplexFilter:
    """
    Return the fragment that holds the LFE channel of a stream at full scale.

    Only the LFE channel is turned down, and only while it would pass full scale. Every
    other channel passes as it is.

    :param input_format: Format of the 5.1 or 7.1 stream it runs on.
    """
    (limiter,) = filter_to_ffmpeg_params(
        SafetyLimiterFilter(enabled=True, ceiling=0), input_format, ir_dir="", irs={}
    )
    return _speaker_branches(input_format.channels, {"LFE": f"[{{out}}LFE]{limiter}[{{out}}LFEf]"})


def speaker_pick_filter(
    speaker_channels: Sequence[SpeakerChannel],
    stream_channels: int,
    wire_channels: int | None = None,
) -> str:
    """
    Return the filter that picks the channels of one speaker out of a 5.1 or 7.1 stream.

    The filter puts out the channels of the speaker in their order and nothing else, each
    at its own level. A speaker on one channel can get that channel in more than one.

    :param speaker_channels: The channels the speaker plays, in the order it is sent them.
    :param stream_channels: Channel count of the stream the filter runs on.
    :param wire_channels: Channel count the filter puts out, None for the count of the
        channels of the speaker.
    :raises ValueError: For a channel the stream does not hold, and for a count that the
        channels of the speaker do not fill.
    """
    speakers = _stream_speakers(stream_channels) if stream_channels > 2 else ()
    names = [SPEAKER_CHANNEL_SPEAKERS.get(channel, "") for channel in speaker_channels]
    if not names or not all(name in speakers for name in names):
        raise ValueError(f"A stream of {stream_channels} channels does not hold {speaker_channels}")
    picked = [_ffmpeg_channel(name, stream_channels) for name in names]
    count = wire_channels or len(picked)
    if len(picked) == 1:
        picked *= count
    elif len(picked) != count:
        raise ValueError(f"{speaker_channels} do not fill {count} channels")
    layout = {1: "mono", 2: "stereo"}.get(count, f"{count}c")
    return f"pan={layout}|" + "|".join(f"c{index}={name}" for index, name in enumerate(picked))


def joined_chains_filter(
    chains: Sequence[tuple[Sequence[str | ComplexFilter], Sequence[int]]], output_channels: int
) -> ComplexFilter:
    """
    Return the fragment that runs filter chains side by side on a stream and joins their outputs.

    Every chain reads the whole stream. Each channel of the output is one channel of one
    chain, at its own level, and the output has the length of the first chain. A fragment
    that names its labels itself can be in one of the chains only.

    :param chains: Per chain its filters and, for each channel it puts out, the channel of
        the output that plays it.
    :param output_channels: Channel count of the output.
    """
    layout = {1: "mono", 2: "stereo"}.get(output_channels, f"{output_channels}c")
    graph = [
        f"[{{in}}]asplit={len(chains)}"
        + "".join(f"[{{out}}c{chain}]" for chain in range(len(chains)))
    ]
    inputs: list[ComplexFilterInput] = []
    ends: list[str] = []
    for chain, (filters, places) in enumerate(chains):
        current = f"{{out}}c{chain}"
        placed = f"pan={layout}|" + "|".join(f"c{to}=c{index}" for index, to in enumerate(places))
        for step, item in enumerate([*filters, placed]):
            if not item:
                continue
            label = f"{{out}}c{chain}s{step}"
            if isinstance(item, str):
                graph.append(f"[{current}]{item}[{label}]")
            else:
                body = item.body
                # the extra inputs of every chain are numbered in one row
                for index in reversed(range(len(item.inputs))):
                    body = body.replace(f"{{in{index}}}", f"{{in{index + len(inputs)}}}")
                if "{in}" in body and "{out}" in body:
                    graph.append(body.replace("{out}", label).replace("{in}", current))
                else:
                    sources = "".join(
                        f"[{{in{len(inputs) + index}}}]" for index in range(len(item.inputs))
                    )
                    graph.append(f"[{current}]{sources}{body}[{label}]")
                inputs.extend(item.inputs)
            current = label
        ends.append(current)
    graph.append(
        "".join(f"[{end}]" for end in ends)
        + f"amix=inputs={len(chains)}:normalize=0:duration=first[{{out}}]"
    )
    return ComplexFilter(body=";".join(graph), inputs=inputs)


def get_resampler_filter() -> str:
    """Return the aresample filter of the resampler the server converts sample rates with."""
    if get_global_cache_value(CACHE_ATTR_LIBSOXR_PRESENT):
        return "aresample=resampler=soxr:precision=30"
    return "aresample=resampler=swr"


def _pass_biquad_params(*, high_pass: bool, w_0: float, alpha: float, channels: str = "") -> str:
    """
    Build the FFmpeg biquad parameters for one high-pass or low-pass section.

    :param high_pass: True for a high-pass section, False for a low-pass section.
    :param w_0: Normalised angular cutoff frequency, 2*pi*frequency/sample_rate.
    :param alpha: Cookbook alpha term, sin(w_0)/(2*Q).
    :param channels: Optional FFmpeg channel selector suffix, e.g. ":c=FL".
    """
    cos_w0 = math.cos(w_0)
    if high_pass:
        b0 = (1 + cos_w0) / 2
        b1 = -(1 + cos_w0)
        b2 = (1 + cos_w0) / 2
    else:
        b0 = (1 - cos_w0) / 2
        b1 = 1 - cos_w0
        b2 = (1 - cos_w0) / 2
    a0 = 1 + alpha
    a1 = -2 * cos_w0
    a2 = 1 - alpha
    return f"biquad=b0={b0}:b1={b1}:b2={b2}:a0={a0}:a1={a1}:a2={a2}{channels}"


def _channel_option(
    channel: AudioChannel, stream_channels: int, mono_widened: bool = True
) -> str | None:
    """
    Return the FFmpeg channel option of a filter set on a channel, None to leave it out.

    :param channel: The channel the filter is set on, ALL for every channel.
    :param stream_channels: Channel count of the stream it runs on.
    :param mono_widened: Whether a mono stream reaches the filter widened to the front pair.
    """
    if channel is AudioChannel.ALL:
        return ""
    if str(channel) in _stream_speakers(stream_channels, mono_widened):
        return f":c={_ffmpeg_channel(str(channel), stream_channels)}"
    # a speaker the stream does not carry, or a channel name these models do not know
    return None


def _high_low_pass_channel_option(
    channel: AudioChannel, stream_channels: int, mono_widened: bool = True
) -> str | None:
    """
    Return the FFmpeg channel option of a high or low pass filter or band, None to leave it out.

    :param channel: The channel the pass is set on, ALL for every channel.
    :param stream_channels: Channel count of the stream it runs on.
    :param mono_widened: Whether a mono stream reaches the filter widened to the front pair.
    """
    speakers = _stream_speakers(stream_channels, mono_widened)
    # a high or low pass on all channels of a 5.1 or 7.1 stream leaves the LFE alone
    if channel is AudioChannel.ALL and "LFE" in speakers:
        return ":c=" + "+".join(
            _ffmpeg_channel(name, stream_channels) for name in speakers if name != "LFE"
        )
    return _channel_option(channel, stream_channels, mono_widened)


def _speaker_branches(
    channels: int, chains: Mapping[str, str], inputs: list[ComplexFilterInput] | None = None
) -> ComplexFilter:
    """
    Return a fragment that filters single speakers and leaves the other speakers as they are.

    The stream keeps its length, whatever a chain adds to the speaker it filters.

    :param channels: Channel count of the stream.
    :param chains: Per speaker, the graph that reads that speaker as one channel from
        ``[{out}<speaker>]`` and writes it to ``[{out}<speaker>f]``.
    :param inputs: Extra inputs the graphs read as ``{in0}``, ``{in1}`` and so on.
    """
    layout = MULTI_CHANNEL_LAYOUTS.get(channels, "stereo")
    names = {name: _ffmpeg_channel(name, channels) for name in _stream_speakers(channels)}
    # each filtered speaker is silent on the main path and added back from its own branch,
    # so every other speaker passes bit for bit. amix takes its length from the main path
    graph = [
        f"[{{in}}]asplit={len(chains) + 1}[{{out}}main]"
        + "".join(f"[{{out}}{name}in]" for name in chains),
        f"[{{out}}main]pan={layout}|"
        + "|".join(f"{ch}=0*{ch}" if name in chains else f"{ch}={ch}" for name, ch in names.items())
        + "[{out}rest]",
    ]
    for name, chain in chains.items():
        graph.append(f"[{{out}}{name}in]pan=mono|c0={names[name]}[{{out}}{name}]")
        graph.append(chain)
        graph.append(f"[{{out}}{name}f]pan={layout}|{names[name]}=c0[{{out}}{name}out]")
    graph.append(
        "[{out}rest]"
        + "".join(f"[{{out}}{name}out]" for name in chains)
        + f"amix=inputs={len(chains) + 1}:normalize=0:duration=first[{{out}}]"
    )
    return ComplexFilter(body=";".join(graph), inputs=inputs or [])


def _speaker_convolution(
    dsp_filter: ConvolutionFilter,
    input_format: AudioFormat,
    ir_dir: str,
    irs: Mapping[str, Mapping[str, Any]],
) -> ComplexFilter | None:
    """
    Return the fragment that convolves each speaker with its own impulse response.

    :param dsp_filter: The convolution filter.
    :param input_format: Format of the 5.1 or 7.1 stream it runs on.
    :param ir_dir: Directory holding the impulse responses.
    :param irs: The stored impulse response records by id.
    """
    resampler = get_resampler_filter()
    chains: dict[str, str] = {}
    inputs: list[ComplexFilterInput] = []
    for name in _stream_speakers(input_format.channels):
        ir_id = dsp_filter.per_channel_irs.get(AudioChannel(name), "")
        # the id rule also rejects the empty "no impulse response selected" value
        if not DSP_IR_ID_RE.match(ir_id):
            continue
        record = irs.get(ir_id, {})
        # resampling the IR changes the norm irnorm divides by, so the speaker is convolved
        # at the IR's own rate
        conv_rate = record.get("sample_rate", 0) or input_format.sample_rate
        ir_filters = f"{resampler}:osr={conv_rate}"
        if record.get("channels", 1) > 1:
            # a stereo impulse response gives each speaker the channel of its side and the
            # centre and the LFE the mix of both
            pick = {"L": "c0", "R": "c1"}.get(name[-1], "0.5*c0+0.5*c1")
            ir_filters = f"pan=mono|c0={pick},{ir_filters}"
        inputs.append(
            ComplexFilterInput(path=os.path.join(ir_dir, f"{ir_id}.wav"), filters=ir_filters)
        )
        chain = f"[{{out}}{name}]"
        if conv_rate != input_format.sample_rate:
            chain += f"{resampler}:osr={conv_rate}[{{out}}{name}r];[{{out}}{name}r]"
        chain += f"[{{in{len(inputs) - 1}}}]afir=irnorm=1"
        if conv_rate != input_format.sample_rate:
            chain += f",{resampler}:osr={input_format.sample_rate}"
        if dsp_filter.gain != 0:
            chain += f",volume={dsp_filter.gain}dB"
        chains[name] = chain + f"[{{out}}{name}f]"
    if not chains:
        return None
    return _speaker_branches(input_format.channels, chains, inputs)


def _stream_speakers(channels: int, mono_widened: bool = True) -> tuple[str, ...]:
    """
    Return the speakers of a stream in the order of its channels.

    :param channels: Channel count of the stream.
    :param mono_widened: Whether a mono stream reaches the DSP widened to the front pair.
    """
    if channels == 1:
        # a mono stream that goes out in one channel has no speaker to set apart
        return STREAM_SPEAKERS[2] if mono_widened else ()
    return STREAM_SPEAKERS.get(channels, ())


def _ffmpeg_channel(speaker: str, channels: int) -> str:
    """
    Return FFmpeg's name of the channel that carries a speaker in a stream.

    :param speaker: The speaker as a DSP config names it.
    :param channels: Channel count of the stream.
    """
    return _FFMPEG_CHANNEL_NAMES.get(channels, {}).get(speaker, speaker)
