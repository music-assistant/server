"""Tests of the track that Plex timeline reports name, and its playQueueItemID."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

import pytest
from music_assistant_models.enums import PlaybackState, RepeatMode

from music_assistant.constants import ATTR_SHOWN_AS
from music_assistant.providers.plex_connect.timeline import TimelineMixin
from tests.common import use_queue_id_binding


class _TimelineHandler(TimelineMixin):
    """TimelineMixin with the host-class attributes mocked."""

    def __init__(self) -> None:
        self.provider = Mock()
        use_queue_id_binding(self.provider.mass.player_queues)
        self.provider.instance_id = "plex--instance1"
        self.provider._baseurl = "http://plex.local:32400"
        self.provider._plex_server = Mock(machineIdentifier="machine1")
        self._ma_player_id = "player1"
        self.play_queue_id: str | None = "77"
        self.play_queue_version = 1
        self.play_queue_item_ids: dict[int, int] = {}


def _make_queue(current_index: int) -> SimpleNamespace:
    return SimpleNamespace(current_index=current_index)


def _play_queue_params(handler: _TimelineHandler, current_index: int) -> dict[str, str]:
    get_queue = cast("Mock", handler.provider.mass.player_queues.get)
    get_queue.return_value = _make_queue(current_index)
    params = handler._play_queue_params()
    get_queue.assert_called_with("player1")
    return params


def _build_attrs(handler: _TimelineHandler, queue: Any) -> list[str]:
    track = Mock()
    with patch(
        "music_assistant.providers.plex_connect.timeline.plex_key_for_item",
        return_value="/library/metadata/1234",
    ):
        return handler._build_timeline_attributes(
            track,
            state="playing",
            duration=180000,
            time_ms=1000,
            volume=50,
            shuffle=0,
            repeat=0,
            controllable="playPause",
            queue=queue,
        )


def test_known_play_queue_item_id_is_reported() -> None:
    """A track with a known playQueueItemID includes it in the timeline."""
    handler = _TimelineHandler()
    handler.play_queue_item_ids = {21: 900021}
    attrs = _build_attrs(handler, _make_queue(current_index=21))
    assert 'playQueueItemID="900021"' in attrs
    assert 'containerKey="/playQueues/77"' in attrs


def test_unknown_play_queue_item_id_is_omitted() -> None:
    """
    A track beyond the fetched play queue window must not fabricate an ID.

    playQueueItemIDs are server-global; a made-up value can reference an
    unrelated item (e.g. a TV episode) and corrupt the Plex play history.
    """
    handler = _TimelineHandler()
    handler.play_queue_item_ids = {i: 900000 + i for i in range(21)}
    attrs = _build_attrs(handler, _make_queue(current_index=21))
    assert not any(attr.startswith("playQueueItemID=") for attr in attrs)
    # the play queue itself is still referenced
    assert 'playQueueID="77"' in attrs


def test_no_play_queue_omits_queue_attributes() -> None:
    """Without a Plex play queue, no queue attributes are reported."""
    handler = _TimelineHandler()
    handler.play_queue_id = None
    attrs = _build_attrs(handler, _make_queue(current_index=0))
    assert not any("playQueue" in attr for attr in attrs)


def test_server_timeline_omits_fabricated_item_id() -> None:
    """The play queue of the server timeline report is dropped for unmapped tracks."""
    handler = _TimelineHandler()
    handler.play_queue_item_ids = {i: 900000 + i for i in range(21)}
    assert _play_queue_params(handler, current_index=21) == {}


def test_server_timeline_reports_known_item_id() -> None:
    """The server timeline report places a mapped track in its play queue."""
    handler = _TimelineHandler()
    handler.play_queue_item_ids = {21: 900021}
    assert _play_queue_params(handler, current_index=21) == {
        "containerKey": "/playQueues/77",
        "playQueueItemID": "900021",
    }


def test_server_timeline_without_play_queue() -> None:
    """Without a Plex play queue, the server timeline report has no play queue."""
    handler = _TimelineHandler()
    handler.play_queue_id = None
    handler.play_queue_item_ids = {0: 900000}
    assert _play_queue_params(handler, current_index=0) == {}


@pytest.mark.parametrize("hidden", [False, True])
async def test_a_controller_is_not_told_the_key_of_a_hidden_track(hidden: bool) -> None:
    """A track that is hidden on displays plays without its Plex key in the timeline."""
    handler = _TimelineHandler()
    mapping = SimpleNamespace(provider_instance="plex--instance1", item_id="/library/metadata/1234")
    current_item = SimpleNamespace(
        media_item=SimpleNamespace(duration=180, provider_mappings=[mapping]),
        extra_attributes={ATTR_SHOWN_AS: "Music Quiz"} if hidden else {},
    )
    players = cast("Mock", handler.provider.mass.players)
    players.get_player.return_value = Mock(group_volume=50, playback_state=PlaybackState.PLAYING)
    players.get_active_queue.return_value = SimpleNamespace(
        current_index=0,
        current_item=current_item,
        shuffle_enabled=False,
        repeat_mode=RepeatMode.OFF,
        corrected_elapsed_time=1,
        state=PlaybackState.PLAYING,
    )

    timeline = await handler._build_timeline_xml()

    assert 'state="playing"' in timeline
    assert ("1234" in timeline) is not hidden
