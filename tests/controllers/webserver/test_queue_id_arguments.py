"""
Tests for naming a queue by the id of its player through the API.

A client sends the id of a player, or a legacy id of it, wherever a command asks for a queue. A
real server with two players takes the commands through the websocket and the HTTP endpoint,
and each command reaches its handler with the id of that player's queue. The playlog keeps the
id of the player.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from music_assistant_models.auth import Scope, UserRole
from music_assistant_models.media_items import Artist, ProviderMapping, Track
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import (
    CONF_LEGACY_IDS,
    CONF_PLAYER_QUEUES,
    CONF_PLAYERS,
    CONF_VALUE_DISABLED,
    CONF_VOLUME_NORMALIZATION,
    DB_TABLE_MEDIA_PROGRESS,
    DB_TABLE_PLAY_HISTORY,
)
from tests.controllers.webserver.test_legacy_player_ids import (
    BEDROOM_DEVICE,
    KITCHEN_DEVICE,
    LEGACY_ID,
    TRANSPORTS,
    Transport,
    _bedroom,
    _kitchen,
    _send,
    _user,
)
from tests.providers.ai_radio.test_queue_dj import DummyQueueDJ
from tests.scenarios.harness import Scenario

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncGenerator


@pytest.fixture
async def scenario(tmp_path: pathlib.Path) -> AsyncGenerator[Scenario]:
    """
    Boot a real server with a kitchen and a bedroom player; the kitchen holds a legacy id.

    :param tmp_path: Temporary directory for the server's storage.
    """
    scenario = Scenario(tmp_path)
    try:
        await scenario.start()
        sonos = await scenario.add_provider("sonos")
        kitchen = sonos.protocol(KITCHEN_DEVICE, "Kitchen")
        await scenario.register(kitchen)
        await scenario.register(sonos.protocol(BEDROOM_DEVICE, "Bedroom"))
        kitchen_id = scenario.single_player(kitchen).player_id
        await scenario.seed_config(
            {CONF_PLAYERS: {kitchen_id: {"values": {CONF_LEGACY_IDS: [LEGACY_ID]}}}}
        )
        yield scenario
    finally:
        await scenario.close()


@TRANSPORTS
@pytest.mark.parametrize("named_by", ["player_id", "legacy_id"])
async def test_queue_command_reaches_the_queue_of_the_named_player(
    scenario: Scenario, transport: Transport, named_by: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queue command sent with a player id, or a legacy id of it, works on that player's queue."""
    kitchen = _kitchen(scenario)
    queue_id = _queue_id(scenario, kitchen)
    user = await _user(scenario, kitchen)
    received = _handler_arguments(scenario, "player_queues/shuffle", monkeypatch)

    reply = await _send(
        scenario,
        transport,
        user,
        "player_queues/shuffle",
        queue_id=kitchen if named_by == "player_id" else LEGACY_ID,
        shuffle_enabled=True,
    )

    assert not reply.refused
    assert [args["queue_id"] for args in received] == [queue_id]
    queue = scenario.mass.player_queues.get(queue_id)
    assert queue is not None
    assert queue.shuffle_enabled


@TRANSPORTS
async def test_transfer_reaches_the_queues_of_both_named_players(
    scenario: Scenario, transport: Transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transfer between two players moves the items between the queues of those players."""
    kitchen = _kitchen(scenario)
    bedroom = _bedroom(scenario)
    user = await _user(scenario, kitchen, bedroom)
    await scenario.play(kitchen)
    queue_ids = (_queue_id(scenario, kitchen), _queue_id(scenario, bedroom))
    received = _handler_arguments(scenario, "player_queues/transfer", monkeypatch)

    reply = await _send(
        scenario,
        transport,
        user,
        "player_queues/transfer",
        source_queue_id=kitchen,
        target_queue_id=bedroom,
        auto_play=False,
    )

    assert not reply.refused
    assert [(args["source_queue_id"], args["target_queue_id"]) for args in received] == [queue_ids]
    assert _queue_items(scenario, kitchen) == 0
    assert _queue_items(scenario, bedroom) == 1


@TRANSPORTS
async def test_queue_settings_of_a_player_are_saved_and_read_for_its_queue(
    scenario: Scenario, transport: Transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queue settings sent with a player id are stored as the settings of that player's queue."""
    kitchen = _kitchen(scenario)
    queue_id = _queue_id(scenario, kitchen)
    admin = await _user(scenario, role=UserRole.ADMIN)
    saved = _handler_arguments(scenario, "config/player_queues/save", monkeypatch)
    read = _handler_arguments(scenario, "config/player_queues/get_value", monkeypatch)

    await _send(
        scenario,
        transport,
        admin,
        "config/player_queues/save",
        queue_id=kitchen,
        values={CONF_VOLUME_NORMALIZATION: CONF_VALUE_DISABLED},
    )
    reply = await _send(
        scenario,
        transport,
        admin,
        "config/player_queues/get_value",
        queue_id=LEGACY_ID,
        key=CONF_VOLUME_NORMALIZATION,
    )

    assert [args["queue_id"] for args in (*saved, *read)] == [queue_id, queue_id]
    assert scenario.mass.config.get(f"{CONF_PLAYER_QUEUES}/{queue_id}/values") == {
        CONF_VOLUME_NORMALIZATION: CONF_VALUE_DISABLED
    }
    assert reply.result == CONF_VALUE_DISABLED


@TRANSPORTS
async def test_play_marked_for_a_player_is_logged_under_the_player(
    scenario: Scenario, transport: Transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A play a client marks for a player reaches its queue, and the playlog keeps the player."""
    kitchen = _kitchen(scenario)
    user = await _user(scenario, kitchen)
    track = _track("marked")
    received = _handler_arguments(scenario, "music/mark_played", monkeypatch)

    reply = await _send(
        scenario, transport, user, "music/mark_played", media_item=track.to_dict(), queue_id=kitchen
    )

    assert not reply.refused
    assert [args["queue_id"] for args in received] == [_queue_id(scenario, kitchen)]
    assert await _logged_players(scenario, track) == {
        DB_TABLE_MEDIA_PROGRESS: [kitchen],
        DB_TABLE_PLAY_HISTORY: [kitchen],
    }


@TRANSPORTS
@pytest.mark.parametrize("named_by", ["player_id", "legacy_id"])
async def test_recently_played_items_of_a_player_are_those_played_on_its_queue(
    scenario: Scenario, transport: Transport, named_by: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recently played items asked for a player are the plays of its queue, no others."""
    kitchen = _kitchen(scenario)
    bedroom = _bedroom(scenario)
    user = await _user(scenario, kitchen, bedroom)
    played: dict[str, str] = {}
    for player_id in (kitchen, bedroom):
        track = await scenario.mass.music.tracks.add_item_to_library(_track(player_id))
        played[player_id] = track.item_id
        await scenario.mass.music.mark_item_played(
            track, queue_id=_queue_id(scenario, player_id), userid=user.user_id
        )
    received = _handler_arguments(scenario, "music/recently_played_items", monkeypatch)

    reply = await _send(
        scenario,
        transport,
        user,
        "music/recently_played_items",
        queue_id=kitchen if named_by == "player_id" else LEGACY_ID,
        media_types=["track"],
    )

    assert [args["queue_id"] for args in received] == [_queue_id(scenario, kitchen)]
    assert [item["item_id"] for item in reply.result] == [played[kitchen]]


@TRANSPORTS
async def test_dj_set_for_a_player_is_armed_on_its_queue(
    scenario: Scenario, transport: Transport, tmp_path: pathlib.Path
) -> None:
    """An AI DJ set for a player is armed on the queue of that player."""
    kitchen = _kitchen(scenario)
    queue_id = _queue_id(scenario, kitchen)
    user = await _user(scenario, kitchen)
    dj = DummyQueueDJ(tmp_path)
    dj.mass = scenario.mass  # type: ignore[assignment]
    scenario.mass.register_api_command(
        "ai_radio/queue_dj/set", dj.set_queue_dj, required_scope=Scope.QUEUES_CONTROL
    )

    reply = await _send(
        scenario, transport, user, "ai_radio/queue_dj/set", queue_id=kitchen, host_id="rick"
    )

    assert not reply.refused
    assert set(dj._dj_queues) == {queue_id}


def _handler_arguments(
    scenario: Scenario, command: str, monkeypatch: pytest.MonkeyPatch
) -> list[dict[str, Any]]:
    """
    Record the arguments the handler of a command is called with, and let it run as usual.

    :param scenario: The scenario whose server holds the command.
    :param command: The command whose handler to watch.
    :param monkeypatch: Restores the handler after the test.
    :return: The arguments of each call, filled in as the handler is called.
    """
    handler = scenario.mass.command_handlers[command]
    target = handler.target
    received: list[dict[str, Any]] = []

    def record(**kwargs: Any) -> Any:
        received.append(kwargs)
        return target(**kwargs)

    monkeypatch.setattr(handler, "target", record)
    return received


async def _logged_players(scenario: Scenario, track: Track) -> dict[str, list[str]]:
    """
    Return the queue ids the playlog and the play history hold for the plays of a track.

    :param scenario: The scenario whose library to read.
    :param track: The track that was played.
    """
    database = scenario.mass.music.database
    return {
        table: [
            row["queue_id"]
            for row in await database.get_rows(
                table, {"item_id": track.item_id, "provider": track.provider}
            )
        ]
        for table in (DB_TABLE_MEDIA_PROGRESS, DB_TABLE_PLAY_HISTORY)
    }


def _queue_id(scenario: Scenario, player_id: str) -> str:
    """
    Return the id of the queue of a player.

    :param scenario: The scenario the player is in.
    :param player_id: The id of the player.
    """
    return scenario.mass.player_queues.queue_id_for(player_id)


def _queue_items(scenario: Scenario, player_id: str) -> int:
    """
    Return the number of items in the queue of a player.

    :param scenario: The scenario the player is in.
    :param player_id: The id of the player.
    """
    queue = scenario.mass.player_queues.get(_queue_id(scenario, player_id))
    assert queue is not None
    return queue.items


def _track(name: str) -> Track:
    """
    Return a track of a music provider that the server does not need to load.

    :param name: What makes the track unique.
    """
    return Track(
        item_id=f"track_{name}",
        provider="test_prov",
        name=f"Track {name}",
        provider_mappings=_test_provider_mapping(f"track_{name}"),
        artists=UniqueList(
            [
                Artist(
                    item_id=f"artist_{name}",
                    provider="test_prov",
                    name=f"Artist {name}",
                    provider_mappings=_test_provider_mapping(f"artist_{name}"),
                )
            ]
        ),
        duration=200,
    )


def _test_provider_mapping(item_id: str) -> set[ProviderMapping]:
    """
    Return the mapping of an item on a music provider that the server does not need to load.

    :param item_id: The id of the item on that provider.
    """
    return {
        ProviderMapping(item_id=item_id, provider_domain="test_prov", provider_instance="test_prov")
    }
