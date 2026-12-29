"""
Reading a radio station: the stream its url points to, its audio and the titles it sends.

Resolves the url of a station to the stream it plays and its stream type, and reads the ICY,
legacy Shoutcast and chained Ogg streams of a station with the titles they carry. For an HLS
station it picks the variant and where it starts, and polls the titles. ffmpeg reads an HLS
and a plain HTTP station itself.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp import ClientConnectorSSLError, ClientResponseError, ClientTimeout
from music_assistant_models.enums import MediaType, StreamType
from music_assistant_models.errors import (
    AudioError,
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    ProviderUnavailableError,
    RetriesExhausted,
)
from music_assistant_models.streamdetails import StreamMetadata

from music_assistant.constants import RADIO_STREAM_READ_TIMEOUT, VERBOSE_LOG_LEVEL
from music_assistant.controllers.streams.constants import (
    CACHE_CATEGORY_RESOLVED_RADIO_URL,
    CACHE_PROVIDER,
    HLS_RADIO_LIVE_START_SECONDS,
    HLS_RADIO_MIN_START_SEGMENTS,
    ICY_PLACEHOLDER_IMAGE_URLS,
    STREAMDETAILS_HLS_START_SECONDS_KEY,
    STREAMDETAILS_HLS_VARIANT_KEY,
    STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY,
    STREAMDETAILS_STATION_TITLE_KEY,
)
from music_assistant.controllers.streams.errors import RadioStreamRefusedError
from music_assistant.controllers.streams.inband_titles import record_inband_title
from music_assistant.helpers import ssl as ssl_util
from music_assistant.helpers.aiohttp_client import encoded_request_url
from music_assistant.helpers.audio import HTTP_HEADERS, HTTP_HEADERS_ICY, parse_extinf_metadata
from music_assistant.helpers.playlists import (
    HLS_CONTENT_TYPES,
    PLAYLIST_CONTENT_TYPES,
    PLAYLIST_READ_TIMEOUT,
    IsHLSPlaylist,
    PlaylistItem,
    parse_m3u,
    parse_playlist_data,
    read_playlist_body,
)
from music_assistant.helpers.uri import BUILTIN_URL_SCHEMES
from music_assistant.helpers.util import (
    clean_stream_title,
    detect_charset,
    parse_station_stream_title,
    parse_title_and_version,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.streamdetails import MultiPartPath, StreamDetails

    from music_assistant.mass import MusicAssistant

# Terminal errors get_icy_radio_stream raises once a single mirror is exhausted; the
# multi-mirror reader treats these as the signal to fail over to the next URL.
RADIO_MIRROR_FAILOVER_ERRORS = (
    RadioStreamRefusedError,
    MediaNotFoundError,
    ProviderUnavailableError,
    RetriesExhausted,
    InvalidDataError,
)

HLS_RADIO_PLAYLIST_TIMEOUT = 10
_EXTINF_DURATION = re.compile(r"^#EXTINF:\s*(\d+(?:\.\d+)?)", re.MULTILINE)


class RadioStreams:
    """The reading of radio stations: the stream a url points to, its audio and its titles."""

    def __init__(self, mass: MusicAssistant, logger: logging.Logger) -> None:
        """
        Initialize the radio streams.

        :param mass: The MusicAssistant instance.
        :param logger: The logger to log the radio streams to.
        """
        self.mass = mass
        self.logger = logger

    async def resolve_radio_stream(self, url: str) -> tuple[str, StreamType]:  # noqa: PLR0915
        """
        Resolve a streaming radio URL.

        Unwraps playlists and determines stream type (ICY, HLS, SHOUTCAST, IN_BAND, HTTP).

        :param url: Radio stream URL to resolve
        """
        if cache := await self.mass.cache.get(
            key=url, provider=CACHE_PROVIDER, category=CACHE_CATEGORY_RESOLVED_RADIO_URL
        ):
            if TYPE_CHECKING:
                cache = cast("tuple[str, str]", cache)
            return (cache[0], StreamType(cache[1]))

        stream_type = StreamType.HTTP
        # give a slow station as long to answer here as its stream gets when it plays
        timeout = ClientTimeout(total=None, connect=10, sock_read=RADIO_STREAM_READ_TIMEOUT)
        playlist_data: bytes | None = None
        playlist_charset: str | None = None

        try:
            async with self._connect_radio_stream(
                url, headers=HTTP_HEADERS_ICY, allow_redirects=True, timeout=timeout
            ) as resp:
                headers = resp.headers
                resp.raise_for_status()
                if not resp.headers:
                    raise InvalidDataError("no headers found")
                # media types are case insensitive, the comparisons below are all lower case
                content_type = headers.get("content-type", "").lower()
                # a server declaring HLS settles it: a media playlist is free to carry none
                # of the tags the parser recognises an HLS playlist by
                is_hls = any(hls_type in content_type for hls_type in HLS_CONTENT_TYPES)
                if not is_hls and (
                    url.endswith((".m3u", ".m3u8", ".pls"))
                    or ".m3u?" in url
                    or ".m3u8?" in url
                    or ".pls?" in url
                    or any(
                        playlist_type in content_type for playlist_type in PLAYLIST_CONTENT_TYPES
                    )
                ):
                    # take the playlist from this very response: a separate request would
                    # go out with another user agent and stricter TLS than the rest of the
                    # radio paths, so a host could answer it differently
                    try:
                        # the probe has no total timeout, so bound the body on its own:
                        # a server trickling bytes would otherwise stall resolving for hours
                        async with asyncio.timeout(PLAYLIST_READ_TIMEOUT):
                            playlist_data = await read_playlist_body(resp.content)
                    except aiohttp.ClientError as err:
                        # the endpoint answered as a playlist, so a truncated body is a bad
                        # playlist - not a reason to fall back to streaming the URL directly
                        raise InvalidDataError(f"Error while fetching playlist {url}") from err
                    playlist_charset = resp.charset

            if headers.get("icy-metaint") is not None:
                stream_type = StreamType.ICY
            elif is_hls:
                stream_type = StreamType.HLS
            elif content_type in ("application/ogg", "audio/ogg"):
                # Ogg streams (Opus/Vorbis) have in-band metadata via Vorbis comments
                stream_type = StreamType.IN_BAND

            if playlist_data is not None:
                try:
                    substreams = await parse_playlist_data(url, playlist_data, playlist_charset)
                    if not any(x for x in substreams if x.length):
                        for line in substreams:
                            if not (line.is_url and _is_stream_url(line.path)):
                                continue
                            return await self.resolve_radio_stream(line.path)
                        raise InvalidDataError("No content found in playlist")
                except IsHLSPlaylist:
                    stream_type = StreamType.HLS

        except TimeoutError as err:
            self.logger.warning("Timeout while parsing radio URL %s", url)
            raise InvalidDataError(f"Timeout connecting to {url}") from err

        except aiohttp.ClientResponseError as err:
            if err.status == 404:
                raise MediaNotFoundError(f"Radio stream not found: {url}") from err
            if err.status == 403:
                raise RadioStreamRefusedError(url, f"{err.status} {err.message}".strip()) from err
            if err.status >= 500:
                raise InvalidDataError(
                    f"Radio stream server error (HTTP {err.status}): {url}"
                ) from err
            if err.status == 400:
                # 400 errors might be from legacy Shoutcast servers
                return await self._handle_client_error_for_radio_stream(url, err, stream_type)
            raise InvalidDataError(f"HTTP error {err.status} from {url}") from err

        except aiohttp.ClientError as err:
            return await self._handle_client_error_for_radio_stream(url, err, stream_type)

        return await self._cache_radio_result(url, stream_type)

    async def get_icy_radio_stream(
        self, url: str, streamdetails: StreamDetails
    ) -> AsyncGenerator[bytes]:
        """
        Stream radio audio with ICY metadata support, reconnecting on disconnect.

        Requires icy-metaint header support. Stream type should be validated
        by resolve_radio_stream() before calling this function.

        :param url: Radio stream URL
        :param streamdetails: StreamDetails to update with metadata
        """
        self.logger.debug("Start streaming radio with ICY metadata from url %s", url)
        timeout = ClientTimeout(total=None, connect=30, sock_read=RADIO_STREAM_READ_TIMEOUT)
        # Budget for *consecutive* reconnects that delivered no audio. A connection
        # that actually streamed data resets it, so a healthy long-running stream can
        # reconnect indefinitely while a dead/looping one bails out instead of spinning.
        failed_reconnects = 0
        max_failed_reconnects = 25

        while True:
            streamed_data = False
            try:
                async with self._connect_radio_stream(
                    url, allow_redirects=True, headers=HTTP_HEADERS_ICY, timeout=timeout
                ) as resp:
                    # surface a non-200 (e.g. on reconnect) as a ClientResponseError so the
                    # terminal/HTTP handling below applies instead of failing on the header
                    resp.raise_for_status()
                    meta_int_str = resp.headers.get("icy-metaint")
                    if not meta_int_str:
                        raise InvalidDataError(f"No icy-metaint header for radio stream: {url}")
                    try:
                        meta_int = int(meta_int_str)
                    except ValueError as err:
                        raise InvalidDataError(
                            f"Invalid icy-metaint value for radio stream: {url}"
                        ) from err
                    if meta_int <= 0:
                        raise InvalidDataError(f"Invalid icy-metaint value for radio stream: {url}")
                    # readexactly raises IncompleteReadError when the server closes the
                    # connection mid-frame; that (and the network errors below) drops us
                    # out to the reconnect handler so a live stream survives the blip.
                    while True:
                        chunk = await resp.content.readexactly(meta_int)
                        streamed_data = True
                        yield chunk
                        meta_byte = await resp.content.readexactly(1)
                        if meta_byte == b"\x00":
                            continue
                        meta_length = ord(meta_byte) * 16
                        meta_data = await resp.content.readexactly(meta_length)
                        self._parse_icy_metadata(meta_data, streamdetails)
            except asyncio.CancelledError:
                self.logger.debug("ICY radio stream cancelled for %s", url)
                raise
            except aiohttp.ClientResponseError as err:
                if err.status == 404:
                    raise MediaNotFoundError(f"Radio stream not found: {url}") from err
                if err.status == 403:
                    raise RadioStreamRefusedError(
                        url, f"{err.status} {err.message}".strip()
                    ) from err
                raise ProviderUnavailableError(
                    f"Radio stream returned HTTP {err.status}: {err}"
                ) from err
            except (
                asyncio.IncompleteReadError,
                aiohttp.ClientConnectionError,
                aiohttp.ClientPayloadError,
            ) as err:
                if streamed_data:
                    # a healthy session that dropped - reconnect without spending budget
                    failed_reconnects = 0
                    self.logger.debug("ICY radio stream dropped, reconnecting: %s", err)
                else:
                    failed_reconnects += 1
                    if failed_reconnects > max_failed_reconnects:
                        raise RetriesExhausted(
                            f"ICY radio stream failed after {max_failed_reconnects} "
                            f"reconnects without data: {err}"
                        ) from err
                    self.logger.warning(
                        "ICY radio stream reconnect produced no data (%d/%d): %s",
                        failed_reconnects,
                        max_failed_reconnects,
                        err,
                    )
                await asyncio.sleep(0.5)

    async def get_reconnecting_icy_radio_stream(
        self, url: str | list[MultiPartPath], streamdetails: StreamDetails
    ) -> AsyncGenerator[bytes]:
        """
        Yield ICY radio audio with metadata, failing over across mirror URLs.

        A single URL is delegated to :meth:`get_icy_radio_stream`, which already reconnects
        on disconnect. Multiple URLs are treated as interchangeable mirrors and tried in turn;
        a mirror that delivers audio resets the failover budget, so a healthy mirror keeps
        streaming while a set of unreachable mirrors raises the last error instead of spinning.

        :param url: One stream URL, or a list of mirror URLs to fail over between.
        :param streamdetails: StreamDetails to update with metadata.
        """
        urls = self._normalize_reconnecting_urls(url)
        if len(urls) == 1:
            async for chunk in self.get_icy_radio_stream(urls[0], streamdetails):
                yield chunk
            return

        url_index = 0
        failed_rotations = 0
        max_failed_rotations = len(urls) * 2
        last_err: MusicAssistantError | None = None
        while failed_rotations <= max_failed_rotations:
            current_url = urls[url_index % len(urls)]
            url_index += 1
            delivered_audio = False
            try:
                async for chunk in self.get_icy_radio_stream(current_url, streamdetails):
                    delivered_audio = True
                    failed_rotations = 0
                    # release the previous failure while healthy: it pins the full
                    # exception traceback (with frames) for the lifetime of the stream
                    last_err = None
                    yield chunk
                return
            except RADIO_MIRROR_FAILOVER_ERRORS as err:
                last_err = err
                if not delivered_audio:
                    failed_rotations += 1
                self.logger.warning(
                    "ICY radio mirror %s failed, trying next url (%d/%d): %s",
                    current_url,
                    failed_rotations,
                    max_failed_rotations,
                    err,
                )
        if last_err is not None:
            raise last_err

    async def get_reconnecting_radio_stream(self, url: str) -> AsyncGenerator[bytes]:
        """
        Yield continuous radio stream data, automatically reconnecting on disconnect.

        :param url: URL of the radio stream.
        """
        timeout = ClientTimeout(total=None, connect=30, sock_read=RADIO_STREAM_READ_TIMEOUT)
        # Consecutive reconnects that delivered no audio; any audio resets it.
        reconnect_count = 0
        max_reconnects = 1000

        while reconnect_count <= max_reconnects:
            chunk_count = 0
            try:
                async with self._connect_radio_stream(
                    url, allow_redirects=True, headers=HTTP_HEADERS, timeout=timeout
                ) as resp:
                    resp.raise_for_status()
                    async for chunk in resp.content.iter_any():
                        chunk_count += 1
                        yield chunk

                    # Connection closed normally - reconnect
                    self.logger.debug(
                        "Radio stream connection closed after %d chunks, reconnecting... "
                        "(reconnect #%d)",
                        chunk_count,
                        reconnect_count,
                    )
                    reconnect_count = 0 if chunk_count else reconnect_count + 1
                    await asyncio.sleep(0.1)  # Brief delay before reconnect

            except asyncio.CancelledError:
                self.logger.debug("Radio stream cancelled for %s", url)
                raise
            except (
                aiohttp.ClientConnectionError,
                aiohttp.ClientPayloadError,
            ) as err:
                # Transient network errors - retry
                self.logger.warning("Radio stream error (reconnect #%d): %s", reconnect_count, err)
                reconnect_count = 0 if chunk_count else reconnect_count + 1
                if reconnect_count > max_reconnects:
                    raise RetriesExhausted(
                        f"Radio stream failed after {max_reconnects} reconnects: {err}"
                    ) from err
                await asyncio.sleep(0.5)
            except aiohttp.ClientResponseError as err:
                if err.status == 404:
                    raise MediaNotFoundError(f"Radio stream not found: {url}") from err
                if err.status == 403:
                    raise RadioStreamRefusedError(
                        url, f"{err.status} {err.message}".strip()
                    ) from err
                # Other HTTP errors (5xx etc) - could be temporary
                raise ProviderUnavailableError(
                    f"Radio stream returned HTTP {err.status}: {err}"
                ) from err

        self.logger.warning("Radio stream reached max reconnects (%d) for %s", max_reconnects, url)

    async def get_hls_substream(self, url: str) -> PlaylistItem:
        """Select the (highest quality) HLS substream for given HLS playlist/URL."""
        return (await self.get_hls_variants(url))[0]

    async def get_hls_variants(self, url: str, preferred: str | None = None) -> list[PlaylistItem]:
        """Resolve the best HLS variant and an equivalent backup if advertised."""
        timeout = ClientTimeout(total=None, connect=30, sock_read=5 * 60)
        # fetch master playlist and select (best) child playlist
        # https://datatracker.ietf.org/doc/html/draft-pantos-http-live-streaming-19#section-10
        async with self.mass.http_session_no_ssl.get(
            encoded_request_url(url), allow_redirects=True, headers=HTTP_HEADERS, timeout=timeout
        ) as resp:
            resp.raise_for_status()
            raw_data = await resp.read()
            encoding = await detect_charset(raw_data, preferred=resp.charset)
            master_m3u_data = raw_data.decode(encoding, errors="replace")
            # replaces the current selected url with the actual url if there was a 302 forward
            if url != str(resp.real_url):
                url = str(resp.real_url)
        substreams = parse_m3u(master_m3u_data)
        # There is a chance that we did not get a master playlist with subplaylists
        # but just a single master/sub playlist with the actual audio stream(s)
        # so we need to detect if the playlist child's contain audio streams or
        # sub-playlists.
        if any(
            x
            for x in substreams
            if (x.length or x.path.endswith((".mp4", ".aac")))
            and not x.path.endswith((".m3u", ".m3u8"))
        ):
            return [PlaylistItem(path=url, key=substreams[0].key)]
        # sort substreams on best quality (highest bandwidth) when available
        if any(x for x in substreams if x.stream_info):
            substreams.sort(
                key=lambda x: int(
                    x.stream_info.get("BANDWIDTH", "0") if x.stream_info is not None else 0
                ),
                reverse=True,
            )
        substream = substreams[0]
        if not urlparse(substream.path).scheme:
            substream.path = urljoin(url, substream.path)
        if not _is_stream_url(substream.path):
            raise InvalidDataError(f"Unsupported HLS substream URL: {substream.path}")
        info = substream.stream_info
        # The parser splits at commas, leaving a multi-codec value without its closing quote.
        if info and info.get("BANDWIDTH") and info.get("CODECS", "").endswith('"'):
            for other in substreams[1:]:
                if other.stream_info != info:
                    continue
                try:
                    other.path = urljoin(url, other.path)
                except ValueError:
                    continue
                if other.path != substream.path and _is_stream_url(other.path):
                    return [other, substream] if other.path == preferred else [substream, other]
        return [substream]

    async def get_hls_radio_source(self, streamdetails: StreamDetails) -> tuple[str, int]:
        """Return the radio URL and start offset in segments, trying its mirror on a 404."""
        assert isinstance(streamdetails.path, str)
        if streamdetails.data is None:
            streamdetails.data = {}
        data = streamdetails.data
        previous = data.get(STREAMDETAILS_HLS_VARIANT_KEY) if isinstance(data, dict) else None
        variants = await self.get_hls_variants(streamdetails.path, previous)
        for variant in variants:
            try:
                segments, seconds = await self.get_hls_radio_start(variant.path)
            except MediaNotFoundError:
                continue
            if variant is not variants[0]:
                self.logger.debug("Using an alternate HLS radio playlist after a 404")
            break
        else:
            # The probe is advisory. Let ffmpeg try the preferred URL as before.
            variant, segments, seconds = variants[0], HLS_RADIO_MIN_START_SEGMENTS, None
        if isinstance(data, dict):
            data[STREAMDETAILS_HLS_START_SECONDS_KEY] = seconds
            if len(variants) > 1 or previous:
                data["hls_media_playlist_url"] = variant.path
            if variant.path == previous or variant is not variants[0]:
                data[STREAMDETAILS_HLS_VARIANT_KEY] = variant.path
            else:
                data.pop(STREAMDETAILS_HLS_VARIANT_KEY, None)
        return variant.path, segments

    async def get_shoutcast_stream(  # noqa: PLR0915
        self, url: str, streamdetails: StreamDetails
    ) -> AsyncGenerator[bytes]:
        """
        Yield audio from a legacy Shoutcast server, with ICY metadata parsed inline.

        :param url: Shoutcast stream URL.
        :param streamdetails: StreamDetails to update with ICY metadata as it arrives.
        """
        self.logger.debug("Start streaming from legacy Shoutcast server: %s", url)

        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        try:
            # Open raw socket connection
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=30)
        except TimeoutError as err:
            raise AudioError(f"Timeout connecting to Shoutcast stream {url}") from err
        except (OSError, ConnectionError) as err:
            raise AudioError(f"Failed to connect to Shoutcast stream {url}") from err

        try:
            # Send HTTP request with ICY metadata header
            request = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}\r\n"
                f"User-Agent: {HTTP_HEADERS['User-Agent']}\r\n"
                f"Icy-MetaData: 1\r\n\r\n"
            )
            writer.write(request.encode())
            await writer.drain()

            # Read and parse response line
            try:
                response_line = await asyncio.wait_for(reader.readline(), timeout=10)
            except TimeoutError as err:
                raise AudioError("Timeout reading Shoutcast response") from err

            if not response_line.startswith(b"ICY"):
                raise InvalidDataError("Invalid Shoutcast response")

            # Read headers until empty line
            headers: dict[str, str] = {}
            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), timeout=5)
                except TimeoutError as err:
                    raise AudioError("Timeout reading Shoutcast headers") from err

                if line in (b"\r\n", b"\n", b""):
                    break

                if b":" in line:
                    try:
                        key, value = line.decode("latin-1", errors="ignore").split(":", 1)
                        headers[key.strip().lower()] = value.strip()
                    except UnicodeDecodeError, ValueError:
                        continue

            # Get metadata interval
            meta_int_str = headers.get("icy-metaint")
            if not meta_int_str:
                raise InvalidDataError("No icy-metaint header in Shoutcast response")

            try:
                meta_int = int(meta_int_str)
            except ValueError as err:
                raise InvalidDataError("Invalid icy-metaint value") from err

            self.logger.debug("Connected to Shoutcast stream %s (icy-metaint: %s)", url, meta_int)

            # Stream audio data with metadata parsing
            while True:
                try:
                    # Read audio chunk
                    audio_chunk = await reader.readexactly(meta_int)
                    yield audio_chunk

                    # Read metadata length
                    meta_byte = await reader.readexactly(1)
                    if meta_byte == b"\x00":
                        continue

                    meta_length = ord(meta_byte) * 16
                    meta_data = await reader.readexactly(meta_length)
                    self._parse_icy_metadata(meta_data, streamdetails)

                except asyncio.exceptions.IncompleteReadError:
                    # End of stream
                    break

        finally:
            writer.close()
            await writer.wait_closed()

    async def resolve_radio_stream_details(self, streamdetails: StreamDetails) -> None:
        """Resolve the playable url and stream type of radio stream details in place."""
        if not (
            streamdetails.stream_type in (StreamType.ICY, StreamType.HLS, StreamType.HTTP)
            and streamdetails.media_type == MediaType.RADIO
            and isinstance(streamdetails.path, str)
        ):
            return
        resolved_url, stream_type = await self.resolve_radio_stream(streamdetails.path)
        streamdetails.path = resolved_url
        streamdetails.stream_type = stream_type
        # Set up metadata monitoring callback for HLS radio streams, if not already set
        if stream_type == StreamType.HLS and not streamdetails.stream_metadata_update_callback:
            streamdetails.stream_metadata_update_callback = self._update_hls_radio_metadata
            streamdetails.stream_metadata_update_interval = 5

    def handle_inband_metadata(
        self, streamdetails: StreamDetails, metadata: dict[str, str]
    ) -> None:
        """Handle metadata extracted from a chained Ogg stream."""
        title = html.unescape(metadata.get("title", ""))
        artist = html.unescape(metadata.get("artist", ""))
        album = html.unescape(metadata.get("album", ""))
        if not artist and " - " in title:
            artist, title = title.split(" - ", 1)
        if not (title or artist):
            return

        stream_title = f"{artist} - {title}" if artist and title else title or artist
        cleaned_title = clean_stream_title(stream_title)
        if not cleaned_title:
            return
        if self._record_inband_stream_title(streamdetails, cleaned_title):
            return
        if not _is_repeated_station_title(streamdetails, cleaned_title):
            self.logger.log(VERBOSE_LOG_LEVEL, "In-band metadata: %s", cleaned_title)
            streamdetails.stream_title = cleaned_title
            self._update_radio_stream_metadata(
                streamdetails,
                artist=artist or None,
                title=title or cleaned_title,
                album=album or None,
            )

    async def get_hls_radio_start(self, media_playlist_url: str) -> tuple[int, float | None]:
        """
        Return the segments behind the live edge an HLS radio stream starts and their seconds.

        The seconds are None when the playlist gave no usable segment durations.

        :param media_playlist_url: The url of the media playlist of the stream.
        """
        try:
            async with self.mass.http_session_no_ssl.get(
                encoded_request_url(media_playlist_url),
                headers=HTTP_HEADERS,
                timeout=ClientTimeout(total=HLS_RADIO_PLAYLIST_TIMEOUT),
            ) as resp:
                resp.raise_for_status()
                playlist = (await resp.read()).decode("utf-8", errors="replace")
        except (aiohttp.ClientError, TimeoutError) as err:
            self.logger.debug("Could not read the HLS radio playlist: %s", err)
            if isinstance(err, aiohttp.ClientResponseError) and err.status == 404:
                raise MediaNotFoundError("HLS radio playlist not found") from err
            return HLS_RADIO_MIN_START_SEGMENTS, None
        durations = [float(value) for value in _EXTINF_DURATION.findall(playlist)]
        if not any(durations):
            return HLS_RADIO_MIN_START_SEGMENTS, None
        needed = _segments_for_seconds(durations, HLS_RADIO_LIVE_START_SECONDS)
        # ffmpeg starts at the first segment of a playlist that is shorter than this
        segments = min(max(needed, HLS_RADIO_MIN_START_SEGMENTS), len(durations))
        return segments, sum(durations[-segments:])

    def _update_radio_stream_metadata(
        self,
        streamdetails: StreamDetails,
        artist: str | None,
        title: str,
        image_url: str | None = None,
        album: str | None = None,
    ) -> None:
        """
        Update radio stream metadata and trigger artwork lookup.

        :param streamdetails: The stream details to update.
        :param artist: Artist name (will be normalized).
        :param title: Track title (will be cleaned for display).
        :param image_url: Optional image URL from stream metadata.
        :param album: Optional album name.
        """
        station_image_url = image_url or self.mass.metadata.get_radio_stream_station_image(
            streamdetails
        )
        artist_normalized = (
            self.mass.metadata.normalize_radio_artist_name(artist) if artist else None
        )
        display_title, _ = parse_title_and_version(title, strip_for_display=True)

        streamdetails.stream_metadata = StreamMetadata(
            title=display_title,
            artist=artist_normalized,
            album=album,
            image_url=station_image_url,
        )
        streamdetails.stream_metadata_last_updated = time.time()
        if streamdetails.queue_id:
            self.mass.player_queues.signal_update(streamdetails.queue_id)

        # Fetch artwork in background (track, album then artist)
        if artist and title and not image_url:
            self.mass.call_later(
                0.2,
                self.mass.metadata.update_radio_stream_artwork,
                streamdetails,
                task_id=f"update_radio_artwork_{streamdetails.queue_id}",
            )

    async def _cache_radio_result(
        self,
        url: str,
        stream_type: StreamType,
        resolved_url: str | None = None,
    ) -> tuple[str, StreamType]:
        """Cache and return a radio stream resolution result."""
        result = (resolved_url or url, stream_type)
        await self.mass.cache.set(
            url,
            result,
            expiration=3600 * 3,
            provider=CACHE_PROVIDER,
            category=CACHE_CATEGORY_RESOLVED_RADIO_URL,
        )
        return result

    async def _handle_client_error_for_radio_stream(
        self, url: str, err: aiohttp.ClientError, fallback_stream_type: StreamType
    ) -> tuple[str, StreamType]:
        """Handle aiohttp client errors during radio stream resolution."""
        # Prefer the final post-redirect URL: aiohttp follows redirects before raising,
        # but the original url may just point at a redirector rather than the ICY endpoint.
        request_info = getattr(err, "request_info", None)
        validate_url = str(request_info.url) if request_info is not None else url
        if not _is_stream_url(validate_url):
            raise InvalidDataError(f"Unsupported radio stream URL: {validate_url}") from err

        # Check if this is a Shoutcast/ICY response that aiohttp can't parse
        if isinstance(err, aiohttp.ClientResponseError) and "ICY" in str(err).upper():
            self.logger.debug(
                "ICY response detected for %s, validating Shoutcast stream", validate_url
            )
            if await self._validate_shoutcast_stream(validate_url):
                return await self._cache_radio_result(
                    url, StreamType.SHOUTCAST, resolved_url=validate_url
                )
            self.logger.warning(
                "ICY response detected but Shoutcast validation failed for %s", validate_url
            )
            return await self._cache_radio_result(
                url, fallback_stream_type, resolved_url=validate_url
            )

        # Other aiohttp errors - might still be Shoutcast, check it
        self.logger.debug("aiohttp error for %s, checking if legacy Shoutcast stream", validate_url)
        if await self._validate_shoutcast_stream(validate_url):
            return await self._cache_radio_result(
                url, StreamType.SHOUTCAST, resolved_url=validate_url
            )

        # Unknown error - still try to stream
        self.logger.warning(
            "Failed to parse radio URL %s: %s - attempting direct stream", validate_url, str(err)
        )
        # a connection that failed, such as a DNS lookup, says nothing about the stream itself,
        # so it is probed again on the next start rather than streamed without metadata for hours
        if isinstance(err, aiohttp.ClientConnectionError):
            return (validate_url, fallback_stream_type)
        return await self._cache_radio_result(url, fallback_stream_type, resolved_url=validate_url)

    def _record_inband_stream_title(self, streamdetails: StreamDetails, cleaned_title: str) -> bool:
        """
        Record an in-band stream title for provider-owned metadata, if applicable.

        When a provider opts into owning stream_metadata (and stream_title is only
        a derived view of it), writing either from the stream reader would fight the
        provider. The cleaned in-band title goes to StreamDetails.data instead, as the
        identity signal for the provider callback, once playback reaches it.

        :param streamdetails: StreamDetails carrying the stream.
        :param cleaned_title: Cleaned in-band stream title.
        :returns: True when recorded (the caller must not write stream metadata);
            False when no provider callback exists and normal handling applies.
        """
        if (
            streamdetails.stream_metadata_update_callback is None
            or streamdetails.data is None
            or not streamdetails.data.get(STREAMDETAILS_INBAND_TITLE_HANDOFF_KEY)
        ):
            return False
        # the reader is ahead of the listener, the title waits until playback reaches it
        if position := record_inband_title(streamdetails, cleaned_title):
            self.logger.debug(
                "In-band stream title: %s (at %s of the stream)", cleaned_title, position
            )
        return True

    def _parse_icy_metadata(self, meta_data: bytes, streamdetails: StreamDetails) -> None:
        """
        Parse ICY metadata and update streamdetails.

        Sets the cleaned stream title and, when the title parses as "Artist - Track",
        triggers a radio-artwork metadata update.

        :param meta_data: Raw metadata bytes from an ICY stream chunk.
        :param streamdetails: StreamDetails to update with parsed title and metadata.
        """
        if not meta_data:
            return

        meta_data = meta_data.rstrip(b"\0")
        # Match StreamTitle, handling apostrophes in titles
        stream_title_re = re.search(rb"StreamTitle='(.*?)';", meta_data)

        if not stream_title_re:
            self.logger.log(
                VERBOSE_LOG_LEVEL,
                "ICY metadata does not contain StreamTitle field. Raw: %s",
                meta_data.decode("utf-8", errors="replace")[:200],
            )
            return

        try:
            # in 99% of the cases the stream title is utf-8 encoded
            stream_title = stream_title_re.group(1).decode("utf-8")
        except UnicodeDecodeError:
            # fallback to iso-8859-1
            stream_title = stream_title_re.group(1).decode("iso-8859-1", errors="replace")
        stream_title = html.unescape(stream_title)

        cleaned_stream_title = clean_stream_title(stream_title)

        if not cleaned_stream_title:
            return

        if self._record_inband_stream_title(streamdetails, cleaned_stream_title):
            return

        if _is_repeated_station_title(streamdetails, cleaned_stream_title):
            return

        self.logger.log(VERBOSE_LOG_LEVEL, "ICY Radio streamtitle original: %s", stream_title)
        self.logger.log(
            VERBOSE_LOG_LEVEL, "ICY Radio streamtitle cleaned: %s", cleaned_stream_title
        )
        streamdetails.stream_title = cleaned_stream_title

        # Prefer station-provided cover art from the ICY 'StreamUrl' field (when it is
        # an image) over the MusicBrainz artwork lookup in _update_radio_stream_metadata.
        image_url = self._parse_icy_image_url(meta_data)

        # Parse the original title for structured fields first so stations that announce
        # an album can refine the artwork lookup; fall back to the "Artist - Track" split.
        album: str | None = None
        if parsed := parse_station_stream_title(stream_title):
            track_name, artist_name_raw, album = parsed
        elif " - " in cleaned_stream_title:
            artist_name_raw, track_name = (
                part.strip() for part in cleaned_stream_title.split(" - ", 1)
            )
        else:
            return

        if artist_name_raw and track_name:
            self.logger.debug(
                "ICY metadata: artist='%s', track='%s', album='%s'",
                artist_name_raw,
                track_name,
                album,
            )
            self._update_radio_stream_metadata(
                streamdetails,
                artist=artist_name_raw,
                title=track_name,
                album=album,
                image_url=image_url,
            )

    def _parse_icy_image_url(self, meta_data: bytes) -> str | None:
        """
        Return a PNG or JPEG cover-art URL from the ICY 'StreamUrl' field, if present.

        :param meta_data: Raw metadata bytes from an ICY stream chunk.
        """
        # The trailing semicolon is optional to match sources that omit it.
        stream_url_re = re.search(rb"StreamUrl='([^']*)'", meta_data)
        if not stream_url_re:
            return None
        try:
            image_url = stream_url_re.group(1).decode("utf-8").strip()
        except UnicodeDecodeError:
            return None
        if not image_url:
            return None
        # StreamUrl is not a standardized artwork field (reference clients such as VLC
        # ignore it and it conventionally holds a station website link), so only accept
        # values that point at a PNG or JPEG image.
        parsed = urlparse(image_url)
        if parsed.scheme not in ("http", "https"):
            return None
        if not parsed.path.lower().endswith((".png", ".jpg", ".jpeg")):
            return None
        if image_url in ICY_PLACEHOLDER_IMAGE_URLS:
            return None
        self.logger.debug("ICY metadata: StreamUrl image='%s'", image_url)
        return image_url

    async def _validate_shoutcast_stream(self, url: str) -> bool:
        """
        Return True if the URL responds with a legacy Shoutcast "ICY 200 OK" line.

        :param url: The URL to validate.
        """
        try:
            parsed = urlparse(url)
            host = parsed.hostname
            port = parsed.port or 80
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"

            # Open raw socket connection with timeout
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=10)
            try:
                # Send minimal HTTP request with ICY metadata header
                request = f"GET {path} HTTP/1.1\r\nHost: {host}\r\nIcy-MetaData: 1\r\n\r\n"
                writer.write(request.encode())
                await writer.drain()

                # Read just the response line
                response_line = await asyncio.wait_for(reader.readline(), timeout=5)
            finally:
                writer.close()
                await writer.wait_closed()

            # Check if response starts with "ICY"
            decoded_line = response_line.decode("latin-1", errors="ignore").strip()
            return decoded_line.startswith("ICY")

        except TimeoutError:
            self.logger.debug("Timeout during Shoutcast validation for %s", url)
            return False
        except OSError, ConnectionError:
            self.logger.debug("Connection failed during Shoutcast validation for %s", url)
            return False
        except UnicodeDecodeError:
            self.logger.debug("Invalid response encoding during Shoutcast validation for %s", url)
            return False

    @asynccontextmanager
    async def _connect_radio_stream(self, url: str, **kwargs: Any) -> AsyncGenerator[Any]:
        """
        Connect to a radio stream URL with fallback for legacy SSL/TLS configurations.

        Some radio servers use outdated TLS configurations that reject modern
        cipher suites. Since radio streams are public broadcast content,
        relaxing cipher requirements is acceptable.

        :param url: The radio stream URL to connect to.
        :param kwargs: Additional keyword arguments passed to aiohttp get().
        """
        request_url = encoded_request_url(url)
        try:
            async with self.mass.http_session_no_ssl.get(request_url, **kwargs) as resp:
                yield resp
        except ClientConnectorSSLError:
            self.logger.info(
                "SSL handshake failed for %s, retrying with permissive cipher configuration", url
            )
            insecure_ssl_context = ssl_util.client_context_no_verify(
                ssl_util.SSLCipherList.INSECURE
            )
            async with self.mass.http_session_no_ssl.get(
                request_url, ssl=insecure_ssl_context, **kwargs
            ) as resp:
                yield resp

    async def _update_hls_radio_metadata(  # noqa: PLR0915
        self,
        streamdetails: StreamDetails,
        elapsed_time: int,
    ) -> None:
        """
        Update HLS radio stream metadata by fetching the playlist.

        Fetches the HLS playlist and extracts metadata from EXTINF lines.

        :param streamdetails: StreamDetails object to update with metadata
        :param elapsed_time: Current playback position in seconds (unused for live radio)
        """
        try:
            # Get the actual media playlist URL from cache or resolve it
            # We cache the media_playlist_url in streamdetails.data to avoid re-resolving
            if streamdetails.data is None:
                streamdetails.data = {}
            media_playlist_url = streamdetails.data.get("hls_media_playlist_url")
            if not media_playlist_url:
                try:
                    assert isinstance(streamdetails.path, str)  # for type checking
                    preferred = streamdetails.data.get(STREAMDETAILS_HLS_VARIANT_KEY)
                    media_playlist_url = (
                        await self.get_hls_variants(streamdetails.path, preferred)
                    )[0].path
                    streamdetails.data["hls_media_playlist_url"] = media_playlist_url
                except Exception as err:  # noqa: BLE001 - metadata polling must never break playback
                    self.logger.debug(
                        "Failed to resolve HLS substream for metadata monitoring: %s", err
                    )
                    return

            # Fetch the media playlist
            timeout = ClientTimeout(total=None, connect=10, sock_read=30)
            try:
                async with self.mass.http_session_no_ssl.get(
                    encoded_request_url(media_playlist_url), timeout=timeout
                ) as resp:
                    resp.raise_for_status()
                    playlist_content = await resp.text()
            except ClientResponseError as err:
                # Session token likely expired (410/403) — drop cache so next poll re-resolves
                if err.status in (403, 410):
                    streamdetails.data.pop("hls_media_playlist_url", None)
                raise

            # The audio stays as far behind the live edge as the stream started, so the
            # metadata of what plays now is that far back in the playlist
            lines = playlist_content.strip().split("\n")
            entries = [line for line in lines if line.startswith("#EXTINF:")]
            if not entries:
                return
            line = entries[-1]
            start_seconds = streamdetails.data.get(STREAMDETAILS_HLS_START_SECONDS_KEY)
            if start_seconds:
                durations = [float(value) for value in _EXTINF_DURATION.findall("\n".join(entries))]
                if len(durations) == len(entries):
                    line = entries[-_segments_for_seconds(durations, start_seconds)]

            # Extract metadata from EXTINF line
            metadata = parse_extinf_metadata(line)

            # Build stream title from title and artist
            title = html.unescape(metadata.get("title", ""))
            artist = html.unescape(metadata.get("artist", ""))
            image_url = metadata.get("image") or metadata.get("artwork") or metadata.get("cover")
            if not artist and " - " in title:
                artist, title = title.split(" - ", 1)
            if title or artist:
                # Format as "Artist - Title"
                if artist and title:
                    stream_title = f"{artist} - {title}"
                elif title:
                    stream_title = title
                else:
                    stream_title = artist

                # Clean the stream title
                cleaned_title = clean_stream_title(stream_title)

                # Only update if changed
                if cleaned_title and not _is_repeated_station_title(streamdetails, cleaned_title):
                    self.logger.log(
                        VERBOSE_LOG_LEVEL, "HLS Radio metadata updated: %s", cleaned_title
                    )
                    streamdetails.stream_title = cleaned_title
                    self._update_radio_stream_metadata(
                        streamdetails,
                        artist=artist or None,
                        title=title or cleaned_title,
                        image_url=image_url,
                    )

        except Exception as err:  # noqa: BLE001 - metadata polling must never break playback
            self.logger.debug("Error fetching HLS metadata: %s", err)

    @staticmethod
    def _normalize_reconnecting_urls(url: str | list[MultiPartPath]) -> list[str]:
        """Normalize a single URL or a sequence into a non-empty list."""
        if isinstance(url, str):
            return [url]
        if not url:
            msg = "Radio stream requires at least one URL"
            raise InvalidDataError(msg)
        return [part.path for part in url]


def _is_stream_url(url: str) -> bool:
    """Return True if the url has a scheme a radio stream may be played from."""
    return url.lower().startswith(BUILTIN_URL_SCHEMES)


def _segments_for_seconds(durations: list[float], seconds: float) -> int:
    """
    Return how many segments from the end of a playlist cover the given seconds.

    :param durations: The durations of the segments of the playlist, oldest first.
    :param seconds: The seconds to cover, all segments are returned when they cover less.
    """
    covered = 0.0
    for count, duration in enumerate(reversed(durations), start=1):
        covered += duration
        if covered >= seconds:
            return count
    return len(durations)


def _is_repeated_station_title(streamdetails: StreamDetails, title: str) -> bool:
    """
    Return whether a station repeats the title it sent last, and remember a new one.

    :param streamdetails: The stream details of the radio stream.
    :param title: The cleaned title the station sent.
    """
    if streamdetails.data is None:
        streamdetails.data = {}
    if streamdetails.data.get(STREAMDETAILS_STATION_TITLE_KEY) == title:
        return True
    streamdetails.data[STREAMDETAILS_STATION_TITLE_KEY] = title
    return False
