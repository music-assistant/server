"""Various helpers for audio streaming and manipulation."""

from __future__ import annotations

import asyncio
import logging
import re
import struct
import urllib.parse
from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Iterator
from contextlib import aclosing, suppress
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.enums import (
    ContentType,
    MediaType,
    PlayerFeature,
    PlayerType,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import MultiPartPath

from music_assistant.constants import (
    MASS_LOGGER_NAME,
    MASS_USER_AGENT,
    MULTI_CHANNEL_LAYOUTS,
    VERBOSE_LOG_LEVEL,
)

from .ffmpeg import (
    DEFAULT_MP3_BIT_RATE,
    DOLBY_DIGITAL_CODECS,
    get_ffmpeg_stream,
    get_fold_scale,
)
from .process import communicate

if TYPE_CHECKING:
    from collections.abc import Callable

    import numpy as np
    import numpy.typing as npt
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player_protocol import PlayerProtocol

LOGGER = logging.getLogger(f"{MASS_LOGGER_NAME}.helpers.audio")

HTTP_HEADERS = {"User-Agent": MASS_USER_AGENT}
HTTP_HEADERS_ICY = {**HTTP_HEADERS, "Icy-MetaData": "1"}

_CONTROL_CHARS_RE: Final = re.compile(r"[\x00-\x1f\x7f]")
_EBUR128_INTEGRATED_RE: Final = re.compile(
    r"Integrated loudness:.*?I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", re.DOTALL
)
_EBUR128_LRA_RE: Final = re.compile(r"Loudness range:.*?LRA:\s*(-?\d+(?:\.\d+)?)\s*LU", re.DOTALL)
_EBUR128_TRUE_PEAK_RE: Final = re.compile(
    r"True peak:.*?Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", re.DOTALL
)

# Size of the plain wave header in front of a WAV stream of one or two channels, see
# create_streaming_wave_header. More than two channels gets the extensible header, which
# carries the speaker mask of the layout.
WAVE_HEADER_SIZE: Final[int] = 44
WAVE_EXTENSIBLE_HEADER_SIZE: Final[int] = 68
_WAVE_CHANNEL_MASK: Final[dict[int, int]] = {
    6: 0x003F,  # 5.1
    8: 0x063F,  # 7.1
}
# numpy's name of the sample type of the PCM formats whose samples it reads as they are
_PCM_SAMPLE_TYPES: Final[dict[ContentType, str]] = {
    ContentType.PCM_S16LE: "<i2",
    ContentType.PCM_S32LE: "<i4",
    ContentType.PCM_F32LE: "<f4",
}
# the PCM encodings whose samples can be read, with the value of full scale
PCM_FULL_SCALE: Final[dict[ContentType, int]] = {
    ContentType.PCM_S16LE: 1 << 15,
    ContentType.PCM_S24LE: 1 << 23,
    ContentType.PCM_S32LE: 1 << 31,
    ContentType.PCM_F32LE: 1,
}
# KSDATAFORMAT_SUBTYPE_PCM
_WAVE_SUBTYPE_PCM: Final[bytes] = bytes.fromhex("0100000000001000800000aa00389b71")

# Mapping of audio format identifiers to their correct IANA MIME types
# where the format name differs from the MIME subtype.
# Strict DLNA/UPnP devices reject non-standard MIME types (e.g. audio/mp3).
_MIME_TYPE_OVERRIDES: Final[dict[str, str]] = {
    "mp3": "audio/mpeg",
    # its header holds its format; strict DLNA renderers refuse "audio/wav;rate=..."
    "wav": "audio/wav",
    # the playlist of an HLS stream
    "m3u8": "application/vnd.apple.mpegurl",
}

DSD_CONTENT_TYPES: Final[frozenset[ContentType]] = frozenset(
    {
        ContentType.DSF,
        ContentType.DSD_LSBF,
        ContentType.DSD_MSBF,
        ContentType.DSD_LSBF_PLANAR,
        ContentType.DSD_MSBF_PLANAR,
    }
)


def get_mime_type(format_str: str) -> str:
    """
    Get the proper IANA MIME type for a given audio format string.

    :param format_str: The audio format string (e.g. "mp3", "flac",
        "pcm;codec=pcm;rate=44100;bitrate=16;channels=2"), or "m3u8" for an HLS playlist.
    """
    base_format = format_str.split(";", maxsplit=1)[0]
    if override := _MIME_TYPE_OVERRIDES.get(base_format):
        return override
    return f"audio/{format_str}"


def iter_pcm_slices(
    audio: bytes,
    pcm_format: AudioFormat,
    target_duration_ms: int = 100,
) -> Iterator[bytes]:
    """
    Yield frame-aligned PCM slices of approximately ``target_duration_ms``.

    Large PCM buffers (e.g. crossfade segments or full-track reads) are split
    into fixed-size sub-chunks so that downstream consumers get predictable
    chunk sizes for buffering, write-timeout management, and ring-buffer
    bookkeeping.

    :param audio: Raw PCM bytes to slice.
    :param pcm_format: Format description (sample rate, bit depth, channels).
    :param target_duration_ms: Desired slice length in milliseconds (default 100).
    """
    if not audio:
        return
    bytes_per_sample = max(1, pcm_format.bit_depth // 8)
    frame_size = bytes_per_sample * pcm_format.channels
    if frame_size <= 0:
        yield audio
        return
    samples_per_slice = max(1, round((target_duration_ms / 1000) * pcm_format.sample_rate))
    slice_size = max(frame_size, samples_per_slice * frame_size)
    offset = 0
    audio_len = len(audio)
    while offset < audio_len:
        end = min(audio_len, offset + slice_size)
        # Align to frame boundary unless this is the tail of the buffer.
        if end < audio_len:
            aligned_end = end - (end % frame_size)
            if aligned_end <= offset:
                aligned_end = min(audio_len, offset + frame_size)
            end = aligned_end
        yield audio[offset:end]
        offset = end


def align_audio_to_frame_boundary(audio_data: bytes, pcm_format: AudioFormat) -> bytes:
    """
    Align audio data to frame boundaries by truncating incomplete frames.

    :param audio_data: Raw PCM audio data to align.
    :param pcm_format: AudioFormat of the audio data.
    """
    bytes_per_sample = pcm_format.bit_depth // 8
    frame_size = bytes_per_sample * pcm_format.channels
    valid_bytes = (len(audio_data) // frame_size) * frame_size
    if valid_bytes != len(audio_data):
        LOGGER.debug(
            "Truncating %d bytes from audio buffer to align to frame boundary",
            len(audio_data) - valid_bytes,
        )
        return audio_data[:valid_bytes]
    return audio_data


def take_aligned_pcm(pending: bytearray, pcm_format: AudioFormat) -> bytes:
    """
    Return the whole frames held in pending and leave a partial frame behind.

    :param pending: PCM bytes collected so far. Whole frames are removed.
    :param pcm_format: Format of the audio in pending.
    """
    frame_size = max(1, (pcm_format.bit_depth // 8) * pcm_format.channels)
    aligned_len = len(pending) - (len(pending) % frame_size)
    aligned = bytes(pending[:aligned_len])
    del pending[:aligned_len]
    return aligned


def iter_whole_pcm_frames(
    chunks: AsyncIterator[bytes], pcm_format: AudioFormat
) -> AsyncIterator[bytes]:
    """
    Return PCM audio of more than two channels in chunks that each hold whole frames.

    A frame cut at the end of a chunk is held back and joins the next chunk. A partial
    frame left at the end of the audio is dropped. Audio of one or two channels is
    returned as it comes.

    :param chunks: The PCM audio, cut at any byte.
    :param pcm_format: Format of that audio.
    """
    if pcm_format.channels <= 2:
        return chunks
    return _whole_pcm_frames(chunks, pcm_format)


async def strip_silence(
    audio_data: bytes,
    pcm_format: AudioFormat,
    reverse: bool = False,
) -> bytes:
    """
    Strip silence from begin or end of pcm audio using ffmpeg.

    :param audio_data: Raw PCM audio data.
    :param pcm_format: AudioFormat of the audio data.
    :param reverse: If True, strip from end instead of beginning.
    """
    args = ["ffmpeg", "-hide_banner", "-loglevel", "quiet"]
    args += [
        "-acodec",
        pcm_format.content_type.name.lower(),
        "-f",
        pcm_format.content_type.value,
        "-ac",
        str(pcm_format.channels),
        "-ar",
        str(pcm_format.sample_rate),
        "-i",
        "-",
    ]
    if reverse:
        args += [
            "-af",
            "areverse,atrim=start=0.2,silenceremove=start_periods=1"
            ":start_silence=0.1:start_threshold=0.02,areverse",
        ]
    else:
        args += [
            "-af",
            "atrim=start=0.2,silenceremove=start_periods=1:start_silence=0.1:start_threshold=0.02",
        ]
    args += ["-f", pcm_format.content_type.value, "-"]
    _returncode, stripped_data, _stderr = await communicate(args, audio_data)

    bytes_stripped = len(audio_data) - len(stripped_data)
    if LOGGER.isEnabledFor(VERBOSE_LOG_LEVEL):
        seconds_stripped = round(bytes_stripped / pcm_format.pcm_sample_size, 2)
        location = "end" if reverse else "begin"
        LOGGER.log(
            VERBOSE_LOG_LEVEL,
            "stripped %s seconds of silence from %s of pcm audio. bytes stripped: %s",
            seconds_stripped,
            location,
            bytes_stripped,
        )
    return stripped_data


def wave_header_size(audio_format: AudioFormat) -> int:
    """
    Return the byte length of the WAV header for a format.

    :param audio_format: The PCM format the audio behind the header is in.
    """
    if audio_format.channels > 2:
        return WAVE_EXTENSIBLE_HEADER_SIZE
    return WAVE_HEADER_SIZE


def create_streaming_wave_header(
    audio_format: AudioFormat, data_size: int | None = None, *, zero_wav_data_size: bool = False
) -> bytes:
    """
    Generate the wave header of a stream.

    One or two channels get the plain 44-byte header, more channels the extensible one
    with the speaker mask of the layout.

    :param audio_format: The PCM format the audio behind the header is in.
    :param data_size: Size of that audio in bytes, or None when it is not known up front.
    :param zero_wav_data_size: Declare an unknown data size as zero instead of 0xFFFFFFFF.
    """
    channels = audio_format.channels
    sample_rate = audio_format.sample_rate
    bits_per_sample = audio_format.bit_depth
    byte_rate = sample_rate * channels * (bits_per_sample // 8)
    block_align = channels * (bits_per_sample // 8)
    header_size = wave_header_size(audio_format)
    # Default both sizes to 0xFFFFFFFF for streams of unknown length.
    # Some players require a zero data size to avoid stopping at 2 GiB.
    riff_size = data_chunk_size = 0xFFFFFFFF
    if data_size is None and zero_wav_data_size:
        data_chunk_size = 0
    if data_size is not None:
        # a size these fields can not hold leaves them as they are
        riff_size = min(header_size - 8 + data_size, riff_size)
        data_chunk_size = min(data_size, data_chunk_size)
    if channels > 2:
        mask = _WAVE_CHANNEL_MASK[channels]
        fmt = (
            struct.pack(
                "<LHHLLHHHHL",
                40,
                0xFFFE,
                channels,
                sample_rate,
                byte_rate,
                block_align,
                bits_per_sample,
                22,
                bits_per_sample,
                mask,
            )
            + _WAVE_SUBTYPE_PCM
        )
    else:
        fmt = struct.pack(
            "<LHHLLHH", 16, 1, channels, sample_rate, byte_rate, block_align, bits_per_sample
        )
    return (
        b"RIFF"
        + struct.pack("<L", riff_size)
        + b"WAVE"
        + b"fmt "
        + fmt
        + b"data"
        + struct.pack("<L", data_chunk_size)
    )


def fold_pcm_to_stereo(pcm: bytes, pcm_format: AudioFormat) -> bytes:
    """
    Return 5.1 or 7.1 PCM audio as its stereo mix, in the sample format it came in.

    The mix is the one ffmpeg makes when it folds these layouts to stereo for playback.
    This is blocking work for a thread.

    :param pcm: Interleaved PCM in whole frames.
    :param pcm_format: Format of that audio: s16le, s24le, s32le or f32le in six or eight
        channels.
    :raises ValueError: For audio in another format.
    """
    # numpy is imported here to keep it off the server startup path
    import numpy as np  # noqa: PLC0415

    channels = pcm_format.channels
    content_type = pcm_format.content_type
    if channels not in MULTI_CHANNEL_LAYOUTS:
        raise ValueError(f"No stereo mix for {channels} channels")
    frames = _read_pcm_samples(pcm, content_type).reshape(-1, channels).astype(np.float64)
    # both layouts start with FL FR FC LFE, followed by the left and right of the back pair
    # and, in 7.1, of the side pair. The front channel plays at unity, the centre, back and
    # side at -3 dB and the LFE not at all, scaled as a whole so that it never clips
    # (rematrix_maxval=1, see _get_channel_conform_filter)
    minus_3db = 0.5**0.5
    centre = frames[:, 2]
    mix = np.empty((len(frames), 2))
    mix[:, 0] = frames[:, 0] + minus_3db * (centre + frames[:, 4::2].sum(axis=1))
    mix[:, 1] = frames[:, 1] + minus_3db * (centre + frames[:, 5::2].sum(axis=1))
    mix *= get_fold_scale(channels, 2)
    if content_type == ContentType.PCM_F32LE:
        return mix.astype("<f4").tobytes()
    mixed = np.rint(mix).astype(np.int32)
    if content_type != ContentType.PCM_S24LE:
        return mixed.astype(_PCM_SAMPLE_TYPES[content_type]).tobytes()
    packed = np.empty((mixed.size, 3), dtype=np.uint8)
    flat = mixed.reshape(-1)
    packed[:, 0] = flat & 0xFF
    packed[:, 1] = (flat >> 8) & 0xFF
    packed[:, 2] = (flat >> 16) & 0xFF
    return packed.tobytes()


def pcm_to_float(pcm: bytes, content_type: ContentType) -> npt.NDArray[np.float32]:
    """
    Return the samples of PCM audio as a writable f32le array, with full scale at 1.

    :param pcm: Interleaved PCM in whole samples.
    :param content_type: Encoding of that audio, one of PCM_FULL_SCALE.
    :raises ValueError: For audio in another encoding.
    """
    samples: npt.NDArray[np.float32] = _read_pcm_samples(pcm, content_type).astype("<f4")
    if (full_scale := PCM_FULL_SCALE[content_type]) != 1:
        samples /= full_scale
    return samples


def parse_extinf_metadata(extinf_line: str) -> dict[str, str]:
    """
    Parse metadata from HLS EXTINF line.

    Extracts structured metadata like title="...", artist="..." from EXTINF lines.
    Common in iHeartRadio and other commercial radio HLS streams.

    :param extinf_line: The EXTINF line containing metadata
    """
    metadata = {}

    # Pattern to match key="value" pairs in the EXTINF line
    # Handles nested quotes by matching everything until the closing quote
    pattern = r'(\w+)="([^"]*)"'

    matches = re.findall(pattern, extinf_line)
    for key, value in matches:
        metadata[key.lower()] = value

    # Fallback: RFC 8216 plain title format `#EXTINF:<duration>,<title>`
    if not metadata and "," in extinf_line:
        title = extinf_line.split(",", 1)[1].strip()
        if title:
            metadata["title"] = title

    return metadata


def get_parts_from_position(
    parts: list[MultiPartPath],
    seek_position: int,
) -> tuple[list[MultiPartPath], int]:
    """
    Get the remaining parts list from a timestamp.

    :param parts: The list of parts.
    :param seek_position: The seeking position in seconds of the tracklist.
    :return: The list of parts starting with the one at the requested seek position, and
        the position in seconds to seek to in the first part.
    :raises InvalidDataError: When a part is not a MultiPartPath.
    """
    skipped_duration = 0.0
    for i, part in enumerate(parts):
        if not isinstance(part, MultiPartPath):
            raise InvalidDataError("Multi-file streamdetails requires a list of MultiPartPath")
        if part.duration is None:
            return parts, seek_position
        if skipped_duration + part.duration < seek_position:
            skipped_duration += part.duration
            continue

        position = seek_position - skipped_duration

        # Seeking in some parts is inaccurate, making the seek to a chapter land on the end of
        # the previous track. If we're within 2 second of the end, skip the current track
        if position + 2 >= part.duration:
            LOGGER.debug(
                "Skipping to the next part due to seek position being at the end: %s",
                position,
            )
            if i + 1 < len(parts):
                return parts[i + 1 :], 0
            return parts[i:], int(position)  # last part, cannot skip

        return parts[i:], int(position)

    raise IndexError(f"Could not find any candidate part for position {seek_position}")


def build_concat_filelist(paths: list[str], verify_ssl: bool = True, inpoint: int = 0) -> str:
    """
    Build the file list content for ffmpeg's concat demuxer.

    :param paths: The file paths to include, in playback order.
    :param verify_ssl: Whether the certificate of an https part must be verified.
    :param inpoint: The position in seconds in the first part where the stream starts.
    :raises InvalidDataError: If a path contains a control character.
    """
    lines = []
    for index, path in enumerate(paths):
        # A line break would end the file directive early, and no valid part path holds
        # control characters, so refuse them instead of escaping.
        if _CONTROL_CHARS_RE.search(path):
            raise InvalidDataError(f"Invalid character in multi-part path: {path!r}")
        # The concat demuxer uses single quotes as delimiters, so a literal quote in the
        # path must be written as '\'' to prevent the path being truncated at the quote.
        escaped_path = path.replace("'", "'\\''")
        lines.append(f"file '{escaped_path}'\n")
        if index == 0 and inpoint:
            lines.append(f"inpoint {inpoint}\n")
        # the stream never uses embedded chapters; the MP4 demuxer otherwise seeks to every
        # chapter title (a range request each for a remote part), other demuxers ignore it
        lines.append("option ignore_chapters 1\n")
        if not verify_ssl and path.startswith("http"):
            # unlike the cli flag, the demuxer ignores this for a part that never uses TLS
            # and honours it when a part redirects from http to https
            lines.append("option tls_verify 0\n")
    return "".join(lines)


async def realtime_pcm_pacer(
    inner: AsyncGenerator[bytes],
    pcm_format: AudioFormat,
    initial_burst_s: float,
    pace: float = 1.0,
    start_time: float | None = None,
    catchup: float | None = None,
) -> AsyncGenerator[bytes]:
    """
    Pace a PCM byte stream at the format's native rate.

    Useful for live AudioSource streams whose producer is not realtime-paced
    (e.g. librespot's pipe backend) — without rate-limiting the consumer would
    buffer many seconds of audio ahead of playback, making skip/next laggy.

    :param inner: Source generator yielding raw PCM bytes, closed when the pacer ends.
    :param pcm_format: PCM format the inner generator emits.
    :param initial_burst_s: Bounded head start (in seconds of audio) passed
        through unpaced, so downstream jitter does not immediately underrun.
        Mirrors ffmpeg's ``-readrate_initial_burst``; producers that cannot
        deliver faster than realtime simply never use the allowance.
    :param pace: Playback speed the stream is passed on at after the head start.
    :param start_time: Event loop time the pacing starts at, now when None. Before it,
        only the head start passes.
    :param catchup: Playback speed at which a stream that fell behind its schedule makes up
        the lag, unlimited when None.
    """
    bytes_per_second = pcm_format.sample_rate * pcm_format.channels * (pcm_format.bit_depth // 8)
    async with aclosing(inner):
        if bytes_per_second <= 0 or not pcm_format.content_type.is_pcm():
            # non-PCM or malformed format: pass through unchanged
            async for chunk in inner:
                yield chunk
            return
        loop = asyncio.get_running_loop()
        if start_time is None:
            start_time = loop.time()
        total_bytes = 0
        async for chunk in inner:
            released_at = loop.time()
            yield chunk
            total_bytes += len(chunk)
            expected_elapsed = (total_bytes / bytes_per_second - initial_burst_s) / pace
            now = loop.time()
            actual_elapsed = now - start_time
            if expected_elapsed > 0 and actual_elapsed < expected_elapsed:
                await asyncio.sleep(expected_elapsed - actual_elapsed)
            elif expected_elapsed > 0 and catchup is not None:
                wait = released_at + len(chunk) / bytes_per_second / catchup - now
                if wait > 0:
                    await asyncio.sleep(wait)


async def audio_source_silence_keepalive(
    inner: AsyncGenerator[bytes],
    pcm_format: AudioFormat,
    silence_chunk_ms: int = 100,
    idle_threshold_s: float = 0.3,
    on_silence: Callable[[int, int], None] | None = None,
) -> AsyncGenerator[bytes]:
    """
    Wrap a live AudioSource PCM stream and emit silence during idle gaps.

    Plugin providers exposing an AudioSource may stop yielding bytes while the
    upstream device is paused (e.g. user paused in the Spotify app). Without
    bytes flowing the downstream consumer (ffmpeg / the player) may disconnect.
    Once the inner generator hasn't produced for ``idle_threshold_s`` seconds,
    this wrapper emits zero bytes at realtime for the whole idle period, while
    relaying real bytes immediately when they arrive.

    Only meaningful for PCM streams — injecting raw zero bytes into a compressed
    stream (MP3/AAC/etc.) would corrupt the bitstream. For non-PCM ``pcm_format``
    inputs the wrapper degrades to a transparent pass-through.

    :param inner: The underlying async generator yielding raw PCM bytes.
    :param pcm_format: PCM format the inner generator emits (used to size the
        silence chunk so it lines up to a frame boundary).
    :param silence_chunk_ms: Duration of each silence chunk in milliseconds.
    :param idle_threshold_s: Seconds without input before silence is inserted.
        The default rides out short event loop stalls without injecting
        silence into a live source.
    :param on_silence: Called before each silence chunk is emitted, with the number of
        frames of the inner stream relayed so far and the number of silent frames.
    """
    frame_size = pcm_format.channels * (pcm_format.bit_depth // 8)
    bytes_per_second = (
        pcm_format.sample_rate * frame_size if pcm_format.content_type.is_pcm() else 0
    )
    if bytes_per_second <= 0 or frame_size <= 0:
        # non-PCM or malformed format: pass through unchanged, no silence injection
        async for chunk in inner:
            yield chunk
        return

    # Round the silence chunk size DOWN to a whole-frame multiple so emitted
    # chunks line up to PCM frame boundaries for arbitrary silence_chunk_ms /
    # sample-rate combinations.
    raw_silence_bytes = bytes_per_second * silence_chunk_ms // 1000
    silence_bytes = max(frame_size, (raw_silence_bytes // frame_size) * frame_size)
    silence_chunk = b"\x00" * silence_bytes
    queue: asyncio.Queue[bytes | Exception | None] = asyncio.Queue(maxsize=8)
    chunk_s = silence_bytes / bytes_per_second
    loop = asyncio.get_running_loop()
    producer_task = asyncio.create_task(_relay_to_queue(inner, queue))
    relayed_bytes = 0
    if on_silence is not None:
        # a provider's bookkeeping must not end the stream for every player
        on_silence = _log_errors_once(on_silence, "Error handling inserted silence")
    try:
        last_audio = loop.time()
        silence_sent_s = 0.0
        while True:
            if not queue.empty():
                # wait_for with a zero timeout cancels the get before it reads a queued item
                item = queue.get_nowait()
            else:
                # After the threshold, silence catches up with idle time one chunk per wait.
                due = silence_sent_s + chunk_s if silence_sent_s else idle_threshold_s
                try:
                    item = await asyncio.wait_for(
                        queue.get(), timeout=max(0.0, last_audio + due - loop.time())
                    )
                except TimeoutError:
                    # after a loop stall the producer may have queued audio during the timeout
                    if queue.empty():
                        if on_silence is not None:
                            on_silence(relayed_bytes // frame_size, silence_bytes // frame_size)
                        yield silence_chunk
                        silence_sent_s += chunk_s
                    continue
            last_audio = loop.time()
            silence_sent_s = 0.0
            if item is None:
                break
            if isinstance(item, Exception):
                raise item
            relayed_bytes += len(item)
            yield item
    finally:
        producer_task.cancel()
        with suppress(asyncio.CancelledError):
            await producer_task


async def audio_source_head_start(
    inner: AsyncGenerator[bytes],
    pcm_format: AudioFormat,
    head_start_s: float,
) -> AsyncGenerator[bytes]:
    """
    Wrap a live AudioSource PCM stream to keep it a head start ahead of real time with silence.

    A live source has no audio ahead of itself, while some players give up on a stream that
    does not run ahead of their playback. The stream starts with ``head_start_s`` seconds of
    silence, and gets silence again whenever the audio handed over falls under half of that
    ahead of real time: during a gap in the source, or from a source clock slower than the
    player's.

    Only meaningful for PCM streams: for a non-PCM ``pcm_format``, and for a head start of 0,
    the wrapper is a transparent pass-through.

    :param inner: The underlying async generator yielding raw PCM bytes.
    :param pcm_format: PCM format the inner generator emits.
    :param head_start_s: Seconds of audio to start with and to keep ahead of real time.
    """
    frame_size = pcm_format.channels * (pcm_format.bit_depth // 8)
    bytes_per_second = (
        pcm_format.sample_rate * frame_size if pcm_format.content_type.is_pcm() else 0
    )
    if head_start_s <= 0 or bytes_per_second <= 0:
        async for chunk in inner:
            yield chunk
        return

    def _silence(seconds: float) -> bytes:
        return bytes(int(seconds * pcm_format.sample_rate) * frame_size)

    top_up_below = head_start_s / 2
    queue: asyncio.Queue[bytes | Exception | None] = asyncio.Queue(maxsize=8)
    loop = asyncio.get_running_loop()
    producer_task = asyncio.create_task(_relay_to_queue(inner, queue))
    try:
        started = loop.time()
        handed_over = 0
        # the tail of a chunk that is no whole frame waits for the next chunk, so silence
        # never lands inside a frame
        partial = b""
        silence = _silence(head_start_s)
        yield silence
        handed_over += len(silence)
        while True:
            if queue.empty():
                # a deadline, not a timeout: the wait then ends exactly where this check holds
                top_up_at = started + handed_over / bytes_per_second - top_up_below
                if loop.time() >= top_up_at:
                    lead = handed_over / bytes_per_second - (loop.time() - started)
                    silence = _silence(head_start_s - lead)
                    yield silence
                    handed_over += len(silence)
                    continue
                try:
                    async with asyncio.timeout_at(top_up_at):
                        item = await queue.get()
                except TimeoutError:
                    continue
            else:
                # audio that arrived while the consumer was busy goes out before any silence
                item = queue.get_nowait()
            if item is None:
                break
            if isinstance(item, Exception):
                raise item
            audio = partial + item
            whole = len(audio) - len(audio) % frame_size
            partial = audio[whole:]
            if whole:
                yield audio[:whole]
                handed_over += whole
    finally:
        producer_task.cancel()
        with suppress(asyncio.CancelledError):
            await producer_task


async def resample_pcm_audio(
    input_audio: bytes | AsyncGenerator[bytes],
    input_format: AudioFormat,
    output_format: AudioFormat,
    chunk_size: int | None = None,
) -> AsyncGenerator[bytes]:
    """
    Resample PCM audio from input_format to output_format using ffmpeg.

    Yields chunks of resampled audio as they become available.

    :param input_audio: Raw PCM audio data or async generator of PCM chunks.
    :param input_format: AudioFormat of the input audio.
    :param output_format: Desired AudioFormat for the output audio.
    :param chunk_size: Output chunk size in bytes. Defaults to 1 second of output PCM.
    """
    if chunk_size is None:
        chunk_size = output_format.pcm_sample_size

    async def _as_generator() -> AsyncGenerator[bytes]:
        if isinstance(input_audio, bytes):
            yield input_audio
        else:
            async for chunk in input_audio:
                yield chunk

    if input_format == output_format:
        buffer = b""
        async for chunk in _as_generator():
            buffer += chunk
            while len(buffer) >= chunk_size:
                yield buffer[:chunk_size]
                buffer = buffer[chunk_size:]
        if buffer:
            yield buffer
        return

    async for chunk in get_ffmpeg_stream(
        audio_input=_as_generator(),
        input_format=input_format,
        output_format=output_format,
        chunk_size=chunk_size,
    ):
        yield chunk


def calculate_content_length(
    fmt: AudioFormat,
    seconds: float = 1,
) -> int:
    """
    Calculate the estimated encoded size in bytes for a given format and duration.

    For CBR lossy formats (MP3/AAC), the estimate is near-exact.
    For lossless formats (FLAC), the estimate uses an empirical average
    compression ratio and may differ from actual size by up to ~15%.
    For uncompressed formats (PCM/WAV), the result is exact.

    :param fmt: The audio format to estimate size for.
    :param seconds: Duration in seconds.
    """
    # whole frames: a length with a fraction of a second would else end inside one
    pcm_size = int(fmt.sample_rate * seconds) * (fmt.bit_depth // 8) * fmt.channels
    if fmt.content_type.is_pcm():
        return pcm_size
    if fmt.content_type == ContentType.WAV:
        return wave_header_size(fmt) + pcm_size
    if fmt.content_type in (ContentType.AIFF, ContentType.DSF):
        return pcm_size
    if fmt.bit_rate and fmt.bit_rate < 10000:
        return int(((fmt.bit_rate * 1000) / 8) * seconds)
    if fmt.content_type in (ContentType.FLAC, ContentType.WAVPACK, ContentType.ALAC):
        # FLAC compression_level 0: empirical ratio ~74.7% of PCM
        # Source: https://z-issue.com/wp/flac-compression-level-comparison/
        # Real-world variance: 65-85% depending on audio content.
        return int(pcm_size * 0.747)
    if fmt.content_type == ContentType.MP3:
        return int(((DEFAULT_MP3_BIT_RATE * 1000) / 8) * seconds)
    if dolby_digital := DOLBY_DIGITAL_CODECS.get(fmt.content_type):
        return int(((dolby_digital.bit_rate * 1000) / 8) * seconds)
    if fmt.content_type == ContentType.OGG:
        return int((320000 / 8) * seconds)
    if fmt.content_type in (ContentType.AAC, ContentType.M4A):
        # CBR 256kbps as set in get_ffmpeg_args
        return int((256000 / 8) * seconds)
    return int((320000 / 8) * seconds)


PROBED_DURATION_CACHE_CATEGORY = 51
PROBED_DURATION_CACHE_PROVIDER = "audio"
PROBED_DURATION_CACHE_EXPIRATION = 365 * 86400  # 1 year


async def get_probed_duration(mass: MusicAssistant, uri: str) -> float | None:
    """
    Get the duration determined during an earlier playback of the given item, if any.

    Use for items whose provider does not report a duration, such as podcast episodes
    from a feed without itunes:duration.

    :param mass: The MusicAssistant instance (for cache access).
    :param uri: The media item URI (e.g. "overcast--1://podcast_episode/abc").
    :return: The duration in seconds, or None if the item was never played.
    """
    duration: float | None = await mass.cache.get(
        uri,
        provider=PROBED_DURATION_CACHE_PROVIDER,
        category=PROBED_DURATION_CACHE_CATEGORY,
    )
    return duration


async def store_probed_duration(mass: MusicAssistant, uri: str, duration: float) -> None:
    """
    Store the duration of an item that was determined while streaming it.

    A duration below a second is ignored.

    :param mass: The MusicAssistant instance (for cache access).
    :param uri: The media item URI (e.g. "overcast--1://podcast_episode/abc").
    :param duration: The duration in seconds.
    """
    if duration < 1:
        return
    await mass.cache.set(
        uri,
        duration,
        expiration=PROBED_DURATION_CACHE_EXPIRATION,
        provider=PROBED_DURATION_CACHE_PROVIDER,
        category=PROBED_DURATION_CACHE_CATEGORY,
        persistent=True,
    )


MEASURED_DURATION_CACHE_CATEGORY = 52
MEASURED_DURATION_CACHE_PROVIDER = "audio"
MEASURED_DURATION_CACHE_EXPIRATION = 365 * 86400  # 1 year


async def get_measured_duration(mass: MusicAssistant, uri: str) -> float | None:
    """
    Get the exact length an earlier stream measured for the audio of a provider's item, if any.

    Use for the length of the audio that plays: the one a source reports of itself can be
    rounded, a little off or missing.

    :param mass: The MusicAssistant instance (for cache access).
    :param uri: The uri of the provider's own item (e.g. "spotify--1://track/abc").
    :return: The length in seconds, or None if no length was measured for the item.
    """
    duration: float | None = await mass.cache.get(
        uri,
        provider=MEASURED_DURATION_CACHE_PROVIDER,
        category=MEASURED_DURATION_CACHE_CATEGORY,
    )
    return duration


async def store_measured_duration(mass: MusicAssistant, uri: str, duration: float) -> None:
    """
    Store the exact length of the audio of a provider's item, measured by decoding it to its end.

    A length that is stored already is not written again.

    :param mass: The MusicAssistant instance (for cache access).
    :param uri: The uri of the provider's own item (e.g. "spotify--1://track/abc").
    :param duration: The length in seconds.
    """
    if await get_measured_duration(mass, uri) == duration:
        return
    await mass.cache.set(
        uri,
        duration,
        expiration=MEASURED_DURATION_CACHE_EXPIRATION,
        provider=MEASURED_DURATION_CACHE_PROVIDER,
        category=MEASURED_DURATION_CACHE_CATEGORY,
    )


def arriving_audio_format(streamdetails: StreamDetails) -> AudioFormat:
    """
    Return the format the audio actually arrives in.

    ``audio_format`` is what the source claims, which is meant for display and
    may describe something the provider decoded on our behalf. Every decision
    about the bytes themselves - what to hand ffmpeg, what a buffer holds, what
    depth to carry - has to follow this instead, or real audio gets truncated or
    reinterpreted.

    :param streamdetails: The stream the audio belongs to.
    """
    return streamdetails.decoded_audio_format or streamdetails.audio_format


def is_dsd_audio_format(audio_format: AudioFormat) -> bool:
    """Return whether an audio format carries or identifies DSD samples."""
    return (
        audio_format.content_type in DSD_CONTENT_TYPES
        or audio_format.codec_type in DSD_CONTENT_TYPES
    )


def is_dsd_stream(streamdetails: StreamDetails) -> bool:
    """Return whether a stream contains DSD, including DFF/DST local files."""
    if streamdetails.decoded_audio_format is not None:
        return is_dsd_audio_format(streamdetails.decoded_audio_format)
    if is_dsd_audio_format(streamdetails.audio_format):
        return True
    path = streamdetails.path
    if not path or not isinstance(path, (str, list)):
        return False
    paths = [path] if isinstance(path, str) else [part.path for part in path]
    for file_path in paths:
        parsed = urllib.parse.urlparse(file_path)
        comparison_path = parsed.path if parsed.scheme in ("http", "https") else file_path
        if not comparison_path.lower().endswith(".dff"):
            return False
    return True


def two_channel_output_mode(output_channels: str) -> str:
    """
    Return how an output channels setting plays a stream of two channels.

    That is stereo, left, right or mono: a 5.1 or 7.1 choice plays such a stream as stereo.

    :param output_channels: The output channels setting of the protocol that renders the audio.
    """
    return "stereo" if output_channels in MULTI_CHANNEL_LAYOUTS.values() else output_channels


def decoded_channels(source_channels: int, stream_channels: int = 2) -> int:
    """
    Return the channel count a source is decoded to for a stream.

    One and two channels stay as they are. A wider source is decoded to stereo for a
    stereo stream and to the nearest of 5.1 and 7.1 for a wider one, never to more
    channels than the stream has.

    :param source_channels: Channel count of the source.
    :param stream_channels: Channel count of the stream the audio plays in.
    """
    if source_channels <= 2 or stream_channels <= 2:
        return min(source_channels, 2)
    return min(stream_channels, 6 if source_channels <= 6 else 8)


def decoded_pcm_format(streamdetails: StreamDetails, stream_channels: int = 2) -> AudioFormat:
    """
    Return the PCM output format to request from FFmpeg for the arriving audio.

    :param streamdetails: The stream whose decoded PCM format is required.
    :param stream_channels: Channel count of the stream the audio plays in.
    """
    arriving = arriving_audio_format(streamdetails)
    channels = decoded_channels(arriving.channels, stream_channels)
    if is_dsd_stream(streamdetails):
        # DSF's probed 8-bit depth maps to S32 output but still sizes chunks as
        # 8-bit PCM. Request F32 with matching accounting, also preserving the
        # decoder's precision for DFF/DST sources whose probe depth defaults to 16.
        return AudioFormat(
            content_type=ContentType.PCM_F32LE,
            codec_type=ContentType.PCM_F32LE,
            sample_rate=arriving.sample_rate,
            bit_depth=32,
            channels=channels,
        )
    return AudioFormat(
        content_type=ContentType.from_bit_depth(arriving.bit_depth),
        sample_rate=arriving.sample_rate,
        bit_depth=pcm_container_bit_depth(arriving.bit_depth),
        channels=channels,
    )


def pcm_container_bit_depth(bit_depth: int) -> int:
    """
    Return the PCM sample bit depth that matches ``ContentType.from_bit_depth``.

    :param bit_depth: The bit depth of the source, e.g. 8 for probed DSD.
    """
    return bit_depth if bit_depth in (16, 24) else 32


def get_bit_rate(fmt: AudioFormat) -> int:
    """Get the (estimated) bit rate for a given AudioFormat, if known."""
    if fmt.bit_rate:
        return int(fmt.bit_rate / 1000) if fmt.bit_rate >= 10000 else fmt.bit_rate
    return int((calculate_content_length(fmt, seconds=1) / 1000) * 8)


def resolve_output_player_ids(
    mass: MusicAssistant,
    protocol_ids: Iterable[str],
) -> set[str]:
    """
    Resolve output destinations a device protocol reports to their user-facing player identifiers.

    :param mass: Music Assistant instance.
    :param protocol_ids: Ids as a device protocol reports them (its group members): an id
        names a protocol first, a player only when no protocol has it.
    :return: Deduplicated user-facing player identifiers.
    """
    resolved_ids: set[str] = set()
    for protocol_id in protocol_ids:
        player = mass.players.get_player_by_protocol(protocol_id)
        resolved_ids.add(player.player_id if player else protocol_id)
    return resolved_ids


def is_grouping_preventing_dsp(player: PlayerProtocol) -> bool:
    """
    Check if grouping is preventing DSP from being applied to this leader/PlayerGroup.

    If this returns True, no DSP should be applied to the player.
    This function will not check if the Player is in a group, the caller should do that first.

    :param player: The protocol that renders the audio of the player.
    """
    # We require the caller to handle non-leader cases themselves since synced_to
    # can be unreliable in some edge cases
    multi_device_dsp_supported = PlayerFeature.MULTI_DEVICE_DSP in player.supported_features
    # a protocol that leads no group reports no members, or only itself
    members = player.group_members
    child_count = 0 if members == [player.protocol_id] else len(members)

    # a group player counts as multiple devices, whatever members it reports
    is_multiple_devices = player.type == PlayerType.GROUP or child_count > 0
    return is_multiple_devices and not multi_device_dsp_supported


def parse_ebur128_metrics(
    log_lines: Iterable[str],
) -> tuple[float | None, float | None, float | None]:
    """
    Read the summary that ffmpeg's ebur128 filter logs when its input ends.

    :param log_lines: The lines ffmpeg logged while it ran the filter.
    :returns: The integrated loudness in LUFS, the loudness range in LU and the true peak in
        dBFS, each None when the summary does not hold it. With no audio above ebur128's
        absolute gate (silence), the integrated loudness reads -70 LUFS.
    """
    log = "\n".join(log_lines)
    integrated = _match_float(_EBUR128_INTEGRATED_RE, log)
    lra = _match_float(_EBUR128_LRA_RE, log)
    true_peak = _match_float(_EBUR128_TRUE_PEAK_RE, log)
    return integrated, lra, true_peak


def get_normalization_mode(
    preference: VolumeNormalizationMode,
    volume_normalization_enabled: bool,
    streamdetails: StreamDetails,
    source_normalized: bool = False,
) -> VolumeNormalizationMode:
    """
    Get the volume normalization mode for a given queue and stream.

    For a stream that prefers its album's loudness, only the album's value is the measurement.

    :param preference: The configured normalization preference for the stream's media type
        (tracks or radio), from the streams core config.
    :param volume_normalization_enabled: Whether normalization is enabled for the queue, already
        resolved from the per-queue setting and its global (queue controller) fallback.
    :param streamdetails: The stream to evaluate.
    :param source_normalized: Whether the provider already delivers this audio at a
        loudness target of its own.
    """
    if not volume_normalization_enabled:
        # disabled for this queue
        return VolumeNormalizationMode.DISABLED
    if streamdetails.media_type == MediaType.AUDIO_SOURCE:
        # live/realtime: upstream producer owns loudness, no measurement to converge on
        return VolumeNormalizationMode.DISABLED
    if source_normalized:
        # the source owns loudness here too: correcting a level it already set would
        # mean normalizing twice, against a measurement of its own output. SOURCE says
        # that out loud - the audio is levelled, just not by us
        return VolumeNormalizationMode.SOURCE
    if streamdetails.media_type == MediaType.SOUND_EFFECT:
        # sound effects are never measured
        return VolumeNormalizationMode.DISABLED
    if streamdetails.target_loudness is None:
        # no target loudness set, disable normalization
        return VolumeNormalizationMode.DISABLED

    automatic = preference in (
        VolumeNormalizationMode.FALLBACK_DYNAMIC,
        VolumeNormalizationMode.DYNAMIC,
    )
    measured = streamdetails.loudness is not None
    if streamdetails.prefer_album_loudness:
        # a track's own value would change the balance between the tracks of the album
        measured = streamdetails.loudness_album is not None

    # Automatic without a measurement: a gain from the best estimate
    if not measured and automatic:
        return VolumeNormalizationMode.DYNAMIC

    # handle no measurement available and no fallback allowed
    if not measured and preference == VolumeNormalizationMode.MEASUREMENT_ONLY:
        return VolumeNormalizationMode.DISABLED

    # handle no measurement available and fallback to fixed gain is allowed
    if not measured and preference == VolumeNormalizationMode.FALLBACK_FIXED_GAIN:
        return VolumeNormalizationMode.FIXED_GAIN

    # handle measurement available - chosen mode is measurement
    if measured and preference not in (
        VolumeNormalizationMode.DISABLED,
        VolumeNormalizationMode.FIXED_GAIN,
    ):
        return VolumeNormalizationMode.MEASUREMENT_ONLY

    # simply return the preference
    return preference


async def _relay_to_queue(
    inner: AsyncGenerator[bytes], queue: asyncio.Queue[bytes | Exception | None]
) -> None:
    """
    Put the chunks of a stream on a queue, followed by None at its end or the error it raised.

    :param inner: The stream to relay.
    :param queue: The queue its consumer reads from.
    """
    try:
        async with aclosing(inner) as managed_inner:
            async for chunk in managed_inner:
                await queue.put(chunk)
    except (Exception, asyncio.CancelledError) as err:
        task = asyncio.current_task()
        assert task is not None
        # Cancellation must not wait for a queue the closing consumer no longer drains.
        if task.cancelling():
            raise
        # A source-raised cancellation is a clean end, matching FFmpeg feeder semantics.
        await queue.put(None if isinstance(err, asyncio.CancelledError) else err)
    else:
        await queue.put(None)


def _read_pcm_samples(pcm: bytes, content_type: ContentType) -> npt.NDArray[Any]:
    """
    Return the samples of PCM audio, in the value range of its encoding.

    :param pcm: PCM in whole samples.
    :param content_type: Encoding of that audio, one of PCM_FULL_SCALE.
    :raises ValueError: For audio in another encoding.
    """
    # numpy is imported here to keep it off the server startup path
    import numpy as np  # noqa: PLC0415

    if content_type == ContentType.PCM_S24LE:
        packed = np.frombuffer(pcm, dtype=np.uint8).reshape(-1, 3)
        # the top byte carries the sign
        return (
            packed[:, 0].astype(np.int32)
            | (packed[:, 1].astype(np.int32) << 8)
            | (packed[:, 2].astype(np.int8).astype(np.int32) << 16)
        )
    if content_type in _PCM_SAMPLE_TYPES:
        return np.frombuffer(pcm, dtype=_PCM_SAMPLE_TYPES[content_type])
    raise ValueError(f"No PCM samples in {content_type.value} audio")


async def _whole_pcm_frames(
    chunks: AsyncIterator[bytes], pcm_format: AudioFormat
) -> AsyncGenerator[bytes]:
    """
    Yield PCM audio in chunks that each hold whole frames.

    :param chunks: The PCM audio, cut at any byte.
    :param pcm_format: Format of that audio.
    """
    # a pipe read ends at any byte: 8192 bytes end 8 bytes into a six-channel F32 frame
    # (24 bytes)
    frame_size = max(1, (pcm_format.bit_depth // 8) * pcm_format.channels)
    pending = bytearray()
    async for chunk in chunks:
        if not pending and len(chunk) % frame_size == 0:
            yield chunk
            continue
        pending.extend(chunk)
        if aligned := take_aligned_pcm(pending, pcm_format):
            yield aligned


def _match_float(pattern: re.Pattern[str], text: str) -> float | None:
    match = pattern.search(text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _log_errors_once(
    callback: Callable[[int, int], None], message: str
) -> Callable[[int, int], None]:
    """Wrap a callback that runs repeatedly so its errors are logged once, not raised."""
    failed = False

    def _call(*args: int) -> None:
        nonlocal failed
        try:
            callback(*args)
        except Exception:
            if not failed:
                LOGGER.warning(message, exc_info=True)
            failed = True

    return _call
