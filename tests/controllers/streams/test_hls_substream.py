"""Tests for HLS master playlist selection on the streams controller."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from types import TracebackType
from typing import Any, Self, cast
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import AudioError, InvalidDataError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails
from yarl import URL

from music_assistant.controllers.metadata.radio import RadioArtworkMixin
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.radio import RadioStreams

_LOGGER = logging.getLogger(__name__)

MASTER_PLAYLIST = (
    "#EXTM3U\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=64000,CODECS="mp4a.40.2"\n'
    "https://radio.example.com/low.m3u8\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=320000,CODECS="mp4a.40.2"\n'
    "https://radio.example.com/high.m3u8\n"
)


class _FakeResponse:
    """Stand-in for the aiohttp response of a master playlist fetch."""

    def __init__(self, raw_data: bytes, charset: str | None, real_url: str) -> None:
        self._raw_data = raw_data
        self.charset = charset
        self.real_url = URL(real_url)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        return None

    def raise_for_status(self) -> None:
        """Accept the response as a successful one."""

    async def read(self) -> bytes:
        return self._raw_data


def _serving_mass(raw_data: bytes, charset: str | None, real_url: str) -> MagicMock:
    """Return a server whose HTTP session serves the given playlist."""
    mass = MagicMock()
    mass.http_session_no_ssl.get = MagicMock(
        return_value=_FakeResponse(raw_data, charset, real_url)
    )
    return mass


def _streams_audio(raw_data: bytes, charset: str | None, real_url: str) -> StreamsAudio:
    """Build a streams audio controller whose HTTP session serves the given playlist."""
    return StreamsAudio(_serving_mass(raw_data, charset, real_url))


class TestGetHlsSubstream:
    """get_hls_substream picks the best child playlist of an HLS master playlist."""

    @pytest.mark.asyncio
    async def test_unknown_charset_falls_back_to_detection(self) -> None:
        """
        A charset the remote server made up must not break substream selection.

        Stations do send names Python has no codec for, which decode() answers with a
        LookupError that no caller on this path catches.
        """
        controller = _streams_audio(
            MASTER_PLAYLIST.encode(),
            charset="utf8mb4",
            real_url="https://radio.example.com/master.m3u8",
        )
        substream = await controller.get_hls_substream("https://radio.example.com/master.m3u8")
        assert substream.path == "https://radio.example.com/high.m3u8"

    @pytest.mark.asyncio
    async def test_undecodable_byte_degrades_instead_of_raising(self) -> None:
        """One bad byte costs a character, not the whole stream."""
        raw_data = MASTER_PLAYLIST.encode().replace(b"#EXTM3U", b"#EXTM3U\n#\xff")
        controller = _streams_audio(
            raw_data, charset="utf-8", real_url="https://radio.example.com/master.m3u8"
        )
        substream = await controller.get_hls_substream("https://radio.example.com/master.m3u8")
        assert substream.path == "https://radio.example.com/high.m3u8"

    @pytest.mark.asyncio
    async def test_resolves_root_relative_child(self) -> None:
        """Root-relative child playlists should resolve against the master URL origin."""
        playlist = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=128000\n"
            "/music/:/transcode/session/children/stream.m3u8?X-Plex-Token=token\n"
        )
        controller = _streams_audio(
            playlist.encode(),
            charset="utf-8",
            real_url="http://plex.local:32400/music/:/transcode/universal/start.m3u8?path=%2Flibrary%2F1",
        )

        substream = await controller.get_hls_substream(
            "http://plex.local:32400/music/:/transcode/universal/start.m3u8?path=%2Flibrary%2F1"
        )

        assert (
            substream.path
            == "http://plex.local:32400/music/:/transcode/session/children/stream.m3u8?"
            "X-Plex-Token=token"
        )

    @pytest.mark.asyncio
    async def test_resolves_directory_relative_child(self) -> None:
        """Directory-relative child playlists should resolve against the master URL."""
        playlist = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128000\nchildren/stream.m3u8\n"
        controller = _streams_audio(
            playlist.encode(), charset="utf-8", real_url="http://media.local/live/master.m3u8"
        )

        substream = await controller.get_hls_substream("http://media.local/live/master.m3u8")

        assert substream.path == "http://media.local/live/children/stream.m3u8"

    @pytest.mark.asyncio
    async def test_url_forward_with_differing_real_url(self) -> None:
        """Differing real_url parameters is respected for the created substream path in relative paths."""
        raw_data = MASTER_PLAYLIST.encode().replace(b"https://radio.example.com", b"")
        controller = _streams_audio(
            raw_data, charset="utf-8", real_url="https://forwarded.example.com/master.m3u8"
        )
        substream = await controller.get_hls_substream("https://radio.example.com/master.m3u8")
        assert substream.path == "https://forwarded.example.com/high.m3u8"

    @pytest.mark.asyncio
    async def test_substream_without_a_stream_scheme_is_refused(self) -> None:
        """A child playlist that is not a stream URL is never handed on to be played."""
        playlist = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128000\nfile:/data/live.m3u8\n"
        controller = _streams_audio(
            playlist.encode(), charset="utf-8", real_url="https://radio.example.com/master.m3u8"
        )

        with pytest.raises(InvalidDataError):
            await controller.get_hls_substream("https://radio.example.com/master.m3u8")


def _playlist(durations: list[float], titles: list[str] | None = None) -> str:
    """Return a media playlist with the given segment durations and titles."""
    names = titles or [""] * len(durations)
    entries = "".join(
        f'#EXTINF:{duration},title="{name}"\nseg.aac\n'
        for duration, name in zip(durations, names, strict=True)
    )
    return f"#EXTM3U\n#EXT-X-TARGETDURATION:{int(max(durations, default=0))}\n{entries}"


class TestHlsRadioStart:
    """An HLS radio stream starts behind live by time, from the real segment durations."""

    @staticmethod
    async def _start(playlist: str) -> tuple[int, float | None]:
        radio = RadioStreams(
            _serving_mass(playlist.encode(), None, "https://radio.example.com/a.m3u8"), _LOGGER
        )
        return await radio.get_hls_radio_start("https://radio.example.com/a")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("durations", "segments", "seconds"),
        [
            ([4.0] * 20, 6, 24.0),
            ([6.0] * 20, 4, 24.0),
            ([10.0] * 20, 3, 30.0),
            ([16.0] * 20, 3, 48.0),
            ([2.5] * 20, 10, 25.0),
            ([10.0, 10.0, 10.0, 2.0, 2.0, 2.0], 5, 26.0),
        ],
        ids=["4s", "6s", "10s", "16s", "2.5s", "mixed"],
    )
    async def test_start_covers_the_seconds_with_the_real_durations(
        self, durations: list[float], segments: int, seconds: float
    ) -> None:
        """Short segments start further back, and long ones stay at the default of ffmpeg."""
        assert await self._start(_playlist(durations)) == (segments, seconds)

    @pytest.mark.asyncio
    async def test_segments_just_under_four_seconds_start_six_back(self) -> None:
        """ARD stations use 3.98933 s segments, a seventh one would only add delay."""
        segments, seconds = await self._start(_playlist([3.98933] * 20))

        assert segments == 6
        assert seconds == pytest.approx(23.93598)

    @pytest.mark.asyncio
    async def test_a_short_playlist_starts_at_its_first_segment(self) -> None:
        """The start can't be further back than what the playlist holds."""
        assert await self._start(_playlist([4.0, 4.0])) == (2, 8.0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "playlist",
        ["#EXTM3U\n#EXT-X-TARGETDURATION:4\n", _playlist([0.0, 0.0, 0.0, 0.0, 0.0])],
        ids=["no-segments", "no-durations"],
    )
    async def test_a_playlist_without_durations_keeps_the_default_start(
        self, playlist: str
    ) -> None:
        """Without usable durations the start stays where it always was."""
        assert await self._start(playlist) == (3, None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [aiohttp.ClientError(), TimeoutError()])
    async def test_a_failed_request_does_not_stop_the_stream(self, error: Exception) -> None:
        """The playlist is only a hint, the stream starts without it."""
        radio = RadioStreams(_serving_mass(b"", None, "https://radio.example.com/a.m3u8"), _LOGGER)
        http_session: Any = radio.mass.http_session_no_ssl
        http_session.get = MagicMock(side_effect=error)

        assert await radio.get_hls_radio_start("https://radio.example.com/a") == (
            3,
            None,
        )


class _FakeTextResponse(_FakeResponse):
    """A response that also answers the text of the playlist."""

    async def text(self) -> str:
        return self._raw_data.decode()


class TestHlsRadioTitle:
    """The title comes from the segment that plays now, not from the newest one."""

    @staticmethod
    async def _title(playlist: str, data: dict[str, Any]) -> str | None:
        radio = RadioStreams(MagicMock(), _LOGGER)
        response = _FakeTextResponse(playlist.encode(), None, "https://a.example")
        http_session: Any = radio.mass.http_session_no_ssl
        http_session.get = MagicMock(return_value=response)
        radio._update_radio_stream_metadata = MagicMock()  # type: ignore[method-assign]
        details = MagicMock(
            data={"hls_media_playlist_url": "https://a.example", **data}, stream_title=None
        )
        await radio._update_hls_radio_metadata(details, 0)
        return cast("str | None", details.stream_title)

    @pytest.mark.asyncio
    async def test_title_matches_how_far_the_stream_started_behind_live(self) -> None:
        """A stream that started 12 seconds back plays the third newest of 4 second segments."""
        playlist = _playlist([4.0] * 5, ["A", "B", "C", "D", "E"])

        assert await self._title(playlist, {"hls_start_seconds": 12.0}) == "C"

    @pytest.mark.asyncio
    async def test_title_follows_a_playlist_that_grew_after_the_start(self) -> None:
        """A stream that started on 2 segments stays 8 seconds behind, not at the oldest title."""
        playlist = _playlist([4.0] * 6, ["A", "B", "C", "D", "E", "F"])

        assert await self._title(playlist, {"hls_start_seconds": 8.0}) == "E"

    @pytest.mark.asyncio
    async def test_title_uses_the_real_durations(self) -> None:
        """With unequal segments the position counts in seconds, not in segments."""
        playlist = _playlist([10.0, 10.0, 10.0, 2.0, 2.0, 2.0], ["A", "B", "C", "D", "E", "F"])

        assert await self._title(playlist, {"hls_start_seconds": 26.0}) == "B"

    @pytest.mark.asyncio
    async def test_a_short_playlist_uses_its_oldest_title(self) -> None:
        """A start further back than the playlist holds uses what is there."""
        playlist = _playlist([4.0, 4.0], ["A", "B"])

        assert await self._title(playlist, {"hls_start_seconds": 24.0}) == "A"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("data", [{}, {"hls_start_seconds": None}], ids=["unset", "unknown"])
    async def test_title_without_a_known_start_is_the_newest(self, data: dict[str, Any]) -> None:
        """Without a known start the newest title is the only one to go by."""
        assert await self._title(_playlist([4.0, 4.0], ["A", "B"]), data) == "B"

    @pytest.mark.asyncio
    async def test_title_and_artist_are_decoded(self) -> None:
        """Entity-encoded EXTINF fields reach the player metadata decoded."""
        radio = RadioStreams(MagicMock(), _LOGGER)
        playlist = '#EXTM3U\n#EXTINF:4,title="I&apos;m Losing You",artist="John Lennon"\nseg.aac\n'
        response = _FakeTextResponse(playlist.encode(), None, "https://a.example")
        http_session: Any = radio.mass.http_session_no_ssl
        http_session.get = MagicMock(return_value=response)
        update = MagicMock()
        radio._update_radio_stream_metadata = update  # type: ignore[method-assign]
        details = MagicMock(data={"hls_media_playlist_url": "https://a.example"}, stream_title=None)

        await radio._update_hls_radio_metadata(details, 0)

        assert details.stream_title == "John Lennon - I'm Losing You"
        assert update.call_args.kwargs["title"] == "I'm Losing You"
        assert update.call_args.kwargs["artist"] == "John Lennon"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("artist", "title"),
        [("Squier, Billy", "Rock Me Tonite"), ("Queen", "Bohemian Rhapsody (Official Video)")],
    )
    async def test_a_repeated_title_is_applied_once(self, artist: str, title: str) -> None:
        """Polls that find the title of the poll before apply it once, also when shown tidied."""
        radio = RadioStreams(MagicMock(), _LOGGER)
        mass: Any = radio.mass
        mass.metadata.normalize_radio_artist_name.side_effect = (
            RadioArtworkMixin.normalize_radio_artist_name
        )
        mass.metadata.get_radio_stream_station_image.return_value = None
        details = StreamDetails(
            item_id="radio1",
            provider="test",
            audio_format=AudioFormat(content_type=ContentType.AAC),
            media_type=MediaType.RADIO,
            stream_type=StreamType.HLS,
            path="https://a.example/master.m3u8",
            data={"hls_media_playlist_url": "https://a.example"},
            queue_id="queue1",
        )

        for poll_artist, poll_title in [(artist, title)] * 3 + [("Daft Punk", "One More Time")]:
            playlist = f'#EXTM3U\n#EXTINF:4,title="{poll_title}",artist="{poll_artist}"\nseg.aac\n'
            mass.http_session_no_ssl.get = MagicMock(
                return_value=_FakeTextResponse(playlist.encode(), None, "https://a.example")
            )
            await radio._update_hls_radio_metadata(details, 0)

        assert mass.player_queues.signal_update.call_count == 2
        assert mass.call_later.call_count == 2


class TestHlsRadioBackup:
    """A radio station plays the equal backup of its variant while that one answers 404."""

    MASTER = "https://radio.example.com/master.m3u8"
    MAIN = "https://radio.example.com/main.m3u8"
    BACKUP = "https://radio.example.com/backup.m3u8"

    INFO = '#EXT-X-STREAM-INF:BANDWIDTH=324857,CODECS="mp4a.40.2"\n'

    def _audio(
        self, playlists: dict[str, str], backup_entry: str = f"{INFO}backup.m3u8", info: str = INFO
    ) -> StreamsAudio:
        """Return a controller for a station with these media playlists, others answer 404."""
        master = f"#EXTM3U\n{info}main.m3u8\n{backup_entry}\n"

        def _get(url: URL | str, **_kwargs: Any) -> _FakeResponse:
            playlist = master if str(url) == self.MASTER else playlists.get(str(url))
            if playlist is None:
                raise aiohttp.ClientResponseError(MagicMock(), (), status=404)
            return _FakeResponse(playlist.encode(), "utf-8", str(url))

        mass = MagicMock()
        mass.http_session_no_ssl.get = _get
        return StreamsAudio(mass)

    def _details(self) -> StreamDetails:
        return StreamDetails(
            item_id="radio1",
            provider="test",
            audio_format=AudioFormat(content_type=ContentType.AAC),
            media_type=MediaType.RADIO,
            stream_type=StreamType.HLS,
            path=self.MASTER,
        )

    @pytest.mark.asyncio
    async def test_backup_plays_when_the_main_playlist_is_missing(self) -> None:
        """The backup plays from its own start, and the title is read from it."""
        audio = self._audio({self.BACKUP: _playlist([6.0] * 8)})
        details = self._details()

        path, _, args = await audio._resolve_media_stream_source(details, 0, [])

        assert path == self.BACKUP
        assert args[args.index("-live_start_index") + 1] == "-4"
        assert details.data == {"hls_start_seconds": 24.0, "hls_media_playlist_url": self.BACKUP}

    @pytest.mark.asyncio
    async def test_main_playlist_plays_when_it_answers(self) -> None:
        """A backup is left alone while the main playlist is there."""
        audio = self._audio({self.MAIN: _playlist([4.0] * 8), self.BACKUP: _playlist([6.0] * 8)})

        path, _, _ = await audio._resolve_media_stream_source(self._details(), 0, [])

        assert path == self.MAIN

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("info", "backup_entry"),
        [
            (INFO, "#EXT-X-STREAM-INF:BANDWIDTH=96000\nbackup.m3u8"),
            ("", "backup.m3u8"),
            (INFO, f"{INFO}file:/data/live.m3u8"),
        ],
        ids=["other-quality", "no-stream-info", "unsupported-scheme"],
    )
    async def test_without_an_equal_backup_the_main_playlist_plays(
        self, info: str, backup_entry: str
    ) -> None:
        """Without an equal backup ffmpeg gets to try the missing main playlist."""
        others = dict.fromkeys([self.BACKUP, "file:/data/live.m3u8"], _playlist([6.0] * 8))
        audio = self._audio(others, backup_entry, info)

        path, _, args = await audio._resolve_media_stream_source(self._details(), 0, [])

        assert path == self.MAIN
        assert args[args.index("-live_start_index") + 1] == "-3"

    @pytest.mark.asyncio
    async def test_every_restart_tries_the_main_playlist_first(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A restart during an outage plays the backup, one after it the main playlist again."""
        playlists = {self.MAIN: _playlist([4.0] * 8), self.BACKUP: _playlist([6.0] * 8)}
        audio = self._audio(playlists)
        provider = cast("MagicMock", audio.mass).get_provider.return_value
        provider.get_stream_details = AsyncMock(side_effect=lambda *_args: self._details())
        monkeypatch.setattr(audio._radio, "resolve_radio_stream_details", AsyncMock())
        monkeypatch.setattr("music_assistant.controllers.streams.audio.RADIO_RESTART_DELAY", 0)

        async def _failing_run(details: StreamDetails, *_args: Any) -> AsyncGenerator[bytes]:
            path, _, _ = await audio._resolve_media_stream_source(details, 0, [])
            yield str(path).encode()
            raise AudioError("Lost stream")

        monkeypatch.setattr(audio, "_get_media_stream", _failing_run)
        details = self._details()
        stream = audio.get_media_stream(details, AudioFormat(content_type=ContentType.PCM_S16LE))

        assert await anext(stream) == self.MAIN.encode()
        main_playlist = playlists.pop(self.MAIN)
        assert await anext(stream) == self.BACKUP.encode()
        playlists[self.MAIN] = main_playlist
        assert await anext(stream) == self.MAIN.encode()
        assert details.data is not None
        assert details.data["hls_media_playlist_url"] == self.MAIN
        await stream.aclose()
