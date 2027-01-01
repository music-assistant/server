"""Streaming support for the SiriusXM provider."""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import TYPE_CHECKING

from aiohttp import web
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.constants import (
    HLS_RADIO_LIVE_START_SECONDS,
    STREAMDETAILS_HLS_START_SECONDS_KEY,
)

from .constants import (
    BITRATE_256,
    LIVE_EDGE_LATENCY,
    STREAM_EXPIRATION,
    STREAM_METADATA_UPDATE_INTERVAL,
)
from .parsers import THUMB_SIZE, parse_stream_metadata, split_track_item_id, track_item_id

if TYPE_CHECKING:
    from aiosxm import NowPlaying
    from music_assistant_models.streamdetails import StreamMetadata

    from .provider import SiriusXMProvider

# The cuts SiriusXM announced, as (start timestamp, metadata), until the listener reaches them.
PENDING_METADATA_KEY = "pending_metadata"


class SiriusXMStreamingManager:
    """Handle stream details and live metadata for SiriusXM."""

    def __init__(self, provider: SiriusXMProvider) -> None:
        """Initialize the streaming manager."""
        self.provider = provider
        self.mass = provider.mass
        self.instance_id = provider.instance_id
        self.logger = provider.logger

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Return the stream details for a channel or a station track.

        :param item_id: A channel id, or a composite station track id.
        :param media_type: The requested media type.
        """
        if media_type == MediaType.TRACK:
            return await self._track_stream(item_id)
        if media_type != MediaType.RADIO:
            raise MediaNotFoundError(f"Unsupported media type: {media_type}")

        channel = await self.provider.get_channel(item_id)
        # Playback goes through the local proxy: SiriusXM requires an
        # Authorization header on every playlist, key and segment request,
        # which ffmpeg will not send.
        bitrate = self.provider.preferred_bitrate
        path = (
            f"{self.provider.proxy_base_url}"
            f"/stream/{channel.type}/{channel.id}/playlist.m3u8?bitrate={bitrate}"
        )

        streamdetails = StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(
                content_type=ContentType.AAC,
                bit_rate=_bitrate_kbps(bitrate),
            ),
            media_type=MediaType.RADIO,
            stream_type=StreamType.HLS,
            path=path,
            can_seek=False,
            allow_seek=False,
            expiration=STREAM_EXPIRATION,
            stream_metadata_update_callback=self.update_stream_metadata,
            stream_metadata_update_interval=STREAM_METADATA_UPDATE_INTERVAL,
        )

        # Populate the first frame of metadata up front, so the player shows the
        # current track immediately rather than the station name until the first
        # callback lands.
        await self.update_stream_metadata(streamdetails, 0)
        return streamdetails

    async def update_stream_metadata(self, streamdetails: StreamDetails, elapsed_time: int) -> None:
        """
        Refresh the now-playing metadata for a live channel.

        :param streamdetails: The stream to update.
        :param elapsed_time: Elapsed playback time in seconds (unused: SiriusXM
            publishes what is playing now, not a timeline).
        """
        try:
            now_playing = await self.provider.client.get_now_playing(streamdetails.item_id)
        except Exception as err:  # noqa: BLE001 - a metadata refresh must never break playback
            # Deliberately broad: this runs as a background task for the whole
            # of playback, and no metadata problem is worth surfacing as an
            # unhandled task error. A failed refresh also says nothing about
            # what is playing, so the last known metadata stays put.
            self.logger.debug("Could not update now-playing metadata: %s", err)
            # a shortened interval waits for a cut, a failing feed is asked at the normal pace
            streamdetails.stream_metadata_update_interval = STREAM_METADATA_UPDATE_INTERVAL
            return

        fallback_image: str | None = None
        if channel := self.provider.channels_by_id.get(streamdetails.item_id):
            fallback_image = channel.image_url("tile", "1x1", THUMB_SIZE)

        # Cleared during ad breaks and between cuts: with no metadata MA falls
        # back to the channel itself, so the player shows the station rather
        # than whatever happened to be playing before the break.
        metadata = parse_stream_metadata(now_playing, fallback_image) if now_playing else None
        if streamdetails.data is None:
            streamdetails.data = {}
        pending: list[tuple[float, StreamMetadata | None]] = streamdetails.data.setdefault(
            PENDING_METADATA_KEY, []
        )
        started_at = _start_timestamp(now_playing)
        if started_at is None:
            # nothing says when this started, so it shows at once
            pending[:] = [(0.0, metadata)]
        elif pending and pending[-1][0] == started_at:
            pending[-1] = (started_at, metadata)
        elif not pending or started_at > pending[-1][0]:
            pending.append((started_at, metadata))

        # SiriusXM times a cut by the live edge, the listener hears it later
        heard_at = time.time() - _listener_delay(streamdetails)
        while len(pending) > 1 and pending[1][0] <= heard_at:
            pending.pop(0)
        # until the listener reaches the first cut, the player shows the station
        streamdetails.stream_metadata = pending[0][1] if pending[0][0] <= heard_at else None
        upcoming = next((start for start, _ in pending if start > heard_at), None)
        if upcoming is None:
            streamdetails.stream_metadata_update_interval = STREAM_METADATA_UPDATE_INTERVAL
        else:
            # ask again when the listener reaches the next cut, so it shows on time
            streamdetails.stream_metadata_update_interval = max(
                1, min(STREAM_METADATA_UPDATE_INTERVAL, math.ceil(upcoming - heard_at))
            )

    async def serve_queue_track(self, request: web.Request) -> web.Response:
        """Serve HLS resources from the track selected before the queue advanced."""
        params = request.match_info
        entity_type, entity_id = params["entity_type"], params["entity_id"]
        item_id = track_item_id(entity_type, entity_id, params["track_id"])
        # aiosxm's track routes search forward from the current batch on every
        # request. A refill can move that cursor past a still-playing track.
        track = self.provider.get_cached_queue_track(item_id)
        if not track or not track.url or not _is_hls(track.url):
            raise web.HTTPNotFound

        stream = await self.provider.client.get_stream(entity_type, entity_id)
        resource = params["resource"]
        bitrate = self.provider.preferred_bitrate
        if resource == "playlist.m3u8":
            playlist = await stream.get_track_playlist(track, "key", bitrate)
            return web.Response(text=playlist, content_type="application/vnd.apple.mpegurl")
        if resource == "key":
            return web.Response(body=await stream.get_track_key(track))
        if resource.endswith(".aac"):
            try:
                segment = await stream.get_track_segment(track, resource, bitrate)
            except ValueError as err:
                raise web.HTTPBadRequest from err
            return web.Response(body=segment, content_type="audio/aac")
        raise web.HTTPNotFound

    async def _track_stream(self, item_id: str) -> StreamDetails:
        """
        Return the stream details for one track of a station's queue.

        :param item_id: A composite ``entity_type|entity_id|track_id`` id.
        """
        parsed = split_track_item_id(item_id)
        if parsed is None:
            raise MediaNotFoundError(f"Not a SiriusXM track: {item_id}")
        entity_type, entity_id, track_id = parsed

        track = await self.provider.get_queue_track(item_id)
        if track is None or not track.url:
            raise MediaNotFoundError(f"Track {track_id} is no longer available")
        # This track is being played, so the station has moved past it.
        self.provider.drop_played(item_id)

        # An Xtra track is encrypted HLS whose key request needs the session's
        # auth header, so it goes through the local proxy. Artist-station tracks
        # are plain media files the player can fetch itself.
        if _is_hls(track.url):
            path = (
                f"{self.provider.proxy_base_url}/queue/{entity_type}/{entity_id}"
                f"/{track_id}/playlist.m3u8"
            )
            content_type = ContentType.AAC
        else:
            path = track.url
            content_type = ContentType.UNKNOWN

        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(content_type=content_type),
            media_type=MediaType.TRACK,
            stream_type=StreamType.HTTP,
            path=path,
            duration=int(track.duration) if track.duration else None,
            can_seek=True,
            allow_seek=True,
            expiration=STREAM_EXPIRATION,
        )


def _start_timestamp(now_playing: NowPlaying | None) -> float | None:
    """Return when a cut started at the live edge, None when the feed does not say."""
    if now_playing is None or not now_playing.started_at:
        return None
    return datetime.fromisoformat(now_playing.started_at).timestamp()


def _listener_delay(streamdetails: StreamDetails) -> float:
    """Return the seconds the listener hears the channel behind its live edge."""
    # MA records how far behind the live edge the HLS stream started, unset before playback
    hls_start = (streamdetails.data or {}).get(STREAMDETAILS_HLS_START_SECONDS_KEY)
    if hls_start is None:
        hls_start = HLS_RADIO_LIVE_START_SECONDS
    return float(hls_start) + LIVE_EDGE_LATENCY


def _is_hls(url: str) -> bool:
    """Whether a track url is an HLS playlist rather than a plain media file."""
    return url.split("?", maxsplit=1)[0].endswith(".m3u8")


def _bitrate_kbps(bitrate: str) -> int | None:
    """Convert a SiriusXM bitrate label (e.g. '256k') to kbps."""
    try:
        return int(bitrate.removesuffix("k"))
    except ValueError:
        return int(BITRATE_256.removesuffix("k"))
