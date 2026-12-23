"""Tests for the stream of a member's queue that a Sonos speaker plays for its group."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock
from urllib.parse import urlparse

import pytest
from music_assistant_models.enums import PlaybackState, PlayerFeature, QueueOption

from music_assistant.constants import CONF_PLAYBACK_METHOD
from music_assistant.controllers.streams.controller import (
    _resolve_queue_item,
    _resolve_queue_request,
)
from music_assistant.providers.sonos.player import SonosPlayer

# the real server with fake speakers
from tests.scenarios.conftest import scenario  # noqa: F401
from tests.scenarios.harness import TEST_TRACK_URI
from tests.scenarios.test_grouping import (
    GROUPING,
    _device,
    _group,
    _load_music,
    _player_id,
    _state,
)

if TYPE_CHECKING:
    from music_assistant_models.player import PlayerMedia

    from tests.scenarios.harness import FakeProtocol, Scenario


async def _speakers_that_take_a_queue(
    scenario: Scenario,  # noqa: F811
) -> tuple[FakeProtocol, FakeProtocol, FakeProtocol]:
    """
    Attach the speakers Kitchen, Office and Den, which take a queue's next item ahead of time.

    Kitchen plays a queue item by item, Office as one continuous stream.
    """
    sonos = await scenario.add_provider("sonos")
    names = ("Kitchen", "Office", "Den")
    ids = [f"sonos_{name.lower()}" for name in names]
    speakers = tuple(
        sonos.protocol(
            protocol_id,
            name,
            identifiers=_device(number),
            supported_features={*GROUPING, PlayerFeature.ENQUEUE},
            can_group_with={other for other in ids if other != protocol_id},
        )
        for number, (protocol_id, name) in enumerate(zip(ids, names, strict=True), start=10)
    )
    for speaker in speakers:
        await scenario.register(speaker)
    await scenario.mass.config.save_protocol_config(
        speakers[1].protocol_id, {CONF_PLAYBACK_METHOD: "continuous"}
    )
    await scenario.idle()
    kitchen, office, den = speakers
    return kitchen, office, den


def _renderer_id(speaker: FakeProtocol, media: PlayerMedia) -> str:
    """Return the id a Sonos speaker in the place of the given one asks for the media under."""
    return SonosPlayer._renderer_id_for(cast("SonosPlayer", speaker), media)


def _loaded_media(speaker: FakeProtocol) -> PlayerMedia:
    """Return the media a speaker was told to play last."""
    return cast("PlayerMedia", [x for x in speaker.commands if x[0] == "play_media"][-1][1])


async def _window_url(
    scenario: Scenario,  # noqa: F811
    speaker: FakeProtocol,
    loaded: PlayerMedia,
    queue_index: int,
) -> str:
    """
    Return the url a Sonos speaker in the place of the given one reads for a queue position.

    :param loaded: The media of the queue the speaker was loaded with.
    :param queue_index: The position in that queue.
    """
    assert loaded.source_id is not None
    queues = scenario.mass.player_queues
    queue_item = queues.get_item(loaded.source_id, queue_index)
    assert queue_item is not None
    media = await queues.player_media_from_queue_item(queue_item)
    # a window names the session of the load the speaker read it for
    media.queue_session_id = loaded.queue_session_id
    return await scenario.mass.streams.resolve_stream_url(
        _renderer_id(speaker, media), media, queue_index=queue_index
    )


def _renderer_in(stream_url: str) -> str:
    """Return the renderer a stream url of one queue position names."""
    # /single/<session>/<queue>/pos/<index>/<renderer>.<format>[/index.m3u8]
    return urlparse(stream_url).path.split("/pos/", 1)[1].split("/")[1].split(".")[0]


@pytest.mark.parametrize("group", ["a native pair", "a dynamic sync group"])
async def test_a_members_queue_stays_with_the_speaker_that_plays_it_once_the_member_left(
    scenario: Scenario,  # noqa: F811
    group: str,
) -> None:
    """
    A member's queue that its group plays through Kitchen goes on as Kitchen's stream.

    Office sends what is played on it to its group. An item of its queue is played: Kitchen,
    which leads, gets it. Office then leaves the group while Kitchen plays on. The url Kitchen
    read for the next position before that is still served to Kitchen with its own settings
    (item by item), Kitchen is told which item is served, not Office, and its next window
    holds the same url.
    """
    kitchen, office, den = await _speakers_that_take_a_queue(scenario)
    assert (kitchen.flow_mode, office.flow_mode) == (False, True)
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    players, queues = scenario.mass.players, scenario.mass.player_queues
    await scenario.configure_player(office_id, play_media_overrides_group=False)
    await _load_music(scenario)
    for _ in range(2):
        await queues.play_media(office_id, TEST_TRACK_URI, option=QueueOption.ADD)
    office_queue_id = queues.queue_id_for(office_id)
    if group == "a native pair":
        await players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id])
        await scenario.idle()
        await scenario.play(kitchen_id)
    else:
        group_id = await _group(
            scenario, "sync_group", kitchen_id, office_id, _player_id(scenario, den)
        )
        await scenario.play(group_id)
    # the members report the group they play in a moment later
    await scenario.idle()
    assert _state(scenario, office_id).synced_to == kitchen_id

    await scenario.command(queues.play_index(office_id, 0))
    await scenario.advance(5)
    loaded = _loaded_media(kitchen)
    assert loaded.source_id == office_queue_id
    session_id = queues.queue_data(office_queue_id).session_id
    assert session_id is not None
    assert loaded.queue_session_id == session_id
    next_url = await _window_url(scenario, kitchen, loaded, 1)
    assert f"/single/{session_id}/{office_queue_id}/pos/1/" in next_url
    renderer_id = _renderer_in(next_url)

    await scenario.command(players.cmd_ungroup(office_id))
    await scenario.advance(5)

    assert _state(scenario, kitchen_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, office_id).synced_to is None
    assert queues.queue_data(office_queue_id).session_id == session_id
    _, _, renderer = _resolve_queue_request(scenario.mass, office_queue_id, session_id, renderer_id)
    assert renderer is kitchen
    served = {speaker: MagicMock() for speaker in (kitchen, office)}
    for speaker, on_position_served in served.items():
        speaker.on_queue_position_served = on_position_served  # type: ignore[method-assign]
    request = MagicMock(method="GET", match_info={"queue_index": "1"})
    item = _resolve_queue_item(scenario.mass, request, office_queue_id, renderer)
    served[kitchen].assert_called_once_with(1, item.queue_item_id)
    served[office].assert_not_called()
    assert await _window_url(scenario, kitchen, loaded, 1) == next_url
    await players.cmd_stop(kitchen_id)
