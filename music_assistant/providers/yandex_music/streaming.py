"""Streaming operations for Yandex Music."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any, Final

import aiohttp
from aiohttp import ClientPayloadError, ServerDisconnectedError
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from music_assistant_models.enums import ContentType, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.helpers.throttle_retry import RequestPriority, request_priority

from .constants import (
    CONF_CODECS,
    CONF_QUALITY,
    CONF_TRANSPORT,
    QUALITY_BALANCED,
    QUALITY_EFFICIENT,
    QUALITY_FILE_INFO_PARAMS,
    QUALITY_HIGH,
    QUALITY_SUPERB,
    RADIO_TRACK_ID_SEP,
    TRANSPORT_RAW,
)

if TYPE_CHECKING:
    from yandex_music import DownloadInfo

    from .provider import YandexMusicProvider


# Windowed-stream tuning constants
_CHUNK_SIZE = 16384  # smaller than default 65536 for faster first-byte after retry
_STREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_read=30)
# Yandex CDN drops TCP connections for slow consumers (observed at ~45s for raw transport
# at real-time playback rate ~200 KB/s). By capping each Range request to 4 MB we download
# each window quickly, preventing CDN drops for both raw and encrypted transports.
_RANGE_WINDOW = 4 * 1024 * 1024  # 4 MB per Range request
# AES-CTR block size in bytes (used for block-aligned Range requests in encrypted transport)
_AES_BLOCK_SIZE = 16
# Minimum bytes to leave before EOF when clamping a seek offset so ffmpeg
# receives enough MP3 frames to decode cleanly instead of a tiny tail fragment.
_MIN_SEEK_TAIL_BYTES = _CHUNK_SIZE  # 16 KB
_ID3V2_HEADER_SIZE = 10
# Flat short delays for TCP drops (network glitches within a 4 MB window)
_TCP_DROP_DELAYS = (0.5, 1.0, 2.0)
# Exponential delays for true network stalls (read timeout)
_STALL_DELAYS = (2.0, 4.0, 8.0)

# Normalize Yandex codec names to MA ContentType values
_CODEC_ALIASES: Final[dict[str, str]] = {
    "he-aac": "aac",
    "mpeg": "mp3",
}


class YandexMusicStreamingManager:
    """Manages Yandex Music streaming operations."""

    def __init__(self, provider: YandexMusicProvider) -> None:
        """
        Initialize streaming manager.

        :param provider: The Yandex Music provider instance.
        """
        self.provider = provider
        self.client = provider.client
        self.mass = provider.mass
        self.logger = provider.logger

    async def get_stream_details(self, item_id: str) -> StreamDetails:
        """
        Get stream details for a track.

        Uses the unified /get-file-info endpoint for all quality tiers.
        Falls back to /tracks/{id}/download-info if get-file-info fails.

        :param item_id: Track ID or composite track_id@station_id for My Wave.
        :return: StreamDetails for the track (item_id preserved for on_streamed).
        :raises MediaNotFoundError: If stream URL cannot be obtained.
        """
        track_id = self._track_id_from_item_id(item_id)
        track = await self.provider.get_track(item_id)
        if not track:
            raise MediaNotFoundError(f"Track {item_id} not found")

        quality = (
            str(self.provider.config.get_value(CONF_QUALITY) or QUALITY_BALANCED).strip().lower()
        )
        transport = (
            str(self.provider.config.get_value(CONF_TRANSPORT) or TRANSPORT_RAW).strip().lower()
        )

        # Backward compatibility: old "lossless" config value
        if quality == "lossless":
            quality = QUALITY_SUPERB

        fi_params = QUALITY_FILE_INFO_PARAMS.get(
            quality, QUALITY_FILE_INFO_PARAMS[QUALITY_BALANCED]
        )

        # Allow advanced users to override codecs
        codecs_override = str(self.provider.config.get_value(CONF_CODECS) or "").strip()
        codecs = codecs_override or fi_params["codecs"]

        self.logger.debug(
            "Requesting stream for track %s: quality=%s, transport=%s, codecs=%s",
            track_id,
            quality,
            transport,
            codecs,
        )

        file_info = await self.client.get_track_file_info(
            track_id,
            quality=fi_params["quality"],
            codecs=codecs,
            transport=transport,
        )

        if file_info and file_info.get("url"):
            url = file_info["url"]
            codec = file_info.get("codec") or ""
            needs_decryption = file_info.get("needs_decryption", False)

            # Gather audio params: API response first, then probe container
            bit_rate = file_info.get("bitrate") or file_info.get("bitrate_in_kbps") or 0
            sample_rate = file_info.get("sample_rate") or 0
            bit_depth = file_info.get("bit_depth") or 0

            if not sample_rate or not bit_depth:
                probed_sr, probed_bd = await self._probe_stream_params(
                    url, codec, decryption_key=file_info.get("key") if needs_decryption else None
                )
                sample_rate = sample_rate or probed_sr
                bit_depth = bit_depth or probed_bd

            self.logger.debug(
                "Audio params for track %s: codec=%s, bit_rate=%s, sample_rate=%s, bit_depth=%s",
                track_id,
                codec,
                bit_rate,
                sample_rate,
                bit_depth,
            )

            audio_format = self._build_audio_format(
                codec,
                bit_rate=bit_rate,
                sample_rate=sample_rate,
                bit_depth=bit_depth,
            )

            # Always use StreamType.CUSTOM with windowed Range requests to prevent CDN drops.
            # can_seek=True only for codecs where bitrate * time yields a decodable byte
            # offset — i.e. raw MP3. MP4-container codecs (aac-mp4, flac-mp4) need the
            # ftyp/moov init atoms at the file start, so byte-offset seeks land in mdat
            # with no codec config and produce undecodable data. Raw FLAC frames aren't
            # fixed-size either, so byte-rate math doesn't land on a frame boundary.
            # allow_seek=True lets ffmpeg handle time-based seeking via -ss in those cases.
            byte_seekable = codec.lower() in ("mp3", "mpeg")
            can_seek = not needs_decryption and bit_rate > 0 and byte_seekable
            data: dict[str, Any] = {
                "url": url,
                "codec": codec,
                "transport": transport,
                "bit_rate": bit_rate,
                # Stored for URL refresh on 4xx:
                "fi_quality": fi_params["quality"],
                "fi_codecs": codecs,
            }
            if needs_decryption and "key" in file_info:
                data["decryption_key"] = file_info["key"]

            return StreamDetails(
                item_id=item_id,
                provider=self.provider.instance_id,
                audio_format=audio_format,
                stream_type=StreamType.CUSTOM,
                duration=track.duration,
                data=data,
                can_seek=can_seek,
                allow_seek=not needs_decryption,
            )

        # Fallback: /tracks/{id}/download-info (defensive, should rarely trigger)
        self.logger.warning(
            "get-file-info failed for track %s, falling back to download-info", track_id
        )
        download_infos = await self.client.get_track_download_info(track_id, get_direct_links=True)
        if not download_infos:
            raise MediaNotFoundError(f"No stream info available for track {item_id}")

        selected_info = self._select_best_quality(download_infos, quality)
        if not selected_info or not selected_info.direct_link:
            raise MediaNotFoundError(f"No stream URL available for track {item_id}")

        self.logger.debug(
            "Fallback stream for track %s: codec=%s, bitrate=%s",
            track_id,
            getattr(selected_info, "codec", None),
            getattr(selected_info, "bitrate_in_kbps", None),
        )

        return StreamDetails(
            item_id=item_id,
            provider=self.provider.instance_id,
            audio_format=self._build_audio_format(
                selected_info.codec, bit_rate=selected_info.bitrate_in_kbps or 0
            ),
            stream_type=StreamType.HTTP,
            duration=track.duration,
            path=selected_info.direct_link,
            can_seek=True,
            allow_seek=True,
            expiration=50,  # download-info direct links expire after ~60s
        )

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """
        Return the audio stream via windowed Range requests.

        Handles both raw (direct) and encraw (AES-CTR encrypted) transports.
        Downloads in windowed Range requests of _RANGE_WINDOW bytes each to prevent
        Yandex CDN from dropping slow-consumer TCP connections.

        On connection drop: flat short backoff (0.5s/1.0s/2.0s).
        On read stall: exponential backoff (2s/4s/8s).
        On URL expiry (HTTP 4xx): re-fetches URL and resumes from bytes_yielded.
        Retry counter resets after each successful window.

        :param streamdetails: Stream details with URL (and optional decryption key).
        :param seek_position: Seek offset in seconds for raw transport (0 = from start).
        :return: Async generator yielding audio bytes.
        """
        data = streamdetails.data
        is_encrypted, key_bytes = self._validate_encryption_key(data)
        initial_byte_offset, duration, audio_start = await self._resolve_initial_seek_offset(
            streamdetails, seek_position, is_encrypted
        )

        max_retries = 6
        bytes_yielded = initial_byte_offset
        has_yielded_bytes = False
        seek_416_retries = 0
        attempt = 0
        retry_delay: float = 0.0

        while True:
            if attempt > 0:
                await asyncio.sleep(retry_delay)

            block_start = (
                (bytes_yielded // _AES_BLOCK_SIZE) * _AES_BLOCK_SIZE
                if is_encrypted
                else bytes_yielded
            )
            window_end = block_start + _RANGE_WINDOW - 1

            try:
                async with self.mass.http_session.get(
                    data["url"],
                    headers={"Range": f"bytes={block_start}-{window_end}"},
                    timeout=_STREAM_TIMEOUT,
                ) as response:
                    if response.status in (401, 403, 410):
                        new_key = await self._handle_expired_url(
                            streamdetails,
                            response.status,
                            bytes_yielded,
                            attempt,
                            max_retries,
                        )
                        if is_encrypted:
                            key_bytes = new_key
                        attempt += 1
                        retry_delay = 0.0
                        continue
                    if response.status == 416:
                        if has_yielded_bytes:
                            self.logger.debug(
                                "Stream EOF reached via HTTP 416 at %d bytes", bytes_yielded
                            )
                            return
                        if bytes_yielded > 0 and seek_416_retries < 2:
                            seek_416_retries += 1
                            bytes_yielded = self._resolve_416_seek_offset(
                                streamdetails,
                                response.headers,
                                seek_position,
                                is_encrypted,
                                bytes_yielded,
                                seek_416_retries,
                                duration,
                                audio_start,
                            )
                            attempt = 0
                            retry_delay = 0.0
                            continue
                    self._raise_for_stream_status(response)

                    bytes_before = bytes_yielded
                    block_skip = self._compute_window_block_skip(
                        response.status, is_encrypted, bytes_before, block_start
                    )
                    async for chunk in self._iter_window_chunks(
                        response, is_encrypted, key_bytes, bytes_before, block_start
                    ):
                        bytes_yielded += len(chunk)
                        has_yielded_bytes = True
                        yield chunk

                    received = (bytes_yielded - bytes_before) + block_skip
                    if (
                        response.status == 200
                        or received < _RANGE_WINDOW
                        or self._is_content_range_eof(response.headers, window_end)
                    ):
                        return
                    attempt = 0
                    retry_delay = 0.0

            except asyncio.CancelledError:
                raise
            except (ClientPayloadError, ServerDisconnectedError) as err:
                attempt, retry_delay = self._handle_stream_error(
                    err,
                    attempt,
                    max_retries,
                    bytes_yielded,
                    _TCP_DROP_DELAYS,
                    "dropped",
                )
            except TimeoutError as err:
                attempt, retry_delay = self._handle_stream_error(
                    err,
                    attempt,
                    max_retries,
                    bytes_yielded,
                    _STALL_DELAYS,
                    "stalled",
                )

    def _track_id_from_item_id(self, item_id: str) -> str:
        """Extract API track ID from item_id (may be track_id@station_id for My Wave)."""
        if RADIO_TRACK_ID_SEP in item_id:
            return item_id.split(RADIO_TRACK_ID_SEP, 1)[0]
        return item_id

    def _select_best_quality(
        self, download_infos: list[DownloadInfo], preferred_quality: str | None
    ) -> DownloadInfo | None:
        """
        Select the best quality download info based on user preference.

        Used as fallback when get-file-info is unavailable.

        :param download_infos: List of DownloadInfo objects.
        :param preferred_quality: User's quality preference (efficient/high/balanced/superb).
        :return: Best matching DownloadInfo or None.
        """
        if not download_infos:
            return None

        preferred_normalized = (preferred_quality or "").strip().lower()

        # Sort by bitrate descending
        sorted_infos: list[DownloadInfo] = sorted(
            download_infos,
            key=lambda x: x.bitrate_in_kbps or 0,
            reverse=True,
        )

        # Superb: Prefer FLAC. The legacy "lossless" alias still maps to Superb,
        # but we use an exact-match set so a stray value like "lossless_foo"
        # doesn't sneak in.
        if preferred_normalized in {QUALITY_SUPERB, "lossless"}:
            for codec in ("flac-mp4", "flac"):
                for info in sorted_infos:
                    if info.codec and info.codec.lower() == codec:
                        return info
            self.logger.warning(
                "Superb quality (FLAC) requested but not available; using best available"
            )
            return sorted_infos[0]

        # Efficient: Prefer lowest bitrate AAC/MP3
        if preferred_normalized == QUALITY_EFFICIENT:
            sorted_infos_asc: list[DownloadInfo] = sorted(
                download_infos,
                # ``or float('inf')`` (rather than the previous ``or 999``) makes
                # the sentinel unambiguous: 999 kbps is conceivably a real
                # bitrate, but no real Yandex stream reports infinity. Both
                # ``None`` and ``0`` (which Yandex emits for lossless FLAC) are
                # falsy and rank last so "efficient" never picks a lossless
                # stream over a known low-bitrate AAC.
                key=lambda x: x.bitrate_in_kbps or float("inf"),
            )
            for codec in ("aac-mp4", "aac", "he-aac-mp4", "he-aac", "mp3"):
                for info in sorted_infos_asc:
                    if info.codec and info.codec.lower() == codec:
                        return info
            return sorted_infos_asc[0]

        # High: Prefer high bitrate MP3 (~320kbps)
        if preferred_normalized == QUALITY_HIGH:
            high_quality_mp3 = [
                info
                for info in sorted_infos
                if info.codec
                and info.codec.lower() == "mp3"
                and info.bitrate_in_kbps
                and info.bitrate_in_kbps >= 256
            ]
            if high_quality_mp3:
                return high_quality_mp3[0]

            for info in sorted_infos:
                if info.codec and info.codec.lower() == "mp3":
                    return info

            for info in sorted_infos:
                if info.codec and info.codec.lower() not in ("flac", "flac-mp4"):
                    return info

            return sorted_infos[0]

        # Balanced (default): Prefer ~192kbps AAC
        balanced_infos = [
            info
            for info in sorted_infos
            if info.bitrate_in_kbps and 128 <= info.bitrate_in_kbps <= 256
        ]
        if balanced_infos:
            for codec in ("aac-mp4", "aac", "he-aac-mp4", "he-aac", "mp3"):
                for info in balanced_infos:
                    if info.codec and info.codec.lower() == codec:
                        return info
            return balanced_infos[0]

        return sorted_infos[0] if sorted_infos else None

    def _get_content_type(self, codec: str | None) -> tuple[ContentType, ContentType]:
        """
        Determine content_type and codec_type from Yandex API codec string.

        Parses the codec string automatically:
        - Simple codecs ("flac", "mp3", "aac") → (ContentType.<codec>, UNKNOWN)
        - Compound "codec-container" ("flac-mp4", "aac-mp4") →
          (ContentType.<codec>, ContentType.<codec>)

        content_type always reflects the audio codec (not the container),
        so MA's is_lossless() correctly identifies lossless streams and
        ffmpeg gets the right decoder name via codec_type.

        :param codec: Codec string from Yandex API (e.g. "flac-mp4", "mp3").
        :return: Tuple of (content_type, codec_type).
        """
        if not codec:
            return ContentType.UNKNOWN, ContentType.UNKNOWN

        codec_lower = codec.lower()

        # Strip container suffix: "flac-mp4" → "flac", "he-aac-mp4" → "he-aac"
        has_container = codec_lower.endswith("-mp4")
        audio_part = codec_lower[:-4] if has_container else codec_lower

        # Normalize aliases (he-aac → aac, mpeg → mp3)
        audio_part = _CODEC_ALIASES.get(audio_part, audio_part)

        try:
            content_type = ContentType(audio_part)
        except ValueError:
            self.logger.debug("Unknown codec from Yandex API: %s", codec)
            return ContentType.UNKNOWN, ContentType.UNKNOWN

        # For compound formats, set codec_type so ffmpeg knows the decoder
        codec_type = content_type if has_container else ContentType.UNKNOWN
        return content_type, codec_type

    def _build_audio_format(
        self,
        codec: str | None,
        *,
        bit_rate: int = 0,
        sample_rate: int = 0,
        bit_depth: int = 0,
    ) -> AudioFormat:
        """
        Build AudioFormat from codec string and optional stream metadata.

        Values of 0 mean "unknown — let MA/ffmpeg detect from the actual stream".
        Pass real values from the API response when available.

        :param codec: Codec string from Yandex API.
        :param bit_rate: Bitrate in kbps (0 = unknown).
        :param sample_rate: Sample rate in Hz (0 = unknown, detect from stream).
        :param bit_depth: Bit depth (0 = unknown, detect from stream).
        :return: Configured AudioFormat instance.
        """
        content_type, codec_type = self._get_content_type(codec)
        kwargs: dict[str, Any] = {
            "content_type": content_type,
            "codec_type": codec_type,
        }
        # Only pass non-zero values; AudioFormat defaults to 44100/16 which
        # MA/ffmpeg rely on.  Passing 0 would override those defaults.
        if bit_rate:
            kwargs["bit_rate"] = bit_rate
        if sample_rate:
            kwargs["sample_rate"] = sample_rate
        if bit_depth:
            kwargs["bit_depth"] = bit_depth
        return AudioFormat(**kwargs)

    @staticmethod
    def _parse_flac_streaminfo(header: bytes) -> tuple[int, int]:
        """
        Extract sample_rate and bit_depth from FLAC STREAMINFO block.

        FLAC format: 4-byte magic "fLaC", then metadata blocks.
        STREAMINFO is always the first block (type 0), 34 bytes payload.
        Bytes 10-17 of STREAMINFO contain sample_rate (20 bits),
        channels (3 bits), bit_depth (5 bits), total samples (36 bits).

        :param header: First 42+ bytes of the FLAC stream.
        :return: (sample_rate, bit_depth) or (0, 0) on parse failure.
        """
        if len(header) < 42 or header[:4] != b"fLaC":
            return 0, 0
        # STREAMINFO payload: 4 magic + 4 block header = 8 byte offset, 34 bytes long
        # Bytes 10-13 of payload: sample_rate(20) | channels(3) | bps(5) | total(4 high)
        payload = header[8:]  # skip "fLaC" + block header
        if len(payload) < 34:
            return 0, 0
        val = int.from_bytes(payload[10:14], "big")
        sample_rate = (val >> 12) & 0xFFFFF
        bit_depth = ((val >> 4) & 0x1F) + 1
        return sample_rate, bit_depth

    @staticmethod
    def _parse_mp4_audio_params(header: bytes) -> tuple[int, int]:
        """
        Extract sample_rate and bit_depth from MP4/fMP4 container.

        Scans for the 'dfLa' (FLAC-in-MP4) box, or falls back to parsing
        the AudioSampleEntry in an 'mp4a' box to read sample size and sample rate.

        :param header: First 8-32 KB of the MP4 stream.
        :return: (sample_rate, bit_depth) or (0, 0) if not found.
        """
        # Quick scan for dfLa box (FLAC-in-MP4: contains FLAC STREAMINFO)
        dfl_pos = header.find(b"dfLa")
        if dfl_pos >= 4:
            # dfLa box layout after "dfLa" type:
            #   4 bytes version/flags
            #   4 bytes STREAMINFO block header (type byte + 3-byte length)
            #   34 bytes STREAMINFO payload
            payload_start = dfl_pos + 4 + 4 + 4  # after type + version/flags + block header
            payload = header[payload_start:]
            if len(payload) >= 34:
                val = int.from_bytes(payload[10:14], "big")
                sample_rate = (val >> 12) & 0xFFFFF
                bit_depth = ((val >> 4) & 0x1F) + 1
                if 8000 <= sample_rate <= 384000 and 1 <= bit_depth <= 32:
                    return sample_rate, bit_depth

        # Scan for mp4a AudioSampleEntry (AAC/generic audio in MP4)
        mp4a_pos = header.find(b"mp4a")
        if mp4a_pos >= 4:
            # AudioSampleEntry: 4-byte size, "mp4a", 6 reserved, 2 data_ref,
            # 2 version, 2 revision, 4 vendor, 2 channels, 2 sample_size,
            # 2 compression_id, 2 packet_size, 4 sample_rate (16.16 fixed-point)
            entry_start = mp4a_pos + 4  # after "mp4a"
            entry = header[entry_start:]
            if len(entry) >= 28:
                sample_size = int.from_bytes(entry[18:20], "big")
                sr_fixed = int.from_bytes(entry[24:28], "big")
                sample_rate = sr_fixed >> 16
                bit_depth = max(0, sample_size)
                if 8000 <= sample_rate <= 384000:
                    return sample_rate, bit_depth

        return 0, 0

    async def _probe_stream_params(
        self, url: str, codec: str, *, decryption_key: str | None = None
    ) -> tuple[int, int]:
        """
        Probe audio params by reading the first bytes of the stream.

        Makes a small Range request to read container/stream headers,
        then parses FLAC STREAMINFO or MP4 box structure.

        :param url: Stream URL.
        :param codec: Codec string from API (e.g. "flac-mp4", "flac").
        :param decryption_key: Hex AES key for encrypted stream headers.
        :return: (sample_rate, bit_depth) or (0, 0) if probing fails.
        """
        codec_lower = (codec or "").lower()
        # Determine how many bytes to read and which parser to use
        if codec_lower == "flac":
            probe_size = 64
            parser = self._parse_flac_streaminfo
        elif "-mp4" in codec_lower:
            probe_size = 32768  # MP4 moov/stsd can be further in
            parser = self._parse_mp4_audio_params
        else:
            return 0, 0  # lossy without container — let MA detect

        try:
            headers = {"Range": f"bytes=0-{probe_size - 1}"}
            async with self.mass.http_session.get(
                url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status not in (200, 206):
                    return 0, 0
                header_bytes = await resp.content.read(probe_size)
                if decryption_key:
                    decryptor = Cipher(
                        algorithms.AES(bytes.fromhex(decryption_key)), modes.CTR(bytes(16))
                    ).decryptor()
                    header_bytes = decryptor.update(header_bytes) + decryptor.finalize()
                self.logger.debug("Probe read %d bytes for codec=%s", len(header_bytes), codec)
                result = parser(header_bytes)
                self.logger.debug("Probe result: sample_rate=%d, bit_depth=%d", *result)
                return result
        except asyncio.CancelledError:
            raise
        except aiohttp.ClientError, TimeoutError, ValueError:
            self.logger.debug("Stream probe failed for codec=%s", codec)
            return 0, 0

    async def _refresh_stream_url(
        self,
        streamdetails: StreamDetails,
        http_status: int,
        bytes_yielded: int,
        attempt: int,
        max_retries: int,
    ) -> bool:
        """
        Re-fetch an expired stream URL (works for both raw and encraw).

        Updates streamdetails.data in-place with new URL (and key for encraw).

        :return: True on success, False if retries exhausted.
        """
        if attempt >= max_retries:
            return False
        data = streamdetails.data
        track_id = self._track_id_from_item_id(streamdetails.item_id)
        self.logger.warning(
            "Stream URL expired (HTTP %d) at %d bytes (attempt %d/%d) — re-fetching",
            http_status,
            bytes_yielded,
            attempt + 1,
            max_retries,
        )
        with request_priority(RequestPriority.HIGH):
            file_info = await self.client.get_track_file_info(
                track_id,
                quality=data["fi_quality"],
                codecs=data["fi_codecs"],
                transport=data.get("transport", TRANSPORT_RAW),
            )
        if file_info and file_info.get("url"):
            data["url"] = file_info["url"]
            if "decryption_key" in data and file_info.get("key"):
                data["decryption_key"] = file_info["key"]
            return True
        return False

    async def _decrypt_response_stream(
        self,
        response: Any,
        key_bytes: bytes,
        block_size: int,
        bytes_delivered: int,
    ) -> AsyncGenerator[bytes]:
        """
        Decrypt one HTTP response and yield plaintext chunks.

        Aligns the AES-CTR counter to the correct block for resumption.
        If the server ignores a Range header (200 instead of 206), resets the
        counter to 0 and skips the already-delivered prefix transparently.

        :param response: aiohttp ClientResponse (open context manager).
        :param key_bytes: Raw AES key bytes.
        :param block_size: AES block size (16 for CTR mode).
        :param bytes_delivered: Total plaintext bytes already sent to the caller.
        :return: Async generator yielding decrypted audio bytes.
        """
        block_start = (bytes_delivered // block_size) * block_size
        block_skip = bytes_delivered - block_start

        if block_start > 0 and response.status == 200:
            self.logger.warning(
                "Server ignored Range header at %d bytes (200 instead of 206)"
                " — restarting decrypt from position 0, skipping %d already-sent bytes",
                block_start,
                bytes_delivered,
            )
            block_skip = bytes_delivered
            block_num = (0).to_bytes(block_size, "big")
        else:
            block_num = (block_start // block_size).to_bytes(block_size, "big")

        decryptor = Cipher(algorithms.AES(key_bytes), modes.CTR(block_num)).decryptor()
        carry_skip = block_skip
        async for chunk in response.content.iter_chunked(_CHUNK_SIZE):
            decrypted = decryptor.update(chunk)
            if carry_skip > 0:
                skip = min(carry_skip, len(decrypted))
                decrypted = decrypted[skip:]
                carry_skip -= skip
            if decrypted:
                yield decrypted
        final = decryptor.finalize()
        if final:
            yield final

    def _handle_stream_error(
        self,
        err: Exception,
        attempt: int,
        max_retries: int,
        bytes_yielded: int,
        delays: tuple[float, ...],
        label: str,
    ) -> tuple[int, float]:
        """
        Increment retry counter, log a warning, or raise if retries are exhausted.

        :param err: The exception that caused the retry.
        :param attempt: Current retry attempt count (0-based).
        :param max_retries: Maximum number of retries allowed.
        :param bytes_yielded: Bytes delivered so far (for log context).
        :param delays: Backoff delay sequence to pick from.
        :param label: Short verb describing the failure (e.g. "dropped", "stalled").
        :return: (new_attempt, retry_delay) tuple when retrying.
        :raises MediaNotFoundError: When attempt count exceeds max_retries.
        """
        delay = delays[min(attempt, len(delays) - 1)]
        attempt += 1
        if attempt <= max_retries:
            self.logger.warning(
                "Stream %s at %d bytes (attempt %d/%d) — retrying",
                label,
                bytes_yielded,
                attempt,
                max_retries,
            )
            return attempt, delay
        raise MediaNotFoundError(f"Stream {label} after retries were exhausted") from err

    @staticmethod
    def _parse_content_range_total(headers: Any) -> int | None:
        """
        Parse the total resource byte length from a ``Content-Range`` header.

        Handles both ``206`` (``bytes 0-9/45000000``) and ``416``
        (``bytes */45000000``) responses. Returns ``None`` if absent or malformed.
        """
        content_range = headers.get("Content-Range", "")
        if not content_range.startswith("bytes "):
            return None
        try:
            _, range_spec = content_range.split(" ", 1)
            _, total_str = range_spec.split("/", 1)
        except ValueError:
            return None
        total_str = total_str.strip()
        return int(total_str) if total_str.isdigit() else None

    @staticmethod
    def _is_content_range_eof(headers: Any, window_end: int) -> bool:
        """
        Return True when Content-Range indicates *window_end* reached the last file byte.

        Parses ``Content-Range: bytes start-end/total`` and checks whether
        ``window_end >= total - 1``.  Returns False on any malformed header so
        the caller falls back to the next window safely.
        """
        total = YandexMusicStreamingManager._parse_content_range_total(headers)
        return total is not None and window_end >= total - 1

    @staticmethod
    def _parse_id3v2_size(header: bytes) -> int:
        """
        Return the total ID3v2 tag byte length from the 10-byte file header.

        Returns ``0`` if the header is not a valid ID3v2 tag.
        """
        if (
            len(header) < _ID3V2_HEADER_SIZE
            or header[:3] != b"ID3"
            or header[3] >= 0xFF
            or header[4] >= 0xFF
            or any(b >= 0x80 for b in header[6:10])
        ):
            return 0
        tag_size = (header[6] << 21) | (header[7] << 14) | (header[8] << 7) | header[9]
        footer_size = _ID3V2_HEADER_SIZE if (header[5] & 0x10) != 0 else 0
        return _ID3V2_HEADER_SIZE + tag_size + footer_size

    async def _probe_seek_file_info(self, streamdetails: StreamDetails) -> tuple[int | None, int]:
        """
        Probe file size and ID3v2 audio start offset for proportional seeking.

        Makes a minimal 10-byte Range request to obtain the actual file size from
        ``Content-Range`` (or ``Content-Length``) and any leading ID3v2 tag size.

        :param streamdetails: Stream details containing CDN URL and metadata.
        :return: ``(file_size, audio_start)`` or ``(None, 0)`` if probing fails.
        """
        data = streamdetails.data
        cached_size = data.get("file_size")
        if isinstance(cached_size, int) and cached_size > 0:
            cached_start = data.get("audio_start")
            audio_start = cached_start if isinstance(cached_start, int) and cached_start >= 0 else 0
            return cached_size, audio_start
        if streamdetails.size and streamdetails.size > 0:
            return streamdetails.size, 0

        for attempt in range(2):
            try:
                async with self.mass.http_session.get(
                    data["url"],
                    headers={"Range": f"bytes=0-{_ID3V2_HEADER_SIZE - 1}"},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status in (401, 403, 410):
                        if await self._refresh_stream_url(
                            streamdetails, resp.status, 0, attempt, 1
                        ):
                            continue
                        return None, 0
                    if resp.status == 206:
                        total = self._parse_content_range_total(resp.headers)
                        header = await resp.content.read(_ID3V2_HEADER_SIZE)
                    elif resp.status == 200:
                        content_length = resp.headers.get("Content-Length", "").strip()
                        total = int(content_length) if content_length.isdigit() else None
                        header = await resp.content.read(_ID3V2_HEADER_SIZE)
                    else:
                        return None, 0

                    if not total or total <= 0:
                        return None, 0
                    id3_size = self._parse_id3v2_size(header)
                    audio_start = id3_size if 0 < id3_size < total else 0
                    data["file_size"] = total
                    data["audio_start"] = audio_start
                    streamdetails.size = total
                    return total, audio_start
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                self.logger.debug("Seek file-size probe failed: %s", err)
                return None, 0
        return None, 0

    async def _iter_raw_response(
        self,
        response: Any,
        bytes_delivered: int,
        block_start: int,
    ) -> AsyncGenerator[bytes]:
        """
        Yield raw (unencrypted) chunks from one HTTP response.

        If the server ignored the Range header (200 instead of 206), skips the
        already-delivered prefix transparently.

        :param response: aiohttp ClientResponse (open context manager).
        :param bytes_delivered: Total bytes already sent to the caller.
        :param block_start: Requested Range start offset.
        :return: Async generator yielding raw audio bytes.
        """
        range_ignored = response.status == 200 and block_start > 0
        skip_bytes = bytes_delivered if range_ignored else 0
        async for raw_chunk in response.content.iter_chunked(_CHUNK_SIZE):
            if skip_bytes > 0:
                if len(raw_chunk) <= skip_bytes:
                    skip_bytes -= len(raw_chunk)
                    continue
                raw_chunk = raw_chunk[skip_bytes:]  # noqa: PLW2901
                skip_bytes = 0
            if raw_chunk:
                yield raw_chunk

    async def _handle_expired_url(
        self,
        streamdetails: StreamDetails,
        response_status: int,
        bytes_yielded: int,
        attempt: int,
        max_retries: int,
    ) -> bytes:
        """
        Handle URL expiry (401/403/410) by refreshing and returning updated key.

        :return: Updated AES key bytes for encrypted streams, or empty ``bytes``
            for raw streams.
        :raises MediaNotFoundError: When refresh fails or retries are exhausted.
        """
        if not await self._refresh_stream_url(
            streamdetails,
            response_status,
            bytes_yielded,
            attempt,
            max_retries,
        ):
            raise MediaNotFoundError(
                f"Stream URL expired (HTTP {response_status}) after retries exhausted"
            )
        data = streamdetails.data
        if "decryption_key" in data:
            try:
                return bytes.fromhex(data["decryption_key"])
            except ValueError as err:
                raise MediaNotFoundError(f"Invalid decryption key: {err}") from err
        return b""

    @staticmethod
    def _validate_encryption_key(data: dict[str, Any]) -> tuple[bool, bytes | None]:
        """
        Validate and extract encryption parameters from stream data.

        :return: (is_encrypted, key_bytes) tuple.
        :raises MediaNotFoundError: If AES key length is invalid.
        """
        if "decryption_key" not in data:
            return False, None
        try:
            key_bytes = bytes.fromhex(data["decryption_key"])
        except ValueError as err:
            raise MediaNotFoundError(f"Invalid decryption key: {err}") from err
        if len(key_bytes) not in (16, 24, 32):
            raise MediaNotFoundError(f"Unsupported AES key length: {len(key_bytes)} bytes")
        return True, key_bytes

    @staticmethod
    def _raise_for_stream_status(response: Any) -> None:
        """Raise MediaNotFoundError without leaking the signed CDN URL on HTTP error."""
        try:
            response.raise_for_status()
        except Exception as err:
            # Do not embed err.__str__ — aiohttp's ClientResponseError includes the
            # signed CDN URL, which carries an expiring signature.
            raise MediaNotFoundError(f"Failed to fetch stream: HTTP {response.status}") from err

    @staticmethod
    def _compute_window_block_skip(
        response_status: int, is_encrypted: bool, bytes_before: int, block_start: int
    ) -> int:
        """Compute prefix bytes skipped in the current window response."""
        if is_encrypted:
            return bytes_before - block_start
        return bytes_before if response_status == 200 and block_start > 0 else 0

    def _iter_window_chunks(
        self,
        response: Any,
        is_encrypted: bool,
        key_bytes: bytes | None,
        bytes_before: int,
        block_start: int,
    ) -> AsyncGenerator[bytes]:
        """Return the chunk generator for one decrypted or raw HTTP window."""
        if is_encrypted:
            if key_bytes is None:
                raise MediaNotFoundError("Missing decryption key")
            return self._decrypt_response_stream(response, key_bytes, _AES_BLOCK_SIZE, bytes_before)
        return self._iter_raw_response(response, bytes_before, block_start)

    async def _resolve_initial_seek_offset(
        self,
        streamdetails: StreamDetails,
        seek_position: int,
        is_encrypted: bool,
    ) -> tuple[int, int, int]:
        """
        Resolve initial seek byte offset, item duration, and audio start offset.

        :param streamdetails: Stream details for the track or chapter.
        :param seek_position: Requested seek position in seconds.
        :param is_encrypted: Whether the stream uses AES encryption.
        :return: ``(initial_byte_offset, duration, audio_start)`` tuple.
        """
        duration = int(streamdetails.duration or 0)
        if seek_position > 0 and not is_encrypted and duration > 0:
            file_size, audio_start = await self._probe_seek_file_info(streamdetails)
        else:
            file_size, audio_start = streamdetails.size, 0
        initial_offset = self._calculate_seek_offset(
            streamdetails.data,
            seek_position,
            is_encrypted,
            duration=duration,
            file_size=file_size,
            audio_start=audio_start,
        )
        return initial_offset, duration, audio_start

    def _resolve_416_seek_offset(
        self,
        streamdetails: StreamDetails,
        headers: Any,
        seek_position: int,
        is_encrypted: bool,
        bytes_yielded: int,
        seek_416_retries: int,
        duration: int,
        audio_start: int,
    ) -> int:
        """
        Choose a safe retry byte offset after HTTP 416 on an initial seek.

        :return: Recalculated proportional byte offset, or ``0`` to restart cleanly.
        """
        next_offset = 0
        if seek_416_retries == 1 and duration > 0:
            total_bytes = self._parse_content_range_total(headers)
            if total_bytes and total_bytes > 0:
                streamdetails.data["file_size"] = total_bytes
                streamdetails.size = total_bytes
                recalculated = self._calculate_seek_offset(
                    streamdetails.data,
                    seek_position,
                    is_encrypted,
                    duration=duration,
                    file_size=total_bytes,
                    audio_start=audio_start,
                )
                if recalculated < bytes_yielded:
                    next_offset = recalculated
        self.logger.warning(
            "Seek offset %d rejected (HTTP 416) — retrying at %d bytes",
            bytes_yielded,
            next_offset,
        )
        return next_offset

    def _calculate_seek_offset(
        self,
        data: dict[str, Any],
        seek_position: int,
        is_encrypted: bool,
        *,
        duration: int = 0,
        file_size: int | None = None,
        audio_start: int = 0,
    ) -> int:
        """
        Calculate initial byte offset for raw transport seeking.

        Prefers proportional mapping from the actual file size and duration so
        VBR/speech files do not overshoot or trigger HTTP 416; falls back to the
        nominal ``bit_rate`` estimate when file size or duration is unknown.

        :param data: Stream data dict (may contain ``bit_rate`` in kbps).
        :param seek_position: Seek offset in seconds.
        :param is_encrypted: Whether the stream uses AES encryption.
        :param duration: Total item duration in seconds (0 if unknown).
        :param file_size: Actual file size in bytes (None if unknown).
        :param audio_start: Byte offset where audio frames begin (after ID3v2).
        :return: Byte offset to start streaming from (0 if not applicable).
        """
        if seek_position <= 0 or is_encrypted:
            return 0
        if file_size is not None and file_size > 0 and duration > 0:
            safe_start = audio_start if 0 <= audio_start < file_size else 0
            audio_bytes = file_size - safe_start
            tail_margin = min(_MIN_SEEK_TAIL_BYTES, audio_bytes // 10)
            max_offset = max(safe_start, file_size - max(tail_margin, 1))
            ratio = min(seek_position / duration, 1.0)
            byte_offset = min(safe_start + int(audio_bytes * ratio), max_offset)
            self.logger.debug(
                "Seeking to %ds/%ds: byte offset %d (file_size %d, audio_start %d)",
                seek_position,
                duration,
                byte_offset,
                file_size,
                safe_start,
            )
            return byte_offset
        bit_rate = data.get("bit_rate") or 0
        if not bit_rate:
            return 0
        byte_offset = seek_position * bit_rate * 1000 // 8
        if file_size is not None and file_size > 0:
            tail_margin = min(_MIN_SEEK_TAIL_BYTES, file_size // 10)
            byte_offset = min(byte_offset, max(0, file_size - max(tail_margin, 1)))
        self.logger.debug(
            "Seeking to %ds: byte offset %d (bitrate %d kbps)",
            seek_position,
            byte_offset,
            bit_rate,
        )
        return byte_offset
