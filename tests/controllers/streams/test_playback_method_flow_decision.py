"""
Tests that the playback method alone decides whether a queue plays as one continuous stream.

Crossfade, the audio overlay and a plugin that asks for the item boundaries of a queue to be
mixed do not put its player in flow mode: a player that plays track by track keeps doing so, and
plays without crossfade where it cannot blend tracks.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import ContentType, CrossfadeMode, MediaType, PlayerFeature
from music_assistant_models.media_items import AudioFormat, ItemMapping
from music_assistant_models.player import PlayerMedia

from music_assistant.controllers.streams import StreamsController
from music_assistant.controllers.streams.delivery import ItemDelivery
from music_assistant.controllers.streams.live_sources import LiveSources

PCM_FORMAT = AudioFormat(content_type=ContentType.PCM_S16LE, sample_rate=44100, bit_depth=16)
OVERLAY_SOURCE = ItemMapping(item_id="rain", provider="ambient", name="Rain")


def _controller(
    *, flow_mode: bool, crossfade: bool, overlay: bool, boundary_mix: bool = False
) -> Any:
    """
    Return a streams controller with one player that does not play gapless.

    :param flow_mode: Whether the output protocol of the player plays a continuous stream.
    :param crossfade: Whether the queue has crossfade on.
    :param overlay: Whether the queue has the audio overlay on, with a sound picked.
    :param boundary_mix: Whether a plugin requires the item boundaries of the queue mixed.
    """
    controller: Any = StreamsController.__new__(StreamsController)
    controller._base_url = "http://mass:8097"
    controller._boundary_mix_owners = {}
    controller.mass = mass = MagicMock()
    controller._item_delivery = ItemDelivery(controller)
    controller._live_sources = LiveSources(controller)
    controller.logger = MagicMock()
    player = MagicMock()
    # no group that hands its members one shared stream
    player.own_protocol.get_shared_stream.return_value = None
    mass.players.get_player.return_value = player
    protocol = MagicMock()
    protocol.flow_mode = flow_mode
    protocol.supported_features = {PlayerFeature.PLAY_MEDIA, PlayerFeature.ENQUEUE}
    protocol.supports_feature.side_effect = lambda feature: feature in protocol.supported_features
    protocol.output_codec_for.return_value = ContentType.FLAC
    mass.players.get_output_protocol.return_value = protocol
    mass.player_queues.get.return_value = SimpleNamespace(
        queue_id="queue-1",
        crossfade_enabled=crossfade,
        overlay_enabled=overlay,
        overlay_source=OVERLAY_SOURCE if overlay else None,
    )
    controller.audio = MagicMock()
    controller._get_flow_start_item = MagicMock()
    controller._update_audio_processing_context = MagicMock()
    controller._count_as_output_stream = lambda stream: stream
    controller._follow_single_item_stream = lambda stream, *_args, **_kwargs: stream
    controller.set_boundary_mix_required("queue-1", "ai_radio", boundary_mix)
    return controller


def _media(media_type: MediaType = MediaType.TRACK) -> PlayerMedia:
    """Return queue media with the data needed to resolve its stream."""
    return PlayerMedia(
        uri="library://track/1",
        media_type=media_type,
        source_id="queue-1",
        queue_item_id="item-1",
        queue_session_id="session-1",
    )


@pytest.mark.parametrize(
    ("crossfade", "overlay", "boundary_mix"),
    [(True, False, False), (False, True, False), (True, True, False), (False, False, True)],
    ids=["crossfade", "overlay", "both", "mixed boundaries"],
)
@pytest.mark.parametrize(
    ("flow_mode", "expected_route"),
    [(False, "single"), (True, "flow")],
    ids=["queued on the player", "continuous stream"],
)
async def test_the_playback_method_decides_the_route(
    crossfade: bool, overlay: bool, boundary_mix: bool, flow_mode: bool, expected_route: str
) -> None:
    """A queue with crossfade, the overlay or mixed boundaries plays its player's method's route."""
    controller = _controller(
        flow_mode=flow_mode, crossfade=crossfade, overlay=overlay, boundary_mix=boundary_mix
    )

    url = await controller.resolve_stream_url("player-1", _media())

    assert url == f"http://mass:8097/{expected_route}/session-1/queue-1/item-1/player-1.flac"


async def test_a_radio_station_stays_a_single_stream_with_the_overlay() -> None:
    """A radio station is never part of the flow stream, also on a continuous stream player."""
    controller = _controller(flow_mode=True, crossfade=True, overlay=True)

    url = await controller.resolve_stream_url("player-1", _media(MediaType.RADIO))

    assert url.startswith("http://mass:8097/single/")


@pytest.mark.parametrize(
    ("flow_mode", "flow_stream"),
    [(False, False), (True, True)],
    ids=["queued on the player", "continuous stream"],
)
def test_the_raw_pcm_stream_follows_the_playback_method(flow_mode: bool, flow_stream: bool) -> None:
    """The raw PCM helper streams a queue with all of them on as its player's method says."""
    controller = _controller(flow_mode=flow_mode, crossfade=True, overlay=True, boundary_mix=True)
    queue_item = controller.mass.player_queues.get_item.return_value
    queue_item.media_type = MediaType.TRACK
    queue_item.streamdetails.tail_overlap = None
    queue_item.media_item = None
    controller.get_crossfade_mode = MagicMock(return_value=CrossfadeMode.STANDARD_CROSSFADE)
    controller.audio.fade_into_pending.return_value = False

    controller.get_stream(_media(), PCM_FORMAT, player_id="player-1")

    assert controller.audio.get_queue_flow_stream.called is flow_stream
    if not flow_stream:
        # the player does not play gapless, so its track plays without crossfade
        controller.audio.get_queue_item_stream.assert_called_once()
        controller.audio.get_queue_item_stream_with_smartfade.assert_not_called()
        # and a track that is not part of the flow stream does not carry the overlay
        controller.audio.get_overlay_mixed_stream.assert_not_called()
