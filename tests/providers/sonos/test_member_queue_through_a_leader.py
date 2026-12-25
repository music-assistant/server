"""Tests for the stream of a member's queue that a Sonos speaker plays for its group."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest
from aiosonos.api.models import SonosCapability
from music_assistant_models.enums import IdentifierType, PlaybackState, QueueOption

from music_assistant.constants import CONF_PLAYBACK_METHOD
from music_assistant.controllers.streams.controller import (
    _resolve_queue_item,
    _resolve_queue_request,
)
from music_assistant.providers.sonos.player import SonosPlayer
from tests.providers.sonos.test_cloud_queue import _loads_into_a_session
from tests.providers.sonos.test_lifecycle import _Subscriptions

# the real server, with fake player providers
from tests.scenarios.conftest import scenario  # noqa: F401
from tests.scenarios.harness import TEST_TRACK_URI
from tests.scenarios.test_grouping import _group, _load_music, _state

if TYPE_CHECKING:
    from aiosonos.api.models import DiscoveryInfo

    from music_assistant.providers.sonos.player import SonosQueueWindow
    from tests.scenarios.harness import FakePlayerProvider, Scenario

KITCHEN_UID = "RINCON_F0F6C1AA001001400"
OFFICE_UID = "RINCON_F0F6C1AA001101400"
DEN_UID = "RINCON_F0F6C1AA001201400"


async def _attach_sonos_speaker(
    scenario: Scenario,  # noqa: F811
    provider: FakePlayerProvider,
    uid: str,
    name: str,
    ip_address: str,
) -> tuple[SonosPlayer, MagicMock]:
    """
    Attach a Sonos speaker, the way discovery sets it up, with a connection that answers.

    :param provider: The provider the speaker belongs to.
    :param uid: The id of the speaker.
    :param name: The name of the speaker.
    :param ip_address: The address the speaker is reached at.
    :return: The speaker, and the group its connection reports.
    """
    sonos_provider = cast("Any", provider)
    # the UPnP of all speakers, which the Sonos provider sets up
    sonos_provider.upnp = MagicMock()
    discovery_info = cast(
        "DiscoveryInfo",
        {
            "device": {
                "id": uid,
                "name": name,
                "modelDisplayName": "Era 100",
                "capabilities": [SonosCapability.PLAYBACK],
                "deviceFeatures": [],
            }
        },
    )
    speaker = SonosPlayer(sonos_provider, uid, discovery_info=discovery_info)
    speaker.device_info.add_identifier(IdentifierType.IP_ADDRESS, ip_address)
    # the settings of the device itself, read over UPnP at a change of its config
    speaker._update_options = AsyncMock()  # type: ignore[method-assign]
    client = MagicMock()
    client.disconnect = AsyncMock()
    client.subscribe.side_effect = _Subscriptions()
    client.player.has_fixed_volume = False
    client.player.is_passive = False
    client.player.group.stop = AsyncMock()
    with (
        patch("music_assistant.providers.sonos.player.SonosLocalApiClient", return_value=client),
        patch.object(speaker, "_connect", AsyncMock()),
    ):
        await speaker.setup()
    speaker.connected = True
    speaker._attr_available = True
    speaker._attr_needs_poll = False
    speaker.update_state()
    await scenario.settle()
    return speaker, cast("MagicMock", client.player.group)


def _player_id_of(speaker: SonosPlayer) -> str:
    """Return the id of the player a speaker belongs to."""
    assert speaker.player is not None
    return speaker.player.player_id


def _stream_url_fields(stream_url: str) -> tuple[str, str, str, str]:
    """Return the session, queue, position and renderer a stream url of a queue position names."""
    # /single/<session>/<queue>/pos/<index>/<renderer>.<format>[/index.m3u8]
    parts = urlparse(stream_url).path.split("/")
    route, session_id, queue_id, pos, queue_index, renderer = parts[1:7]
    assert (route, pos) == ("single", "pos")
    return session_id, queue_id, queue_index, renderer.split(".", 1)[0]


async def _speakers_that_take_a_queue(
    scenario: Scenario,  # noqa: F811
) -> tuple[SonosPlayer, SonosPlayer, SonosPlayer]:
    """
    Attach the Sonos speakers Kitchen, Office and Den, as discovery sets them up.

    Their connections form the groups they are asked to and report them. Kitchen plays a queue
    item by item, Office as one continuous stream.
    """
    sonos = await scenario.add_provider("sonos")
    kitchen, office, den = [
        (await _attach_sonos_speaker(scenario, sonos, uid, name, f"192.168.1.{number}"))[0]
        for number, uid, name in (
            (62, KITCHEN_UID, "Kitchen"),
            (63, OFFICE_UID, "Office"),
            (64, DEN_UID, "Den"),
        )
    ]
    speakers = {speaker.protocol_id: speaker for speaker in (kitchen, office, den)}

    def _report_group(leader_id: str, member_ids: list[str]) -> None:
        for protocol_id in member_ids:
            client = cast("MagicMock", speakers[protocol_id].client)
            client.player.is_coordinator = protocol_id == leader_id
            client.player.group.coordinator_id = leader_id
            client.player.group_members = member_ids
        speakers[leader_id]._attr_group_members = member_ids if len(member_ids) > 1 else []
        for protocol_id in member_ids:
            speakers[protocol_id].update_state()

    for speaker in speakers.values():
        client = cast("MagicMock", speaker.client)
        client.api.groups.get_groups = AsyncMock(return_value={})
        client.create_group = AsyncMock()
        speaker._attr_can_group_with = {sonos.instance_id}
        _report_group(speaker.protocol_id, [speaker.protocol_id])

        async def _modify_group_members(
            player_ids_to_add: list[str],
            player_ids_to_remove: list[str],
            leader: SonosPlayer = speaker,
        ) -> None:
            members = [
                x for x in leader.client.player.group_members if x not in player_ids_to_remove
            ]
            members += [x for x in player_ids_to_add if x not in members]
            for protocol_id in player_ids_to_remove:
                _report_group(protocol_id, [protocol_id])
            _report_group(leader.protocol_id, members)

        async def _leave_group(member: SonosPlayer = speaker) -> None:
            leader = speakers[cast("MagicMock", member.client).player.group.coordinator_id]
            _report_group(member.protocol_id, [member.protocol_id])
            _report_group(
                leader.protocol_id,
                [x for x in leader.client.player.group_members if x != member.protocol_id],
            )

        client.player.group.modify_group_members = AsyncMock(side_effect=_modify_group_members)
        client.player.leave_group = AsyncMock(side_effect=_leave_group)
    await scenario.mass.config.save_protocol_config(
        office.protocol_id, {CONF_PLAYBACK_METHOD: "continuous"}
    )
    await scenario.idle()
    return kitchen, office, den


def _reads_its_windows(speaker: SonosPlayer, group: MagicMock) -> list[SonosQueueWindow]:
    """
    Let a speaker read the window of each cloud queue it loads, and report that it plays.

    :return: The windows the speaker read at its loads, which grows with each load.
    """
    windows: list[SonosQueueWindow] = []

    async def _read_window(*_args: object, item_id: str, **_kwargs: object) -> None:
        windows.append(await speaker.build_cloud_queue_window(item_id))
        group.playback_item_id = windows[-1].wire_ids[0]
        speaker._attr_playback_state = PlaybackState.PLAYING
        speaker._attr_current_media = windows[-1].items[0]
        speaker._attr_elapsed_time = 0
        speaker.update_state()

    _loads_into_a_session(group, _read_window)
    return windows


@pytest.mark.parametrize("group", ["a native pair", "a dynamic sync group"])
async def test_a_members_queue_stays_with_the_speaker_that_plays_it_once_the_member_left(
    scenario: Scenario,  # noqa: F811
    group: str,
) -> None:
    """
    A member's queue that its group plays through Kitchen goes on as Kitchen's stream.

    Office sends what is played on it to its group. An item of its queue is played: Kitchen,
    which leads, loads it and reads a window of it. Office then leaves the group while Kitchen
    plays on. The url Kitchen read for the next position is still served to Kitchen with its
    own settings (item by item), Kitchen is told which item is served, not Office, and a new
    window holds the same urls.
    """
    kitchen, office, den = await _speakers_that_take_a_queue(scenario)
    assert (kitchen.flow_mode, office.flow_mode) == (False, True)
    windows = _reads_its_windows(kitchen, cast("MagicMock", kitchen.client).player.group)
    kitchen_id, office_id = _player_id_of(kitchen), _player_id_of(office)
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
        group_id = await _group(scenario, "sync_group", kitchen_id, office_id, _player_id_of(den))
        await scenario.play(group_id)
    # the members report the group they play in a moment later
    await scenario.idle()
    assert _state(scenario, office_id).synced_to == kitchen_id

    await scenario.command(queues.play_index(office_id, 0))
    await scenario.advance(5)
    loaded = windows[-1]
    session_id = queues.queue_data(office_queue_id).session_id
    assert session_id is not None
    assert [_stream_url_fields(media.uri) for media in loaded.items] == [
        (session_id, office_queue_id, "0", kitchen.protocol_id),
        (session_id, office_queue_id, "1", kitchen.protocol_id),
    ]
    next_url = loaded.items[1].uri

    await scenario.command(players.cmd_ungroup(office_id))
    await scenario.advance(5)

    assert _state(scenario, kitchen_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, office_id).synced_to is None
    assert queues.queue_data(office_queue_id).session_id == session_id
    session_in_url, queue_in_url, position_in_url, renderer_in_url = _stream_url_fields(next_url)
    _, _, renderer = _resolve_queue_request(
        scenario.mass, queue_in_url, session_in_url, renderer_in_url
    )
    assert renderer is kitchen
    served = {
        speaker: MagicMock(wraps=speaker.on_queue_position_served) for speaker in (kitchen, office)
    }
    for speaker, on_position_served in served.items():
        speaker.on_queue_position_served = on_position_served  # type: ignore[method-assign]
    request = MagicMock(method="GET", match_info={"queue_index": position_in_url})
    item = _resolve_queue_item(scenario.mass, request, queue_in_url, renderer)
    assert item.queue_item_id == kitchen.bare_item_id(loaded.wire_ids[1])
    served[kitchen].assert_called_once_with(int(position_in_url), item.queue_item_id)
    served[office].assert_not_called()
    window = await kitchen.build_cloud_queue_window(None)
    assert [media.uri for media in window.items] == [media.uri for media in loaded.items]
    await players.cmd_stop(kitchen_id)
