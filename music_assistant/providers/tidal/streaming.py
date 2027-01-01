"""Streaming operations for Tidal."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import quoteattr

import aiohttp
import defusedxml.ElementTree as DefusedET
from aiohttp import web
from music_assistant_models.enums import ContentType, StreamType
from music_assistant_models.errors import MediaNotFoundError, RetriesExhausted
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.helpers.aiohttp_client import encoded_request_url

from .atmos import DOLBY_ATMOS, atmos_audio_format
from .constants import CONF_QUALITY

if TYPE_CHECKING:
    from music_assistant_models.media_items import Track

    from .provider import TidalProvider

# Seconds of idle buffer after which a DASH manifest route is cleaned up.
# Each time ffmpeg fetches the manifest or a segment, the cleanup timer resets — so
# this is only an idle timeout applied AFTER active playback (or seeks)
# stops. Set to 300s so that seeks and queue transitions always land on
# a live route, even when the old ffmpeg process has been dead for
# minutes before the new one starts fetching.
_DASH_ROUTE_IDLE_BUFFER: int = 300
# Leave the route time to receive its first request after a queue reuses the URL.
_DASH_ROUTE_START_MARGIN = 30

# manifestMimeType values Tidal's playbackinfopostpaywall endpoint returns.
_MANIFEST_DASH = "application/dash+xml"
_MANIFEST_BTS = "application/vnd.tidal.bts"

# File names under a DASH route; media segments are served as "<number>.mp4".
_DASH_MANIFEST_NAME = "manifest.mpd"
_DASH_INIT_NAME = "init.mp4"
_DASH_SEGMENT_SUFFIX = ".mp4"

_DASH_SEGMENT_ATTEMPTS = 3
_DASH_SEGMENT_RETRY_DELAY = 0.25
_DASH_SEGMENT_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=10)

# ReplayGain 2.0 reference level; Tidal's replay gain values are relative to it.
_REPLAYGAIN_REFERENCE_LUFS = -18.0


def _loudness_from_gain(value: float | None) -> float | None:
    """Convert a ReplayGain value to absolute loudness in LUFS."""
    if value is None:
        return None
    return _REPLAYGAIN_REFERENCE_LUFS - value


class TidalStreamingManager:
    """Manages Tidal streaming operations."""

    def __init__(self, provider: TidalProvider):
        """Initialize streaming manager."""
        self.provider = provider
        self.api = provider.api
        self.mass = provider.mass

    async def get_stream_details(self, item_id: str) -> StreamDetails:
        """Get stream details for a track."""
        # 1. Try direct lookup
        try:
            track = await self.provider.get_track(item_id)
        except MediaNotFoundError:
            # 2. Fallback to ISRC-based resolution (also heals the library DB)
            live_id = await self.provider.resolve_live_track_id(item_id)
            if not live_id:
                raise MediaNotFoundError(f"Track {item_id} not found")
            track = await self.provider.get_track(live_id)

        quality = self.provider.config.get_value(CONF_QUALITY)

        # 3. Get playback info
        try:
            stream_data = await self._fetch_playback_info(track.item_id, quality)
        except MediaNotFoundError:
            # The track lookup is cached for days, so a track that churned after
            # being cached passes step 1 and the 404 first surfaces here. Heal
            # (also rewrites the stored mapping) and retry once with the live id.
            live_id = await self.provider.resolve_live_track_id(item_id)
            if not live_id or live_id == track.item_id:
                raise
            track = await self.provider.get_track(live_id)
            stream_data = await self._fetch_playback_info(live_id, quality)

        # 4. Parse stream URL
        manifest_type = stream_data.get("manifestMimeType", "")
        dash_route_lifetime = None
        if manifest_type == _MANIFEST_DASH and "manifest" in stream_data:
            url, dash_route_lifetime = self._register_dash_route(track, stream_data["manifest"])
            bts_codec = None
        else:
            url, bts_codec = self._get_direct_url(stream_data)

        # 5. Determine format
        audio_mode = stream_data.get("audioMode", "STEREO")
        if audio_mode == DOLBY_ATMOS:
            resolved_audio_format = atmos_audio_format()
        else:
            audio_quality = stream_data.get("audioQuality")
            if audio_quality in ("HIRES_LOSSLESS", "HI_RES_LOSSLESS", "LOSSLESS"):
                content_type = ContentType.FLAC
            elif codec := (bts_codec or stream_data.get("codec")):
                content_type = ContentType.try_parse(codec)
            else:
                content_type = ContentType.MP4
            resolved_audio_format = AudioFormat(
                content_type=content_type,
                sample_rate=stream_data.get("sampleRate", 44100),
                bit_depth=stream_data.get("bitDepth", 16),
                channels=2,
            )

        self.provider.play_reporting.register_stream(
            item_id=track.item_id,
            quality=stream_data.get("audioQuality", "LOSSLESS"),
            asset_presentation=stream_data.get("assetPresentation", "FULL"),
            audio_mode=audio_mode,
        )

        loudness: float | None = None
        loudness_album: float | None = None
        # the gain in the answer for an Atmos stream does not describe its audio
        if audio_mode != DOLBY_ATMOS:
            loudness = _loudness_from_gain(stream_data.get("trackReplayGain"))
            loudness_album = _loudness_from_gain(stream_data.get("albumReplayGain"))

        # a request for an Atmos edition that gets no Atmos stream is answered with its stereo
        # version, another track: what is kept of the audio goes under the id of that track
        stream_item_id = str(stream_data.get("trackId", track.item_id))
        if loudness is not None:
            self.mass.create_task(
                self.mass.streams.audio_analysis.set_track_loudness(
                    item_id=stream_item_id,
                    provider_instance_id_or_domain=self.provider.instance_id,
                    loudness=loudness,
                    loudness_album=loudness_album,
                )
            )

        streamdetails = StreamDetails(
            item_id=stream_item_id,
            provider=self.provider.instance_id,
            audio_format=resolved_audio_format,
            stream_type=StreamType.HTTP,
            duration=track.duration,
            path=url,
            can_seek=True,
            allow_seek=True,
            loudness=loudness,
            loudness_album=loudness_album,
        )
        if dash_route_lifetime is not None:
            streamdetails.expiration = min(
                streamdetails.expiration, int(dash_route_lifetime) - _DASH_ROUTE_START_MARGIN
            )
        return streamdetails

    async def _fetch_playback_info(self, track_id: str, quality: Any) -> dict[str, Any]:
        """Fetch the (unofficial) playback info for a track."""
        endpoint = f"tracks/{track_id}/playbackinfopostpaywall"
        params = {
            "playbackmode": "STREAM",
            "assetpresentation": "FULL",
            "audioquality": quality,
            "immersiveaudio": "false",
        }
        stream_data: dict[str, Any] | None = None
        if self.provider.dolby_atmos_enabled:
            # immersive audio only changes the answer for an Atmos edition, which otherwise
            # gives the stereo version of its track. Tidal refuses the Atmos stream of some
            # editions with a server error: those play their stereo version, without first
            # retrying what it refused
            with suppress(RetriesExhausted):
                stream_data = await self.api.get(
                    endpoint, params=params | {"immersiveaudio": "true"}, retry_api_error=False
                )
        if stream_data is None:
            stream_data = await self.api.get(endpoint, params=params)
        self.provider.logger.debug(
            "Playback info for track %s: audioQuality=%s, audioMode=%s, manifestMimeType=%s",
            track_id,
            stream_data.get("audioQuality"),
            stream_data.get("audioMode"),
            stream_data.get("manifestMimeType"),
        )
        return stream_data

    def _register_dash_route(self, track: Track, manifest_b64: str) -> tuple[str, float]:
        """Serve a DASH manifest and its segments, returning its URL and idle lifetime."""
        # Tidal returns a DASH manifest (MPD) as a base64 data: URI.
        # ffmpeg re-fetches the MPD during playback to read the
        # segment timeline, but a data: URI can only be read
        # once. Decode the manifest and serve it from a real HTTP
        # endpoint on the stream server so re-fetches succeed.
        # The segments go through this route too: ffmpeg's DASH demuxer skips a
        # segment that fails to load without retrying it, so MA fetches and retries them.
        manifest_bytes = base64.b64decode(manifest_b64)
        manifest_hash = hashlib.md5(manifest_bytes, usedforsecurity=False).hexdigest()
        route_dir = f"/tidal-dash/{manifest_hash}"
        route_path = f"{route_dir}/*"
        cleanup_id = f"tidal-dash-cleanup-{manifest_hash}"
        served_manifest, init_url, media_url = _rewrite_dash_manifest(
            manifest_bytes, f"{self.mass.streams.base_url}{route_dir}"
        )

        # Use track duration + buffer so the route lives through seeks.
        # ffmpeg's manifest and segment fetches extend the deadline further via
        # _serve_dash_file, but seek kills the old ffmpeg — the new one
        # may not fetch for many seconds so the idle buffer covers that gap.
        cleanup_ttl: float = _DASH_ROUTE_IDLE_BUFFER + (track.duration or _DASH_ROUTE_IDLE_BUFFER)

        def _schedule_cleanup() -> None:
            """Schedule (or reschedule) idle cleanup for this DASH route."""
            self.mass.call_later(
                cleanup_ttl,
                self._remove_dash_route,
                route_path,
                task_id=cleanup_id,
            )

        async def _serve_dash_file(request: web.Request) -> web.Response:
            # Extend the idle timeout — ffmpeg is still consuming this route.
            _schedule_cleanup()
            name = request.path.removeprefix(f"{route_dir}/")
            if name == _DASH_MANIFEST_NAME:
                return web.Response(
                    body=served_manifest,
                    content_type=_MANIFEST_DASH,
                    headers={"Cache-Control": "no-cache"},
                )
            # Only the manifest's own segments map to a CDN URL, never an arbitrary one.
            number = name.removesuffix(_DASH_SEGMENT_SUFFIX)
            if name == _DASH_INIT_NAME:
                segment_url = init_url
            elif name.endswith(_DASH_SEGMENT_SUFFIX) and number.isascii() and number.isdigit():
                segment_url = media_url.replace("$Number$", number)
            else:
                return web.Response(status=404)
            try:
                body = await self._fetch_dash_segment(segment_url, name)
            except (aiohttp.ClientError, TimeoutError) as err:
                self.provider.logger.warning(
                    "Failed to fetch DASH segment %s of track %s, its audio will be skipped: %s",
                    name,
                    track.item_id,
                    _describe_fetch_error(err),
                )
                return web.Response(status=502)
            return web.Response(body=body, content_type="audio/mp4")

        # Register the ephemeral route. If the same manifest was already
        # registered (another track with identical content), this raises
        # RuntimeError — we reuse the existing route.
        with suppress(RuntimeError):
            self.mass.streams.register_dynamic_route(route_path, _serve_dash_file, method="GET")

        # Schedule initial cleanup (or extend the existing deadline).
        # This MUST be outside the except block so the timer is always
        # set, even when reusing a pre-registered route.
        _schedule_cleanup()

        return f"{self.mass.streams.base_url}{route_dir}/{_DASH_MANIFEST_NAME}", cleanup_ttl

    async def _fetch_dash_segment(self, url: str, name: str) -> bytes:
        """Fetch a whole DASH segment from Tidal's CDN, retrying transient failures."""
        attempt = 1
        while True:
            try:
                async with self.mass.http_session.get(
                    encoded_request_url(url), timeout=_DASH_SEGMENT_TIMEOUT
                ) as resp:
                    resp.raise_for_status()
                    return await resp.read()
            except (aiohttp.ClientError, TimeoutError) as err:
                # An HTTP error status is the CDN's answer, so don't ask again.
                refused = isinstance(err, aiohttp.ClientResponseError)
                if refused or attempt >= _DASH_SEGMENT_ATTEMPTS:
                    raise
                self.provider.logger.debug(
                    "Retrying DASH segment %s after attempt %s failed: %s",
                    name,
                    attempt,
                    _describe_fetch_error(err),
                )
            await asyncio.sleep(_DASH_SEGMENT_RETRY_DELAY * attempt)
            attempt += 1

    def _remove_dash_route(self, route_path: str) -> None:
        """Remove a DASH route from the stream server."""
        with suppress(RuntimeError):
            self.mass.streams.unregister_dynamic_route(route_path, method="GET")

    def _get_direct_url(self, stream_data: dict[str, Any]) -> tuple[str, str | None]:
        """
        Return the direct stream URL and codec (if known) from non-DASH playback info.

        :param stream_data: The playbackinfopostpaywall response.
        """
        codec: str | None = None
        if stream_data.get("manifestMimeType") == _MANIFEST_BTS and "manifest" in stream_data:
            # BTS manifests are base64-encoded JSON holding the plain file URL(s).
            manifest = json.loads(base64.b64decode(stream_data["manifest"]))
            urls = manifest.get("urls", [])
            codec = manifest.get("codecs")
        else:
            urls = stream_data.get("urls", [])
        if not urls:
            raise MediaNotFoundError("No stream URL found")
        return urls[0], codec


def _rewrite_dash_manifest(manifest: bytes, route_url: str) -> tuple[bytes, str, str]:
    """Point a DASH manifest's segments at the MA route, return it with the init and media URLs."""
    template = DefusedET.fromstring(manifest).find(".//{*}SegmentTemplate")
    assert template is not None  # Tidal's manifests always carry one
    init_url = template.attrib["initialization"]
    media_url = template.attrib["media"]
    # replace only the two values in the text: writing the parsed tree out again would
    # use whatever XML namespace prefixes other code in the process has registered
    text = manifest.decode()
    text = _replace_xml_attribute(text, "initialization", f"{route_url}/{_DASH_INIT_NAME}")
    text = _replace_xml_attribute(text, "media", f"{route_url}/$Number${_DASH_SEGMENT_SUFFIX}")
    return text.encode(), init_url, media_url


def _replace_xml_attribute(text: str, name: str, value: str) -> str:
    """Return XML text with the value of the first attribute of the given name replaced."""
    return re.sub(
        rf"\b{name}=(\"[^\"]*\"|'[^']*')", lambda _: f"{name}={quoteattr(value)}", text, count=1
    )


def _describe_fetch_error(err: Exception) -> str:
    """Describe a segment fetch error without the CDN URL and its token."""
    # aiohttp puts the request URL in several of its error messages, so never log those
    if isinstance(err, aiohttp.ClientResponseError):
        return f"HTTP {err.status}"
    return type(err).__name__
