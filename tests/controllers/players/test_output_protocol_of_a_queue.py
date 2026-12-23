"""Tests for the protocol that renders a stream asked for under the id of a queue."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from music_assistant_models.enums import IdentifierType, QueueOption

from music_assistant.constants import CONF_PLAYBACK_METHOD, PlaybackMethod
from music_assistant.controllers.streams.controller import (
    _resolve_queue_item,
    _resolve_queue_request,
)

# the real server with fake providers
from tests.providers.sonos.test_member_queue_through_a_leader import _renderer_in, _window_url
from tests.scenarios.conftest import scenario  # noqa: F401
from tests.scenarios.harness import TEST_TRACK_URI
from tests.scenarios.test_grouping import (
    _device,
    _group,
    _load_music,
    _player_id,
    _speakers,
    _state,
)

if TYPE_CHECKING:
    from music_assistant.models.player_protocol import PlayerProtocol
    from tests.scenarios.harness import FakeProtocol, Scenario

# shaped like the id of a queue, which no queue has
UNBOUND_QUEUE_ID = "mq_0123456789abcdef"


async def _kitchen_and_office(
    scenario: Scenario,  # noqa: F811
) -> tuple[FakeProtocol, str, FakeProtocol, str]:
    """
    Attach the speakers Kitchen and Office.

    :return: The protocol and the player id of Kitchen, then of Office.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    return kitchen, _player_id(scenario, kitchen), office, _player_id(scenario, office)


def _output(scenario: Scenario, stream_id: str) -> PlayerProtocol | None:  # noqa: F811
    """Return the protocol the stream server has render a stream asked for under an id."""
    return scenario.mass.players.get_output_protocol(stream_id)


async def test_a_queue_is_rendered_for_the_player_that_holds_it(
    scenario: Scenario,  # noqa: F811
) -> None:
    """A queue's streams follow the queue to the player it moved to; a player's id stays put."""
    kitchen, kitchen_id, office, office_id = await _kitchen_and_office(scenario)
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    office_queue_id = queues.queue_id_for(office_id)
    assert kitchen_queue_id not in (kitchen_id, kitchen.protocol_id)
    await scenario.play(kitchen_id)

    assert _output(scenario, kitchen_queue_id) is kitchen
    with queues.changing_hands(kitchen_queue_id, office_queue_id):
        queues.move_playing_queue(kitchen_queue_id, office_queue_id)

    assert _output(scenario, kitchen_queue_id) is office
    assert _output(scenario, office_queue_id) is kitchen
    assert _output(scenario, kitchen_id) is kitchen
    assert _output(scenario, kitchen.protocol_id) is kitchen
    await scenario.mass.players.cmd_stop(office_id)


async def test_a_sync_groups_queue_is_rendered_by_its_leader_and_without_one_by_the_group(
    scenario: Scenario,  # noqa: F811
) -> None:
    """The queue of a sync group resolves as the id of the group does, with and without a leader."""
    kitchen, kitchen_id, office, office_id = await _kitchen_and_office(scenario)
    group_id = await _group(scenario, "sync_group", kitchen_id, office_id, dynamic=False)
    group_queue_id = scenario.mass.player_queues.queue_id_for(group_id)
    group = _output(scenario, group_id)
    assert group is not None
    assert group not in (kitchen, office)

    assert _output(scenario, group_queue_id) is group
    await scenario.play(group_id)
    leader = _output(scenario, group_id)
    assert leader in (kitchen, office)
    assert _output(scenario, group_queue_id) is leader
    await scenario.mass.players.cmd_stop(group_id)


async def test_a_members_queue_resolves_as_the_member_also_while_its_group_plays_it(
    scenario: Scenario,  # noqa: F811
) -> None:
    """
    The queue of a member that its group plays resolves as the member does, not as the group.

    With play_media_overrides_group off, an item of Office's queue is played through the group
    and Kitchen, which leads, gets it. The url Kitchen reads for the next position is served
    with Kitchen's settings (item by item, where Office plays one continuous stream) and told
    to Kitchen. With the setting on, Office leaves the group and plays its queue itself.
    """
    kitchen, kitchen_id, office, office_id = await _kitchen_and_office(scenario)
    await scenario.mass.config.save_protocol_config(
        kitchen.protocol_id, {CONF_PLAYBACK_METHOD: PlaybackMethod.TRACK_BY_TRACK.value}
    )
    group_id = await _group(scenario, "sync_group", kitchen_id, office_id, dynamic=False)
    queues = scenario.mass.player_queues
    office_queue_id = queues.queue_id_for(office_id)
    await _load_music(scenario)
    for _ in range(2):
        await queues.play_media(office_id, TEST_TRACK_URI, option=QueueOption.ADD)
    await scenario.configure_player(office_id, play_media_overrides_group=False)
    await scenario.play(group_id)
    # the members report the group they play in a moment later
    await scenario.idle()
    assert _output(scenario, group_id) is kitchen
    assert (kitchen.flow_mode, office.flow_mode) == (False, True)

    await queues.play_index(office_id, 0)
    await scenario.advance(5)

    loaded = [x for x in kitchen.commands if x[0] == "play_media"][-1][1]
    assert loaded.source_id == office_queue_id
    assert _output(scenario, office_queue_id) is office
    session_id = queues.queue_data(office_queue_id).session_id
    assert session_id is not None
    next_url = await _window_url(scenario, kitchen, loaded, 1)
    assert f"/single/{session_id}/{office_queue_id}/pos/1/" in next_url
    renderer_id = _renderer_in(next_url)
    _, _, renderer = _resolve_queue_request(scenario.mass, office_queue_id, session_id, renderer_id)
    assert renderer is kitchen
    served = {speaker: MagicMock() for speaker in (kitchen, office)}
    for speaker, on_position_served in served.items():
        speaker.on_queue_position_served = on_position_served  # type: ignore[method-assign]
    request = MagicMock(method="GET", match_info={"queue_index": "1"})
    item = _resolve_queue_item(scenario.mass, request, office_queue_id, renderer)
    served[kitchen].assert_called_once_with(1, item.queue_item_id)
    served[office].assert_not_called()

    await scenario.configure_player(office_id, play_media_overrides_group=True)
    kitchen_commands = len(kitchen.commands)
    await queues.play_index(office_id, 0)
    await scenario.advance(5)

    assert [(x[0], x[1].source_id) for x in office.commands if x[0] == "play_media"] == [
        ("play_media", office_queue_id)
    ]
    assert "play_media" not in [x[0] for x in kitchen.commands[kitchen_commands:]]
    assert ("set_members", None, [office.protocol_id]) in kitchen.commands[kitchen_commands:]
    assert _state(scenario, office_id).synced_to is None
    assert _state(scenario, kitchen_id).group_members == []
    assert _output(scenario, office_queue_id) is office
    assert _output(scenario, renderer_id) is kitchen
    await scenario.mass.players.cmd_stop(office_id)
    await scenario.mass.players.cmd_stop(group_id)


async def test_a_queue_shaped_id_without_a_queue_is_rendered_by_nobody(
    scenario: Scenario,  # noqa: F811
) -> None:
    """An id with the shape of a queue's that no queue has is not looked up as a player."""
    await _kitchen_and_office(scenario)

    assert _output(scenario, UNBOUND_QUEUE_ID) is None


async def test_the_queue_of_a_removed_player_is_rendered_by_nobody(
    scenario: Scenario,  # noqa: F811
) -> None:
    """A queue keeps the id of a removed player, whose streams nothing renders any more."""
    kitchen, kitchen_id, _, _ = await _kitchen_and_office(scenario)
    kitchen_queue_id = scenario.mass.player_queues.queue_id_for(kitchen_id)
    assert _output(scenario, kitchen_queue_id) is kitchen

    await scenario.unregister(kitchen)

    assert scenario.mass.player_queues.player_id_for(kitchen_queue_id) == kitchen_id
    assert _output(scenario, kitchen_queue_id) is None


async def test_the_queue_of_a_merged_player_is_rendered_by_nobody(
    scenario: Scenario,  # noqa: F811
) -> None:
    """
    The id of a player merged into another one names the kept player, its old queue nothing.

    A speaker and its AirPlay receiver ended up as two players, which are merged into the
    speaker's. The absorbed id is a legacy id of the kept player now, whose own queue stands
    for the speaker.
    """
    sonos = await scenario.add_provider("sonos")
    airplay = await scenario.add_provider("airplay")
    speaker = sonos.protocol("sonos_hall", "Hall", identifiers=_device(40))
    receiver = airplay.protocol(
        "airplay_hall", "Hall", role="audio", identifiers={IdentifierType.AIRPLAY_ID: "AA:40"}
    )
    await scenario.register(speaker)
    await scenario.advance(15)
    await scenario.register(receiver)
    await scenario.advance(15)
    await scenario.idle()
    kept_id, absorbed_id = _player_id(scenario, speaker), _player_id(scenario, receiver)
    assert kept_id != absorbed_id
    queues = scenario.mass.player_queues
    absorbed_queue_id = queues.queue_id_for(absorbed_id)

    await scenario.mass.players.merge_players(kept_id, absorbed_id)
    await scenario.idle()
    await scenario.play(kept_id)

    renderer = _output(scenario, kept_id)
    assert renderer in (speaker, receiver)
    assert queues.player_id_for(absorbed_queue_id) == absorbed_id
    assert _output(scenario, absorbed_id) is renderer
    assert _output(scenario, queues.queue_id_for(kept_id)) is speaker
    assert _output(scenario, absorbed_queue_id) is None
    await scenario.mass.players.cmd_stop(kept_id)


async def test_the_old_queue_of_a_player_back_under_its_id_with_another_is_rendered_by_nobody(
    scenario: Scenario,  # noqa: F811
) -> None:
    """
    A player that returns under its id with another queue leaves the queue it had before.

    A browser that only exists while it is connected is kept, gets the queue of Kitchen by a
    transfer and stops. It disconnects, its kept player is removed, and it connects and is kept
    again, while the server runs. It gets its id back, with another queue, as Kitchen holds the
    one that id would give. Its old queue still names the browser, which no longer has it.
    """
    _, kitchen_id, _, _ = await _kitchen_and_office(scenario)
    sendspin = await scenario.add_provider("sendspin")
    browser = sendspin.protocol("sendspin_web_1", "Browser", session_only=True)
    await scenario.register(browser)
    browser_id = _player_id(scenario, browser)
    await scenario.configure_player(browser_id, name="Browser")
    queues = scenario.mass.player_queues
    await scenario.play(kitchen_id)
    old_queue_id = queues.queue_id_for(kitchen_id)
    await scenario.command(queues.transfer_queue(kitchen_id, browser_id))
    await scenario.advance(5)
    assert queues.queue_id_for(browser_id) == old_queue_id
    assert _output(scenario, old_queue_id) is browser
    await scenario.mass.players.cmd_stop(browser_id)

    await scenario.unregister(browser)
    await scenario.remove(browser_id)
    await scenario.register(browser)
    await scenario.configure_player(browser_id, name="Browser")

    assert _player_id(scenario, browser) == browser_id
    new_queue_id = queues.queue_id_for(browser_id)
    assert new_queue_id not in (old_queue_id, queues.queue_id_for(kitchen_id))
    assert queues.player_id_for(old_queue_id) == browser_id
    assert _output(scenario, old_queue_id) is None
    assert _output(scenario, new_queue_id) is browser
