"""
Tests of the websocket API of Sendspin multi-channel players.

They talk to the server over a real connection, so they run on the real clock, not on the virtual
clock of the other multi-channel tests.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from music_assistant_models.auth import UserRole
from music_assistant_models.enums import ChannelLayout, SpeakerChannel

from .test_multi_channel import (
    CENTER,
    DEN,
    LEFT,
    MONO_FORMAT,
    RIGHT,
    SPEAKER_FORMAT,
    SUB,
    _add_speaker,
    _compose,
    _group_client_ids,
    _player_id,
    # the speaker changes of the multi-channel tests take effect as quickly here
    _quick_speaker_changes,  # noqa: F401
    _sendspin,
    _set_of,
    _wait_for,
)

if TYPE_CHECKING:
    from aiohttp import ClientWebSocketResponse

    from music_assistant.mass import MusicAssistant


async def test_a_set_is_combined_through_the_websocket_api(mass: MusicAssistant) -> None:
    """A client combines speakers over the websocket API, naming each channel by its name."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left")
    await _add_speaker(sendspin, RIGHT, "Kitchen right")
    user = await mass.webserver.auth.create_user(username="admin_user", role=UserRole.ADMIN)
    token = await mass.webserver.auth.create_token(user, "test")

    async with mass.http_session_no_ssl.ws_connect(
        f"{mass.webserver.internal_base_url}/ws"
    ) as client:
        await client.receive_json(timeout=10)
        assert "result" in await _send(client, "auth", token=token)
        answer = await _send(
            client,
            "players/create_multi_channel_player",
            provider="sendspin",
            name="Kitchen",
            members={
                _player_id(sendspin, LEFT): "front_left",
                _player_id(sendspin, RIGHT): "front_right",
            },
        )

    assert (answer["result"]["type"], answer["result"]["channel_layout"]) == (
        "multi_channel",
        "stereo",
    )
    player = mass.players.get_player(answer["result"]["player_id"])
    assert player is not None
    await _wait_for(lambda: {LEFT, RIGHT} <= _group_client_ids(_set_of(sendspin, player)))
    assert sendspin.speaker_output(RIGHT).channels == (SpeakerChannel.FRONT_RIGHT,)


async def test_the_layouts_are_listed_through_the_websocket_api(mass: MusicAssistant) -> None:
    """A client gets the layouts a set can have, each with its channels in order."""
    user = await mass.webserver.auth.create_user(username="admin_user", role=UserRole.ADMIN)
    token = await mass.webserver.auth.create_token(user, "test")

    async with mass.http_session_no_ssl.ws_connect(
        f"{mass.webserver.internal_base_url}/ws"
    ) as client:
        await client.receive_json(timeout=10)
        assert "result" in await _send(client, "auth", token=token)
        answer = await _send(client, "players/multi_channel_layouts", provider="sendspin")

    assert answer["result"] == {
        "stereo": ["front_left", "front_right"],
        "2.1": ["front_left", "front_right", "lfe"],
        "1.1": ["front_center", "lfe"],
        "3.0": ["front_left", "front_right", "front_center"],
        "3.1": ["front_left", "front_right", "front_center", "lfe"],
        "4.0": ["front_left", "front_right", "side_left", "side_right"],
        "4.1": ["front_left", "front_right", "lfe", "side_left", "side_right"],
        "5.0": ["front_left", "front_right", "front_center", "side_left", "side_right"],
        "5.1": ["front_left", "front_right", "front_center", "lfe", "side_left", "side_right"],
        "7.1": [
            "front_left",
            "front_right",
            "front_center",
            "lfe",
            "side_left",
            "side_right",
            "back_left",
            "back_right",
        ],
    }
    assert list(answer["result"]) == [
        "stereo",
        "2.1",
        "1.1",
        "3.0",
        "3.1",
        "4.0",
        "4.1",
        "5.0",
        "5.1",
        "7.1",
    ]


async def test_the_candidates_are_listed_through_the_websocket_api(mass: MusicAssistant) -> None:
    """A client gets the players that can go up in a new set over the websocket API."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, LEFT, "Kitchen left")
    await _add_speaker(sendspin, RIGHT, "Kitchen right")
    user = await mass.webserver.auth.create_user(username="admin_user", role=UserRole.ADMIN)
    token = await mass.webserver.auth.create_token(user, "test")

    async with mass.http_session_no_ssl.ws_connect(
        f"{mass.webserver.internal_base_url}/ws"
    ) as client:
        await client.receive_json(timeout=10)
        assert "result" in await _send(client, "auth", token=token)
        answer = await _send(client, "players/multi_channel_candidates", provider="sendspin")

    assert sorted(answer["result"]) == sorted(
        [_player_id(sendspin, LEFT), _player_id(sendspin, RIGHT)]
    )


async def test_the_channel_counts_are_listed_through_the_websocket_api(
    mass: MusicAssistant,
) -> None:
    """A client gets how many channels each speaker plays together, one channel for any of them."""
    sendspin = _sendspin(mass)
    six_channels = replace(SPEAKER_FORMAT, channels=6)
    await _add_speaker(sendspin, LEFT, "Kitchen left")
    await _add_speaker(sendspin, RIGHT, "Kitchen right", formats=[MONO_FORMAT])
    await _add_speaker(
        sendspin,
        CENTER,
        "Kitchen bar",
        formats=[six_channels, replace(six_channels, bit_depth=16), SPEAKER_FORMAT],
    )
    user = await mass.webserver.auth.create_user(username="admin_user", role=UserRole.ADMIN)
    token = await mass.webserver.auth.create_token(user, "test")

    async with mass.http_session_no_ssl.ws_connect(
        f"{mass.webserver.internal_base_url}/ws"
    ) as client:
        await client.receive_json(timeout=10)
        assert "result" in await _send(client, "auth", token=token)
        answer = await _send(
            client, "players/multi_channel_candidate_channel_counts", provider="sendspin"
        )

    assert answer["result"] == {
        _player_id(sendspin, LEFT): [1, 2],
        _player_id(sendspin, RIGHT): [1],
        _player_id(sendspin, CENTER): [1, 2, 6],
    }


async def test_a_subwoofer_goes_in_and_out_of_a_set_through_the_websocket_api(
    mass: MusicAssistant,
) -> None:
    """A client adds a subwoofer to a set by its channel name, and removes it by its number."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    await _add_speaker(sendspin, SUB, "Kitchen sub")
    user = await mass.webserver.auth.create_user(username="admin_user", role=UserRole.ADMIN)
    token = await mass.webserver.auth.create_token(user, "test")

    async with mass.http_session_no_ssl.ws_connect(
        f"{mass.webserver.internal_base_url}/ws"
    ) as client:
        await client.receive_json(timeout=10)
        assert "result" in await _send(client, "auth", token=token)
        added = await _send(
            client,
            "players/add_multi_channel_speaker",
            player_id=player.player_id,
            speaker=_player_id(sendspin, SUB),
            channel="lfe",
        )
        assert "error_code" not in added
        await _wait_for(lambda: SUB in _group_client_ids(set_protocol))
        assert player.channel_layout == ChannelLayout.LAYOUT_2_1
        removed = await _send(
            client,
            "players/remove_multi_channel_speaker",
            player_id=player.player_id,
            number=3,
        )

    assert "error_code" not in removed
    state = mass.players.get_player(player.player_id)
    assert state is not None
    assert state.channel_layout == ChannelLayout.STEREO
    assert sendspin.multi_channel_player_of(SUB) is None


async def test_a_speaker_gets_one_channel_or_a_list_of_channels_through_the_websocket_api(
    mass: MusicAssistant,
) -> None:
    """A client names the channel of a speaker, or lists the channels of one that plays two."""
    sendspin = _sendspin(mass)
    await _add_speaker(sendspin, CENTER, "Kitchen center")
    await _add_speaker(sendspin, SUB, "Kitchen sub")
    await _add_speaker(sendspin, DEN, "Den")
    user = await mass.webserver.auth.create_user(username="admin_user", role=UserRole.ADMIN)
    token = await mass.webserver.auth.create_token(user, "test")

    async with mass.http_session_no_ssl.ws_connect(
        f"{mass.webserver.internal_base_url}/ws"
    ) as client:
        await client.receive_json(timeout=10)
        assert "result" in await _send(client, "auth", token=token)
        created = await _send(
            client,
            "players/create_multi_channel_player",
            provider="sendspin",
            name="Kitchen",
            members={
                _player_id(sendspin, CENTER): ["front_left", "front_right"],
                _player_id(sendspin, SUB): "lfe",
            },
        )
        added = await _send(
            client,
            "players/add_multi_channel_speaker",
            player_id=created["result"]["player_id"],
            speaker=_player_id(sendspin, DEN),
            channel=["front_left", "front_right"],
        )
        twice = await _send(
            client,
            "players/add_multi_channel_speaker",
            player_id=created["result"]["player_id"],
            speaker=_player_id(sendspin, DEN),
            channel=["lfe", "lfe"],
        )

    assert created["result"]["channel_layout"] == "2.1"
    set_id = sendspin.multi_channel_player_of(CENTER)
    assert set_id is not None
    assert sendspin.speaker_output(SUB).channels == (SpeakerChannel.LFE,)
    values = (mass.config.get_protocol_record(set_id) or {})["values"]
    assert values["speaker_1_channel"] == ["front_left", "front_right"]
    # a second speaker on left and right makes up no layout with the speakers of the set
    assert added["details"] == (
        "These speakers make up none of the layouts a multi-channel player can have."
    )
    # one channel twice in the list of a speaker gets the explanation of its provider
    assert twice["details"] == "Den can play one channel, or left and right together."


async def test_a_second_speaker_is_named_in_the_same_request_through_the_websocket_api(
    mass: MusicAssistant,
) -> None:
    """A client names a second speaker with its channel, or a second number, next to the first."""
    sendspin = _sendspin(mass)
    player, _, _ = await _compose(mass, sendspin)
    set_protocol = _set_of(sendspin, player)
    await _add_speaker(sendspin, SUB, "Kitchen sub")
    await _add_speaker(sendspin, DEN, "Den")
    user = await mass.webserver.auth.create_user(username="admin_user", role=UserRole.ADMIN)
    token = await mass.webserver.auth.create_token(user, "test")

    async with mass.http_session_no_ssl.ws_connect(
        f"{mass.webserver.internal_base_url}/ws"
    ) as client:
        await client.receive_json(timeout=10)
        assert "result" in await _send(client, "auth", token=token)
        added = await _send(
            client,
            "players/add_multi_channel_speaker",
            player_id=player.player_id,
            speaker=_player_id(sendspin, SUB),
            channel="lfe",
            second_speaker=_player_id(sendspin, DEN),
            second_channel="side_left",
        )
        assert sendspin.multi_channel_player_of(SUB) is None
        # the subwoofer alone goes in, which a removal then names with a speaker that has to stay
        alone = await _send(
            client,
            "players/add_multi_channel_speaker",
            player_id=player.player_id,
            speaker=_player_id(sendspin, SUB),
            channel="lfe",
        )
        assert "error_code" not in alone
        removed = await _send(
            client,
            "players/remove_multi_channel_speaker",
            player_id=player.player_id,
            number=3,
            second_number=1,
        )

    # a pair has no layout with a subwoofer and one surround speaker, and a 2.1 set none with
    # two speakers gone
    assert added["details"] == (
        "These speakers make up none of the layouts a multi-channel player can have."
    )
    assert removed["details"] == (
        "Without Kitchen left, Kitchen sub the other speakers make up no multi-channel player. "
        "Take the player apart instead."
    )
    assert sendspin.multi_channel_player_of(SUB) == set_protocol.protocol_id


async def _send(client: ClientWebSocketResponse, command: str, **args: Any) -> dict[str, Any]:
    """
    Send a command over the websocket API and return the answer to it.

    :param client: The connected client.
    :param command: The command.
    :param args: Its arguments.
    """
    message_id = uuid4().hex
    await client.send_json({"message_id": message_id, "command": command, "args": args})
    while True:
        message: dict[str, Any] = await client.receive_json(timeout=10)
        if message.get("message_id") == message_id:
            return message
