"""FFMpeg related helpers."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import socket
import time
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from contextlib import AsyncExitStack, aclosing, suppress
from copy import copy
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING, Final, NamedTuple, NoReturn

from music_assistant_models.enums import ChannelLayout, ContentType, SpatialFormat
from music_assistant_models.errors import AudioError
from music_assistant_models.helpers import set_global_cache_values

from music_assistant.constants import (
    CACHE_ATTR_LIBSOXR_PRESENT,
    MASS_USER_AGENT,
    MULTI_CHANNEL_LAYOUTS,
    STEREO_SOURCES_ALL_SPEAKERS,
    STEREO_SOURCES_FRONT_SPEAKERS,
    STEREO_SOURCES_UPMIX,
    VERBOSE_LOG_LEVEL,
)

from .dsp import ComplexFilter, ComplexFilterInput, get_resampler_filter
from .json import json_loads
from .process import AsyncProcess, check_output
from .util import close_async_generator

if TYPE_CHECKING:
    from music_assistant_models.media_items import AudioFormat

LOGGER = logging.getLogger("ffmpeg")
MINIMAL_FFMPEG_VERSION = 8
CACHE_ATTR_FFMPEG_VERSION: Final[str] = "ffmpeg_version"
DEFAULT_MP3_BIT_RATE: Final[int] = 320
DEFAULT_AAC_BIT_RATE: Final[int] = 256
# Maximum seconds to spend detecting the format of a source before it is decoded.
AUDIO_PROBE_TIMEOUT: Final[int] = 5
# Maximum seconds the music waits for the next audio of a live overlay.
LIVE_OVERLAY_TIMEOUT: Final[int] = 5
# The profiles of a codec, by their ffmpeg name, that carry spatial audio on top of the channels
_SPATIAL_PROFILES: Final[dict[str, SpatialFormat]] = {
    "Dolby Digital Plus + Dolby Atmos": SpatialFormat.DOLBY_ATMOS,
    "Dolby TrueHD + Dolby Atmos": SpatialFormat.DOLBY_ATMOS,
}
# A quoted name (taken whole, spaces and all) or a plain word of an ffmpeg log line
_LOG_WORD_PATTERN: Final = re.compile(r"'[^'\n]*'|\"[^\"\n]*\"|[^\s'\"]+")
# Options whose value can hold a secret, with the placeholder logged in its place
_MASKED_OPTION_PLACEHOLDERS: Final[dict[str, str]] = {
    "-decryption_key": "<KEY>",
    "-headers": "<HEADERS>",
}
# The key in ffmpeg's debug level echo of the -decryption_key option
_DECRYPTION_KEY_ECHO_PATTERN: Final = re.compile(
    r"(Reading option '-decryption_key' .* with argument ')[^'\n]*"
)
# The value of a credential header in the headers that ffmpeg logs at its debug level. A
# provider that sends another credential header adds its name here.
_CREDENTIAL_HEADER_PATTERN: Final = re.compile(r"\b(authorization|cookie):[^\n]*", re.IGNORECASE)

# FFmpeg's mono->stereo rematrix spreads a source at 1/sqrt(2) per channel; this factor
# restores its original level. _get_channel_conform_filter avoids the same loss on the
# main decode path by duplicating the channel instead.
_MONO_WIDEN_COMPENSATION: Final[float] = 2**0.5

# FFmpeg's layout of six channels whose surround pair has the name of the side pair of 7.1
_SIDE_PAIR_LAYOUT: Final[str] = "5.1(side)"
_SIDE_PAIR_CHANNELS: Final[int] = 6

# The speakers of one side of a layout that a side of a stereo source plays on: front, back
# and side. Centre and LFE get nothing of a stereo source.
_SIDE_SPEAKERS: Final[dict[int, tuple[str, ...]]] = {6: ("F", "B"), 8: ("F", "B", "S")}
# Below this frequency a placed stereo source stays on the front pair at its own level, so
# its bass is the same on the front speakers, and on the LFE channel of a player that sends
# its bass there, whichever placement plays. It lies above every crossover frequency a
# player can be set to.
_PLACEMENT_SPLIT_HZ: Final[int] = 250
# The level the surround filter loses on the speakers together, which the upmix adds back.
# It loses a decibel more into a layout without a centre or without surround speakers.
_UPMIX_MAKE_UP_DB: Final[float] = 2.0
_SMALL_LAYOUT_UPMIX_MAKE_UP_DB: Final[float] = 3.0
# The surround filter puts out its audio half a window (4096 samples by default) late, at
# every sample rate. Padding the end and trimming that much off the start lines the upmix up
# with its source to the sample and keeps its length.
_UPMIX_DELAY_SAMPLES: Final[int] = 2048
# The least a placement starts ahead of a read that goes on inside audio that plays: a
# window of the surround filter. The split has settled by then at every sample rate.
_PLACEMENT_LEAD_IN_FRAMES: Final[int] = 2 * _UPMIX_DELAY_SAMPLES


class DolbyDigitalCodec(NamedTuple):
    """How a stream is encoded in a Dolby Digital codec."""

    # the name of its ffmpeg encoder
    encoder: str
    # in kbit/s
    bit_rate: int
    frame_samples: int


# The Dolby Digital codecs a stream can be encoded in. Dolby Digital Plus (E-AC-3) has the
# highest bit rate that a frame of 1536 samples holds.
DOLBY_DIGITAL_CODECS: Final[dict[ContentType, DolbyDigitalCodec]] = {
    ContentType.EAC3: DolbyDigitalCodec(encoder="eac3", bit_rate=1024, frame_samples=1536),
}
# The dialogue level (dialnorm, in dB below full scale) a Dolby Digital stream is marked with. The
# decoder of a speaker changes the volume to bring that level to -20 dB, so a stream marked at
# -20 dB plays as loud as the same audio in another codec.
_DOLBY_DIGITAL_DIALOGUE_LEVEL: Final[int] = -20


class _SpeakerLayout(NamedTuple):
    """How audio is brought into a layout of a multi-channel player."""

    # channel count of the stream the layout plays in
    channels: int
    # FFmpeg's layout of the speakers, with the surround pair named as the side pair of 7.1,
    # that a wider source is folded into. None where the stream holds every speaker
    fold: str | None
    # the speakers of one side that a side of a stereo source plays on (see _SIDE_SPEAKERS)
    side_speakers: tuple[str, ...]
    # FFmpeg's layout the surround filter upmixes a stereo source into, in the names of the
    # stream. The filter makes no LFE here, so a layout with one stands for one without
    upmix: str
    upmix_make_up: float
    # the most channels that join another one in a speaker where 5.1 and where 7.1 audio is
    # brought into the layout
    joined: tuple[int, int]


# The layouts are named one by one: FFmpeg reads 4.0 and 4.1 as layouts with a back centre.
_SPEAKER_LAYOUTS: Final[dict[ChannelLayout, _SpeakerLayout]] = {
    ChannelLayout.LAYOUT_3_0: _SpeakerLayout(
        6, "3.0", ("F",), "3.0", _SMALL_LAYOUT_UPMIX_MAKE_UP_DB, (1, 2)
    ),
    ChannelLayout.LAYOUT_3_1: _SpeakerLayout(
        6, "3.1", ("F",), "3.0", _SMALL_LAYOUT_UPMIX_MAKE_UP_DB, (1, 2)
    ),
    ChannelLayout.LAYOUT_4_0: _SpeakerLayout(
        6, "quad(side)", _SIDE_SPEAKERS[6], "quad", _SMALL_LAYOUT_UPMIX_MAKE_UP_DB, (1, 1)
    ),
    ChannelLayout.LAYOUT_4_1: _SpeakerLayout(
        6, "FL+FR+LFE+SL+SR", _SIDE_SPEAKERS[6], "quad", _SMALL_LAYOUT_UPMIX_MAKE_UP_DB, (1, 1)
    ),
    ChannelLayout.LAYOUT_5_0: _SpeakerLayout(
        6, "5.0(side)", _SIDE_SPEAKERS[6], "5.1", _UPMIX_MAKE_UP_DB, (0, 1)
    ),
    ChannelLayout.LAYOUT_5_1: _SpeakerLayout(
        6, None, _SIDE_SPEAKERS[6], "5.1", _UPMIX_MAKE_UP_DB, (0, 1)
    ),
    ChannelLayout.LAYOUT_7_1: _SpeakerLayout(
        8, None, _SIDE_SPEAKERS[8], "7.1", _UPMIX_MAKE_UP_DB, (0, 0)
    ),
}

# FFmpeg applies these to the single input they precede, not to the command as a whole,
# so every input we open has to bring its own copy.
_STREAM_PROTOCOLS: Final = "hls,http,https,tcp,tls,crypto,data,rtp,udp"
_PROBE_ARGS: Final[list[str]] = [
    "-probesize",
    "8096",
    "-analyzeduration",
    "500000",  # 0.5 seconds should be enough to detect the format
]
_INPUT_READ_ARGS: Final[list[str]] = [
    "-protocol_whitelist",
    f"{_STREAM_PROTOCOLS},file,pipe,fd",
    *_PROBE_ARGS,
]
# URL inputs and their playlist entries must not open local files or descriptors.
_URL_INPUT_READ_ARGS: Final[list[str]] = [
    "-protocol_whitelist",
    _STREAM_PROTOCOLS,
    *_PROBE_ARGS,
]

# Regex patterns to extract audio format details from ffmpeg's stderr output.
# Examples of the lines we parse:
#   Stream #0:0: Audio: mp3, 44100 Hz, stereo, fltp, 320 kb/s
#   Stream #0:0(eng): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, stereo, fltp, 254 kb/s
#   Stream #0:0: Audio: flac, 96000 Hz, stereo, s32 (24 bit)
#   Duration: 00:03:25.78, start: 0.000000, bitrate: 320 kb/s
_FFMPEG_SAMPLE_RATE_RE: Final = re.compile(r"(\d+) Hz")
_FFMPEG_BIT_RATE_RE: Final = re.compile(r"(\d+) kb/s")
_FFMPEG_EXPLICIT_BIT_DEPTH_RE: Final = re.compile(r"\((\d+) bit\)")
_FFMPEG_SAMPLE_FMT_RE: Final = re.compile(r"\b(u8p?|s16p?|s24p?|s32p?|fltp?|dblp?)\b")
_FFMPEG_DURATION_RE: Final = re.compile(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)")
_URL_SCHEME_RE: Final = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)

# Mapping from ffmpeg sample format token to bit depth.
# Note: planar variants (suffix 'p') describe memory layout only.
# Floating point formats (flt/fltp/dbl/dblp) are typically the decoder's internal
# representation for lossy codecs and do not reflect source bit depth, so the
# caller decides whether to apply them based on the codec.
_SAMPLE_FMT_BIT_DEPTH: Final[dict[str, int]] = {
    "u8": 8,
    "u8p": 8,
    "s16": 16,
    "s16p": 16,
    "s24": 24,
    "s24p": 24,
    "s32": 32,
    "s32p": 32,
    "flt": 32,
    "fltp": 32,
    "dbl": 64,
    "dblp": 64,
}


@dataclass
class FFMpegStreamInfo:
    """Audio format details detected by ffmpeg or ffprobe."""

    codec: ContentType
    sample_rate: int | None = None
    bit_depth: int | None = None
    bit_rate: int | None = None
    channels: int | None = None
    # only ffprobe tells these: the variant of the codec, by its ffmpeg name, and the length
    profile: str | None = None
    duration: float | None = None


@dataclass(frozen=True)
class FlowLayout:
    """
    The layout of a multi-channel player that a continuous stream is built in.

    Every item of such a stream is brought into the layout where it is read (see
    `get_ffmpeg_layout_filter`), so whoever plays the stream does not fold it again.
    """

    # the layout the speakers of the player make together
    layout: ChannelLayout
    # how a mono or stereo item plays (the stereo sources setting)
    stereo_sources: str = STEREO_SOURCES_FRONT_SPEAKERS


@dataclass(frozen=True)
class LiveOverlay:
    """
    An audio overlay that comes in as a stream of raw PCM.

    It plays once, from its first sample on, until it ends, fails or hands over nothing for
    `LIVE_OVERLAY_TIMEOUT` seconds.
    """

    audio: AsyncGenerator[bytes]
    audio_format: AudioFormat
    # what the log calls the overlay
    name: str


class FFMpeg(AsyncProcess):
    """FFMpeg wrapped as AsyncProcess."""

    def __init__(  # noqa: PLR0913
        self,
        audio_input: AsyncGenerator[bytes] | str | int,
        input_format: AudioFormat,
        output_format: AudioFormat,
        filter_params: Sequence[str | ComplexFilter] | None = None,
        extra_input_args: list[str] | None = None,
        extra_output_args: list[str] | None = None,
        audio_output: str | int = "-",
        collect_log_history: bool = False,
        loglevel: str = "info",
        pass_fds: tuple[int, ...] = (),
        verify_ssl: bool = True,
        log_line_handler: Callable[[str], bool] | None = None,
        buffer_stdin: bool = True,
        channel_conform: bool = True,
    ) -> None:
        """Initialize AsyncProcess."""
        ffmpeg_args = get_ffmpeg_args(
            input_format=input_format,
            output_format=output_format,
            filter_params=filter_params or [],
            input_path=audio_input if isinstance(audio_input, str) else "-",
            output_path=audio_output if isinstance(audio_output, str) else "-",
            extra_input_args=extra_input_args or [],
            extra_output_args=extra_output_args or [],
            loglevel=loglevel,
            verify_ssl=verify_ssl,
            channel_conform=channel_conform,
        )
        self.audio_input = audio_input
        self.input_format = input_format
        self.collect_log_history = collect_log_history
        self.log_history: deque[str] = deque(maxlen=100)
        # takes the log lines it returns True for: those are neither kept nor logged
        self._log_line_handler = log_line_handler
        self.concat_error = False  # switch to True if concat demuxer fails on MultiPartFiles
        self._uses_concat_demuxer = "concat" in (extra_input_args or [])
        # a looping input reports the length of one pass, not the length of the stream
        self._loops_input = "-stream_loop" in (extra_input_args or [])
        # Audio format details for the input and output stream as detected from ffmpeg's
        # own stderr probe output. input_stream_info is also mirrored onto self.input_format
        # so callers that share the AudioFormat (e.g. streamdetails) pick up the corrected
        # values; output_stream_info is informational (useful for logging / future UI use).
        self.input_stream_info: FFMpegStreamInfo | None = None
        self.output_stream_info: FFMpegStreamInfo | None = None
        # Source duration in seconds as detected from the ffmpeg input log line,
        # or None if not yet parsed / not reported (e.g. live radio streams) or the input loops.
        self.parsed_duration: float | None = None
        # ffmpeg only guessed the duration from the bitrate, as it does without a header
        self.duration_estimated = False
        self._stdin_feeder_task: asyncio.Task[None] | None = None
        self._stdin_feeder_exception: Exception | None = None
        self._stderr_reader_task: asyncio.Task[None] | None = None
        # holds the detached abort-on-corrupt-stream task from _log_reader_task so it
        # isn't garbage collected mid-flight; not otherwise awaited
        self._abort_task: asyncio.Task[None] | None = None
        # ffmpeg emits 'Input #N, ...' and 'Output #N, ...' headers before each block of
        # 'Stream #' lines; we track which block the next stream line belongs to.
        # Defaults to "input" so a stray Stream # line before any header still routes there.
        self._current_log_section: str = "input"
        stdin: bool | int
        if audio_input == "-" or isinstance(audio_input, AsyncGenerator):
            stdin = True
        else:
            stdin = audio_input if isinstance(audio_input, int) else False
        stdout = audio_output if isinstance(audio_output, int) else bool(audio_output == "-")
        super().__init__(
            ffmpeg_args,
            stdin=stdin,
            stdout=stdout,
            stderr=True,
            pass_fds=pass_fds,
            buffer_stdin=buffer_stdin,
        )
        self.logger = LOGGER

    @property
    def stdin_feeder_exception(self) -> Exception | None:
        """Return the exception raised by the stdin feeder task, if any."""
        return self._stdin_feeder_exception

    async def start(self) -> None:
        """Perform Async init of process."""
        await super().start()
        if self.proc:
            self.logger = LOGGER.getChild(str(self.proc.pid))
        args_str = " ".join(
            _MASKED_OPTION_PLACEHOLDERS.get(option) or _mask_source(arg)
            for option, arg in pairwise(self._args)
        )
        self.logger.log(VERBOSE_LOG_LEVEL, "started with args: %s", args_str)
        self._stderr_reader_task = asyncio.create_task(self._log_reader_task())
        if isinstance(self.audio_input, AsyncGenerator):
            self._stdin_feeder_task = asyncio.create_task(self._feed_stdin())

    async def communicate(
        self,
        input: bytes | None = None,  # noqa: A002
        timeout: float | None = None,
    ) -> tuple[bytes, bytes]:
        """Override communicate to avoid blocking."""
        if self._stdin_feeder_task:
            await self._cancel_and_await(self._stdin_feeder_task, "stdin feeder")
        if self._stderr_reader_task:
            await self._cancel_and_await(self._stderr_reader_task, "stderr reader")
        return await super().communicate(input, timeout)

    async def _log_reader_task(self) -> None:
        """Read ffmpeg log from stderr."""
        decode_errors = 0
        decode_errors_reported = False
        async for line in self.iter_stderr():
            if self._log_line_handler is not None and self._log_line_handler(line):
                continue
            if self.collect_log_history:
                self.log_history.append(line)
            # ffmpeg logging can be quite verbose, so we only log critical errors
            # unless verbose logging is enabled
            if "critical" in line:
                self.logger.error(mask_ffmpeg_log(line))
            elif self.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
                self.logger.log(VERBOSE_LOG_LEVEL, mask_ffmpeg_log(line))

            if "Invalid data found when processing input" in line:
                decode_errors += 1
            if decode_errors >= 50 and not decode_errors_reported:
                # stream is too corrupted to bother decoding further: report once (instead
                # of promoting every remaining line to ERROR) and abort. close() awaits
                # this very stderr reader task, and a task awaiting itself raises
                # RuntimeError, so the abort must run as a detached task rather than be
                # awaited here.
                decode_errors_reported = True
                self.logger.error(
                    "Excessive decode errors (%d+) for this stream; aborting", decode_errors
                )
                self._abort_task = asyncio.create_task(self.close())

            # Log reconnection events for radio streams
            if "Opening" in line or "Reconnect" in line or "reconnect" in line:
                self.logger.debug("FFmpeg: %s", mask_ffmpeg_log(line))

            if self._uses_concat_demuxer and "Error during demuxing" in line:
                # this can occur if using the concat demuxer for multipart files
                # and should raise an exception to prevent false progress logging.
                # Other inputs log it harmlessly, e.g. a chunked HTTP source at EOF.
                self.concat_error = True

            # Track which ffmpeg block we're currently parsing so the next 'Stream #'
            # audio line is routed to the correct slot (input vs output).
            if line.startswith("Input #"):
                self._current_log_section = "input"
            elif line.startswith("Output #"):
                self._current_log_section = "output"

            # Capture the first audio stream line per section. Provider-supplied input
            # details are often incomplete (e.g. defaults to 44.1/16) or missing for
            # lossy codecs, so we mirror the parsed input values onto input_format too.
            if self._current_log_section == "input" and self.input_stream_info is None:
                if stream_info := parse_ffmpeg_stream_info(line):
                    self.input_stream_info = stream_info
                    self._log_stream_info("input", stream_info)
                    apply_stream_info(self.input_format, stream_info)
            elif self._current_log_section == "output" and self.output_stream_info is None:
                if stream_info := parse_ffmpeg_stream_info(line):
                    self.output_stream_info = stream_info
                    self._log_stream_info("output", stream_info)

            # Source duration is reported separately from the stream info. Useful when
            # the provider didn't supply one (some podcast feeds report total_time=0).
            if "Estimating duration from bitrate" in line and not self._loops_input:
                self.duration_estimated = True
            if self.parsed_duration is None and not self._loops_input:
                duration = parse_ffmpeg_duration(line)
                if duration is not None:
                    self.parsed_duration = duration
                    self.logger.debug("Detected input duration: %s seconds", duration)
            del line

    async def _feed_stdin(self) -> None:
        """Feed stdin with audio chunks from an AsyncGenerator."""
        assert not isinstance(self.audio_input, str | int)
        generator_exhausted = False
        cancelled = False
        status = "running"
        chunk_count = 0
        self.logger.log(VERBOSE_LOG_LEVEL, "Start reading audio data from source...")
        start = time.time()
        try:
            while True:
                try:
                    chunk = await anext(self.audio_input)
                except StopAsyncIteration:
                    generator_exhausted = True
                    break
                except Exception as err:
                    self._stdin_feeder_exception = err
                    raise
                chunk_count += 1
                if self.closed:
                    return
                await self.write(chunk)
        except asyncio.CancelledError:
            status = "cancelled"
            task = asyncio.current_task()
            assert task is not None
            # only cancelling this task skips the EOF below, as it could block on a
            # pipe nobody drains anymore; a source-raised cancellation is a clean
            # end that still flushes
            if task.cancelling():
                cancelled = True
            raise
        except Exception:
            status = "aborted with error"
            raise
        finally:
            self.logger.log(
                VERBOSE_LOG_LEVEL,
                "Reading audio data from source %s (%s chunks received) in %.2fs",
                status,
                chunk_count,
                time.time() - start,
            )
            if not cancelled:
                await self.write_eof()
            # we need to ensure that we close the async generator
            # if we get cancelled otherwise it keeps lingering forever
            if not generator_exhausted:
                await close_async_generator(self.audio_input)

    def _log_stream_info(self, label: str, info: FFMpegStreamInfo) -> None:
        """Log a parsed FFMpegStreamInfo object at debug level."""
        self.logger.debug(
            "Detected %s stream info: codec=%s sample_rate=%s bit_depth=%s bit_rate=%s kb/s",
            label,
            info.codec,
            info.sample_rate,
            info.bit_depth,
            info.bit_rate,
        )

    def _is_expected_task_error(self, err: BaseException) -> bool:
        """Return whether a helper task error is an expected outcome rather than a failure."""
        # a provider with no free source-stream slot is a normal outcome of a
        # speculative prefetch: the caller retries once the current stream releases it;
        # a live source that refuses the consumer is logged by the streams controller
        return _is_expected_source_error(err)


def parse_ffmpeg_stream_info(line: str) -> FFMpegStreamInfo | None:
    """
    Extract audio format details from an ffmpeg 'Stream #X: Audio: ...' log line.

    :param line: A single ffmpeg stderr log line.
    :returns: FFMpegStreamInfo when the line describes an audio stream,
        otherwise None.
    """
    if not (line.startswith("Stream #") and ": Audio: " in line):
        return None

    # the codec name is the first token right after "Audio: ", stripping
    # any trailing profile annotation like "(LC)" or container suffix
    codec_part = line.split(": Audio: ", 1)[1].split(" ", 1)[0].split(",", maxsplit=1)[0]
    codec = ContentType.try_parse(codec_part)

    info = FFMpegStreamInfo(codec=codec)
    if match := _FFMPEG_SAMPLE_RATE_RE.search(line):
        info.sample_rate = int(match.group(1))
    if match := _FFMPEG_BIT_RATE_RE.search(line):
        info.bit_rate = int(match.group(1))
    # Bit depth: an explicit "(N bit)" annotation wins (this is how ffmpeg reports
    # 24-bit FLAC stored in an s32 sample format), otherwise infer from the sample
    # format token. Lossy codecs report the decoder's internal precision (typically
    # fltp), so we ignore the sample format token for those.
    if match := _FFMPEG_EXPLICIT_BIT_DEPTH_RE.search(line):
        info.bit_depth = int(match.group(1))
    elif codec.is_lossless() and (match := _FFMPEG_SAMPLE_FMT_RE.search(line)):
        info.bit_depth = _SAMPLE_FMT_BIT_DEPTH.get(match.group(1))

    return info


def apply_stream_info(audio_format: AudioFormat, info: FFMpegStreamInfo) -> None:
    """
    Mirror detected stream details onto an AudioFormat, in place.

    :param audio_format: The format to update; anything sharing it sees the detected values.
    :param info: The detected stream details.
    """
    # content_type is the container format; only fill it in if the provider didn't
    # specify one. codec_type is the audio codec ffmpeg detected; only override
    # if we actually parsed a known codec (don't clobber a provider value with UNKNOWN).
    # A PCM codec never fills in the container: a PCM content_type makes ffmpeg read
    # the source as headerless raw samples, which turns a WAV/AIFF header into noise.
    if info.codec != ContentType.UNKNOWN:
        if audio_format.content_type == ContentType.UNKNOWN and not info.codec.is_pcm():
            audio_format.content_type = info.codec
        audio_format.codec_type = info.codec
    if info.sample_rate:
        audio_format.sample_rate = info.sample_rate
    if info.bit_depth:
        audio_format.bit_depth = info.bit_depth
    if info.bit_rate:
        audio_format.bit_rate = info.bit_rate
    if info.channels:
        audio_format.channels = info.channels


def tls_verify_args(input_path: str, verify_ssl: bool) -> list[str]:
    """Return the input args that skip certificate verification of an https source."""
    # FFmpeg 9 verifies certificates by default; announcements and providers with a
    # verify_ssl setting opt out for self-signed hosts. FFmpeg rejects the option on an input
    # that never uses TLS, so a plain-http url that redirects to https must add it itself
    # (see audiobookshelf).
    if verify_ssl or not input_path.startswith("https://"):
        return []
    return ["-tls_verify", "0"]


def user_agent_args(input_path: str, input_args: Sequence[str] = ()) -> list[str]:
    """
    Return the input args that identify Music Assistant to an HTTP source.

    Nothing is returned for a source that is not a URL, or when the input args already set
    a user agent of their own.

    :param input_path: Local file path or URL of the source.
    :param input_args: The input arguments the caller already passes for the source.
    """
    if not input_path.startswith("http") or _sets_user_agent(input_args):
        return []
    return ["-user_agent", MASS_USER_AGENT]


async def probe_audio_stream(
    input_path: str,
    extra_input_args: Sequence[str] = (),
    timeout: float = AUDIO_PROBE_TIMEOUT,
    pass_fds: tuple[int, ...] = (),
    verify_ssl: bool = True,
) -> FFMpegStreamInfo | None:
    """
    Detect the format of the first audio stream of a file or URL.

    :param input_path: Local file path or URL of the source.
    :param extra_input_args: Input arguments needed to open the source (e.g. headers).
    :param timeout: Maximum seconds the probe may take.
    :param pass_fds: Descriptors ffprobe needs to open the source.
    :param verify_ssl: Whether the certificate of an https source must be verified.
    :returns: The detected stream details, or None if the source could not be probed.
    """
    args = [
        "ffprobe",
        "-hide_banner",
        "-loglevel",
        "error",
        *_input_read_args(input_path),
        *extra_input_args,
        *tls_verify_args(input_path, verify_ssl),
        *user_agent_args(input_path, extra_input_args),
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=codec_name,profile,sample_rate,channels,sample_fmt,bits_per_raw_sample,"
        "bit_rate,duration:format=duration",
        "-of",
        "json",
        "-i",
        input_path,
    ]
    proc = AsyncProcess(args, stdout=True, pass_fds=pass_fds)
    try:
        await proc.start()
        stdout, _ = await proc.communicate(timeout=timeout)
    except TimeoutError:
        LOGGER.debug("ffprobe gave up after %s seconds", timeout)
        return None
    except OSError as err:
        LOGGER.debug("Unable to run ffprobe: %s", err)
        return None
    finally:
        # also reached on cancellation, so ffprobe never outlives its caller
        await proc.kill()
    if proc.returncode != 0:
        LOGGER.debug("ffprobe exited with code %s", proc.returncode)
        return None
    return _parse_ffprobe_stream_info(stdout)


def spatial_format_from_profile(profile: str | None) -> SpatialFormat | None:
    """
    Return the spatial audio an audio stream carries on top of its channels, None for none.

    :param profile: The profile ffprobe reports for the audio stream, None when it reports none.
    """
    return _SPATIAL_PROFILES.get(profile) if profile else None


def parse_ffmpeg_duration(line: str) -> float | None:
    """
    Extract the source duration in seconds from an ffmpeg 'Duration: ...' log line.

    :param line: A single ffmpeg stderr log line.
    :returns: Duration in seconds, or None if the line does not contain
        a parseable duration (e.g. 'Duration: N/A' on live streams).
    """
    match = _FFMPEG_DURATION_RE.search(line)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def mask_ffmpeg_log(text: str) -> str:
    """
    Return ffmpeg log output with its sources and the secrets it echoes masked.

    Masked are urls, file paths, data uris, the decryption key and the values of Cookie and
    Authorization headers.

    :param text: One or more lines that ffmpeg logged.
    """
    text = _DECRYPTION_KEY_ECHO_PATTERN.sub(r"\1<KEY>", text)
    text = _CREDENTIAL_HEADER_PATTERN.sub(r"\1: <SECRET>", text)
    return _LOG_WORD_PATTERN.sub(_mask_log_word, text)


async def get_ffmpeg_stream(  # noqa: PLR0913
    audio_input: AsyncGenerator[bytes] | str,
    input_format: AudioFormat,
    output_format: AudioFormat,
    filter_params: Sequence[str | ComplexFilter] | None = None,
    chunk_size: int | None = None,
    extra_input_args: list[str] | None = None,
    extra_output_args: list[str] | None = None,
    pass_fds: tuple[int, ...] = (),
    verify_ssl: bool = True,
    channel_conform: bool = True,
    *,
    zero_wav_data_size: bool = False,
    wav_data_size: int | None = None,
) -> AsyncGenerator[bytes]:
    """
    Get the ffmpeg audio stream as async generator.

    Takes care of resampling and/or recoding if needed.

    :param audio_input: The audio to process: a generator of chunks, or a path or URL ffmpeg
        opens itself.
    :param input_format: The format of the input audio.
    :param output_format: The format to output the audio in.
    :param filter_params: The ffmpeg filters to apply to the audio.
    :param chunk_size: Read the output in chunks of exactly this many bytes (the last one may
        be shorter); when omitted, as ffmpeg delivers it, PCM of more than two channels in
        whole frames.
    :param extra_input_args: Extra ffmpeg arguments for the input.
    :param extra_output_args: Extra ffmpeg arguments for the output.
    :param pass_fds: Descriptors ffmpeg needs to open its input(s).
    :param verify_ssl: Whether the certificate of an https source must be verified.
    :param channel_conform: Widen or fold the channel count before the caller's filters.
        False when those filters already place the channels, as a stereo upmix does.
    :param zero_wav_data_size: Declare an unknown WAV data size as zero instead of 0xFFFFFFFF.
    :param wav_data_size: Size in bytes of the audio the header of a WAV stream declares, None
        for a stream of unknown length.
    :raises ProviderStreamLimitError: When the source had no free stream slot.
    :raises AudioSourceRefusedError: When the live source refused the consumer.
    :raises AudioError: When ffmpeg exits uncleanly or feeding it the input audio fails.
    """
    wave_header = b""
    if output_format.content_type == ContentType.WAV:
        # ffmpeg writes a WAVE_FORMAT_EXTENSIBLE header above 16 bit or 48 kHz, which not
        # every player accepts (a Sonos reports a corrupt file), so the header is written
        # here (the plain one up to two channels) and ffmpeg only delivers the samples
        # that follow it
        from .audio import create_streaming_wave_header  # noqa: PLC0415

        wave_header = create_streaming_wave_header(
            output_format, wav_data_size, zero_wav_data_size=zero_wav_data_size
        )
        output_format = copy(output_format)
        output_format.content_type = ContentType.from_bit_depth(output_format.bit_depth)
    async with FFMpeg(
        audio_input=audio_input,
        input_format=input_format,
        output_format=output_format,
        filter_params=filter_params,
        extra_input_args=extra_input_args,
        extra_output_args=extra_output_args,
        collect_log_history=True,
        pass_fds=pass_fds,
        verify_ssl=verify_ssl,
        channel_conform=channel_conform,
    ) as ffmpeg_proc:
        # read final chunks from stdout
        iterator: AsyncIterator[bytes]
        if chunk_size:
            iterator = ffmpeg_proc.iter_chunked(chunk_size)
        elif output_format.content_type.is_pcm():
            from .audio import iter_whole_pcm_frames  # noqa: PLC0415

            iterator = iter_whole_pcm_frames(ffmpeg_proc.iter_any(), output_format)
        else:
            iterator = ffmpeg_proc.iter_any()
        async for chunk in iterator:
            if wave_header:
                # sent with the first audio, so a stream without audio stays empty
                yield wave_header + chunk
                wave_header = b""
                continue
            yield chunk
        # reap the process before trusting returncode: a stream aborted mid-decode (e.g.
        # excessive decode errors) closes stdout early, which ends the loop above before
        # the OS process has actually exited, leaving returncode as None if checked directly
        with suppress(TimeoutError):
            await ffmpeg_proc.wait_with_timeout(5)
    # a failed input goes first: ffmpeg exits non-zero on a compressed input that broke off
    if feeder_exception := ffmpeg_proc.stdin_feeder_exception:
        _raise_feeder_error(feeder_exception)
    if ffmpeg_proc.returncode not in (None, 0) or ffmpeg_proc.concat_error:
        # unclean exit of ffmpeg - raise error with log tail
        log_lines = -20 if ffmpeg_proc.concat_error else -5
        log_tail = "\n" + mask_ffmpeg_log("\n".join(list(ffmpeg_proc.log_history)[log_lines:]))
        raise AudioError(log_tail)


async def get_ffmpeg_overlay_stream(
    audio_input: AsyncGenerator[bytes],
    overlay_input: str | LiveOverlay,
    pcm_format: AudioFormat,
    overlay_volume: int = 100,
    chunk_size: int | None = None,
    pass_fds: tuple[int, ...] = (),
    verify_ssl: bool = True,
) -> AsyncGenerator[bytes]:
    """
    Mix an audio overlay into a PCM audio stream.

    A file or URL is looped for the full duration of the main stream, a live overlay plays
    once and is closed when the stream ends. The mixed output has the exact same PCM format
    and duration as the main input. For a stereo output, a mono overlay mixes in at the same
    level as an equivalent stereo one. In a 5.1 or 7.1 output the overlay plays on the front
    pair. If the overlay input fails mid-stream, the main audio continues unaffected.

    :param audio_input: The main audio stream (raw PCM in ``pcm_format``).
    :param overlay_input: File path or URL of the overlay audio, or a live overlay.
    :param overlay_volume: Overlay loudness relative to the main audio in
        percent (100 = equally loud, max 200).
    :param pcm_format: PCM format of both the main input and the mixed output.
    :param chunk_size: Optional exact chunk size for the yielded audio; when omitted, as
        ffmpeg delivers it, more than two channels in whole frames.
    :param pass_fds: Descriptors ffmpeg needs to open the overlay input.
    :param verify_ssl: Whether the certificate of an https overlay must be verified.
    """

    def mixing_process(mixer: ComplexFilter, overlay_fds: tuple[int, ...]) -> FFMpeg:
        return FFMpeg(
            audio_input=audio_input,
            # ffmpeg mirrors the metadata it probes from the input onto input_format,
            # so hand it a copy to keep that mutation off the caller's format.
            input_format=copy(pcm_format),
            output_format=pcm_format,
            filter_params=[mixer],
            collect_log_history=True,
            pass_fds=overlay_fds,
        )

    async with AsyncExitStack() as stack:
        if isinstance(overlay_input, LiveOverlay):
            our_end, ffmpeg_end = map(stack.enter_context, socket.socketpair())
            our_end.setblocking(False)
            fd = ffmpeg_end.fileno()
            mixer = _build_overlay_mixer(
                f"pipe:{fd}", pcm_format, overlay_volume, live_format=overlay_input.audio_format
            )
            ffmpeg_proc = await stack.enter_async_context(mixing_process(mixer, (fd,)))
            # with a copy of it open here, a write would not fail once ffmpeg is gone
            ffmpeg_end.close()
            feeder = asyncio.create_task(_feed_live_overlay(overlay_input, our_end))
            # stopped before ffmpeg is, which can not exit while it waits for overlay audio
            stack.push_async_callback(_stop_feeder, feeder)
        else:
            mixer = _build_overlay_mixer(overlay_input, pcm_format, overlay_volume, verify_ssl)
            ffmpeg_proc = await stack.enter_async_context(mixing_process(mixer, pass_fds))
        iterator: AsyncIterator[bytes]
        if chunk_size:
            iterator = ffmpeg_proc.iter_chunked(chunk_size)
        else:
            from .audio import iter_whole_pcm_frames  # noqa: PLC0415

            iterator = iter_whole_pcm_frames(ffmpeg_proc.iter_any(), pcm_format)
        async for chunk in iterator:
            yield chunk
        # reap the process before trusting returncode: a stream aborted mid-decode (e.g.
        # excessive decode errors) closes stdout early, which ends the loop above before
        # the OS process has actually exited, leaving returncode as None if checked directly
        with suppress(TimeoutError):
            await ffmpeg_proc.wait_with_timeout(5)
    if feeder_exception := ffmpeg_proc.stdin_feeder_exception:
        _raise_feeder_error(feeder_exception)
    if ffmpeg_proc.returncode not in (None, 0):
        # unclean exit of ffmpeg - raise error with log tail
        log_tail = "\n" + mask_ffmpeg_log("\n".join(list(ffmpeg_proc.log_history)[-5:]))
        raise AudioError(log_tail)


def get_ffmpeg_resample_filter(
    input_format: AudioFormat,
    output_format: AudioFormat,
) -> str | None:
    """
    Return the resampling and dithering filter required for a format conversion.

    :param input_format: Format entering FFmpeg.
    :param output_format: Requested FFmpeg output format.
    """
    if input_format.sample_rate == output_format.sample_rate and not (
        input_format.bit_depth > 16 and output_format.bit_depth == 16
    ):
        return None
    resample_filter = get_resampler_filter()
    if input_format.sample_rate != output_format.sample_rate:
        resample_filter += f":osr={output_format.sample_rate}"
    if output_format.bit_depth == 16 and input_format.bit_depth > 16:
        resample_filter += ":osf=s16:dither_method=triangular_hp"
    return resample_filter


def get_ffmpeg_stereo_source_filter(
    stereo_sources: str, input_channels: int, output_channels: int
) -> ComplexFilter | None:
    """
    Return the fragment that places a mono or stereo source in a 5.1 or 7.1 stream.

    The fragment puts out the full layout, so it takes the place of the widening onto the
    front pair: pass ``channel_conform=False`` with it. The placed audio is about as loud as
    the source on the front pair alone and keeps the bass of the source on the front pair. It
    adds no delay and keeps the number of frames, and it is float, whatever the format of
    the source. The fragment has a memory: where it starts inside audio that plays on, start
    it ``get_stereo_source_lead_in()`` frames earlier and cut what it makes of those. None
    means the source plays on the front pair as it does without the fragment: for front
    speakers only, for a source of more than two channels and for a stream that is not 5.1
    or 7.1.

    :param stereo_sources: How stereo sources play (the stereo sources setting).
    :param input_channels: Channel count of the source.
    :param output_channels: Channel count of the stream.
    """
    layout = MULTI_CHANNEL_LAYOUTS.get(output_channels)
    if layout is None or input_channels > 2:
        return None
    return _stereo_source_fragment(
        stereo_sources, input_channels, _SPEAKER_LAYOUTS[ChannelLayout(layout)]
    )


def get_layout_stream_channels(layout: ChannelLayout) -> int | None:
    """
    Return the channel count of the stream a multi-channel player with a layout plays in.

    Six (5.1) or eight (7.1) for a layout with a centre, surround or rear speakers, None for
    a layout that plays in a stereo stream.

    :param layout: The layout its speakers make together.
    """
    speaker_layout = _SPEAKER_LAYOUTS.get(layout)
    return speaker_layout.channels if speaker_layout else None


def get_fold_scale(
    input_channels: int, output_channels: int, layout: ChannelLayout | None = None
) -> float:
    """
    Return the factor every channel is turned down by where FFmpeg folds audio.

    That is the level a front channel keeps in the clip-safe fold to stereo, 5.1 or a smaller
    layout, and 1 where nothing is folded.

    :param input_channels: Channel count of the audio.
    :param output_channels: Channel count it is brought into: 2, 6 (5.1) or 8 (7.1).
    :param layout: The layout of a multi-channel player it is brought into (see
        `get_ffmpeg_layout_filter`), None for the one `output_channels` names.
    """
    if output_channels > 2:
        speaker_layout = _SPEAKER_LAYOUTS[
            layout or ChannelLayout(MULTI_CHANNEL_LAYOUTS[output_channels])
        ]
        # a mono or stereo source is placed, not folded
        joined = (
            speaker_layout.joined[input_channels > _SIDE_PAIR_CHANNELS] if input_channels > 2 else 0
        )
    else:
        # the centre and one channel of each pair behind the front pair; the LFE is dropped
        joined = max(input_channels - 1, 0) // 2
    # each channel that joins another one does so at -3 dB
    return 1 / (1 + math.sqrt(0.5) * joined)


def get_stereo_mix_offset(channels: int) -> float:
    """
    Return the gain in dB that the fold of audio to its stereo mix gives every channel.

    The loudness of the audio in its own layout plus this offset is taken as the loudness of
    its stereo mix. It is 0 for mono and stereo.

    :param channels: Channel count of the audio.
    """
    return round(20 * math.log10(get_fold_scale(channels, 2)), 2)


def get_ffmpeg_layout_filter(
    layout: ChannelLayout, input_channels: int, stereo_sources: str = STEREO_SOURCES_FRONT_SPEAKERS
) -> str | ComplexFilter | None:
    """
    Return the filter that brings audio into the layout of a multi-channel player.

    It puts out the stream of that layout (see `get_layout_stream_channels`), with every
    channel the layout has no speaker for silent. A mono or stereo source is placed as
    `get_ffmpeg_stereo_source_filter` places it, on the speakers of the layout: a placement
    that is a fragment (`ComplexFilter`) has the memory described there. A wider
    source keeps the channels the layout has a speaker for and has its other channels
    folded into those, at a level that can not clip: FFmpeg turns every channel down when
    it folds one, and drops the LFE into a layout without a subwoofer. None means the audio
    is in the layout as it is. The filter takes the place of the widening or the fold of the
    channel count: pass ``channel_conform=False`` with it.

    :param layout: The layout the speakers of the player make together.
    :param input_channels: Channel count of the audio: 1, 2, 6 (5.1) or 8 (7.1).
    :param stereo_sources: How a mono or stereo source plays (the stereo sources setting).
    :raises ValueError: For a layout that plays in a stereo stream.
    """
    if (speaker_layout := _SPEAKER_LAYOUTS.get(layout)) is None:
        raise ValueError(f"{layout} plays in a stereo stream")
    channels = speaker_layout.channels
    if input_channels <= 2:
        return _stereo_source_fragment(
            stereo_sources, input_channels, speaker_layout
        ) or _get_channel_conform_filter(input_channels, channels)
    if speaker_layout.fold is None:
        return _get_channel_conform_filter(input_channels, channels)
    # FFmpeg folds by the names of the channels, which gives the side pair of a 7.1 source
    # its weight. The second step puts the audio back in the names of the stream
    return (
        f"aresample=ochl={speaker_layout.fold}:rematrix_maxval=1,"
        f"aresample=ochl={MULTI_CHANNEL_LAYOUTS[channels]}:rematrix_maxval=1"
    )


def get_stereo_source_lead_in(frames_ahead: int) -> int:
    """
    Return how many frames ahead of a read the placement of a stereo source starts.

    A placement that starts that much earlier places the read as one that never stopped,
    once what it made of those frames is cut.

    :param frames_ahead: How many frames lie ahead of the read: in its source, or that the
        placement of the read it follows was given.
    """
    # from a frame where a window of the surround filter starts, counted from the first
    # frame: the filter only repeats its output on the same windows
    return min(frames_ahead, frames_ahead % _UPMIX_DELAY_SAMPLES + _PLACEMENT_LEAD_IN_FRAMES)


def get_lead_in_gain_filters(frames: int, gain: float) -> list[str]:
    """
    Return the filters that give the first frames of a stream a gain of their own.

    :param frames: How many frames get the gain.
    :param gain: The gain in dB.
    """
    # a fade of one frame steps between two gains on an exact frame. It takes gains up to
    # 1, so a raise is given after it
    boost = max(gain, 0.0)
    before, after = 10 ** ((gain - boost) / 20), 10 ** (-boost / 20)
    filters = [
        # the fade would round integer samples
        "aformat=sample_fmts=flt",
        f"afade=type=in:start_sample={frames - 1}:nb_samples=1"
        f":silence={before:.9f}:unity={after:.9f}",
    ]
    if boost:
        filters.append(f"volume={boost}dB")
    return filters


def get_ffmpeg_args(  # noqa: PLR0915
    input_format: AudioFormat,
    output_format: AudioFormat,
    filter_params: Sequence[str | ComplexFilter],
    input_path: str = "-",
    output_path: str = "-",
    extra_input_args: list[str] | None = None,
    extra_output_args: list[str] | None = None,
    loglevel: str = "error",
    verify_ssl: bool = True,
    channel_conform: bool = True,
) -> list[str]:
    """Collect all args to send to the ffmpeg process."""
    filter_params = list(filter_params)
    if extra_input_args is None:
        extra_input_args = []
    if extra_output_args is None:
        extra_output_args = []
    # the binary plus the options that apply to the command as a whole
    global_args = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        loglevel,
        "-nostats",
        "-ignore_unknown",
    ]
    # collect args for the main input, mirroring how _build_filtergraph_args opens the
    # extra inputs: the read args lead the group so the caller can still override them
    input_args = [*_input_read_args(input_path), *extra_input_args]
    input_args += tls_verify_args(input_path, verify_ssl)
    input_args += user_agent_args(input_path, extra_input_args)
    if "-f" not in extra_input_args:
        # without an input format of their own, the caller leaves the input spec to us
        if input_path.startswith("http"):
            # append reconnect options for direct stream from http
            input_args += [
                # Reconnect automatically when disconnected before EOF is hit.
                "-reconnect",
                "1",
                # Set the maximum delay in seconds after which to give up reconnecting.
                "-reconnect_delay_max",
                "10",
                # If set then even streamed/non seekable streams will be reconnected on errors.
                "-reconnect_streamed",
                "1",
                # Reconnect automatically in case of TCP/TLS errors during connect.
                "-reconnect_on_network_error",
                "0",
                # A comma separated list of HTTP status codes to reconnect on.
                # The list can include specific status codes (e.g. 503) or the strings 4xx / 5xx.
                "-reconnect_on_http_error",
                "5xx,429",
            ]
            if "-post_data" in extra_input_args:
                # ffmpeg does not include Range headers on POST reconnects, so byte-range
                # seeking via reconnect is not available. Mark the stream non-seekable so
                # demuxers do not attempt end-of-file probes (e.g. OGG duration detection)
                # that would trigger Range-less restarts from byte 0. MA-initiated seeks
                # still work via -ss decode-and-discard.
                input_args += ["-seekable", "0"]
            if seeks_by_byte_offset(input_path, input_format, extra_input_args):
                # without a Xing TOC ffmpeg parses every frame up to the target; fastseek
                # jumps there by byte offset via a Range request instead
                add_input_fflag(input_args, "+fastseek")
        if input_format.content_type.is_pcm():
            input_args += [
                *get_ffmpeg_channel_args(input_format),
                "-ar",
                str(input_format.sample_rate),
                "-acodec",
                input_format.content_type.name.lower(),
                "-f",
                input_format.content_type.value,
            ]
        elif input_format.codec_type != ContentType.UNKNOWN:
            # ffmpeg honours the last -acodec it is given, so this must not follow the
            # raw PCM decoder declared above
            input_args += ["-acodec", input_format.codec_type.name.lower()]

        # add input path at the end
        input_args += ["-i", input_path]

    # collect output args
    output_args = get_ffmpeg_channel_args(output_format)
    if output_path.upper() == "NULL":
        # devnull stream: nothing is encoded here, so there is no channel count to declare
        output_path = "-"
        output_args = ["-f", "null"]
    elif output_format.content_type.is_pcm():
        # use explicit format identifier for pcm formats
        output_args += [
            "-ar",
            str(output_format.sample_rate),
            "-acodec",
            output_format.content_type.name.lower(),
            "-f",
            output_format.content_type.value,
        ]
    elif output_format.content_type == ContentType.NUT:
        # passthrough-mode (for creating the cache) using NUT container.
        # -acodec copy leaves the source untouched, so there is no channel count to declare
        output_args = [
            "-vn",
            "-dn",
            "-sn",
            "-acodec",
            "copy",
            "-f",
            "nut",
        ]
    elif (
        output_format.content_type == ContentType.MP4
        and output_format.codec_type == ContentType.UNKNOWN
    ):
        # the first audio stream of the source untouched in fragmented MP4, which the segments of
        # an HLS stream are cut from. The caller gives the length of a fragment. Its tags stay
        # out, so every copy of a source starts with the same boxes. The timestamps are kept as
        # for the Dolby Digital encode below
        output_args = [
            "-map",
            "0:a:0",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-c:a",
            "copy",
            "-f",
            "mp4",
            "-movflags",
            "+frag_keyframe+delay_moov+default_base_moof",
            "-avoid_negative_ts",
            "make_zero",
        ]
    elif output_format.content_type == ContentType.AAC:
        bit_rate = output_format.bit_rate or DEFAULT_AAC_BIT_RATE
        output_args += ["-f", "adts", "-c:a", "aac", "-b:a", f"{bit_rate}k"]
    elif output_format.content_type == ContentType.MP3:
        bit_rate = output_format.bit_rate or DEFAULT_MP3_BIT_RATE
        output_args += ["-f", "mp3", "-b:a", f"{bit_rate}k"]
    elif output_format.content_type == ContentType.WAV:
        pcm_format = ContentType.from_bit_depth(output_format.bit_depth)
        output_args += [
            "-ar",
            str(output_format.sample_rate),
            "-acodec",
            pcm_format.name.lower(),
            "-f",
            "wav",
        ]
    elif output_format.content_type == ContentType.FLAC:
        # level 0 for the fastest encoding, but it sizes the block by time. That gives
        # 1152 samples at 44.1kHz where libFLAC uses 4096 from -5 up, so 3.5x the frame
        # headers and CRCs for the same audio: 22% more to encode, 43% more to decode.
        sample_fmt = "s32" if output_format.bit_depth > 16 else "s16"
        output_args += [
            "-sample_fmt",
            sample_fmt,
            "-ar",
            str(output_format.sample_rate),
            "-f",
            "flac",
            "-compression_level",
            "0",
            "-frame_size",
            "4096",
        ]
    elif (
        output_format.content_type == ContentType.MP4
        and output_format.codec_type == ContentType.FLAC
    ):
        # FLAC in fragmented MP4, which the segments of an HLS stream are cut from. The caller
        # gives the frame size and the length of a fragment
        output_args += [
            "-c:a",
            "flac",
            "-sample_fmt",
            "s32" if output_format.bit_depth > 16 else "s16",
            "-ar",
            str(output_format.sample_rate),
            "-compression_level",
            "0",
            "-f",
            "mp4",
            "-movflags",
            "+frag_keyframe+empty_moov+default_base_moof",
        ]
    elif output_format.content_type == ContentType.MP4 and (
        dolby_digital := DOLBY_DIGITAL_CODECS.get(output_format.codec_type)
    ):
        # Dolby Digital in fragmented MP4, which the segments of an HLS stream are cut from. The
        # caller gives the length of a fragment. The moov box describes the first frame, so it
        # is written after it (delay_moov). The encoder starts 256 samples ahead of its audio:
        # make_zero keeps that in the timeline and out of an edit list, as ffmpeg's own HLS
        # muxer does, which is the form a Sonos soundbar is known to play
        output_args += [
            "-c:a",
            dolby_digital.encoder,
            "-b:a",
            f"{dolby_digital.bit_rate}k",
            "-dialnorm",
            str(_DOLBY_DIGITAL_DIALOGUE_LEVEL),
            "-ar",
            str(output_format.sample_rate),
            "-f",
            "mp4",
            "-movflags",
            "+frag_keyframe+delay_moov+default_base_moof",
            "-avoid_negative_ts",
            "make_zero",
        ]
    else:
        raise RuntimeError("Invalid/unsupported output format specified")

    output_args += extra_output_args  # append the extra output args
    # append (final) output path at the end of the args
    output_args.append(output_path)

    # runs ahead of the caller's own filters, so channel-aware ones such as the
    # per-channel preamp see the conformed layout instead of the source layout
    if channel_conform and (
        channel_filter := _get_channel_conform_filter(input_format.channels, output_format.channels)
    ):
        filter_params = [channel_filter, *filter_params]

    if resample_filter := get_ffmpeg_resample_filter(input_format, output_format):
        filter_params.append(resample_filter)

    # a complex fragment brings its own inputs, which must follow the main input
    filter_input_args, filter_args = (
        _build_filtergraph_args(filter_params) if filter_params else ([], [])
    )

    return global_args + input_args + filter_input_args + filter_args + output_args


def get_ffmpeg_channel_args(audio_format: AudioFormat) -> list[str]:
    """
    Return the FFmpeg channel count/layout arguments for the given audio format.

    The layout is only named for channel counts that map to exactly one layout.

    :param audio_format: Format to describe.
    """
    args = ["-ac", str(audio_format.channels)]
    if layout := _get_channel_layout_name(audio_format.channels):
        args += ["-channel_layout", layout]
    return args


def seeks_by_byte_offset(
    input_path: str, input_format: AudioFormat, extra_input_args: Sequence[str]
) -> bool:
    """
    Return whether ffmpeg jumps to a seek position by byte offset.

    :param input_path: The path ffmpeg reads from, or "-" for stdin.
    :param input_format: The format of the input.
    :param extra_input_args: The input args of the launch, including the seek.
    """
    if "-ss" not in extra_input_args:
        return False
    if any("+fastseek" in arg for arg in extra_input_args):
        return True
    return (
        "-f" not in extra_input_args
        and input_path.startswith("http")
        and bool(
            {input_format.content_type, input_format.codec_type}
            & {ContentType.MP3, ContentType.MPEG}
        )
    )


def add_input_fflag(input_args: list[str], flag: str) -> None:
    """
    Add a format flag to the input args, merging it into an existing -fflags option.

    :param input_args: The ffmpeg input args to extend in place.
    :param flag: The flag to add, including its sign (e.g. "+fastseek").
    """
    if "-fflags" in input_args:
        # ffmpeg only honours the last -fflags given to an input
        idx = len(input_args) - input_args[::-1].index("-fflags")
        if flag not in input_args[idx]:
            input_args[idx] += flag
    else:
        input_args += ["-fflags", flag]


async def check_ffmpeg_version() -> None:
    """Check that ffmpeg is present and usable, and cache the capabilities it reports."""
    # check for FFmpeg presence
    try:
        returncode, output = await check_output("ffmpeg", "-version")
    except FileNotFoundError:
        raise AudioError(
            "FFmpeg binary is missing from system. "
            "Please install ffmpeg on your OS to enable playback."
        )
    if returncode != 0:
        err_msg = "Error determining FFmpeg version on your system."
        if returncode < 0:
            # error below 0 is often illegal instruction
            err_msg += " - Your CPU may be too old to run this version of FFmpeg."
        err_msg += f" - Additional info: {returncode} {output.decode().strip()}"
        raise AudioError(err_msg)
    # parse version number from output
    try:
        version = output.decode().split("ffmpeg version ")[1].split(" ")[0].split("-")[0]
    except IndexError:
        raise AudioError(
            "Error determining FFmpeg version on your system."
            f"Additional info: {returncode} {output.decode().strip()}"
        )
    libsoxr_support = "enable-libsoxr" in output.decode()
    # use globals as in-memory cache
    await set_global_cache_values(
        {
            CACHE_ATTR_LIBSOXR_PRESENT: libsoxr_support,
            CACHE_ATTR_FFMPEG_VERSION: version,
        }
    )

    major_version = int("".join(char for char in version.split(".")[0] if not char.isalpha()))
    if major_version < MINIMAL_FFMPEG_VERSION:
        raise AudioError(
            f"FFmpeg version {version} is not supported. "
            f"Minimal version required is {MINIMAL_FFMPEG_VERSION}."
        )

    LOGGER.info(
        "Detected ffmpeg version %s %s",
        version,
        "with libsoxr support" if libsoxr_support else "",
    )


def _get_channel_layout_name(channels: int) -> str | None:
    """
    Return FFmpeg's layout name for a channel count, or None when it has no unambiguous one.

    :param channels: Number of channels to name.
    """
    if channels == 1:
        return "mono"
    if channels == 2:
        return "stereo"
    # a wider count maps to several possible layouts (5.1 vs 5.1(side), 7.1 vs 7.1(wide), ...)
    # and a named layout wins over -ac, so naming the wrong one would make FFmpeg misread the
    # stream as that layout. Left unnamed, it derives the default for the count itself.
    return None


def _stereo_source_fragment(
    stereo_sources: str, input_channels: int, speaker_layout: _SpeakerLayout
) -> ComplexFilter | None:
    """
    Return the fragment that places a mono or stereo source on the speakers of a layout.

    None for a placement that leaves the source on the front pair.

    :param stereo_sources: How stereo sources play (the stereo sources setting).
    :param input_channels: Channel count of the source: 1 or 2.
    :param speaker_layout: The layout and how audio is brought into it.
    """
    layout = MULTI_CHANNEL_LAYOUTS[speaker_layout.channels]
    speakers = speaker_layout.side_speakers
    if stereo_sources == STEREO_SOURCES_ALL_SPEAKERS and len(speakers) > 1:
        # the speakers of a side add up to the power of the one front speaker
        gain = len(speakers) ** -0.5
        placement = f"pan={layout}|" + "|".join(
            f"{speaker}{side}={gain}*F{side}" for speaker in speakers for side in "LR"
        )
    elif stereo_sources == STEREO_SOURCES_UPMIX:
        upmix = [
            f"apad=pad_len={_UPMIX_DELAY_SAMPLES}",
            f"surround=chl_out={speaker_layout.upmix}:lfe=0",
            f"atrim=start_sample={_UPMIX_DELAY_SAMPLES}",
        ]
        if speaker_layout.upmix != layout:
            upmix.append(f"aresample=ochl={layout}:rematrix_maxval=1")
        placement = ",".join((*upmix, f"volume={speaker_layout.upmix_make_up}dB"))
    else:
        return None
    # two 12 dB/oct Butterworth sections each way make a Linkwitz-Riley split, whose two
    # parts add up to the level of the source
    low_pass = ",".join([f"lowpass=f={_PLACEMENT_SPLIT_HZ}:p=2"] * 2)
    high_pass = ",".join([f"highpass=f={_PLACEMENT_SPLIT_HZ}:p=2"] * 2)
    stereo = "pan=stereo|c0=c0|c1=c0," if input_channels == 1 else ""
    # in float from the start: the parts are added up again, which integer samples would
    # round and clip. amix takes its length from the part on the front pair
    return ComplexFilter(
        body=";".join(
            (
                f"[{{in}}]aformat=sample_fmts=fltp,{stereo}asplit=2[{{out}}low][{{out}}high]",
                f"[{{out}}low]{low_pass},pan={layout}|FL=FL|FR=FR[{{out}}front]",
                f"[{{out}}high]{high_pass},{placement}[{{out}}placed]",
                "[{out}front][{out}placed]amix=inputs=2:normalize=0:duration=first[{out}]",
            )
        )
    )


def _get_channel_conform_filter(input_channels: int, output_channels: int) -> str | None:
    """
    Return the filter that maps the source onto the output channel count, if one is needed.

    :param input_channels: Channel count entering FFmpeg.
    :param output_channels: Channel count the output is encoded at.
    :return: The filter to run before any caller supplied ones, or None when the
        source already carries the requested channel count.
    """
    if input_channels > 2 and output_channels <= 2:
        # a single channel output needs this fold too, otherwise a mono/left/right pan
        # would only see the front channels and silently drop the center and surround.
        # The rematrix is left to ffmpeg, which picks the correct coefficients for
        # whatever layout the input turns out to have. A fixed pan expression, naming
        # channels that a given layout may not even have, cannot. On its own ffmpeg
        # scales that mix to stay clip-safe only for an integer output, so
        # rematrix_maxval=1 asks for it and every output format gets the same level.
        return "aresample=ochl=stereo:rematrix_maxval=1"
    layout = MULTI_CHANNEL_LAYOUTS.get(output_channels)
    # into a 5.1 or 7.1 output a narrower source keeps its own channels (stereo is the
    # front pair) and a wider one is folded, at the clip-safe level of the fold above
    to_layout = f"aresample=ochl={layout}:rematrix_maxval=1" if layout else None
    if input_channels == 1 and output_channels > 1:
        # duplicate rather than leaving the widening to ffmpeg, whose rematrix
        # spreads the source at 1/sqrt(2) per channel and so costs 3 dB
        duplicate = "pan=stereo|c0=c0|c1=c0"
        return f"{duplicate},{to_layout}" if to_layout else duplicate
    if input_channels == output_channels:
        return None
    if (
        to_layout
        and input_channels > 2
        and (input_channels > _SIDE_PAIR_CHANNELS) != (output_channels > _SIDE_PAIR_CHANNELS)
    ):
        # the surround speakers of up to six channels are the side pair of 7.1. FFmpeg
        # matches a pair by its name, and the pair of a 5.1 stream is named as the rear
        # pair of 7.1, so the conversion passes the layout that names it as the side pair
        return f"aresample=ochl={_SIDE_PAIR_LAYOUT}:rematrix_maxval=1,{to_layout}"
    return to_layout


def _get_overlay_volume_filter(overlay_volume: int, output_channels: int) -> str:
    """
    Return the filter that scales an overlay source to the requested loudness.

    :param overlay_volume: Requested overlay loudness in percent.
    :param output_channels: Channel count of the mixed output.
    """
    gain = overlay_volume / 100
    if output_channels != 2 and output_channels not in MULTI_CHANNEL_LAYOUTS:
        # only an overlay that is conformed to stereo, on its way to a 5.1 or 7.1 output
        # too, loses level when a mono source is widened
        return f"volume={gain}"
    # nb_channels is evaluated where this filter sits, ahead of any layout conversion, so it
    # still reports the source's own count: only a mono source is scaled up, leaving a stereo
    # one and its image untouched. Comma-free, as a comma would end this filter in the graph.
    return f"volume={gain}*{_MONO_WIDEN_COMPENSATION}^not(nb_channels-1)"


def _build_overlay_mixer(
    overlay_input: str,
    pcm_format: AudioFormat,
    overlay_volume: int,
    verify_ssl: bool = True,
    live_format: AudioFormat | None = None,
) -> ComplexFilter:
    """
    Build the filter that mixes an audio overlay into the main audio.

    :param overlay_input: File path or URL of the overlay audio, or the pipe of a live overlay.
    :param pcm_format: PCM format of the main input and the mixed output.
    :param overlay_volume: Overlay loudness relative to the main audio in percent.
    :param verify_ssl: Whether the certificate of an https overlay must be verified.
    :param live_format: PCM format of a live overlay, which is mixed in as it comes. Without
        it the overlay is looped and starts at its first audible sound.
    """
    input_args = []
    if overlay_input.startswith("http"):
        input_args += [
            "-reconnect",
            "1",
            "-reconnect_delay_max",
            "10",
            "-reconnect_streamed",
            "1",
        ]
    input_args += tls_verify_args(overlay_input, verify_ssl)
    input_args += user_agent_args(overlay_input)
    if live_format:
        input_args += [
            # _input_read_args takes pipe:N for a URL, which may not open descriptors
            "-protocol_whitelist",
            "pipe",
            # raw PCM has nothing to probe
            "-probesize",
            "32",
            "-analyzeduration",
            "0",
            *get_ffmpeg_channel_args(live_format),
            "-ar",
            str(live_format.sample_rate),
            "-acodec",
            live_format.content_type.name.lower(),
            "-f",
            live_format.content_type.value,
        ]
    else:
        input_args += ["-stream_loop", "-1"]
    # silence at the start of a live overlay is part of its timing
    skip_intro = "" if live_format else "silenceremove=start_periods=1:start_threshold=-40dB,"
    # conform the overlay to the main stream's layout so amix sees two matching inputs;
    # an unnameable count is left to FFmpeg's own negotiation
    layout = _get_channel_layout_name(pcm_format.channels)
    conform_filter = f",aformat=channel_layouts={layout}" if layout else ""
    if wide_layout := MULTI_CHANNEL_LAYOUTS.get(pcm_format.channels):
        # by way of stereo, so the overlay plays on the front pair, a mono one too
        conform_filter = f",aformat=channel_layouts=stereo,aformat=channel_layouts={wide_layout}"
    return ComplexFilter(
        # the main audio is amix's first input, so duration=first follows its length;
        # normalize=0 keeps the original levels (no averaging)
        body="amix=inputs=2:duration=first:normalize=0",
        inputs=[
            ComplexFilterInput(
                path=overlay_input,
                # silenceremove strips a near-silent intro from the overlay source (e.g. a
                # soft fade-in) so it becomes audible right away; it is a no-op for sources
                # that already start at full level. It runs before volume so detection is
                # based on the source's own levels rather than the scaled output. volume
                # in turn has to stay ahead of the resample and conform steps, which
                # replace the source's own channel count with the output's.
                filters=(
                    f"{skip_intro}"
                    f"{_get_overlay_volume_filter(overlay_volume, pcm_format.channels)},"
                    f"aresample={pcm_format.sample_rate}"
                    f"{conform_filter}"
                ),
                input_args=input_args,
            )
        ],
    )


async def _feed_live_overlay(overlay: LiveOverlay, sock: socket.socket) -> None:
    """
    Write a live overlay to ffmpeg for as long as it lasts, and close it.

    An overlay that fails or takes too long ends with a warning, not with an error.

    :param overlay: The overlay to read.
    :param sock: The socket ffmpeg reads the other end of, closed to end the overlay there.
    """
    loop = asyncio.get_running_loop()
    with sock:
        try:
            async with aclosing(overlay.audio):
                while True:
                    # not around the write as well: that waits for as long as a player is paused
                    async with asyncio.timeout(LIVE_OVERLAY_TIMEOUT):
                        chunk = await anext(overlay.audio, None)
                    if chunk is None:
                        return
                    try:
                        await loop.sock_sendall(sock, chunk)
                    except OSError:
                        # ffmpeg is done with the overlay
                        return
        except Exception as err:  # noqa: BLE001 - provider code, the music goes on without it
            LOGGER.warning(
                "Audio overlay %s stopped giving audio (%s) - continuing without overlay",
                overlay.name,
                str(err) or err.__class__.__name__,
            )


async def _stop_feeder(feeder: asyncio.Task[None]) -> None:
    """Cancel the feeder of a live overlay and wait until it has closed the overlay."""
    feeder.cancel()
    await asyncio.wait([feeder])


def _build_filtergraph_args(
    filter_params: list[str | ComplexFilter],
) -> tuple[list[str], list[str]]:
    """
    Render a DSP filter chain to FFmpeg command-line arguments.

    :param filter_params: Ordered chain of plain filter strings and/or complex
        fragments that need extra audio inputs.
    :return: Extra input arguments to append after the main input, and the
        filter arguments themselves.
    """
    if not any(isinstance(item, ComplexFilter) for item in filter_params):
        simple = [item for item in filter_params if isinstance(item, str) and item]
        return [], (["-af", ",".join(simple)] if simple else [])

    input_args: list[str] = []
    parts: list[str] = []
    pending: list[str] = []
    current = "0:a"
    counter = 0
    # the main input is 0, so extra inputs are numbered from 1 in the order added
    next_input = 1

    def next_label() -> str:
        nonlocal counter
        counter += 1
        return f"dsp{counter}"

    def flush_pending() -> None:
        nonlocal current
        if not pending:
            return
        label = next_label()
        parts.append(f"[{current}]{','.join(pending)}[{label}]")
        current = label
        pending.clear()

    for item in filter_params:
        if isinstance(item, str):
            if item:
                pending.append(item)
            continue
        # a complex fragment closes the current simple run, adds its own inputs to
        # the command, then consumes the main pad plus those inputs
        flush_pending()
        source_labels: list[str] = []
        for extra_input in item.inputs:
            input_args += [
                *_input_read_args(extra_input.path),
                *extra_input.input_args,
                "-i",
                extra_input.path,
            ]
            source = f"{next_input}:a"
            next_input += 1
            if extra_input.filters:
                label = next_label()
                parts.append(f"[{source}]{extra_input.filters}[{label}]")
                source = label
            source_labels.append(source)
        label = next_label()
        if "{in}" in item.body and "{out}" in item.body:
            rendered = item.body.replace("{in}", current).replace("{out}", label)
            for index, source in enumerate(source_labels):
                rendered = rendered.replace(f"{{in{index}}}", source)
            parts.append(rendered)
        else:
            inputs = f"[{current}]" + "".join(f"[{sl}]" for sl in source_labels)
            parts.append(f"{inputs}{item.body}[{label}]")
        current = label
    flush_pending()

    return input_args, ["-filter_complex", ";".join(parts), "-map", f"[{current}]"]


def _raise_feeder_error(feeder_exception: Exception) -> NoReturn:
    """
    Raise the error that made feeding audio to FFmpeg fail.

    :param feeder_exception: The exception raised by the FFmpeg stdin feeder.
    :raises ProviderStreamLimitError: When the source had no free stream slot.
    :raises AudioSourceRefusedError: When the live source refused the consumer.
    :raises AudioError: For any other feeder failure, caused by the feeder exception.
    """
    # keep the type of a busy or refusing source's error so callers can tell it apart
    if _is_expected_source_error(feeder_exception):
        raise feeder_exception
    raise AudioError("Error while feeding audio to FFmpeg") from feeder_exception


def _is_expected_source_error(err: BaseException) -> bool:
    """Return whether the error means a source had no free stream slot or refused the consumer."""
    # deferred imports: the provider models pull the controller graph in at
    # import time, which this low-level helper must stay clear of
    from music_assistant.models.media_capabilities import AudioSourceRefusedError  # noqa: PLC0415
    from music_assistant.models.music_provider import ProviderStreamLimitError  # noqa: PLC0415

    return isinstance(err, ProviderStreamLimitError | AudioSourceRefusedError)


def _parse_ffprobe_stream_info(output: bytes) -> FFMpegStreamInfo | None:
    """
    Extract audio format details from ffprobe's json output for a single stream.

    :param output: The json ffprobe wrote to stdout.
    """
    try:
        probed = json_loads(output)
        stream = probed["streams"][0]
        codec = ContentType.try_parse(stream["codec_name"])
        info = FFMpegStreamInfo(
            codec=codec,
            sample_rate=int(stream.get("sample_rate") or 0) or None,
            channels=int(stream.get("channels") or 0) or None,
            bit_rate=int(stream.get("bit_rate") or 0) // 1000 or None,
            profile=stream.get("profile"),
            # not every container keeps the length of its streams
            duration=float(stream.get("duration") or probed.get("format", {}).get("duration") or 0)
            or None,
        )
        raw_bit_depth = int(stream.get("bits_per_raw_sample") or 0)
    except KeyError, IndexError, TypeError, ValueError:
        return None
    # same precedence as parse_ffmpeg_stream_info: the raw sample depth wins, the sample
    # format only counts for lossless codecs as lossy decoders report their own precision
    if raw_bit_depth:
        info.bit_depth = raw_bit_depth
    elif codec.is_lossless():
        info.bit_depth = _SAMPLE_FMT_BIT_DEPTH.get(stream.get("sample_fmt", ""))
    return info


def _mask_source(word: str) -> str:
    """Return a placeholder for a url, file path or data uri, any other word unchanged."""
    # a path with a query is the url of an http request, which ffmpeg logs at its debug level
    if word.startswith("http") or (word.startswith("/") and "?" in word):
        return "<URL>"
    if "/" in word and "." in word:
        return "<FILE>"
    if word.startswith("data:application/"):
        return "<DATA>"
    return word


def _mask_log_word(match: re.Match[str]) -> str:
    """Return a word or quoted name of an ffmpeg log line, masked if it is a source."""
    word = match.group()
    if word[0] in "'\"":
        return f"{word[0]}{_mask_source(word[1:-1])}{word[0]}"
    return _mask_source(word)


def _input_read_args(input_path: str) -> list[str]:
    """Return the read args ffmpeg opens the given input with."""
    return _URL_INPUT_READ_ARGS if _URL_SCHEME_RE.match(input_path) else _INPUT_READ_ARGS


def _sets_user_agent(input_args: Sequence[str]) -> bool:
    """Return whether the input args set a user agent, by option or inside -headers."""
    for option, value in pairwise(input_args):
        if option == "-user_agent":
            return True
        if option == "-headers" and any(
            line.partition(":")[0].strip().lower() == "user-agent" for line in value.splitlines()
        ):
            return True
    return False
