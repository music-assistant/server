"""On-demand stream resolution and per-file XOR decryption for Pandora."""

from __future__ import annotations

import asyncio
import base64
import binascii
import time
import uuid
from typing import TYPE_CHECKING, Any

import aiohttp
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.helpers.datetime import utc

from .constants import (
    PLAYBACK_SOURCE_ENDPOINT,
    RETRY_REASON_STREAM_VIOLATION,
    WEB_CLIENT_VERSION,
    WEB_DEVICE_CODE,
    WEB_VENDOR_ID,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from .provider import PandoraProvider

_CHUNK_SIZE = 65536
_RANGE_WINDOW = 2 * 1024 * 1024
_STREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=10, sock_read=30)
_MAX_STREAM_RETRIES = 6
_TCP_DROP_DELAYS = (0.5, 1.0, 2.0)
_STALL_DELAYS = (2.0, 4.0, 8.0)
_CLIENT_FEATURES = ["RewardInteractions", "AudioMessages", "ReturnTrackSourceStationId"]


def decode_xor_key(encoded_key: str) -> bytes:
    """
    Decode and validate a base64 Pandora per-file XOR decryption key.

    :param encoded_key: Base64-encoded key returned by Pandora's playback/source endpoint.
    :raises MediaNotFoundError: When the key is empty or invalid base64.
    """
    if not isinstance(encoded_key, str) or not encoded_key:
        raise MediaNotFoundError("Missing Pandora decryption key")
    try:
        key_bytes = base64.b64decode(encoded_key, validate=True)
    except (ValueError, binascii.Error) as err:
        raise MediaNotFoundError("Invalid Pandora decryption key") from err
    if not key_bytes:
        raise MediaNotFoundError("Empty Pandora decryption key")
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
        :raises MediaNotFoundError: When Pandora returns no playable stream for the track.
        """
        item = await self._fetch_playback_source(item_id)
        audio_url = item.get("audioUrl")
        if not isinstance(audio_url, str) or not audio_url:
            raise MediaNotFoundError(f"No on-demand stream URL available for track {item_id}")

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
            raise MediaNotFoundError(f"Missing Pandora stream metadata for {streamdetails.item_id}")

        key_bytes = decode_xor_key(data["key"]) if data.get("key") else b""
        bytes_yielded = 0
        attempt = 0
        retry_delay = 0.0

        while True:
            if attempt > 0:
                await asyncio.sleep(retry_delay)

            window_end = bytes_yielded + _RANGE_WINDOW - 1
            try:
                async with self.provider.http_session.get(
                    data["url"],
                    headers={"Range": f"bytes={bytes_yielded}-{window_end}"},
                    timeout=_STREAM_TIMEOUT,
                ) as response:
                    if response.status in (401, 403, 410):
                        key_bytes, attempt = await self._refresh_after_expiry(
                            data,
                            streamdetails.item_id,
                            response.status,
                            bytes_yielded,
                            attempt,
                        )
                        retry_delay = 0.0
                        continue
                    if response.status >= 400:
                        # Do not include the signed CDN URL in exceptions or logs
                        raise MediaNotFoundError(
                            f"Failed to fetch Pandora stream: HTTP {response.status}"
                        )

                    bytes_before = bytes_yielded
                    async for chunk in self._iter_decrypted_response(
                        response, key_bytes, bytes_before
                    ):
                        bytes_yielded += len(chunk)
                        yield chunk

                    if response.status == 200:
                        return
                    received = bytes_yielded - bytes_before
                    if received < _RANGE_WINDOW or self._is_content_range_eof(
                        response.headers.get("Content-Range", ""), window_end
                    ):
                        return
                    attempt = 0
                    retry_delay = 0.0
            except asyncio.CancelledError:
                raise
            except (
                aiohttp.ClientPayloadError,
                aiohttp.ServerDisconnectedError,
                aiohttp.ClientConnectionError,
            ) as err:
                attempt, retry_delay = self._handle_stream_error(
                    err, attempt, bytes_yielded, _TCP_DROP_DELAYS, "dropped"
                )
            except TimeoutError as err:
                attempt, retry_delay = self._handle_stream_error(
                    err, attempt, bytes_yielded, _STALL_DELAYS, "stalled"
                )

    async def _fetch_playback_source(
        self, item_id: str, *, allow_stream_violation_retry: bool = True
    ) -> dict[str, Any]:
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
            "skipExplicitCheck": True,
            "sortOrder": None,
            "sourceId": item_id,
        }
        exhausted = (
            frozenset()
            if allow_stream_violation_retry
            else frozenset({RETRY_REASON_STREAM_VIOLATION})
        )
        result = await self.provider._api_request(
            "POST",
            PLAYBACK_SOURCE_ENDPOINT,
            data=payload,
            exhausted_retry_reasons=exhausted,
        )
        item = result.get("item")
        if not isinstance(item, dict):
            raise MediaNotFoundError(f"Pandora returned no playable item for {item_id}")
        return item

    async def _refresh_after_expiry(
        self,
        data: dict[str, Any],
        item_id: str,
        status: int,
        bytes_yielded: int,
        attempt: int,
    ) -> tuple[bytes, int]:
        """Refresh an expired CDN audio URL and key, raising if retries are exhausted."""
        next_attempt = attempt + 1
        if next_attempt > _MAX_STREAM_RETRIES:
            raise MediaNotFoundError(
                f"Pandora stream URL expired (HTTP {status}) after retries exhausted"
            )
        self.logger.debug(
            "Pandora stream URL expired (HTTP %s) at %d bytes, refreshing (attempt %d/%d)",
            status,
            bytes_yielded,
            next_attempt,
            _MAX_STREAM_RETRIES,
        )
        source_id = data.get("item_id") or item_id
        item = await self._fetch_playback_source(str(source_id), allow_stream_violation_retry=False)
        new_url = item.get("audioUrl")
        if not isinstance(new_url, str) or not new_url:
            raise MediaNotFoundError(f"Refreshed Pandora stream URL missing for {source_id}")
        data["url"] = new_url
        new_key = item.get("key")
        if new_key:
            data["key"] = new_key
            return decode_xor_key(new_key), next_attempt
        data.pop("key", None)
        return b"", next_attempt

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

    def _handle_stream_error(
        self,
        err: Exception,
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
        raise MediaNotFoundError(f"Pandora stream {label} after retries were exhausted") from err

    @staticmethod
    def _is_content_range_eof(content_range: str, window_end: int) -> bool:
        """Return True when ``Content-Range`` indicates ``window_end`` reached the last byte."""
        if not content_range.startswith("bytes "):
            return False
        try:
            _, range_spec = content_range.split(" ", 1)
            _, total_str = range_spec.split("/", 1)
            total_str = total_str.strip()
            return total_str.isdigit() and window_end >= int(total_str) - 1
        except ValueError:
            return False
