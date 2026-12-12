"""Recognize selected live inputs using local acoustic fingerprints."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

import aiohttp
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, MediaType, ProviderFeature
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.streamdetails import StreamMetadata
from yarl import URL

from music_assistant.controllers.metadata.constants import CONF_ENABLE_RADIO_METADATA_LOOKUP
from music_assistant.helpers.throttle_retry import parse_retry_after
from music_assistant.models.audio_analysis_provider import AudioAnalysisProvider
from music_assistant.models.media_capabilities import AudioSourceMixin

from .extract import extract

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.provider import ProviderManifest
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

CAPTURE_LENGTHS = (3, 5, 10, 15)
SHORT_CAPTURE_LENGTHS = (1, 2, 3, 5, 10, 15)
MATCH_INTERVAL = 30
MIN_MATCH_INTERVAL = 20
MAX_MATCH_INTERVAL = 60
CONF_MATCH_INTERVAL = "match_interval"
CONF_SHORT_CAPTURES = "experimental_short_captures"
RETRY_INTERVAL = 5
MAX_RESPONSE_BYTES = 65536
MAX_CAPTURE_BYTES = 16 * 1024 * 1024


@dataclass
class LiveSession:
    """Bounded state for one selected live input."""

    sample_rate: int
    channels: int
    encoding: str
    frame_bytes: int
    placeholder: StreamMetadata
    short_capture: bool = False
    buffer: bytearray = field(default_factory=bytearray)
    elapsed_bytes: int = 0
    last_capture: int = 0
    capture_index: int = 0
    capture_start: int | None = None
    interval: float = RETRY_INTERVAL
    match_interval: float | None = None
    task: asyncio.Task[None] | None = None
    stopped: bool = False
    metadata: StreamMetadata | None = None
    artwork_key: tuple[str, str, str | None] | None = None
    artwork_generation: int = 0
    artwork_task: asyncio.Task[None] | None = None
    artwork_tasks: set[asyncio.Task[None]] = field(default_factory=set)


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the live fingerprint recognizer."""
    return FingerprintRecognizer(mass, manifest, config)


def _parse_metadata(
    body: bytes, placeholder: StreamMetadata, capture_seconds: float, captured_at: float
) -> tuple[bool, StreamMetadata, float | None]:
    result = json.loads(body)
    if not isinstance(result, dict):
        raise TypeError("Invalid fingerprint response")
    status = result.get("status")
    if status in ("no_match", "ambiguous") and result.get("match") is None:
        return False, placeholder, None
    if status != "matched" or not isinstance(match := result.get("match"), dict):
        raise ValueError("Invalid fingerprint status")
    data = match.get("metadata")
    if not isinstance(data, dict) or not isinstance(data.get("title"), str):
        raise TypeError("Invalid fingerprint match metadata")
    artists = data.get("artists")
    if not isinstance(artists, list) or not all(isinstance(item, str) for item in artists):
        raise ValueError("Invalid fingerprint artist credits")
    album = data.get("album")
    if album is not None and not isinstance(album, str):
        raise ValueError("Invalid fingerprint album")
    metadata = StreamMetadata(title=data["title"], artist=", ".join(artists) or None, album=album)
    duration, offset = data.get("duration"), match.get("offset_seconds")
    if (
        isinstance(duration, (int, float))
        and not isinstance(duration, bool)
        and isinstance(offset, (int, float))
        and not isinstance(offset, bool)
        and 1 <= duration <= 1800
        and offset >= -0.1
        and offset + capture_seconds <= duration + 3
    ):
        position = min(duration, max(0.0, offset + capture_seconds))
        metadata.duration = round(duration)
        metadata.elapsed_time = round(position)
        metadata.elapsed_time_last_updated = captured_at
        return (
            True,
            metadata,
            max(RETRY_INTERVAL, min(MAX_MATCH_INTERVAL, duration - position + CAPTURE_LENGTHS[0])),
        )
    return True, metadata, None


def _configured_match_interval(config: ProviderConfig) -> int:
    value = config.get_value(CONF_MATCH_INTERVAL, MAX_MATCH_INTERVAL)
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not MIN_MATCH_INTERVAL <= value <= MAX_MATCH_INTERVAL
    ):
        raise ValueError("Invalid recognition interval")
    return value


def _reset_capture(session: LiveSession) -> None:
    if session.capture_start is not None:
        session.buffer.clear()
    session.capture_start = None
    session.capture_index = 0


def _advance_capture(session: LiveSession, *, empty: bool = False) -> None:
    if empty and not session.short_capture:
        session.capture_index = 0
        session.interval = MATCH_INTERVAL
    else:
        lengths = SHORT_CAPTURE_LENGTHS if session.short_capture else CAPTURE_LENGTHS
        was_longest = session.capture_index == len(lengths) - 1
        session.capture_index = min(session.capture_index + 1, len(lengths) - 1)
        session.interval = (
            MATCH_INTERVAL if was_longest else 1 if session.short_capture else RETRY_INTERVAL
        )
        if was_longest and session.short_capture:
            _reset_capture(session)
    session.match_interval = None


async def _read_response(response: aiohttp.ClientResponse) -> bytes:
    body = bytearray()
    async for chunk in response.content.iter_chunked(8192):
        body.extend(chunk)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError("Fingerprint response exceeds the size limit")
    return bytes(body)


class FingerprintRecognizer(AudioAnalysisProvider):
    """Identify audio sources without retaining or transmitting audio."""

    media_types = frozenset({MediaType.AUDIO_SOURCE})

    async def handle_async_init(self) -> None:
        """Validate the recognition server and credentials."""
        self._live: dict[str, LiveSession] = {}
        self._request_lock = asyncio.Lock()
        self._next_request = 0.0
        self._disabled = False
        value = self.get_setup_value("server_url")
        if not isinstance(value, str) or not value:
            raise InvalidDataError("A fingerprint server URL is required")
        url = URL(value)
        local_http = url.scheme == "http" and url.host in ("localhost", "127.0.0.1", "::1")
        if (
            not url.host
            or (url.scheme != "https" and not local_http)
            or url.user is not None
            or url.query_string
            or url.fragment
        ):
            raise InvalidDataError("Use HTTPS without URL credentials, query or fragment")
        self._url = str(url).rstrip("/") + "/api/v1/dejavu/recognize/landmarks"
        key = self.get_setup_value("api_key")
        if not isinstance(key, str) or not key.strip():
            raise InvalidDataError("A fingerprint recognition API key is required")
        self._headers = {"X-API-Key": key}
        application_key = self.get_setup_value("application_key")
        if isinstance(application_key, str) and application_key:
            self._headers["X-Application-Key"] = application_key
        self._short_captures = False
        if self.config.get_value(CONF_SHORT_CAPTURES, False):
            capabilities_url = str(url).rstrip("/") + "/api/v1/dejavu/recognize/capabilities"
            async with self.mass.http_session.get(
                capabilities_url,
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=10),
                allow_redirects=False,
            ) as response:
                if response.status == 404:
                    self.logger.warning("Fingerprint server does not support short captures")
                else:
                    response.raise_for_status()
                    result = json.loads(await _read_response(response))
                    if (
                        not isinstance(result, dict)
                        or type(result.get("recognition_landmarks_version")) is not int
                        or result["recognition_landmarks_version"] not in (1, 2)
                    ):
                        raise InvalidDataError("Invalid fingerprint recognition capabilities")
                    self._short_captures = result["recognition_landmarks_version"] == 2
                    if not self._short_captures:
                        self.logger.warning(
                            "Experimental short captures are disabled on the server"
                        )

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return server credentials and explicitly selected live sources."""
        options: list[ConfigValueOption] = []
        for provider in self.mass.providers:
            if not isinstance(provider, AudioSourceMixin) or (
                ProviderFeature.AUDIO_SOURCE not in provider.supported_features
            ):
                continue
            sources = await provider.get_audio_sources()
            options.extend(
                ConfigValueOption(
                    f"{provider.instance_id}|{source.item_id}",
                    title=f"{provider.name}: {source.name}",
                )
                for source in sources
            )
        return (
            ConfigEntry(
                key="sources",
                type=ConfigEntryType.STRING,
                multi_value=True,
                required=False,
                default_value=[],
                options=options,
            ),
            ConfigEntry(
                key=CONF_MATCH_INTERVAL,
                type=ConfigEntryType.INTEGER,
                default_value=MAX_MATCH_INTERVAL,
                range=(MIN_MATCH_INTERVAL, MAX_MATCH_INTERVAL),
                advanced=True,
                validate=lambda value: (
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and MIN_MATCH_INTERVAL <= value <= MAX_MATCH_INTERVAL
                ),
            ),
            ConfigEntry(
                key=CONF_SHORT_CAPTURES,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                advanced=True,
            ),
        )

    async def update_config(self, config: ProviderConfig, changed_keys: set[str]) -> None:
        """Apply recognition interval changes without interrupting active sessions."""
        interval_key = f"values/{CONF_MATCH_INTERVAL}"
        if interval_key in changed_keys:
            interval = _configured_match_interval(config)
            for session in self._live.values():
                if session.match_interval is not None:
                    session.interval = min(session.match_interval, interval)
        await super().update_config(config, changed_keys - {interval_key})

    async def process_pcm_chunk(self, session_id: str, pcm_chunk: bytes) -> None:
        """Copy a bounded capture without blocking the live stream."""
        session = self._live.get(session_id)
        if session is None or session.stopped or self._disabled:
            return
        if len(pcm_chunk) % session.frame_bytes:
            self.logger.warning("Invalid PCM frame alignment for live recognition")
            return
        if len(pcm_chunk) > 2 * session.sample_rate * session.frame_bytes:
            self.logger.warning("Live recognition received an oversized PCM chunk")
            return
        session.elapsed_bytes += len(pcm_chunk)
        max_bytes = CAPTURE_LENGTHS[-1] * session.sample_rate * session.frame_bytes
        if session.capture_start is None:
            session.buffer.extend(pcm_chunk)
            if len(session.buffer) > max_bytes:
                del session.buffer[: len(session.buffer) - max_bytes]
            buffer_start = session.elapsed_bytes - len(session.buffer)
        else:
            session.buffer.extend(pcm_chunk[: max_bytes - len(session.buffer)])
            buffer_start = session.capture_start
        if session.task and not session.task.done():
            return
        lengths = SHORT_CAPTURE_LENGTHS if session.short_capture else CAPTURE_LENGTHS
        capture_bytes = lengths[session.capture_index] * session.sample_rate * session.frame_bytes
        interval = session.interval * session.sample_rate * session.frame_bytes
        if len(session.buffer) < capture_bytes:
            return
        if session.last_capture and session.elapsed_bytes - session.last_capture < interval:
            return
        if time.monotonic() < self._next_request:
            return
        if session.short_capture and session.capture_start is None:
            session.capture_start = session.elapsed_bytes - capture_bytes
            del session.buffer[: session.capture_start - buffer_start]
            buffer_start = session.capture_start
        if session.capture_start is None:
            capture_end = session.elapsed_bytes
            pcm = bytes(session.buffer[-capture_bytes:])
        else:
            capture_end = session.capture_start + capture_bytes
            start_index = session.capture_start - buffer_start
            if capture_end > buffer_start + len(session.buffer):
                return
            pcm = bytes(session.buffer[start_index : start_index + capture_bytes])
        previous_capture = session.last_capture
        session.last_capture = capture_end
        captured_at = time.time() - (
            (session.elapsed_bytes - capture_end) / (session.sample_rate * session.frame_bytes)
        )
        session.task = self.mass.create_task(
            self._recognize(
                session_id,
                session,
                pcm,
                captured_at,
                previous_capture,
            )
        )

    async def cancel(self, session_id: str) -> None:
        """Cancel recognition and release the input capture."""
        await self._close_session(session_id)
        await super().cancel(session_id)

    async def _start_analysis(
        self, session_id: str, streamdetails: StreamDetails, audio_format: AudioFormat
    ) -> bool:
        """Accept only a selected source with a supported PCM format."""
        selected = self.config.get_value("sources") or []
        if isinstance(selected, str):
            selected = [selected]
        if not isinstance(selected, list):
            self.logger.warning("Invalid live source selection for fingerprint recognition")
            return False
        if f"{streamdetails.provider}|{streamdetails.item_id}" not in selected:
            return False
        encoding = f"pcm_{audio_format.content_type.value}"
        widths = {"pcm_s16le": 2, "pcm_s24le": 3, "pcm_s32le": 4, "pcm_f32le": 4, "pcm_f64le": 8}
        if (
            encoding not in widths
            or not 1 <= audio_format.channels <= 8
            or not (8000 <= audio_format.sample_rate <= 192000)
            or (
                CAPTURE_LENGTHS[-1]
                * audio_format.sample_rate
                * audio_format.channels
                * widths[encoding]
                > MAX_CAPTURE_BYTES
            )
        ):
            self.logger.warning("Unsupported live input format for fingerprint recognition")
            return False
        self._live[session_id] = LiveSession(
            sample_rate=audio_format.sample_rate,
            channels=audio_format.channels,
            encoding=encoding,
            frame_bytes=widths[encoding] * audio_format.channels,
            placeholder=streamdetails.stream_metadata or StreamMetadata(title="Live input"),
            short_capture=self._short_captures,
        )
        return True

    async def _finalize(self, session_id: str) -> None:
        """Release a completed live input without storing analysis data."""
        await self._close_session(session_id)

    async def _close_session(self, session_id: str) -> None:
        session = self._live.pop(session_id, None)
        if session is None:
            return
        session.stopped = True
        tasks = set(session.artwork_tasks)
        if session.task is not None:
            tasks.add(session.task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _show_metadata(
        self, session_id: str, session: LiveSession, metadata: StreamMetadata
    ) -> None:
        """Report current recognition and start its artwork lookup when needed."""
        if session.stopped:
            return
        key = (
            (metadata.artist, metadata.title, metadata.album)
            if metadata.artist and metadata.title
            else None
        )
        if key != session.artwork_key:
            if session.artwork_task is not None:
                session.artwork_task.cancel()
            session.artwork_key = key
            session.artwork_generation += 1
            session.artwork_task = None
        elif key is not None and session.metadata and session.metadata.image_url:
            metadata = replace(metadata, image_url=metadata.image_url or session.metadata.image_url)
        if not self.report_stream_metadata(session_id, metadata):
            session.stopped = True
            session.buffer.clear()
            if session.artwork_task is not None:
                session.artwork_task.cancel()
            return
        session.metadata = metadata
        if (
            key is not None
            and not metadata.image_url
            and session.artwork_task is None
            and self.mass.config.get_raw_core_config_value(
                self.mass.metadata.domain, CONF_ENABLE_RADIO_METADATA_LOOKUP, True
            )
        ):
            task = self.mass.create_task(
                self._enrich_artwork(session_id, session, key, session.artwork_generation)
            )
            session.artwork_task = task
            session.artwork_tasks.add(task)
            task.add_done_callback(session.artwork_tasks.discard)

    async def _enrich_artwork(
        self,
        session_id: str,
        session: LiveSession,
        key: tuple[str, str, str | None],
        generation: int,
    ) -> None:
        """Look up artwork for the current recognized track."""
        image, _, _ = await self.mass.metadata.get_image_url_by_name(
            artist_name=key[0], track_name=key[1], album_name=key[2]
        )
        if (
            not image
            or self._live.get(session_id) is not session
            or session.stopped
            or session.artwork_key != key
            or session.artwork_generation != generation
            or session.metadata is None
            or session.metadata.image_url
            or not self.mass.config.get_raw_core_config_value(
                self.mass.metadata.domain, CONF_ENABLE_RADIO_METADATA_LOOKUP, True
            )
        ):
            return
        metadata = replace(session.metadata, image_url=image)
        if self.report_stream_metadata(session_id, metadata):
            session.metadata = metadata
        else:
            session.stopped = True
            session.buffer.clear()
            if session.task is not None:
                session.task.cancel()

    async def _recognize(
        self,
        session_id: str,
        session: LiveSession,
        pcm: bytes,
        captured_at: float,
        previous_capture: int,
    ) -> None:
        try:
            payload = await self._run_offloaded(
                extract, pcm, session.sample_rate, session.channels, session.encoding
            )
            if not payload["fingerprints"]:
                self._show_metadata(session_id, session, session.placeholder)
                _advance_capture(session, empty=True)
                return
            if session.short_capture:
                payload["version"] = 2
            async with self._request_lock:
                if self._disabled:
                    return
                if time.monotonic() < self._next_request:
                    session.last_capture = previous_capture
                    return
                self._next_request = time.monotonic() + 2.1
                try:
                    async with self.mass.http_session.post(
                        self._url,
                        json=payload,
                        headers=self._headers,
                        timeout=aiohttp.ClientTimeout(total=20),
                        allow_redirects=False,
                    ) as response:
                        if response.status == 429 or response.status >= 500:
                            self._next_request = max(
                                self._next_request,
                                time.monotonic()
                                + max(60, parse_retry_after(response.headers.get("Retry-After"))),
                            )
                            if response.status >= 500 or session.short_capture:
                                _reset_capture(session)
                            self.logger.warning(
                                "Fingerprint recognition deferred: HTTP %s", response.status
                            )
                            return
                        if response.status in (401, 403):
                            self._disabled = True
                        response.raise_for_status()
                        body = await _read_response(response)
                except aiohttp.ClientError, TimeoutError:
                    if not self._disabled:
                        self._next_request = max(self._next_request, time.monotonic() + 60)
                    raise
            matched, metadata, next_interval = _parse_metadata(
                body,
                session.placeholder,
                len(pcm) / (session.frame_bytes * session.sample_rate),
                captured_at,
            )
            if matched:
                match_interval = _configured_match_interval(self.config)
                _reset_capture(session)
                session.match_interval = (
                    next_interval if next_interval is not None else MAX_MATCH_INTERVAL
                )
                session.interval = min(session.match_interval, match_interval)
            else:
                _advance_capture(session)
            self._show_metadata(session_id, session, metadata)
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError) as err:
            if session.short_capture:
                _reset_capture(session)
            self.logger.warning("Fingerprint recognition failed: %s", err)
