"""Streaming support for the SiriusXM provider."""

from __future__ import annotations

from typing import TYPE_CHECKING

from aiohttp import web
from aiosxm.proxy import make_routes
from music_assistant_models.enums import ContentType, MediaType, StreamType
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from .constants import (
    BITRATE_256,
    STREAM_EXPIRATION,
    STREAM_METADATA_UPDATE_INTERVAL,
)
from .parsers import THUMB_SIZE, parse_stream_metadata, split_track_item_id, track_item_id

if TYPE_CHECKING:
    from aiohttp.typedefs import Handler
    from aiosxm import SxmStream
    from aiosxm import Track as SxmTrack

    from .provider import SiriusXMProvider

# Not aiosxm's track routes: they walk the station queue from its cursor, which
# the provider's refills have already moved past, so tracks come from our cache.
TRACK_ROUTE = "/track/{entity_type}/{entity_id}/{track_id}"


class SiriusXMStreamingManager:
    """Handle stream details and live metadata for SiriusXM."""

    def __init__(self, provider: SiriusXMProvider) -> None:
        """Initialize the streaming manager."""
        self.provider = provider
        self.mass = provider.mass
        self.instance_id = provider.instance_id
        self.logger = provider.logger

    def proxy_routes(self) -> list[tuple[str, str, Handler]]:
        """Return the routes of the local stream proxy."""
        return [
            *(
                route
                for route in make_routes(self.provider.client, stream_only=True)
                if "/track/" not in route[1]
            ),
            ("GET", f"{TRACK_ROUTE}/playlist.m3u8", self._get_track_playlist),
            ("GET", f"{TRACK_ROUTE}/key", self._get_track_key),
            ("GET", f"{TRACK_ROUTE}/{{segment_file:.+\\.aac}}", self._get_track_segment),
        ]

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
            return

        fallback_image: str | None = None
        if channel := self.provider.channels_by_id.get(streamdetails.item_id):
            fallback_image = channel.image_url("tile", "1x1", THUMB_SIZE)

        # Cleared during ad breaks and between cuts: with no metadata MA falls
        # back to the channel itself, so the player shows the station rather
        # than whatever happened to be playing before the break.
        streamdetails.stream_metadata = (
            parse_stream_metadata(now_playing, fallback_image) if now_playing else None
        )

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
        bitrate = self.provider.preferred_bitrate
        if _is_hls(track.url):
            path = (
                f"{self.provider.proxy_base_url}/track/{entity_type}/{entity_id}"
                f"/{track_id}/playlist.m3u8?bitrate={bitrate}"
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

    async def _get_track_playlist(self, request: web.Request) -> web.Response:
        """Serve a queued track's media playlist, with its key pointed back at this proxy."""
        stream, track = await self._resolve_track(request)
        key_url = request.path.removesuffix("playlist.m3u8") + "key"
        playlist = await stream.get_track_playlist(
            track, key_url, request.query.get("bitrate", BITRATE_256)
        )
        return web.Response(body=playlist.encode(), content_type="application/vnd.apple.mpegurl")

    async def _get_track_key(self, request: web.Request) -> web.Response:
        """Serve a queued track's decryption key."""
        stream, track = await self._resolve_track(request)
        return web.Response(
            body=await stream.get_track_key(track), content_type="application/octet-stream"
        )

    async def _get_track_segment(self, request: web.Request) -> web.Response:
        """Serve one segment of a queued track."""
        stream, track = await self._resolve_track(request)
        try:
            segment = await stream.get_track_segment(
                track, request.match_info["segment_file"], self.provider.preferred_bitrate
            )
        except ValueError as err:
            raise web.HTTPBadRequest(text="Invalid segment path") from err
        return web.Response(body=segment, content_type="audio/aac")

    async def _resolve_track(self, request: web.Request) -> tuple[SxmStream, SxmTrack]:
        """Look up the station stream and the cached track a proxy request names."""
        entity_type = request.match_info["entity_type"]
        entity_id = request.match_info["entity_id"]
        track_id = request.match_info["track_id"]
        track = await self.provider.get_queue_track(track_item_id(entity_type, entity_id, track_id))
        if track is None or not track.url:
            raise web.HTTPNotFound(text=f"Track {track_id} is no longer available")
        return await self.provider.client.get_stream(entity_type, entity_id), track


def _is_hls(url: str) -> bool:
    """Whether a track url is an HLS playlist rather than a plain media file."""
    return url.split("?", maxsplit=1)[0].endswith(".m3u8")


def _bitrate_kbps(bitrate: str) -> int | None:
    """Convert a SiriusXM bitrate label (e.g. '256k') to kbps."""
    try:
        return int(bitrate.removesuffix("k"))
    except ValueError:
        return int(BITRATE_256.removesuffix("k"))
