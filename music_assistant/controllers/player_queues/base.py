"""
Shared base for the Player Queues controller and its logic mixins.

The controller's loading, playback-tracking, stream-feeding, stream-end, sleep timer and stream
slot logic is split across mixins (see queue_loader/playback_tracker/stream_feeder/stream_end/
sleep_timer/stream_slots). They operate on the controller's own per-queue records and call back into
its core operations. This base declares that shared surface - the per-queue state, the stateful
helper services and the core-operation signatures - so each mixin type-checks on its own while the
real implementations live on PlayerQueuesController.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from music_assistant.models.core_controller import CoreController

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager, AbstractContextManager

    from music_assistant_models.enums import QueueOption
    from music_assistant_models.media_items import ItemMapping, MediaItemType
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.controllers.player_queues.autoplay import Autoplay
    from music_assistant.controllers.player_queues.helpers import CompareState
    from music_assistant.controllers.player_queues.managed_pool import ManagedPool
    from music_assistant.controllers.player_queues.media_resolver import MediaResolver
    from music_assistant.controllers.player_queues.smart_shuffle import SmartShuffle
    from music_assistant.controllers.player_queues.state import (
        LoadingStart,
        PlayAction,
        PlayerQueueData,
    )
    from music_assistant.models.music_provider import MusicProvider
    from music_assistant.models.player import Player, PlayerMedia
    from music_assistant.models.player_protocol import PlayerProtocol


class _PlayerQueuesBase(CoreController):
    """
    Shared state and core-operation contract for the player-queues logic mixins.

    Carries the per-queue records and stateful helper services the mixins operate on, plus the
    signatures of the controller operations they call into.
    """

    domain: str = "player_queues"

    # per-queue records + stateful helper services, populated in PlayerQueuesController.__init__
    _queue_data: dict[str, PlayerQueueData]
    _autoplay: Autoplay
    _smart_shuffle: SmartShuffle
    _managed_pool: ManagedPool
    _media_resolver: MediaResolver

    if TYPE_CHECKING:
        # core operations implemented on PlayerQueuesController
        def queue_id_for(self, player_id: str) -> str: ...
        def player_id_for(self, queue_id: str) -> str: ...
        def get(self, queue_id: str) -> PlayerQueue | None: ...
        def queue_data_or_none(self, queue_id: str) -> PlayerQueueData | None: ...
        def get_item(
            self, queue_id: str, item_id_or_index: int | str | None
        ) -> QueueItem | None: ...
        def committed_index(self, queue_id: str) -> int | None: ...
        def index_by_id(self, queue_id: str, queue_item_id: str) -> int | None: ...
        def get_next_item(self, queue_id: str, cur_index: int | str) -> QueueItem | None: ...
        def keep_play_start(self, queue_item: QueueItem, next_start: float) -> None: ...
        def plays_now_or_next(self, queue_item: QueueItem) -> bool: ...
        def mark_ended(self, queue_id: str) -> None: ...
        def signal_update(self, queue_id: str, items_changed: bool = False) -> None: ...
        def on_player_update(
            self, player: Player, changed_values: dict[str, tuple[Any, Any]]
        ) -> None: ...
        def is_smart_shuffle_active(self, queue: PlayerQueue) -> bool: ...
        def store_sources(self, queue: PlayerQueue, items: list[MediaItemType]) -> None: ...
        async def load(
            self,
            queue_id: str,
            queue_items: list[QueueItem],
            insert_at_index: int = 0,
            keep_remaining: bool = True,
            keep_played: bool = True,
            shuffle: bool = False,
            pin_first: bool = False,
        ) -> None: ...
        async def play_index(
            self,
            queue_id: str,
            index: int | str,
            seek_position: int = 0,
            fade_in: bool = False,
        ) -> None: ...
        async def resume(self, queue_id: str, fade_in: bool | None = None) -> None: ...
        async def load_next_queue_item(self, queue_id: str, current_item_id: str) -> QueueItem: ...
        async def player_media_from_queue_item(self, queue_item: QueueItem) -> PlayerMedia: ...
        def update_next_item_on_player(self, queue_id: str, force: bool = False) -> None: ...
        def get_playback_protocol(self, queue_id: str) -> PlayerProtocol | None: ...
        def release_unneeded_audio(self, queue_id: str) -> None: ...
        async def _load_item(
            self,
            queue_item: QueueItem,
            is_start: bool = False,
            seek_position: int = 0,
            fade_in: bool = False,
        ) -> None: ...
        async def _abort_source_buffer(
            self,
            item: QueueItem,
            started_item: QueueItem | None = None,
            only_when_saturated: bool = False,
        ) -> None: ...
        async def _handle_stop(
            self, queue_id: str, keep_sleep_timer: bool = False, pause: bool = False
        ) -> None: ...
        def _end_stream_slot_reservations(
            self, queue_id: str, unneeded_only: bool = False
        ) -> None: ...
        def _repin_sleep_timer(self, queue_id: str) -> None: ...
        def _handle_sleep_timer(
            self, queue: PlayerQueue, prev_state: CompareState, new_state: CompareState
        ) -> None: ...
        def _set_transitioning(self, queue_id: str, value: bool) -> None: ...
        def _item_position(self, queue: PlayerQueue) -> float: ...
        def _hands_over_next_item(self, queue: PlayerQueue) -> bool: ...
        def _schedule_autoplay_fill(self, queue_id: str) -> None: ...
        def _drop_step(self, queue_id: str, drop_loading: bool = False) -> bool: ...
        def _in_place_of_step(
            self, queue_id: str, drop_loading: bool = False
        ) -> AbstractContextManager[None]: ...
        def _loading_start(
            self, queue_id: str, index: int | None, starts_playback: bool | None = True
        ) -> AbstractAsyncContextManager[LoadingStart]: ...
        def _as_play_action(self, player_id: str | None) -> AbstractContextManager[PlayAction]: ...
        async def _starts_playback(
            self,
            media: MediaItemType | ItemMapping | str | list[MediaItemType | ItemMapping | str],
            queue_id: str,
            option: QueueOption | None,
            radio_mode: bool = False,
        ) -> bool | None: ...
        def _show_play_action(
            self, queue_id: str, *, while_playing: bool = False
        ) -> AbstractContextManager[None]: ...
        def _own_play_action(self, queue_id: str) -> AbstractContextManager[None]: ...
        def _clear(self, queue_id: str, skip_stop: bool = False) -> None: ...
        async def _cleanup_queue_audio_data(
            self, queue_id: str, session_id: str | None = None
        ) -> None: ...
        def _single_source_slot_holder(
            self, streamed_item: QueueItem, next_item: QueueItem
        ) -> MusicProvider | None: ...
        async def _apply_shuffle(
            self, queue_id: str, option: QueueOption, shuffle: bool | None
        ) -> None: ...
        def _settled_shuffle(
            self, queue_id: str, option: QueueOption, shuffle: bool | None
        ) -> bool: ...
        # implemented on QueueLoaderMixin; declared here for the cross-mixin call in PlaybackTracker
        def _apply_probed_duration(self, queue_item: QueueItem) -> None: ...
        async def _fill_dynamic_tracks(self, queue_id: str) -> None: ...
