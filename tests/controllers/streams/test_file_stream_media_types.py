"""Tests for the stream route when a player fetches a podcast episode or an audiobook as a file."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import ContentType, MediaType, RepeatMode
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import MultiPartPath

from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.file_stream import FileStream
from music_assistant.helpers.audio import get_parts_from_position
from tests.controllers.streams.route_rig import (
    BASE_URL,
    BYTES_PER_SECOND,
    HEADER_SIZE,
    ITEM_ID,
    KIB_16,
    MP3_44K,
    PCM_16,
    PLAYER_ID,
    QUEUE_ID,
    SESSION_ID,
    WAV_16,
    SingleItemRig,
    make_tone,
    passthrough_encoding,
    require_complete_files,
    set_repeat,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from aiohttp import web

    from music_assistant.controllers.streams.audio_buffer import AudioBuffer

EPISODE_AND_BOOK = pytest.mark.parametrize(
    "media_type", [MediaType.PODCAST_EPISODE, MediaType.AUDIOBOOK], ids=["episode", "audiobook"]
)
# the hours of an audiobook whose WAV file would pass 4 GiB at 44.1 kHz in 16 bit
LONG_BOOK_SECONDS = 7 * 3600


@pytest.fixture
def passthrough_encoder() -> Iterator[list[list[str]]]:
    """Hand the audio to the player as it comes, and return the pacing of every encode."""
    with passthrough_encoding([]) as pacing:
        yield pacing


async def _item(media_type: MediaType, *, seek_position: int = 0) -> SingleItemRig:
    """
    Return a rig with an item of twelve seconds whose source was read to its end.

    :param media_type: The kind of media the item is.
    :param seek_position: The position the item starts at.
    """
    item = SingleItemRig(
        make_tone(12), duration=12, media_type=media_type, seek_position=seek_position
    )
    # a stream without a length gets none made up for this player
    item.player.requires_content_length = False
    await item.decode()
    return item


def _source_opens(episode: SingleItemRig, opens: Callable[[], Awaitable[None]]) -> AsyncMock:
    """
    Let the source of an episode open when its audio is asked for, and return that call.

    :param episode: The rig of the episode.
    :param opens: What its source does while it opens.
    """

    async def _open(*_args: Any, **_kwargs: Any) -> AudioBuffer:
        await opens()
        return episode.buffer

    opened = episode.ctrl.audio.get_audio_buffer = AsyncMock(side_effect=_open)
    return opened


def _is_stream(resp: web.StreamResponse) -> bool:
    """Return whether a response is a stream without a length, which answers no part."""
    return (
        resp.status == 200
        and resp.content_length is None
        and resp.headers["Accept-Ranges"] == "none"
    )


@pytest.mark.usefixtures("passthrough_encoder")
@EPISODE_AND_BOOK
async def test_an_episode_and_an_audiobook_are_fetched_as_a_file(media_type: MediaType) -> None:
    """A podcast episode and an audiobook have a length and answer a request for a part."""
    item = await _item(media_type)
    url = f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}.wav"

    assert item.ctrl.stream_url_serves_as_file(url)
    whole, body = await item.fetch()
    part, rest = await item.fetch(f"bytes={HEADER_SIZE + 3 * BYTES_PER_SECOND}-")

    size = HEADER_SIZE + len(item.pcm)
    assert whole.status == 200
    assert whole.content_length == len(body) == size
    assert whole.headers["Accept-Ranges"] == "bytes"
    assert body[HEADER_SIZE:] == item.pcm
    assert part.status == 206
    assert (
        part.headers["Content-Range"]
        == f"bytes {HEADER_SIZE + 3 * BYTES_PER_SECOND}-{size - 1}/{size}"
    )
    assert rest == item.pcm[3 * BYTES_PER_SECOND :]


@pytest.mark.usefixtures("passthrough_encoder")
@EPISODE_AND_BOOK
async def test_a_resumed_item_is_a_file_of_what_is_left_of_it(media_type: MediaType) -> None:
    """An episode or a book that goes on where it was left is a file from that position."""
    item = await _item(media_type, seek_position=5)
    rest = item.pcm[5 * BYTES_PER_SECOND :]

    whole, body = await item.fetch()
    part, tail = await item.fetch(f"bytes={HEADER_SIZE + 2 * BYTES_PER_SECOND}-")

    assert whole.content_length == HEADER_SIZE + len(rest)
    assert body[HEADER_SIZE:] == rest
    assert part.status == 206
    assert tail == rest[2 * BYTES_PER_SECOND :]


@pytest.mark.parametrize(
    "change",
    [
        lambda item: item.queue_item.extra_attributes.update(playback_speed=1.5),
        lambda item: setattr(item.queue_item, "duration", None),
        lambda item: setattr(item.queue_item.streamdetails, "allow_seek", False),
    ],
    ids=["playback-speed", "no-duration", "not-seekable"],
)
@EPISODE_AND_BOOK
async def test_what_stays_a_stream_without_a_length(media_type: MediaType, change: Any) -> None:
    """A changed playback speed, no duration and a source that cannot seek keep the stream."""
    item = await _item(media_type)
    change(item)

    resp, _ = await item.fetch(method="HEAD")

    assert _is_stream(resp)
    assert not item.ctrl.serves_as_file(item.player, item.queue_item, ContentType.WAV)


async def test_an_audiobook_whose_wav_file_would_pass_4_gib_stays_a_stream() -> None:
    """A WAV header cannot hold more than 4 GiB, so a longer book has no file in WAV."""
    book = SingleItemRig(b"", duration=LONG_BOOK_SECONDS, media_type=MediaType.AUDIOBOOK)
    book.player.requires_content_length = False

    resp, _ = await book.fetch(method="HEAD")

    assert _is_stream(resp)
    assert not book.ctrl.serves_as_file(book.player, book.queue_item, ContentType.WAV)


async def test_an_audiobook_of_many_hours_is_a_file_in_mp3() -> None:
    """An MP3 file has no header that limits its size."""
    book = SingleItemRig(
        b"", duration=LONG_BOOK_SECONDS, media_type=MediaType.AUDIOBOOK, output_format=MP3_44K
    )

    resp, _ = await book.fetch(method="HEAD")

    assert resp.headers["Accept-Ranges"] == "bytes"
    # a second more than listed, for a source that was not read out yet
    assert resp.content_length == pytest.approx((LONG_BOOK_SECONDS + 1) * 40000, abs=2000)


@pytest.mark.usefixtures("passthrough_encoder")
@EPISODE_AND_BOOK
async def test_a_duration_that_arrives_while_an_item_plays_keeps_its_stream(
    media_type: MediaType,
) -> None:
    """What a request for its audio got stands until the queue plays in a new session."""
    item = await _item(media_type)
    item.queue_item.duration = None
    # the stream without a length is not what these tests are about
    item.ctrl.audio.get_queue_item_stream.side_effect = None
    item.ctrl.audio.get_queue_item_stream.return_value = _no_audio()
    first, _ = await item.fetch()

    item.queue_item.duration = 12
    second, _ = await item.fetch(method="HEAD")

    assert _is_stream(first)
    assert _is_stream(second)
    assert not item.ctrl.serves_as_file(item.player, item.queue_item, ContentType.WAV)
    item.queue_data.session_id = "sess2"
    assert item.ctrl.serves_as_file(item.player, item.queue_item, ContentType.WAV)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_file_stays_a_file_when_its_item_changes_while_it_plays() -> None:
    """A change that would make a new item a stream leaves the file a player is fetching."""
    item = await _item(MediaType.AUDIOBOOK)
    await item.fetch(wanted=KIB_16)

    item.queue_item.extra_attributes["playback_speed"] = 1.5
    part, _ = await item.fetch(f"bytes={HEADER_SIZE + 3 * BYTES_PER_SECOND}-")

    assert part.status == 206


@pytest.mark.parametrize(
    "change",
    [
        lambda item: require_complete_files(item, gapless=True, crossfade=True),
        lambda item: set_repeat(item, RepeatMode.ONE, crossfade=True),
    ],
    ids=["complete-files-with-crossfade", "repeat-one-with-crossfade"],
)
@EPISODE_AND_BOOK
async def test_an_item_that_never_mixes_keeps_its_file_in_a_queue_with_crossfade(
    media_type: MediaType, change: Any
) -> None:
    """Only a track fades into the next item, so crossfade costs an episode or book no file."""
    item = await _item(media_type)
    change(item)

    assert item.ctrl.serves_as_file(item.player, item.queue_item, ContentType.WAV)
    track = await _item(MediaType.TRACK)
    change(track)
    assert not track.ctrl.serves_as_file(track.player, track.queue_item, ContentType.WAV)


def test_a_player_is_told_beforehand_that_an_episode_that_is_up_next_is_a_file() -> None:
    """The request for its audio waits for its source, so the answer before counts on a length."""
    episode = SingleItemRig(make_tone(12), duration=12, media_type=MediaType.PODCAST_EPISODE)
    episode.player.output_codec_for.return_value = ContentType.MP3
    url = f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}"

    assert episode.ctrl.stream_url_serves_as_file(f"{url}.wav")
    assert episode.ctrl.stream_url_serves_as_file(f"{url}.mp3")
    # asked without a codec, as for the item of a window a speaker holds of its queue
    assert episode.ctrl.serves_as_file(episode.player, episode.queue_item)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_the_first_fetch_of_an_episode_waits_for_its_source() -> None:
    """An episode that is fetched before its source is open is a file once it told its length."""
    episode = SingleItemRig(make_tone(12), duration=8, media_type=MediaType.PODCAST_EPISODE)

    async def _tells_its_length() -> None:
        # a moment after the request, with more audio than the feed lists
        await asyncio.sleep(0.05)
        episode.queue_item.streamdetails.duration = 12  # type: ignore[union-attr]
        episode.buffer.source_length_read = True
        await episode.decode()

    opened = _source_opens(episode, _tells_its_length)

    resp, body = await episode.fetch()

    opened.assert_awaited_once()
    assert opened.await_args_list[0].kwargs["seek_position_ms"] == 0
    assert resp.status == 200
    assert resp.content_length == len(body) == HEADER_SIZE + len(episode.pcm)
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert body[HEADER_SIZE:] == episode.pcm
    assert episode.ctrl.serves_as_file(episode.player, episode.queue_item, ContentType.WAV)


@pytest.mark.usefixtures("passthrough_encoder", "virtual_clock")
async def test_the_wait_ends_once_the_source_told_its_length() -> None:
    """The answer does not wait for the audio the buffer of the source still has to take in."""
    episode = SingleItemRig(make_tone(12), duration=12, media_type=MediaType.PODCAST_EPISODE)
    request, download = episode.request()
    answered = asyncio.Event()

    def _encode_the_answer(*args: Any, **kwargs: Any) -> Any:
        answered.set()
        return episode._item_stream(*args, **kwargs)

    episode.ctrl.audio.get_queue_item_stream.side_effect = _encode_the_answer

    async def _tells_its_length_ahead_of_its_audio() -> None:
        episode.buffer.source_length_read = True
        await answered.wait()
        await episode.decode()

    opened = _source_opens(episode, _tells_its_length_ahead_of_its_audio)

    # far within the wait a source gets that tells nothing
    async with asyncio.timeout(1):
        resp = await StreamsController.serve_queue_item_stream(episode.ctrl, request)

    opened.assert_awaited_once()
    assert resp.headers["Accept-Ranges"] == "bytes"
    # a second more than listed, for a source that was not read out when it was answered
    assert resp.content_length == HEADER_SIZE + 13 * BYTES_PER_SECOND
    assert bytes(download.body)[HEADER_SIZE:] == episode.pcm


@pytest.mark.usefixtures("passthrough_encoder")
async def test_an_episode_stays_a_stream_when_its_source_takes_too_long() -> None:
    """The wait is short, and what the request then got stands while the episode plays."""
    episode = SingleItemRig(make_tone(12), duration=12, media_type=MediaType.PODCAST_EPISODE)
    episode.player.requires_content_length = False
    episode.ctrl.audio.get_queue_item_stream.side_effect = None
    episode.ctrl.audio.get_queue_item_stream.return_value = _no_audio()
    in_time = asyncio.Event()

    async def _tells_its_length_late() -> None:
        await in_time.wait()
        episode.buffer.source_length_read = True
        await episode.decode()

    opened = _source_opens(episode, _tells_its_length_late)

    with patch("music_assistant.controllers.streams.controller.SOURCE_LENGTH_WAIT", 0.05):
        first, _ = await episode.fetch()
    in_time.set()
    await asyncio.sleep(0.05)
    again, _ = await episode.fetch(method="HEAD")

    opened.assert_awaited_once()
    assert _is_stream(first)
    # the source went on opening, for the stream the request got
    assert episode.buffer.eof
    assert _is_stream(again)
    assert not episode.ctrl.serves_as_file(episode.player, episode.queue_item, ContentType.WAV)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_player_that_hangs_up_during_the_wait_leaves_nothing_behind() -> None:
    """A request that is left while it waits ends without audio, and the episode is a file."""
    episode = SingleItemRig(make_tone(12), duration=12, media_type=MediaType.PODCAST_EPISODE)
    request, download = episode.request()

    async def _tells_its_length_to_nobody() -> None:
        download.hang_up()
        episode.buffer.source_length_read = True
        await episode.decode()

    opened = _source_opens(episode, _tells_its_length_to_nobody)

    await StreamsController.serve_queue_item_stream(episode.ctrl, request)

    assert not opened.await_args_list[0].kwargs["consumer_connected"]()
    assert download.body == b""
    assert episode.encodes == 0
    assert episode.ctrl._queue_stream_requests._open_item_streams == {}
    assert episode.ctrl._active_output_streams == 0
    assert not episode.file.readers
    episode.ctrl.audio.claim_item.return_value.assert_called_once_with()
    # the player asks again and gets its file, without another wait
    resp, body = await episode.fetch()
    opened.assert_awaited_once()
    assert resp.content_length == len(body) == HEADER_SIZE + len(episode.pcm)


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize(
    "media_type",
    [MediaType.PODCAST_EPISODE, MediaType.AUDIOBOOK, MediaType.TRACK],
    ids=["episode", "audiobook", "track"],
)
async def test_a_fetch_of_an_item_whose_source_is_open_is_answered_at_once(
    media_type: MediaType,
) -> None:
    """Nothing waits for a source that told its length already."""
    item = await _item(media_type)

    resp, body = await item.fetch()

    item.ctrl.audio.get_audio_buffer.assert_not_awaited()
    assert resp.content_length == len(body) == HEADER_SIZE + len(item.pcm)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_fetch_of_an_episode_whose_source_has_no_length_to_tell_does_not_wait() -> None:
    """A source that is open and told no length keeps its episode a stream, at once."""
    episode = SingleItemRig(make_tone(12), duration=12, media_type=MediaType.PODCAST_EPISODE)
    episode.player.requires_content_length = False
    episode.ctrl.audio.get_queue_item_stream.side_effect = None
    episode.ctrl.audio.get_queue_item_stream.return_value = _no_audio()
    await episode.decode(finished=False)

    resp, _ = await episode.fetch()

    episode.ctrl.audio.get_audio_buffer.assert_not_awaited()
    assert _is_stream(resp)


@pytest.mark.usefixtures("passthrough_encoder")
@pytest.mark.parametrize(
    "media_type", [MediaType.AUDIOBOOK, MediaType.TRACK], ids=["audiobook", "track"]
)
async def test_only_an_episode_waits_for_its_source(media_type: MediaType) -> None:
    """An audiobook and a track are a file by the duration they list, open source or not."""
    item = SingleItemRig(make_tone(12), duration=12, media_type=media_type)
    item.ctrl.audio.get_queue_item_stream.side_effect = None
    item.ctrl.audio.get_queue_item_stream.return_value = _no_audio()

    resp, _ = await item.fetch()

    item.ctrl.audio.get_audio_buffer.assert_not_awaited()
    assert resp.headers["Accept-Ranges"] == "bytes"
    assert resp.content_length == HEADER_SIZE + 13 * BYTES_PER_SECOND


@pytest.mark.usefixtures("passthrough_encoder")
async def test_an_episode_declares_the_length_its_source_has_over_the_listed_one() -> None:
    """An episode with more audio than its feed lists is not cut off at the listed duration."""
    episode = SingleItemRig(make_tone(12), duration=8, media_type=MediaType.PODCAST_EPISODE)
    # what the stream of the item took from its source, in whole seconds for an estimate
    episode.queue_item.streamdetails.duration = 12  # type: ignore[union-attr]
    episode.buffer.source_length_read = True
    await episode.decode(finished=False)

    head, _ = await episode.fetch(method="HEAD")
    await episode.buffer._set_eof()
    _, body = await episode.fetch()

    assert head.content_length == HEADER_SIZE + 13 * BYTES_PER_SECOND
    assert body[HEADER_SIZE:] == episode.pcm


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_seek_on_the_player_in_a_book_of_several_parts() -> None:
    """A part of the file is read from the part of the book that holds its position."""
    book = await _item(MediaType.AUDIOBOOK)
    parts = [
        MultiPartPath(path="/books/part1.mp3", duration=5),
        MultiPartPath(path="/books/part2.mp3", duration=7),
    ]
    book.queue_item.streamdetails.path = parts  # type: ignore[union-attr]

    whole, _ = await book.fetch(method="HEAD")
    part, body = await book.fetch(f"bytes={HEADER_SIZE + 8 * BYTES_PER_SECOND}-", wanted=KIB_16)

    # the book is one file, as long as its parts together
    assert whole.content_length == HEADER_SIZE + (5 + 7) * BYTES_PER_SECOND
    assert part.status == 206
    assert body == book.pcm[8 * BYTES_PER_SECOND :][:KIB_16]
    # the audio is asked a second before the part, which the source finds in the second part
    position_ms = book.ctrl.audio.get_queue_item_stream.call_args.kwargs["seek_position_ms"]
    assert position_ms == 7000
    assert get_parts_from_position(parts, position_ms // 1000) == (parts[1:], 2)


@pytest.mark.parametrize(
    ("tells", "served_as_file"),
    [
        (lambda _episode: None, False),
        (lambda episode: setattr(episode.buffer, "source_length_read", True), True),
        (lambda episode: setattr(episode.buffer, "source_duration", 12.4), True),
    ],
    ids=["no-length", "a-length-ffmpeg-read", "a-length-of-its-own"],
)
async def test_an_episode_whose_source_tells_no_length_stays_a_stream(
    tells: Any, served_as_file: bool
) -> None:
    """An episode is a file once its source told how long its audio is, in whatever way."""
    episode = SingleItemRig(make_tone(12), duration=12, media_type=MediaType.PODCAST_EPISODE)
    await episode.decode(finished=False)
    tells(episode)

    assert (
        episode.ctrl.serves_as_file(episode.player, episode.queue_item, ContentType.WAV)
        is served_as_file
    )


async def test_an_episode_that_was_read_to_its_end_is_a_file() -> None:
    """The audio of an episode that was decoded to its end is as long as it is."""
    episode = SingleItemRig(make_tone(12), duration=12, media_type=MediaType.PODCAST_EPISODE)
    await episode.decode()

    assert episode.ctrl.serves_as_file(episode.player, episode.queue_item, ContentType.WAV)


@pytest.mark.parametrize(
    ("hours", "served_as_file"), [(6, True), (7, False)], ids=["six-hours", "seven-hours"]
)
def test_a_player_is_told_beforehand_that_a_long_audiobook_in_wav_is_no_file(
    hours: int, served_as_file: bool
) -> None:
    """What a player hears of an item before it asks for it knows the size a WAV file can have."""
    book = SingleItemRig(b"", duration=hours * 3600, media_type=MediaType.AUDIOBOOK)
    url = f"{BASE_URL}/single/{SESSION_ID}/{QUEUE_ID}/{ITEM_ID}/{PLAYER_ID}"

    assert book.ctrl.stream_url_serves_as_file(f"{url}.wav") is served_as_file
    assert book.ctrl.stream_url_serves_as_file(f"{url}.mp3")


@pytest.mark.parametrize(
    ("hours", "served_as_file"), [(4, True), (5, False)], ids=["four-hours", "five-hours"]
)
def test_an_item_that_is_not_loaded_yet_is_sized_in_the_largest_format_of_its_player(
    hours: int, served_as_file: bool
) -> None:
    """Before its stream details are loaded an item may come in any format its player takes."""
    book = SingleItemRig(b"", duration=hours * 3600, media_type=MediaType.AUDIOBOOK)
    book.queue_item.media_item = MagicMock(media_type=MediaType.AUDIOBOOK)
    book.queue_item.streamdetails = None
    # 4 GiB of WAV is a little over four hours at 48 kHz in 24 bit
    book.player.get_supported_sample_rates.return_value = [(44100, 16), (48000, 24)]

    assert book.ctrl.serves_as_file(book.player, book.queue_item, ContentType.WAV) is served_as_file
    assert book.ctrl.serves_as_file(book.player, book.queue_item, ContentType.MP3)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_request_in_a_format_its_file_cannot_hold_gets_the_stream() -> None:
    """The format a request is answered in decides, whatever was expected beforehand."""
    sent_in = AudioFormat(content_type=ContentType.WAV, sample_rate=48000, bit_depth=24)
    book = SingleItemRig(
        b"", duration=6 * 3600, media_type=MediaType.AUDIOBOOK, output_format=sent_in
    )
    book.player.requires_content_length = False
    # six hours fit in a WAV file at 44.1 kHz in 16 bit, the format that was expected
    book.ctrl.audio.item_output_format.return_value = WAV_16
    book.ctrl.audio.get_queue_item_stream.side_effect = None
    book.ctrl.audio.get_queue_item_stream.return_value = _no_audio()

    assert book.ctrl.serves_as_file(book.player, book.queue_item, ContentType.WAV)
    resp, _ = await book.fetch()

    assert _is_stream(resp)
    assert not book.ctrl.serves_as_file(book.player, book.queue_item, ContentType.WAV)


@pytest.mark.usefixtures("passthrough_encoder")
async def test_a_probe_does_not_settle_how_an_item_goes_out() -> None:
    """A player that only asks about an episode before its source is open still gets its file."""
    episode = SingleItemRig(make_tone(12), duration=12, media_type=MediaType.PODCAST_EPISODE)
    episode.player.requires_content_length = False
    probe, _ = await episode.fetch(method="HEAD")

    await episode.decode()
    resp, body = await episode.fetch()

    assert _is_stream(probe)
    assert resp.status == 200
    assert resp.content_length == len(body) == HEADER_SIZE + len(episode.pcm)
    assert resp.headers["Accept-Ranges"] == "bytes"


@pytest.mark.usefixtures("passthrough_encoder")
async def test_an_item_that_is_fetched_in_another_codec_gets_a_file_in_that_codec() -> None:
    """A url names the codec of its file, also when the item was fetched in another one before."""
    book = await _item(MediaType.AUDIOBOOK)
    as_wav, _ = await book.fetch(wanted=KIB_16)

    # a url by position that was made for another item, or before this item was loaded
    book.fmt = "mp3"
    book.ctrl.audio.get_output_format.return_value = MP3_44K
    as_mp3, _ = await book.fetch(method="HEAD")

    assert as_wav.content_length == HEADER_SIZE + len(book.pcm)
    assert as_mp3.headers["Content-Type"].startswith("audio/mpeg")
    assert as_mp3.content_length == FileStream(PCM_16, MP3_44K, 12 * 44100, 60).size


async def _no_audio() -> Any:
    """Yield nothing."""
    nothing: tuple[bytes, ...] = ()
    for chunk in nothing:
        yield chunk
