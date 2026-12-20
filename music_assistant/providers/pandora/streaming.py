"""On-demand stream resolution and per-file XOR decryption for Pandora."""

from __future__ import annotations

import asyncio
import base64
import binascii
import time
import uuid
from time import monotonic
from typing import TYPE_CHECKING, Any

import aiohttp
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import AudioError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.helpers.datetime import utc
from music_assistant.helpers.throttle_retry import parse_retry_after

from .constants import (
    NO_STREAM_TAKEOVER,
    PLAYBACK_SOURCE_ENDPOINT,
    WEB_CLIENT_VERSION,
    WEB_DEVICE_CODE,
    WEB_VENDOR_ID,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from .provider import PandoraProvider

_CHUNK_SIZE = 65536
_RANGE_WINDOW = 2 * 1024 * 1024
_STREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=5, sock_read=8)
_MAX_STREAM_RETRIES = 6
# An expired URL needs one refresh; a second covers a URL that expired on the way
_MAX_URL_REFRESHES = 2
_URL_REFRESH_DELAY = 1.0
_TCP_DROP_DELAYS = (0.5, 1.0, 2.0)
_STALL_DELAYS = (2.0, 4.0, 8.0)
# Core drops a stream that stays silent for 20 seconds, so a retry that would go out later than
# this after the last audio ends the track instead, with an error that names the cause
_MAX_SILENCE = 16.0
_CLIENT_FEATURES = ["RewardInteractions", "AudioMessages", "ReturnTrackSourceStationId"]


def decode_xor_key(encoded_key: str) -> bytes:
    """
    Decode and validate a base64 Pandora per-file XOR decryption key.

    :param encoded_key: Base64-encoded key returned by Pandora's playback/source endpoint.
    :raises AudioError: When the key is empty or invalid base64.
    """
    if not isinstance(encoded_key, str) or not encoded_key:
        raise AudioError("Missing Pandora decryption key")
    try:
        key_bytes = base64.b64decode(encoded_key, validate=True)
    except (ValueError, binascii.Error) as err:
        raise AudioError("Invalid Pandora decryption key") from err
    if not key_bytes:
        raise AudioError("Empty Pandora decryption key")
    return key_bytes


def decrypt_xor_chunk(chunk: bytes, key: bytes, offset: int) -> bytes:
    """
    Decrypt one byte chunk using Pandora's repeating XOR stream cipher.

    :param chunk: Encrypted byte chunk from the audio stream.
    :param key: Raw decoded XOR key bytes.
    :param offset: Byte offset of the first byte of ``chunk`` within the file.
    """
    if not chunk or not key:
        return chunk
    key_len = len(key)
    shift = offset % key_len
    rotated = key[shift:] + key[:shift] if shift else key
    # Repeat the rotated key past len(chunk) so a single integer XOR decrypts the whole chunk
    repeats = (len(chunk) + key_len - 1) // key_len
    mask = (rotated * repeats)[: len(chunk)]
    return (int.from_bytes(chunk, "little") ^ int.from_bytes(mask, "little")).to_bytes(
        len(chunk), "little"
    )


def audio_format_for_encoding(encoding: str | None) -> AudioFormat:
    """
    Map a Pandora on-demand encoding name to its Music Assistant AudioFormat.

    :param encoding: Encoding label returned by Pandora (for example ``aacplus``).
    """
    normalized = (encoding or "").lower()
    if "mp3" in normalized:
        return AudioFormat(content_type=ContentType.MP3)
    if "aac" in normalized or "mp4" in normalized or "m4a" in normalized:
        # Pandora's web on-demand "aacplus" stream is packaged in an ISO-BMFF MP4 container
        return AudioFormat(content_type=ContentType.MP4, codec_type=ContentType.AAC)
    return AudioFormat(content_type=ContentType.UNKNOWN)


class PandoraStreamingManager:
    """Handles Pandora on-demand playback resolution and per-file XOR decryption."""

    def __init__(self, provider: PandoraProvider) -> None:
        """
        Initialize the streaming manager.

        :param provider: The owning Pandora provider instance.
        """
        self.provider = provider
        self.logger = provider.logger
        self._device_uuid = str(uuid.uuid4())

    async def get_stream_details(self, item_id: str) -> StreamDetails:
        """
        Resolve StreamDetails (including any per-file decryption key) for an on-demand track.

        :param item_id: Pandora track id (e.g. ``TR:...``).
        :raises AudioError: When Pandora returns no playable stream for the track.
        """
        item = await self._fetch_playback_source(item_id)
        audio_url = item.get("audioUrl")
        if not isinstance(audio_url, str) or not audio_url:
            raise AudioError(f"No on-demand stream URL available for track {item_id}")

        duration = int(item.get("duration") or 0)
        audio_format = audio_format_for_encoding(
            item.get("encoding") if isinstance(item.get("encoding"), str) else None
        )
        raw_key = item.get("key")
        if not raw_key:
            can_seek = duration > 0
            return StreamDetails(
                provider=self.provider.instance_id,
                item_id=item_id,
                audio_format=audio_format,
                media_type=MediaType.TRACK,
                stream_type=StreamType.HTTP,
                path=audio_url,
                duration=duration,
                can_seek=can_seek,
                allow_seek=can_seek,
            )

        # Validate the key up front so malformed responses fail cleanly before ffmpeg starts
        decode_xor_key(raw_key)
        return StreamDetails(
            provider=self.provider.instance_id,
            item_id=item_id,
            audio_format=audio_format,
            media_type=MediaType.TRACK,
            stream_type=StreamType.CUSTOM,
            duration=duration,
            # MP4 containers require ftyp/moov at offset 0; allow_seek=True lets ffmpeg seek by time
            can_seek=False,
            allow_seek=True,
            data={
                "item_id": item_id,
                "url": audio_url,
                "key": raw_key,
                "encoding": item.get("encoding"),
            },
        )

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """
        Stream and decrypt a per-file XOR-encrypted Pandora on-demand track.

        :param streamdetails: StreamDetails returned by ``get_stream_details``.
        :param seek_position: Unused; ffmpeg seeks by timestamp when ``can_seek`` is False.
        """
        del seek_position
        data = streamdetails.data
        if not isinstance(data, dict) or not isinstance(data.get("url"), str):
            raise AudioError(f"Missing Pandora stream metadata for {streamdetails.item_id}")

        key_bytes = decode_xor_key(data["key"]) if data.get("key") else b""
        bytes_yielded = 0
        attempt = 0
        busy_answers = 0
        refreshes = 0
        retry_delay = 0.0
        # size of the file, once a Content-Range has named it
        total: int | None = None
        last_audio = monotonic()

        while True:
            await self._wait_to_retry(retry_delay, last_audio)

            window_end = bytes_yielded + _RANGE_WINDOW - 1
            try:
                async with self.provider.http_session.get(
                    data["url"],
                    headers={"Range": f"bytes={bytes_yielded}-{window_end}"},
                    timeout=_STREAM_TIMEOUT,
                ) as response:
                    if response.status in (401, 403, 410):
                        refreshes += 1
                        key_bytes = await self._refresh_after_expiry(
                            data, streamdetails.item_id, response.status, bytes_yielded, refreshes
                        )
                        # the first refresh goes out at once, as a URL expires routinely
                        retry_delay = _URL_REFRESH_DELAY if refreshes > 1 else 0.0
                        continue
                    if response.status == 416 and bytes_yielded and total in (None, bytes_yielded):
                        return
                    if response.status == 429 or response.status >= 500:
                        retry_delay = self._handle_busy_cdn(response, busy_answers)
                        busy_answers += 1
                        continue
                    if response.status >= 400:
                        # Do not include the signed CDN URL in exceptions or logs
                        raise AudioError(f"Failed to fetch Pandora stream: HTTP {response.status}")

                    total = self._check_range(response, bytes_yielded, total)
                    bytes_before = bytes_yielded
                    async for chunk in self._iter_decrypted_response(
                        response, key_bytes, bytes_before
                    ):
                        bytes_yielded += len(chunk)
                        yield chunk
                        last_audio = monotonic()

                    if response.status == 200 and total is None:
                        return
                    received = bytes_yielded - bytes_before
                    # a server may answer with less than the requested range, so a short body is
                    # no end: without a size, only a 416 for the next range is
                    if total is not None and bytes_yielded >= total:
                        return
                    if received >= min(_CHUNK_SIZE, _RANGE_WINDOW):
                        attempt = busy_answers = refreshes = 0
                    retry_delay = 0.0
                    if not received:
                        attempt, retry_delay = self._handle_stream_error(
                            attempt, bytes_yielded, _TCP_DROP_DELAYS, "answered no data"
                        )
            except (aiohttp.ClientError, TimeoutError) as err:
                attempt, retry_delay = self._handle_transport_error(err, attempt, bytes_yielded)

    async def _fetch_playback_source(self, item_id: str) -> dict[str, Any]:
        """Request playback source metadata (URL and per-file key) for an on-demand item."""
        now_ms = str(int(time.time() * 1000))
        payload: dict[str, Any] = {
            "clientFeatures": _CLIENT_FEATURES,
            "deviceProperties": {
                "app_version": WEB_CLIENT_VERSION,
                "browser_id": "Chrome",
                "browser": "Chrome",
                "browser_version": "158.0.0.0",
                "client_timestamp": now_ms,
                "date_recorded": now_ms,
                "day": utc().strftime("%Y-%m-%d"),
                "device_code": WEB_DEVICE_CODE,
                "device_id": WEB_DEVICE_CODE,
                "device_uuid": self._device_uuid,
                "device_os": "Linux",
                "is_on_demand_user": "true",
                "listener_id": self.provider._listener_id or "",
                "music_playing": "false",
                "backgrounded": "false",
                "page_view": "backstage_track",
                "site_version": WEB_CLIENT_VERSION,
                "vendor_id": WEB_VENDOR_ID,
                "promo_code": "",
                "campaign_id": None,
                "tuner_var_flags": "",
                "artist_collaborations_enabled": True,
            },
            "deviceUuid": self._device_uuid,
            "includeItem": True,
            "includeSource": True,
            "onDemandArtistMessageToken": "",
            "repeat": None,
            "shuffle": False,
            "skipExplicitCheck": False,
            "sortOrder": None,
            "sourceId": item_id,
        }
        result = await self.provider._api_request(
            "POST",
            PLAYBACK_SOURCE_ENDPOINT,
            data=payload,
            # a preload is indistinguishable from a start here, so it never forces a takeover on
            # top of the stream Pandora gives to the device that asked last
            exhausted_retry_reasons=NO_STREAM_TAKEOVER,
        )
        item = result.get("item")
        if not isinstance(item, dict):
            raise AudioError(f"Pandora returned no playable item for {item_id}")
        return item

    async def _refresh_after_expiry(
        self,
        data: dict[str, Any],
        item_id: str,
        status: int,
        bytes_yielded: int,
        refreshes: int,
    ) -> bytes:
        """Refresh an expired CDN audio URL and return its key, raising once refreshes run out."""
        if refreshes > _MAX_URL_REFRESHES:
            raise AudioError(f"Pandora stream URL was refused (HTTP {status}) after refreshing it")
        self.logger.debug(
            "Pandora stream URL expired (HTTP %s) at %d bytes, refreshing (attempt %d/%d)",
            status,
            bytes_yielded,
            refreshes,
            _MAX_URL_REFRESHES,
        )
        source_id = data.get("item_id") or item_id
        item = await self._fetch_playback_source(str(source_id))
        new_url = item.get("audioUrl")
        if not isinstance(new_url, str) or not new_url:
            raise AudioError(f"Refreshed Pandora stream URL missing for {source_id}")
        if item.get("encoding") != data.get("encoding"):
            raise AudioError(f"Pandora changed the encoding of {source_id} while it played")
        data["url"] = new_url
        new_key = item.get("key")
        if new_key:
            data["key"] = new_key
            return decode_xor_key(new_key)
        data.pop("key", None)
        return b""

    async def _iter_decrypted_response(
        self,
        response: aiohttp.ClientResponse,
        key_bytes: bytes,
        bytes_before: int,
    ) -> AsyncGenerator[bytes]:
        """Yield decrypted chunks from a single HTTP response, aligned to file offset."""
        range_ignored = response.status == 200 and bytes_before > 0
        skip_bytes = bytes_before if range_ignored else 0
        file_offset = 0 if range_ignored else bytes_before

        async for raw_chunk in response.content.iter_chunked(_CHUNK_SIZE):
            if not raw_chunk:
                continue
            if skip_bytes > 0:
                if len(raw_chunk) <= skip_bytes:
                    skip_bytes -= len(raw_chunk)
                    file_offset += len(raw_chunk)
                    continue
                chunk = raw_chunk[skip_bytes:]
                file_offset += skip_bytes
                skip_bytes = 0
            else:
                chunk = raw_chunk
            yield decrypt_xor_chunk(chunk, key_bytes, file_offset)
            file_offset += len(chunk)

    def _handle_busy_cdn(self, response: aiohttp.ClientResponse, busy_answers: int) -> float:
        """Return how long to wait after a 429 or 5xx, raising once the CDN was busy too often."""
        if busy_answers >= len(_STALL_DELAYS):
            raise AudioError(f"Pandora's CDN keeps answering HTTP {response.status}")
        retry_after = parse_retry_after(response.headers.get("Retry-After"))
        self.logger.warning("Pandora's CDN answered HTTP %s, retrying", response.status)
        return max(_STALL_DELAYS[busy_answers], retry_after)

    def _handle_transport_error(
        self, err: Exception, attempt: int, bytes_yielded: int
    ) -> tuple[int, float]:
        """Increment retry state on a dropped or stalled connection, or raise on any other error."""
        # first, as aiohttp's timeouts are connection errors too
        if isinstance(err, TimeoutError):
            return self._handle_stream_error(attempt, bytes_yielded, _STALL_DELAYS, "stalled")
        if isinstance(err, aiohttp.ClientPayloadError | aiohttp.ClientConnectionError):
            return self._handle_stream_error(attempt, bytes_yielded, _TCP_DROP_DELAYS, "dropped")
        # without its cause, for the signed CDN URL in its text
        raise AudioError(f"Pandora stream failed ({type(err).__name__})") from None

    def _handle_stream_error(
        self,
        attempt: int,
        bytes_yielded: int,
        delays: tuple[float, ...],
        label: str,
    ) -> tuple[int, float]:
        """Increment retry state on transient CDN errors or raise once retries are exhausted."""
        delay = delays[min(attempt, len(delays) - 1)]
        next_attempt = attempt + 1
        if next_attempt <= _MAX_STREAM_RETRIES:
            self.logger.warning(
                "Pandora stream %s at %d bytes (attempt %d/%d) — retrying",
                label,
                bytes_yielded,
                next_attempt,
                _MAX_STREAM_RETRIES,
            )
            return next_attempt, delay
        # without its cause: aiohttp names the signed CDN URL in the text of some of them
        raise AudioError(f"Pandora stream {label} after retries were exhausted") from None

    async def _wait_to_retry(self, delay: float, last_audio: float) -> None:
        """Wait before a retry, raising if it would go out after core dropped the silent stream."""
        if delay <= 0:
            return
        if monotonic() - last_audio + delay > _MAX_SILENCE:
            raise AudioError("Pandora's audio did not come back in time")
        await asyncio.sleep(delay)

    def _check_range(
        self, response: aiohttp.ClientResponse, offset: int, total: int | None
    ) -> int | None:
        """Return the size of the file, raising if the response is not the part that was asked."""
        content_range = response.headers.get("Content-Range", "")
        named_total = self._content_range_total(content_range)
        if named_total and total and named_total != total:
            raise AudioError("Pandora's CDN answered with a different file")
        if response.status == 206 and not self._starts_at(content_range, offset):
            raise AudioError("Pandora's CDN answered with another part of the file")
        # a response that names no size does not change the size of the file
        return named_total or total

    @staticmethod
    def _starts_at(content_range: str, offset: int) -> bool:
        """Return whether a ``Content-Range`` starts at the offset, or names no start."""
        start = content_range.removeprefix("bytes ").partition("-")[0].strip()
        return not start.isdecimal() or int(start) == offset

    @staticmethod
    def _content_range_total(content_range: str) -> int | None:
        """Return the file size a ``Content-Range`` header names, or None when it names none."""
        total = content_range.rpartition("/")[2].strip()
        return int(total) if total.isdecimal() else None
