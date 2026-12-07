"""Experimental native WiiM queue state and playback coordination."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from ipaddress import ip_address
from logging import Logger
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import EventType, MediaType, RepeatMode
from music_assistant_models.errors import MusicAssistantError, PlayerCommandFailed

from music_assistant.helpers.upnp import create_didl_metadata
from music_assistant.models.player import PlayerMedia

from .playqueue_client import PlayQueueClient

if TYPE_CHECKING:
    from .player import WiimPlayer


class NativeQueueManager:
    """Own the native playlist cache and serialize PlayQueue operations."""

    _NATIVE_QUEUE_LOOKAHEAD = 50

    def __init__(self, player: WiimPlayer, endpoint: str | None = None) -> None:
        """Initialize queue state and its synchronization lock."""
        self._player = player
        self._endpoint = endpoint
        self._soap_client: PlayQueueClient | None = None
        self._entries: list[tuple[str, PlayerMedia]] = []
        self._index: int | None = None
        self._lock = asyncio.Lock()
        self._unsubscribe: Callable[[], None] | None = None
        self._worker: asyncio.Task[None] | None = None
        self._revision = 0
        self._dirty = False
        self._edits_blocked = False
        self._cache_valid = True
        self._position_mismatch_reported = False

    @property
    def logger(self) -> Logger:
        """Use the protocol logger after the player has initialized."""
        return self._player.logger

    @property
    def active(self) -> bool:
        """Whether a native playlist is cached."""
        return bool(self._entries)

    def clear(self) -> None:
        """Forget the local native playlist."""
        self._entries.clear()
        self._soap_client = None
        self._index = None
        self._dirty = False
        self._edits_blocked = False
        self._cache_valid = True
        self._position_mismatch_reported = False
        self._revision += 1

    async def reset(self) -> None:
        """Wait for in-flight edits before stop/detach or a new transport operation."""
        async with self._lock:
            self.clear()

    def attach(self) -> None:
        """Subscribe to Music Assistant queue updates."""
        if self._unsubscribe is None:
            self._unsubscribe = self._player.mass.subscribe(
                self._on_queue_items_updated, EventType.QUEUE_ITEMS_UPDATED
            )

    async def detach(self) -> None:
        """Unsubscribe and wait for the reconciliation worker to finish."""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        await self.reset()
        if self._worker is not None:
            await self._worker

    def current_media(self) -> PlayerMedia | None:
        """Return MA metadata for the current native track, if known."""
        if (
            not self._cache_valid
            or not self._entries
            or not self._index
            or not 1 <= self._index <= len(self._entries)
        ):
            return None
        uri, media = self._entries[self._index - 1]
        return PlayerMedia(
            uri=uri,
            title=media.title,
            artist=media.artist,
            album=media.album,
            image_url=media.image_url,
            duration=media.duration,
            source_id=media.source_id,
            queue_item_id=media.queue_item_id,
        )

    async def sync_position(self) -> None:
        """Synchronize the playing index from the device."""
        if not self._entries or not self._cache_valid:
            return
        async with self._lock:
            if not self._entries or not self._cache_valid:
                return
            try:
                result = await self._soap("GetQueueIndex", QueueName="CurrentQueue")
                index = int(result["CurrentIndex"])
                count = int(result["TrackNums"])
                if count != len(self._entries) or not 1 <= index <= count:
                    if not self._position_mismatch_reported:
                        self.logger.warning(
                            "Native queue: index/count mismatch (index=%s, count=%s, expected=%s)",
                            index,
                            count,
                            len(self._entries),
                        )
                    else:
                        self.logger.debug(
                            "Native queue: mismatch persists (index=%s, count=%s, expected=%s)",
                            index,
                            count,
                            len(self._entries),
                        )
                    self._position_mismatch_reported = True
                    return
                self._position_mismatch_reported = False
                if index != self._index:
                    self.logger.debug(
                        "Native queue: index changed from %s to %s", self._index, index
                    )
                    self._index = index
                    self._player._attr_elapsed_time = 0
                    self._player._attr_elapsed_time_last_updated = time.time()
                self._player._update_ma_state_from_sdk_cache()
            except (MusicAssistantError, KeyError, ValueError) as err:
                self.logger.debug("Native queue: failed to read playback position: %s", err)

    async def start(self, media: PlayerMedia, stream_url: str, didl_metadata: str) -> bool:
        """Try native playback; return False to let the player use DLNA."""
        await self.reset()
        enabled = self._player._native_queue_enabled()
        if enabled and media.queue_item_id and media.duration and "/single/" in stream_url:
            try:
                async with self._lock:
                    entries = await self._build_batch(media, stream_url, didl_metadata)
                    try:
                        await self._start_batch(entries)
                    except Exception as err:
                        if len(entries) == 1:
                            raise
                        self.logger.debug(
                            "Native queue: multi-track startup failed; retrying with one track: %s",
                            err,
                            exc_info=True,
                        )
                        await self._start_batch(entries[:1])
                self._player._update_ma_state_from_sdk_cache()
                return True
            except (MusicAssistantError, KeyError, ValueError) as err:
                self.logger.warning("Native queue: startup failed; falling back to DLNA: %s", err)
                self.clear()
            except Exception:
                self.logger.exception(
                    "Native queue: unexpected startup failure; falling back to DLNA"
                )
                self.clear()
        elif enabled:
            self.logger.debug(
                "Native queue: playback not eligible (queue_item=%s, duration=%s, single=%s)",
                bool(media.queue_item_id),
                media.duration,
                "/single/" in stream_url,
            )
        return False

    async def enqueue(self, media: PlayerMedia, stream_url: str, didl_metadata: str) -> bool:
        """Handle the next handover; return False when native playback is inactive."""
        if self._entries:
            async with self._lock:
                if not self._entries:
                    return False
                if not self._cache_valid:
                    return True
                try:
                    index = await self._read_index()
                    count = len(self._entries)
                    if index < count:
                        # MA's immediate next handover should match what is already on WiiM.
                        if self._entries[index][1].queue_item_id == media.queue_item_id:
                            return True
                        # A handover may race the device's physical skip or an MA state poll.
                        # Do not alter the native queue in this situation.
                        self.logger.debug(
                            "Native queue: next item differs from cached playlist; ignoring handover"
                        )
                        # Queue edits also emit QUEUE_ITEMS_UPDATED; avoid treating every
                        # stale handover during rapid remote skips as a fresh edit.
                        return True
                    if any(item.queue_item_id == media.queue_item_id for _, item in self._entries):
                        return True
                    # Append a single track at the tail of the native queue.
                    # A multi-track append has not yet been validated on this firmware.
                    await self._soap(
                        "AppendTracksInQueueEx",
                        QueueContext=self._client.playlist_context([(stream_url, didl_metadata)]),
                        Direction=0,
                        StartIndex=count,
                        Play=0,
                        Action="",
                    )
                    self._entries.append((stream_url, media))
                    self.logger.debug("Native queue: appended track (count=%s)", count + 1)
                    return True
                except Exception as err:
                    self.logger.warning("Native queue: failed to enqueue track: %s", err)
                    raise PlayerCommandFailed("Queue enqueue failed; restart playback") from err
        return False

    @property
    def _client(self) -> PlayQueueClient:
        if self._soap_client is None:
            endpoint = self._endpoint
            if endpoint is None:
                native_ip = self._player.native_ip
                if native_ip is None:
                    raise PlayerCommandFailed("Device IP address is unavailable")
                address = ip_address(native_ip)
                host = f"[{address}]" if address.version == 6 else str(address)
                endpoint = f"http://{host}:59152/upnp/control/PlayQueue1"
            self._soap_client = PlayQueueClient(endpoint, self.logger)
        return self._soap_client

    def _on_queue_items_updated(self, event: Any) -> None:
        if self._entries and event.object_id == self._entries[0][1].source_id:
            self._schedule_reconcile()

    def _schedule_reconcile(self) -> None:
        if not self.active or self._edits_blocked or self._unsubscribe is None:
            return
        self._dirty = True
        self._revision += 1
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._reconcile_worker())

    async def _reconcile_worker(self) -> None:
        while self._dirty:
            await asyncio.sleep(0.15)
            async with self._lock:
                if not self._dirty or not self.active or self._unsubscribe is None:
                    return
                self._dirty = False
                revision = self._revision
                try:
                    await self._reconcile(revision)
                except (MusicAssistantError, KeyError, ValueError) as err:
                    self._edits_blocked = True
                    self.logger.warning(
                        "Native queue: reconciliation suspended until playback restarts: %s", err
                    )

    async def _soap(self, action: str, **args: Any) -> dict[str, str]:
        return await self._client.request(
            action, description_url=self._player._description_url, **args
        )

    async def _build_batch(
        self,
        media: PlayerMedia,
        stream_url: str,
        didl_metadata: str,
    ) -> list[tuple[str, PlayerMedia, str]]:
        """Build URLs for a contiguous window without opening future audio sources."""
        entries = [(stream_url, media, didl_metadata)]
        queue_id = media.source_id
        if not queue_id or not media.queue_item_id or media.media_type != MediaType.TRACK:
            return entries
        queues = self._player.mass.player_queues
        queue = queues.get(queue_id)
        data = queues.queue_data_or_none(queue_id)
        if (
            queue is None
            or data is None
            or queue.repeat_mode != RepeatMode.OFF
            or queue.crossfade_enabled
            or queue.flow_mode
            or data.sleep_timer_target is not None
            or data.session_id != media.queue_session_id
        ):
            return entries
        offset = queues.index_by_id(queue_id, media.queue_item_id)
        if offset is None:
            return entries
        for item in queues.items(
            queue_id, limit=self._NATIVE_QUEUE_LOOKAHEAD - 1, offset=offset + 1
        ):
            if not item.available or item.media_type != MediaType.TRACK or not item.duration:
                # Leave special/unavailable items to MA's regular next-track handover.
                break
            try:
                upcoming = await queues.player_media_from_queue_item(item)
                if upcoming.queue_session_id != media.queue_session_id:
                    break
                url = await self._player.mass.streams.resolve_stream_url(
                    self._player.protocol_id, upcoming
                )
                if "/single/" not in url:
                    break
                metadata = create_didl_metadata(
                    upcoming, url, self._player.mass.streams.stream_url_serves_as_file(url)
                )
                entries.append((url, upcoming, metadata))
            except (MusicAssistantError, KeyError, ValueError) as err:
                self.logger.debug("Native queue: lookahead stopped: %s", err)
                break
        # Guard against session changes or edits while the URLs were being prepared.
        if data.session_id != media.queue_session_id:
            raise PlayerCommandFailed("Playback session changed during queue preparation")
        current = queues.items(queue_id, limit=len(entries), offset=offset)
        if [item.queue_item_id for item in current] != [m.queue_item_id for _, m, _ in entries]:
            return entries[:1]
        return entries

    async def _start_batch(
        self,
        entries: list[tuple[str, PlayerMedia, str]],
    ) -> None:
        await self._soap(
            "CreateQueue",
            QueueContext=self._client.playlist_context([(u, d) for u, _, d in entries]),
        )
        await self._soap("PlayQueueWithIndex", QueueName="MA-Native", Index=1)
        self._entries = [(u, m) for u, m, _ in entries]
        self._index = 1
        self.logger.debug("Native queue: started with %s tracks", len(entries))

    def _edit_context(self, current: PlayerMedia) -> str | None:
        """Return the MA queue ID only for ordinary single-track playback."""
        queues = self._player.mass.player_queues
        queue_id = current.source_id
        if not queue_id or not self._player._native_queue_enabled():
            return None
        queue = queues.get(queue_id)
        data = queues.queue_data_or_none(queue_id)
        if (
            queue is None
            or data is None
            or data.session_id != current.queue_session_id
            or queue.repeat_mode != RepeatMode.OFF
            or queue.crossfade_enabled
            or queue.flow_mode
            or data.sleep_timer_target is not None
        ):
            return None
        return queue_id

    async def _device_urls(self) -> list[str]:
        result = await self._soap("BrowseQueue", QueueName="MA-Native")
        return self._client.queue_urls(result["QueueContext"])

    async def _read_index(self) -> int:
        result = await self._soap("GetQueueIndex", QueueName="CurrentQueue")
        index, count = int(result["CurrentIndex"]), int(result["TrackNums"])
        if count != len(self._entries) or not 1 <= index <= count:
            raise PlayerCommandFailed("Queue index/count mismatch")
        return index

    async def _verify_device_order(
        self,
        action: str,
        expected: list[tuple[str, PlayerMedia]],
    ) -> None:
        """Raise if the native URI order does not match the expected mutation."""
        if await self._device_urls() != [u for u, _ in expected]:
            raise PlayerCommandFailed(f"{action} did not produce the expected URI order")

    async def _apply_edit(
        self,
        action: str,
        args: dict[str, str | int],
        expected: list[tuple[str, PlayerMedia]],
        current_index: int,
    ) -> None:
        """Commit a single mutation; validate by reading actual URI order even on error."""
        old = self._entries.copy()
        try:
            await self._soap(action, **args)
            await self._verify_device_order(action, expected)
        except Exception:
            # A timeout may happen after the device applied the action. Recover only
            # an exactly known order, otherwise stop overriding SDK media metadata.
            try:
                actual = await self._device_urls()
                if actual == [u for u, _ in expected]:
                    self._entries = expected
                elif actual == [u for u, _ in old]:
                    self._entries = old
                else:
                    self._cache_valid = False
            except MusicAssistantError, KeyError, ValueError:
                self._cache_valid = False
            raise
        self._entries = expected
        new_index = await self._read_index()
        if new_index != current_index:
            # Remote navigation is independent of our lock. Do not issue another
            # edit using the old index; take a fresh snapshot on the next pass.
            self._dirty = True
        if new_index != self._index:
            self._index = new_index
            self._player._attr_elapsed_time = 0
            self._player._attr_elapsed_time_last_updated = time.time()
            self._player._update_ma_state_from_sdk_cache()

    async def _reconcile(self, revision: int) -> None:
        """Reconcile the future window, never intentionally editing played/current entries."""
        if self._edits_blocked or not self._cache_valid or not self._entries:
            return
        if not self._edit_context(self._entries[0][1]):
            return
        if await self._device_urls() != [u for u, _ in self._entries]:
            self._cache_valid = False
            raise PlayerCommandFailed("Queue changed externally; restart playback")
        index = await self._read_index()
        current = self._entries[index - 1][1]
        queue_id = self._edit_context(current)
        if queue_id is None or current.queue_item_id is None:
            return
        queues = self._player.mass.player_queues
        offset = queues.index_by_id(queue_id, current.queue_item_id)
        if offset is None:
            self.logger.debug(
                "Native queue: playing item absent from MA queue; skipping reconciliation"
            )
            return
        items = []
        for item in queues.items(
            queue_id, limit=self._NATIVE_QUEUE_LOOKAHEAD - 1, offset=offset + 1
        ):
            if not item.available or item.media_type != MediaType.TRACK or not item.duration:
                break
            items.append(item)
        desired = [item.queue_item_id for item in items]
        if len(set(desired)) != len(desired):
            raise PlayerCommandFailed("Duplicate MA queue item IDs")
        prepared: dict[str, tuple[str, PlayerMedia, str]] = {}
        existing = {m.queue_item_id for _, m in self._entries[index:]}
        for item in items:
            if item.queue_item_id in existing:
                continue
            media = await queues.player_media_from_queue_item(item)
            if media.queue_session_id != current.queue_session_id:
                return
            url = await self._player.mass.streams.resolve_stream_url(
                self._player.protocol_id, media
            )
            if "/single/" not in url:
                raise PlayerCommandFailed("Upcoming item is not a single-track stream")
            didl = create_didl_metadata(
                media, url, self._player.mass.streams.stream_url_serves_as_file(url)
            )
            prepared[item.queue_item_id] = (url, media, didl)

        async def guard() -> bool:
            if (
                revision != self._revision
                or self._unsubscribe is None
                or not self._edit_context(current)
            ):
                return False
            if await self._read_index() != index:
                self._dirty = True
                return False
            return (
                revision == self._revision
                and self._unsubscribe is not None
                and self._edit_context(current) is not None
            )

        await self._reconcile_items(index, desired, prepared, guard)

    async def _reconcile_items(
        self,
        index: int,
        desired: list[str],
        prepared: dict[str, tuple[str, PlayerMedia, str]],
        guard: Callable[[], Awaitable[bool]],
    ) -> None:
        """Remove obsolete tracks and insert or move the remaining future tracks."""
        changes = 0
        # Remove obsolete future entries from the end, one at a time (firmware
        # may ignore range end). Keep history and current track intact.
        for pos in range(len(self._entries) - 1, index - 1, -1):
            if self._entries[pos][1].queue_item_id in desired:
                continue
            if not await guard():
                return
            expected = self._entries.copy()
            expected.pop(pos)
            await self._apply_edit(
                "RemoveTracksInQueue",
                {"QueueName": "MA-Native", "RangStart": pos + 1, "RangEnd": pos + 1, "Action": ""},
                expected,
                index,
            )
            changes += 1
        for target, item_id in enumerate(desired, index):
            if target < len(self._entries) and self._entries[target][1].queue_item_id == item_id:
                continue
            if not await guard():
                return
            source = next(
                (
                    i
                    for i in range(target + 1, len(self._entries))
                    if self._entries[i][1].queue_item_id == item_id
                ),
                None,
            )
            if source is None:
                url, media, didl = prepared[item_id]
                expected = self._entries.copy()
                immediate = target == index
                if immediate:
                    expected.insert(target, (url, media))
                else:
                    expected.append((url, media))
                await self._apply_edit(
                    "AppendTracksInQueueEx",
                    {
                        "QueueContext": self._client.playlist_context([(url, didl)]),
                        "Direction": 1 if immediate else 0,
                        "StartIndex": index if immediate else len(self._entries),
                        "Play": 0,
                        "Action": "",
                    },
                    expected,
                    index,
                )
                changes += 1
                if immediate:
                    continue
                source = len(self._entries) - 1
            if source != target:
                if not await guard():
                    return
                expected = self._entries.copy()
                expected.insert(target, expected.pop(source))
                await self._apply_edit(
                    "MoveTracksInQueue",
                    {"QueueName": "MA-Native", "IndexList": source + 1, "ToIndex": target + 1},
                    expected,
                    index,
                )
                changes += 1
        if changes:
            self.logger.debug(
                "Native queue: reconciled %s edits, %s upcoming tracks", changes, len(desired)
            )
