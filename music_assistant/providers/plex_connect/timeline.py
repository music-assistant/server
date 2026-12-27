"""Timeline building and broadcasting for Plex remote control."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from aiohttp import ClientError, ClientTimeout
from music_assistant_models.enums import PlaybackState, RepeatMode

from music_assistant.helpers.player import get_shown_as

from .parsing import plex_key_for_item

if TYPE_CHECKING:
    from music_assistant.providers.plex import PlexProvider

LOGGER = logging.getLogger(__name__)

# How long a long poll is held without a change, as in Plex's own player (Plex Home Theater).
# Playback moves the position without an event, so a playing player answers every second.
POLL_HOLD_SECONDS = 10
POLL_HOLD_SECONDS_PLAYING = 1


class TimelineMixin:
    """Mixin providing timeline building and broadcasting."""

    if TYPE_CHECKING:
        provider: PlexProvider
        client_id: str
        subscriptions: dict[str, dict[str, object]]
        play_queue_id: str | None
        play_queue_version: int
        play_queue_item_ids: dict[int, int]
        _ma_player_id: str | None
        _timeline_changed: asyncio.Event
        _timeline_revision: int
        _polled_revisions: dict[str | None, int]

    def _resolve_plex_state(self, player: Any, queue: Any) -> str:
        """
        Resolve the Plex playback state string from MA player/queue state.

        The queue is the source of truth for playback: for synced or grouped
        players the child player's own ``playback_state`` stays idle while the
        active queue (on the sync leader / group) is actually playing. Relying on
        ``player.playback_state`` therefore reports "paused" for those players
        even though MA is playing.

        :param player: The MA player (may be a sync child / group member).
        :param queue: The active MA queue for the player (if any).
        :return: One of "playing", "paused" or "stopped".
        """
        if queue is not None:
            state = queue.state
        elif player is not None:
            # player.playback_state is MA's resolved/final state, which already
            # follows the active output protocol and sync leader.
            state = player.playback_state
        else:
            return "stopped"

        if state == PlaybackState.PLAYING:
            return "playing"
        if state == PlaybackState.PAUSED:
            return "paused"
        if state == PlaybackState.IDLE:
            has_track = bool(queue and queue.current_item and queue.current_item.media_item)
            return "paused" if has_track else "stopped"
        return "stopped"

    def _build_timeline_attributes(
        self,
        track: Any,
        state: str,
        duration: int,
        time_ms: int,
        volume: int,
        shuffle: int,
        repeat: int,
        controllable: str,
        queue: Any | None,
    ) -> list[str]:
        """
        Build timeline attributes for a playing track.

        :param track: The current track media item.
        :param state: Playback state (playing, paused, etc.).
        :param duration: Track duration in milliseconds.
        :param time_ms: Current playback time in milliseconds.
        :param volume: Volume level (0-100).
        :param shuffle: Shuffle state (0 or 1).
        :param repeat: Repeat mode (0=off, 1=one, 2=all).
        :param controllable: Controllable features string.
        :param queue: The MA queue object.
        :return: List of timeline attribute strings.
        """
        key = plex_key_for_item(track, self.provider.instance_id)
        if not key:
            return []
        rating_key = key.split("/")[-1]

        plex_url = urlparse(self.provider._baseurl)
        machine_identifier = self.provider._plex_server.machineIdentifier
        address = plex_url.hostname
        port = plex_url.port or (443 if plex_url.scheme == "https" else 32400)
        protocol = plex_url.scheme

        attrs = [
            f'state="{state}"',
            f'duration="{duration}"',
            f'time="{time_ms}"',
            f'ratingKey="{rating_key}"',
            f'key="{key}"',
        ]

        if self.play_queue_id and queue:
            if queue.current_index is not None and (
                play_queue_item_id := self.play_queue_item_ids.get(queue.current_index)
            ):
                # playQueueItemIDs are server-global, so a guessed one points at an unrelated item
                attrs.append(f'playQueueItemID="{play_queue_item_id}"')
            attrs.append(f'playQueueID="{self.play_queue_id}"')
            attrs.append(f'playQueueVersion="{self.play_queue_version}"')
            attrs.append(f'containerKey="/playQueues/{self.play_queue_id}"')

        attrs.extend(
            [
                'type="music"',
                f'volume="{volume}"',
                f'shuffle="{shuffle}"',
                f'repeat="{repeat}"',
                f'controllable="{controllable}"',
                f'machineIdentifier="{machine_identifier}"',
                f'address="{address}"',
                f'port="{port}"',
                f'protocol="{protocol}"',
            ]
        )

        return attrs

    async def _build_timeline_xml(
        self, include_metadata: bool = False, command_id: str = "0"
    ) -> str:
        """
        Build timeline XML from current Music Assistant player state.

        :param include_metadata: Whether to include metadata in the timeline.
        :param command_id: The command ID for the timeline response.
        """
        player_id = self._ma_player_id

        player = self.provider.mass.players.get_player(player_id) if player_id else None
        queue = self.provider.mass.players.get_active_queue(player) if player else None

        controllable = (
            "volume,repeat,skipPrevious,seekTo,stepBack,stepForward,stop,playPause,shuffle,skipNext"
        )

        state = self._resolve_plex_state(player, queue)

        # group_volume is MA's effective, group-aware volume: for groups/syncgroups it
        # averages the (powered) members, otherwise it returns the player's own resolved
        # volume (following its volume control, which can be one of its output protocols).
        volume = int(player.group_volume or 0) if player else 0

        shuffle = 0
        repeat = 0
        if queue:
            shuffle = 1 if queue.shuffle_enabled else 0
            repeat = {RepeatMode.ONE: 1, RepeatMode.ALL: 2}.get(queue.repeat_mode, 0)

        if (
            state in ["playing", "paused"]
            and queue
            and queue.current_item
            and queue.current_item.media_item
            # a controller looks up what plays by its Plex key
            and not get_shown_as(queue.current_item)
        ):
            track = queue.current_item.media_item
            duration = round(track.duration * 1000) if track.duration else 0
            time_ms = round(queue.corrected_elapsed_time * 1000)

            attrs = self._build_timeline_attributes(
                track, state, duration, time_ms, volume, shuffle, repeat, controllable, queue
            )

            if attrs:
                music_timeline = f"<Timeline {' '.join(attrs)}/>"
            else:
                music_timeline = (
                    f'<Timeline state="{state}" time="{time_ms}" type="music" volume="{volume}" '
                    f'shuffle="{shuffle}" repeat="{repeat}" controllable="{controllable}"/>'
                )
        else:
            time_ms = 0
            music_timeline = (
                f'<Timeline state="{state}" time="{time_ms}" type="music" volume="{volume}" '
                f'shuffle="{shuffle}" repeat="{repeat}" controllable="{controllable}"/>'
            )

        video_timeline = '<Timeline type="video" state="stopped"/>'
        photo_timeline = '<Timeline type="photo" state="stopped"/>'

        return (
            f'<MediaContainer commandID="{command_id}">'
            f"{music_timeline}{video_timeline}{photo_timeline}"
            f"</MediaContainer>"
        )

    async def _send_timeline(self, client_id: str) -> None:
        """
        Send timeline update to a specific subscribed controller.

        :param client_id: The client ID to send the timeline to.
        """
        subscription = self.subscriptions.get(client_id)
        if not subscription:
            return

        timeline_xml = await self._build_timeline_xml()

        try:
            async with self.provider.mass.http_session.post(
                f"{subscription['url']}/:/timeline",
                data=timeline_xml,
                headers={
                    "X-Plex-Client-Identifier": self.client_id,
                    "Content-Type": "text/xml",
                },
                timeout=ClientTimeout(total=5),
            ) as resp:
                if resp.status < 400:
                    subscription["last_update"] = time.time()
        except (ClientError, TimeoutError) as e:
            LOGGER.debug("Failed to send timeline to %s: %s", client_id, e)

    def _play_queue_params(self) -> dict[str, str]:
        """
        Return the timeline params that place the current track of the queue in its play queue.

        The Plex provider adds these to the playback it reports to the Plex server.
        """
        queue = (
            self.provider.mass.player_queues.get(
                self.provider.mass.player_queues.queue_id_for(self._ma_player_id)
            )
            if self._ma_player_id
            else None
        )
        # playQueueItemIDs are server-global, so a guessed one points at an unrelated item
        if (
            self.play_queue_id
            and queue
            and queue.current_index is not None
            and (play_queue_item_id := self.play_queue_item_ids.get(queue.current_index))
        ):
            return {
                "containerKey": f"/playQueues/{self.play_queue_id}",
                "playQueueItemID": str(play_queue_item_id),
            }
        return {}

    def _signal_timeline_change(self) -> None:
        """Answer the long polls that wait for a timeline change."""
        self._timeline_revision += 1
        self._timeline_changed.set()
        self._timeline_changed = asyncio.Event()

    async def _wait_for_timeline_change(self, controller: str | None) -> None:
        """
        Wait until there is a timeline to answer a long poll with.

        Returns at once when the timeline changed since the last long poll of the controller.

        :param controller: Identifies the controller that polls.
        """
        if self._polled_revisions.get(controller) == self._timeline_revision:
            player = (
                self.provider.mass.players.get_player(self._ma_player_id)
                if self._ma_player_id
                else None
            )
            queue = self.provider.mass.players.get_active_queue(player) if player else None
            playing = self._resolve_plex_state(player, queue) == "playing"
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    self._timeline_changed.wait(),
                    POLL_HOLD_SECONDS_PLAYING if playing else POLL_HOLD_SECONDS,
                )
        self._polled_revisions[controller] = self._timeline_revision

    async def _broadcast_timeline(self) -> None:
        """Send timeline to all controllers, subscribed or waiting in a long poll."""
        self._signal_timeline_change()
        current_time = time.time()
        stale_clients = []
        for client_id, sub in self.subscriptions.items():
            try:
                last_update = float(sub["last_update"])  # type: ignore[arg-type]
                if current_time - last_update > 90:
                    stale_clients.append(client_id)
            except ValueError, TypeError:
                LOGGER.debug("Invalid last_update for client %s, treating as stale", client_id)
                stale_clients.append(client_id)

        for client_id in stale_clients:
            del self.subscriptions[client_id]

        await asyncio.gather(
            *(self._send_timeline(client_id) for client_id in list(self.subscriptions.keys())),
            return_exceptions=True,
        )
