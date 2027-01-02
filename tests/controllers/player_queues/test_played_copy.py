"""
Tests for the copy an item played on its own is pinned to.

Playing an item by the uri of one provider copy swaps in the library item, which carries
every copy. An audiobook keeps the copy the play request named, so it plays and resumes from
the account it was started from. A track only keeps it when the request asks for that copy.
"""

from __future__ import annotations

import inspect
from dataclasses import replace
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.enums import MediaType, PlayerType, QueueOption
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Audiobook,
    ItemMapping,
    MediaItemType,
    ProviderMapping,
    Radio,
    Track,
)
from music_assistant_models.player_queue import PlayerQueue
from music_assistant_models.queue_item import QueueItem, QueueItemOrigin

from music_assistant.constants import ATTR_SOURCE_PINNED
from music_assistant.controllers.player_queues import PlayerQueuesController
from music_assistant.controllers.player_queues.helpers import build_queue_item
from music_assistant.controllers.player_queues.media_resolver import MediaResolver
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.helpers.provider_access import PlaybackSources
from tests.common import bare_queue_controller, set_music_source_access
from tests.controllers.streams.test_unplayable_track_discovery import (
    QUEUE_ID as LOADED_QUEUE_ID,
)
from tests.controllers.streams.test_unplayable_track_discovery import (
    _load_controller,
    _mass,
    _provider,
)

FIRST = "spotify--first"
SECOND = "spotify--second"
ITEM_ID = "book"


def _mapping(instance: str) -> ProviderMapping:
    """Build the mapping of the item on the given Spotify account."""
    return ProviderMapping(item_id=ITEM_ID, provider_domain="spotify", provider_instance=instance)


# the same audiobook on two accounts of one service, linked into one library item
LIBRARY_BOOK = Audiobook(
    item_id="7",
    provider="library",
    name="Dune",
    provider_mappings={_mapping(FIRST), _mapping(SECOND)},
)


def _loaded_provider(instance_or_domain: str, **_kwargs: bool) -> SimpleNamespace | None:
    """Return the loaded account for an instance id, or the first account of a service."""
    return next(
        (
            SimpleNamespace(
                instance_id=instance, domain="spotify", available=True, is_streaming_provider=True
            )
            for instance in (FIRST, SECOND)
            if instance_or_domain in (instance, instance.split("--", maxsplit=1)[0])
        ),
        None,
    )


def _controller(resolved: MediaItemType) -> PlayerQueuesController:
    """
    Build a bare controller whose play requests go through the real resolver.

    :param resolved: The item each uri or mapping of a play request resolves to.
    """
    ctrl = bare_queue_controller()
    ctrl.logger = Mock()
    ctrl.mass = Mock()
    ctrl.mass.get_provider = Mock(side_effect=_loaded_provider)
    ctrl.mass.music.get_item_by_uri = AsyncMock(return_value=resolved)
    ctrl.mass.music.get_resume_position = AsyncMock(return_value=(False, 0))
    ctrl.mass.players.get_player = Mock(return_value=Mock(extra_data={}))
    lock_cm = MagicMock()
    lock_cm.__aenter__ = AsyncMock(return_value=None)
    lock_cm.__aexit__ = AsyncMock(return_value=None)
    ctrl.mass.players.get_group_and_player_lock = Mock(return_value=lock_cm)
    ctrl.get_config_value = Mock(return_value=QueueOption.REPLACE.value)  # type: ignore[method-assign]
    ctrl._set_transitioning = Mock()  # type: ignore[method-assign]
    ctrl.signal_update = Mock()  # type: ignore[method-assign]
    ctrl.on_player_update = Mock()  # type: ignore[method-assign]
    ctrl.store_sources = Mock()  # type: ignore[method-assign]
    ctrl._apply_shuffle = AsyncMock()  # type: ignore[method-assign]
    ctrl._enqueue_with_option = AsyncMock()  # type: ignore[method-assign]
    resolver = MediaResolver.__new__(MediaResolver)
    resolver.mass = ctrl.mass
    resolver.logger = Mock()
    ctrl._media_resolver = resolver
    queue = PlayerQueue(queue_id="q1", active=True, display_name="Q1", available=True, items=0)
    ctrl.get = Mock(return_value=queue)  # type: ignore[method-assign]
    ctrl._queue_data = {"q1": PlayerQueueData(queue=queue)}
    return ctrl


async def _enqueued(
    ctrl: PlayerQueuesController, request: str | ItemMapping, pin_source: bool = False
) -> QueueItem:
    """Play the request and return the single queue item it enqueued."""
    await ctrl._handle_play_media("q1", request, pin_source=pin_source)
    enqueue = cast("AsyncMock", ctrl._enqueue_with_option).await_args
    assert enqueue is not None
    queue_items = cast("list[QueueItem]", enqueue.args[1])
    assert len(queue_items) == 1
    return queue_items[0]


@pytest.mark.parametrize(
    ("request_", "pinned_instance"),
    [
        (f"{SECOND}://audiobook/{ITEM_ID}", SECOND),
        (
            ItemMapping(
                media_type=MediaType.AUDIOBOOK, item_id=ITEM_ID, provider=SECOND, name="Dune"
            ),
            SECOND,
        ),
        # a uri of the service names no account, so the one loaded first is used
        (f"spotify://audiobook/{ITEM_ID}", FIRST),
    ],
    ids=["uri of the second account", "mapping of the second account", "uri of the service"],
)
async def test_an_audiobook_keeps_the_account_it_was_started_from(
    request_: str | ItemMapping, pinned_instance: str
) -> None:
    """The library audiobook a provider copy resolves to is pinned to that copy."""
    ctrl = _controller(LIBRARY_BOOK)

    queue_item = await _enqueued(ctrl, request_)

    assert queue_item.media_item is LIBRARY_BOOK
    assert queue_item.origin == QueueItemOrigin(provider_instance=pinned_instance, item_id=ITEM_ID)
    # the progress of that same account is where the book resumes from
    cast("AsyncMock", ctrl.mass.music.get_resume_position).assert_awaited_once_with(
        LIBRARY_BOOK, userid=None, pinned=(pinned_instance, ITEM_ID)
    )


async def test_a_library_audiobook_is_not_pinned() -> None:
    """An audiobook played from the library names no copy, so the user's own account leads."""
    ctrl = _controller(LIBRARY_BOOK)

    queue_item = await _enqueued(ctrl, "library://audiobook/7")

    assert queue_item.origin is None
    cast("AsyncMock", ctrl.mass.music.get_resume_position).assert_awaited_once_with(
        LIBRARY_BOOK, userid=None, pinned=None
    )


async def test_a_single_track_is_not_pinned() -> None:
    """A track played on its own by a provider uri plays the best copy, as before."""
    track = Track(item_id="9", provider="library", name="Song", provider_mappings={_mapping(FIRST)})

    queue_item = await _enqueued(_controller(track), f"{SECOND}://track/{ITEM_ID}")

    assert queue_item.origin is None
    assert ATTR_SOURCE_PINNED not in queue_item.extra_attributes


@pytest.mark.parametrize(
    ("request_", "allowed", "pinned_instance"),
    [
        (f"{SECOND}://track/{ITEM_ID}", None, SECOND),
        # an account the listener may not play from is served by their own one of that service
        (f"{FIRST}://track/{ITEM_ID}", [SECOND], SECOND),
    ],
    ids=["the account named", "the listener's own account"],
)
async def test_a_single_track_is_pinned_when_the_request_asks_for_its_copy(
    request_: str, allowed: list[str] | None, pinned_instance: str
) -> None:
    """The library track a provider uri resolves to is marked and pinned to the copy named."""
    track = Track(
        item_id="9",
        provider="library",
        name="Song",
        provider_mappings={_mapping(FIRST), _mapping(SECOND)},
    )
    ctrl = _controller(track)
    set_music_source_access(ctrl.mass, dict.fromkeys((FIRST, SECOND)))

    with patch(
        f"{MediaResolver.__module__}.playback_sources_for",
        return_value=PlaybackSources(allowed, []),
    ):
        queue_item = await _enqueued(ctrl, request_, pin_source=True)

    assert queue_item.media_item is track
    assert queue_item.origin == QueueItemOrigin(provider_instance=pinned_instance, item_id=ITEM_ID)
    assert queue_item.extra_attributes == {ATTR_SOURCE_PINNED: True}


async def test_a_radio_station_is_pinned_when_the_request_asks_for_its_copy() -> None:
    """A station played as itself is marked and pinned to the copy named, like a track."""
    station = Radio(
        item_id="9",
        provider="library",
        name="Station",
        provider_mappings={_mapping(FIRST), _mapping(SECOND)},
    )
    ctrl = _controller(station)
    set_music_source_access(ctrl.mass, dict.fromkeys((FIRST, SECOND)))

    with patch(
        f"{MediaResolver.__module__}.playback_sources_for",
        return_value=PlaybackSources(None, []),
    ):
        queue_item = await _enqueued(ctrl, f"{SECOND}://radio/{ITEM_ID}", pin_source=True)

    assert queue_item.media_item is station
    assert queue_item.origin == QueueItemOrigin(provider_instance=SECOND, item_id=ITEM_ID)
    assert queue_item.extra_attributes == {ATTR_SOURCE_PINNED: True}


@pytest.mark.parametrize("pin_source", [True, False])
async def test_a_play_request_hands_over_whether_its_copy_is_asked_for(pin_source: bool) -> None:
    """The API argument reaches the handler that resolves the request."""
    ctrl = _controller(LIBRARY_BOOK)
    player = ctrl.mass.players.get_player.return_value  # type: ignore[attr-defined]
    player.type = PlayerType.PLAYER
    player.offline_by_power_control = False
    ctrl.mass.players.get_playback_owner = Mock(side_effect=lambda player: player)  # type: ignore[method-assign]
    ctrl._check_player_permission = Mock()  # type: ignore[method-assign]
    handler = AsyncMock()

    with patch.object(ctrl, "_handle_play_media", handler):
        await ctrl.play_media("q1", f"{SECOND}://track/{ITEM_ID}", pin_source=pin_source)

    assert handler.await_args is not None
    assert (
        inspect.signature(PlayerQueuesController._handle_play_media)
        .bind(ctrl, *handler.await_args.args)
        .arguments["pin_source"]
        is pin_source
    )


async def test_a_library_track_names_no_copy_to_pin() -> None:
    """Asking for the copy of a library uri plays the track as without asking."""
    track = Track(item_id="9", provider="library", name="Song", provider_mappings={_mapping(FIRST)})

    queue_item = await _enqueued(_controller(track), "library://track/9", pin_source=True)

    assert queue_item.origin is None
    assert ATTR_SOURCE_PINNED not in queue_item.extra_attributes


TIDAL = "tidal--hifi"


def _tidal_copy(item_id: str) -> ProviderMapping:
    """Build a copy of a track on Tidal."""
    return ProviderMapping(item_id=item_id, provider_domain="tidal", provider_instance=TIDAL)


@pytest.mark.parametrize(
    ("version_plays", "streams"), [(True, "asked-for"), (False, "other-edition")]
)
async def test_a_track_streams_from_the_version_asked_for_that_the_library_does_not_link(
    version_plays: bool, streams: str
) -> None:
    """The copy asked for outlives the reload of the library track, whose own copy stays behind."""
    tidal = _provider(TIDAL)
    serve = tidal.get_stream_details.side_effect

    async def _serve(item_id: str, media_type: MediaType) -> object:
        if item_id == "asked-for" and not version_plays:
            raise MediaNotFoundError("gone")
        return await serve(item_id, media_type)

    tidal.get_stream_details = AsyncMock(side_effect=_serve)
    mass = _mass([tidal])
    mass.music.mark_provider_mapping_unavailable = AsyncMock()
    mass.streams.audio = StreamsAudio(mass)
    # the queue has no player
    mass.player_queues.player_id_for.return_value = None
    # the library links the track to another edition on the service only
    stored = Track(
        item_id="9",
        provider="library",
        name="Song",
        provider_mappings={_tidal_copy("other-edition")},
    )
    mass.music.get_library_item_by_prov_id = AsyncMock(
        side_effect=lambda *_: Track.from_dict(stored.to_dict())
    )
    queue_item = build_queue_item(
        LOADED_QUEUE_ID,
        replace(stored, provider_mappings={_tidal_copy("asked-for"), *stored.provider_mappings}),
        userid=None,
        origin=QueueItemOrigin(
            container=ItemMapping(
                media_type=MediaType.ALBUM, item_id="4", provider="library", name="Album"
            ),
            provider_instance=TIDAL,
            item_id="asked-for",
        ),
        source_pinned=True,
    )

    await _load_controller(mass, queue_item)._load_item(queue_item)

    assert queue_item.streamdetails is not None
    assert (queue_item.streamdetails.provider, queue_item.streamdetails.item_id) == (TIDAL, streams)
    assert queue_item.media_item is not None
    assert {x.item_id for x in queue_item.media_item.provider_mappings} == {
        "asked-for",
        "other-edition",
    }
