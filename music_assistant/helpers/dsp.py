"""Helper functions for DSP filters."""

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.dsp import (
    AudioChannel,
    BalanceFilter,
    BassManagementFilter,
    CompressorFilter,
    ConvolutionFilter,
    CrossfeedFilter,
    DSPConfig,
    DelayFilter,
    DSPFilter,
    GainFilter,
    HighLowPassFilter,
    HighLowPassMode,
    ParametricEQBandType,
    ParametricEQFilter,
    SafetyLimiterFilter,
    StereoWidthFilter,
    ToneControlFilter,
    TransposeFilter,
)
from music_assistant_models.helpers import get_global_cache_value

from music_assistant.constants import CACHE_ATTR_LIBSOXR_PRESENT, DSP_IR_ID_RE
from music_assistant.helpers.surround import (
    FFMPEG_LAYOUT,
    FLAC_CHANNEL_NAMES,
    wide_preamp_pan,
)

# Speed of sound used to turn a speaker distance into a delay.
_SPEED_OF_SOUND_M_S = 343.0

if TYPE_CHECKING:
    from music_assistant_models.media_items.audio_format import AudioFormat

# a true stereo impulse response holds the paths L to L, R to R, R to L and L to R
TRUE_STEREO_IR_CHANNELS: Final = 4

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
    A DSP filter fragment that pulls in one or more extra audio inputs.

    Represents a chain entry that cannot be expressed as a plain single-input
    filter string, such as an FFmpeg ``afir`` convolution that needs an
    impulse-response input.

    :param body: The filter consuming the main input followed by each extra
        input in order (e.g. "afir=irnorm=1").
    :param inputs: Extra audio sources for ``body``, in the order it consumes them.
    """

    body: str
    inputs: list[ComplexFilterInput] = field(default_factory=list)


def get_dsp_filter[T: DSPFilter](dsp: DSPConfig, filter_type: type[T]) -> T | None:
    """Return the first filter of a type in a DSP config, None when it holds none."""
    return next((f for f in dsp.filters if isinstance(f, filter_type)), None)


@dataclass(slots=True)
class RoomCorrectionStage:
    """
    A room correction that plays ahead of a player's own DSP filters.

    :param ir_path: WAV file with the correction taps.
    :param sample_rate: Sample rate of the taps, the stream is convolved at this rate.
    :param channels: 1 for every channel, 2 for one per channel, or 4 true stereo paths.
    :param delay: Samples the taps hold the sound back, at their own rate.
    :param gain_db: Gain after the convolution.
    """

    ir_path: str
    sample_rate: int
    channels: int
    delay: int = 0
    gain_db: float = 0.0


def room_correction_params(
    stage: RoomCorrectionStage, input_format: AudioFormat
) -> list[str | ComplexFilter]:
    """
    Convert a room correction stage to FFmpeg filter parameters.

    The stage keeps the timing and the length of the stream: the delay of the taps is taken
    out at the start, and as much silence is fed at the end to play out the last sound.

    :param stage: The room correction to play.
    :param input_format: Input audio format (sample rate/channels).
    """
    if stage.channels > 1 and input_format.channels != 2:
        return []
    true_stereo = stage.channels == TRUE_STEREO_IR_CHANNELS
    rate = stage.sample_rate
    params: list[str | ComplexFilter] = []
    if rate != input_format.sample_rate:
        params.append(f"{get_resampler_filter()}:osr={rate}")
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


def filter_to_ffmpeg_params(  # noqa: C901, PLR0912
    dsp_filter: DSPFilter,
    input_format: AudioFormat,
    *,
    ir_dir: str,
    irs: Mapping[str, Mapping[str, Any]],
) -> list[str | ComplexFilter]:
    """
    Convert a DSP filter model to FFmpeg filter parameters.

    :param dsp_filter: DSP filter configuration.
    :param input_format: Input audio format (sample rate/channels).
    :param ir_dir: Directory holding convolution impulse responses, used to resolve a
        ConvolutionFilter's ir_id to a file path.
    :param irs: The stored impulse response records by id, which give a ConvolutionFilter
        the sample rate of its impulse response.
    :return: Ordered chain of FFmpeg filter strings and/or ComplexFilter fragments.
    """
    filter_params: list[str | ComplexFilter] = []

    if isinstance(dsp_filter, ParametricEQFilter):
        has_per_channel_preamp = any(value != 0 for value in dsp_filter.per_channel_preamp.values())
        if dsp_filter.preamp and dsp_filter.preamp != 0 and not has_per_channel_preamp:
            filter_params.append(f"volume={dsp_filter.preamp}dB")
        # "volume" is handled for the whole audio stream only, so we'll use the pan filter instead
        elif has_per_channel_preamp:
            channel_config = []
            layout_names = _layout_channel_names(input_format.channels)
            gains: dict[str, str] = {}
            for name in layout_names:
                channel_id = AudioChannel(name)
                # Get gain for this channel, default to 0 if not specified
                gain_db = dsp_filter.per_channel_preamp.get(channel_id, 0)
                # Apply both the overall preamp and the per-channel preamp
                total_gain_db = (
                    dsp_filter.preamp + gain_db if dsp_filter.preamp is not None else gain_db
                )
                if total_gain_db != 0:
                    # Convert dB to linear gain
                    gain = 10 ** (total_gain_db / 20)
                    expression = f"{gain}*{channel_id}"
                else:
                    expression = str(channel_id)
                channel_config.append(f"{channel_id}={expression}")
                gains[str(channel_id)] = expression

            # a pan named stereo would fold a wider stream. Each speaker in the
            # layout takes its gain and every other channel is copied through.
            wide = wide_preamp_pan(input_format.channels, gains)
            if wide is not None:
                filter_params.append(wide)
            elif input_format.channels <= 2:
                filter_params.append("pan=stereo|" + "|".join(channel_config))
        for b in dsp_filter.bands:
            if not b.enabled:
                continue
            if not _channel_applies(b.channel, input_format.channels):
                continue
            channels = ""
            if b.channel != AudioChannel.ALL:
                channels = f":c={b.channel}"
            # From https://webaudio.github.io/Audio-EQ-Cookbook/audio-eq-cookbook.html

            f_s = input_format.sample_rate
            f_0 = b.frequency
            db_gain = b.gain
            q = b.q

            a = math.sqrt(10 ** (db_gain / 20))
            w_0 = 2 * math.pi * f_0 / f_s
            alpha = math.sin(w_0) / (2 * q)

            if b.type == ParametricEQBandType.PEAK:
                b0 = 1 + alpha * a
                b1 = -2 * math.cos(w_0)
                b2 = 1 - alpha * a
                a0 = 1 + alpha / a
                a1 = -2 * math.cos(w_0)
                a2 = 1 - alpha / a

                filter_params.append(
                    f"biquad=b0={b0}:b1={b1}:b2={b2}:a0={a0}:a1={a1}:a2={a2}{channels}"
                )
            elif b.type == ParametricEQBandType.LOW_SHELF:
                b0 = a * ((a + 1) - (a - 1) * math.cos(w_0) + 2 * math.sqrt(a) * alpha)
                b1 = 2 * a * ((a - 1) - (a + 1) * math.cos(w_0))
                b2 = a * ((a + 1) - (a - 1) * math.cos(w_0) - 2 * math.sqrt(a) * alpha)
                a0 = (a + 1) + (a - 1) * math.cos(w_0) + 2 * math.sqrt(a) * alpha
                a1 = -2 * ((a - 1) + (a + 1) * math.cos(w_0))
                a2 = (a + 1) + (a - 1) * math.cos(w_0) - 2 * math.sqrt(a) * alpha

                filter_params.append(
                    f"biquad=b0={b0}:b1={b1}:b2={b2}:a0={a0}:a1={a1}:a2={a2}{channels}"
                )
            elif b.type == ParametricEQBandType.HIGH_SHELF:
                b0 = a * ((a + 1) + (a - 1) * math.cos(w_0) + 2 * math.sqrt(a) * alpha)
                b1 = -2 * a * ((a - 1) + (a + 1) * math.cos(w_0))
                b2 = a * ((a + 1) + (a - 1) * math.cos(w_0) - 2 * math.sqrt(a) * alpha)
                a0 = (a + 1) - (a - 1) * math.cos(w_0) + 2 * math.sqrt(a) * alpha
                a1 = 2 * ((a - 1) - (a + 1) * math.cos(w_0))
                a2 = (a + 1) - (a - 1) * math.cos(w_0) - 2 * math.sqrt(a) * alpha

                filter_params.append(
                    f"biquad=b0={b0}:b1={b1}:b2={b2}:a0={a0}:a1={a1}:a2={a2}{channels}"
                )
            elif b.type == ParametricEQBandType.HIGH_PASS:
                filter_params.append(
                    _pass_biquad_params(high_pass=True, w_0=w_0, alpha=alpha, channels=channels)
                )
            elif b.type == ParametricEQBandType.LOW_PASS:
                filter_params.append(
                    _pass_biquad_params(high_pass=False, w_0=w_0, alpha=alpha, channels=channels)
                )
            elif b.type == ParametricEQBandType.NOTCH:
                b0 = 1
                b1 = -2 * math.cos(w_0)
                b2 = 1
                a0 = 1 + alpha
                a1 = -2 * math.cos(w_0)
                a2 = 1 - alpha

                filter_params.append(
                    f"biquad=b0={b0}:b1={b1}:b2={b2}:a0={a0}:a1={a1}:a2={a2}{channels}"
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
        if _channel_applies(dsp_filter.channel, input_format.channels):
            channel_suffix = (
                "" if dsp_filter.channel is AudioChannel.ALL else f":c={dsp_filter.channel}"
            )
            for section in range(order // 2):
                # Butterworth pole Q for this section
                q = 1 / (2 * math.cos(math.pi * (2 * section + 1) / (2 * order)))
                alpha = sin_w0 / (2 * q)
                filter_params.append(
                    _pass_biquad_params(
                        high_pass=high_pass, w_0=w_0, alpha=alpha, channels=channel_suffix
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

    if isinstance(dsp_filter, DelayFilter):
        if delay := _delay_filter(dsp_filter, input_format):
            filter_params.append(delay)

    if isinstance(dsp_filter, BassManagementFilter) and (
        bass := _bass_management_filter(dsp_filter, input_format)
    ):
        filter_params.append(bass)

    # the id rule also rejects the empty "no impulse response selected" value.
    # afir with a stereo impulse response drops every channel past the front pair,
    # so a wider stream uses one mono impulse response per speaker instead.
    if (
        isinstance(dsp_filter, ConvolutionFilter)
        and input_format.channels > 2
        and (surround_conv := _surround_convolution(dsp_filter, input_format, ir_dir, irs))
    ):
        filter_params.extend(surround_conv)
    elif (
        isinstance(dsp_filter, ConvolutionFilter)
        and input_format.channels <= 2
        and DSP_IR_ID_RE.match(dsp_filter.ir_id)
    ):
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


def _layout_channel_names(channels: int) -> tuple[str, ...]:
    """Return the FLAC channel names of a stream width."""
    if channels == 1:
        return ("FC",)
    if channels == 2:
        return ("FL", "FR")
    return FLAC_CHANNEL_NAMES.get(channels, ())


def convolution_ir_ids(dsp_filter: ConvolutionFilter, channels: int) -> tuple[str, ...]:
    """
    Return the impulse response ids a stream of this width will open.

    A stereo stream uses ``ir_id``. A wider stream uses the per-speaker ids of
    the channels that stream actually carries. Ids stored for another width stay
    in the config and are not opened.

    :param dsp_filter: Convolution filter whose ids are being collected.
    :param channels: Channel count of the stream the filter will run on.
    """
    if channels > 2:
        return tuple(
            ir_id
            for name in _layout_channel_names(channels)
            if (ir_id := dsp_filter.per_channel_irs.get(AudioChannel(name), ""))
        )
    return (dsp_filter.ir_id,) if dsp_filter.ir_id else ()


def _channel_applies(channel: AudioChannel, stream_channels: int) -> bool:
    """Return whether a stored channel target belongs on this stream."""
    if channel is AudioChannel.UNKNOWN:
        return False
    if channel is AudioChannel.ALL:
        return True
    return any(str(channel) == name for name in _layout_channel_names(stream_channels))


def _delay_filter(dsp_filter: DelayFilter, input_format: AudioFormat) -> str | None:
    """Return an adelay that aligns speakers by distance, or None when none is needed."""
    names = _layout_channel_names(input_format.channels)
    if not names:
        return None
    if not any(dsp_filter.distances.get(AudioChannel(name), 0.0) for name in names):
        return None
    nearest = min(dsp_filter.distances.get(AudioChannel(name), 0.0) for name in names)
    delays: list[str] = []
    any_delay = False
    for name in names:
        extra_m = dsp_filter.distances.get(AudioChannel(name), 0.0) - nearest
        samples = round(extra_m / _SPEED_OF_SOUND_M_S * input_format.sample_rate)
        if samples:
            any_delay = True
        delays.append(f"{samples}S")
    if not any_delay:
        return None
    return "adelay=" + "|".join(delays)


def _bass_management_filter(
    dsp_filter: BassManagementFilter, input_format: AudioFormat
) -> ComplexFilter | None:
    """Return the graph that moves bass from the mains onto LFE, if the layout has LFE."""
    names = _layout_channel_names(input_format.channels)
    layout = FFMPEG_LAYOUT.get(input_format.channels)
    if layout is None or "LFE" not in names:
        return None
    freq = dsp_filter.frequency
    mains = [name for name in names if name != "LFE"]
    highpass = ",".join(f"highpass=f={freq}:c={name}" for name in mains)
    bass_terms = "+".join(f"0.5*{name}" for name in mains)
    pan_parts = [f"{name}=0*{name}" for name in names if name != "LFE"]
    pan_parts.insert(names.index("LFE"), f"LFE={bass_terms}")
    lfe_gain = 10 ** (dsp_filter.lfe_gain / 20) if dsp_filter.lfe_gain else 1.0
    lfe_pan = "|".join(
        f"{name}={lfe_gain}*{name}" if name == "LFE" else f"{name}={name}" for name in names
    )
    body = (
        f"[{{in}}]asplit=2[bmm][bmb];"
        f"[bmb]lowpass=f={freq},pan={layout}|{'|'.join(pan_parts)}[bml];"
        f"[bmm]{highpass}[bmh];"
        f"[bmh][bml]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
        f"lowpass=f={freq}:c=LFE,pan={layout}|{lfe_pan}[{{out}}]"
    )
    return ComplexFilter(body=body, inputs=[])


def _surround_convolution(
    dsp_filter: ConvolutionFilter,
    input_format: AudioFormat,
    ir_dir: str,
    irs: Mapping[str, Mapping[str, Any]],
) -> list[str | ComplexFilter]:
    """Convolve each named speaker with its own mono impulse response."""
    names = _layout_channel_names(input_format.channels)
    layout = FFMPEG_LAYOUT.get(input_format.channels)
    if layout is None:
        return []
    assigned: list[tuple[str, str]] = []
    for name in names:
        ir_id = dsp_filter.per_channel_irs.get(AudioChannel(name), "")
        if ir_id and DSP_IR_ID_RE.match(ir_id) and ir_id in irs:
            assigned.append((name, ir_id))
    if not assigned:
        return []
    split_labels = "".join(f"[{name}]" for name in names)
    parts = [f"[{{in}}]channelsplit=channel_layout={layout}{split_labels}"]
    inputs: list[ComplexFilterInput] = []
    for index, (name, ir_id) in enumerate(assigned):
        # each speaker can hold an IR of its own rate, so every IR is brought to
        # the stream rate rather than moving the whole stream to one IR rate
        inputs.append(
            ComplexFilterInput(
                path=os.path.join(ir_dir, f"{ir_id}.wav"),
                filters=f"{get_resampler_filter()}:osr={input_format.sample_rate}",
            )
        )
        parts.append(f"[{name}][{{in{index}}}]afir=irnorm=1[{name}f]")
    # join wants the pads in layout order
    ordered = []
    assigned_names = {item[0] for item in assigned}
    for name in names:
        ordered.append(f"[{name}f]" if name in assigned_names else f"[{name}]")
    parts.append(f"{''.join(ordered)}join=inputs={len(names)}:channel_layout={layout}[{{out}}]")
    result: list[str | ComplexFilter] = [ComplexFilter(body=";".join(parts), inputs=inputs)]
    if dsp_filter.gain != 0:
        result.append(f"volume={dsp_filter.gain}dB")
    return result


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
