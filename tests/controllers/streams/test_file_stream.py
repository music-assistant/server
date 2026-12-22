"""Tests for the file a track is served as to a player that fetches files."""

from __future__ import annotations

import struct
from collections import Counter
from itertools import pairwise
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams import file_stream
from music_assistant.controllers.streams.audio_buffer import AudioBuffer
from music_assistant.controllers.streams.constants import ALLOWANCE_RATE
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.file_stream import (
    HEAD_SIZE,
    PRECISE_LENGTH_MARGIN,
    FileStream,
    declared_frames,
    fits_in_file,
    mp3_frame_at,
    mp3_frame_count,
    mp3_frame_offset,
    mp3_silent_frame,
    parse_range,
)
from music_assistant.controllers.streams.kept_streams import KeptStreamKey, KeptStreams
from music_assistant.helpers.ffmpeg import get_ffmpeg_args
from tests.controllers.streams.route_rig import ManualMonotonicTime

FILE_SIZE = 1000
HEADER_SIZE = 44
# the head start of a track of a source that does not hand its audio over just-in-time
HEAD_START = 60
# the addresses two players fetch a file from
PLAYER_ADDRESS, OTHER_ADDRESS = "192.168.1.20", "192.168.1.21"
PCM_FORMAT = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16)
WAV_FORMAT = AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16)
BYTES_PER_SECOND = 44100 * 4
MP3_44K = AudioFormat(content_type=ContentType.MP3, sample_rate=44100, bit_depth=16)
MP3_48K = AudioFormat(content_type=ContentType.MP3, sample_rate=48000, bit_depth=16)
# what the padding of the frames of an MP3 comes round in at 44.1 kHz: 49 frames
MP3_44K_BLOCK = 51200
# every frame of an MP3 at 48 kHz
MP3_48K_FRAME = 960


def _file(
    frames: int = 60 * 44100,
    output_format: AudioFormat = WAV_FORMAT,
    pcm_format: AudioFormat = PCM_FORMAT,
    head_start: int = HEAD_START,
) -> FileStream:
    """
    Build a file.

    :param frames: Length of the audio the file declares.
    :param output_format: Format of the file.
    :param pcm_format: Format the audio of the file is read in.
    :param head_start: Seconds of audio the file may send ahead of playback.
    """
    return FileStream(pcm_format, output_format, frames, head_start)


def _queue_item(
    duration: float, seek_position: int = 0, buffer: MagicMock | None = None
) -> QueueItem:
    """
    Build a queue item with resolved stream details.

    :param duration: The duration of the item as a provider gives it.
    :param seek_position: The position the item starts at.
    :param buffer: The buffer that holds the decoded audio of the item, if any.
    """
    queue_item = QueueItem(queue_id="q1", queue_item_id="item1", name="item1", duration=duration)
    queue_item.streamdetails = StreamDetails(
        provider="local--1",
        item_id="item1",
        audio_format=AudioFormat(content_type=ContentType.FLAC),
        media_type=MediaType.TRACK,
        stream_type=StreamType.LOCAL_FILE,
        path="/music/item1.flac",
        duration=duration,
    )
    queue_item.streamdetails.seek_position = seek_position
    queue_item.streamdetails.buffer = buffer
    return queue_item


def _buffer(
    seconds: float,
    *,
    eof: bool = True,
    has_error: bool = False,
    source_duration: float | None = None,
    source_duration_exact: bool = False,
) -> MagicMock:
    """
    Build a buffer that holds decoded audio from the start of a track.

    :param seconds: The audio the buffer holds.
    :param eof: Whether the source of the buffer was read out.
    :param has_error: Whether that source failed.
    :param source_duration: The length the source of the buffer reports, if it reports one.
    :param source_duration_exact: Whether that length was measured or reported by the
        provider, rather than read by ffmpeg.
    """
    return MagicMock(
        eof=eof,
        has_error=has_error,
        first_buffered_chunk=0,
        duration_available=seconds,
        source_duration=source_duration,
        source_duration_exact=source_duration_exact,
    )


@pytest.mark.parametrize(
    ("header", "part"),
    [
        ("bytes=0-", range(FILE_SIZE)),
        ("bytes=100-", range(100, FILE_SIZE)),
        ("bytes=100-199", range(100, 200)),
        ("bytes=100-100", range(100, 101)),
        ("bytes=100-5000", range(100, FILE_SIZE)),
        ("bytes=-128", range(FILE_SIZE - 128, FILE_SIZE)),
        ("bytes=-5000", range(FILE_SIZE)),
        (" bytes=16384- ", range(16384, FILE_SIZE)),
    ],
)
def test_a_range_header_names_a_part_of_the_file(header: str, part: range) -> None:
    """A part is asked from a byte on, as a closed range or as the last bytes of the file."""
    assert parse_range(header, FILE_SIZE) == part


@pytest.mark.parametrize("header", ["bytes=1000-", "bytes=2000-2100", "bytes=200-100", "bytes=-0"])
def test_a_part_at_or_past_the_end_is_empty(header: str) -> None:
    """A part that starts at or past the end of the file holds nothing."""
    part = parse_range(header, FILE_SIZE)

    assert part is not None
    assert len(part) == 0


@pytest.mark.parametrize("header", [None, "", "bytes=-", "items=0-5", "bytes=0-1,5-6", "bytes=a-"])
def test_a_header_that_names_no_part_asks_for_the_whole_file(header: str | None) -> None:
    """Without a usable Range header the request is for the whole file."""
    assert parse_range(header, FILE_SIZE) is None


@pytest.mark.parametrize(
    ("output_format", "frame_size"),
    [
        (WAV_FORMAT, 4),
        (AudioFormat(content_type=ContentType.WAV, sample_rate=96000, bit_depth=24), 6),
        (AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=16, channels=1), 2),
    ],
    ids=["44.1k-16", "96k-24", "mono"],
)
def test_a_file_is_a_header_with_the_real_sizes_and_the_samples(
    output_format: AudioFormat, frame_size: int
) -> None:
    """The size of a file is the 44 byte header plus its frames, and the header says so."""
    frames = 12345

    file = _file(frames, output_format)
    header = file.head(range(file.size))

    assert file.header_size == len(header) == 44
    assert file.size == 44 + frames * frame_size
    assert header[:4] == b"RIFF"
    assert struct.unpack("<L", header[4:8])[0] == file.size - 8
    # format tag 1 (PCM), which every player accepts, also above 16 bit
    assert struct.unpack("<H", header[20:22])[0] == 1
    assert struct.unpack("<L", header[24:28])[0] == output_format.sample_rate
    assert struct.unpack("<H", header[32:34])[0] == frame_size
    assert struct.unpack("<L", header[40:44])[0] == frames * frame_size


def test_a_file_past_four_gigabytes_fills_the_size_fields_of_its_header() -> None:
    """The header of a file that is larger than its size fields can hold carries their maximum."""
    file = _file(frames=2**31)

    header = file.head(range(44))

    assert file.size == 44 + 2**33
    assert struct.unpack("<L", header[4:8])[0] == 0xFFFFFFFF
    assert struct.unpack("<L", header[40:44])[0] == 0xFFFFFFFF


@pytest.mark.parametrize(
    ("data_offset", "second", "run_in"),
    [
        # the start of the file has no audio before it
        (0, 0, 0),
        (BYTES_PER_SECOND // 2, 0, BYTES_PER_SECOND // 2),
        (2 * BYTES_PER_SECOND - 4, 0, 2 * BYTES_PER_SECOND - 4),
        # from there on an encode starts on the whole second that leaves it a second or more
        (2 * BYTES_PER_SECOND, 1, BYTES_PER_SECOND),
        (10 * BYTES_PER_SECOND + 4, 9, BYTES_PER_SECOND + 4),
        (11 * BYTES_PER_SECOND - 4, 9, 2 * BYTES_PER_SECOND - 4),
        # a player may ask for a byte in the middle of a frame
        (16384 * 100 - 44, 8, 16384 * 100 - 44 - 8 * BYTES_PER_SECOND),
        (30 * BYTES_PER_SECOND + 3, 29, BYTES_PER_SECOND + 3),
    ],
)
def test_an_encode_starts_on_a_whole_second_before_the_part(
    data_offset: int, second: int, run_in: int
) -> None:
    """An offset maps to the second an encode starts at and the output to drop before it."""
    file = _file()

    assert file.encode_start(file.header_size + data_offset) == (second * 1000, run_in)


@pytest.mark.parametrize(
    ("samples", "frames"),
    [(1, 2), (1151, 2), (1152, 2), (1153, 3), (2304, 3), (60 * 44100, 2298), (60 * 48000, 2501)],
)
def test_an_mp3_has_one_frame_more_than_its_audio_fills(samples: int, frames: int) -> None:
    """The last frame of the audio is a whole one, and the encoder ends with a frame more."""
    assert mp3_frame_count(samples) == frames


def test_the_frames_of_an_mp3_at_48_khz_are_all_the_same_size() -> None:
    """At 48 kHz a frame is a whole number of bytes."""
    offsets = [mp3_frame_offset(frame, 48000) for frame in (0, 1, 2, 2501)]

    assert offsets == [0, MP3_48K_FRAME, 2 * MP3_48K_FRAME, 2501 * MP3_48K_FRAME]


def test_the_frames_of_an_mp3_at_44_khz_follow_the_padding_of_the_encoder() -> None:
    """At 44.1 kHz a frame is 1044 bytes or one more, in a pattern that comes round."""
    offsets = [mp3_frame_offset(frame, 44100) for frame in range(99)]
    sizes = [end - start for start, end in pairwise(offsets)]

    assert offsets[:4] == [0, 1044, 2089, 3134]
    assert offsets[49] == MP3_44K_BLOCK
    assert Counter(sizes[:49]) == {1045: 44, 1044: 5}
    assert sizes[49:] == sizes[:49]
    assert mp3_frame_offset(2298, 44100) == 46 * MP3_44K_BLOCK + offsets[44]


@pytest.mark.parametrize("sample_rate", [44100, 48000])
def test_a_byte_of_an_mp3_belongs_to_the_frame_it_is_in(sample_rate: int) -> None:
    """Every byte of a frame, from its first to its last, maps to that frame."""
    for frame in range(150):
        first = mp3_frame_offset(frame, sample_rate)
        last = mp3_frame_offset(frame + 1, sample_rate) - 1

        assert mp3_frame_at(first, sample_rate) == mp3_frame_at(last, sample_rate) == frame


@pytest.mark.parametrize(
    ("output_format", "frames", "size"),
    [
        (MP3_48K, 60 * 48000, 2501 * MP3_48K_FRAME),
        # 46 times the 49 frames the padding comes round in, and 44 frames
        (MP3_44K, 60 * 44100, 46 * MP3_44K_BLOCK + 45975),
        (
            AudioFormat(content_type=ContentType.MP3, sample_rate=48000, bit_depth=16, channels=1),
            60 * 48000,
            2501 * MP3_48K_FRAME,
        ),
    ],
    ids=["48k", "44.1k", "mono"],
)
def test_an_mp3_file_is_its_frames_and_nothing_else(
    output_format: AudioFormat, frames: int, size: int
) -> None:
    """The size of an MP3 file is that of its frames at 320 kbit/s: it has no header or tag."""
    file = _file(frames, output_format)

    assert file.header_size == 0
    assert file.head(range(HEAD_SIZE)) == b""
    assert file.size == size
    assert file.byte_rate == 40000


@pytest.mark.parametrize(
    ("output_format", "offset", "position_ms", "run_in"),
    [
        (MP3_44K, 0, 0, 0),
        # frame 87: the block that leaves it a second starts the file
        (MP3_44K, 91950, 0, 91950),
        # frame 88, a second and a frame past the block of 49 frames
        (MP3_44K, 91951, 1280, 91951 - MP3_44K_BLOCK),
        # a player may ask for a byte in the middle of a frame, or one a block starts on
        (MP3_44K, 1500001, 28 * 1280, 1500001 - 28 * MP3_44K_BLOCK),
        (MP3_44K, 32 * MP3_44K_BLOCK, 31 * 1280, MP3_44K_BLOCK),
        (MP3_48K, 0, 0, 0),
        (MP3_48K, 47 * MP3_48K_FRAME - 1, 0, 47 * MP3_48K_FRAME - 1),
        # at 48 kHz a block is 5 frames, which are 120 milliseconds
        (MP3_48K, 47 * MP3_48K_FRAME, 120, 42 * MP3_48K_FRAME),
        (MP3_48K, 16384 * 100, 332 * 120, 16384 * 100 - 1660 * MP3_48K_FRAME),
    ],
)
def test_an_mp3_encode_starts_on_a_block_a_second_or_more_before_the_part(
    output_format: AudioFormat, offset: int, position_ms: int, run_in: int
) -> None:
    """An offset maps to the block of frames an encode starts on and the output to drop."""
    file = _file(output_format=output_format)

    assert file.encode_start(offset) == (position_ms, run_in)


@pytest.mark.parametrize("output_format", [MP3_44K, MP3_48K])
def test_an_mp3_encode_starts_on_a_whole_frame_of_every_sample_rate(
    output_format: AudioFormat,
) -> None:
    """Audio that is resampled on its way is read from a whole frame before and after it."""
    file = _file(60 * output_format.sample_rate, output_format)

    for offset in range(0, file.size, 16384):
        position_ms, _ = file.encode_start(offset)
        for sample_rate in (22050, 44100, 48000, 88200, 96000, 192000):
            assert position_ms * sample_rate % 1000 == 0


def test_the_last_bytes_of_an_mp3_are_known_without_an_encode() -> None:
    """Where a renderer looks for a tag there is none, which takes no audio to tell."""
    mp3, wav = _file(output_format=MP3_44K), _file()

    assert mp3.head(range(mp3.size - 128, mp3.size)) == bytes(128)
    assert mp3.head(range(mp3.size - 100, mp3.size - 50)) == bytes(50)
    assert mp3.head(range(mp3.size - 129, mp3.size)) == b""
    assert wav.head(range(wav.size - 128, wav.size)) == b""

    # an MP3 whose audio ended early has its last bytes there
    mp3.end_at(mp3.size - 4000)
    assert mp3.head(range(mp3.size - 128, mp3.size)) == bytes(128)


def test_an_mp3_answers_a_look_for_a_tag_at_the_end_of_a_size_it_had() -> None:
    """A renderer looks for a tag at the end of the size it was told with the start."""
    mp3, wav = _file(output_format=MP3_44K), _file()
    declared = mp3.size
    mp3.end_at(declared - 4000)

    assert mp3.size_for(f"bytes={declared - 128}-") == declared
    assert mp3.head(range(declared - 128, declared)) == bytes(128)
    # every other request is answered against the real size
    for header in (None, "bytes=0-", "bytes=-128", f"bytes={mp3.size}-", f"bytes={declared - 1}-"):
        assert mp3.size_for(header) == mp3.size

    declared = wav.size
    wav.end_at(declared - 4000)
    assert wav.size_for(f"bytes={declared - 128}-") == wav.size


@pytest.mark.parametrize(
    "pcm_format",
    [
        PCM_FORMAT,
        AudioFormat(content_type=ContentType.PCM_S24LE, sample_rate=96000, bit_depth=24),
        AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=48000, bit_depth=32),
    ],
    ids=["16-bit", "24-bit-resampled", "float"],
)
def test_an_mp3_is_encoded_without_reservoir_tag_or_dither(pcm_format: AudioFormat) -> None:
    """Nothing in an encode may differ from the one before: no frame leans on another."""
    file = _file(output_format=MP3_48K, pcm_format=pcm_format)

    args = get_ffmpeg_args(
        file.pcm_format, file.encode_format, [], extra_output_args=file.encoder_args
    )

    encoder = args[args.index("mp3") - 1 :]
    assert encoder == [
        "-f",
        "mp3",
        "-b:a",
        "320k",
        "-write_xing",
        "0",
        "-id3v2_version",
        "0",
        "-reservoir",
        "0",
        "-",
    ]
    assert not any("dither" in arg for arg in args)
    # the file itself is what the player asked for
    assert file.output_format is MP3_48K
    assert file.output_format.bit_depth == 16


def test_a_wav_is_encoded_as_samples_for_the_header_of_the_file() -> None:
    """The encode of a WAV file delivers the samples that follow the header the file has."""
    file = _file()

    assert file.encode_format.content_type == ContentType.PCM_S16LE
    assert file.encoder_args == []
    assert file.output_format is WAV_FORMAT


@pytest.mark.parametrize(
    ("output_format", "pcm_format"),
    [
        (MP3_44K, PCM_FORMAT),
        (MP3_48K, AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=96000, bit_depth=32)),
        (
            WAV_FORMAT,
            AudioFormat(content_type=ContentType.PCM_S24LE, sample_rate=96000, bit_depth=24),
        ),
    ],
    ids=["mp3", "mp3-resampled", "wav-resampled"],
)
def test_an_amount_of_audio_maps_to_the_file_of_that_length(
    output_format: AudioFormat, pcm_format: AudioFormat
) -> None:
    """Audio that ends early leaves the file as large as one that declared that length."""
    file = _file(60 * output_format.sample_rate, output_format, pcm_format)
    shorter = _file(round(31.7 * output_format.sample_rate), output_format, pcm_format)
    frame_size = pcm_format.pcm_sample_size // pcm_format.sample_rate

    assert file.offset_of(round(31.7 * pcm_format.sample_rate) * frame_size) == shorter.size
    assert file.offset_of(60 * pcm_format.pcm_sample_size) == file.size


def test_the_start_of_a_file_is_kept_as_it_is_sent() -> None:
    """Bytes that continue the start in memory are kept, anything else is not."""
    assert not _file().has_audio_in_memory
    file = _file()

    file.keep(44, b"a" * 100)
    # a part further on leaves a hole, and a part that was kept before adds nothing
    file.keep(500, b"b" * 100)
    file.keep(44, b"c" * 100)
    file.keep(144, b"d" * 50)

    assert file.has_audio_in_memory
    assert file.head(range(44, file.size)) == b"a" * 100 + b"d" * 50
    assert file.head(range(100, 150)) == b"a" * 44 + b"d" * 6
    assert file.head(range(194, 300)) == b""


def test_the_start_that_is_kept_ends_at_one_megabyte() -> None:
    """Memory holds the first megabyte of a file, header included, and nothing after it."""
    file = _file()

    file.keep(44, b"a" * (HEAD_SIZE - 100))
    file.keep(HEAD_SIZE - 56, b"b" * 500)
    file.keep(HEAD_SIZE, b"c" * 500)

    head = file.head(range(file.size))
    assert len(head) == HEAD_SIZE
    assert head.endswith(b"a" + b"b" * 56)


@pytest.mark.parametrize(
    ("asked", "reads_beside"), [(100, True), (150, True), (200, True), (99, False), (201, False)]
)
def test_a_player_reads_beside_another_one_from_what_the_file_has_sent(
    asked: int, reads_beside: bool
) -> None:
    """A request from another address for a part that was not sent takes the file over."""
    file = _file()
    reading = MagicMock(remote=PLAYER_ADDRESS)
    file.add_reader(reading, 100)
    file.mark_sent(range(100, 200))

    other = MagicMock(remote=OTHER_ADDRESS)
    file.add_reader(other, asked)

    assert reading.transport.abort.called is not reads_beside
    other.transport.abort.assert_not_called()


def test_what_a_file_has_sent_starts_again_where_a_request_takes_it_over() -> None:
    """After a player seeks, the part it read before is no place to read beside it."""
    file = _file()
    file.add_reader(MagicMock(remote=PLAYER_ADDRESS), 100)
    file.mark_sent(range(100, 200))
    seeking = MagicMock(remote=PLAYER_ADDRESS)
    file.add_reader(seeking, 5000)
    file.mark_sent(range(5000, 6000))

    file.add_reader(MagicMock(remote=OTHER_ADDRESS), 150)

    seeking.transport.abort.assert_called_once()


def test_a_player_that_a_take_over_ended_takes_the_file_back_with_what_it_had_sent() -> None:
    """A request in what a file had sent before a take-over goes on from that, and ends the rest."""
    third_address = "192.168.1.22"
    file = _file()
    file.add_reader(MagicMock(remote=PLAYER_ADDRESS), 100)
    file.mark_sent(range(100, 200))
    took_over = MagicMock(remote=OTHER_ADDRESS)
    file.add_reader(took_over, 5000)
    file.mark_sent(range(5000, 6000))

    back = MagicMock(remote=PLAYER_ADDRESS)
    file.add_reader(back, 200)
    # another player reads beside it, in what was sent before the take-over
    file.add_reader(MagicMock(remote=third_address), 150)

    took_over.transport.abort.assert_called_once()
    back.transport.abort.assert_not_called()
    # what the take-over had sent is kept in turn, for the player that is ended now
    again = MagicMock(remote=OTHER_ADDRESS)
    file.add_reader(again, 5500)
    back.transport.abort.assert_called_once()
    file.add_reader(MagicMock(remote=third_address), 5900)
    again.transport.abort.assert_not_called()


def test_a_file_keeps_what_it_has_sent_across_every_take_over() -> None:
    """What was sent two take-overs ago is still sent: a request there reads beside the others."""
    file = _file()
    file.add_reader(MagicMock(remote=PLAYER_ADDRESS), 100)
    file.mark_sent(range(100, 200))
    file.add_reader(MagicMock(remote=OTHER_ADDRESS), 5000)
    file.add_reader(MagicMock(remote="192.168.1.22"), 9000)

    returned = MagicMock(remote=PLAYER_ADDRESS)
    file.add_reader(returned, 150)
    file.add_reader(MagicMock(remote=OTHER_ADDRESS), 190)

    returned.transport.abort.assert_not_called()


def test_a_player_that_asks_again_in_what_was_sent_ends_only_its_own_encode() -> None:
    """A player that reads behind the others moves nothing, and asks again without ending them."""
    file = _file()
    reading, other = MagicMock(remote=PLAYER_ADDRESS), MagicMock(remote=OTHER_ADDRESS)
    file.add_reader(reading, 100)
    file.mark_sent(range(100, 500))
    file.add_reader(other, 100)
    file.mark_sent(range(100, 150))

    # for the last byte the file has sent, which the player that read behind never got to
    again = MagicMock(remote=OTHER_ADDRESS)
    file.add_reader(again, 500)

    other.transport.abort.assert_called_once()
    reading.transport.abort.assert_not_called()
    assert file.readers == {PLAYER_ADDRESS: reading, OTHER_ADDRESS: again}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualMonotonicTime:
    """Return the clock that the files of a test read."""
    clock = ManualMonotonicTime()
    monkeypatch.setattr(file_stream, "time", clock)
    return clock


def _at(seconds: float) -> int:
    """
    Return the offset in a WAV file of a moment in its audio.

    :param seconds: The moment, in seconds from the start of the audio.
    """
    return HEADER_SIZE + round(seconds * 44100) * 4


class _Player:
    """A player that takes the audio of a file as fast as the encode of its request hands it over."""

    def __init__(
        self, file: FileStream, clock: ManualMonotonicTime, address: str = PLAYER_ADDRESS
    ) -> None:
        """
        Initialize the player.

        :param file: The file the player reads.
        :param clock: The clock of the file.
        :param address: The address the requests of the player come from.
        """
        self._file = file
        self._clock = clock
        self._address = address
        self._end = (file.size - file.header_size) / file.byte_rate
        self._request: MagicMock | None = None
        self._start = self._burst = self._asked_at = 0.0
        # where in the audio the player has got, in seconds
        self.got = 0.0
        # the stretches of the audio it was handed, in seconds
        self.handed: list[tuple[float, float]] = []

    def ask(self, seconds: float) -> float:
        """
        Ask for the file from a moment in its audio, and take what the encode hands over at once.

        :param seconds: The moment, in seconds from the start of the audio.
        :return: The seconds of audio the encode hands over at once.
        """
        self._request = MagicMock(remote=self._address)
        self._file.add_reader(self._request, _at(seconds))
        self._start = self.got = seconds
        self._asked_at = self._clock.now
        self._burst = self._file.burst(_at(seconds))
        self.read()
        return self._burst

    def read(self) -> None:
        """Take what the encode has handed over by now, at playback speed after its burst."""
        if self._request is None or self._request.transport.abort.called:
            return
        elapsed = self._clock.now - self._asked_at
        upto = min(self._start + self._burst + elapsed, self._end)
        if upto > self.got:
            self._file.mark_sent(range(_at(self.got), _at(upto)))
            self.handed.append((self.got, upto))
            self.got = upto

    def hang_up(self) -> None:
        """Close the request, as a player does when it pauses."""
        if self._request is not None:
            self._file.remove_reader(self._request)
            self._request = None


def _new_audio(*players: _Player) -> float:
    """
    Return the seconds of distinct audio that players were handed.

    :param players: The players.
    """
    total, reached = 0.0, 0.0
    for start, stop in sorted(stretch for player in players for stretch in player.handed):
        total += max(stop - max(start, reached), 0)
        reached = max(reached, stop)
    return total


@pytest.mark.parametrize("head_start", [12, 60])
def test_the_first_request_gets_the_head_start_of_the_file(
    clock: ManualMonotonicTime, head_start: int
) -> None:
    """A player that asks for a file gets its head start at once."""
    file = _file(head_start=head_start)

    assert _Player(file, clock).ask(0) == head_start


def test_a_request_dropped_before_it_got_audio_costs_nothing(clock: ManualMonotonicTime) -> None:
    """
    A Sonos speaker drops the first of two requests 20 ms apart at every start, resume and seek.

    The second gets what the first would have got, as nothing was sent.
    """
    file = _file(frames=600 * 44100, head_start=12)
    player = _Player(file, clock)
    dropped = MagicMock(remote=PLAYER_ADDRESS)
    file.add_reader(dropped, _at(0))
    assert file.burst(_at(0)) == 12
    file.remove_reader(dropped)
    clock.now += 0.02
    assert player.ask(0) == 12
    # a seek after a minute of listening finds about six seconds, both times
    clock.now += 60
    player.read()
    file.add_reader(dropped, _at(300))
    assert file.burst(_at(300)) == pytest.approx(6.022)
    file.remove_reader(dropped)
    clock.now += 0.02
    assert player.ask(300) == pytest.approx(6.044)


def test_a_new_leader_gets_what_the_file_has_sent_at_once_any_number_of_times(
    clock: ManualMonotonicTime,
) -> None:
    """A speaker that takes a group over asks a few seconds behind where the file has got."""
    file = _file(frames=600 * 44100, head_start=12)
    leader = _Player(file, clock)
    leader.ask(0)

    bursts = []
    for change in range(10):
        clock.now += 20
        leader.read()
        leader.hang_up()
        # the speakers of the group take turns
        leader_before, address = leader, (OTHER_ADDRESS, PLAYER_ADDRESS)[change % 2]
        leader = _Player(file, clock, address)
        bursts.append(leader.ask(leader_before.got - 5))

    # the five seconds it had sent, and the two the clock built in twenty seconds of listening
    assert bursts == [pytest.approx(7)] * 10


@pytest.mark.parametrize(("head_start", "credit"), [(60, 39), (12, 12)])
def test_a_request_that_goes_on_after_a_pause_gets_the_credit_the_clock_built(
    clock: ManualMonotonicTime, head_start: int, credit: float
) -> None:
    """A tenth of a second builds per second since the first request, at most the head start."""
    file = _file(frames=600 * 44100, head_start=head_start)
    player = _Player(file, clock)
    player.ask(0)
    clock.now += 60
    player.read()
    player.hang_up()

    clock.now += 30

    assert player.ask(player.got) == pytest.approx(credit)


def test_a_seek_back_gets_what_was_sent_at_once_up_to_where_that_stretch_ends(
    clock: ManualMonotonicTime,
) -> None:
    """Audio that left before goes as fast as the player takes it, the rest within the allowance."""
    file = _file(frames=600 * 44100, head_start=12)
    player = _Player(file, clock)
    player.ask(0)
    clock.now += 30
    player.read()
    # a seek forward, which leaves the audio between the two stretches unsent
    player.ask(100)
    clock.now += 30
    player.read()
    assert player.handed == [(0, 12), (12, 42), (100, 103), (103, 133)]

    # the rest of the first stretch, and the three seconds of credit for what follows it
    assert player.ask(20) == pytest.approx(22 + 3)


def test_a_seek_forward_into_audio_never_sent_gets_only_the_credit_there_is(
    clock: ManualMonotonicTime,
) -> None:
    """Right after a start the head start is spent, and the credit grows with the listening."""
    file = _file(frames=600 * 44100, head_start=12)
    player = _Player(file, clock)
    player.ask(0)
    clock.now += 2
    player.read()

    assert player.ask(100) == pytest.approx(0.2)
    clock.now += 60
    player.read()
    assert player.ask(300) == pytest.approx(6)


@pytest.mark.parametrize("pause", [0.0, 0.02, 0.5, 3.0])
@pytest.mark.parametrize(
    "asks",
    [
        "on where it stopped",
        "from two addresses",
        "back and on",
        "ahead",
        "ahead from two addresses",
        "into gaps",
    ],
)
def test_new_audio_never_leaves_faster_than_the_allowance(
    clock: ManualMonotonicTime, asks: str, pause: float
) -> None:
    """
    However a client asks for the parts of a file, it gets no more audio it never had before.

    That is the head start of the file plus 1.1 seconds for every second since the first
    request, so no client pulls a file faster than at about playback speed.
    """
    file = _file(frames=3600 * 44100, head_start=HEAD_START)
    players = [_Player(file, clock), _Player(file, clock, OTHER_ADDRESS)]
    first_request = clock.now

    def allowance() -> float:
        return HEAD_START + ALLOWANCE_RATE * (clock.now - first_request)

    for turn in range(200):
        furthest = max(player.got for player in players)
        player, start = players[0], furthest
        if asks == "from two addresses":
            player = players[turn % 2]
        elif asks == "back and on" and turn % 2:
            # what was sent from the start goes again at once
            start = 0
        elif asks == "ahead":
            start = furthest + 1
        elif asks == "ahead from two addresses":
            # each request takes the file over from the encode of the other address
            player, start = players[turn % 2], furthest + 1
        elif asks == "into gaps":
            start = furthest + 2 if turn % 2 else max(furthest - 1.5, 0)
        player.ask(start)
        clock.now += pause
        for reading in players:
            reading.read()
        assert _new_audio(*players) <= allowance() + 1e-6

    # the client got about all it could: the bound is the allowance, not anything lower
    assert _new_audio(*players) > allowance() - 1


def test_audio_that_ends_early_sets_the_real_size() -> None:
    """A file shrinks to where its audio ended, and never grows past what it declared."""
    file = _file(frames=1000)
    declared = file.size

    file.end_at(declared + 400)
    assert file.size == declared

    file.end_at(declared - 400)
    assert file.size == declared - 400


@pytest.mark.parametrize(
    ("sample_rate", "channels", "frame", "header", "size"),
    [
        # the first frame of the 49 the padding comes round in has no padding
        (44100, 2, 0, "fffbe064", 1044),
        (44100, 2, 1, "fffbe264", 1045),
        (44100, 2, 49, "fffbe064", 1044),
        (44100, 1, 1, "fffbe2c4", 1045),
        (48000, 2, 7, "fffbe464", 960),
        (48000, 1, 7, "fffbe4c4", 960),
    ],
)
def test_a_silent_frame_of_an_mp3_is_a_header_and_no_audio_data(
    sample_rate: int, channels: int, frame: int, header: str, size: int
) -> None:
    """A silent frame has the size and the padding of the frame at its place in the file."""
    silent_frame = mp3_silent_frame(frame, sample_rate, channels)

    assert silent_frame[:4].hex() == header
    assert len(silent_frame) == size
    assert not any(silent_frame[4:])


@pytest.mark.parametrize("output_format", [WAV_FORMAT, MP3_44K, MP3_48K])
def test_the_silence_of_a_file_is_the_same_bytes_from_every_offset(
    output_format: AudioFormat,
) -> None:
    """Silence is cut from what the file has at its offsets, up to the size it declared."""
    rate = output_format.sample_rate
    file = _file(5 * rate, output_format)
    is_mp3 = output_format.content_type == ContentType.MP3
    # two seconds into the file, which in an MP3 is inside a frame
    start = file.header_size + 2 * file.byte_rate + 2

    silence = b"".join(file.silence(start))

    assert len(silence) == file.size - start
    if is_mp3:
        first = mp3_frame_at(start, rate)
        frames = b"".join(
            mp3_silent_frame(frame, rate, 2) for frame in range(first, mp3_frame_count(5 * rate))
        )
        assert silence == frames[start - mp3_frame_offset(first, rate) :]
    else:
        assert not any(silence)
    for offset in (start + 1, start + 1044, start + 60001, file.size - 1, file.size):
        assert b"".join(file.silence(offset)) == silence[offset - start :]
    # in pieces of a second at most
    assert max(len(chunk) for chunk in file.silence(start)) == file.byte_rate


def test_a_decoded_track_declares_its_exact_length() -> None:
    """A track whose audio was decoded to its end declares that length."""
    queue_item = _queue_item(duration=60, buffer=_buffer(60.4))

    assert declared_frames(queue_item, 44100) == round(60.4 * 44100)


@pytest.mark.parametrize(
    "buffer",
    [None, _buffer(12.0, eof=False), _buffer(31.5, has_error=True)],
    ids=["no-buffer", "still-decoding", "source-failed"],
)
def test_a_track_that_is_not_decoded_yet_declares_a_second_more_than_its_duration(
    buffer: MagicMock | None,
) -> None:
    """A duration in whole seconds gets a second added rather than music cut off."""
    queue_item = _queue_item(duration=60, buffer=buffer)

    assert declared_frames(queue_item, 48000) == 61 * 48000


@pytest.mark.parametrize("has_error", [False, True], ids=["still-decoding", "source-failed"])
def test_a_track_that_is_longer_than_its_item_lists_declares_the_length_of_its_source(
    has_error: bool,
) -> None:
    """The audio that plays can be longer than the duration of the item it belongs to."""
    buffer = _buffer(40.0, eof=False, has_error=has_error, source_duration=387)
    queue_item = _queue_item(duration=266, buffer=buffer)

    assert declared_frames(queue_item, 44100) == 388 * 44100


def test_a_track_that_is_shorter_than_its_item_lists_declares_the_duration_of_its_item() -> None:
    """Of the item and its source the longer one counts, as a file may end early."""
    buffer = _buffer(40.0, eof=False, source_duration=262)
    queue_item = _queue_item(duration=266, buffer=buffer)

    assert declared_frames(queue_item, 44100) == 267 * 44100


@pytest.mark.parametrize(
    ("stream_duration", "seconds"),
    [(387, 388), (262, 267), (None, 267)],
    ids=["longer", "shorter", "not-given"],
)
@pytest.mark.parametrize(
    "buffer", [None, _buffer(40.0, eof=False)], ids=["no-buffer", "still-decoding"]
)
def test_a_track_declares_the_duration_of_its_stream_details_when_that_is_longer(
    buffer: MagicMock | None, stream_duration: int | None, seconds: int
) -> None:
    """A provider gives the duration of the audio that plays, also when its source reports none."""
    queue_item = _queue_item(duration=266, buffer=buffer)
    assert queue_item.streamdetails is not None
    queue_item.streamdetails.duration = stream_duration

    assert declared_frames(queue_item, 44100) == seconds * 44100


@pytest.mark.parametrize(
    ("duration", "source_duration"),
    [(215, 215.48), (216, 215.6), (266.3, 387.67), (215.487, 215.48)],
    ids=[
        "item-in-whole-seconds",
        "item-rounded-up",
        "source-longer-than-the-item",
        "item-with-milliseconds-of-its-own",
    ],
)
def test_the_length_a_source_reports_is_declared_with_a_small_margin(
    duration: float, source_duration: float
) -> None:
    """The length a source reports to a fraction of a second needs no second on top of it."""
    buffer = _buffer(40.0, eof=False, source_duration=source_duration)
    queue_item = _queue_item(duration=duration, buffer=buffer)

    seconds = source_duration + PRECISE_LENGTH_MARGIN
    assert declared_frames(queue_item, 44100) == round(seconds * 44100)


@pytest.mark.parametrize(
    ("duration", "source_duration", "seconds"),
    [
        (266, 262.3, 267),
        (216, 215.2, 217),
        (215, 5.02, 216),
        (215.0, 215.0, 216),
        (215.487, None, 216.487),
        (215.487, 5.02, 216.487),
    ],
    ids=[
        "item-lists-more-than-its-source-has",
        "item-longer-than-rounding-explains",
        "source-reports-its-first-fragment",
        "fraction-of-zero",
        "milliseconds-of-the-item-alone",
        "milliseconds-of-the-item-and-a-first-fragment",
    ],
)
def test_a_longer_listed_length_or_none_from_the_source_keeps_the_second(
    duration: float, source_duration: float | None, seconds: float
) -> None:
    """Only the source knows the audio that plays, so no other length is declared so closely."""
    buffer = _buffer(40.0, eof=False, source_duration=source_duration)
    queue_item = _queue_item(duration=duration, buffer=buffer)

    assert declared_frames(queue_item, 44100) == round(seconds * 44100)


@pytest.mark.parametrize(
    ("duration", "source_duration", "exact", "seconds"),
    [
        (215, 215.487, True, 215.487),
        (215, 215.0, True, 215.0),
        (216, 215.6, True, 215.6),
        (215, 215.48, False, 215.5),
        (216, 210.3, True, 217),
    ],
    ids=[
        "exact",
        "exact-in-whole-seconds",
        "exact-and-the-item-rounded-up",
        "read-by-ffmpeg",
        "exact-but-the-item-lists-more",
    ],
)
def test_an_exact_length_is_declared_without_a_margin(
    duration: float, source_duration: float, exact: bool, seconds: float
) -> None:
    """A length that was measured or reported by the provider is the length of the audio."""
    buffer = _buffer(40.0, eof=False, source_duration=source_duration, source_duration_exact=exact)
    queue_item = _queue_item(duration=duration, buffer=buffer)

    assert declared_frames(queue_item, 44100) == round(seconds * 44100)


@pytest.mark.parametrize("seek_position", [0, 45], ids=["from-its-start", "from-a-position"])
def test_the_length_a_provider_reports_for_its_stream_is_declared_as_it_is(
    seek_position: int,
) -> None:
    """A provider that is the source of its audio itself tells the length no header has."""
    queue_item = _queue_item(duration=215, seek_position=seek_position)
    streamdetails = queue_item.streamdetails
    assert streamdetails is not None
    controller = MagicMock()
    # a stream that fills no buffer has nothing that takes the length
    StreamsController.report_source_length(controller, streamdetails, 215.487)
    assert declared_frames(queue_item, 44100) == (216 - seek_position) * 44100

    streamdetails.buffer = AudioBuffer(PCM_FORMAT)
    StreamsController.report_source_length(controller, streamdetails, 215.487)
    assert declared_frames(queue_item, 44100) == round((215.487 - seek_position) * 44100)


def test_a_track_from_a_position_declares_what_its_stream_details_have_left_of_it() -> None:
    """The duration in the stream details is that of the whole item, wherever the file starts."""
    queue_item = _queue_item(duration=266, seek_position=300)
    assert queue_item.streamdetails is not None
    queue_item.streamdetails.duration = 387

    assert declared_frames(queue_item, 44100) == 88 * 44100


def test_a_decoded_track_declares_its_exact_length_whatever_its_source_reports() -> None:
    """The audio that was decoded tells more than the length its source reports."""
    queue_item = _queue_item(duration=266, buffer=_buffer(387.67, source_duration=387))

    assert declared_frames(queue_item, 44100) == round(387.67 * 44100)


def test_a_track_that_starts_at_a_position_declares_what_is_left_of_it() -> None:
    """A file starts where its item starts."""
    assert declared_frames(_queue_item(duration=60, seek_position=45), 44100) == 16 * 44100
    decoded = _queue_item(duration=60, seek_position=45, buffer=_buffer(60.4))
    assert declared_frames(decoded, 44100) == round(15.4 * 44100)
    assert declared_frames(_queue_item(duration=60, seek_position=90), 44100) == 0
    # the length a source reports is that of the whole item
    longer = _buffer(20.0, eof=False, source_duration=387)
    queue_item = _queue_item(duration=266, seek_position=300, buffer=longer)
    assert declared_frames(queue_item, 44100) == 88 * 44100
    # the length a source reports leaves its fraction and the margin on top of it
    reported = _buffer(20.0, eof=False, source_duration=60.4)
    precise = _queue_item(duration=60, seek_position=45, buffer=reported)
    assert declared_frames(precise, 44100) == round((15.4 + PRECISE_LENGTH_MARGIN) * 44100)


def test_a_player_keeps_three_files_at_most() -> None:
    """A new file takes the place of the oldest one of its player."""
    files = KeptStreams()
    keys = [KeptStreamKey("s1", "q1", f"item{index}", 0) for index in range(4)]
    for key in keys[:3]:
        files.add("player1", key, _file())
    files.add("player2", keys[0], _file())

    files.add("player1", keys[3], _file())

    assert files.get("player1", keys[0]) is None
    assert all(files.get("player1", key) is not None for key in keys[1:])
    assert files.get("player2", keys[0]) is not None


def test_a_file_that_a_player_reads_keeps_its_place() -> None:
    """The track that plays is not the one that makes room, however old its file is."""
    files = KeptStreams()
    keys = [KeptStreamKey("s1", "q1", f"item{index}", 0) for index in range(4)]
    playing = _file()
    playing.add_reader(MagicMock(remote=PLAYER_ADDRESS), 0)
    files.add("player1", keys[0], playing)
    for key in keys[1:3]:
        files.add("player1", key, _file())

    files.add("player1", keys[3], _file())

    assert files.get("player1", keys[0]) is playing
    assert files.get("player1", keys[1]) is None
    assert all(files.get("player1", key) is not None for key in keys[2:])


def test_a_file_is_one_track_of_one_playback_from_one_position() -> None:
    """Another session, track or start position is another file."""
    files = KeptStreams()
    key = KeptStreamKey("s1", "q1", "item1", 0)
    file = _file()
    files.add("player1", key, file)

    assert files.get("player1", key) is file
    assert files.get("player1", key._replace(session_id="s2")) is None
    assert files.get("player1", key._replace(item_id="item2")) is None
    assert files.get("player1", key._replace(start_position=30)) is None
    assert files.get("player2", key) is None


def test_a_queue_that_stops_releases_its_files() -> None:
    """The files of a queue go with their session, those of another queue stay."""
    files = KeptStreams()
    stopped = KeptStreamKey("s1", "q1", "item1", 0)
    current = KeptStreamKey("s2", "q1", "item1", 30)
    other_queue = KeptStreamKey("s3", "q2", "item9", 0)
    for player_id, key in (("p1", stopped), ("p1", current), ("p2", other_queue)):
        files.add(player_id, key, _file())

    files.release("q1", "s2")

    assert files.get("p1", stopped) is None
    assert files.get("p1", current) is not None
    assert files.get("p2", other_queue) is not None

    files.release("q1", None)

    assert files.get("p1", current) is None
    assert files.get("p2", other_queue) is not None


def test_a_file_that_is_discarded_is_found_under_no_start_of_its_track() -> None:
    """A file a track is no longer fetched as gives up what it keeps, and is gone."""
    files = KeptStreams()
    key = KeptStreamKey("s1", "q1", "item1", 0)
    mixed = _file()
    mixed.mix = MagicMock()
    files.add("player1", key, mixed)
    # a fade into the track moved its start
    moved = key._replace(start_position=5)
    assert files.get("player1", moved) is mixed

    files.discard("player1", mixed)

    assert files.get("player1", moved) is None
    assert files.get("player1", key) is None
    mixed.mix.close.assert_called_once_with()


@pytest.mark.parametrize(
    ("output_format", "seconds", "fits"),
    [
        # 4 GiB of WAV is 6 hours and 45 minutes at 44.1 kHz in 16 bit
        (AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16), 24347, True),
        (AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16), 24348, False),
        # and a little over 4 hours at 48 kHz in 24 bit
        (AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=24), 14913, True),
        (AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=24), 14914, False),
        (AudioFormat(content_type=ContentType.MP3, sample_rate=44100, bit_depth=16), 200000, True),
    ],
)
def test_a_wav_file_holds_what_its_header_can_count(
    output_format: AudioFormat, seconds: int, fits: bool
) -> None:
    """A WAV file ends where the 32 bit sizes in its header do, an MP3 file has no such end."""
    assert fits_in_file(seconds * output_format.sample_rate, output_format) is fits


def test_the_largest_wav_file_has_a_header_that_holds_its_size() -> None:
    """The size check and the header agree on the last frame that fits."""
    output_format = AudioFormat(content_type=ContentType.WAV, sample_rate=44100, bit_depth=16)
    frames = file_stream.WAV_MAX_DATA_SIZE // 4

    assert fits_in_file(frames, output_format)
    assert not fits_in_file(frames + 1, output_format)
    header = FileStream(output_format, output_format, frames, 60).head(range(44))
    assert struct.unpack("<L", header[4:8])[0] == 36 + frames * 4 <= 0xFFFFFFFF
    assert struct.unpack("<L", header[40:44])[0] == frames * 4


def test_a_surround_wav_file_counts_the_extensible_header() -> None:
    """A six-channel WAV ends where the extensible header can no longer count its size."""
    output_format = AudioFormat(
        content_type=ContentType.WAV, sample_rate=44100, bit_depth=16, channels=6
    )
    frame_size = 12
    max_data = 0xFFFFFFFF - (68 - 8)
    frames = max_data // frame_size
    assert fits_in_file(frames, output_format)
    assert not fits_in_file(frames + 1, output_format)
