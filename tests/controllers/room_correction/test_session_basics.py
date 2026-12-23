"""Tests for starting, following and ending a room correction session and its capture client."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING, Any

import pytest
from aiohttp import WSMsgType
from music_assistant_models.auth import UserRole
from music_assistant_models.enums import PlayerType
from music_assistant_models.errors import (
    ActionUnavailable,
    InsufficientPermissions,
    InvalidCommand,
)

from music_assistant.controllers.room_correction import capture as capture_module
from music_assistant.controllers.room_correction.constants import (
    CAPTURE_ROUTE,
    ERROR_MESSAGES,
    ErrorCode,
    SessionState,
)
from music_assistant.controllers.webserver.helpers.ws_handshake import REJECTED_CLOSE_CODE
from tests.common import as_user
from tests.controllers.room_correction.common import (
    PLAYER_ID,
    PlayerDouble,
    add_second_player,
    capture_hello,
    capture_server,
    connect_capture,
    next_event,
    start_session,
)

if TYPE_CHECKING:
    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.mass import MusicAssistant


async def test_command_error_gives_clients_its_code(
    controller: RoomCorrectionController,
) -> None:
    """Clients read the error code from the error data, the message is translated for people."""
    with pytest.raises(InvalidCommand) as err:
        controller.get_session("unknown")

    assert err.value.data == {"code": ErrorCode.UNKNOWN_SESSION}
    assert (err.value.translation_key, err.value.translation_owner) == (
        "unknown_session",
        "core.room_correction",
    )
    assert str(err.value) == "This measurement does not exist."


async def test_second_start_is_refused_with_the_running_session(
    controller: RoomCorrectionController,
) -> None:
    """A start for a player that has a session names that session instead of ending it."""
    results = await asyncio.gather(
        controller.start_session(PLAYER_ID),
        controller.start_session(PLAYER_ID),
        return_exceptions=True,
    )

    (session,) = controller.list_sessions(PLAYER_ID)
    (refused,) = [result for result in results if isinstance(result, InvalidCommand)]
    assert refused.data == {"code": ErrorCode.SESSION_EXISTS, "session_id": session.session_id}


async def test_player_that_plays_with_the_dsp_of_another_is_not_measured(
    mass: MusicAssistant, controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync group takes the DSP of its first member, which the measurement could not bypass."""
    monkeypatch.setattr(mass.config, "get_player_dsp_config_id", lambda _player_id: "first_member")

    with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.GROUPED_PLAYER]):
        await controller.start_session(PLAYER_ID)


async def test_new_session_tells_the_one_it_replaces_why_it_ended(
    controller: RoomCorrectionController,
) -> None:
    """Starting a session for the same player cancels the earlier one with the reason replaced."""
    earlier = await start_session(controller)

    await start_session(controller)

    assert earlier.state == SessionState.CANCELLED
    assert earlier.snapshot().error == ErrorCode.REPLACED


@pytest.mark.parametrize(
    "grouped",
    [
        {"synced_to": "player-2"},
        {"active_group": "group-1"},
        {"group_members": [PLAYER_ID, "player-2"]},
    ],
)
async def test_no_session_starts_on_a_player_that_does_not_play_alone(
    controller: RoomCorrectionController, player: PlayerDouble, grouped: dict[str, Any]
) -> None:
    """A member of a group and a sync leader with followers are told to ungroup first."""
    vars(player.state).update(grouped)

    with pytest.raises(ActionUnavailable, match="Ungroup the player first"):
        await controller.start_session(PLAYER_ID)

    assert controller.sessions == {}


async def test_no_session_starts_on_a_group_player(
    controller: RoomCorrectionController, player: PlayerDouble
) -> None:
    """A group player, whose members stream with their own DSP, starts no session."""
    player.type = PlayerType.GROUP

    with pytest.raises(ActionUnavailable, match=ERROR_MESSAGES[ErrorCode.GROUPED_PLAYER]):
        await controller.start_session(PLAYER_ID)


@pytest.mark.parametrize(
    ("role", "changes", "reason"),
    [
        (None, None, "Authentication failed"),
        (UserRole.GUEST, None, "Not allowed to change player settings"),
        (UserRole.ADMIN, {"session_id": "nothing"}, "unknown_session"),
        (UserRole.ADMIN, {"platform": "windows"}, "Unsupported platform: windows"),
        (UserRole.ADMIN, {"sample_rate": 7999}, "Unsupported sample rate: 7999"),
        (UserRole.ADMIN, {"sample_rate": 48001}, "Unsupported sample rate: 48001"),
    ],
)
async def test_capture_client_that_may_not_or_cannot_capture_is_closed_with_the_reason(
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    role: UserRole | None,
    changes: dict[str, Any] | None,
    reason: str,
) -> None:
    """A failed login, a user without the scope and a hello the server cannot use are refused."""
    data = await controller.start_session(PLAYER_ID)
    hello = None if changes is None else {**capture_hello(data.session_id), **changes}

    async with capture_server(controller, monkeypatch, role) as client:
        ws = await connect_capture(client, hello)
        closing = await ws.receive()

    assert (closing.type, closing.data, closing.extra) == (
        WSMsgType.CLOSE,
        REJECTED_CLOSE_CODE,
        reason,
    )
    assert controller.sessions[data.session_id].capture is None


async def test_a_user_limited_to_other_players_cannot_reach_their_sessions(
    controller: RoomCorrectionController,
) -> None:
    """The session commands refuse a player the user may not use, the list leaves it out."""
    data = await controller.start_session(PLAYER_ID)

    with as_user(["player-2"]):
        with pytest.raises(InsufficientPermissions):
            await controller.start_session(PLAYER_ID, replace=True)
        with pytest.raises(InsufficientPermissions):
            controller.get_session(data.session_id)
        with pytest.raises(InsufficientPermissions):
            await controller.cancel_session(data.session_id)
        hidden = controller.list_sessions()
    with as_user([PLAYER_ID]):
        listed = controller.list_sessions()

    assert hidden == []
    assert [session.session_id for session in listed] == [data.session_id]


async def test_a_user_whose_player_went_under_a_leader_they_may_not_use_can_only_end_it(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commands also need the player that holds the DSP, ending the session only its own."""
    data = await controller.start_session(PLAYER_ID)
    monkeypatch.setattr(
        controller.mass.config, "get_player_dsp_config_id", lambda _player_id: "leader"
    )

    with as_user([PLAYER_ID]):
        with pytest.raises(InsufficientPermissions):
            controller.get_session(data.session_id)
        listed = controller.list_sessions()
        await controller.cancel_session(data.session_id)

    assert listed == []
    assert data.session_id not in controller.sessions


async def test_capture_client_of_a_user_who_may_not_use_the_leader_is_refused(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The microphone of a session follows the rule of its commands, the leader included."""
    data = await controller.start_session(PLAYER_ID)
    monkeypatch.setattr(
        controller.mass.config, "get_player_dsp_config_id", lambda _player_id: "leader"
    )

    async with capture_server(
        controller, monkeypatch, UserRole.SERVICE, player_filter=[PLAYER_ID]
    ) as client:
        ws = await connect_capture(client, capture_hello(data.session_id))
        closing = await ws.receive()

    assert (closing.type, closing.extra) == (WSMsgType.CLOSE, "Not allowed to use this player")


async def test_capture_client_of_a_user_limited_to_other_players_is_refused(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user who may change player settings but not use the player gets no microphone in."""
    data = await controller.start_session(PLAYER_ID)

    async with capture_server(
        controller, monkeypatch, UserRole.SERVICE, player_filter=["player-2"]
    ) as client:
        ws = await connect_capture(client, capture_hello(data.session_id))
        closing = await ws.receive()

    assert (closing.type, closing.data, closing.extra) == (
        WSMsgType.CLOSE,
        REJECTED_CLOSE_CODE,
        "Not allowed to use this player",
    )
    assert controller.sessions[data.session_id].capture is None


async def test_request_without_a_login_does_not_load_the_capture_module(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The module loads scipy, which stays in memory of a server that never measures a room."""
    monkeypatch.delitem(sys.modules, capture_module.__name__)

    async with capture_server(controller, monkeypatch, role=None) as client:
        plain = await client.get(CAPTURE_ROUTE)
        silent = await client.ws_connect(CAPTURE_ROUTE)
        await silent.close()
        await (await connect_capture(client, None)).receive()
    async with capture_server(controller, monkeypatch, role=UserRole.GUEST) as client:
        await (await connect_capture(client, None)).receive()

    assert plain.status == 400
    assert capture_module.__name__ not in sys.modules


async def test_second_capture_client_closes_the_first_and_takes_over(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session has one microphone: a new client ends the earlier one, and the session stays ready."""
    data = await controller.start_session(PLAYER_ID)
    session = controller.sessions[data.session_id]

    async with capture_server(controller, monkeypatch) as client:
        first = await connect_capture(client, capture_hello(data.session_id))
        ready = await first.receive_json()
        second = await connect_capture(
            client, capture_hello(data.session_id, device={"model": "Second"})
        )
        await second.receive_json()
        async for _message in first:
            pass
        taken_over = session.snapshot()

    assert ready == {"type": "ready"}
    assert first.closed
    assert taken_over.state == SessionState.READY
    assert taken_over.capture is not None
    assert (taken_over.capture.connected, taken_over.capture.model) == (True, "Second")


async def test_lost_capture_client_leaves_the_session_waiting_for_a_microphone(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """What a client sends about itself is kept short, and its disconnect asks for a microphone."""
    data = await controller.start_session(PLAYER_ID)

    async with capture_server(controller, monkeypatch) as client:
        ws = await connect_capture(
            client, capture_hello(data.session_id, device={"model": "m" * 200})
        )
        await ws.receive_json()
        connected = (await ws.receive_json())["session"]
        await ws.send_json({"type": "error", "code": "c" * 500})
        waiting = next_event(mass, lambda data: data.state == SessionState.WAITING_FOR_MIC)
        await ws.close()
        lost = await waiting

    assert (connected["state"], len(connected["capture"]["model"])) == ("ready", 64)
    assert lost.capture is not None
    assert lost.capture.connected is False
    reported = [
        record.getMessage() for record in caplog.records if "reported an error" in record.msg
    ]
    assert [message.rsplit(": ", 1)[1] for message in reported] == ["c" * 64]


@pytest.mark.parametrize("merged", [False, True])
async def test_player_that_goes_ends_its_session_and_the_microphone(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """Removing a player or merging it into another tells the client before it is closed."""
    data = await controller.start_session(PLAYER_ID)

    async with capture_server(controller, monkeypatch) as client:
        ws = await connect_capture(client, capture_hello(data.session_id))
        assert await ws.receive_json() == {"type": "ready"}
        assert (await ws.receive_json())["session"]["state"] == SessionState.READY
        if merged:
            controller.move_player_profiles(PLAYER_ID, "player-2")
        else:
            controller.remove_player_profiles(PLAYER_ID)
        async with asyncio.timeout(5):
            messages = [message.json() async for message in ws]

    assert messages[-1] == {"type": "done"}
    assert ws.closed
    assert controller.sessions == {}


async def test_session_that_ends_while_a_microphone_connects_closes_it(
    controller: RoomCorrectionController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client told to start is not attached to a session that ended in between."""
    data = await controller.start_session(PLAYER_ID)
    session = controller.sessions[data.session_id]
    send = capture_module.CaptureConnection.send

    async def _send(self: capture_module.CaptureConnection, message: dict[str, Any]) -> None:
        await send(self, message)
        if message["type"] == "ready":
            await controller.cancel_session(data.session_id)

    monkeypatch.setattr(capture_module.CaptureConnection, "send", _send)

    async with capture_server(controller, monkeypatch) as client, asyncio.timeout(5):
        ws = await connect_capture(client, capture_hello(data.session_id))
        ready = await ws.receive_json()
        closing = await ws.receive()

    assert ready == {"type": "ready"}
    assert (closing.type, closing.extra) == (WSMsgType.CLOSE, "unknown_session")
    assert session.capture is None


async def test_capture_clients_are_capped_across_the_sessions_of_the_server(
    mass: MusicAssistant,
    controller: RoomCorrectionController,
    player: PlayerDouble,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client beyond the cap gets no ring of audio, one that takes over its session does."""
    monkeypatch.setattr(capture_module, "CAPTURE_MAX_CLIENTS", 1)
    add_second_player(mass, player, monkeypatch)
    first = await controller.start_session(PLAYER_ID)
    second = await controller.start_session("player-2")

    async with capture_server(controller, monkeypatch) as client:
        capturing = await connect_capture(client, capture_hello(first.session_id))
        await capturing.receive_json()
        refused = await (await connect_capture(client, capture_hello(second.session_id))).receive()
        taking_over = await connect_capture(client, capture_hello(first.session_id))
        answer = await taking_over.receive_json()

    assert (refused.data, refused.extra) == (REJECTED_CLOSE_CODE, "Too many capture clients")
    assert answer == {"type": "ready"}
    assert controller.sessions[second.session_id].capture is None


async def test_idle_session_is_closed_with_its_code(controller: RoomCorrectionController) -> None:
    """A session nobody sends a command to ends, and tells its clients why."""
    session = await start_session(controller)

    await controller._idle_close(session.session_id)

    assert session.session_id not in controller.sessions
    assert (session.state, session.error) == (SessionState.CANCELLED, ErrorCode.IDLE_CLOSED)
