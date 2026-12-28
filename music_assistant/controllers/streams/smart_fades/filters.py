"""
Smart Fades - the FFmpeg filter toolset.

Each ``Filter`` is one tool a transition can apply to the fade-out/fade-in
stream pair; the renderer picks and orders them to realize a ``TransitionPlan``.
"""

import logging
from abc import ABC, abstractmethod
from enum import StrEnum

# asendcmd applies a command at the next frame and raw PCM arrives in 4096-sample
# (~93 ms) frames; re-chunked to 1024 samples and stepped every 25 ms, a 2-bar sweep
# at 128 BPM moves the gain below the cutoff ~0.4 dB per step instead of ~1.5 dB
HIGHPASS_SWEEP_FRAME_SAMPLES = 1024
HIGHPASS_SWEEP_STEP_S = 0.025
ECHO_DECAYS = (0.5, 0.25, 0.12, 0.06)
ECHO_DECLICK_S = 0.015
# Gain taken off the incoming track while the voice talks over it (0.6 is about -8 dB).
VOICE_OVER_DUCK_DEPTH = 0.6
# Ceiling of a mix that sums two streams at full level (a voice over music, an echo out's
# taps over the next track): full-scale material would clip.
MIX_CEILING_DB = -0.5
# Keep the unstretched start clear of the tempo filter's lookahead.
_STRETCH_WARMUP_S = 0.1
_MIN_UNITY_LEAD_S = 0.5


class Filter(ABC):
    """Abstract base class for audio filters."""

    output_fadeout_label: str
    output_fadein_label: str

    def __init__(self, logger: logging.Logger) -> None:
        """Initialize filter base class."""
        self.logger = logger

    @abstractmethod
    def apply(self, input_fadein_label: str, input_fadeout_label: str) -> list[str]:
        """Apply the filter and return the FFmpeg filter strings."""


class GradualTimeStretchFilter(Filter):
    """Gradual tempo change using asendcmd + rubberband with S-curve steps."""

    output_fadeout_label: str = "fadeout_gradstretch"
    output_fadein_label: str = "fadein_unchanged"

    def __init__(self, logger: logging.Logger, tempo_steps: list[tuple[float, float]]) -> None:
        """Initialize with tempo steps from compute_gradual_tempo_steps."""
        super().__init__(logger)
        # each tempo step is a tuple of (timestamp, tempo_ratio)
        self.tempo_steps = tempo_steps

    def apply(self, input_fadein_label: str, input_fadeout_label: str) -> list[str]:
        """Build FFmpeg filter string for gradual time stretching."""
        if not self.tempo_steps:
            self.output_fadeout_label = input_fadeout_label.strip("[]")
            self.output_fadein_label = input_fadein_label.strip("[]")
            return []

        cmd_parts = [f"{ts:.3f} rubberband@rb tempo {ratio:.6f}" for ts, ratio in self.tempo_steps]
        cmd_string = "; ".join(cmd_parts)
        initial_ratio = self.tempo_steps[0][1]

        stretch = (
            f"asendcmd=c='{cmd_string}',"
            f"rubberband@rb=tempo={initial_ratio:.6f}"
            ":transients=crisp:detector=compound:pitchq=quality"
        )
        incoming = f"{input_fadein_label} acopy [{self.output_fadein_label}]"
        if (
            initial_ratio != 1.0
            or len(self.tempo_steps) == 1
            or self.tempo_steps[1][0] < _MIN_UNITY_LEAD_S
        ):
            return [f"{input_fadeout_label} {stretch} [{self.output_fadeout_label}]", incoming]

        # Rubber Band starts from silence even at unity. Play the original
        # samples while it warms up on the same input so its commands stay
        # on the original timeline.
        return [
            f"{input_fadeout_label}asplit=2[direct][ramp]",
            f"[direct]atrim=end={_STRETCH_WARMUP_S}[start]",
            f"[ramp]{stretch},atrim=start={_STRETCH_WARMUP_S},asetpts=PTS-STARTPTS[rest]",
            f"[start][rest]concat=n=2:v=0:a=1[{self.output_fadeout_label}]",
            incoming,
        ]

    def __repr__(self) -> str:
        """Return string representation."""
        n = len(self.tempo_steps)
        start = self.tempo_steps[0][1] if self.tempo_steps else 1.0
        end = self.tempo_steps[-1][1] if self.tempo_steps else 1.0
        return f"GradualTimeStretch(steps={n}, {start:.4f}->{end:.4f})"


class FadeInTrimFilter(Filter):
    """Filter that trims incoming track to align with downbeats."""

    output_fadeout_label: str = "fadeout_beatalign"
    output_fadein_label: str = "fadein_beatalign"

    def __init__(self, logger: logging.Logger, fadein_start_pos: float):
        """
        Initialize beat align filter.

        :param fadein_start_pos: Position in seconds to trim the incoming track to.
        """
        self.fadein_start_pos = fadein_start_pos
        super().__init__(logger)

    def apply(self, input_fadein_label: str, input_fadeout_label: str) -> list[str]:
        """Trim the incoming track to align with downbeats."""
        return [
            f"{input_fadeout_label}anull[{self.output_fadeout_label}]",  # codespell:ignore anull
            f"{input_fadein_label}atrim=start={self.fadein_start_pos},asetpts=PTS-STARTPTS[{self.output_fadein_label}]",
        ]

    def __repr__(self) -> str:
        """Return string representation of FadeInTrimFilter."""
        return f"FadeInTrim(start={self.fadein_start_pos:.2f}s)"


class FadeOutTrimFilter(Filter):
    """Filter that trims trailing (silent) audio off the outgoing track's tail."""

    output_fadeout_label: str = "fadeout_tailtrim"
    output_fadein_label: str = "fadein_tailtrim"

    def __init__(self, logger: logging.Logger, fadeout_end_pos: float, trimmed_seconds: float):
        """
        Initialize fade-out trim filter.

        :param fadeout_end_pos: Position in seconds where the outgoing track's
            audible content ends; everything after it is dropped.
            Measured on the untrimmed input timeline, so this filter must precede
            any time-stretching filter in the chain.
        :param trimmed_seconds: Amount of trailing audio in seconds that the trim
            drops, for logging/debugging purposes.
        """
        self.fadeout_end_pos = fadeout_end_pos
        self.trimmed_seconds = trimmed_seconds
        super().__init__(logger)

    def apply(self, input_fadein_label: str, input_fadeout_label: str) -> list[str]:
        """Trim the outgoing track's tail at the effective audio end."""
        return [
            f"{input_fadeout_label}atrim=end={self.fadeout_end_pos:.3f},"
            f"asetpts=PTS-STARTPTS[{self.output_fadeout_label}]",
            f"{input_fadein_label}anull[{self.output_fadein_label}]",  # codespell:ignore anull
        ]

    def __repr__(self) -> str:
        """Return string representation of FadeOutTrimFilter."""
        return f"FadeOutTrim(end={self.fadeout_end_pos:.2f}s, trimmed={self.trimmed_seconds:.2f}s)"


class ShelfType(StrEnum):
    """EQ band for a scheduled-gain filter; values are the ffmpeg filter names."""

    LOW = "lowshelf"
    HIGH = "highshelf"
    PEAK = "equalizer"


class ShelfFilter(Filter):
    """Shelving EQ whose gain follows a scheduled ramp (asendcmd-driven)."""

    def __init__(
        self,
        logger: logging.Logger,
        shelf_type: ShelfType,
        frequency: int,
        gain_steps: list[tuple[float, float]],
        stream_type: str,
    ):
        """
        Initialize shelf filter.

        :param shelf_type: Which shelving band to process.
        :param frequency: Shelf corner frequency in Hz.
        :param gain_steps: Schedule of (time_seconds, gain_db); the first step at
            t=0 sets the initial gain.
        :param stream_type: 'fadeout' or 'fadein' - which stream to process.
        """
        self.shelf_type = shelf_type
        self.frequency = frequency
        self.gain_steps = gain_steps
        self.stream_type = stream_type
        band = "low" if shelf_type is ShelfType.LOW else "high"
        if stream_type == "fadeout":
            self.output_fadeout_label = f"fadeout_{band}shelf"
            self.output_fadein_label = f"fadein_pt_{band}_out"
        else:
            self.output_fadeout_label = f"fadeout_pt_{band}_in"
            self.output_fadein_label = f"fadein_{band}shelf"
        super().__init__(logger)

    def apply(self, input_fadein_label: str, input_fadeout_label: str) -> list[str]:
        """Generate the shelf chain on this filter's stream and passthrough on the other."""
        if self.stream_type == "fadeout":
            input_label, output_label = input_fadeout_label, self.output_fadeout_label
            pass_in, pass_out = input_fadein_label, self.output_fadein_label
        else:
            input_label, output_label = input_fadein_label, self.output_fadein_label
            pass_in, pass_out = input_fadeout_label, self.output_fadeout_label
        band = "low" if self.shelf_type is ShelfType.LOW else "high"
        instance = f"{self.shelf_type}@{self.stream_type}_{band}"
        cmd = "; ".join(f"{t:.3f} {instance} g {g:.2f}" for t, g in self.gain_steps)
        initial = self.gain_steps[0][1]
        return [
            f"{pass_in}anull[{pass_out}]",  # codespell:ignore anull
            f"{input_label}asendcmd=c='{cmd}',"
            f"{instance}=g={initial:.2f}:f={self.frequency}:width_type=q:width=0.707"
            f"[{output_label}]",
        ]

    def __repr__(self) -> str:
        """Return string representation of ShelfFilter."""
        gains = f"{self.gain_steps[0][1]:.0f}->{self.gain_steps[-1][1]:.0f}dB"
        return f"Shelf({self.shelf_type}@{self.frequency}Hz {self.stream_type} {gains})"


class PeakFilter(Filter):
    """Parametric peak EQ (mid swap) whose gain follows a scheduled ramp (asendcmd-driven)."""

    def __init__(
        self,
        logger: logging.Logger,
        frequency: int,
        width_oct: float,
        gain_steps: list[tuple[float, float]],
        stream_type: str,
    ):
        """
        Initialize peak filter.

        :param frequency: Peak center frequency in Hz.
        :param width_oct: Peak bandwidth in octaves.
        :param gain_steps: Schedule of (time_seconds, gain_db); the first step at
            t=0 sets the initial gain.
        :param stream_type: 'fadeout' or 'fadein' - which stream to process.
        """
        self.frequency = frequency
        self.width_oct = width_oct
        self.gain_steps = gain_steps
        self.stream_type = stream_type
        if stream_type == "fadeout":
            self.output_fadeout_label = "fadeout_midswap"
            self.output_fadein_label = "fadein_pt_midswap"
        else:
            self.output_fadeout_label = "fadeout_pt_midswap"
            self.output_fadein_label = "fadein_midswap"
        super().__init__(logger)

    def apply(self, input_fadein_label: str, input_fadeout_label: str) -> list[str]:
        """Generate the peak EQ chain on this filter's stream and passthrough on the other."""
        if self.stream_type == "fadeout":
            input_label, output_label = input_fadeout_label, self.output_fadeout_label
            pass_in, pass_out = input_fadein_label, self.output_fadein_label
        else:
            input_label, output_label = input_fadein_label, self.output_fadein_label
            pass_in, pass_out = input_fadeout_label, self.output_fadeout_label
        instance = f"{ShelfType.PEAK}@{self.stream_type}_mid"
        cmd = "; ".join(f"{t:.3f} {instance} g {g:.2f}" for t, g in self.gain_steps)
        initial = self.gain_steps[0][1]
        return [
            f"{pass_in}anull[{pass_out}]",  # codespell:ignore anull
            f"{input_label}asendcmd=c='{cmd}',"
            f"{instance}=g={initial:.2f}:f={self.frequency}:width_type=o:width={self.width_oct}"
            f"[{output_label}]",
        ]

    def __repr__(self) -> str:
        """Return string representation of PeakFilter."""
        gains = f"{self.gain_steps[0][1]:.0f}->{self.gain_steps[-1][1]:.0f}dB"
        return f"Peak({self.frequency}Hz {self.stream_type} {gains})"


class HighPassSweepFilter(Filter):
    """High-pass on the outgoing stream whose cutoff sweeps up over a window (asendcmd-driven)."""

    output_fadeout_label: str = "fadeout_highpass"
    output_fadein_label: str = "fadein_pt_highpass"

    def __init__(
        self,
        logger: logging.Logger,
        start_s: float,
        end_s: float,
        *,
        start_hz: float,
        end_hz: float,
    ) -> None:
        """
        Initialize high-pass sweep filter.

        :param start_s: Time in seconds on the outgoing stream where the sweep starts;
            the stream passes untouched before it.
        :param end_s: Time in seconds where the sweep reaches ``end_hz``; the cutoff
            holds there afterwards. Equal to ``start_s`` for an instant switch.
        :param start_hz: Cutoff in Hz at the sweep start.
        :param end_hz: Cutoff in Hz at and after the sweep end.
        """
        self.start_s = start_s
        self.end_s = end_s
        self.start_hz = start_hz
        self.end_hz = end_hz
        super().__init__(logger)

    def apply(self, input_fadein_label: str, input_fadeout_label: str) -> list[str]:
        """Generate the swept high-pass on the outgoing stream and passthrough on the incoming."""
        instance = "highpass@fadeout_hp"
        cmd = "; ".join(f"{t:.3f} {instance} f {hz:.1f}" for t, hz in self._sweep_steps())
        return [
            f"{input_fadein_label}anull[{self.output_fadein_label}]",  # codespell:ignore anull
            f"{input_fadeout_label}asetnsamples=n={HIGHPASS_SWEEP_FRAME_SAMPLES}:p=0,"
            f"asendcmd=c='{cmd}',{instance}=f={self.start_hz:.1f}"
            f":enable='gte(t,{self.start_s:.3f})'[{self.output_fadeout_label}]",
        ]

    def __repr__(self) -> str:
        """Return string representation of HighPassSweepFilter."""
        return (
            f"HighPassSweep({self.start_hz:.0f}->{self.end_hz:.0f}Hz, "
            f"{self.start_s:.2f}s->{self.end_s:.2f}s)"
        )

    def _sweep_steps(self) -> list[tuple[float, float]]:
        """Return the (time_seconds, cutoff_hz) schedule, log-spaced over the sweep window."""
        duration = max(0.0, self.end_s - self.start_s)
        count = max(1, round(duration / HIGHPASS_SWEEP_STEP_S))
        ratio = self.end_hz / self.start_hz
        return [
            (self.start_s + duration * k / count, self.start_hz * ratio ** (k / count))
            for k in range(1, count + 1)
        ]


class EchoOutFilter(Filter):
    """
    Cut the outgoing stream at a downbeat and echo its last beat out.

    The dry signal stops at the cut; the beat before it repeats at the outgoing
    tempo with decaying taps, and the stream keeps its length (silence after
    the last tap), so the blend can still position itself by sample count.
    """

    output_fadeout_label: str = "fadeout_echo"
    output_fadein_label: str = "fadein_pt_echo"

    def __init__(
        self,
        logger: logging.Logger,
        cut_s: float,
        beat_s: float,
    ) -> None:
        """
        Initialize echo-out filter.

        :param cut_s: Time in seconds on the outgoing stream where the dry signal stops.
        :param beat_s: Length of one beat in seconds: the repeated slice before the
            cut and the spacing of the taps.
        """
        self.cut_s = cut_s
        self.beat_s = beat_s
        super().__init__(logger)

    def apply(self, input_fadein_label: str, input_fadeout_label: str) -> list[str]:
        """Generate the echo out on the outgoing stream and passthrough on the incoming."""
        cut = self.cut_s
        delays = "|".join(f"{k * self.beat_s * 1000:.3f}" for k in range(1, len(ECHO_DECAYS) + 1))
        decays = "|".join(f"{decay:g}" for decay in ECHO_DECAYS)
        # the echoed slice is gated to the beat before the cut, with de-click edges
        # inside it, so no audio from past the cut reaches the taps. aecho without
        # its dry input (in_gain=0) is just the taps; its tail beyond the stream end
        # is dropped by amix following the dry side's length.
        return [
            f"{input_fadein_label}anull[{self.output_fadein_label}]",  # codespell:ignore anull
            f"{input_fadeout_label}asplit=2[echo_dry][echo_src]",
            f"[echo_dry]afade=t=out:st={cut:.3f}:d={ECHO_DECLICK_S}[echo_cut]",
            f"[echo_src]afade=t=in:st={max(0.0, cut - self.beat_s):.3f}:d={ECHO_DECLICK_S},"
            f"afade=t=out:st={max(0.0, cut - ECHO_DECLICK_S):.3f}:d={ECHO_DECLICK_S},"
            f"aecho=in_gain=0:out_gain=1:delays={delays}:decays={decays}[echo_wet]",
            "[echo_cut][echo_wet]amix=inputs=2:duration=first:normalize=0"
            f"[{self.output_fadeout_label}]",
        ]

    def __repr__(self) -> str:
        """Return string representation of EchoOutFilter."""
        return f"EchoOut(cut={self.cut_s:.2f}s, beat={self.beat_s:.3f}s, taps={len(ECHO_DECAYS)})"


class StreamingCrossfadeFilter(Filter):
    """
    Crossfade that emits blended output while the fade-in input is still arriving.

    Same math as ffmpeg's acrossfade (a faded-out and a faded-in stream, summed),
    but built from afade+adelay+amix, which produce a frame as soon as both inputs
    have one — acrossfade holds all output back until its second input hits EOF,
    which stalls a fade against a realtime source for the whole overlap.

    With ``pre_crossfade_samples`` the blend is positioned: the outgoing stream
    plays that long untouched (the incoming side is delayed silence there), fades
    over the overlap, and is cut hard at the planned end — a time-stretched
    branch may land slightly off its planned length, and the cut keeps such
    drift out of the incoming track's audio. Without it, both inputs must hold
    exactly the overlap.
    """

    output_fadeout_label: str = "crossfade"
    output_fadein_label: str = "crossfade"

    def __init__(
        self,
        logger: logging.Logger,
        crossfade_samples: int,
        *,
        pre_crossfade_samples: int = 0,
        fadeout_delay_samples: int = 0,
        fadeout_curve: str = "qsin",
        fadein_curve: str = "qsin",
        limit_db: float | None = None,
        limit_ramp_samples: int = 0,
    ):
        """
        Initialize streaming crossfade filter.

        :param crossfade_samples: Overlap length in PCM samples.
        :param pre_crossfade_samples: Samples of the outgoing stream played
            untouched before the overlap begins.
        :param fadeout_delay_samples: Samples of the overlap in which the outgoing stream
            still plays at full level, before it fades over the rest.
        :param fadeout_curve: afade curve applied to the outgoing stream.
        :param fadein_curve: afade curve applied to the incoming stream.
        :param limit_db: Peak ceiling in dB the mix is limited to; None leaves it unlimited.
        :param limit_ramp_samples: Ease from full scale to the mix ceiling and back.
        """
        self.crossfade_samples = crossfade_samples
        self.pre_crossfade_samples = pre_crossfade_samples
        self.fadeout_delay_samples = fadeout_delay_samples
        self.fadeout_curve = fadeout_curve
        self.fadein_curve = fadein_curve
        self.limit_db = limit_db
        self.limit_ramp_samples = limit_ramp_samples
        super().__init__(logger)

    def apply(self, input_fadein_label: str, input_fadeout_label: str) -> list[str]:
        """Apply the afade+adelay+amix filter chain."""
        ns = self.crossfade_samples
        pre = self.pre_crossfade_samples
        delay = self.fadeout_delay_samples
        fadeout_chain = (
            f"afade=t=out:start_sample={pre + delay}:nb_samples={ns - delay}"
            f":curve={self.fadeout_curve}"
        )
        fadein_chain = f"afade=t=in:start_sample=0:nb_samples={ns}:curve={self.fadein_curve}"
        if pre:
            fadeout_chain += f",atrim=end_sample={pre + ns}"
            fadein_chain += f",adelay={pre}S:all=1"
        mix = "[xfade_out][xfade_in]amix=inputs=2:normalize=0"
        if self.limit_db is not None:
            mix += self._limit_mix(self.limit_db)
        # equal-power qsin curves; the default tri/tri dips ~3dB mid-fade on uncorrelated
        # material. The final output stays unlabeled: this filter ends the chain and an
        # unconnected named output fails the whole graph.
        return [
            f"{input_fadeout_label}{fadeout_chain}[xfade_out]",
            f"{input_fadein_label}{fadein_chain}[xfade_in]",
            mix,
        ]

    def __repr__(self) -> str:
        """Return string representation of StreamingCrossfadeFilter."""
        if self.pre_crossfade_samples:
            return (
                f"StreamingCrossfade(pre={self.pre_crossfade_samples}, ns={self.crossfade_samples})"
            )
        return f"StreamingCrossfade(ns={self.crossfade_samples})"

    def _limit_mix(self, ceiling_db: float) -> str:
        """Limit the sum without turning down the solo audio at either end."""
        limiter = f",alimiter=limit={ceiling_db}dB:level=false:latency=true"
        ramp = min(self.limit_ramp_samples, self.crossfade_samples // 2)
        if not ramp:
            return limiter
        # Switching the ceiling on a loud beat clicks. Ramp the gain into
        # a fixed limiter instead. The opposite ramps after it cancel the
        # gain change to within 0.01 dB for our -0.5 dB ceiling. Away from
        # the ramps two fades are at their floor, so restore that gain.
        floor = 10 ** (ceiling_db / 20)
        first = max(0, self.pre_crossfade_samples - ramp // 2)
        last = self.pre_crossfade_samples + self.crossfade_samples - ramp
        enter = f"start_sample={first}:nb_samples={ramp}:silence={floor}"
        leave = f"start_sample={last}:nb_samples={ramp}:silence={floor}"
        # amix can lose timestamps as the first input ends mid-frame. Count
        # the mixed samples so the final ramp stays put across chunk sizes.
        return (
            f",asetpts=N,afade=t=in:{enter},afade=t=out:{leave}"
            f"{limiter},afade=t=out:{enter},afade=t=in:{leave}"
            f",volume={-2 * ceiling_db}dB:precision=double"
        )


class VoiceOverMixFilter(Filter):
    """
    Mix the outgoing voice over the start of the incoming track, ducking the track under it.

    The outgoing stream plays untouched. The incoming stream is held at the ducked level
    for the overlap and ramps back to full level after it; the sum is limited to stay
    clear of clipping.
    """

    output_fadeout_label: str = "voice_over"
    output_fadein_label: str = "voice_over"

    def __init__(
        self,
        logger: logging.Logger,
        overlap_seconds: float,
        ramp_seconds: float,
    ) -> None:
        """
        Initialize the voice over mix filter.

        :param overlap_seconds: How long the voice plays over the incoming track.
        :param ramp_seconds: How long the incoming track takes to return to full level
            once the overlap has ended.
        """
        self.overlap_seconds = overlap_seconds
        self.ramp_seconds = ramp_seconds
        super().__init__(logger)

    def apply(self, input_fadein_label: str, input_fadeout_label: str) -> list[str]:
        """Apply the duck envelope, mix and limiter chain."""
        overlap = self.overlap_seconds
        ramp = self.ramp_seconds
        # 1 - depth while the voice talks, a linear ramp back to 1 after it
        envelope = (
            f"1-{VOICE_OVER_DUCK_DEPTH}*max(0\\,min(1\\,({overlap:.3f}+{ramp:.3f}-t)/{ramp:.3f}))"
        )
        fadein_chain = f"volume=eval=frame:volume='{envelope}'"
        # the final output stays unlabeled: this filter ends the chain
        return [
            f"{input_fadein_label}{fadein_chain}[voice_over_in]",
            f"{input_fadeout_label}[voice_over_in]amix=inputs=2:normalize=0,"
            f"alimiter=limit={MIX_CEILING_DB}dB:level=false:latency=true",
        ]

    def __repr__(self) -> str:
        """Return string representation of VoiceOverMixFilter."""
        return f"VoiceOverMix(overlap={self.overlap_seconds:.2f}s)"
