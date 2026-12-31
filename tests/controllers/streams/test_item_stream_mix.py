"""
Tests that the stream of a single queue item mixes into the next item as the playback method does.

A crossfade or a declared tail overlap goes into the stream of an item for a player that plays
gapless, on the player queue or the continuous stream. A player that plays track by track has each
next item started by the queue, so the stream of an item never carries the start of the next one.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType, PlayerFeature
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails, TailOverlap

from music_assistant.constants import CONF_PLAYBACK_METHOD, PlaybackMethod
from music_assistant.controllers.streams import StreamsController
from music_assistant.controllers.streams.delivery import ItemDelivery
from music_assistant.models.player_protocol import Delivery, PlaybackQuirk, PlayerProtocol
from tests.common import mock_player_mass

QUEUE_ID = "queue-1"
NOT_GAPLESS = "does not play gapless"
NOT_MIXED_BY_METHOD = "does not mix tracks with its playback method"

# every playback method on a player with and without gapless, and why its item streams are not
# mixed, None for a player whose item streams are
EVERY_PLAYER = pytest.mark.parametrize(
    ("method", "gapless", "refusal"),
    [
        (PlaybackMethod.PLAYER_QUEUE, True, None),
        (PlaybackMethod.PLAYER_QUEUE, False, NOT_GAPLESS),
        (PlaybackMethod.CONTINUOUS, True, None),
        (PlaybackMethod.CONTINUOUS, False, NOT_GAPLESS),
        (PlaybackMethod.TRACK_BY_TRACK, True, NOT_MIXED_BY_METHOD),
        (PlaybackMethod.TRACK_BY_TRACK, False, NOT_GAPLESS),
    ],
    ids=[
        "gapless player queue",
        "player queue without gapless",
        "gapless continuous stream",
        "continuous stream without gapless",
        "gapless track by track",
        "track by track without gapless",
    ],
)


class _Speaker(PlayerProtocol):
    """A protocol of a speaker that takes a file past its end as an error."""

    @property
    def default_playback_quirks(self) -> set[PlaybackQuirk]:
        """Return that every file needs the length it declared."""
        return {PlaybackQuirk.REQUIRES_COMPLETE_FILES}


def _speaker(method: PlaybackMethod, gapless: bool) -> Any:
    """
    Return a speaker that is handed its next track, set to the given playback method.

    :param method: The playback method the user picked.
    :param gapless: Whether the speaker plays gapless.
    """
    # the protocol's __init__ depends on a full provider and server; what the streams read of
    # it only needs its id, its config, its features, its name and a players controller
    speaker: Any = object.__new__(_Speaker)
    speaker.mass = mock_player_mass()
    speaker._protocol_id = "speaker_1"
    speaker._cache = {}
    speaker._player = None
    speaker._attr_name = "Kitchen"
    speaker._attr_supported_features = {PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE}
    if gapless:
        speaker._attr_supported_features.add(PlayerFeature.GAPLESS_PLAYBACK)
    values = {CONF_PLAYBACK_METHOD: method.value}
    config = MagicMock()
    config.get_value = MagicMock(side_effect=lambda key, default=None: values.get(key, default))
    speaker._config = config
    assert speaker.playback_method is method
    return speaker


def _controller() -> Any:
    """Return a streams controller for a queue with crossfade on."""
    controller: Any = StreamsController.__new__(StreamsController)
    controller.logger = MagicMock()
    controller.mass = MagicMock()
    controller.audio = MagicMock()
    controller.audio.fade_into_pending.return_value = False
    controller.get_crossfade_mode = MagicMock(return_value=CrossfadeMode.STANDARD_CROSSFADE)
    return controller


def _logged(controller: Any) -> str:
    """
    Return the last debug line the controller logged.

    :param controller: The streams controller.
    """
    message, *args = controller.logger.debug.call_args.args
    return str(message % tuple(args))


def _queue() -> Any:
    """Return a queue with crossfade on and no audio overlay."""
    return SimpleNamespace(
        queue_id=QUEUE_ID, crossfade_enabled=True, overlay_enabled=False, overlay_source=None
    )


def _item(
    media_type: MediaType = MediaType.TRACK, tail_overlap: TailOverlap | None = None
) -> QueueItem:
    """
    Return a queue item with its stream details loaded.

    :param media_type: The type of the item.
    :param tail_overlap: The overlap its tail declares with the next item, if any.
    """
    item = QueueItem(queue_id=QUEUE_ID, queue_item_id="item-1", name="Song", duration=180)
    item.streamdetails = StreamDetails(
        provider="local--1",
        item_id="1",
        audio_format=AudioFormat(content_type=ContentType.FLAC),
        media_type=media_type,
        allow_seek=True,
        tail_overlap=tail_overlap,
    )
    return item


@EVERY_PLAYER
def test_a_crossfade_goes_into_an_item_stream_where_the_playback_method_mixes(
    method: PlaybackMethod, gapless: bool, refusal: str | None
) -> None:
    """The stream of a track carries the crossfade into the next one, else it says why not."""
    controller = _controller()

    mode = controller._select_item_crossfade_mode(_queue(), _item(), _speaker(method, gapless))

    if refusal is None:
        assert mode is CrossfadeMode.STANDARD_CROSSFADE
        controller.logger.debug.assert_not_called()
    else:
        assert mode is CrossfadeMode.DISABLED
        assert _logged(controller).startswith(f"Crossfade disabled: player Kitchen {refusal}, ")


@EVERY_PLAYER
def test_a_declared_tail_overlap_goes_into_an_item_stream_where_the_playback_method_mixes(
    method: PlaybackMethod, gapless: bool, refusal: str | None
) -> None:
    """The stream of an item plays its tail over the next one, else it says why not."""
    controller = _controller()
    item = _item(MediaType.PODCAST_EPISODE, TailOverlap(duration=5, next_queue_item_id="item-2"))

    mode = controller._select_item_crossfade_mode(_queue(), item, _speaker(method, gapless))

    if refusal is None:
        assert mode is CrossfadeMode.VOICE_OVER
    else:
        assert mode is CrossfadeMode.DISABLED
        assert _logged(controller) == f"Ignoring the tail overlap of Song: player Kitchen {refusal}"


@pytest.mark.parametrize("method", list(PlaybackMethod))
def test_a_radio_station_is_never_mixed_into_the_next_item(method: PlaybackMethod) -> None:
    """A station has no end, so its stream is mixed into nothing, whatever the method."""
    controller = _controller()

    mode = controller._select_item_crossfade_mode(
        _queue(), _item(MediaType.RADIO), _speaker(method, gapless=True)
    )

    assert mode is CrossfadeMode.DISABLED


@EVERY_PLAYER
def test_a_track_is_a_file_for_a_speaker_unless_it_is_mixed(
    method: PlaybackMethod, gapless: bool, refusal: str | None
) -> None:
    """A mixed track ends short of the length a file declares, a track that is not mixed does not."""
    controller = _controller()

    is_file = ItemDelivery(controller)._can_be_served_in_parts(
        _speaker(method, gapless), _queue(), _item(), at_request=True, delivery=Delivery.FILE
    )

    assert is_file is (refusal is not None)
