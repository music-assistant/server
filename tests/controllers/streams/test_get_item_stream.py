"""
Tests for the audio of one media item outside a queue (StreamsController.get_item_stream).

The streams run over real music providers, each with one stream slot, so what a source hands
over and when it is opened, refused and closed is real. Only ffmpeg is left out: the audio of
the source passes through as it is.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import (
    ContentType,
    MediaType,
    ProviderSharing,
    ProviderType,
    StreamType,
)
from music_assistant_models.errors import AudioError, InvalidDataError, MediaNotFoundError
from music_assistant_models.media_items import (
    Audiobook,
    AudioFormat,
    AudioSource,
    ItemMapping,
    PodcastEpisode,
    ProviderMapping,
    Radio,
    Track,
)
from music_assistant_models.streamdetails import StreamDetails

import music_assistant.controllers.streams.audio as audio_mod
import music_assistant.models.music_provider as music_provider_mod
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.constants import (
    BUFFER_SIZE_MAP,
    CONF_STREAM_SOURCE_MODE,
    CONF_UPGRADE_BELOW_QUALITY,
    DSD_BUFFER_MAX_BYTES,
    STREAM_SLOT_WAIT_TIMEOUT,
    BufferSize,
)
from music_assistant.controllers.streams.controller import StreamsController
from music_assistant.controllers.streams.stream_sources import StreamSourceMode, UpgradeQuality
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)
from music_assistant.helpers.provider_access import visible_provider
from music_assistant.models.music_provider import MusicProvider, ProviderStreamLimitError
from tests.common import set_music_source_access, virtual_loop_clock

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

# 16000 bytes per second
PCM_FORMAT = AudioFormat(
    content_type=ContentType.PCM_S16LE, sample_rate=8000, bit_depth=16, channels=1
)
ITEM_ID = "item-1"
URI = f"tidal--listener://track/{ITEM_ID}"

# who a queue plays for, and who makes the request
LISTENER = User(user_id="listener", username="listener", role=UserRole.USER)
REQUESTER = User(user_id="requester", username="requester", role=UserRole.USER)
QUEUE_ID = "queue-of-the-listener"
ANONYMOUS_QUEUE_ID = "queue-of-nobody"

# an account of each of the two that nobody else may use, and one of the whole home
LISTENER_TIDAL = "tidal--listener"
REQUESTER_QOBUZ = "qobuz--requester"
HOME_DEEZER = "deezer--home"
PRIVATE_ACCOUNTS = {
    LISTENER_TIDAL: ProviderAccess(owner=LISTENER.user_id, sharing=ProviderSharing.PRIVATE),
    REQUESTER_QOBUZ: ProviderAccess(owner=REQUESTER.user_id, sharing=ProviderSharing.PRIVATE),
}


class _PassThroughFFMpeg:
    """FFMpeg test double that hands on the audio of its source as it is."""

    def __init__(
        self, *, audio_input: AsyncGenerator[bytes], input_format: AudioFormat, **_kwargs: Any
    ) -> None:
        self.audio_input = audio_input
        self.input_format = input_format
        self.parsed_duration: float | None = None
        self.duration_estimated = False
        self.returncode: int | None = None
        self.log_history: list[str] = []
        self.proc = MagicMock(pid=1234)
        self.stdin_feeder_exception: Exception | None = None

    async def start(self) -> None:
        """Start nothing: the audio comes from `iter_chunked`."""

    async def iter_chunked(self, _chunk_size: int) -> AsyncGenerator[bytes]:
        try:
            async for chunk in self.audio_input:
                yield chunk
        except Exception as err:  # noqa: BLE001 - records any source failure like the real feeder
            self.stdin_feeder_exception = err

    async def wait_with_timeout(self, _timeout: float) -> None:
        self.returncode = 0

    async def close(self) -> None:
        await self.audio_input.aclose()

    async def kill(self) -> None:
        self.returncode = -9
        await self.audio_input.aclose()


class _Source(MusicProvider):
    """A music source with one stream slot, which can fail in every way a source can."""

    def __init__(self, instance_id: str) -> None:
        """
        Initialize a source that delivers three seconds of audio for any item.

        :param instance_id: The instance id, which starts with the domain of its service.
        """
        manifest = MagicMock(domain=instance_id.split("--", maxsplit=1)[0], type=ProviderType.MUSIC)
        config = MagicMock(instance_id=instance_id)
        config.name = instance_id
        config.get_value.return_value = "GLOBAL"
        super().__init__(MagicMock(), manifest, config)
        self.available = True
        self.seconds = 3
        # whether it hands its audio over at playback speed
        self.is_realtime = False
        self.duration: float | None = 180
        self.allow_seek = True
        # raised for the stream details of an item, and once the seconds are delivered
        self.details_error: Exception | None = None
        self.audio_error: Exception | None = None
        # a device outside Music Assistant that plays the account
        self.plays_on: str | None = None
        # what happened: the items asked for, where each stream started, the streams open now
        # and the plays reported
        self.requested: list[str] = []
        self.started_at: list[int] = []
        self.open_streams = 0
        self.reported_plays = 0

    @property
    def max_concurrent_streams(self) -> int:
        """Return one stream slot."""
        return 1

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return the details of a stream that this source delivers itself."""
        self.requested.append(item_id)
        if self.details_error is not None:
            raise self.details_error
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=PCM_FORMAT,
            media_type=media_type,
            stream_type=StreamType.CUSTOM,
            duration=self.duration,
            can_seek=True,
            allow_seek=self.allow_seek,
        )

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """Yield the audio second by second, each marked with this source and its position."""
        self.started_at.append(seek_position)
        self.open_streams += 1
        try:
            for second in range(seek_position, self.seconds):
                if self.is_realtime:
                    await asyncio.sleep(1)
                marker = f"{self.instance_id}@{second}".encode()
                yield marker.ljust(PCM_FORMAT.pcm_sample_size, b"\x00")
            if self.audio_error is not None:
                raise self.audio_error
        finally:
            self.open_streams -= 1

    async def playing_elsewhere(self, alternative_available: bool) -> str | None:
        """Keep the account on its device as long as another source can play the item."""
        return self.plays_on if alternative_available else None

    async def on_stream_started(self, streamdetails: StreamDetails) -> None:
        """Count a play that is reported."""
        self.reported_plays += 1

    async def on_streamed(self, streamdetails: StreamDetails) -> None:
        """Count a play that is reported."""
        self.reported_plays += 1


@pytest.fixture(autouse=True)
def no_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pass the audio of a source through as it is."""
    monkeypatch.setattr(audio_mod, "FFMpeg", _PassThroughFFMpeg)


def _controller(
    *sources: _Source,
    access: dict[str, ProviderAccess] | None = None,
    upgrade_below: UpgradeQuality = UpgradeQuality.OFF,
) -> StreamsController:
    """
    Build a streams controller over the given music sources.

    :param sources: The loaded music sources.
    :param access: Who may use a source, by its instance id; any other is of the whole home.
    :param upgrade_below: The quality below which a copy gives way to a better one.
    """
    providers = {source.instance_id: source for source in sources}
    queues = {
        QUEUE_ID: SimpleNamespace(userid=LISTENER.user_id),
        ANONYMOUS_QUEUE_ID: SimpleNamespace(userid=None),
    }
    users = {user.user_id: user for user in (LISTENER, REQUESTER)}
    settings = {
        CONF_STREAM_SOURCE_MODE: StreamSourceMode.BEST_QUALITY,
        CONF_UPGRADE_BELOW_QUALITY: upgrade_below,
    }
    mass = MagicMock(loop=asyncio.get_running_loop(), providers=list(sources))
    mass.get_provider.side_effect = lambda instance, **_kwargs: providers.get(instance)
    mass.player_queues.queue_data_or_none.side_effect = queues.get
    mass.webserver.auth.get_user = AsyncMock(side_effect=users.get)
    mass.streams.get_config_value.side_effect = lambda key, **_kwargs: settings[key]
    mass.config.get_raw_core_config_value.return_value = BufferSize.MINIMAL
    set_music_source_access(
        mass, {instance_id: (access or {}).get(instance_id) for instance_id in providers}
    )
    controller = StreamsController.__new__(StreamsController)
    controller.mass = mass
    controller.audio = StreamsAudio(mass)
    return controller


def _mapping(
    instance_id: str, content_type: ContentType = ContentType.FLAC, channels: int = 2
) -> ProviderMapping:
    """Build the mapping of the item on a source, in the best quality by default."""
    return ProviderMapping(
        item_id=ITEM_ID,
        provider_domain=instance_id.split("--", maxsplit=1)[0],
        provider_instance=instance_id,
        audio_format=AudioFormat(content_type=content_type, channels=channels),
    )


def _track(*mappings: ProviderMapping, duration: float = 180) -> Track:
    """Build a library track with the given mappings."""
    return Track(
        item_id="1",
        provider="library",
        name="Song",
        duration=duration,
        provider_mappings=set(mappings),
    )


async def _played(stream: AsyncGenerator[bytes]) -> list[str]:
    """Read a stream to its end and return the source and the second each chunk came from."""
    return [chunk.rstrip(b"\x00").decode() async for chunk in stream]


def _from(instance_id: str, seconds: int = 3, start: int = 0) -> list[str]:
    """Return what `_played` gives for audio of one source only."""
    return [f"{instance_id}@{second}" for second in range(start, seconds)]


def _holds_slot(source: _Source) -> bool:
    """Return whether a source is open, which goes with its stream slot."""
    assert source.has_available_stream_slot == (source.open_streams == 0)
    return source.open_streams > 0


async def test_the_mappings_of_the_item_decide_where_it_comes_from() -> None:
    """The best copy the item has is streamed, and a copy of the item can name an exact one."""
    controller = _controller(_Source(LISTENER_TIDAL), _Source(HOME_DEEZER))
    flac, mp3 = _mapping(LISTENER_TIDAL), _mapping(HOME_DEEZER, ContentType.MP3)
    track = _track(flac, mp3)

    assert await _played(controller.get_item_stream(track, PCM_FORMAT)) == _from(LISTENER_TIDAL)
    only_mp3 = replace(track, provider_mappings={mp3})
    assert await _played(controller.get_item_stream(only_mp3, PCM_FORMAT)) == _from(HOME_DEEZER)
    # no other copy of the item is searched for
    assert cast("MagicMock", controller.mass.music).method_calls == []


@pytest.mark.parametrize(
    ("queue_id", "request_user", "source"),
    [
        (QUEUE_ID, REQUESTER, LISTENER_TIDAL),
        (None, REQUESTER, REQUESTER_QOBUZ),
        # what a task of the server itself runs as (system_auth_context)
        (None, None, HOME_DEEZER),
        (ANONYMOUS_QUEUE_ID, REQUESTER, HOME_DEEZER),
    ],
    ids=["user of the queue", "user of the request", "no user", "queue without a user"],
)
async def test_the_audio_comes_from_the_sources_of_its_user(
    queue_id: str | None, request_user: User | None, source: str
) -> None:
    """The user of the queue counts, else the one of the request, else what everyone may use."""
    controller = _controller(
        _Source(LISTENER_TIDAL),
        _Source(REQUESTER_QOBUZ),
        _Source(HOME_DEEZER),
        access=PRIVATE_ACCOUNTS,
    )
    # the private copies are the better ones, so only the rules keep them from anyone else
    track = _track(
        _mapping(LISTENER_TIDAL),
        _mapping(REQUESTER_QOBUZ),
        _mapping(HOME_DEEZER, ContentType.MP3),
    )

    with user_auth_context(request_user):
        stream = controller.get_item_stream(track, PCM_FORMAT, queue_id=queue_id)

    # read after the request, as by a task that outlives it
    assert await _played(stream) == _from(source)


@pytest.mark.parametrize(
    ("queue_id", "request_user", "sources"),
    [
        (QUEUE_ID, REQUESTER, [LISTENER_TIDAL, HOME_DEEZER]),
        (None, REQUESTER, [REQUESTER_QOBUZ, HOME_DEEZER]),
        (None, None, [HOME_DEEZER]),
    ],
    ids=["user of the queue", "user of the request", "no user"],
)
async def test_a_uri_is_looked_up_on_the_sources_of_its_user(
    queue_id: str | None, request_user: User | None, sources: list[str]
) -> None:
    """An item given by its uri is not fetched through an account its audio may not come from."""
    controller = _controller(
        _Source(LISTENER_TIDAL),
        _Source(REQUESTER_QOBUZ),
        _Source(HOME_DEEZER),
        access=PRIVATE_ACCOUNTS,
    )
    within_reach: list[str] = []

    async def _get_item_by_uri(uri: str) -> Track:
        assert uri == URI
        within_reach.extend(
            instance_id
            for instance_id in (LISTENER_TIDAL, REQUESTER_QOBUZ, HOME_DEEZER)
            if visible_provider(controller.mass, instance_id, get_current_user(), strict=True)
        )
        return _track(_mapping(HOME_DEEZER))

    cast("MagicMock", controller.mass).music.get_item_by_uri = _get_item_by_uri
    with user_auth_context(request_user):
        stream = controller.get_item_stream(URI, PCM_FORMAT, queue_id=queue_id)
        assert await _played(stream) == _from(HOME_DEEZER)
        assert get_current_user() is request_user

    assert within_reach == sources


@pytest.mark.parametrize("by_uri", [False, True], ids=["item", "uri"])
@pytest.mark.parametrize("item_cls", [Radio, AudioSource], ids=["radio station", "live source"])
async def test_an_item_without_an_end_is_refused(
    item_cls: type[Radio | AudioSource], by_uri: bool
) -> None:
    """A radio station and a live source are refused before their source is asked for anything."""
    controller = _controller(source := _Source(HOME_DEEZER))
    item = item_cls(
        item_id=ITEM_ID,
        provider=HOME_DEEZER,
        name="Endless",
        provider_mappings={_mapping(HOME_DEEZER)},
    )
    cast("MagicMock", controller.mass).music.get_item_by_uri = AsyncMock(return_value=item)

    stream = controller.get_item_stream(URI if by_uri else cast("Any", item), PCM_FORMAT)
    with pytest.raises(InvalidDataError, match=item_cls.__name__):
        await _played(stream)

    assert source.requested == []


async def test_only_pcm_is_delivered() -> None:
    """A format that can not be paced is refused before the source is asked for anything."""
    controller = _controller(source := _Source(HOME_DEEZER))
    flac = AudioFormat(content_type=ContentType.FLAC)

    with pytest.raises(InvalidDataError, match="flac"):
        await _played(controller.get_item_stream(_track(_mapping(HOME_DEEZER)), flac))

    assert source.requested == []


@pytest.mark.parametrize("mapped", [True, False], ids=["source of another user", "no source"])
async def test_an_item_without_a_usable_source_is_not_found(mapped: bool) -> None:
    """An item nothing can be streamed from for this user is reported as not available."""
    controller = _controller(source := _Source(LISTENER_TIDAL), access=PRIVATE_ACCOUNTS)
    track = _track(*[_mapping(LISTENER_TIDAL)] if mapped else [])

    with user_auth_context(REQUESTER), pytest.raises(MediaNotFoundError) as err:
        await _played(controller.get_item_stream(track, PCM_FORMAT))

    assert err.value.translation_key == "media_not_available_for_user"
    assert source.requested == []


@pytest.mark.parametrize("ending", ["read to its end", "closed", "cancelled", "broken off"])
async def test_the_source_is_closed_however_the_stream_ends(ending: str) -> None:
    """A source with more audio than is read ahead is open until then, on its stream slot."""
    controller = _controller(source := _Source(HOME_DEEZER))
    source.seconds = BUFFER_SIZE_MAP[BufferSize.MINIMAL] + 10
    if ending == "broken off":
        source.audio_error = AudioError("the source broke off")
    stream = controller.get_item_stream(_track(_mapping(HOME_DEEZER)), PCM_FORMAT)
    assert not _holds_slot(source)
    reading = asyncio.Event()

    async def _read_on() -> None:
        async with aclosing(stream):
            async for _ in stream:
                reading.set()
                if ending == "cancelled":
                    await asyncio.Event().wait()

    with virtual_loop_clock():
        await anext(stream)
        await asyncio.sleep(60)
        assert _holds_slot(source)
        if ending == "closed":
            await stream.aclose()
        elif ending == "cancelled":
            reader = asyncio.create_task(_read_on())
            await reading.wait()
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader
        elif ending == "broken off":
            with pytest.raises(AudioError, match="the source broke off"):
                await _read_on()
        else:
            await _read_on()

    assert not _holds_slot(source)


async def test_a_source_that_is_read_ahead_gives_its_slot_back() -> None:
    """The only stream of a source is there for another player while an item plays out."""
    controller = _controller(source := _Source(HOME_DEEZER))
    source.seconds = BUFFER_SIZE_MAP[BufferSize.MINIMAL]
    track = _track(_mapping(HOME_DEEZER))
    everything = _from(HOME_DEEZER, source.seconds)

    with virtual_loop_clock():
        async with aclosing(controller.get_item_stream(track, PCM_FORMAT)) as stream:
            first = await anext(stream)
            await asyncio.sleep(1)
            assert not _holds_slot(source)
            assert await _played(controller.get_item_stream(track, PCM_FORMAT)) == everything
            assert [first.rstrip(b"\x00").decode(), *await _played(stream)] == everything


async def test_surround_audio_is_read_ahead_within_the_memory_of_a_queue_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Audio of more than two channels is read ahead by its size, not only by its length."""
    controller = _controller(source := _Source(HOME_DEEZER))
    source.seconds = 10
    surround = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=8000, channels=6)
    monkeypatch.setitem(DSD_BUFFER_MAX_BYTES, BufferSize.MINIMAL, 3 * surround.pcm_sample_size)

    with virtual_loop_clock():
        track = _track(_mapping(HOME_DEEZER, channels=6))
        async with aclosing(controller.get_item_stream(track, surround)) as stream:
            await anext(stream)
            await asyncio.sleep(1)
            assert _holds_slot(source)


async def test_the_slot_kept_for_a_queue_is_there_for_its_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The slot a source keeps for the queue serves the audio for that queue and no other."""
    monkeypatch.setattr(music_provider_mod, "STREAM_SLOT_RESERVATION", 60)
    controller = _controller(source := _Source(HOME_DEEZER))
    track = _track(_mapping(HOME_DEEZER))
    async with source.acquire_stream_slot(0, queue_id=QUEUE_ID, reserve=lambda: True):
        pass
    assert source.stream_slot_reservations == (QUEUE_ID,)

    with virtual_loop_clock():
        with pytest.raises(ProviderStreamLimitError):
            await _played(controller.get_item_stream(track, PCM_FORMAT))
        with pytest.raises(ProviderStreamLimitError):
            await _played(
                controller.get_item_stream(track, PCM_FORMAT, queue_id=ANONYMOUS_QUEUE_ID)
            )
        stream = controller.get_item_stream(track, PCM_FORMAT, queue_id=QUEUE_ID)
        assert await _played(stream) == _from(HOME_DEEZER)


@pytest.mark.parametrize(
    "failure",
    [
        {"details_error": MediaNotFoundError("gone from the catalogue")},
        {"details_error": AudioError("no subscription")},
        {"details_error": TimeoutError()},
        {"seconds": 0, "audio_error": AudioError("can not be opened")},
        {"seconds": 0},
        {"plays_on": "a phone"},
    ],
    ids=["item gone", "refused", "no answer", "not opened", "no audio", "plays elsewhere"],
)
async def test_the_next_source_is_tried_until_there_is_audio(failure: dict[str, Any]) -> None:
    """A source that fails before its first audio gives way to the next best one."""
    failing, other = _Source(LISTENER_TIDAL), _Source(HOME_DEEZER)
    vars(failing).update(failure)
    controller = _controller(failing, other)
    track = _track(_mapping(LISTENER_TIDAL), _mapping(HOME_DEEZER, ContentType.MP3))

    assert await _played(controller.get_item_stream(track, PCM_FORMAT)) == _from(HOME_DEEZER)

    # the better copy was the first one tried
    assert failing.requested == [ITEM_ID]
    assert not _holds_slot(failing)


async def test_a_source_without_a_free_slot_gives_way_after_its_wait() -> None:
    """A source whose only stream is in use is waited for as long as for a queue."""
    busy, other = _Source(LISTENER_TIDAL), _Source(HOME_DEEZER)
    controller = _controller(busy, other)
    track = _track(_mapping(LISTENER_TIDAL), _mapping(HOME_DEEZER, ContentType.MP3))
    loop = asyncio.get_running_loop()

    with virtual_loop_clock():
        async with busy.acquire_stream_slot(None):
            started = loop.time()
            stream = controller.get_item_stream(track, PCM_FORMAT)
            assert await _played(stream) == _from(HOME_DEEZER)
            assert loop.time() - started == pytest.approx(STREAM_SLOT_WAIT_TIMEOUT)

    assert busy.started_at == []


async def test_a_source_that_plays_elsewhere_is_used_when_nothing_else_is_left() -> None:
    """The provider is told when no other source can play, so it may take its account over."""
    source = _Source(HOME_DEEZER)
    source.plays_on = "a phone"
    controller = _controller(source)

    stream = controller.get_item_stream(_track(_mapping(HOME_DEEZER)), PCM_FORMAT)
    assert await _played(stream) == _from(HOME_DEEZER)


async def test_a_source_that_breaks_off_is_not_replaced() -> None:
    """After the first audio an error ends the stream, and no other source takes over."""
    failing, other = _Source(LISTENER_TIDAL), _Source(HOME_DEEZER)
    failing.seconds = 1
    failing.audio_error = AudioError("the source broke off")
    controller = _controller(failing, other)
    track = _track(_mapping(LISTENER_TIDAL), _mapping(HOME_DEEZER, ContentType.MP3))

    stream = controller.get_item_stream(track, PCM_FORMAT)
    assert (await anext(stream)).startswith(LISTENER_TIDAL.encode())
    with pytest.raises(AudioError, match="the source broke off"):
        await anext(stream)

    assert other.requested == []


@pytest.mark.parametrize(
    ("first", "last", "message"),
    [
        (AudioError("no subscription"), AudioError("too many devices"), "too many devices"),
        # an item that is gone tells less than why the other source did not play it
        (AudioError("no subscription"), MediaNotFoundError("gone"), "no subscription"),
        (MediaNotFoundError("gone"), TimeoutError("no answer"), "no answer"),
    ],
)
async def test_the_last_useful_error_is_raised_when_every_source_fails(
    first: Exception, last: Exception, message: str
) -> None:
    """The caller learns why the item could not be streamed, as an error of the server."""
    best, other = _Source(LISTENER_TIDAL), _Source(HOME_DEEZER)
    best.details_error, other.details_error = first, last
    controller = _controller(best, other)
    track = _track(_mapping(LISTENER_TIDAL), _mapping(HOME_DEEZER, ContentType.MP3))

    with pytest.raises(AudioError, match=message):
        await _played(controller.get_item_stream(track, PCM_FORMAT))

    assert (best.requested, other.requested) == ([ITEM_ID], [ITEM_ID])


@pytest.mark.parametrize("duration", [180, None], ids=["source tells its length", "item does"])
async def test_the_stream_starts_at_the_requested_position(duration: float | None) -> None:
    """The position reaches the source, also when only the item tells how long it is."""
    source = _Source(HOME_DEEZER)
    source.duration = duration
    controller = _controller(source)

    stream = controller.get_item_stream(_track(_mapping(HOME_DEEZER)), PCM_FORMAT, seek_position=1)
    assert await _played(stream) == _from(HOME_DEEZER, start=1)
    assert source.started_at == [1]


@pytest.mark.parametrize("limitation", [{"allow_seek": False}, {"duration": None}])
async def test_a_source_that_only_plays_from_the_start_gives_way(
    limitation: dict[str, Any],
) -> None:
    """The start of an item is never handed out for a position further on."""
    limited, other = _Source(LISTENER_TIDAL), _Source(HOME_DEEZER)
    vars(limited).update(limitation)
    controller = _controller(limited, other)
    track = _track(_mapping(LISTENER_TIDAL), _mapping(HOME_DEEZER, ContentType.MP3), duration=0)

    stream = controller.get_item_stream(track, PCM_FORMAT, seek_position=1)
    assert await _played(stream) == _from(HOME_DEEZER, start=1)

    only_limited = replace(track, provider_mappings={_mapping(LISTENER_TIDAL)})
    with pytest.raises(AudioError, match="from its start"):
        await _played(controller.get_item_stream(only_limited, PCM_FORMAT, seek_position=1))
    assert limited.started_at == []


@pytest.mark.parametrize(("channels", "source"), [(2, LISTENER_TIDAL), (6, HOME_DEEZER)])
async def test_the_copy_fits_the_channels_of_the_format(channels: int, source: str) -> None:
    """A format with more than two channels gets the surround copy, any other the stereo one."""
    controller = _controller(_Source(LISTENER_TIDAL), _Source(HOME_DEEZER))
    track = _track(_mapping(LISTENER_TIDAL), _mapping(HOME_DEEZER, ContentType.MP3, channels=6))
    pcm_format = AudioFormat(
        content_type=ContentType.PCM_S16LE, sample_rate=8000, channels=channels
    )

    assert await _played(controller.get_item_stream(track, pcm_format)) == _from(source)


@pytest.mark.parametrize(
    ("media_type", "source"),
    [
        (MediaType.TRACK, HOME_DEEZER),
        (MediaType.AUDIOBOOK, LISTENER_TIDAL),
        (MediaType.PODCAST_EPISODE, LISTENER_TIDAL),
    ],
)
async def test_only_a_track_gives_way_to_a_better_copy(media_type: MediaType, source: str) -> None:
    """The setting for the lowest quality applies to music, not to spoken word."""
    controller = _controller(
        _Source(LISTENER_TIDAL),
        _Source(HOME_DEEZER),
        access=PRIVATE_ACCOUNTS,
        upgrade_below=UpgradeQuality.LOSSLESS,
    )
    base: dict[str, Any] = {
        "item_id": "1",
        "provider": "library",
        "name": "Item",
        # the account of the listener comes first, below the wanted quality
        "provider_mappings": {
            _mapping(LISTENER_TIDAL, ContentType.MP3),
            _mapping(HOME_DEEZER),
        },
    }
    podcast = ItemMapping(
        media_type=MediaType.PODCAST, item_id="2", provider="library", name="Podcast"
    )
    items: dict[MediaType, Track | Audiobook | PodcastEpisode] = {
        MediaType.TRACK: Track(**base),
        MediaType.AUDIOBOOK: Audiobook(**base),
        MediaType.PODCAST_EPISODE: PodcastEpisode(**base, position=1, podcast=podcast),
    }

    stream = controller.get_item_stream(items[media_type], PCM_FORMAT, queue_id=QUEUE_ID)
    assert await _played(stream) == _from(source)


async def test_the_audio_goes_out_at_playback_speed_after_a_head_start() -> None:
    """A minute comes at once, the rest as it plays, and a late reader makes up at twice that."""
    source = _Source(HOME_DEEZER)
    source.seconds = 100
    controller = _controller(source)
    loop = asyncio.get_running_loop()
    received: list[float] = []

    with virtual_loop_clock():
        started = loop.time()
        async for _ in controller.get_item_stream(_track(_mapping(HOME_DEEZER)), PCM_FORMAT):
            received.append(loop.time() - started)
            if len(received) == 80:
                await asyncio.sleep(10)

    assert received[60] == 0
    assert received[61:80] == pytest.approx(range(1, 20))
    # ten seconds behind after the reader's stall: half a second for each second of audio
    assert received[80:98] == pytest.approx([29 + 0.5 * second for second in range(18)])
    assert received[98:] == pytest.approx([38, 39])


async def test_the_audio_of_a_slow_source_is_handed_on_as_it_comes() -> None:
    """A source that delivers at playback speed is not waited for to read it ahead."""
    controller = _controller(source := _Source(HOME_DEEZER))
    source.is_realtime = True
    source.seconds = 10
    loop = asyncio.get_running_loop()

    with virtual_loop_clock():
        started = loop.time()
        stream = controller.get_item_stream(_track(_mapping(HOME_DEEZER)), PCM_FORMAT)
        received = [loop.time() - started async for _ in stream]

    assert received == pytest.approx(range(1, 11))


async def test_it_is_no_play_and_leaves_the_queue_alone() -> None:
    """The source hears of no play, and the queue is only asked who it plays for."""
    controller = _controller(source := _Source(HOME_DEEZER))
    track = _track(_mapping(HOME_DEEZER))

    stream = controller.get_item_stream(track, PCM_FORMAT, queue_id=QUEUE_ID)
    assert await _played(stream) == _from(HOME_DEEZER)

    assert source.reported_plays == 0
    mass = cast("MagicMock", controller.mass)
    assert [call[0] for call in mass.player_queues.method_calls] == ["queue_data_or_none"]
    assert mass.create_task.call_count == 0
