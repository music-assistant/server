"""What grouping does: which protocol carries each member, who leads, what is released."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosonos.exceptions import CommandTimeout
from music_assistant_models.dsp import DSPConfig
from music_assistant_models.enums import (
    EventType,
    IdentifierType,
    MediaType,
    PlaybackState,
    PlayerFeature,
    PlayerType,
    QueueOption,
    SleepTimerMode,
    StreamType,
)
from music_assistant_models.errors import (
    InsufficientPermissions,
    PlayerCommandFailed,
    UnsupportedFeaturedException,
)
from music_assistant_models.media_items import ProviderMapping, Radio
from music_assistant_models.player import PlayerSource
from music_assistant_models.player_queue import PlayLogEntry

from music_assistant.constants import (
    CONF_OUTPUT_CHANNELS,
    CONF_PLAYBACK_METHOD,
    DEFAULT_POWER_ON_STARTUP_TIME,
    PlaybackMethod,
)
from music_assistant.controllers.players.grouping import grouping_snapshot
from music_assistant.controllers.players.grouping_plan import elect_ad_hoc_leader
from music_assistant.controllers.players.power import EXTERNAL_POWER_OFF_STOP_DELAY
from music_assistant.controllers.webserver.helpers.api_output import api_output_context
from tests.common import as_user

from .harness import (
    DEFAULT_FEATURES,
    MUSIC_PROVIDER,
    TEST_TRACK_URI,
    FakePlayerProvider,
    FakePowerControl,
    FakeProtocol,
    Role,
    Scenario,
)
from .test_paused_queue import (
    OTHER_TRACK_URI,
    PLAYED_SECONDS,
    TRACK_SECONDS,
    Position,
    _fetch_the_flow_stream,
    _play_in_flow_mode,
    _position,
)
from .test_stopped_queue import _play_track_by_track

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

    from music_assistant_models.event import MassEvent
    from music_assistant_models.player import Player as PlayerState
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.models.music_provider import MusicProvider

GROUPING = frozenset({*DEFAULT_FEATURES, PlayerFeature.SET_MEMBERS})

# the start-up time (in seconds) of a speaker on a smart plug that cuts its power
STARTUP_TIME = DEFAULT_POWER_ON_STARTUP_TIME


def _device(number: int) -> dict[IdentifierType, str]:
    """Return the identifiers of one device of the scenario."""
    return {
        IdentifierType.MAC_ADDRESS: f"00:11:22:33:44:{number:02x}",
        IdentifierType.IP_ADDRESS: f"192.168.1.{number}",
    }


async def _speakers(
    scenario: Scenario, *names: str, grouping: bool = True
) -> tuple[FakePlayerProvider, list[FakeProtocol]]:
    """
    Attach native speakers of one make that can all group with each other.

    :param names: The names of the speakers, which also make their protocol ids.
    :param grouping: Whether they support grouping at all.
    """
    sonos = await scenario.add_provider("sonos")
    ids = [f"sonos_{name.lower()}" for name in names]
    speakers = [
        sonos.protocol(
            protocol_id,
            name,
            identifiers=_device(number),
            supported_features=set(GROUPING if grouping else DEFAULT_FEATURES),
            can_group_with={other for other in ids if other != protocol_id},
        )
        for number, (protocol_id, name) in enumerate(zip(ids, names, strict=True), start=10)
    ]
    for speaker in speakers:
        await scenario.register(speaker)
    await scenario.idle()
    return sonos, speakers


def _player_id(scenario: Scenario, protocol: FakeProtocol) -> str:
    """Return the id of the player a protocol is attached to."""
    player_id = scenario.player_of(protocol)
    assert player_id is not None
    return player_id


def _state(scenario: Scenario, player_id: str) -> PlayerState:
    """Return the state a player publishes."""
    state = scenario.player(player_id)
    assert state is not None
    return state


def _active_output(scenario: Scenario, player_id: str) -> str | None:
    """Return the output a player plays through."""
    player = scenario.mass.players.get_player(player_id)
    assert player is not None
    return player.active_output_protocol


def _grouping_commands(protocol: FakeProtocol) -> list[tuple[object, ...]]:
    """Return the grouping commands a protocol received, in order."""
    return [command for command in protocol.commands if command[0] == "set_members"]


def _grouping_timeline(scenario: Scenario) -> list[tuple[str, tuple[object, ...]]]:
    """Return the grouping commands all devices received, in order, with the protocol id."""
    return [entry for entry in scenario.timeline if entry[1][0] == "set_members"]


async def test_speakers_of_one_make_group_on_their_own_protocol(scenario: Scenario) -> None:
    """
    Speakers of one make group through their own protocol.

    The leader is asked to add the member by the id its provider knows it by, and the member
    shows as synced to the leader.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)

    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id])
    await scenario.idle()

    assert _grouping_commands(kitchen) == [("set_members", ["sonos_office"], None)]
    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _state(scenario, kitchen_id).group_members == [kitchen_id, office_id]


async def test_a_member_leaves_its_group_when_it_is_ungrouped(scenario: Scenario) -> None:
    """Ungrouping a member asks its leader to let it go; the leader keeps its other members."""
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, den_id])
    await scenario.idle()

    await scenario.mass.players.cmd_ungroup(office_id)
    await scenario.idle()

    assert _grouping_commands(kitchen)[-1] == ("set_members", None, ["sonos_office"])
    assert _state(scenario, office_id).synced_to is None
    assert _state(scenario, kitchen_id).group_members == [kitchen_id, den_id]


async def test_ungrouping_an_idle_leader_dissolves_its_group(scenario: Scenario) -> None:
    """A leader that plays nothing and is ungrouped lets all its members go."""
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id])
    await scenario.idle()

    await scenario.mass.players.cmd_ungroup(kitchen_id)
    await scenario.idle()

    assert _grouping_commands(kitchen)[-1] == ("set_members", None, ["sonos_office"])
    assert _state(scenario, office_id).synced_to is None
    assert _state(scenario, kitchen_id).group_members == []


async def test_a_speaker_that_can_not_group_with_the_leader_is_left_out(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """A speaker the leader can not group with stays out; the others join, and it is logged."""
    sonos, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    garden = sonos.protocol("sonos_garden", "Garden", identifiers=_device(30))
    await scenario.register(garden)
    await scenario.idle()
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    garden_id = _player_id(scenario, garden)
    scenario.expect_log("can not be grouped with")

    with caplog.at_level(logging.WARNING, logger="music_assistant"):
        await scenario.mass.players.cmd_set_members(
            kitchen_id, player_ids_to_add=[garden_id, office_id]
        )
        await scenario.idle()

    assert _grouping_commands(kitchen) == [("set_members", ["sonos_office"], None)]
    assert _state(scenario, garden_id).synced_to is None
    assert "can not be grouped with" in caplog.text


async def test_an_unavailable_speaker_is_left_out(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """A speaker that can not play right now stays out of the group, and it is logged."""
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    await scenario.report(den, available=False)
    await scenario.idle()
    scenario.expect_log("is not available")

    with caplog.at_level(logging.WARNING, logger="music_assistant"):
        await scenario.mass.players.cmd_set_members(
            kitchen_id, player_ids_to_add=[den_id, office_id]
        )
        await scenario.idle()

    assert _grouping_commands(kitchen) == [("set_members", ["sonos_office"], None)]
    assert "is not available" in caplog.text


async def test_a_speaker_moves_over_from_the_group_it_is_in(scenario: Scenario) -> None:
    """A speaker in another group leaves that group first, then joins the new leader."""
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    await scenario.mass.players.cmd_set_members(den_id, player_ids_to_add=[office_id])
    await scenario.idle()

    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id])
    await scenario.idle()

    assert _grouping_timeline(scenario)[-2:] == [
        ("sonos_den", ("set_members", None, ["sonos_office"])),
        ("sonos_kitchen", ("set_members", ["sonos_office"], None)),
    ]
    assert _grouping_commands(kitchen) == [("set_members", ["sonos_office"], None)]
    assert _state(scenario, office_id).synced_to == kitchen_id


async def test_a_speaker_without_grouping_can_not_lead(scenario: Scenario) -> None:
    """A group change on a speaker that can not group is refused before anything happens."""
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office", grouping=False)
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)

    with pytest.raises(UnsupportedFeaturedException):
        await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id])

    assert _grouping_commands(kitchen) == []
    assert _state(scenario, kitchen_id).playback_state == PlaybackState.IDLE


async def test_a_leader_that_leaves_its_playing_group_hands_it_to_a_member(
    scenario: Scenario,
) -> None:
    """
    Ungrouping a leader that plays its own queue keeps the group playing under a member.

    The queue moves to the first member, the other members regroup under it, and the old
    leader leaves.
    """
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, den_id])
    await scenario.play(kitchen_id)

    await scenario.mass.players.cmd_ungroup(kitchen_id)
    await scenario.idle()

    assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, office_id).group_members == [office_id, den_id]
    assert _state(scenario, den_id).synced_to == office_id
    assert _state(scenario, kitchen_id).synced_to is None
    assert _state(scenario, kitchen_id).group_members == []
    office_queue, kitchen_queue = scenario.queue(office_id), scenario.queue(kitchen_id)
    assert office_queue is not None
    assert office_queue.current_item is not None
    assert office_queue.current_item.uri == TEST_TRACK_URI
    assert _state(scenario, office_id).active_source == scenario.mass.player_queues.queue_id_for(
        office_id
    )
    assert kitchen_queue is not None
    assert kitchen_queue.items == 0


async def test_a_member_on_a_sendspin_bridge_follows_the_new_leader(
    scenario: Scenario,
) -> None:
    """
    A member that plays through a Sendspin bridge regroups under the member that takes over.

    Office, a Home Assistant player, joins Kitchen through its Sendspin protocol. Den, an
    AirPlay speaker, joins through the Sendspin bridge that rides on it.
    """
    sendspin = await scenario.add_provider("sendspin")
    hass = await scenario.add_provider("hass_players")
    airplay = await scenario.add_provider("airplay")
    can_group_with = {sendspin.instance_id}
    kitchen = sendspin.protocol(
        "sendspin_kitchen",
        "Kitchen",
        supported_features=set(GROUPING),
        can_group_with=can_group_with,
    )
    office = hass.protocol("hass_office", "Office", identifiers=_device(50))
    office_sendspin = sendspin.protocol(
        "sendspin_office",
        "Office",
        role="audio",
        identifiers=_device(50),
        supported_features=set(GROUPING),
        can_group_with=can_group_with,
    )
    den = airplay.protocol("airplay_den", "Den", identifiers=_device(51))
    den_bridge = sendspin.protocol(
        "sendspin_bridge_den",
        "Den",
        role="audio",
        underlying_protocol_id="airplay_den",
        supported_features=set(GROUPING),
        can_group_with=can_group_with,
    )
    for protocol in (kitchen, office, office_sendspin, den, den_bridge):
        await scenario.register(protocol)
    await scenario.idle()
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, den_id])
    await scenario.play(kitchen_id)

    await scenario.mass.players.cmd_ungroup(kitchen_id)
    await scenario.idle()

    assert _state(scenario, office_id).group_members == [office_id, den_id]
    assert _state(scenario, den_id).synced_to == office_id
    assert _active_output(scenario, den_id) == "sendspin_bridge_den"


async def _kitchen_leads(
    scenario: Scenario,
    *member_names: str,
    kitchen_queue: Literal["playing", "stopped", "empty"],
) -> tuple[str, list[str]]:
    """
    Group speakers under Kitchen; Office keeps a queue of its own from before it joined.

    Office's own queue holds another track than Kitchen plays, which Office does not show while
    it follows Kitchen.

    :param member_names: The speakers that follow Kitchen, Office first.
    :param kitchen_queue: Kitchen's queue: a track that plays, a track stopped PLAYED_SECONDS
        into it, or no items at all.
    :return: The id of Kitchen and those of its members, in order.
    """
    _, (kitchen, *members) = await _speakers(scenario, "Kitchen", *member_names)
    kitchen_id = _player_id(scenario, kitchen)
    member_ids = [_player_id(scenario, member) for member in members]
    await scenario.mass.config._create_provider_instance(MUSIC_PROVIDER, {})
    await scenario.mass.player_queues.play_media(
        member_ids[0], OTHER_TRACK_URI, option=QueueOption.ADD
    )
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=member_ids)
    await scenario.idle()
    if kitchen_queue != "empty":
        await scenario.play(kitchen_id)
    if kitchen_queue == "stopped":
        await scenario.advance(PLAYED_SECONDS)
        await scenario.mass.players.cmd_stop(kitchen_id)
        await scenario.idle()
    return kitchen_id, member_ids


async def _take_out_in_the_member_list(
    scenario: Scenario, player_id: str, *member_ids: str
) -> None:
    """
    Uncheck a leader in the member list of its group, as a client does.

    :param player_id: The leader.
    :param member_ids: Members taken out in the same command.
    """
    set_members = cast(
        "Callable[..., Awaitable[None]]",
        scenario.mass.command_handlers["players/cmd/set_members"].target,
    )
    await set_members(target_player=player_id, player_ids_to_remove=[player_id, *member_ids])
    await scenario.idle()


def _uris(scenario: Scenario, player_id: str) -> list[str | None]:
    """Return the uris of what the queue of a player holds."""
    return [
        item.media_item.uri if item.media_item else None
        for item in scenario.mass.player_queues.items(player_id)
    ]


@pytest.mark.parametrize("member_names", [("Office",), ("Office", "Den")], ids=["two", "three"])
async def test_a_leader_taken_out_in_the_member_list_hands_its_stopped_queue_to_a_member(
    scenario: Scenario, member_names: tuple[str, ...]
) -> None:
    """
    Unchecking a stopped leader in the member list moves its queue to a member, still stopped.

    Office takes Kitchen's queue at the place it stopped and leads Den; nothing plays. Kitchen
    stands alone with the queue Office had, emptied.

    :param member_names: The speakers that follow Kitchen.
    """
    kitchen_id, member_ids = await _kitchen_leads(scenario, *member_names, kitchen_queue="stopped")
    office_id, other_ids = member_ids[0], member_ids[1:]
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    office_queue_id = queues.queue_id_for(office_id)
    stopped = _position(scenario, kitchen_id)
    assert stopped == Position(
        state=PlaybackState.IDLE,
        ended=False,
        current_index=0,
        uri=TEST_TRACK_URI,
        elapsed_time=stopped.elapsed_time,
        resume_pos=PLAYED_SECONDS,
    )

    await _take_out_in_the_member_list(scenario, kitchen_id)

    assert (queues.queue_id_for(office_id), queues.queue_id_for(kitchen_id)) == (
        kitchen_queue_id,
        office_queue_id,
    )
    assert _position(scenario, office_id) == stopped._replace(elapsed_time=PLAYED_SECONDS)
    assert _uris(scenario, office_id) == [TEST_TRACK_URI]
    assert _state(scenario, office_id).playback_state == PlaybackState.IDLE
    assert _uris(scenario, kitchen_id) == []
    assert _state(scenario, office_id).group_members == (
        [office_id, *other_ids] if other_ids else []
    )
    for other_id in other_ids:
        assert _state(scenario, other_id).synced_to == office_id
    assert _state(scenario, kitchen_id).synced_to is None
    assert _state(scenario, kitchen_id).group_members == []


@pytest.mark.parametrize("member_names", [("Office",), ("Office", "Den")], ids=["two", "three"])
async def test_a_leader_with_an_empty_queue_taken_out_in_the_member_list_leaves_the_rest_grouped(
    scenario: Scenario, member_names: tuple[str, ...]
) -> None:
    """
    Unchecking a leader without items in its queue leaves its members grouped under one of them.

    Office leads Den and shows the queue of its own it had before it joined; nothing moves and
    nothing plays. Kitchen stands alone with its empty queue. Of a group of two, Office stands
    alone with its own queue.

    :param member_names: The speakers that follow Kitchen.
    """
    kitchen_id, member_ids = await _kitchen_leads(scenario, *member_names, kitchen_queue="empty")
    office_id, other_ids = member_ids[0], member_ids[1:]
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    office_queue_id = queues.queue_id_for(office_id)
    office = scenario.protocol("sonos_office")
    office.commands.clear()

    await _take_out_in_the_member_list(scenario, kitchen_id)

    assert (queues.queue_id_for(office_id), queues.queue_id_for(kitchen_id)) == (
        office_queue_id,
        kitchen_queue_id,
    )
    assert _uris(scenario, office_id) == [OTHER_TRACK_URI]
    assert _uris(scenario, kitchen_id) == []
    assert _state(scenario, office_id).playback_state == PlaybackState.IDLE
    assert "play_media" not in [command[0] for command in office.commands]
    assert _state(scenario, office_id).synced_to is None
    assert _state(scenario, office_id).group_members == (
        [office_id, *other_ids] if other_ids else []
    )
    for other_id in other_ids:
        assert _state(scenario, other_id).synced_to == office_id
    assert _state(scenario, kitchen_id).synced_to is None
    assert _state(scenario, kitchen_id).group_members == []


async def test_a_leader_taken_out_in_the_member_list_hands_its_playing_queue_to_a_member(
    scenario: Scenario,
) -> None:
    """Unchecking a playing leader in the member list moves its music to a member, which plays on."""
    kitchen_id, (office_id, den_id) = await _kitchen_leads(
        scenario, "Office", "Den", kitchen_queue="playing"
    )
    kitchen_queue_id = scenario.mass.player_queues.queue_id_for(kitchen_id)

    await _take_out_in_the_member_list(scenario, kitchen_id)

    assert scenario.mass.player_queues.queue_id_for(office_id) == kitchen_queue_id
    assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING
    assert _uris(scenario, office_id) == [TEST_TRACK_URI]
    assert _state(scenario, office_id).group_members == [office_id, den_id]
    assert _state(scenario, den_id).synced_to == office_id
    assert _state(scenario, kitchen_id).group_members == []


@pytest.mark.parametrize("kitchen_queue", ["playing", "stopped", "empty"])
async def test_a_member_taken_out_together_with_its_leader_leaves_it_too(
    scenario: Scenario, kitchen_queue: Literal["playing", "stopped", "empty"]
) -> None:
    """
    A member taken out in the same command as its leader does not stay behind with that leader.

    Office takes the group over as when Kitchen leaves alone, and all three stand alone.

    :param kitchen_queue: Kitchen's queue: a track that plays, a stopped track or no items.
    """
    kitchen_id, (office_id, den_id) = await _kitchen_leads(
        scenario, "Office", "Den", kitchen_queue=kitchen_queue
    )
    kitchen_queue_id = scenario.mass.player_queues.queue_id_for(kitchen_id)

    await _take_out_in_the_member_list(scenario, kitchen_id, den_id)

    for player_id in (kitchen_id, office_id, den_id):
        assert _state(scenario, player_id).synced_to is None
        assert _state(scenario, player_id).group_members == []
    moved = kitchen_queue != "empty"
    assert (scenario.mass.player_queues.queue_id_for(office_id) == kitchen_queue_id) is moved
    assert _uris(scenario, office_id) == [TEST_TRACK_URI if moved else OTHER_TRACK_URI]
    assert _uris(scenario, kitchen_id) == []
    assert _state(scenario, office_id).playback_state == (
        PlaybackState.PLAYING if kitchen_queue == "playing" else PlaybackState.IDLE
    )


@pytest.mark.parametrize("action", ["ungroup", "power_off", "power_off_at_device"])
async def test_a_stopped_leader_that_is_ungrouped_or_powered_off_dissolves_its_group(
    scenario: Scenario, action: str
) -> None:
    """
    A stopped leader that is ungrouped or powered off lets all its members go.

    Each speaker stands alone with its own queue: Kitchen with the stopped track, Office with
    the one it had before it joined.

    :param action: How Kitchen leaves its group.
    """
    kitchen_id, (office_id, den_id) = await _kitchen_leads(
        scenario, "Office", "Den", kitchen_queue="stopped"
    )
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    office_queue_id = queues.queue_id_for(office_id)

    if action == "power_off_at_device":
        kitchen = scenario.protocol("sonos_kitchen")
        await scenario.report(
            kitchen, supported_features={*GROUPING, PlayerFeature.POWER}, powered=True
        )
        await scenario.report(kitchen, powered=False)
    elif action == "power_off":
        await scenario.mass.players.cmd_power(kitchen_id, False)
    else:
        await scenario.mass.players.cmd_ungroup(kitchen_id)
    await scenario.idle()

    assert (queues.queue_id_for(kitchen_id), queues.queue_id_for(office_id)) == (
        kitchen_queue_id,
        office_queue_id,
    )
    assert _uris(scenario, kitchen_id) == [TEST_TRACK_URI]
    assert _uris(scenario, office_id) == [OTHER_TRACK_URI]
    for player_id in (kitchen_id, office_id, den_id):
        assert _state(scenario, player_id).synced_to is None
        assert _state(scenario, player_id).group_members == []


# a station the test music provider serves once a test lets it (see _serve_a_station)
STATION_URI = f"{MUSIC_PROVIDER}://radio/station"

type LeaderLeave = Literal["uncheck", "ungroup", "power_off", "power_off_at_device"]
LEADER_LEAVES: tuple[LeaderLeave, ...] = ("uncheck", "ungroup", "power_off", "power_off_at_device")


def _serve_a_station(scenario: Scenario, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the test music provider serve the station of STATION_URI, from a local file."""
    provider = cast("MusicProvider | None", scenario.mass.get_provider(MUSIC_PROVIDER))
    assert provider is not None
    get_stream_details = provider.get_stream_details

    async def _get_stream_details(item_id: str, media_type: MediaType) -> StreamDetails:
        details = await get_stream_details(item_id, media_type)
        if media_type == MediaType.RADIO:
            details.stream_type = StreamType.LOCAL_FILE
        return details

    async def _get_radio(prov_radio_id: str) -> Radio:
        return Radio(
            item_id=prov_radio_id,
            provider=provider.instance_id,
            name="Station",
            provider_mappings={
                ProviderMapping(
                    item_id=prov_radio_id,
                    provider_domain=MUSIC_PROVIDER,
                    provider_instance=provider.instance_id,
                )
            },
        )

    monkeypatch.setattr(provider, "get_radio", _get_radio)
    monkeypatch.setattr(provider, "get_stream_details", _get_stream_details)


async def _kitchen_leads_a_session(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    *member_names: str,
    media: Literal["music", "radio"] = "music",
    method: PlaybackMethod = PlaybackMethod.CONTINUOUS,
    features: frozenset[PlayerFeature] = frozenset(),
) -> tuple[str, list[str]]:
    """
    Group speakers under Kitchen on a protocol that hands its session over, and play its queue.

    Music plays as the speakers play a queue (see method): as one flow stream that Kitchen
    fetched by default. A station plays as itself. It plays PLAYED_SECONDS, and the timeline
    starts after that. Office keeps a queue of its own from before it joined (see
    _kitchen_leads).

    :param member_names: The speakers that follow Kitchen, Office first.
    :param media: What Kitchen's queue plays.
    :param method: How the speakers play a queue; with the player queue they take their next
        item ahead of time, as Sendspin does with legacy clients disabled.
    :param features: Features the speakers have besides grouping.
    :return: The id of Kitchen and those of its members, in order.
    """
    monkeypatch.setattr(FakeProtocol, "can_hand_over_session", property(lambda _: True))
    kitchen_id, member_ids = await _kitchen_leads(scenario, *member_names, kitchen_queue="empty")
    kitchen = scenario.protocol("sonos_kitchen")
    if method == PlaybackMethod.PLAYER_QUEUE:
        features |= {PlayerFeature.ENQUEUE}
    for name in ("Kitchen", *member_names):
        speaker = scenario.protocol(f"sonos_{name.lower()}")
        if features:
            await scenario.report(speaker, supported_features={*GROUPING, *features})
        scenario.mass.config.set_protocol_value(
            speaker.protocol_id, CONF_PLAYBACK_METHOD, method.value
        )
    if media == "radio":
        _serve_a_station(scenario, monkeypatch)
        await scenario.play(kitchen_id, STATION_URI)
    elif method == PlaybackMethod.CONTINUOUS:
        await _play_in_flow_mode(scenario, kitchen, kitchen_id)
    else:
        await _play_track_by_track(scenario, kitchen, kitchen_id)
    await scenario.advance(PLAYED_SECONDS)
    scenario.timeline.clear()
    return kitchen_id, member_ids


async def _leader_leaves(scenario: Scenario, kitchen_id: str, action: LeaderLeave) -> None:
    """
    Let Kitchen leave the group it leads.

    :param action: How it leaves: unchecked in the member list, ungrouped, switched off, or
        switched off on the device itself.
    """
    players = scenario.mass.players
    if action == "power_off_at_device":
        kitchen = scenario.protocol("sonos_kitchen")
        await scenario.report(
            kitchen, supported_features={*GROUPING, PlayerFeature.POWER}, powered=True
        )
        await scenario.report(kitchen, powered=False)
        await scenario.idle()
        return
    if action == "uncheck":
        leave = _uncheck(scenario, kitchen_id)
    elif action == "ungroup":
        leave = players.cmd_ungroup(kitchen_id)
    else:
        leave = players.cmd_power(kitchen_id, False)
    # a command can wait a while for a device to confirm what it was told
    command = await scenario.command(leave)
    await scenario.idle()
    await command


def _uncheck(scenario: Scenario, player_id: str) -> Coroutine[Any, Any, None]:
    """Return the command a client sends to uncheck a leader in the member list of its group."""
    set_members = cast(
        "Callable[..., Coroutine[Any, Any, None]]",
        scenario.mass.command_handlers["players/cmd/set_members"].target,
    )
    return set_members(target_player=player_id, player_ids_to_remove=[player_id])


def _music(scenario: Scenario, player_id: str) -> tuple[PlaybackState, str | None, int, float]:
    """Return the state, current item, item count and position of the queue of a player."""
    queue = scenario.queue(player_id)
    assert queue is not None
    item_id = queue.current_item.queue_item_id if queue.current_item else None
    return queue.state, item_id, queue.items, queue.corrected_elapsed_time


@pytest.mark.parametrize("media", ["music", "radio"])
@pytest.mark.parametrize("action", LEADER_LEAVES)
@pytest.mark.parametrize("member_names", [("Office",), ("Office", "Den")], ids=["two", "three"])
async def test_a_playing_leader_that_leaves_steps_out_of_its_session_which_plays_on(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    member_names: tuple[str, ...],
    action: LeaderLeave,
    media: Literal["music", "radio"],
) -> None:
    """
    A leader that leaves its playing group steps out of the session, which never stops.

    Office takes the queue over while it plays, at the position it reached, in the same
    session, and leads Den; no speaker is told to stop or to play anything. Kitchen stands
    alone, idle, with the queue Office had, emptied.

    :param member_names: The speakers that follow Kitchen.
    :param action: How Kitchen leaves its group.
    :param media: What Kitchen's queue plays.
    """
    kitchen_id, member_ids = await _kitchen_leads_a_session(
        scenario, monkeypatch, *member_names, media=media
    )
    office_id, other_ids = member_ids[0], member_ids[1:]
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    office_queue_id = queues.queue_id_for(office_id)
    session_id = queues.queue_data(kitchen_queue_id).session_id
    state, item_id, items, elapsed = _music(scenario, kitchen_id)
    started_at = scenario.wall_time()

    await _leader_leaves(scenario, kitchen_id, action)

    assert [entry for entry in scenario.timeline if entry[1][0] != "power"] == [
        ("sonos_kitchen", ("set_members", None, ["sonos_kitchen"])),
        *([("sonos_office", ("set_members", ["sonos_den"], None))] if other_ids else []),
    ]
    assert (queues.queue_id_for(office_id), queues.queue_id_for(kitchen_id)) == (
        kitchen_queue_id,
        office_queue_id,
    )
    assert queues.queue_data(kitchen_queue_id).session_id == session_id
    office_music = _music(scenario, office_id)
    assert office_music[:3] == (state, item_id, items)
    assert office_music[3] == pytest.approx(elapsed + scenario.wall_time() - started_at, abs=1)
    assert state == PlaybackState.PLAYING
    assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, office_id).active_source == kitchen_queue_id
    assert _state(scenario, office_id).group_members == (
        [office_id, *other_ids] if other_ids else []
    )
    for other_id in other_ids:
        assert _state(scenario, other_id).synced_to == office_id
    assert _music(scenario, kitchen_id)[:3] == (PlaybackState.IDLE, None, 0)
    assert _state(scenario, kitchen_id).playback_state == PlaybackState.IDLE
    assert _state(scenario, kitchen_id).synced_to is None
    assert _state(scenario, kitchen_id).group_members == []


@pytest.mark.parametrize("layout", ["5.1", "7.1"])
async def test_a_member_set_to_5_1_or_7_1_takes_the_playing_session_over(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    """
    A member whose output channels ask for 5.1 or 7.1 leads the session on as one set to stereo.

    The stream of a session is stereo, which is what both speakers play of it, so it needs no
    new start for Office. A member set to one channel does get one (see _office_plays_left).

    :param layout: The output channels of Office.
    """
    kitchen_id, (office_id,) = await _kitchen_leads_a_session(scenario, monkeypatch, "Office")
    scenario.mass.config.set_protocol_value("sonos_office", CONF_OUTPUT_CHANNELS, layout)
    session_id = scenario.mass.player_queues.queue_data(
        scenario.mass.player_queues.queue_id_for(kitchen_id)
    ).session_id

    await _leader_leaves(scenario, kitchen_id, "ungroup")

    assert scenario.timeline == [("sonos_kitchen", ("set_members", None, ["sonos_kitchen"]))]
    queues = scenario.mass.player_queues
    assert queues.queue_data(queues.queue_id_for(office_id)).session_id == session_id
    assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING


def _record_sent_updates(scenario: Scenario, names: dict[str, str]) -> list[tuple[object, ...]]:
    """
    Record each player and queue update from now on, by value, as a client gets it.

    An update holds what the websocket sends at the moment it goes out, with each queue named
    by its player, as ("player", name, state, active source, members) or ("queue", name, state,
    current item, item count, position).

    :param names: The name of each player, by player id.
    :return: The list the updates are added to.
    """
    mass = scenario.mass
    sent: list[tuple[object, ...]] = []

    def _on_event(event: MassEvent) -> None:
        assert event.object_id is not None
        with api_output_context(mass, None):
            data = event.data.to_dict()
        if event.event == EventType.QUEUE_UPDATED:
            name = names[mass.player_queues.player_id_for(event.object_id)]
            item = data["current_item"]
            position = (
                data["elapsed_time"] + scenario.wall_time() - data["elapsed_time_last_updated"]
            )
            sent.append(
                (
                    "queue",
                    name,
                    data["state"],
                    item["queue_item_id"] if item else None,
                    data["items"],
                    round(position, 1),
                )
            )
        else:
            members = [names[member_id] for member_id in data["group_members"]]
            source = names.get(data["active_source"], data["active_source"])
            sent.append(("player", names[event.object_id], data["playback_state"], source, members))

    mass.subscribe(_on_event, (EventType.PLAYER_UPDATED, EventType.QUEUE_UPDATED))
    return sent


def _first(sent: list[tuple[object, ...]], kind: str, name: str) -> tuple[object, ...]:
    """Return the first update of a kind ("player" or "queue") for the player of a name."""
    return next(update for update in sent if update[:2] == (kind, name))


@pytest.mark.parametrize("member_names", [("Office",), ("Office", "Den")], ids=["two", "three"])
async def test_a_client_sees_the_music_play_on_while_its_leader_steps_out(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, member_names: tuple[str, ...]
) -> None:
    """
    A client never sees the music stop while the leader of its group steps out of the session.

    The first updates show Office playing its queue, which holds the music at the place it
    reached, and Kitchen idle with an empty queue. No update shows the music stopped.

    :param member_names: The speakers that follow Kitchen.
    """
    kitchen_id, member_ids = await _kitchen_leads_a_session(scenario, monkeypatch, *member_names)
    names = {kitchen_id: "Kitchen", **dict(zip(member_ids, member_names, strict=True))}
    _, item_id, items, elapsed = _music(scenario, kitchen_id)
    sent = _record_sent_updates(scenario, names)

    await _leader_leaves(scenario, kitchen_id, "uncheck")

    music = [update for update in sent if update[0] == "queue" and update[3] == item_id]
    assert music
    assert {update[2] for update in music} == {PlaybackState.PLAYING}
    assert _first(sent, "queue", "Office") == (
        "queue",
        "Office",
        PlaybackState.PLAYING,
        item_id,
        items,
        round(elapsed, 1),
    )
    assert _first(sent, "queue", "Kitchen") == ("queue", "Kitchen", PlaybackState.IDLE, None, 0, 0)
    assert _first(sent, "player", "Office") == (
        "player",
        "Office",
        PlaybackState.PLAYING,
        "Office",
        list(member_names) if len(member_names) > 1 else [],
    )
    assert _first(sent, "player", "Kitchen") == (
        "player",
        "Kitchen",
        PlaybackState.IDLE,
        "Kitchen",
        [],
    )


def _sent(scenario: Scenario) -> list[tuple[str, str]]:
    """Return the protocol id and the name of each command the devices received, in order."""
    return [(protocol_id, command[0]) for protocol_id, command in scenario.timeline]


# what the speakers of a group of three get when Kitchen leaves and its queue starts again on
# Office: Kitchen lets Office go and stops, Office takes Den over and plays the queue
RESTARTED_ON_OFFICE = [
    ("sonos_kitchen", "set_members"),
    ("sonos_kitchen", "stop"),
    ("sonos_kitchen", "set_members"),
    ("sonos_office", "set_members"),
    ("sonos_office", "play_media"),
]


class _Session(NamedTuple):
    """A group that Kitchen leads in a session, for a test to change before Kitchen leaves."""

    scenario: Scenario
    monkeypatch: pytest.MonkeyPatch
    kitchen_id: str
    office_id: str


async def _pause(session: _Session) -> None:
    """Pause Kitchen's queue, as a client does."""
    queues = session.scenario.mass.player_queues
    await queues.pause(queues.queue_id_for(session.kitchen_id))
    await session.scenario.idle()


async def _stop_reported_late(session: _Session) -> None:
    """Stop Kitchen's queue while its device reports the stop only later: the queue still plays."""
    kitchen = session.scenario.protocol("sonos_kitchen")
    session.monkeypatch.setattr(kitchen, "stop", AsyncMock())
    queues = session.scenario.mass.player_queues
    await queues.stop(queues.queue_id_for(session.kitchen_id))
    await session.scenario.settle()


async def _next(session: _Session) -> None:
    """Press Next on Kitchen's queue, which holds a second track, and leave it no time."""
    queues = session.scenario.mass.player_queues
    await queues.play_media(session.kitchen_id, OTHER_TRACK_URI, option=QueueOption.ADD)
    await queues.next(queues.queue_id_for(session.kitchen_id))


async def _no_hand_over(session: _Session) -> None:
    """Let the speakers' protocol keep no session for another leader."""
    session.monkeypatch.setattr(FakeProtocol, "can_hand_over_session", property(lambda _: False))


async def _den_drops_off(session: _Session) -> None:
    """Let Den drop off the network while Kitchen's device keeps it in the session."""
    scenario = session.scenario
    kitchen, den = scenario.protocol("sonos_kitchen"), scenario.protocol("sonos_den")
    await scenario.report(den, available=False)
    await scenario.idle()
    await scenario.report(kitchen, group_members=["sonos_kitchen", "sonos_office", "sonos_den"])
    await scenario.idle()


async def _dsp_on_office(session: _Session) -> None:
    """Switch the DSP of Office on; Kitchen fetches the flow stream that starts again for it."""
    scenario = session.scenario
    await scenario.mass.config.save_dsp_config(session.office_id, DSPConfig(enabled=True))
    await scenario.idle()
    await _fetch_the_flow_stream(scenario, scenario.protocol("sonos_kitchen"), session.kitchen_id)


async def _room_correction_on_office(session: _Session) -> None:
    """Let Office play its room correction, with its DSP off."""
    room_correction = session.scenario.mass.room_correction
    session.monkeypatch.setattr(
        room_correction,
        "playing_profile",
        lambda player_id: MagicMock() if player_id == session.office_id else None,
    )


async def _office_plays_left(session: _Session) -> None:
    """Let Office play only the left channel."""
    session.scenario.mass.config.set_protocol_value("sonos_office", CONF_OUTPUT_CHANNELS, "left")


async def _overlay_on_kitchen(session: _Session) -> None:
    """Let Kitchen's queue mix in its overlay."""
    queue = session.scenario.queue(session.kitchen_id)
    assert queue is not None
    queue.overlay_enabled = True


async def _overlay_on_office(session: _Session) -> None:
    """Let Office's own queue mix in its overlay."""
    queue = session.scenario.queue(session.office_id)
    assert queue is not None
    queue.overlay_enabled = True


type Flip = Callable[[_Session], Awaitable[None]]


@pytest.mark.parametrize(
    ("flip", "media", "method", "member_names", "sent"),
    [
        pytest.param(
            _pause,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office", "Den"),
            RESTARTED_ON_OFFICE[:-1],
            id="paused",
        ),
        pytest.param(
            _stop_reported_late,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office", "Den"),
            [
                ("sonos_kitchen", "set_members"),
                ("sonos_kitchen", "set_members"),
                ("sonos_office", "set_members"),
            ],
            id="stopped",
        ),
        pytest.param(
            _next,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office", "Den"),
            RESTARTED_ON_OFFICE,
            id="next",
        ),
        pytest.param(
            None,
            "music",
            PlaybackMethod.PLAYER_QUEUE,
            ("Office", "Den"),
            RESTARTED_ON_OFFICE,
            id="enqueue-music",
        ),
        pytest.param(
            None,
            "radio",
            PlaybackMethod.PLAYER_QUEUE,
            ("Office", "Den"),
            RESTARTED_ON_OFFICE,
            id="enqueue-radio",
        ),
        pytest.param(
            None,
            "music",
            PlaybackMethod.TRACK_BY_TRACK,
            ("Office", "Den"),
            RESTARTED_ON_OFFICE,
            id="track-by-track",
        ),
        pytest.param(
            _no_hand_over,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office", "Den"),
            RESTARTED_ON_OFFICE,
            id="no-hand-over",
        ),
        pytest.param(
            _den_drops_off,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office", "Den"),
            [
                ("sonos_kitchen", "set_members"),
                ("sonos_kitchen", "stop"),
                ("sonos_office", "play_media"),
            ],
            id="unavailable-member-in-session",
        ),
        pytest.param(
            _dsp_on_office,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office", "Den"),
            RESTARTED_ON_OFFICE,
            id="dsp",
        ),
        pytest.param(
            _dsp_on_office,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office",),
            [
                ("sonos_kitchen", "set_members"),
                ("sonos_kitchen", "stop"),
                ("sonos_office", "play_media"),
            ],
            id="dsp-on-the-last-member",
        ),
        pytest.param(
            _room_correction_on_office,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office", "Den"),
            RESTARTED_ON_OFFICE,
            id="room-correction",
        ),
        pytest.param(
            _room_correction_on_office,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office",),
            [
                ("sonos_kitchen", "set_members"),
                ("sonos_kitchen", "stop"),
                ("sonos_office", "play_media"),
            ],
            id="room-correction-on-the-last-member",
        ),
        pytest.param(
            _office_plays_left,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office", "Den"),
            RESTARTED_ON_OFFICE,
            id="output-channels",
        ),
        pytest.param(
            _overlay_on_kitchen,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office", "Den"),
            RESTARTED_ON_OFFICE,
            id="overlay-on-leader",
        ),
        pytest.param(
            _overlay_on_office,
            "music",
            PlaybackMethod.CONTINUOUS,
            ("Office", "Den"),
            RESTARTED_ON_OFFICE,
            id="overlay-on-new-leader",
        ),
    ],
)
async def test_a_leader_that_leaves_a_session_the_member_can_not_lead_on_stops_it_first(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    flip: Flip | None,
    media: Literal["music", "radio"],
    method: PlaybackMethod,
    member_names: tuple[str, ...],
    sent: list[tuple[str, str]],
) -> None:
    """
    A leader that leaves a session Office can not simply lead on hands its group over as before.

    Kitchen lets Office go and stops; Office takes Den over and plays the queue again unless it
    was paused or stopped. That is the case while the queue is paused, just stopped, or steps
    to its next track; when the speakers take their next item ahead of time or play track by
    track; when the protocol keeps no session for another leader; when the session still feeds
    a member that dropped off; when Office plays with DSP, room correction or other output
    channels than Kitchen on a protocol without multi-device DSP; and when either queue mixes in
    an overlay.

    :param flip: What makes the session one Office can not simply lead on, None when the
        playback method does.
    :param media: What Kitchen's queue plays.
    :param method: How the speakers play a queue.
    :param member_names: The speakers that follow Kitchen.
    :param sent: The commands the speakers get, in order.
    """
    kitchen_id, member_ids = await _kitchen_leads_a_session(
        scenario, monkeypatch, *member_names, media=media, method=method
    )
    if flip is not None:
        await flip(_Session(scenario, monkeypatch, kitchen_id, member_ids[0]))
    scenario.timeline.clear()

    await _leader_leaves(scenario, kitchen_id, "uncheck")

    assert _sent(scenario) == sent


@pytest.mark.parametrize(
    ("flip", "sent"),
    [
        pytest.param(
            None,
            [("sonos_kitchen", "set_members"), ("sonos_kitchen", "power")],
            id="hand-over",
        ),
        pytest.param(
            _no_hand_over,
            [
                ("sonos_kitchen", "set_members"),
                ("sonos_kitchen", "stop"),
                ("sonos_office", "play_media"),
                ("sonos_kitchen", "power"),
            ],
            id="restart",
        ),
    ],
)
async def test_a_playing_leader_that_is_powered_off_hands_its_group_over_without_a_wait(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    flip: Flip | None,
    sent: list[tuple[str, str]],
) -> None:
    """
    A playing leader that is powered off is switched off as soon as its member plays on.

    Kitchen hands its group to Office, which plays the queue on, in the session or started
    again, and Kitchen, idle by then, is switched off at once: the command waits for nothing.

    :param flip: What makes the session one Office can not simply lead on, None when it can.
    :param sent: The commands the speakers get, in order.
    """
    kitchen_id, (office_id,) = await _kitchen_leads_a_session(scenario, monkeypatch, "Office")
    kitchen = scenario.protocol("sonos_kitchen")
    await scenario.report(
        kitchen, supported_features={*GROUPING, PlayerFeature.POWER}, powered=True
    )
    if flip is not None:
        await flip(_Session(scenario, monkeypatch, kitchen_id, office_id))
    queue = scenario.queue(kitchen_id)
    assert queue is not None
    assert queue.current_item is not None
    uri = queue.current_item.uri
    scenario.timeline.clear()

    power_off = await scenario.command(scenario.mass.players.cmd_power(kitchen_id, False))

    assert power_off.done()
    await power_off
    await scenario.idle()
    assert _sent(scenario) == sent
    office_queue = scenario.queue(office_id)
    assert office_queue is not None
    assert office_queue.state == PlaybackState.PLAYING
    assert office_queue.current_item is not None
    assert office_queue.current_item.uri == uri
    assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, kitchen_id).powered is False
    assert _state(scenario, kitchen_id).group_members == []


async def _kitchen_plays_its_tv(scenario: Scenario) -> tuple[FakeProtocol, str, str]:
    """
    Group Office under Kitchen, which plays its TV input and has a power control of its own.

    :return: Kitchen's protocol, the id of Kitchen and that of Office.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id])
    await scenario.report(
        kitchen,
        supported_features={*GROUPING, PlayerFeature.POWER},
        powered=True,
        source_list=[PlayerSource(id="tv", name="TV", is_input=True)],
        active_source="tv",
        playback_state=PlaybackState.PLAYING,
    )
    await scenario.idle()
    scenario.timeline.clear()
    return kitchen, kitchen_id, office_id


async def test_a_leader_that_plays_an_input_lets_its_group_go_and_is_powered_off_without_a_wait(
    scenario: Scenario,
) -> None:
    """
    A leader that plays an input of its own lets its members go at a power off, and stops.

    Kitchen plays its TV input, which is no queue to hand over: Kitchen lets Office go and
    stops, and is switched off at once: the command waits for nothing.
    """
    _, kitchen_id, office_id = await _kitchen_plays_its_tv(scenario)

    power_off = await scenario.command(scenario.mass.players.cmd_power(kitchen_id, False))

    assert power_off.done()
    await power_off
    assert _sent(scenario) == [
        ("sonos_kitchen", "set_members"),
        ("sonos_kitchen", "stop"),
        ("sonos_kitchen", "power"),
    ]
    assert _state(scenario, kitchen_id).playback_state == PlaybackState.IDLE
    assert _state(scenario, kitchen_id).powered is False
    assert _state(scenario, office_id).synced_to is None


async def test_a_leader_that_shows_its_stop_late_is_stopped_again_and_waited_for_at_a_power_off(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A leader that still plays once it let its group go is stopped, and switched off once idle.

    Kitchen plays its TV input, and its device shows a stop only a while after it got it:
    Kitchen lets Office go and is told to stop, still plays, is told to stop once more, and is
    switched off as soon as it shows that it stopped.
    """
    kitchen, kitchen_id, office_id = await _kitchen_plays_its_tv(scenario)
    stop = AsyncMock()
    monkeypatch.setattr(kitchen, "stop", stop)

    power_off = await scenario.command(scenario.mass.players.cmd_power(kitchen_id, False))

    assert not power_off.done()
    assert stop.await_count == 2
    assert _sent(scenario) == [("sonos_kitchen", "set_members")]
    await scenario.report(kitchen, playback_state=PlaybackState.IDLE, current_media=None)
    assert power_off.done()
    await power_off
    assert _sent(scenario) == [("sonos_kitchen", "set_members"), ("sonos_kitchen", "power")]
    assert _state(scenario, kitchen_id).powered is False
    assert _state(scenario, office_id).synced_to is None


async def test_a_new_leader_with_dsp_leads_on_where_each_speaker_applies_its_own_dsp(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A member with DSP takes the session over on a protocol that applies DSP per speaker.

    Office has its DSP on, and the speakers have multi-device DSP: Kitchen steps out, and
    Office leads Den on without a stop.
    """
    kitchen_id, (office_id, _) = await _kitchen_leads_a_session(
        scenario,
        monkeypatch,
        "Office",
        "Den",
        features=frozenset({PlayerFeature.MULTI_DEVICE_DSP}),
    )
    await _dsp_on_office(_Session(scenario, monkeypatch, kitchen_id, office_id))
    scenario.timeline.clear()

    await _leader_leaves(scenario, kitchen_id, "uncheck")

    assert scenario.timeline == [
        ("sonos_kitchen", ("set_members", None, ["sonos_kitchen"])),
        ("sonos_office", ("set_members", ["sonos_den"], None)),
    ]
    assert _music(scenario, office_id)[0] == PlaybackState.PLAYING


async def test_a_member_taken_out_together_with_its_playing_leader_is_not_led_on(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A member taken out together with its playing leader leaves the session too.

    Kitchen hands its group over as before: it lets Office go and stops, Office plays the queue
    again, and Den stands alone.
    """
    kitchen_id, (office_id, den_id) = await _kitchen_leads_a_session(
        scenario, monkeypatch, "Office", "Den"
    )

    await _take_out_in_the_member_list(scenario, kitchen_id, den_id)

    assert _sent(scenario)[:2] == [("sonos_kitchen", "set_members"), ("sonos_kitchen", "stop")]
    assert ("sonos_office", "play_media") in _sent(scenario)
    assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING
    for player_id in (kitchen_id, office_id, den_id):
        assert _state(scenario, player_id).group_members == []
        assert _state(scenario, player_id).synced_to is None


async def test_a_leader_with_a_member_beside_its_session_stops_before_it_hands_it_over(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A leader whose group has a member on another protocol than the session stops it first.

    Kitchen plays to Office and Study over AirPlay and to Den natively, beside the session. When
    Kitchen leaves, its queue stops and starts again on the member that takes over.
    """
    monkeypatch.setattr(FakeProtocol, "can_hand_over_session", property(lambda _: True))
    _, kitchen_airplay, (kitchen_id, office_id, den_id, study_id) = await _sonos_with_airplay(
        scenario
    )
    await scenario.mass.players.cmd_set_members(
        kitchen_id, player_ids_to_add=[den_id, office_id, study_id]
    )
    await scenario.idle()
    await _play_in_flow_mode(scenario, kitchen_airplay, kitchen_id)
    scenario.timeline.clear()
    # Den, the first member, takes over, and can not lead Study, which groups over AirPlay only
    scenario.expect_log("can not be grouped with")

    await _take_out_in_the_member_list(scenario, kitchen_id)

    assert ("airplay_kitchen", ("set_members", None, ["airplay_kitchen"])) not in scenario.timeline
    assert "stop" in [command for _, command in _sent(scenario)]
    assert "play_media" in [command for _, command in _sent(scenario)]


async def test_a_leader_with_a_member_that_can_not_play_on_the_session_stops_before_it_hands_it_over(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A leader whose member can not play on the session's protocol right now stops it first.

    Kitchen, a Home Assistant player, plays through its Sendspin protocol to Den and Office,
    Sonos speakers that follow through the Sendspin bridge on their AirPlay receiver. Den's
    receiver drops off, while Den stays available through Sonos: Sendspin could pass the session
    on to Den, and the queue would go to Office. When Kitchen leaves, its queue stops and starts
    again on Office, which takes Den over.
    """
    monkeypatch.setattr(FakeProtocol, "can_hand_over_session", property(lambda _: True))
    _, (office, den) = await _speakers(scenario, "Office", "Den")
    hass = await scenario.add_provider("hass_players")
    airplay = await scenario.add_provider("airplay")
    sendspin = await scenario.add_provider("sendspin")
    can_group_with = {sendspin.instance_id}
    kitchen = hass.protocol("hass_kitchen", "Kitchen", identifiers=_device(50))
    kitchen_sendspin = sendspin.protocol(
        "sendspin_kitchen",
        "Kitchen",
        role="audio",
        identifiers=_device(50),
        supported_features=set(GROUPING),
        can_group_with=can_group_with,
    )
    protocols = [kitchen, kitchen_sendspin]
    for name, number in (("Office", 10), ("Den", 11)):
        receiver = f"airplay_{name.lower()}"
        protocols.append(
            airplay.protocol(receiver, name, role="audio", identifiers=_device(number))
        )
        protocols.append(
            sendspin.protocol(
                f"sendspin_bridge_{name.lower()}",
                name,
                role="audio",
                underlying_protocol_id=receiver,
                supported_features=set(GROUPING),
                can_group_with=can_group_with,
            )
        )
    for protocol in protocols:
        await scenario.register(protocol)
    await scenario.idle()
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[den_id, office_id])
    await scenario.idle()
    await _play_in_flow_mode(scenario, kitchen_sendspin, kitchen_id)
    await scenario.report(scenario.protocol("airplay_den"), available=False)
    await scenario.idle()
    kitchen_queue_id = scenario.mass.player_queues.queue_id_for(kitchen_id)
    scenario.timeline.clear()

    await _leader_leaves(scenario, kitchen_id, "uncheck")

    assert _sent(scenario) == [
        ("sendspin_kitchen", "set_members"),
        ("sendspin_kitchen", "stop"),
        ("sonos_office", "set_members"),
        ("sonos_office", "play_media"),
    ]
    assert scenario.mass.player_queues.queue_id_for(office_id) == kitchen_queue_id
    assert _music(scenario, office_id)[0] == PlaybackState.PLAYING
    assert _state(scenario, office_id).group_members == [office_id, den_id]
    assert _state(scenario, den_id).synced_to == office_id


async def _kitchen_leads_its_own_queue(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, *member_names: str
) -> tuple[str, list[str]]:
    """
    Group speakers under Kitchen on a protocol that hands its own queue over, and play that queue.

    It plays PLAYED_SECONDS, and the timeline starts after that. Office keeps a queue of its own
    from before it joined (see _kitchen_leads).

    :param member_names: The speakers that follow Kitchen, Office first.
    :return: The id of Kitchen and those of its members, in order.
    """
    monkeypatch.setattr(FakeProtocol, "hands_over_own_queue", property(lambda _: True))
    kitchen_id, member_ids = await _kitchen_leads(scenario, *member_names, kitchen_queue="playing")
    await scenario.advance(PLAYED_SECONDS)
    scenario.timeline.clear()
    return kitchen_id, member_ids


@pytest.mark.parametrize("action", ["uncheck", "ungroup", "power_off"])
@pytest.mark.parametrize("picked", ["Office", "Den"])
async def test_a_leader_that_hands_its_own_queue_over_leaves_it_to_the_member_its_speakers_pick(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, picked: str, action: LeaderLeave
) -> None:
    """
    A leader whose protocol hands its own queue over leaves its group to the member it picks.

    Kitchen steps out, and its speakers pick the member that leads on: Office, which Music
    Assistant would pick as well, or Den. That member plays Kitchen's queue on at the place it
    reached, in the same session, and leads the other. No speaker is told to stop, to play or to
    regroup, and a power off stops no queue: it finds Kitchen idle with the emptied queue.
    Kitchen stands alone, idle, with the queue the member had.

    :param picked: The member the speakers pick to lead on.
    :param action: How Kitchen leaves its group.
    """
    kitchen_id, (office_id, den_id) = await _kitchen_leads_its_own_queue(
        scenario, monkeypatch, "Office", "Den"
    )
    leader_id, other_id = (office_id, den_id) if picked == "Office" else (den_id, office_id)
    scenario.protocol("sonos_kitchen").picked_leader = f"sonos_{picked.lower()}"
    players, queues = scenario.mass.players, scenario.mass.player_queues
    assert elect_ad_hoc_leader(grouping_snapshot(players), kitchen_id, [office_id, den_id]) == (
        office_id
    )
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    leader_queue_id = queues.queue_id_for(leader_id)
    session_id = queues.queue_data(kitchen_queue_id).session_id
    state, item_id, items, elapsed = _music(scenario, kitchen_id)
    started_at = scenario.wall_time()
    stopped = _record_stops(scenario, monkeypatch)

    await _leader_leaves(scenario, kitchen_id, action)

    assert [entry for entry in scenario.timeline if entry[1][0] != "power"] == [
        ("sonos_kitchen", ("set_members", None, ["sonos_kitchen"]))
    ]
    assert stopped == []
    assert (queues.queue_id_for(leader_id), queues.queue_id_for(kitchen_id)) == (
        kitchen_queue_id,
        leader_queue_id,
    )
    assert queues.queue_data(kitchen_queue_id).session_id == session_id
    leader_music = _music(scenario, leader_id)
    assert leader_music[:3] == (state, item_id, items)
    assert leader_music[3] == pytest.approx(elapsed + scenario.wall_time() - started_at, abs=1)
    assert state == PlaybackState.PLAYING
    assert _state(scenario, leader_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, leader_id).group_members == [leader_id, other_id]
    assert _state(scenario, other_id).synced_to == leader_id
    assert _music(scenario, kitchen_id)[:3] == (PlaybackState.IDLE, None, 0)
    assert _state(scenario, kitchen_id).playback_state == PlaybackState.IDLE
    assert _state(scenario, kitchen_id).synced_to is None
    assert _state(scenario, kitchen_id).group_members == []


def _record_stops(scenario: Scenario, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """
    Record the queues the server stops from now on.

    :return: The list the id of each stopped queue is added to.
    """
    queues = scenario.mass.player_queues
    handle_stop = queues._handle_stop
    stopped: list[str] = []

    async def _handle_stop(queue_id: str, *args: Any, **kwargs: Any) -> None:
        stopped.append(queue_id)
        await handle_stop(queue_id, *args, **kwargs)

    monkeypatch.setattr(queues, "_handle_stop", _handle_stop)
    return stopped


async def test_a_member_taken_out_with_a_leader_that_hands_its_own_queue_over_is_not_led_on(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A member taken out together with a leader that hands its own queue over leaves it too.

    Kitchen does not step out for its speakers to pick the member that leads on, as they could
    pick Den. It hands its group over as before: Office plays the queue again, and all three
    stand alone.
    """
    kitchen_id, (office_id, den_id) = await _kitchen_leads_its_own_queue(
        scenario, monkeypatch, "Office", "Den"
    )
    kitchen_queue_id = scenario.mass.player_queues.queue_id_for(kitchen_id)

    await _take_out_in_the_member_list(scenario, kitchen_id, den_id)

    assert ("sonos_kitchen", ("set_members", None, ["sonos_kitchen"])) not in scenario.timeline
    assert [entry for entry in _sent(scenario) if entry[1] == "play_media"] == [
        ("sonos_office", "play_media")
    ]
    assert scenario.mass.player_queues.queue_id_for(office_id) == kitchen_queue_id
    assert _music(scenario, office_id)[0] == PlaybackState.PLAYING
    for player_id in (kitchen_id, office_id, den_id):
        assert _state(scenario, player_id).group_members == []
        assert _state(scenario, player_id).synced_to is None


async def test_a_leader_that_hands_its_own_queue_over_stops_it_first_while_it_steps_on(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A leader whose queue still steps to its next track does not leave it to its speakers.

    Next was pressed on Kitchen's queue just before Kitchen leaves: the step would start its
    track on Kitchen. Kitchen does not step out for its speakers to pick the member that leads
    on; it lets Office go and stops, and Office takes Den over and plays the queue again.
    """
    kitchen_id, (office_id, _) = await _kitchen_leads_its_own_queue(
        scenario, monkeypatch, "Office", "Den"
    )
    await _next(_Session(scenario, monkeypatch, kitchen_id, office_id))
    scenario.timeline.clear()

    await _leader_leaves(scenario, kitchen_id, "uncheck")

    assert ("sonos_kitchen", ("set_members", None, ["sonos_kitchen"])) not in scenario.timeline
    assert _sent(scenario) == RESTARTED_ON_OFFICE


async def test_a_leader_whose_speakers_do_not_move_its_own_queue_has_it_played_again_on_a_member(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A leader that steps out while its queue stays with it has the queue played again on a member.

    Kitchen steps out and its speakers pick Den to lead Office on, but the queue does not move
    to Den's player. Office, the member Music Assistant picks, then takes the queue over as when
    the protocol hands nothing over: it leaves Den, takes Den over and plays the queue again
    once, where it was.
    """
    kitchen_id, (office_id, den_id) = await _kitchen_leads_its_own_queue(
        scenario, monkeypatch, "Office", "Den"
    )
    scenario.protocol("sonos_kitchen").picked_leader = "sonos_den"
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    _, item_id, items, elapsed = _music(scenario, kitchen_id)
    started_at = scenario.wall_time()
    monkeypatch.setattr(queues, "move_playing_queue", MagicMock())

    await _take_out_in_the_member_list(scenario, kitchen_id)

    assert scenario.timeline[0] == ("sonos_kitchen", ("set_members", None, ["sonos_kitchen"]))
    # Den lets Office go, Office takes Den over and plays
    assert _sent(scenario)[1:] == [
        ("sonos_den", "set_members"),
        ("sonos_office", "set_members"),
        ("sonos_office", "play_media"),
    ]
    assert queues.queue_id_for(office_id) == kitchen_queue_id
    office_music = _music(scenario, office_id)
    assert office_music[:3] == (PlaybackState.PLAYING, item_id, items)
    assert office_music[3] == pytest.approx(elapsed + scenario.wall_time() - started_at, abs=1)
    assert _state(scenario, office_id).group_members == [office_id, den_id]
    assert _state(scenario, den_id).synced_to == office_id
    assert _music(scenario, kitchen_id)[:3] == (PlaybackState.IDLE, None, 0)
    assert _state(scenario, kitchen_id).group_members == []


async def _changed_while_kitchen_steps_out(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    kitchen_id: str,
    change: Coroutine[Any, Any, None],
) -> asyncio.Task[None]:
    """
    Take Kitchen out in the member list, and change its queue while it steps out.

    Its speakers pick Den to lead Office on. The changed queue stays with Kitchen, and Den's
    group stops what it still played, as the protocol has it for a queue that no longer plays.

    :param change: What a client asks of Kitchen's queue before Den confirms that it leads.
    :return: The task of that change, which can still wait for Kitchen.
    """
    kitchen = scenario.protocol("sonos_kitchen")
    kitchen.picked_leader = "sonos_den"
    queues = scenario.mass.player_queues
    # a leader that handed its queue to its speakers stops for a pause
    monkeypatch.setattr(FakeProtocol, "stops_on_pause", property(lambda _: True))
    set_members = kitchen.set_members
    stepping_out, changed, group_stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def _set_members(
        player_ids_to_add: list[str] | None = None, player_ids_to_remove: list[str] | None = None
    ) -> None:
        stepping_out.set()
        await changed.wait()
        with monkeypatch.context() as patched:
            patched.setattr(queues, "move_playing_queue", MagicMock())
            await set_members(player_ids_to_add, player_ids_to_remove)
        await scenario.protocol("sonos_den").stop()
        await group_stopped.wait()

    monkeypatch.setattr(kitchen, "set_members", _set_members)
    leave = await scenario.command(_uncheck(scenario, kitchen_id))
    assert stepping_out.is_set()
    asked = await scenario.command(change)
    # the speakers take a while, so the place of the change is not the place the clock is at
    await scenario.advance(1)
    changed.set()
    await scenario.settle()
    await scenario.report(
        scenario.protocol("sonos_office"), playback_state=PlaybackState.IDLE, current_media=None
    )
    group_stopped.set()
    await scenario.idle()
    await leave
    return asked


async def test_a_queue_paused_while_its_leader_steps_out_is_taken_over_without_playing(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A queue that is paused while its leader steps out does not play again on a member.

    Kitchen steps out and its queue is paused before Den, the member its speakers pick,
    confirms that it leads. Office, the member Music Assistant picks, leaves Den and takes the
    queue and Den over, and no speaker is told to play. Once it is resumed, the queue plays on
    Office from the place of the pause.
    """
    kitchen_id, (office_id, den_id) = await _kitchen_leads_its_own_queue(
        scenario, monkeypatch, "Office", "Den"
    )
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    _, item_id, items, elapsed = _music(scenario, kitchen_id)

    pause = await _changed_while_kitchen_steps_out(
        scenario, monkeypatch, kitchen_id, queues.pause(kitchen_queue_id)
    )
    await pause

    assert [entry for entry in _sent(scenario) if entry[1] == "play_media"] == []
    assert queues.queue_id_for(office_id) == kitchen_queue_id
    office_music = _music(scenario, office_id)
    assert office_music[0] != PlaybackState.PLAYING
    assert office_music[1:3] == (item_id, items)
    assert _state(scenario, office_id).playback_state != PlaybackState.PLAYING
    assert _state(scenario, office_id).group_members == [office_id, den_id]
    assert _state(scenario, den_id).synced_to == office_id
    assert _state(scenario, kitchen_id).group_members == []

    await queues.resume(kitchen_queue_id)
    await scenario.advance(1)

    assert _sent(scenario)[-1] == ("sonos_office", "play_media")
    office_music = _music(scenario, office_id)
    assert office_music[:3] == (PlaybackState.PLAYING, item_id, items)
    assert office_music[3] == pytest.approx(elapsed + 1, abs=0.5)


async def test_a_queue_cleared_while_its_leader_steps_out_stays_with_that_leader(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A queue that is cleared while its leader steps out moves to no member.

    Kitchen steps out and its queue is cleared before Den, the member its speakers pick,
    confirms that it leads. Office, the member Music Assistant picks, leaves Den and takes Den
    over with the queue it had, and no speaker is told to play. Kitchen keeps its emptied queue.
    """
    kitchen_id, (office_id, den_id) = await _kitchen_leads_its_own_queue(
        scenario, monkeypatch, "Office", "Den"
    )
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    office_queue_id = queues.queue_id_for(office_id)

    async def _clear() -> None:
        queues.clear(kitchen_queue_id)

    await _changed_while_kitchen_steps_out(scenario, monkeypatch, kitchen_id, _clear())

    assert [entry for entry in _sent(scenario) if entry[1] == "play_media"] == []
    assert queues.queue_id_for(kitchen_id) == kitchen_queue_id
    assert queues.queue_id_for(office_id) == office_queue_id
    assert _music(scenario, kitchen_id)[:3] == (PlaybackState.IDLE, None, 0)
    assert _state(scenario, office_id).playback_state != PlaybackState.PLAYING
    assert _state(scenario, office_id).group_members == [office_id, den_id]
    assert _state(scenario, den_id).synced_to == office_id
    assert _state(scenario, kitchen_id).group_members == []


def _slow_step_out(scenario: Scenario, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Let Kitchen's device take two seconds to step out of its session.

    It steps out after one second, and confirms the step-out a second after that.
    """
    kitchen = scenario.protocol("sonos_kitchen")
    set_members = kitchen.set_members

    async def _set_members(
        player_ids_to_add: list[str] | None = None, player_ids_to_remove: list[str] | None = None
    ) -> None:
        if player_ids_to_remove == [kitchen.protocol_id]:
            await asyncio.sleep(1)
            await set_members(player_ids_to_add, player_ids_to_remove)
            await asyncio.sleep(1)
            return
        await set_members(player_ids_to_add, player_ids_to_remove)

    monkeypatch.setattr(kitchen, "set_members", _set_members)


async def test_a_queue_changing_hands_follows_no_report_of_its_old_leader(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The queue of a leader that steps out follows neither its position nor its idle report.

    While its device takes its time to step out, Kitchen reports that its position started
    over, and then that it is idle. The queue plays on from the place it reached, and Office
    takes it on from there.
    """
    kitchen_id, (office_id,) = await _kitchen_leads_a_session(scenario, monkeypatch, "Office")
    kitchen = scenario.protocol("sonos_kitchen")
    _, item_id, items, elapsed = _music(scenario, kitchen_id)
    _slow_step_out(scenario, monkeypatch)

    leaves = await scenario.command(_uncheck(scenario, kitchen_id))
    await scenario.report(kitchen, elapsed_time=0, elapsed_time_last_updated=scenario.wall_time())
    await scenario.advance(0.9)
    after_the_position = _music(scenario, kitchen_id)
    await scenario.advance(1)
    after_the_idle_report = _music(scenario, kitchen_id)
    await scenario.idle()
    await leaves

    assert after_the_position[:3] == (PlaybackState.PLAYING, item_id, items)
    assert after_the_position[3] == pytest.approx(elapsed + 0.9, abs=0.2)
    assert after_the_idle_report[:3] == (PlaybackState.PLAYING, item_id, items)
    assert after_the_idle_report[3] == pytest.approx(elapsed + 1.9, abs=0.2)
    assert _music(scenario, office_id)[:3] == (PlaybackState.PLAYING, item_id, items)


async def test_a_queue_changing_hands_follows_the_track_that_ended_meanwhile(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A queue whose track ends while it changes hands shows the next track once it is handed over.

    The queue plays two tracks as one flow stream, and Office takes Den over slowly while the
    first track ends.
    """
    kitchen_id, (office_id, _) = await _kitchen_leads_a_session(
        scenario, monkeypatch, "Office", "Den"
    )
    queues = scenario.mass.player_queues
    queue_id = queues.queue_id_for(kitchen_id)
    await queues.play_media(queue_id, OTHER_TRACK_URI, option=QueueOption.ADD)
    first, second = queues.items(queue_id)
    queues.queue_data(queue_id).flow_mode_stream_log = [
        PlayLogEntry(first.queue_item_id, duration=TRACK_SECONDS, seconds_streamed=TRACK_SECONDS),
        PlayLogEntry(second.queue_item_id, duration=TRACK_SECONDS),
    ]
    await scenario.advance(TRACK_SECONDS - PLAYED_SECONDS - 1)
    office = scenario.protocol("sonos_office")
    set_members = office.set_members

    async def _take_over_slowly(
        player_ids_to_add: list[str] | None = None, player_ids_to_remove: list[str] | None = None
    ) -> None:
        await asyncio.sleep(2)
        await set_members(player_ids_to_add, player_ids_to_remove)

    monkeypatch.setattr(office, "set_members", _take_over_slowly)
    assert _position(scenario, kitchen_id).uri == TEST_TRACK_URI

    leaves = await scenario.command(_uncheck(scenario, kitchen_id))
    await scenario.advance(2)

    assert leaves.done()
    assert _position(scenario, office_id).uri == OTHER_TRACK_URI
    await leaves


@pytest.mark.parametrize("hands_over", ["session", "own queue"])
@pytest.mark.parametrize("member_names", [("Office",), ("Office", "Den")], ids=["two", "three"])
async def test_a_leader_whose_step_out_fails_keeps_its_group_and_its_queue(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    member_names: tuple[str, ...],
    hands_over: str,
) -> None:
    """
    A leader whose device fails to step out of its session keeps playing it, and says so.

    The error reaches the caller; Kitchen keeps its queue, which plays on, and Office keeps
    its own. That holds for a protocol that hands its session over and for one that hands its
    own queue over.

    :param member_names: The speakers that follow Kitchen.
    :param hands_over: What the protocol hands over when Kitchen steps out.
    """
    if hands_over == "session":
        kitchen_id, member_ids = await _kitchen_leads_a_session(
            scenario, monkeypatch, *member_names
        )
    else:
        kitchen_id, member_ids = await _kitchen_leads_its_own_queue(
            scenario, monkeypatch, *member_names
        )
    office_id = member_ids[0]
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    office_queue_id = queues.queue_id_for(office_id)
    music = _music(scenario, kitchen_id)
    step_out = AsyncMock(side_effect=PlayerCommandFailed("no answer"))
    monkeypatch.setattr(scenario.protocol("sonos_kitchen"), "set_members", step_out)

    with pytest.raises(PlayerCommandFailed, match="no answer"):
        await _take_out_in_the_member_list(scenario, kitchen_id)
    await scenario.idle()

    step_out.assert_awaited_once_with(player_ids_to_remove=["sonos_kitchen"])
    assert (queues.queue_id_for(kitchen_id), queues.queue_id_for(office_id)) == (
        kitchen_queue_id,
        office_queue_id,
    )
    assert _music(scenario, kitchen_id)[:3] == music[:3]
    assert _uris(scenario, office_id) == [OTHER_TRACK_URI]
    assert _music(scenario, office_id)[0] == PlaybackState.IDLE
    assert _state(scenario, kitchen_id).group_members == [kitchen_id, *member_ids]
    for member_id in member_ids:
        assert _state(scenario, member_id).synced_to == kitchen_id


async def test_a_new_leader_that_fails_to_take_the_others_over_plays_the_queue_on(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A new leader whose device fails to take the other members over plays the music on alone.

    The error reaches the caller; Office holds the queue, which plays on, and Den plays on
    beside it.
    """
    kitchen_id, (office_id, den_id) = await _kitchen_leads_a_session(
        scenario, monkeypatch, "Office", "Den"
    )
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    _, item_id, items, _ = _music(scenario, kitchen_id)
    office = scenario.protocol("sonos_office")
    monkeypatch.setattr(
        office, "set_members", AsyncMock(side_effect=PlayerCommandFailed("no answer"))
    )

    with pytest.raises(PlayerCommandFailed, match="no answer"):
        await _take_out_in_the_member_list(scenario, kitchen_id)
    await scenario.idle()

    assert queues.queue_id_for(office_id) == kitchen_queue_id
    assert _music(scenario, office_id)[:3] == (PlaybackState.PLAYING, item_id, items)
    assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, den_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, den_id).synced_to is None


async def test_a_leader_whose_playing_queue_was_cleared_hands_no_queue_over(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A leader whose queue was cleared without a stop has no music to hand over when it leaves.

    Its speaker still plays, but Office keeps the queue of its own, with what it holds.
    """
    kitchen_id, (office_id,) = await _kitchen_leads_a_session(scenario, monkeypatch, "Office")
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    office_queue_id = queues.queue_id_for(office_id)
    queues.clear(kitchen_queue_id, skip_stop=True)
    assert _music(scenario, kitchen_id)[::2] == (PlaybackState.PLAYING, 0)

    await _leader_leaves(scenario, kitchen_id, "uncheck")

    assert (queues.queue_id_for(kitchen_id), queues.queue_id_for(office_id)) == (
        kitchen_queue_id,
        office_queue_id,
    )
    assert _uris(scenario, office_id) == [OTHER_TRACK_URI]
    assert _state(scenario, office_id).synced_to is None


async def test_a_leader_taken_out_by_its_own_provider_steps_out_of_its_session(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A leader that its provider takes out of its group steps out of the session as well.

    That is how a speaker that fails while it leads a group leaves it: the provider holds the
    lock of the speaker and reports the loss itself. Office leads the session on with Den.
    """
    kitchen_id, (office_id, den_id) = await _kitchen_leads_a_session(
        scenario, monkeypatch, "Office", "Den"
    )
    players = scenario.mass.players
    queues = scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    session_id = queues.queue_data(kitchen_queue_id).session_id
    kitchen = players.get_player(kitchen_id)
    assert kitchen is not None
    session = kitchen.resolve_output_protocol()
    assert session is not None

    async def _leave() -> None:
        async with players.get_group_and_player_lock(kitchen_id):
            await players.handle_session_leader_loss(kitchen, session)

    command = await scenario.command(_leave())
    await scenario.idle()
    await command

    assert scenario.timeline == [
        ("sonos_kitchen", ("set_members", None, ["sonos_kitchen"])),
        ("sonos_office", ("set_members", ["sonos_den"], None)),
    ]
    assert queues.queue_id_for(office_id) == kitchen_queue_id
    assert queues.queue_data(kitchen_queue_id).session_id == session_id
    assert _music(scenario, office_id)[0] == PlaybackState.PLAYING
    assert _state(scenario, den_id).synced_to == office_id


# seconds a sleep timer set for a while runs, which ends before the track does
SLEEP_SECONDS = 40


@pytest.mark.parametrize(
    ("mode", "stays_on_kitchen"),
    [(SleepTimerMode.END_OF_ITEM, False), (SleepTimerMode.DURATION, True)],
)
async def test_a_sleep_timer_of_a_leader_that_steps_out_stays_with_that_leader(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    mode: SleepTimerMode,
    stays_on_kitchen: bool,
) -> None:
    """
    A sleep timer set on a leader that steps out never stops the music it hands over.

    A timer to the end of the track is cleared, on the queue and on Kitchen; a timer that runs
    for a while stays on Kitchen. Office plays on without one.

    :param mode: The kind of timer set on Kitchen.
    :param stays_on_kitchen: Whether the timer is still set on Kitchen afterwards.
    """
    kitchen_id, (office_id,) = await _kitchen_leads_a_session(scenario, monkeypatch, "Office")
    players, queues = scenario.mass.players, scenario.mass.player_queues
    kitchen_queue_id = queues.queue_id_for(kitchen_id)
    players.set_sleep_timer(kitchen_id, seconds=SLEEP_SECONDS, mode=mode)
    await scenario.settle()

    await _take_out_in_the_member_list(scenario, kitchen_id)

    assert _sent(scenario) == [("sonos_kitchen", "set_members")]
    assert queues.queue_data(kitchen_queue_id).sleep_timer_target is None
    assert (players.get_sleep_timer(kitchen_id) is not None) is stays_on_kitchen
    assert players.get_sleep_timer(office_id) is None
    await scenario.advance(SLEEP_SECONDS)
    assert players.get_sleep_timer(kitchen_id) is None
    assert _music(scenario, office_id)[0] == PlaybackState.PLAYING


async def test_a_member_on_a_sendspin_bridge_is_led_on_by_the_new_leader(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A member that plays through a Sendspin bridge stays in the session the new leader leads on.

    Office, a Home Assistant player, follows Kitchen through its Sendspin protocol. Den, an
    AirPlay speaker, follows through the Sendspin bridge that rides on it. Kitchen steps out,
    and Office takes Den's bridge over; nothing stops.
    """
    monkeypatch.setattr(FakeProtocol, "can_hand_over_session", property(lambda _: True))
    sendspin = await scenario.add_provider("sendspin")
    hass = await scenario.add_provider("hass_players")
    airplay = await scenario.add_provider("airplay")
    can_group_with = {sendspin.instance_id}
    kitchen = sendspin.protocol(
        "sendspin_kitchen",
        "Kitchen",
        supported_features=set(GROUPING),
        can_group_with=can_group_with,
    )
    office = hass.protocol("hass_office", "Office", identifiers=_device(50))
    office_sendspin = sendspin.protocol(
        "sendspin_office",
        "Office",
        role="audio",
        identifiers=_device(50),
        supported_features=set(GROUPING),
        can_group_with=can_group_with,
    )
    den = airplay.protocol("airplay_den", "Den", identifiers=_device(51))
    den_bridge = sendspin.protocol(
        "sendspin_bridge_den",
        "Den",
        role="audio",
        underlying_protocol_id="airplay_den",
        supported_features=set(GROUPING),
        can_group_with=can_group_with,
    )
    for protocol in (kitchen, office, office_sendspin, den, den_bridge):
        await scenario.register(protocol)
    await scenario.idle()
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, den_id])
    await scenario.idle()
    kitchen_queue_id = scenario.mass.player_queues.queue_id_for(kitchen_id)
    await _play_in_flow_mode(scenario, kitchen, kitchen_id)
    scenario.timeline.clear()

    await _take_out_in_the_member_list(scenario, kitchen_id)

    assert scenario.timeline == [
        ("sendspin_kitchen", ("set_members", None, ["sendspin_kitchen"])),
        ("sendspin_office", ("set_members", ["sendspin_bridge_den"], None)),
    ]
    assert scenario.mass.player_queues.queue_id_for(office_id) == kitchen_queue_id
    assert _music(scenario, office_id)[0] == PlaybackState.PLAYING
    assert _state(scenario, office_id).group_members == [office_id, den_id]
    assert _state(scenario, den_id).synced_to == office_id
    assert _active_output(scenario, den_id) == "sendspin_bridge_den"


async def _mixed_makes(scenario: Scenario) -> tuple[FakeProtocol, str, str]:
    """
    Attach a Sonos and a WiiM speaker that both have AirPlay, and nothing else in common.

    Returns the AirPlay protocol of the Sonos and the ids of the two players.
    """
    sonos = await scenario.add_provider("sonos")
    wiim = await scenario.add_provider("wiim")
    airplay = await scenario.add_provider("airplay")
    lounge = sonos.protocol(
        "sonos_lounge", "Lounge", identifiers=_device(40), supported_features=set(GROUPING)
    )
    study = wiim.protocol("wiim_study", "Study", identifiers=_device(41))
    lounge_airplay = airplay.protocol(
        "airplay_lounge",
        "Lounge",
        role="audio",
        identifiers=_device(40),
        supported_features=set(GROUPING),
        can_group_with={"airplay_study"},
    )
    study_airplay = airplay.protocol(
        "airplay_study",
        "Study",
        role="audio",
        identifiers=_device(41),
        supported_features=set(GROUPING),
        can_group_with={"airplay_lounge"},
    )
    for protocol in (lounge, lounge_airplay, study, study_airplay):
        await scenario.register(protocol)
    await scenario.idle()
    return lounge_airplay, _player_id(scenario, lounge), _player_id(scenario, study)


async def test_speakers_of_different_makes_group_over_a_shared_audio_protocol(
    scenario: Scenario,
) -> None:
    """
    Speakers that can not group natively group over an audio protocol both have.

    The leader's AirPlay protocol takes the member's AirPlay protocol, and both players play
    through AirPlay from then on.
    """
    lounge_airplay, lounge_id, study_id = await _mixed_makes(scenario)

    await scenario.mass.players.cmd_set_members(lounge_id, player_ids_to_add=[study_id])
    await scenario.idle()

    assert _grouping_commands(lounge_airplay) == [("set_members", ["airplay_study"], None)]
    assert _state(scenario, study_id).synced_to == lounge_id
    assert _active_output(scenario, lounge_id) == "airplay_lounge"
    assert _active_output(scenario, study_id) == "airplay_study"


async def test_a_native_session_moves_to_the_protocol_a_new_member_needs(
    scenario: Scenario,
) -> None:
    """
    A leader that plays on its own protocol moves its playback to AirPlay for a new member.

    The member can only follow over AirPlay, so the leader's output becomes its AirPlay
    protocol and the playback resumes there.
    """
    lounge_airplay, lounge_id, study_id = await _mixed_makes(scenario)
    await scenario.play(lounge_id)

    await scenario.mass.players.cmd_set_members(lounge_id, player_ids_to_add=[study_id])
    await scenario.idle()

    assert _grouping_commands(lounge_airplay) == [("set_members", ["airplay_study"], None)]
    assert any(command[0] == "play_media" for command in lounge_airplay.commands)
    assert _active_output(scenario, lounge_id) == "airplay_lounge"
    assert _state(scenario, lounge_id).playback_state == PlaybackState.PLAYING


async def test_a_leader_paused_during_the_join_moves_its_output_without_resuming(
    scenario: Scenario,
) -> None:
    """
    A leader paused at the device during the join hands its output over without starting playback.

    The playback moves to the leader's AirPlay protocol for the new member as it does while it
    plays, but nothing resumes it there.
    """
    lounge_airplay, lounge_id, study_id = await _mixed_makes(scenario)
    lounge = scenario.protocol("sonos_lounge")
    await scenario.play(lounge_id)
    join = lounge_airplay.set_members

    async def _paused_on_the_device_while_it_joins(
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        await scenario.report(lounge, playback_state=PlaybackState.PAUSED)
        await join(player_ids_to_add, player_ids_to_remove)

    lounge_airplay.set_members = _paused_on_the_device_while_it_joins  # type: ignore[method-assign]

    await scenario.mass.players.cmd_set_members(lounge_id, player_ids_to_add=[study_id])
    await scenario.idle()

    assert _grouping_commands(lounge_airplay) == [("set_members", ["airplay_study"], None)]
    assert _active_output(scenario, lounge_id) == "airplay_lounge"
    assert not any(command[0] in ("play_media", "play") for command in lounge_airplay.commands)
    assert _state(scenario, study_id).synced_to == lounge_id
    assert _state(scenario, lounge_id).playback_state != PlaybackState.PLAYING


async def _sonos_with_airplay(
    scenario: Scenario,
) -> tuple[FakeProtocol, FakeProtocol, tuple[str, str, str, str]]:
    """
    Attach Sonos Kitchen and Office with an AirPlay receiver, Sonos Den without one, and Study.

    Study is a WiiM speaker that only groups over AirPlay. Returns the Sonos and the AirPlay
    protocol of Kitchen and the ids of Kitchen, Office, Den and Study.
    """
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    wiim = await scenario.add_provider("wiim")
    airplay = await scenario.add_provider("airplay")
    ids = ["airplay_kitchen", "airplay_office", "airplay_study"]
    kitchen_airplay, office_airplay, study_airplay = (
        airplay.protocol(
            protocol_id,
            name,
            role="audio",
            identifiers=_device(number),
            supported_features=set(GROUPING),
            can_group_with={other for other in ids if other != protocol_id},
        )
        for protocol_id, name, number in zip(
            ids, ("Kitchen", "Office", "Study"), (10, 11, 13), strict=True
        )
    )
    study = wiim.protocol("wiim_study", "Study", identifiers=_device(13))
    for protocol in (kitchen_airplay, office_airplay, study, study_airplay):
        await scenario.register(protocol)
    await scenario.idle()
    player_ids = (
        _player_id(scenario, kitchen),
        _player_id(scenario, office),
        _player_id(scenario, den),
        _player_id(scenario, study),
    )
    return kitchen, kitchen_airplay, player_ids


@pytest.mark.parametrize("study_first", [False, True])
async def test_members_join_the_audio_protocol_the_group_needs_in_any_order(
    scenario: Scenario, study_first: bool
) -> None:
    """
    A speaker that could group natively joins the audio protocol its group needs.

    Study only has AirPlay, so Kitchen's group goes over AirPlay. Office, a Sonos speaker like
    Kitchen with an AirPlay receiver, joins over AirPlay too, asked before or after Study.
    """
    kitchen, kitchen_airplay, (kitchen_id, office_id, _, study_id) = await _sonos_with_airplay(
        scenario
    )
    members = [study_id, office_id] if study_first else [office_id, study_id]

    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=members)
    await scenario.idle()

    assert _grouping_commands(kitchen_airplay) == [
        ("set_members", ["airplay_study", "airplay_office"], None)
    ]
    assert _grouping_commands(kitchen) == []
    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _state(scenario, study_id).synced_to == kitchen_id
    assert _active_output(scenario, office_id) == "airplay_office"
    assert _active_output(scenario, kitchen_id) == "airplay_kitchen"


async def test_a_member_without_the_groups_audio_protocol_joins_natively_beside_it(
    scenario: Scenario,
) -> None:
    """
    A speaker without the audio protocol its group needs groups natively with the leader.

    Den has no AirPlay receiver: it joins Kitchen's own protocol, while Office and Study join
    Kitchen's AirPlay receiver.
    """
    kitchen, kitchen_airplay, (kitchen_id, office_id, den_id, study_id) = await _sonos_with_airplay(
        scenario
    )

    await scenario.mass.players.cmd_set_members(
        kitchen_id, player_ids_to_add=[den_id, office_id, study_id]
    )
    await scenario.idle()

    assert _grouping_commands(kitchen_airplay) == [
        ("set_members", ["airplay_study", "airplay_office"], None)
    ]
    assert _grouping_commands(kitchen) == [("set_members", ["sonos_den"], None)]
    assert _state(scenario, den_id).synced_to == kitchen_id
    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _active_output(scenario, office_id) == "airplay_office"


async def test_members_that_all_group_natively_stay_on_the_leaders_own_protocol(
    scenario: Scenario,
) -> None:
    """
    Speakers that all group natively with the leader do so, also when they have AirPlay.

    No member needs AirPlay, so Office joins Kitchen's own protocol with Den.
    """
    kitchen, kitchen_airplay, (kitchen_id, office_id, den_id, _) = await _sonos_with_airplay(
        scenario
    )

    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, den_id])
    await scenario.idle()

    assert _grouping_commands(kitchen) == [("set_members", ["sonos_office", "sonos_den"], None)]
    assert _grouping_commands(kitchen_airplay) == []
    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _active_output(scenario, office_id) != "airplay_office"


async def test_a_sync_group_plays_its_speakers_over_the_protocol_one_of_them_needs(
    scenario: Scenario,
) -> None:
    """
    A sync group that starts takes its Sonos speakers on the Sendspin its other speaker needs.

    Kitchen and Office are Sonos speakers with a Sendspin bridge on their AirPlay receiver,
    Patio only has Sendspin. Downstairs plays them all over Kitchen's Sendspin bridge, and
    Kitchen's own protocol groups nobody.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    airplay = await scenario.add_provider("airplay")
    sendspin = await scenario.add_provider("sendspin")
    protocols: list[FakeProtocol] = []
    for name, number in (("Kitchen", 10), ("Office", 11)):
        receiver = f"airplay_{name.lower()}"
        protocols.append(
            airplay.protocol(receiver, name, role="audio", identifiers=_device(number))
        )
        protocols.append(
            sendspin.protocol(
                f"sendspin_bridge_{name.lower()}",
                name,
                role="audio",
                underlying_protocol_id=receiver,
                supported_features=set(GROUPING),
                can_group_with={sendspin.instance_id},
            )
        )
    patio = sendspin.protocol(
        "sendspin_patio",
        "Patio",
        identifiers=_device(14),
        supported_features=set(GROUPING),
        can_group_with={sendspin.instance_id},
    )
    for protocol in (*protocols, patio):
        await scenario.register(protocol)
    await scenario.idle()
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    patio_id = _player_id(scenario, patio)
    group_id = await _sync_group(scenario, kitchen_id, office_id, patio_id)
    # known before the group forms
    assert _next_group(scenario, kitchen_id, office_id, patio_id) == (
        "sendspin_bridge_kitchen",
        ["sendspin_patio", "sendspin_bridge_office"],
    )

    await scenario.play(group_id)
    await scenario.idle()

    kitchen_bridge = scenario.protocol("sendspin_bridge_kitchen")
    assert _grouping_commands(kitchen_bridge) == [
        ("set_members", ["sendspin_patio", "sendspin_bridge_office"], None)
    ]
    assert _grouping_commands(kitchen) == []
    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _state(scenario, patio_id).synced_to == kitchen_id
    assert _active_output(scenario, office_id) == "sendspin_bridge_office"
    assert _active_output(scenario, kitchen_id) == "sendspin_bridge_kitchen"
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def _receivers(scenario: Scenario, *bridged: str) -> tuple[str, str, str]:
    """
    Attach AirPlay receivers to Living Room and the Sonos speakers Kitchen and Office.

    Living Room can not group natively with the Sonos speakers.

    :param bridged: The names of the players with a Sendspin bridge on their AirPlay receiver.
    :return: The player ids of Living Room, Kitchen and Office.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    musiccast = await scenario.add_provider("musiccast")
    airplay = await scenario.add_provider("airplay")
    sendspin = await scenario.add_provider("sendspin")
    living_room = musiccast.protocol(
        "musiccast_living_room", "Living Room", role="control", identifiers=_device(20)
    )
    names = (("Living Room", 20), ("Kitchen", 10), ("Office", 11))
    receivers = [f"airplay_{name.lower().replace(' ', '_')}" for name, _ in names]
    protocols: list[FakeProtocol] = [living_room]
    for (name, number), protocol_id in zip(names, receivers, strict=True):
        protocols.append(
            airplay.protocol(
                protocol_id,
                name,
                role="audio",
                identifiers=_device(number),
                supported_features=set(GROUPING),
                can_group_with={other for other in receivers if other != protocol_id},
            )
        )
        if name in bridged:
            protocols.append(
                sendspin.protocol(
                    protocol_id.replace("airplay_", "sendspin_bridge_"),
                    name,
                    role="audio",
                    underlying_protocol_id=protocol_id,
                    supported_features=set(GROUPING),
                    can_group_with={sendspin.instance_id},
                )
            )
    for protocol in protocols:
        await scenario.register(protocol)
    await scenario.idle()
    return (
        _player_id(scenario, living_room),
        _player_id(scenario, kitchen),
        _player_id(scenario, office),
    )


@pytest.mark.parametrize("prefers_bridge", [False, True])
async def test_a_sync_group_plays_over_the_output_its_leader_prefers(
    scenario: Scenario, prefers_bridge: bool
) -> None:
    """
    A sync group led by a speaker that prefers its Sendspin bridge plays over Sendspin.

    Living Room, Kitchen and Office all have an AirPlay receiver with a Sendspin bridge on it,
    and Living Room can not group natively with the two Sonos speakers. Living Room leads
    Downstairs: over its Sendspin bridge when that is its preferred output, else over AirPlay,
    the first output by protocol priority.
    """
    living_room_id, kitchen_id, office_id = await _receivers(
        scenario, "Living Room", "Kitchen", "Office"
    )
    if prefers_bridge:
        await scenario.configure_player(
            living_room_id, preferred_output_protocol="sendspin_bridge_living_room"
        )
    group_protocol, kitchen_output, office_output = (
        ("sendspin_bridge_living_room", "sendspin_bridge_kitchen", "sendspin_bridge_office")
        if prefers_bridge
        else ("airplay_living_room", "airplay_kitchen", "airplay_office")
    )
    group_id = await _sync_group(scenario, living_room_id, kitchen_id, office_id)
    assert _next_group(scenario, living_room_id, kitchen_id, office_id) == (
        group_protocol,
        [kitchen_output, office_output],
    )

    await scenario.play(group_id)
    await scenario.idle()

    assert _grouping_commands(scenario.protocol(group_protocol)) == [
        ("set_members", [kitchen_output, office_output], None)
    ]
    assert _state(scenario, kitchen_id).synced_to == living_room_id
    assert _active_output(scenario, kitchen_id) == kitchen_output
    assert _active_output(scenario, office_id) == office_output
    assert _active_output(scenario, living_room_id) == group_protocol
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def test_a_group_on_its_leaders_preferred_output_moves_along_for_a_speaker_without_it(
    scenario: Scenario,
) -> None:
    """
    A speaker added later without the leader's preferred output moves the whole group.

    Living Room prefers its Sendspin bridge and plays nothing. Kitchen, which has a bridge too,
    joins it there. Office has no bridge: added next, it moves the group to AirPlay, and Kitchen
    follows onto its AirPlay receiver.
    """
    living_room_id, kitchen_id, office_id = await _receivers(scenario, "Living Room", "Kitchen")
    await scenario.configure_player(
        living_room_id, preferred_output_protocol="sendspin_bridge_living_room"
    )
    await scenario.mass.players.cmd_set_members(living_room_id, player_ids_to_add=[kitchen_id])
    await scenario.idle()
    assert _active_output(scenario, kitchen_id) == "sendspin_bridge_kitchen"

    await scenario.mass.players.cmd_set_members(living_room_id, player_ids_to_add=[office_id])
    await scenario.idle()

    assert _grouping_commands(scenario.protocol("airplay_living_room")) == [
        ("set_members", ["airplay_office", "airplay_kitchen"], None)
    ]
    assert scenario.protocol("sendspin_bridge_living_room").group_members == []
    assert _active_output(scenario, living_room_id) == "airplay_living_room"
    assert _active_output(scenario, kitchen_id) == "airplay_kitchen"
    assert _active_output(scenario, office_id) == "airplay_office"

    await scenario.play(living_room_id)
    assert _active_output(scenario, living_room_id) == "airplay_living_room"
    assert _state(scenario, living_room_id).group_members == [
        living_room_id,
        office_id,
        kitchen_id,
    ]


async def test_what_players_would_play_through_as_a_group_is_told_without_grouping_them(
    scenario: Scenario,
) -> None:
    """
    Players that would group tell the protocols a join then puts them on.

    A player without another one plays by itself.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)

    assert _next_group(scenario, kitchen_id, office_id) == ("sonos_kitchen", ["sonos_office"])
    assert _next_group(scenario, kitchen_id) == ("sonos_kitchen", [])
    assert _grouping_timeline(scenario) == []

    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id])
    await scenario.idle()
    assert _grouping_timeline(scenario) == [
        ("sonos_kitchen", ("set_members", ["sonos_office"], None))
    ]


async def test_a_member_is_controlled_through_its_leader_and_leaves_on_its_own_access(
    scenario: Scenario,
) -> None:
    """
    A pause, resume or stop on a member reaches its leader and needs access to the leader too.

    Leaving the group needs access to the member only.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id])
    await scenario.idle()
    await scenario.play(kitchen_id)
    office.commands.clear()
    players = scenario.mass.players

    # resume follows pause before the queue's pause timeout stops a paused player
    for command, reaches_leader, state in (
        (players.cmd_pause, "pause", PlaybackState.PAUSED),
        (players.cmd_resume, "play_media", PlaybackState.PLAYING),
        (players.cmd_stop, "stop", PlaybackState.IDLE),
    ):
        sent = len(kitchen.commands)
        with as_user([office_id]), pytest.raises(InsufficientPermissions):
            await command(office_id)
        await scenario.settle()
        assert kitchen.commands[sent:] == []

        with as_user([office_id, kitchen_id]):
            await command(office_id)
        await scenario.settle()
        assert [received[0] for received in kitchen.commands[sent:]] == [reaches_leader]
        assert _state(scenario, kitchen_id).playback_state == state
        assert _state(scenario, office_id).synced_to == kitchen_id
    await scenario.idle()
    assert office.commands == []

    with as_user([office_id]):
        await players.cmd_ungroup(office_id)
    await scenario.idle()
    assert _grouping_commands(kitchen)[-1] == ("set_members", None, ["sonos_office"])
    assert _state(scenario, office_id).synced_to is None


async def test_powering_off_a_member_takes_it_out_of_its_group(scenario: Scenario) -> None:
    """A member that is powered off leaves its group; the leader keeps the others."""
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, den_id])
    await scenario.idle()

    await scenario.mass.players.cmd_power(office_id, False)
    await scenario.idle()

    assert _grouping_commands(kitchen)[-1] == ("set_members", None, ["sonos_office"])
    assert _state(scenario, kitchen_id).group_members == [kitchen_id, den_id]


async def test_a_member_that_goes_offline_is_let_go_by_its_leader(scenario: Scenario) -> None:
    """A member whose device drops off the network is removed from its leader's group."""
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, den_id])
    await scenario.idle()

    await scenario.report(office, available=False)
    await scenario.idle()

    assert _grouping_commands(kitchen)[-1] == ("set_members", None, ["sonos_office"])
    assert _state(scenario, kitchen_id).group_members == [kitchen_id, den_id]


@pytest.mark.parametrize(("group_role", "follows_group"), [("native", True), ("virtual", False)])
async def test_a_member_of_a_speaker_group_of_its_own_shows_what_the_group_plays(
    scenario: Scenario, group_role: Role, follows_group: bool
) -> None:
    """
    A member that only plays through a speaker group of its own shows what that group plays.

    Den has a Cast and a DLNA receiver and no protocol of its own. The Cast group Downstairs
    plays and pauses on Den's Cast receiver: Den shows the state and position of Downstairs. A
    group Music Assistant forms of the same member leaves Den with its own state.
    """
    chromecast = await scenario.add_provider("chromecast")
    dlna = await scenario.add_provider("dlna")
    den_cast = chromecast.protocol("cast_den", "Den", role="audio", identifiers=_device(50))
    den_dlna = dlna.protocol("dlna_den", "Den", role="audio", identifiers=_device(50))
    downstairs = chromecast.protocol(
        "cast_downstairs", "Downstairs", role=group_role, type=PlayerType.GROUP, powered=True
    )
    for protocol in (den_cast, den_dlna, downstairs):
        await scenario.register(protocol)
    await scenario.idle()
    den_id = scenario.single_player(den_cast, den_dlna).player_id
    group_id = _player_id(scenario, downstairs)
    # a device group names its members by their protocol, a virtual group by their player
    members = ["cast_den"] if group_role == "native" else [den_id]
    await scenario.report(downstairs, group_members=members, static_group_members=members)

    for group_state in (PlaybackState.PLAYING, PlaybackState.PAUSED):
        position_at = scenario.wall_time()
        await scenario.report(
            downstairs,
            playback_state=group_state,
            elapsed_time=12,
            elapsed_time_last_updated=position_at,
        )
        await scenario.idle()

        den = _state(scenario, den_id)
        assert den.active_group == group_id
        if follows_group:
            assert (den.playback_state, den.elapsed_time) == (group_state, 12)
            assert den.elapsed_time_last_updated == position_at
        else:
            assert (den.playback_state, den.elapsed_time) == (PlaybackState.IDLE, None)
        sent = scenario.player_as_sent(den_id)
        assert sent is not None
        assert sent.active_source == group_id


def _next_group(
    scenario: Scenario, leader_id: str, *member_ids: str
) -> tuple[str | None, list[str]]:
    """Return the ids of the protocols a leader and its members would play through as a group."""
    leader = scenario.mass.players.get_player(leader_id)
    assert leader is not None
    protocol, joining = scenario.mass.players.get_next_group_protocols(leader, member_ids)
    return protocol.protocol_id if protocol else None, [x.protocol_id for x in joining]


async def _sync_group(scenario: Scenario, *member_ids: str) -> str:
    """Create a dynamic sync group of the given players and return its id."""
    group = await scenario.mass.players.create_group_player(
        "sync_group", "Downstairs", list(member_ids), dynamic=True
    )
    await scenario.idle()
    return group.player_id


async def _stop(scenario: Scenario, player_id: str, *, idle: bool = True) -> None:
    """
    Stop what a player plays, letting the clock run for the stop to settle.

    :param player_id: The player to stop.
    :param idle: Whether the server has nothing left to do afterwards; False while a player
        still starts up, which ends on a timer of the server.
    """
    stop = await scenario.command(scenario.mass.players.cmd_stop(player_id))
    await scenario.advance(10)
    await stop
    if idle:
        await scenario.idle()


def _report_releases_late(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, leader: FakeProtocol, interval: float
) -> None:
    """
    Let a leader report the members it lets go of one by one, after the command returned.

    :param leader: The leader.
    :param interval: Seconds before each report.
    """
    set_members = leader.set_members

    async def _set_members(
        player_ids_to_add: list[str] | None = None, player_ids_to_remove: list[str] | None = None
    ) -> None:
        for number, member_id in enumerate(player_ids_to_remove or [], start=1):
            scenario.mass.loop.call_later(
                number * interval,
                lambda x: leader._report_members(leader.group_members, [x]),
                member_id,
            )
        if player_ids_to_add:
            await set_members(player_ids_to_add)

    monkeypatch.setattr(leader, "set_members", _set_members)


async def _switch_off(scenario: Scenario, speaker: FakeProtocol) -> FakePowerControl:
    """
    Put a speaker on a smart plug that cuts its power, and switch the plug off.

    That takes its device off the network. Its player then shows as available and powered
    off, and its power counts as cut. The speaker needs STARTUP_TIME to start up, as any
    player does unless the user sets another time.

    :param speaker: The speaker, which is registered.
    :return: The plug.
    """
    plug = await scenario.add_power_control(
        f"switch.{speaker.protocol_id}_plug", f"{speaker.protocol_id} plug", powered=True
    )
    player_id = _player_id(scenario, speaker)
    await scenario.configure_player(player_id, power_control=plug.control_id)
    # this setting is offered once the plug is the power control of the player
    await scenario.configure_player(player_id, power_control_cuts_power=True)
    await scenario.switch(plug, False)
    await scenario.unregister(speaker)
    await scenario.advance(EXTERNAL_POWER_OFF_STOP_DELAY)
    await scenario.idle()
    return plug


async def _come_back(scenario: Scenario, speaker: FakeProtocol) -> None:
    """
    Let the device of a speaker that was switched on come back on the network.

    The rest of the start-up time of its player passes with it.
    """
    await scenario.register(speaker)
    await _start_up(scenario, _player_id(scenario, speaker))


async def _start_up(scenario: Scenario, player_id: str) -> None:
    """Let the rest of the start-up time of a player pass."""
    player = scenario.mass.players.get_player(player_id)
    assert player is not None
    if (ends_at := player.startup_ends_at) is not None:
        await scenario.advance(ends_at - scenario.mass.loop.time())
    # also lets what the end of the start-up time started run
    await scenario.advance(1)


async def _load_music(scenario: Scenario) -> None:
    """Load the music provider a play request plays from, as Scenario.play() does."""
    if scenario.mass.get_provider(MUSIC_PROVIDER) is None:
        await scenario.mass.config._create_provider_instance(MUSIC_PROVIDER, {})
        await scenario.settle()


async def _group(
    scenario: Scenario, group_type: str, *member_ids: str, dynamic: bool = True
) -> str:
    """
    Create the group Downstairs of the given players and return its id.

    :param group_type: ``"sync_group"`` or ``"universal_group"``.
    :param dynamic: Whether its members can change; else it has a fixed member list.
    """
    if scenario.mass.get_provider(group_type) is None:
        await scenario.mass.config._create_provider_instance(group_type, {})
    group = await scenario.mass.players.create_group_player(
        group_type, "Downstairs", list(member_ids), dynamic=dynamic
    )
    await scenario.idle()
    return group.player_id


async def test_a_sync_group_groups_its_members_on_a_leader_when_it_plays(
    scenario: Scenario,
) -> None:
    """
    A sync group that starts playing groups its members on one of them, its leader.

    The leader plays the group's queue and the other members follow it.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    group_id = await _sync_group(scenario, kitchen_id, office_id)

    await scenario.play(group_id)
    await scenario.idle()

    assert _grouping_commands(kitchen) == [("set_members", ["sonos_office"], None)]
    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _state(scenario, kitchen_id).active_group == group_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    # a client sees both members play the queue of the group, by the id of the group
    for member_id in (kitchen_id, office_id):
        sent = scenario.player_as_sent(member_id)
        assert sent is not None
        assert sent.active_source == group_id
    await _stop(scenario, group_id)


async def _receiver_on_its_tv(scenario: Scenario, *, listed: bool) -> tuple[str, str, str]:
    """Attach a receiver on its TV input, Kitchen and an empty group; return their three ids."""
    hass = await scenario.add_provider("hass_players")
    airplay = await scenario.add_provider("airplay")
    receiver = hass.protocol(
        "hass_receiver",
        "Receiver",
        identifiers=_device(50),
        # a receiver can also play an input it does not list, such as its TV ARC input
        source_list=[PlayerSource(id="tv", name="TV", is_input=True)] if listed else [],
        active_source="tv",
        playback_state=PlaybackState.PLAYING,
    )
    kitchen = airplay.protocol(
        "airplay_kitchen",
        "Kitchen",
        identifiers=_device(51),
        supported_features=set(GROUPING),
        can_group_with={"airplay_receiver"},
    )
    protocols = [
        receiver,
        airplay.protocol(
            "airplay_receiver",
            "Receiver",
            role="audio",
            identifiers=_device(50),
            supported_features=set(GROUPING),
            can_group_with={"airplay_kitchen"},
        ),
        kitchen,
    ]
    for protocol in protocols:
        await scenario.register(protocol)
    await scenario.idle()
    receiver_id = _player_id(scenario, receiver)
    assert _state(scenario, receiver_id).can_group_with == set()
    return receiver_id, _player_id(scenario, kitchen), await _sync_group(scenario)


@pytest.mark.parametrize("listed", [True, False], ids=["listed_input", "hidden_input"])
async def test_an_empty_sync_group_takes_a_receiver_on_its_tv_input_and_plays_on_it(
    scenario: Scenario, listed: bool
) -> None:
    """
    An empty sync group takes a receiver that plays its TV input, which then leads the group.

    It joins the group although its TV input keeps its AirPlay protocol out of what it can
    group with, and the group plays on it.

    :param listed: Whether the receiver lists the TV input among its sources.
    """
    receiver_id, _, group_id = await _receiver_on_its_tv(scenario, listed=listed)

    await scenario.mass.players.cmd_set_members(group_id, player_ids_to_add=[receiver_id])
    await scenario.idle()
    assert _state(scenario, group_id).group_members == [receiver_id]
    scenario.timeline.clear()
    await scenario.play(group_id)
    await scenario.idle()

    assert _sent(scenario) == [("hass_receiver", "play_media")]
    assert _state(scenario, receiver_id).active_group == group_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


@pytest.mark.parametrize("at_once", [False, True], ids=["one_by_one", "at_once"])
@pytest.mark.parametrize("listed", [True, False], ids=["listed_input", "hidden_input"])
async def test_a_sync_group_takes_a_receiver_on_its_tv_input_and_another_speaker(
    scenario: Scenario, listed: bool, at_once: bool
) -> None:
    """
    A sync group takes a receiver that plays its TV input and Kitchen, before it plays.

    On play, a receiver on an input it lists is left to that input, and Kitchen plays the
    queue of the group alone. A receiver on an input it does not list leads: the group stops
    the input and plays on both, Kitchen through the AirPlay protocol of the receiver.

    :param listed: Whether the receiver lists the TV input among its sources.
    :param at_once: Whether both join in one command, the receiver first, or one by one.
    """
    receiver_id, kitchen_id, group_id = await _receiver_on_its_tv(scenario, listed=listed)
    players = scenario.mass.players

    if at_once:
        await players.cmd_set_members(group_id, player_ids_to_add=[receiver_id, kitchen_id])
    else:
        await players.cmd_set_members(group_id, player_ids_to_add=[receiver_id])
        await scenario.idle()
        await players.cmd_set_members(group_id, player_ids_to_add=[kitchen_id])
    await scenario.idle()
    assert _state(scenario, group_id).group_members == [receiver_id, kitchen_id]
    scenario.timeline.clear()
    await scenario.play(group_id)
    await scenario.idle()

    if listed:
        assert _sent(scenario) == [("airplay_kitchen", "play_media")]
        assert _state(scenario, group_id).group_members == [kitchen_id]
        assert _state(scenario, receiver_id).active_group is None
        assert _state(scenario, receiver_id).active_source == "tv"
    else:
        assert _sent(scenario) == [
            ("hass_receiver", "stop"),
            ("airplay_receiver", "set_members"),
            ("airplay_receiver", "play_media"),
        ]
        assert _state(scenario, group_id).group_members == [receiver_id, kitchen_id]
        assert _state(scenario, kitchen_id).synced_to == receiver_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def test_a_sync_group_that_plays_the_tv_input_of_its_receiver_refuses_another_speaker(
    scenario: Scenario,
) -> None:
    """
    A sync group that plays the TV input of its receiver neither offers nor keeps Kitchen.

    Kitchen could only play along through the AirPlay protocol of the receiver, which its TV
    input keeps out of what it can group with.
    """
    receiver_id, kitchen_id, group_id = await _receiver_on_its_tv(scenario, listed=True)
    receiver = scenario.protocol("hass_receiver")
    receiver.supported_features.add(PlayerFeature.SELECT_SOURCE)
    # the receiver joins at rest, and the group switches it to its TV
    await scenario.report(receiver, active_source=None, playback_state=PlaybackState.IDLE)
    await scenario.idle()
    players = scenario.mass.players
    await players.cmd_set_members(group_id, player_ids_to_add=[receiver_id])
    await scenario.idle()
    await players.select_source(group_id, "tv")
    await scenario.report(receiver, playback_state=PlaybackState.PLAYING)
    await scenario.idle()
    assert _state(scenario, group_id).active_source == "tv"
    scenario.timeline.clear()
    scenario.expect_log("can not be grouped with")

    await players.cmd_set_members(group_id, player_ids_to_add=[kitchen_id])
    await scenario.idle()

    assert kitchen_id not in _state(scenario, group_id).can_group_with
    assert _sent(scenario) == []
    await _stop(scenario, group_id)
    # a stopped group shows the members it keeps
    assert _state(scenario, group_id).group_members == [receiver_id]


async def test_a_playing_sync_group_streams_with_the_dsp_config_of_its_leader(
    scenario: Scenario,
) -> None:
    """The DSP config a change of a sync group is checked against is the one its stream reads."""
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    group_id = await _sync_group(scenario, kitchen_id, office_id)

    await scenario.play(group_id)
    await scenario.idle()

    stream_protocol = scenario.mass.players.get_output_protocol(group_id)
    assert stream_protocol is not None
    assert scenario.mass.streams.audio.resolve_player_dsp_config_id(stream_protocol) == kitchen_id
    assert scenario.mass.config.get_player_dsp_config_id(group_id) == kitchen_id
    assert scenario.mass.config.get_player_dsp_config_id(kitchen_id) == kitchen_id
    assert scenario.mass.config.get_player_dsp_config_id(office_id) == office_id
    await _stop(scenario, group_id)


async def test_a_member_added_to_a_playing_sync_group_joins_its_leader(
    scenario: Scenario,
) -> None:
    """A player added to a sync group that plays joins the group's leader right away."""
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    group_id = await _sync_group(scenario, kitchen_id, office_id)
    await scenario.play(group_id)
    await scenario.idle()

    await scenario.mass.players.cmd_set_members(group_id, player_ids_to_add=[den_id])
    await scenario.idle()

    assert _grouping_commands(kitchen)[-1] == ("set_members", ["sonos_den"], None)
    assert den_id in _state(scenario, group_id).group_members
    await _stop(scenario, group_id)


async def test_a_member_change_on_a_sync_groups_leader_goes_to_the_group(
    scenario: Scenario,
) -> None:
    """
    Adding a player to the leader of a playing sync group adds it to the group itself.

    The group decides who joins, so the player becomes a member of the group, which joins it
    to the leader.
    """
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    group_id = await _sync_group(scenario, kitchen_id, office_id)
    await scenario.play(group_id)
    await scenario.idle()

    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[den_id])
    await scenario.idle()

    assert _grouping_commands(kitchen)[-1] == ("set_members", ["sonos_den"], None)
    assert den_id in _state(scenario, group_id).group_members
    await _stop(scenario, group_id)


async def test_ungrouping_a_member_of_a_playing_sync_group_takes_only_that_member_out(
    scenario: Scenario,
) -> None:
    """A member of a playing sync group that is ungrouped leaves it; the group plays on."""
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    group_id = await _sync_group(scenario, kitchen_id, office_id, den_id)
    await scenario.play(group_id)
    await scenario.idle()

    await scenario.mass.players.cmd_ungroup(den_id)
    await scenario.idle()
    # the leader reports on, as at a change of volume
    await scenario.report(kitchen, volume_level=30)
    await scenario.advance(5)
    await scenario.idle()

    assert _grouping_commands(kitchen)[-1] == ("set_members", None, ["sonos_den"])
    assert den_id not in _state(scenario, group_id).group_members
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def test_an_airplay_speaker_gives_up_its_own_group_before_it_joins_another(
    scenario: Scenario,
) -> None:
    """
    A speaker whose members ride its own stream lets them go before it joins another leader.

    Its members would be silent once it follows the other leader, so its group is dissolved
    first.
    """
    airplay = await scenario.add_provider("airplay")
    ids = ["airplay_hall", "airplay_attic", "airplay_porch"]
    hall, attic, porch = (
        airplay.protocol(
            protocol_id,
            protocol_id.removeprefix("airplay_").title(),
            identifiers=_device(number),
            supported_features=set(GROUPING),
            can_group_with={other for other in ids if other != protocol_id},
            native_grouping_requires_own_stream=True,
        )
        for number, protocol_id in enumerate(ids, start=50)
    )
    for speaker in (hall, attic, porch):
        await scenario.register(speaker)
    await scenario.idle()
    hall_id, attic_id = _player_id(scenario, hall), _player_id(scenario, attic)
    porch_id = _player_id(scenario, porch)
    await scenario.mass.players.cmd_set_members(attic_id, player_ids_to_add=[porch_id])
    await scenario.idle()

    await scenario.mass.players.cmd_set_members(hall_id, player_ids_to_add=[attic_id])
    await scenario.idle()

    assert _grouping_timeline(scenario)[-2:] == [
        ("airplay_attic", ("set_members", None, ["airplay_porch"])),
        ("airplay_hall", ("set_members", ["airplay_attic"], None)),
    ]
    assert _grouping_commands(hall) == [("set_members", ["airplay_attic"], None)]
    assert _state(scenario, porch_id).synced_to is None
    assert _state(scenario, attic_id).synced_to == hall_id


async def test_members_on_the_leaders_own_stream_follow_it_onto_airplay(
    scenario: Scenario,
) -> None:
    """
    Members that play from their leader's own stream follow it onto AirPlay, or leave its group.

    Kitchen plays with Office and Den on HEOS, which can not pass AirPlay on to its members.
    The user adds Office again and Patio, which only has AirPlay: Office follows over its AirPlay
    receiver in the same call, Den has none and leaves the group with a warning.
    """
    heos = await scenario.add_provider("heos")
    airplay = await scenario.add_provider("airplay")
    ids = ["heos_kitchen", "heos_office", "heos_den"]
    kitchen, office, den = (
        heos.protocol(
            protocol_id,
            protocol_id.removeprefix("heos_").title(),
            identifiers=_device(number),
            supported_features=set(GROUPING),
            can_group_with={other for other in ids if other != protocol_id},
            native_grouping_requires_own_stream=True,
        )
        for number, protocol_id in enumerate(ids, start=70)
    )
    kitchen_airplay = airplay.protocol(
        "airplay_kitchen",
        "Kitchen",
        role="audio",
        identifiers=_device(70),
        supported_features=set(GROUPING),
        can_group_with={"airplay_office", "airplay_patio"},
    )
    office_airplay = airplay.protocol(
        "airplay_office", "Office", role="audio", identifiers=_device(71)
    )
    patio = airplay.protocol("airplay_patio", "Patio", identifiers=_device(73))
    for protocol in (kitchen, office, den, kitchen_airplay, office_airplay, patio):
        await scenario.register(protocol)
    await scenario.idle()
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    den_id, patio_id = _player_id(scenario, den), _player_id(scenario, patio)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, den_id])
    await scenario.idle()
    await scenario.play(kitchen_id)
    assert _state(scenario, office_id).synced_to == kitchen_id
    scenario.expect_log("Cannot group Den with Kitchen")

    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, patio_id])
    await scenario.idle()

    assert _grouping_commands(kitchen_airplay) == [
        ("set_members", ["airplay_patio", "airplay_office"], None)
    ]
    assert _grouping_commands(kitchen)[-1] == ("set_members", None, ["heos_office", "heos_den"])
    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _state(scenario, patio_id).synced_to == kitchen_id
    assert _state(scenario, den_id).synced_to is None
    assert _active_output(scenario, office_id) == "airplay_office"
    assert _active_output(scenario, kitchen_id) == "airplay_kitchen"
    assert _state(scenario, kitchen_id).playback_state == PlaybackState.PLAYING


async def test_native_members_with_airplay_follow_their_leader_onto_it(
    scenario: Scenario,
) -> None:
    """
    Native members that have AirPlay follow their leader onto it; the others stay native.

    Kitchen plays with Office and Den on Sonos. The user adds Study, which only has AirPlay:
    Office follows over its AirPlay receiver in the same call and leaves the Sonos group, Den
    has no AirPlay receiver and stays in it.
    """
    kitchen, kitchen_airplay, (kitchen_id, office_id, den_id, study_id) = await _sonos_with_airplay(
        scenario
    )
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, den_id])
    await scenario.idle()
    await scenario.play(kitchen_id)
    assert _state(scenario, office_id).synced_to == kitchen_id

    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[study_id])
    await scenario.idle()

    assert _grouping_commands(kitchen_airplay) == [
        ("set_members", ["airplay_study", "airplay_office"], None)
    ]
    assert _grouping_commands(kitchen)[-1] == ("set_members", None, ["sonos_office"])
    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _state(scenario, den_id).synced_to == kitchen_id
    assert _state(scenario, study_id).synced_to == kitchen_id
    assert _active_output(scenario, office_id) == "airplay_office"
    assert _active_output(scenario, kitchen_id) == "airplay_kitchen"
    assert _state(scenario, kitchen_id).playback_state == PlaybackState.PLAYING


async def test_a_native_member_removed_in_the_same_call_does_not_follow_onto_airplay(
    scenario: Scenario,
) -> None:
    """
    A native member that the call removes leaves the group instead of following onto AirPlay.

    Kitchen plays with Office and Den on Sonos. One call adds Study, which only has AirPlay, and
    removes Office: Kitchen's AirPlay receiver takes Study only, and Office leaves the group.
    """
    kitchen, kitchen_airplay, (kitchen_id, office_id, den_id, study_id) = await _sonos_with_airplay(
        scenario
    )
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, den_id])
    await scenario.idle()
    await scenario.play(kitchen_id)

    await scenario.mass.players.cmd_set_members(
        kitchen_id, player_ids_to_add=[study_id], player_ids_to_remove=[office_id]
    )
    await scenario.idle()

    assert _grouping_commands(kitchen_airplay) == [("set_members", ["airplay_study"], None)]
    assert _grouping_commands(kitchen)[-1] == ("set_members", None, ["sonos_office"])
    assert _state(scenario, office_id).synced_to is None
    assert _active_output(scenario, office_id) != "airplay_office"
    assert _state(scenario, den_id).synced_to == kitchen_id
    assert _state(scenario, study_id).synced_to == kitchen_id


async def test_a_protocol_switch_that_would_silence_a_member_is_refused(
    scenario: Scenario,
) -> None:
    """
    A new member that needs another protocol is refused while that would silence a member.

    The leader plays over AirPlay with a member that only has AirPlay; a speaker that only has
    Sendspin would move the group to Sendspin, so it is refused and nothing changes.
    """
    sonos = await scenario.add_provider("sonos")
    wiim = await scenario.add_provider("wiim")
    airplay = await scenario.add_provider("airplay")
    sendspin = await scenario.add_provider("sendspin")
    lounge = sonos.protocol(
        "sonos_lounge", "Lounge", identifiers=_device(60), supported_features=set(GROUPING)
    )
    study = wiim.protocol("wiim_study", "Study", identifiers=_device(61))
    garage = wiim.protocol("wiim_garage", "Garage", identifiers=_device(62))
    lounge_airplay = airplay.protocol(
        "airplay_lounge",
        "Lounge",
        role="audio",
        identifiers=_device(60),
        supported_features=set(GROUPING),
        can_group_with={"airplay_study"},
    )
    study_airplay = airplay.protocol(
        "airplay_study", "Study", role="audio", identifiers=_device(61)
    )
    lounge_sendspin = sendspin.protocol(
        "sendspin_lounge",
        "Lounge",
        role="audio",
        identifiers=_device(60),
        supported_features=set(GROUPING),
        can_group_with={"sendspin_garage"},
    )
    garage_sendspin = sendspin.protocol(
        "sendspin_garage", "Garage", role="audio", identifiers=_device(62)
    )
    for protocol in (
        lounge,
        lounge_airplay,
        lounge_sendspin,
        study,
        study_airplay,
        garage,
        garage_sendspin,
    ):
        await scenario.register(protocol)
    await scenario.idle()
    lounge_id, study_id = _player_id(scenario, lounge), _player_id(scenario, study)
    garage_id = _player_id(scenario, garage)
    await scenario.mass.players.cmd_set_members(lounge_id, player_ids_to_add=[study_id])
    await scenario.play(lounge_id)

    with pytest.raises(PlayerCommandFailed, match="cannot play over"):
        await scenario.mass.players.cmd_set_members(lounge_id, player_ids_to_add=[garage_id])
    await scenario.idle()

    assert _grouping_commands(lounge_sendspin) == []
    assert _state(scenario, study_id).synced_to == lounge_id
    assert _state(scenario, garage_id).synced_to is None
    assert _active_output(scenario, lounge_id) == "airplay_lounge"
    assert _state(scenario, lounge_id).playback_state == PlaybackState.PLAYING


async def test_an_idle_group_that_moves_to_another_protocol_takes_its_members_along(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """
    A speaker that moves an idle group to another protocol takes the earlier members along.

    Lounge plays nothing and groups Study and Den over AirPlay. Garage only has Sendspin, which
    moves the group there: Study follows onto Sendspin, and Den, without it, leaves the group
    with a warning. Lounge's AirPlay group is empty afterwards.
    """
    sonos = await scenario.add_provider("sonos")
    wiim = await scenario.add_provider("wiim")
    airplay = await scenario.add_provider("airplay")
    sendspin = await scenario.add_provider("sendspin")
    lounge = sonos.protocol(
        "sonos_lounge", "Lounge", identifiers=_device(63), supported_features=set(GROUPING)
    )
    study = wiim.protocol("wiim_study", "Study", identifiers=_device(64))
    den = wiim.protocol("wiim_den", "Den", identifiers=_device(65))
    garage = wiim.protocol("wiim_garage", "Garage", identifiers=_device(66))
    lounge_airplay = airplay.protocol(
        "airplay_lounge",
        "Lounge",
        role="audio",
        identifiers=_device(63),
        supported_features=set(GROUPING),
        can_group_with={"airplay_study", "airplay_den"},
    )
    lounge_sendspin = sendspin.protocol(
        "sendspin_lounge",
        "Lounge",
        role="audio",
        identifiers=_device(63),
        supported_features=set(GROUPING),
        can_group_with={"sendspin_study", "sendspin_garage"},
    )
    for protocol in (
        lounge,
        lounge_airplay,
        lounge_sendspin,
        study,
        airplay.protocol("airplay_study", "Study", role="audio", identifiers=_device(64)),
        sendspin.protocol("sendspin_study", "Study", role="audio", identifiers=_device(64)),
        den,
        airplay.protocol("airplay_den", "Den", role="audio", identifiers=_device(65)),
        garage,
        sendspin.protocol("sendspin_garage", "Garage", role="audio", identifiers=_device(66)),
    ):
        await scenario.register(protocol)
    await scenario.idle()
    lounge_id, study_id = _player_id(scenario, lounge), _player_id(scenario, study)
    den_id, garage_id = _player_id(scenario, den), _player_id(scenario, garage)
    await scenario.mass.players.cmd_set_members(lounge_id, player_ids_to_add=[den_id])
    await scenario.mass.players.cmd_set_members(lounge_id, player_ids_to_add=[study_id])
    await scenario.idle()
    assert _state(scenario, study_id).synced_to == lounge_id
    assert _active_output(scenario, study_id) == "airplay_study"
    scenario.expect_log("which Den does not support")

    with caplog.at_level(logging.WARNING, logger="music_assistant"):
        await scenario.mass.players.cmd_set_members(lounge_id, player_ids_to_add=[garage_id])
        await scenario.idle()

    assert _grouping_commands(lounge_sendspin) == [
        ("set_members", ["sendspin_garage", "sendspin_study"], None)
    ]
    assert _grouping_commands(lounge_airplay)[-1] == (
        "set_members",
        None,
        ["airplay_den", "airplay_study"],
    )
    assert lounge_airplay.group_members == []
    assert _active_output(scenario, lounge_id) == "sendspin_lounge"
    assert _state(scenario, study_id).synced_to == lounge_id
    assert _active_output(scenario, study_id) == "sendspin_study"
    assert _state(scenario, garage_id).synced_to == lounge_id
    assert _state(scenario, den_id).synced_to is None
    assert _active_output(scenario, den_id) is None
    assert "the group plays through the sendspin protocol, which Den does not support" in (
        caplog.text
    )

    await scenario.play(lounge_id)
    assert _active_output(scenario, lounge_id) == "sendspin_lounge"
    assert _state(scenario, lounge_id).group_members == [lounge_id, garage_id, study_id]


async def test_ungrouping_a_member_of_a_fixed_group_ends_the_groups_session(
    scenario: Scenario,
) -> None:
    """
    A member of a group with a fixed member list can not leave it on its own.

    Ungrouping it ends the session of the whole group instead, which releases every member.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    group = await scenario.mass.players.create_group_player(
        "sync_group", "Downstairs", [kitchen_id, office_id], dynamic=False
    )
    group_id = group.player_id
    await scenario.play(group_id)
    await scenario.idle()

    ungroup = await scenario.command(scenario.mass.players.cmd_ungroup(office_id))
    await scenario.advance(10)
    await ungroup
    await scenario.idle()

    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    assert _state(scenario, office_id).synced_to is None
    assert _state(scenario, office_id).active_group is None
    assert _state(scenario, kitchen_id).active_group is None


async def test_a_returning_member_of_a_fixed_group_rejoins_its_leader(
    scenario: Scenario,
) -> None:
    """
    A member of a playing group with a fixed member list that drops off and returns rejoins.

    The leader's device lets the member go while it is away; once it is back, its leader takes
    it again and the group plays on.
    """
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    group = await scenario.mass.players.create_group_player(
        "sync_group", "Downstairs", [kitchen_id, office_id, den_id], dynamic=False
    )
    group_id = group.player_id
    await scenario.play(group_id)
    await scenario.idle()

    await scenario.unregister(office)
    # the leader's device drops the member it lost
    await scenario.report(kitchen, group_members=["sonos_kitchen", "sonos_den"])
    await scenario.idle()
    assert _state(scenario, kitchen_id).group_members == [kitchen_id, den_id]

    await scenario.register(office)
    await scenario.idle()

    assert _grouping_commands(kitchen)[-1] == ("set_members", ["sonos_office"], None)
    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def _fixed_group_without_a_member(
    scenario: Scenario,
) -> tuple[FakeProtocol, FakeProtocol, str]:
    """
    Play a group with a fixed member list whose member Office dropped off and is back.

    :return: The protocols of Kitchen, which leads the group, and Office, and the id of the group.
    """
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    office.supported_features.add(PlayerFeature.SELECT_SOURCE)
    await scenario.report(office, source_list=[PlayerSource(id="line_in", name="Line-in")])
    for speaker in (kitchen, office, den):
        speaker.supported_features.add(PlayerFeature.POWER)
        await scenario.report(speaker, powered=True)
    group = await scenario.mass.players.create_group_player(
        "sync_group",
        "Downstairs",
        [_player_id(scenario, x) for x in (kitchen, office, den)],
        dynamic=False,
    )
    await scenario.play(group.player_id)
    await scenario.idle()
    # the member drops off the network, which its leader's device reports first; once the
    # member is back its group takes it back two seconds later
    await scenario.report(kitchen, group_members=["sonos_kitchen", "sonos_den"])
    await scenario.advance(0.5)
    await scenario.report(office, available=False)
    await scenario.advance(5)
    await scenario.report(office, available=True)
    await scenario.advance(1)
    assert _player_id(scenario, office) not in _state(scenario, group.player_id).group_members
    assert _state(scenario, _player_id(scenario, office)).active_group == group.player_id
    kitchen.commands.clear()
    return kitchen, office, group.player_id


@pytest.mark.parametrize(
    "action", ["play", "select_source", "ungroup", "power_off", "power_off_at_device"]
)
async def test_a_fixed_group_ends_when_a_member_that_dropped_off_is_taken_out(
    scenario: Scenario, action: str
) -> None:
    """
    A fixed group plays on all of its members or not at all, also while one of them is out of it.

    :param action: What the user does with the member.
    """
    kitchen, office, group_id = await _fixed_group_without_a_member(scenario)
    office_id = _player_id(scenario, office)
    players = scenario.mass.players

    if action == "power_off_at_device":
        await scenario.report(office, powered=False)
        await scenario.advance(1)
    else:
        command = await scenario.command(
            {
                "play": lambda: scenario.mass.player_queues.play_media(office_id, TEST_TRACK_URI),
                "select_source": lambda: players.select_source(office_id, "line_in"),
                "ungroup": lambda: players.cmd_ungroup(office_id),
                "power_off": lambda: players.cmd_power(office_id, False),
            }[action]()
        )
        await scenario.advance(1)
        await command

    assert kitchen.playback_state == PlaybackState.IDLE
    await scenario.advance(30)
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    assert ("set_members", ["sonos_office"], None) not in kitchen.commands
    assert _state(scenario, office_id).synced_to is None
    assert _state(scenario, office_id).active_group is None
    if action == "play":
        assert office.playback_state == PlaybackState.PLAYING
        await scenario.command(players.cmd_stop(office_id))
        await scenario.idle()


async def test_a_fixed_group_plays_on_when_a_member_that_dropped_off_can_not_be_reached(
    scenario: Scenario,
) -> None:
    """A member that is gone is free, even if it reads as off, and is taken back once it is back."""
    kitchen, office, group_id = await _fixed_group_without_a_member(scenario)
    office_id = _player_id(scenario, office)
    scenario.expect_log("is not available")

    await scenario.report(office, available=False, powered=False)
    await scenario.advance(30)

    assert _state(scenario, office_id).active_group is None
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await scenario.report(office, available=True, powered=True)
    await scenario.idle()
    assert _state(scenario, office_id).synced_to == _player_id(scenario, kitchen)
    await _stop(scenario, group_id)


async def test_a_member_of_a_fixed_group_that_plays_something_of_its_own_is_left_alone(
    scenario: Scenario,
) -> None:
    """
    A member that dropped off and plays something of its own once back is left alone until it ends.

    The others play on.
    """
    kitchen, office, group_id = await _fixed_group_without_a_member(scenario)
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    await scenario.report(office, playback_state=PlaybackState.PLAYING, active_source="spotify")

    await scenario.advance(30)

    assert kitchen.commands == []
    assert _state(scenario, office_id).synced_to is None
    assert _state(scenario, office_id).active_group is None
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await scenario.report(office, playback_state=PlaybackState.IDLE, active_source=None)
    await scenario.report(kitchen, volume_level=20)
    await scenario.idle()
    assert _state(scenario, office_id).synced_to == kitchen_id
    await _stop(scenario, group_id)


async def test_a_fixed_group_leaves_out_a_member_while_its_leader_plays_an_input_of_its_own(
    scenario: Scenario,
) -> None:
    """
    A member that dropped off is not taken back while the leader plays an input of its own.

    For example, a soundbar that switches to its TV input. Playing the group again takes the
    member back.
    """
    kitchen, office, group_id = await _fixed_group_without_a_member(scenario)
    office_id = _player_id(scenario, office)
    kitchen.supported_features.add(PlayerFeature.SELECT_SOURCE)
    await scenario.report(
        kitchen, source_list=[PlayerSource(id="tv", name="TV", is_input=True)], active_source="tv"
    )

    await scenario.advance(30)

    assert ("set_members", ["sonos_office"], None) not in kitchen.commands
    assert _state(scenario, office_id).synced_to is None
    await scenario.play(group_id)
    await scenario.idle()
    assert _state(scenario, office_id).synced_to == _player_id(scenario, kitchen)
    await _stop(scenario, group_id)


async def test_a_fixed_group_takes_back_a_member_while_its_leader_reports_a_passive_source(
    scenario: Scenario,
) -> None:
    """
    A member is taken back while the leader names one of its passive sources.

    For example, a WiiM leader reports an unknown source while it plays the group's stream.
    """
    kitchen, office, group_id = await _fixed_group_without_a_member(scenario)
    kitchen.supported_features.add(PlayerFeature.SELECT_SOURCE)
    await scenario.report(
        kitchen,
        source_list=[PlayerSource(id="unknown", name="Unknown", passive=True)],
        active_source="unknown",
    )

    await scenario.advance(30)

    assert _state(scenario, _player_id(scenario, office)).synced_to == _player_id(scenario, kitchen)
    await _stop(scenario, group_id)


@pytest.mark.parametrize("before", ["never played", "stopped"])
@pytest.mark.parametrize("audible", [True, False])
async def test_an_input_selected_on_an_idle_sync_group_plays_on_its_members(
    scenario: Scenario, before: str, audible: bool
) -> None:
    """
    A sync group that plays nothing offers the inputs of its leader, and plays the selected one.

    Kitchen would lead, so the TV input in the source menu of the group is Kitchen's. Selecting
    it groups Office with Kitchen and switches Kitchen to its TV. The group stays together while
    the TV plays, and lets go of its members when the input stays silent.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    for speaker in (kitchen, office):
        await scenario.report(
            speaker, source_list=[PlayerSource(id="tv", name="TV", is_input=True)]
        )
    group_id = await _sync_group(scenario, kitchen_id, office_id)
    if before == "stopped":
        await scenario.play(group_id)
        await _stop(scenario, group_id)
    kitchen.commands.clear()

    menu = _state(scenario, group_id).source_list
    assert [(x.id, x.owner_player_id) for x in menu if x.is_input] == [("tv", kitchen_id)]
    await scenario.mass.players.select_source(group_id, "tv")
    if audible:
        await scenario.report(kitchen, playback_state=PlaybackState.PLAYING)
    await scenario.advance(1)

    assert kitchen.commands == [
        ("set_members", ["sonos_office"], None),
        ("select_source", "tv"),
    ]
    assert _state(scenario, office_id).synced_to == kitchen_id
    await scenario.advance(30)
    assert _state(scenario, office_id).synced_to == (kitchen_id if audible else None)
    assert (_state(scenario, group_id).active_source == "tv") is audible
    await _stop(scenario, group_id)


async def test_an_offline_member_its_leader_still_lists_is_removed(scenario: Scenario) -> None:
    """
    A member that dropped off and that its leader's device still lists is removed on request.

    The leader's own protocol is asked to let it go, and nothing is sent to the member.
    """
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[office_id, den_id])
    await scenario.idle()
    await scenario.report(office, available=False)
    await scenario.idle()
    # the leader's device lists the member it lost again
    await scenario.report(kitchen, group_members=["sonos_kitchen", "sonos_office", "sonos_den"])
    await scenario.idle()
    assert _state(scenario, kitchen_id).group_members == [kitchen_id, office_id, den_id]

    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_remove=[office_id])
    await scenario.idle()

    assert _grouping_commands(kitchen)[-1] == ("set_members", None, ["sonos_office"])
    assert _state(scenario, kitchen_id).group_members == [kitchen_id, den_id]
    assert office.commands == []


@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
@pytest.mark.parametrize("playing", [False, True], ids=["idle", "playing"])
async def test_an_offline_member_is_removed_from_a_group_player(
    scenario: Scenario, group_type: str, playing: bool
) -> None:
    """A member of a group player that dropped off is removed, and nothing is sent to it."""
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    group_id = await _group(scenario, group_type, kitchen_id, office_id, den_id)
    if playing:
        await scenario.play(group_id)
    sent = len(office.commands)

    await scenario.report(office, available=False)
    await scenario.idle()
    await scenario.mass.players.cmd_set_members(group_id, player_ids_to_remove=[office_id])
    await scenario.idle()

    assert _state(scenario, group_id).group_members == [kitchen_id, den_id]
    assert len(office.commands) == sent
    if playing:
        await _stop(scenario, group_id)


@pytest.mark.parametrize("group_type", ["sync_group", "universal_group"])
async def test_an_offline_member_of_a_fixed_group_is_refused_as_an_online_one(
    scenario: Scenario, group_type: str
) -> None:
    """A member of a group with a fixed member list can not be removed, offline or online."""
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id = _player_id(scenario, kitchen)
    office_id, den_id = _player_id(scenario, office), _player_id(scenario, den)
    group_id = await _group(scenario, group_type, kitchen_id, office_id, den_id, dynamic=False)
    await scenario.report(office, available=False)
    await scenario.idle()

    refusals: list[tuple[str, str | None]] = []
    for member_id in (office_id, den_id):
        with pytest.raises(UnsupportedFeaturedException) as refusal:
            await scenario.mass.players.cmd_set_members(group_id, player_ids_to_remove=[member_id])
        refusals.append((str(refusal.value), refusal.value.translation_key))
    await scenario.idle()

    assert refusals[0] == refusals[1]
    assert _state(scenario, group_id).group_members == [kitchen_id, office_id, den_id]


async def _garden(scenario: Scenario) -> tuple[FakeProtocol, str]:
    """
    Attach Garden, a speaker of another make that shares no output with Kitchen, Office or Den.

    Returns its protocol and the id of its player.
    """
    wiim = await scenario.add_provider("wiim")
    garden = wiim.protocol(
        "wiim_garden", "Garden", identifiers=_device(30), supported_features=set(GROUPING)
    )
    await scenario.register(garden)
    await scenario.idle()
    return garden, _player_id(scenario, garden)


async def test_a_sync_group_is_not_led_by_a_member_that_can_group_with_none_of_the_others(
    scenario: Scenario, caplog: pytest.LogCaptureFixture
) -> None:
    """
    A first member that can group with none of the others does not lead the sync group.

    Kitchen leads instead, Office follows it, and Garden is left out, which is logged.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    garden, garden_id = await _garden(scenario)
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    group_id = await _sync_group(scenario, garden_id, kitchen_id, office_id)
    scenario.expect_log("can not be grouped with")

    with caplog.at_level(logging.WARNING, logger="music_assistant"):
        await scenario.play(group_id)
        await scenario.idle()

    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _grouping_commands(kitchen) == [("set_members", ["sonos_office"], None)]
    assert _state(scenario, kitchen_id).active_group == group_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    assert _grouping_commands(garden) == []
    assert _state(scenario, garden_id).synced_to is None
    assert garden_id not in _state(scenario, group_id).group_members
    assert f"Removing {garden_id} from group" in caplog.text
    await _stop(scenario, group_id)


async def test_a_first_member_that_can_group_with_some_of_the_others_leads_the_sync_group(
    scenario: Scenario,
) -> None:
    """
    A first member that can group with some of the others leads, whoever could lead more.

    After Downstairs was created, Garden, its first member, kept only Office to group with,
    while Office can group with all of them. Garden leads and Office follows it; Kitchen and
    Den, which can not group with Garden, are left out, which is logged.
    """
    _, (garden, kitchen, office, den) = await _speakers(
        scenario, "Garden", "Kitchen", "Office", "Den"
    )
    garden_id, kitchen_id, office_id, den_id = (
        _player_id(scenario, x) for x in (garden, kitchen, office, den)
    )
    group_id = await _sync_group(scenario, garden_id, kitchen_id, office_id, den_id)
    await scenario.report(garden, can_group_with={"sonos_office"})
    await scenario.report(kitchen, can_group_with={"sonos_office", "sonos_den"})
    await scenario.report(den, can_group_with={"sonos_kitchen", "sonos_office"})
    await scenario.idle()
    scenario.expect_log("can not be grouped with")

    await scenario.play(group_id)
    await scenario.idle()

    assert _state(scenario, office_id).synced_to == garden_id
    assert _state(scenario, garden_id).active_group == group_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    for member_id in (kitchen_id, den_id):
        assert _state(scenario, member_id).synced_to is None
        assert member_id not in _state(scenario, group_id).group_members
    await _stop(scenario, group_id)


async def test_a_sync_group_whose_members_can_not_group_plays_on_its_first_member(
    scenario: Scenario,
) -> None:
    """A sync group whose members share no output plays on its first member alone."""
    sonos = await scenario.add_provider("sonos")
    kitchen, office = (
        sonos.protocol(
            f"sonos_{name.lower()}",
            name,
            identifiers=_device(number),
            supported_features=set(GROUPING),
        )
        for number, name in enumerate(("Kitchen", "Office"), start=10)
    )
    for speaker in (kitchen, office):
        await scenario.register(speaker)
    await scenario.idle()
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    group_id = await _sync_group(scenario, kitchen_id, office_id)
    scenario.expect_log("can not be grouped with")

    await scenario.play(group_id)
    await scenario.idle()

    assert _state(scenario, kitchen_id).active_group == group_id
    assert _state(scenario, kitchen_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, office_id).synced_to is None
    assert _grouping_commands(office) == []
    await _stop(scenario, group_id)


def _refuse_members(speaker: FakeProtocol) -> None:
    """Let a speaker refuse every member it is asked to add, as one asked to lead a stereo pair."""
    set_members = speaker.set_members

    async def _set_members(
        player_ids_to_add: list[str] | None = None,
        player_ids_to_remove: list[str] | None = None,
    ) -> None:
        if player_ids_to_add:
            msg = f"Cannot add a member to {speaker.name}"
            raise PlayerCommandFailed(msg)
        await set_members(player_ids_to_remove=player_ids_to_remove)

    speaker.set_members = _set_members  # type: ignore[method-assign]


async def _play_on_queue(scenario: Scenario, player_id: str) -> None:
    """Play a track on a player through its queue, letting the clock run for it to start."""
    await _load_music(scenario)
    play = await scenario.command(scenario.mass.player_queues.play_media(player_id, TEST_TRACK_URI))
    await scenario.advance(10)
    assert play.done()
    await play


@pytest.mark.parametrize("dynamic", [False, True], ids=["fixed", "dynamic"])
async def test_a_sync_group_whose_leader_refuses_its_members_forgets_that_leader(
    scenario: Scenario, dynamic: bool
) -> None:
    """
    A sync group whose leader refuses the other members is not formed, and keeps no leader.

    The play fails with the refusal. Once Office is put first in the group's settings, the next
    play lets Office lead, which takes Kitchen.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    group_id = await _group(scenario, "sync_group", kitchen_id, office_id, dynamic=dynamic)
    _refuse_members(kitchen)

    with pytest.raises(PlayerCommandFailed, match="Cannot add a member to Kitchen"):
        await _play_on_queue(scenario, group_id)
    await scenario.idle()

    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    assert _state(scenario, group_id).group_members == [kitchen_id, office_id]
    for member_id in (kitchen_id, office_id):
        assert _state(scenario, member_id).active_group is None
        assert _state(scenario, member_id).synced_to is None

    await scenario.configure_player(group_id, group_members=[office_id, kitchen_id])
    await _play_on_queue(scenario, group_id)
    await scenario.idle()

    assert _grouping_commands(office) == [("set_members", ["sonos_kitchen"], None)]
    assert _state(scenario, kitchen_id).synced_to == office_id
    assert _state(scenario, office_id).active_group == group_id
    assert _state(scenario, office_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


async def test_a_formed_sync_group_keeps_its_leader_when_it_can_not_take_a_member_back(
    scenario: Scenario,
) -> None:
    """
    A playing sync group whose leader refuses to take a member back keeps its leader.

    The play that asks for the member fails with the refusal; Kitchen still leads the group.
    """
    _, (kitchen, office, den) = await _speakers(scenario, "Kitchen", "Office", "Den")
    kitchen_id, office_id, den_id = (_player_id(scenario, x) for x in (kitchen, office, den))
    group_id = await _sync_group(scenario, kitchen_id, den_id)
    await scenario.play(group_id)
    await scenario.idle()
    _refuse_members(kitchen)
    # the group keeps a member the user adds, also when its leader refuses it
    with pytest.raises(PlayerCommandFailed, match="Cannot add a member to Kitchen"):
        await scenario.mass.players.cmd_set_members(group_id, player_ids_to_add=[office_id])
    await scenario.idle()

    play = await scenario.command(scenario.mass.player_queues.play_media(group_id, TEST_TRACK_URI))
    await scenario.advance(1)
    assert play.done()
    with pytest.raises(PlayerCommandFailed, match="Cannot add a member to Kitchen"):
        await play

    assert _state(scenario, group_id).group_members == [kitchen_id, den_id]
    assert _state(scenario, den_id).synced_to == kitchen_id
    for member_id in (kitchen_id, den_id):
        assert _state(scenario, member_id).active_group == group_id
    await _stop(scenario, group_id)


async def test_a_sync_group_whose_leader_refuses_a_member_lets_the_ones_it_took_go(
    scenario: Scenario,
) -> None:
    """
    A sync group whose leader took one member and refuses another lets the first one go again.

    Kitchen takes Office over AirPlay and then refuses Den on its own protocol: the play fails,
    Office is released and no speaker is left playing through an output of the group.
    """
    sonos = await scenario.add_provider("sonos")
    wiim = await scenario.add_provider("wiim")
    airplay = await scenario.add_provider("airplay")
    kitchen = sonos.protocol(
        "sonos_kitchen",
        "Kitchen",
        identifiers=_device(50),
        supported_features=set(GROUPING),
        can_group_with={"sonos_den"},
    )
    den = sonos.protocol(
        "sonos_den",
        "Den",
        identifiers=_device(52),
        supported_features=set(GROUPING),
        can_group_with={"sonos_kitchen"},
    )
    office = wiim.protocol("wiim_office", "Office", identifiers=_device(51))
    kitchen_airplay = airplay.protocol(
        "airplay_kitchen",
        "Kitchen",
        role="audio",
        identifiers=_device(50),
        supported_features=set(GROUPING),
        can_group_with={"airplay_office"},
    )
    office_airplay = airplay.protocol(
        "airplay_office",
        "Office",
        role="audio",
        identifiers=_device(51),
        supported_features=set(GROUPING),
        can_group_with={"airplay_kitchen"},
    )
    for protocol in (kitchen, kitchen_airplay, office, office_airplay, den):
        await scenario.register(protocol)
    await scenario.idle()
    kitchen_id, office_id, den_id = (_player_id(scenario, x) for x in (kitchen, office, den))
    group_id = await _group(scenario, "sync_group", kitchen_id, office_id, den_id, dynamic=False)
    _refuse_members(kitchen)

    with pytest.raises(PlayerCommandFailed, match="Cannot add a member to Kitchen"):
        await _play_on_queue(scenario, group_id)
    await scenario.idle()

    assert _grouping_commands(kitchen_airplay) == [
        ("set_members", ["airplay_office"], None),
        ("set_members", None, ["airplay_office"]),
    ]
    assert _state(scenario, group_id).group_members == [kitchen_id, office_id, den_id]
    for member_id in (kitchen_id, office_id, den_id):
        assert _state(scenario, member_id).active_group is None
        assert _state(scenario, member_id).synced_to is None
        assert _active_output(scenario, member_id) is None


async def test_a_sync_group_whose_leader_leaves_is_led_by_a_member_that_can_group_with_the_others(
    scenario: Scenario,
) -> None:
    """
    When the leader leaves a playing sync group, a member that can group with the others leads.

    Garden was off the network when Downstairs started, so it stayed a member, and came back
    without an output it shares with the others. When Kitchen, the leader, leaves, Office leads
    the group, Den follows it, and Garden, next in the member list, is left out.
    """
    _, (kitchen, garden, office, den) = await _speakers(
        scenario, "Kitchen", "Garden", "Office", "Den"
    )
    kitchen_id, garden_id, office_id, den_id = (
        _player_id(scenario, x) for x in (kitchen, garden, office, den)
    )
    group_id = await _sync_group(scenario, kitchen_id, garden_id, office_id, den_id)
    await scenario.unregister(garden)
    await scenario.idle()
    scenario.expect_log("is not available")
    await scenario.play(group_id)
    await scenario.idle()
    assert _state(scenario, den_id).synced_to == kitchen_id
    await scenario.register(garden)
    await scenario.report(garden, can_group_with=set())
    await scenario.report(office, can_group_with={"sonos_kitchen", "sonos_den"})
    await scenario.report(den, can_group_with={"sonos_kitchen", "sonos_office"})
    await scenario.idle()
    scenario.expect_log("can not be grouped with")

    remove = await scenario.command(
        scenario.mass.players.cmd_set_members(group_id, player_ids_to_remove=[kitchen_id])
    )
    await scenario.advance(10)
    await remove
    await scenario.idle()

    assert _state(scenario, den_id).synced_to == office_id
    assert _state(scenario, office_id).active_group == group_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    assert _grouping_commands(garden) == []
    assert _state(scenario, garden_id).synced_to is None
    assert _state(scenario, kitchen_id).synced_to is None
    await _stop(scenario, group_id)


async def _group_behind_an_airplay_leader(
    scenario: Scenario,
) -> tuple[FakeProtocol, FakeProtocol, FakeProtocol, str]:
    """
    Play a sync group over the AirPlay output of Kitchen, with Office as its Sonos follower.

    Both speakers play natively until a receiver that only has AirPlay joins, which then leaves.

    :return: The Sonos protocols of Kitchen and Office, the AirPlay protocol of Kitchen, and the
        id of the group.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    airplay = await scenario.add_provider("airplay")
    kitchen_airplay, receiver = (
        airplay.protocol(
            protocol_id,
            name,
            role="audio",
            identifiers=_device(number),
            supported_features=set(GROUPING),
            can_group_with={other},
        )
        for protocol_id, name, number, other in (
            ("airplay_kitchen", "Kitchen", 10, "airplay_receiver"),
            ("airplay_receiver", "Receiver", 30, "airplay_kitchen"),
        )
    )
    for protocol in (kitchen_airplay, receiver):
        await scenario.register(protocol)
    await scenario.idle()
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    receiver_id = _player_id(scenario, receiver)
    group_id = await _sync_group(scenario, kitchen_id, office_id)
    await scenario.play(group_id)
    await scenario.idle()
    for change in ("player_ids_to_add", "player_ids_to_remove"):
        members: dict[str, Any] = {change: [receiver_id]}
        command = await scenario.command(scenario.mass.players.cmd_set_members(group_id, **members))
        await scenario.advance(10)
        await command
        await scenario.idle()
    assert _active_output(scenario, kitchen_id) == "airplay_kitchen"
    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _state(scenario, group_id).group_members == [kitchen_id, office_id]
    return kitchen, office, kitchen_airplay, group_id


def _fall_silent(scenario: Scenario, speaker: FakeProtocol, seconds: float) -> None:
    """
    Let a Sonos leader answer no group command for a while; it lets its members go after that.

    :param speaker: The Sonos protocol of the leader.
    :param seconds: How long it stays silent.
    """
    loop = scenario.mass.loop
    silent_until = loop.time() + seconds
    loop.call_later(seconds, speaker._report_members, [], [])

    async def _set_members(
        player_ids_to_add: list[str] | None = None, player_ids_to_remove: list[str] | None = None
    ) -> None:
        if loop.time() < silent_until:
            await asyncio.sleep(10)
            raise CommandTimeout("groups:modifyGroupMembers", 10)
        await FakeProtocol.set_members(speaker, player_ids_to_add, player_ids_to_remove)

    speaker.set_members = _set_members  # type: ignore[method-assign]


def _hang_on_a_group_command_after_airplay(
    scenario: Scenario, speaker: FakeProtocol, airplay: FakeProtocol
) -> None:
    """
    Let a Sonos leader fall silent for 40 s on a group command right after its AirPlay output stopped.

    :param speaker: The Sonos protocol of the leader.
    :param airplay: Its AirPlay protocol.
    """
    loop = scenario.mass.loop
    stopped_at = float("-inf")

    async def _stop() -> None:
        nonlocal stopped_at
        stopped_at = loop.time()
        await FakeProtocol.stop(airplay)

    async def _set_members(
        player_ids_to_add: list[str] | None = None, player_ids_to_remove: list[str] | None = None
    ) -> None:
        if loop.time() - stopped_at < 0.5:
            _fall_silent(scenario, speaker, 40)
            await speaker.set_members(player_ids_to_add, player_ids_to_remove)
            return
        await FakeProtocol.set_members(speaker, player_ids_to_add, player_ids_to_remove)

    airplay.stop = _stop  # type: ignore[method-assign]
    speaker.set_members = _set_members  # type: ignore[method-assign]


async def test_a_sync_group_plays_on_at_once_when_its_airplay_leader_leaves(
    scenario: Scenario,
) -> None:
    """
    A leader that plays over AirPlay lets its Sonos follower go before its AirPlay output stops.

    It falls silent on a group command right after that stop, which would hold up the group.
    """
    kitchen, office, kitchen_airplay, group_id = await _group_behind_an_airplay_leader(scenario)
    _hang_on_a_group_command_after_airplay(scenario, kitchen, kitchen_airplay)
    kitchen_id = _player_id(scenario, kitchen)
    scenario.timeline.clear()

    leave = await scenario.command(scenario.mass.players.cmd_ungroup(kitchen_id))
    await scenario.advance(5)
    assert leave.done()
    await leave
    await scenario.idle()

    assert [(protocol_id, command[0]) for protocol_id, command in scenario.timeline] == [
        ("sonos_kitchen", "set_members"),
        ("airplay_kitchen", "stop"),
        ("sonos_office", "play_media"),
    ]
    assert _active_output(scenario, kitchen_id) is None
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, group_id).group_members == [_player_id(scenario, office)]
    await _stop(scenario, group_id)


async def test_a_sync_group_whose_airplay_leader_and_its_member_leave_at_once_lets_them_go(
    scenario: Scenario,
) -> None:
    """Members that leave together with their leader on AirPlay are free at once, and silent."""
    kitchen, office, kitchen_airplay, group_id = await _group_behind_an_airplay_leader(scenario)
    _hang_on_a_group_command_after_airplay(scenario, kitchen, kitchen_airplay)
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    scenario.timeline.clear()

    remove = await scenario.command(
        scenario.mass.players.cmd_set_members(
            group_id, player_ids_to_remove=[kitchen_id, office_id]
        )
    )
    await scenario.advance(5)
    assert remove.done()
    await remove
    await scenario.idle()

    assert [(protocol_id, command[0]) for protocol_id, command in scenario.timeline] == [
        ("sonos_kitchen", "set_members"),
        ("airplay_kitchen", "stop"),
    ]
    assert _state(scenario, office_id).synced_to is None
    assert kitchen_airplay.playback_state == PlaybackState.IDLE
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE
    assert _state(scenario, group_id).group_members == []


async def test_a_sync_group_leader_on_its_own_protocol_stops_before_it_lets_its_members_go(
    scenario: Scenario,
) -> None:
    """A leader that plays on the protocol its members follow it on is never left playing alone."""
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    kitchen_id = _player_id(scenario, kitchen)
    group_id = await _sync_group(scenario, kitchen_id, _player_id(scenario, office))
    await scenario.play(group_id)
    await scenario.idle()
    scenario.timeline.clear()

    leave = await scenario.command(scenario.mass.players.cmd_ungroup(kitchen_id))
    await scenario.advance(5)
    assert leave.done()
    await leave
    await scenario.idle()

    assert [(protocol_id, command[0]) for protocol_id, command in scenario.timeline] == [
        ("sonos_kitchen", "stop"),
        ("sonos_kitchen", "set_members"),
        ("sonos_office", "play_media"),
    ]
    await _stop(scenario, group_id)


async def test_a_sync_group_plays_on_once_its_silent_old_leader_lets_the_member_go(
    scenario: Scenario,
) -> None:
    """
    A group whose leader leaves plays on, however long that leader holds on to the member.

    Kitchen leads over AirPlay with Office as its Sonos follower. It answers no group command for
    36 s, and only then lets Office go.
    """
    kitchen, office, _, group_id = await _group_behind_an_airplay_leader(scenario)
    _fall_silent(scenario, kitchen, 36)
    scenario.expect_log("Could not ungroup the members of Kitchen")
    scenario.expect_log("Player Office still reports synced_to")

    leave = await scenario.command(scenario.mass.players.cmd_ungroup(_player_id(scenario, kitchen)))
    await scenario.advance(40)
    await leave
    await scenario.idle()

    assert [command[0] for command in office.commands].count("play_media") == 1
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, group_id).group_members == [_player_id(scenario, office)]
    await _stop(scenario, group_id)


async def test_a_member_taken_out_while_its_silent_old_leader_holds_it_does_not_start(
    scenario: Scenario,
) -> None:
    """A member that leaves a group that waits for it is out at once, and starts nothing later."""
    kitchen, office, _, group_id = await _group_behind_an_airplay_leader(scenario)
    _fall_silent(scenario, kitchen, 36)
    scenario.expect_log("Could not ungroup the members of Kitchen")
    scenario.expect_log("Player Office still reports synced_to")
    leave = await scenario.command(scenario.mass.players.cmd_ungroup(_player_id(scenario, kitchen)))
    await scenario.advance(30)
    await leave

    remove = await scenario.command(
        scenario.mass.players.cmd_set_members(
            group_id, player_ids_to_remove=[_player_id(scenario, office)]
        )
    )
    assert remove.done()
    await remove
    await scenario.advance(30)
    await scenario.idle()

    assert _state(scenario, group_id).group_members == []
    assert "play_media" not in [command[0] for command in office.commands]
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE


async def test_a_play_does_not_wait_until_a_silent_old_leader_lets_the_new_one_go(
    scenario: Scenario,
) -> None:
    """A play that the new leader of a group can not start yet fails, and a later one plays."""
    kitchen, office, _, group_id = await _group_behind_an_airplay_leader(scenario)
    _fall_silent(scenario, kitchen, 36)
    scenario.expect_log("Could not ungroup the members of Kitchen")
    scenario.expect_log("Player Office still reports synced_to")
    scenario.expect_log("Player Office is stuck")
    scenario.expect_log("Aborting syncgroup form")
    leave = await scenario.command(scenario.mass.players.cmd_ungroup(_player_id(scenario, kitchen)))
    await scenario.advance(14)

    play = await scenario.command(scenario.mass.players.cmd_play(group_id))
    await scenario.advance(19)
    assert play.done()
    with pytest.raises(PlayerCommandFailed):
        await play
    await leave
    await scenario.advance(10)
    later_play = await scenario.command(scenario.mass.players.cmd_play(group_id))
    await scenario.advance(5)
    await later_play
    await scenario.idle()

    assert [command[0] for command in office.commands].count("play_media") == 1
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    await _stop(scenario, group_id)


@pytest.mark.parametrize("through_queue", [False, True])
@pytest.mark.parametrize("seconds", [4, 14, 20, 30])
async def test_a_sync_group_stopped_while_its_silent_old_leader_holds_a_member_stays_silent(
    scenario: Scenario, seconds: float, through_queue: bool
) -> None:
    """
    A group that is stopped while it waits for a member starts nothing once that member is free.

    :param seconds: How long after its leader left the group is stopped.
    :param through_queue: Whether the queue of the group is stopped instead of the group.
    """
    kitchen, office, _, group_id = await _group_behind_an_airplay_leader(scenario)
    _fall_silent(scenario, kitchen, 36)
    scenario.expect_log("Could not ungroup the members of Kitchen")
    scenario.expect_log("Player Office still reports synced_to")
    leave = await scenario.command(scenario.mass.players.cmd_ungroup(_player_id(scenario, kitchen)))
    await scenario.advance(seconds)

    stop = await scenario.command(
        scenario.mass.player_queues.stop(group_id)
        if through_queue
        else scenario.mass.players.cmd_stop(group_id)
    )
    await scenario.advance(90)
    await leave
    await stop
    await scenario.idle()

    assert "play_media" not in [command[0] for command in office.commands]
    assert _state(scenario, group_id).playback_state == PlaybackState.IDLE


async def test_a_player_added_to_an_idle_sync_group_is_checked_against_the_member_that_leads(
    scenario: Scenario,
) -> None:
    """
    A player added to a sync group that does not play is checked against its future leader.

    Garden, listed first, can not lead Kitchen, so Office, which Kitchen can lead, is taken in,
    and the group plays on Kitchen and Office.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    _, garden_id = await _garden(scenario)
    kitchen_id, office_id = _player_id(scenario, kitchen), _player_id(scenario, office)
    group_id = await _sync_group(scenario, garden_id, kitchen_id)

    await scenario.mass.players.cmd_set_members(group_id, player_ids_to_add=[office_id])
    await scenario.idle()

    assert office_id in _state(scenario, group_id).group_members
    scenario.expect_log("can not be grouped with")
    await scenario.play(group_id)
    await scenario.idle()
    assert _state(scenario, office_id).synced_to == kitchen_id
    await _stop(scenario, group_id)


async def test_members_that_follow_a_leader_outside_a_sync_group_are_not_passed_over(
    scenario: Scenario,
) -> None:
    """
    Members that follow a leader outside the sync group when it plays can still lead it.

    Kitchen, Office and Den follow Hall. Downstairs, of those three and the pair Patio and Porch
    of another make, plays: Kitchen, its first member, leads after it is released from Hall,
    Office and Den join it, and the pair, which can not group with Kitchen, is left out.
    """
    _, (kitchen, office, den, hall) = await _speakers(scenario, "Kitchen", "Office", "Den", "Hall")
    kitchen_id, office_id, den_id, hall_id = (
        _player_id(scenario, x) for x in (kitchen, office, den, hall)
    )
    wiim = await scenario.add_provider("wiim")
    patio, porch = (
        wiim.protocol(
            f"wiim_{name.lower()}",
            name,
            identifiers=_device(number),
            supported_features=set(GROUPING),
            can_group_with={f"wiim_{other.lower()}"},
        )
        for number, name, other in ((31, "Patio", "Porch"), (32, "Porch", "Patio"))
    )
    for speaker in (patio, porch):
        await scenario.register(speaker)
    await scenario.idle()
    patio_id, porch_id = _player_id(scenario, patio), _player_id(scenario, porch)
    await scenario.mass.players.cmd_set_members(
        hall_id, player_ids_to_add=[kitchen_id, office_id, den_id]
    )
    await scenario.advance(10)
    await scenario.idle()
    group_id = await _sync_group(scenario, kitchen_id, office_id, den_id, patio_id, porch_id)
    scenario.expect_log("can not be grouped with")
    scenario.expect_log("still reports synced_to")

    await _load_music(scenario)
    play = await scenario.command(scenario.mass.player_queues.play_media(group_id, TEST_TRACK_URI))
    await scenario.advance(10)
    await play
    await scenario.idle()

    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _state(scenario, den_id).synced_to == kitchen_id
    assert _state(scenario, kitchen_id).synced_to is None
    assert _state(scenario, kitchen_id).active_group == group_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, patio_id).synced_to is None
    assert _state(scenario, porch_id).synced_to is None
    await _stop(scenario, group_id)


async def test_a_member_that_leads_another_playing_group_does_not_take_a_sync_group(
    scenario: Scenario,
) -> None:
    """
    A member that plays as the leader of another group does not lead the sync group.

    Den plays with Hall following it when Downstairs, of Kitchen, Office and Den, plays. Kitchen
    leads and Office follows it; Den is left out and keeps playing with Hall.
    """
    _, (kitchen, office, den, hall) = await _speakers(scenario, "Kitchen", "Office", "Den", "Hall")
    kitchen_id, office_id, den_id, hall_id = (
        _player_id(scenario, x) for x in (kitchen, office, den, hall)
    )
    group_id = await _sync_group(scenario, kitchen_id, office_id, den_id)
    await scenario.mass.players.cmd_set_members(den_id, player_ids_to_add=[hall_id])
    await scenario.play(den_id)
    await scenario.idle()
    scenario.expect_log("can not be grouped with")

    await scenario.play(group_id)
    await scenario.idle()

    assert _state(scenario, office_id).synced_to == kitchen_id
    assert _state(scenario, kitchen_id).active_group == group_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, hall_id).synced_to == den_id
    assert _state(scenario, den_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, den_id).active_group is None
    den_queue = scenario.queue(den_id)
    assert den_queue is not None
    assert den_queue.current_item is not None
    await _stop(scenario, group_id)
    await _stop(scenario, den_id)


async def test_a_member_that_leads_players_of_its_own_does_not_replace_the_first_member(
    scenario: Scenario,
) -> None:
    """
    A member that leads players of its own is not put in the place of the first member.

    Garden, the first member of Downstairs, can group with none of the others, and Kitchen plays
    with Hall following it. Downstairs plays on Garden alone, and Kitchen keeps playing with Hall.
    """
    _, (kitchen, office, hall) = await _speakers(scenario, "Kitchen", "Office", "Hall")
    _, garden_id = await _garden(scenario)
    kitchen_id, office_id, hall_id = (_player_id(scenario, x) for x in (kitchen, office, hall))
    group_id = await _sync_group(scenario, garden_id, kitchen_id, office_id)
    await scenario.mass.players.cmd_set_members(kitchen_id, player_ids_to_add=[hall_id])
    await scenario.play(kitchen_id)
    await scenario.idle()
    scenario.expect_log("can not be grouped with")

    await scenario.play(group_id)
    await scenario.idle()

    assert _state(scenario, garden_id).active_group == group_id
    assert _state(scenario, group_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, hall_id).synced_to == kitchen_id
    assert _state(scenario, kitchen_id).playback_state == PlaybackState.PLAYING
    assert _state(scenario, kitchen_id).active_group is None
    assert _state(scenario, office_id).synced_to is None
    await _stop(scenario, group_id)
    await _stop(scenario, kitchen_id)


async def test_a_first_member_that_plays_a_source_of_its_own_keeps_leading_the_sync_group(
    scenario: Scenario,
) -> None:
    """
    A first member whose own source narrows what it can group with keeps leading the sync group.

    Garden, Kitchen, Office and Den all have AirPlay, and Kitchen and Office also group on their
    own make. Garden and Kitchen each play a source of their own that they do not list as an
    input, which leaves them only that make to group with. Downstairs plays: Garden, its first
    member, leads, and Office and Den follow it over AirPlay.
    """
    _, (kitchen, office) = await _speakers(scenario, "Kitchen", "Office")
    garden, garden_id = await _garden(scenario)
    airplay = await scenario.add_provider("airplay")
    airplay_ids = {"airplay_garden", "airplay_kitchen", "airplay_office", "airplay_den"}
    for name, identifiers in (
        ("garden", _device(30)),
        ("kitchen", _device(10)),
        ("office", _device(11)),
    ):
        await scenario.register(
            airplay.protocol(
                f"airplay_{name}",
                f"{name.title()} AirPlay",
                role="audio",
                identifiers=identifiers,
                supported_features=set(GROUPING),
                can_group_with=airplay_ids - {f"airplay_{name}"},
            )
        )
    den = airplay.protocol(
        "airplay_den",
        "Den",
        identifiers=_device(40),
        supported_features=set(GROUPING),
        can_group_with=airplay_ids - {"airplay_den"},
    )
    await scenario.register(den)
    await scenario.idle()
    kitchen_id, office_id, den_id = (_player_id(scenario, x) for x in (kitchen, office, den))
    group_id = await _sync_group(scenario, garden_id, kitchen_id, office_id, den_id)
    for speaker, source in ((garden, "tv"), (kitchen, "line_in")):
        await scenario.report(speaker, playback_state=PlaybackState.PLAYING, active_source=source)
    await scenario.idle()

    await _load_music(scenario)
    play = await scenario.command(scenario.mass.player_queues.play_media(group_id, TEST_TRACK_URI))
    await scenario.advance(12)
    await play
    await scenario.idle()

    assert _state(scenario, garden_id).active_group == group_id
    assert _state(scenario, office_id).synced_to == garden_id
    assert _state(scenario, den_id).synced_to == garden_id
    assert _state(scenario, kitchen_id).active_group is None
    await _stop(scenario, group_id)


@pytest.mark.parametrize("leader_type", [PlayerType.PLAYER, PlayerType.MULTI_CHANNEL])
async def test_a_leader_counts_its_own_level_in_the_group_volume(
    scenario: Scenario, leader_type: PlayerType
) -> None:
    """
    A speaker or a multi-channel player that leads a group counts its own level.

    The group volume is the level of the loudest member, the leader included, and a step up
    of the group volume turns every member up, keeping their balance.
    """
    _, (living, office) = await _speakers(scenario, "Living", "Office")
    await scenario.report(living, type=leader_type, volume_level=60)
    await scenario.report(office, volume_level=30)
    living_id, office_id = _player_id(scenario, living), _player_id(scenario, office)
    await scenario.mass.players.cmd_set_members(living_id, player_ids_to_add=[office_id])
    await scenario.idle()

    assert _state(scenario, living_id).group_volume == 60

    await scenario.mass.players.cmd_group_volume_up(living_id)
    await scenario.idle()

    assert _state(scenario, living_id).volume_level == 63
    assert _state(scenario, office_id).volume_level == 35
