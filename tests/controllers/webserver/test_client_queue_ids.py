"""
Tests for the id a client knows a queue by, in what the API sends it.

A client knows a queue by the id of its player. A real server names each queue that way in the
results of its commands, over the websocket and the HTTP endpoint, and in the events it sends a
websocket client, while inside the server the queue keeps an id of its own.
"""

from __future__ import annotations

import contextvars
import json
from typing import TYPE_CHECKING, Any, Literal

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.api import CommandMessage
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import EventType
from music_assistant_models.errors import InsufficientPermissions
from music_assistant_models.media_items.metadata import IMAGE_PROXY_ID_RESOLVER
from music_assistant_models.queue_ids import CLIENT_QUEUE_ID_RESOLVER
from music_assistant_models.translations import TRANSLATION_RESOLVER

from music_assistant.constants import (
    CONF_PLAYER_QUEUES,
    CONF_VALUE_DISABLED,
    CONF_VALUE_ENABLED,
    CONF_VOLUME_NORMALIZATION,
)
from music_assistant.controllers.player_queues.constants import (
    CACHE_CATEGORY_PLAYER_QUEUE_ITEMS,
    CACHE_CATEGORY_PLAYER_QUEUE_STATE,
)
from music_assistant.controllers.webserver.helpers.api_output import api_output_context
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.controllers.webserver.websocket_client import WebsocketClientHandler
from music_assistant.providers.party import (
    CONF_ENABLE_ADD_QUEUE,
    CONF_ENABLE_BOOST,
    CONF_ENABLE_GUEST_ACCESS,
    CONF_ENABLE_SKIP_SONG,
    CONF_PARTY_PLAYER,
    CONF_PARTY_SKIP_VOTES_REQUIRED,
    CONF_PREVENT_DUPLICATE_TRACKS,
)
from tests.controllers.webserver.test_legacy_player_ids import (
    BEDROOM_DEVICE,
    KITCHEN_DEVICE,
    TRANSPORTS,
    Transport,
    _kitchen,
    _run,
    _send,
)
from tests.scenarios.harness import TEST_TRACK_URI, Scenario

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncGenerator

    from music_assistant_models.event import MassEvent
    from music_assistant_models.player_queue import PlayerQueue

QUEUE_EVENTS = (
    EventType.QUEUE_ADDED,
    EventType.QUEUE_UPDATED,
    EventType.QUEUE_ITEMS_UPDATED,
    EventType.QUEUE_TIME_UPDATED,
)
RESOLVERS = (IMAGE_PROXY_ID_RESOLVER, TRANSLATION_RESOLVER, CLIENT_QUEUE_ID_RESOLVER)


@pytest.fixture
async def scenario(tmp_path: pathlib.Path) -> AsyncGenerator[Scenario]:
    """
    Boot a real server with a kitchen player.

    :param tmp_path: Temporary directory for the server's storage.
    """
    scenario = Scenario(tmp_path)
    try:
        await scenario.start()
        sonos = await scenario.add_provider("sonos")
        await scenario.register(sonos.protocol(KITCHEN_DEVICE, "Kitchen"))
        yield scenario
    finally:
        await scenario.close()


@pytest.fixture
async def admin(scenario: Scenario) -> User:
    """
    Create an admin user, who may use every player.

    :param scenario: The scenario to create the user in.
    """
    return await scenario.mass.webserver.auth.create_user(username="admin", role=UserRole.ADMIN)


@TRANSPORTS
async def test_a_queue_is_named_by_its_player(
    scenario: Scenario, admin: User, transport: Transport
) -> None:
    """Every command that returns a queue names it by its player."""
    kitchen = _kitchen(scenario)
    await scenario.play(kitchen)

    queue = await _result(scenario, transport, admin, "player_queues/get", queue_id=kitchen)
    active_queue = await _result(
        scenario, transport, admin, "player_queues/get_active_queue", player_id=kitchen
    )
    queues = await _result(scenario, transport, admin, "player_queues/all")

    assert queue["queue_id"] == kitchen
    assert active_queue["queue_id"] == kitchen
    assert [queue["queue_id"] for queue in queues] == [kitchen]


@TRANSPORTS
async def test_a_queue_item_is_named_by_the_player_of_its_queue(
    scenario: Scenario, admin: User, transport: Transport
) -> None:
    """The items of a queue, and its current item, name the queue by its player."""
    kitchen = _kitchen(scenario)
    await scenario.play(kitchen)

    items = await _result(scenario, transport, admin, "player_queues/items", queue_id=kitchen)
    queue = await _result(scenario, transport, admin, "player_queues/get", queue_id=kitchen)

    assert [item["queue_id"] for item in items] == [kitchen]
    assert queue["current_item"]["queue_id"] == kitchen


@TRANSPORTS
async def test_a_player_names_the_queue_it_plays_by_its_player(
    scenario: Scenario, admin: User, transport: Transport
) -> None:
    """The active source and the source of the current media of a player name its queue."""
    kitchen = _kitchen(scenario)
    await scenario.play(kitchen)

    player = await _result(scenario, transport, admin, "players/get", player_id=kitchen)
    players = await _result(scenario, transport, admin, "players/all")

    assert player["active_source"] == kitchen
    assert player["current_media"]["source_id"] == kitchen
    assert [
        (listed["active_source"], listed["current_media"]["source_id"]) for listed in players
    ] == [(kitchen, kitchen)]


@TRANSPORTS
async def test_the_settings_of_a_queue_are_listed_under_its_player(
    scenario: Scenario, admin: User, transport: Transport
) -> None:
    """Settings stored under the id of the queue are listed under the id of its player."""
    kitchen = _kitchen(scenario)
    await scenario.mass.config.save_player_queue_config(_own_queue_id(scenario, kitchen), {})

    configs = await _result(scenario, transport, admin, "config/player_queues")

    assert [config["queue_id"] for config in configs] == [kitchen]


@TRANSPORTS
async def test_settings_under_the_player_of_a_queue_with_an_id_of_its_own_are_left_out(
    scenario: Scenario, admin: User, transport: Transport
) -> None:
    """Of a queue with settings under its own id and under its player's, the list holds its own."""
    kitchen = _kitchen(scenario)
    scenario.mass.config.set(
        f"{CONF_PLAYER_QUEUES}/{kitchen}",
        {"values": {CONF_VOLUME_NORMALIZATION: CONF_VALUE_ENABLED}},
    )
    await scenario.mass.config.save_player_queue_config(
        _own_queue_id(scenario, kitchen), {CONF_VOLUME_NORMALIZATION: CONF_VALUE_DISABLED}
    )

    configs = await _result(scenario, transport, admin, "config/player_queues")

    assert [
        (config["queue_id"], config["values"][CONF_VOLUME_NORMALIZATION]["value"])
        for config in configs
    ] == [(kitchen, CONF_VALUE_DISABLED)]


@TRANSPORTS
async def test_settings_under_a_queue_id_without_a_known_player_are_left_out(
    scenario: Scenario, admin: User, transport: Transport
) -> None:
    """Settings under a queue id of its own are not listed while no player has that queue."""
    scenario.mass.config.set(
        f"{CONF_PLAYER_QUEUES}/mq_00000000000000aa",
        {"values": {CONF_VOLUME_NORMALIZATION: CONF_VALUE_ENABLED}},
    )

    configs = await _result(scenario, transport, admin, "config/player_queues")

    assert configs == []


@TRANSPORTS
async def test_the_party_names_its_queue_by_the_player(
    scenario: Scenario, admin: User, transport: Transport
) -> None:
    """The party player and the results of the commands of a guest name the queue by its player."""
    kitchen = _kitchen(scenario)
    await scenario.play(kitchen)
    await scenario.mass.config._create_provider_instance(
        "party",
        {
            CONF_ENABLE_GUEST_ACCESS: True,
            CONF_ENABLE_ADD_QUEUE: True,
            CONF_ENABLE_BOOST: True,
            CONF_ENABLE_SKIP_SONG: True,
            CONF_PREVENT_DUPLICATE_TRACKS: False,
            CONF_PARTY_PLAYER: kitchen,
            # a single vote is counted without skipping the track
            CONF_PARTY_SKIP_VOTES_REQUIRED: 2,
        },
    )
    await scenario.settle()

    party_player = await _result(scenario, transport, admin, "party/player")
    added = await _result(scenario, transport, admin, "party/add_to_queue", uri=TEST_TRACK_URI)
    items = await _result(scenario, transport, admin, "player_queues/items", queue_id=kitchen)
    boosted = await _result(
        scenario,
        transport,
        admin,
        "party/boost_queue_item",
        queue_item_id=items[-1]["queue_item_id"],
    )
    vote = await _result(scenario, transport, admin, "party/skip")

    assert party_player == kitchen
    assert [result["queue_id"] for result in (added, boosted, vote)] == [kitchen] * 3


@pytest.mark.parametrize("event_type", QUEUE_EVENTS, ids=lambda event_type: event_type.value)
async def test_an_event_about_a_queue_names_it_by_its_player(
    scenario: Scenario, admin: User, event_type: EventType
) -> None:
    """A websocket client gets each event about a queue under the id of its player."""
    client = _subscribed_client(scenario, admin)
    sonos = scenario.provider("sonos")
    bedroom_protocol = sonos.protocol(BEDROOM_DEVICE, "Bedroom")
    await scenario.register(bedroom_protocol)
    bedroom = scenario.single_player(bedroom_protocol).player_id
    await scenario.play(bedroom)
    await scenario.report(bedroom_protocol, elapsed_time=40)

    events = _received_events(client, event_type)

    assert bedroom in {event["object_id"] for event in events}
    assert {event["object_id"] for event in events} <= {_kitchen(scenario), bedroom}
    assert all(
        event["data"]["queue_id"] == event["object_id"]
        for event in events
        if isinstance(event["data"], dict)
    )


async def test_an_update_of_a_player_names_the_queue_it_plays_by_its_player(
    scenario: Scenario, admin: User
) -> None:
    """A websocket client gets a playing player with its queue named by the player."""
    kitchen = _kitchen(scenario)
    client = _subscribed_client(scenario, admin)

    await scenario.play(kitchen)

    updates = [
        event["data"]
        for event in _received_events(client, EventType.PLAYER_UPDATED)
        if event["data"]["current_media"] is not None
    ]
    assert updates
    assert {
        (update["active_source"], update["current_media"]["source_id"]) for update in updates
    } == {(kitchen, kitchen)}


async def test_a_user_limited_to_a_player_gets_the_events_of_its_queue(scenario: Scenario) -> None:
    """A user who may use one player gets the events of its queue, under its id, and no others."""
    kitchen = _kitchen(scenario)
    sonos = scenario.provider("sonos")
    bedroom_protocol = sonos.protocol(BEDROOM_DEVICE, "Bedroom")
    await scenario.register(bedroom_protocol)
    bedroom = scenario.single_player(bedroom_protocol).player_id
    user = await scenario.mass.webserver.auth.create_user(
        username="kitchen_user", role=UserRole.USER, player_filter=[kitchen]
    )
    client = _subscribed_client(scenario, user)

    await scenario.play(kitchen)
    await scenario.play(bedroom)

    events = _received_events(client, *QUEUE_EVENTS)
    assert events
    assert {event["object_id"] for event in events} == {kitchen}


async def test_a_user_limited_to_a_player_gets_a_queue_moved_to_it_under_its_id(
    scenario: Scenario,
) -> None:
    """A user who may use one player gets the queue moved to it under its id, and no other."""
    kitchen = _kitchen(scenario)
    sonos = scenario.provider("sonos")
    bedroom_protocol = sonos.protocol(BEDROOM_DEVICE, "Bedroom")
    await scenario.register(bedroom_protocol)
    bedroom = scenario.single_player(bedroom_protocol).player_id
    user = await scenario.mass.webserver.auth.create_user(
        username="bedroom_user", role=UserRole.USER, player_filter=[bedroom]
    )
    await scenario.play(kitchen)
    kitchen_queue_id = _own_queue_id(scenario, kitchen)
    client = _subscribed_client(scenario, user)

    await scenario.mass.player_queues.transfer_queue(kitchen, bedroom)
    await scenario.idle()

    assert _own_queue_id(scenario, bedroom) == kitchen_queue_id
    events = _received_events(client, *QUEUE_EVENTS, EventType.PLAYER_UPDATED)
    assert {event["object_id"] for event in events} == {bedroom}
    assert "mq_" not in json.dumps(events)
    queue = [event["data"] for event in events if event["event"] == EventType.QUEUE_UPDATED][-1]
    assert queue["queue_id"] == bedroom
    assert queue["current_item"]["media_item"]["uri"] == TEST_TRACK_URI


async def test_a_listener_inside_the_server_gets_a_queue_by_its_own_id(
    scenario: Scenario, admin: User
) -> None:
    """A listener of the server gets the queue's own id from the events a client gets as well."""
    kitchen = _kitchen(scenario)
    own_queue_id = _own_queue_id(scenario, kitchen)
    heard: list[MassEvent] = []
    unsubscribe = scenario.mass.subscribe(heard.append, QUEUE_EVENTS)
    client = _subscribed_client(scenario, admin)
    try:
        await scenario.play(kitchen)
    finally:
        unsubscribe()

    assert {event["object_id"] for event in _received_events(client, *QUEUE_EVENTS)} == {kitchen}
    assert heard
    assert {event.object_id for event in heard} == {own_queue_id}
    assert {
        event.data.to_dict()["queue_id"]
        for event in heard
        if event.event != EventType.QUEUE_TIME_UPDATED
    } == {own_queue_id}


@pytest.mark.parametrize("sink", ["websocket", "http", "event"])
async def test_a_task_started_while_serializing_saves_a_queue_under_its_own_id(
    scenario: Scenario,
    admin: User,
    sink: Transport | Literal["event"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task that the serialization for a client starts stores the queue's own id."""
    kitchen = _kitchen(scenario)
    own_queue_id = _own_queue_id(scenario, kitchen)
    await scenario.play(kitchen)
    saved: list[set[str]] = []

    async def save_queue(*_args: Any) -> None:
        saved.append(await _save_queue(scenario, own_queue_id))

    # the image of the current item gets a proxy id, which starts a task that stores it
    monkeypatch.setattr(scenario.mass.metadata, "_persist_image_id", save_queue)
    # an image id the server knows already starts no task
    scenario.mass.metadata._image_id_forward.clear()
    scenario.mass.metadata._image_id_persisted.clear()
    if sink == "event":
        # the client gets the queue in the event about the change
        _subscribed_client(scenario, admin)
        await _run(scenario, scenario.mass.player_queues.set_shuffle(own_queue_id, True))
    else:
        await _result(scenario, sink, admin, "player_queues/get", queue_id=kitchen)

    assert saved
    assert all(queue_ids == {own_queue_id} for queue_ids in saved)


@TRANSPORTS
async def test_a_queue_saved_after_a_result_was_sent_keeps_its_own_id(
    scenario: Scenario, admin: User, transport: Transport
) -> None:
    """Sending a queue to a client leaves what the queue saves afterwards alone."""
    kitchen = _kitchen(scenario)
    own_queue_id = _own_queue_id(scenario, kitchen)
    await scenario.play(kitchen)

    await _result(scenario, transport, admin, "player_queues/get", queue_id=kitchen)

    assert await _save_queue(scenario, own_queue_id) == {own_queue_id}


async def test_a_serialization_that_fails_leaves_the_queue_its_own_id(scenario: Scenario) -> None:
    """A serialization that fails ends as one that succeeds, also inside another one."""
    kitchen = _kitchen(scenario)
    own_queue_id = _own_queue_id(scenario, kitchen)
    queue = scenario.mass.player_queues.get(own_queue_id)
    assert queue is not None
    resolvers_before = [resolver.get(None) for resolver in RESOLVERS]

    with api_output_context(scenario.mass, None):
        resolvers_outside = [resolver.get(None) for resolver in RESOLVERS]
        with pytest.raises(RuntimeError):
            _fail_while_serializing(scenario, queue)
        assert [resolver.get(None) for resolver in RESOLVERS] == resolvers_outside
        assert queue.to_dict()["queue_id"] == kitchen

    assert [resolver.get(None) for resolver in RESOLVERS] == resolvers_before
    assert queue.to_dict()["queue_id"] == own_queue_id


async def test_a_context_copied_while_serializing_names_a_queue_by_its_own_id_afterwards(
    scenario: Scenario,
) -> None:
    """What ran inside a serialization and goes on after it gets the queue's own id."""
    own_queue_id = _own_queue_id(scenario, _kitchen(scenario))
    queue = scenario.mass.player_queues.get(own_queue_id)
    assert queue is not None

    with api_output_context(scenario.mass, None):
        context = contextvars.copy_context()

    assert context.run(queue.to_dict)["queue_id"] == own_queue_id


async def test_a_command_for_a_queue_the_server_does_not_hold_names_its_player(
    scenario: Scenario, admin: User
) -> None:
    """The error of a command for a queue that is not registered names it by its player."""
    kitchen = _kitchen(scenario)
    # a client can send a command for a player whose queue is not restored yet
    del scenario.mass.player_queues._queue_data[_own_queue_id(scenario, kitchen)]
    scenario.expect_log("Error handling message: player_queues/shuffle")
    client = WebsocketClientHandler(
        scenario.mass.webserver, make_mocked_request("GET", "/ws", app=web.Application())
    )
    client._authenticated_user = admin
    command = CommandMessage(
        "1", "player_queues/shuffle", {"queue_id": kitchen, "shuffle_enabled": True}
    )

    await _run(scenario, client._handle_command(command))

    answer = json.loads(client._to_write.get_nowait() or "")
    assert (answer["error_code"], answer["details"]) == (999, repr(kitchen))


async def test_a_refusal_names_the_queue_by_its_player(scenario: Scenario) -> None:
    """A user who may not use a queue is refused with the id of its player."""
    kitchen = _kitchen(scenario)
    user = await scenario.mass.webserver.auth.create_user(
        username="bedroom_user", role=UserRole.USER, player_filter=["bedroom"]
    )
    set_current_user(user)
    try:
        with pytest.raises(InsufficientPermissions) as refusal:
            scenario.mass.player_queues.get_queue(_own_queue_id(scenario, kitchen))
    finally:
        set_current_user(None)

    assert str(refusal.value) == f"bedroom_user does not have access to queue {kitchen}"


def _own_queue_id(scenario: Scenario, player_id: str) -> str:
    """
    Return the id the server keeps the queue of a player under.

    :param scenario: The scenario with the player.
    :param player_id: The id of the player.
    """
    return scenario.mass.player_queues.queue_id_for(player_id)


async def _result(
    scenario: Scenario, transport: Transport, user: User, command: str, **args: Any
) -> Any:
    """
    Send a command to the server as the given user and return the result the client gets.

    :param scenario: The scenario whose server takes the command.
    :param transport: The API transport to send the command through.
    :param user: The user the connection is signed in as.
    :param command: The command to send.
    :param args: The arguments of the command.
    """
    return (await _send(scenario, transport, user, command, **args)).result


def _fail_while_serializing(scenario: Scenario, queue: PlayerQueue) -> None:
    """
    Serialize a queue for a client and fail before the serialization ends.

    :param scenario: The scenario whose server holds the queue.
    :param queue: The queue to serialize.
    """
    with api_output_context(scenario.mass, "nl"):
        queue.to_dict()
        raise RuntimeError


def _subscribed_client(scenario: Scenario, user: User) -> WebsocketClientHandler:
    """
    Return a websocket client of the given user that receives the events of the server.

    :param scenario: The scenario whose server sends the events.
    :param user: The user the connection is signed in as.
    """
    client = WebsocketClientHandler(
        scenario.mass.webserver, make_mocked_request("GET", "/ws", app=web.Application())
    )
    client._authenticated_user = user
    client._subscribe_to_events()
    return client


def _received_events(
    client: WebsocketClientHandler, *event_types: EventType
) -> list[dict[str, Any]]:
    """
    Return the events of the given types that a websocket client was sent, as it got them.

    :param client: The websocket client.
    :param event_types: The types of the events to return.
    """
    events = []
    while not client._to_write.empty():
        message = json.loads(client._to_write.get_nowait() or "")
        if message.get("event") in event_types:
            events.append(message)
    return events


async def _save_queue(scenario: Scenario, queue_id: str) -> set[str]:
    """
    Save a queue to the cache and return the queue ids its saved state and items hold.

    :param scenario: The scenario whose server holds the queue.
    :param queue_id: The id of the queue.
    """
    queues = scenario.mass.player_queues
    queue_data = queues._queue_data[queue_id]
    queue_data.last_saved_state = None
    queue_data.items_cache_dirty = True
    await queues._save_queue_to_cache(queue_id)
    state = await scenario.mass.cache.get(
        queue_id, provider=queues.domain, category=CACHE_CATEGORY_PLAYER_QUEUE_STATE
    )
    items = await scenario.mass.cache.get(
        queue_id, provider=queues.domain, category=CACHE_CATEGORY_PLAYER_QUEUE_ITEMS
    )
    assert items
    return {state["queue"]["queue_id"], *(item["queue_id"] for item in items)}
