"""
Hand local Dolby Digital Plus (E-AC-3) files to Sonos home theater speakers as they are.

The regular stream path decodes every track to PCM and encodes it again for the speaker, which
drops the Dolby Atmos (JOC) layer of an E-AC-3 track. A Sonos home theater speaker decodes
E-AC-3 in an MP4 file itself when its cloud queue hands it the file, so for such a track the
speaker is pointed at the untouched file instead. Nothing Music Assistant does to the audio
(volume normalization, DSP, crossfade) applies to these tracks.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from urllib.parse import urlparse

from aiohttp import web
from music_assistant_models.enums import MediaType, StreamType

from music_assistant.helpers.tags import async_parse_tags
from music_assistant.models.music_provider import MusicProvider

from .player import SonosPlayer

if TYPE_CHECKING:
    from music_assistant_models.queue_item import QueueItem

    from .provider import SonosPlayerProvider

PASSTHROUGH_ROUTE: Final = "/sonos_passthrough"
PASSTHROUGH_CONTENT_TYPE: Final = "audio/mp4"
# the containers verified to keep the Atmos layer on a Sonos home theater speaker
PASSTHROUGH_EXTENSIONS: Final = (".m4a", ".mp4")


def is_passthrough_url(url: str) -> bool:
    """
    Return whether a media URL served to a speaker is an untouched file.

    :param url: The media URL of a cloud queue item.
    """
    return urlparse(url).path.startswith(f"{PASSTHROUGH_ROUTE}/")


class SonosPassthrough:
    """Decide which queue items go to a Sonos speaker untouched, and serve their files."""

    def __init__(self, provider: SonosPlayerProvider) -> None:
        """
        Serve untouched files on behalf of the given provider.

        :param provider: The Sonos player provider whose speakers get the files.
        """
        self.provider = provider
        self.mass = provider.mass
        self.logger = provider.logger
        # shortcut: keyed by path only, so a file replaced in place keeps its answer until a
        # restart; key by size and mtime too if that turns out to matter
        self._is_eac3: dict[str, bool] = {}

    async def passthrough_url(
        self, player: SonosPlayer, queue_item: QueueItem, queue_index: int
    ) -> str | None:
        """
        Return the URL of the untouched file of a queue item, if it goes to the speaker as is.

        :param player: The speaker the queue item is served to.
        :param queue_item: The queue item to check.
        :param queue_index: The position of the queue item in its queue.
        """
        if await self._untouched_file(player, queue_item) is None:
            return None
        return (
            f"{self.mass.streams.base_url}{PASSTHROUGH_ROUTE}/{player.protocol_id}"
            f"/{queue_item.queue_id}/{queue_index}/{queue_item.queue_item_id}.m4a"
        )

    async def take_start_position(self, player: SonosPlayer, queue_item: QueueItem) -> int | None:
        """
        Return the position in milliseconds an untouched file starts at, if not at its start.

        A seek or a resume loads a queue item at a position, and the stream server would start
        its audio there. An untouched file always goes out whole, so the speaker is told to
        start at that position instead.

        :param player: The speaker the queue item is loaded on.
        :param queue_item: The queue item that is loaded.
        """
        streamdetails = queue_item.streamdetails
        if streamdetails is None or not streamdetails.seek_position:
            return None
        if await self._untouched_file(player, queue_item) is None:
            return None
        position_millis = int(streamdetails.seek_position * 1000)
        # the speaker reports positions in the whole file, which are the positions in the
        # track: a seek position left here would be added to them a second time
        streamdetails.seek_position = 0
        return position_millis

    async def handle_request(self, request: web.Request) -> web.StreamResponse:
        """
        Serve the untouched file of a queue item to the speaker that holds it in its queue.

        :param request: The speaker's GET or HEAD request.
        """
        # /sonos_passthrough/<protocol_id>/<queue_id>/<queue_index>/<queue_item_id>.m4a
        path_parts = request.path.strip("/").split("/")
        if len(path_parts) != 5 or not path_parts[3].isdecimal():
            raise web.HTTPNotFound
        protocol_id, queue_id, queue_index, file_name = path_parts[1:]
        queue_item_id = file_name.removesuffix(".m4a")
        player = self.provider.get_protocol(protocol_id)
        queue_item = self.mass.player_queues.get_item(queue_id, int(queue_index))
        if (
            not isinstance(player, SonosPlayer)
            or queue_item is None
            or queue_item.queue_item_id != queue_item_id
            or (path := await self._untouched_file(player, queue_item)) is None
        ):
            raise web.HTTPNotFound
        if request.method == "GET":
            # the same binding the stream server makes for a position it serves
            player.on_queue_position_served(int(queue_index), queue_item_id)
        # serves byte ranges, which the speaker reads the file by
        return web.FileResponse(path, headers={"Content-Type": PASSTHROUGH_CONTENT_TYPE})

    async def _untouched_file(self, player: SonosPlayer, queue_item: QueueItem) -> str | None:
        """Return the local E-AC-3 file of a queue item that goes to the speaker as it is, if any."""
        if not player.eac3_passthrough_enabled or queue_item.media_type != MediaType.TRACK:
            return None
        if queue_item.media_item is None:
            return None
        mapping = next(
            (
                mapping
                for mapping in queue_item.media_item.provider_mappings
                if mapping.provider_domain == "filesystem_local" and mapping.available
            ),
            None,
        )
        if mapping is None or not isinstance(
            music_provider := self.mass.get_provider(mapping.provider_instance), MusicProvider
        ):
            return None
        # asked of the local disk provider itself: resolving the queue item could pick another
        # provider of the track and start a stream there long before the track plays
        try:
            streamdetails = await music_provider.get_stream_details(
                mapping.item_id, MediaType.TRACK
            )
        except Exception as err:  # noqa: BLE001 - a file that is gone plays the regular way
            self.logger.debug("No local file for %s: %s", queue_item.name, err)
            return None
        path = streamdetails.path
        if streamdetails.stream_type != StreamType.LOCAL_FILE or not isinstance(path, str):
            return None
        if not path.lower().endswith(PASSTHROUGH_EXTENSIONS):
            return None
        return path if await self._is_eac3_file(path) else None

    async def _is_eac3_file(self, path: str) -> bool:
        """Return whether the first audio stream of a local file is E-AC-3."""
        if (known := self._is_eac3.get(path)) is not None:
            return known
        # probed here rather than read from the library: the scanner takes the codec of the
        # first stream of a file, which is the cover art in many M4A files
        try:
            tags = await async_parse_tags(path)
        except Exception as err:  # noqa: BLE001 - an unreadable file plays the regular way
            self.logger.debug("Could not read the codec of %s: %s", path, err)
            return False
        streams = tags.raw.get("streams", []) if tags.raw else []
        codec = next((x.get("codec_name") for x in streams if x.get("codec_type") == "audio"), None)
        self._is_eac3[path] = codec == "eac3"
        return self._is_eac3[path]
