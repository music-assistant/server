"""Tests for the channels a Sendspin player or group is prepared for before it plays."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest

from music_assistant.constants import CONF_OUTPUT_CHANNELS, PlaybackMethod
from music_assistant.controllers.streams.stream_sources import read_stream_source_policy
from music_assistant.providers.sendspin.player import SendspinPlayer

from .test_group_name import _create_group, _protocol
from .test_multi_channel import (
    _add_speaker,
    _player_id,
    # the speaker changes of the multi-channel tests take effect as quickly here
    _quick_speaker_changes,  # noqa: F401
    _sendspin,
    _set_of,
    _wait_for,
)
from .test_multi_channel_wide_set_session import EIGHT_CHANNELS, SIX_CHANNELS
from .test_multi_channel_wide_sets import SPEAKERS_5_1, _compose_wide

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.providers.sendspin.provider import SendspinProvider

PHONE = "client-phone"
TABLET = "client-tablet"
CINEMA = "client-cinema"
FORMATS = {"5.1": SIX_CHANNELS, "7.1": EIGHT_CHANNELS}

pytestmark = pytest.mark.usefixtures("virtual_clock")


async def _add_client(mass: MusicAssistant, client_id: str, layout: str | None = None) -> str:
    """
    Let a Sendspin player connect and return its player id.

    :param client_id: Its client id, whose last part is its name.
    :param layout: The layout it plays in, None for stereo.
    """
    sendspin = _sendspin(mass)
    name = client_id.rsplit("-", maxsplit=1)[-1].title()
    if layout is None:
        await _add_speaker(sendspin, client_id, name)
    else:
        await _add_speaker(sendspin, client_id, name, formats=FORMATS[layout])
        mass.config.set_protocol_value(client_id, CONF_OUTPUT_CHANNELS, layout)
    return _player_id(sendspin, client_id)


def _refresh(mass: MusicAssistant, *player_ids: str) -> None:
    """Refresh what players can be grouped with, which follows their peers with a delay."""
    for player_id in player_ids:
        player = mass.players.get_player(player_id)
        assert player is not None
        player.refresh_state()


def _channels(mass: MusicAssistant, player_id: str) -> int:
    """Return the most channels a track is prepared in for the queue of a player."""
    queue_id = mass.player_queues.queue_id_for(player_id)
    channels = mass.streams.audio.queue_channel_count(queue_id)
    assert read_stream_source_policy(mass, queue_id).surround is (channels > 2)
    return channels


def _clients_with(sendspin: SendspinProvider, client_id: str) -> set[str]:
    """Return the clients in the Sendspin group of a client."""
    client = sendspin.server_api.get_client(client_id)
    assert client is not None
    return {x.client_id for x in client.group.clients}


async def _form(mass: MusicAssistant, group: Player, *client_ids: str) -> None:
    """Form a sync group as a play does, and wait until its Sendspin group holds the clients."""
    await _protocol(group)._form_syncgroup(new_content=True)
    await _wait_for(lambda: set(client_ids) <= _clients_with(_sendspin(mass), client_ids[0]))


@pytest.fixture(name="continuous", params=[False, True], ids=["per track", "continuous"])
def continuous_fixture(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Let every Sendspin player play track by track, or as one continuous stream."""
    method = PlaybackMethod.CONTINUOUS if request.param else PlaybackMethod.PLAYER_QUEUE
    monkeypatch.setattr(SendspinPlayer, "playback_method", method)
    return cast("bool", request.param)


@pytest.mark.parametrize("layout", ["5.1", None])
async def test_an_idle_player_is_prepared_for_its_own_layout(
    mass: MusicAssistant, continuous: bool, layout: str | None
) -> None:
    """A player that plays nothing is prepared for more than two channels when it has a layout."""
    player_id = await _add_client(mass, CINEMA, layout)

    assert _channels(mass, player_id) == (2 if layout is None else 6 if continuous else 8)


async def test_an_idle_multi_channel_player_is_prepared_for_its_layout(
    mass: MusicAssistant, continuous: bool
) -> None:
    """Speakers that are combined into a 5.1 player are in its group before it plays."""
    player, _ = await _compose_wide(mass, _sendspin(mass), SPEAKERS_5_1)

    assert _channels(mass, player.player_id) == (6 if continuous else 8)


@pytest.mark.parametrize(
    ("layouts", "per_track", "in_one_stream"),
    [
        ((None, None), 2, 2),
        # the leader has the layout, or a member that follows it
        (("5.1", None), 8, 2),
        ((None, "5.1"), 8, 2),
        ((None, "7.1"), 8, 2),
        (("5.1", "5.1"), 8, 6),
        (("7.1", "5.1"), 8, 2),
    ],
)
async def test_an_idle_group_is_prepared_for_what_it_pulls_once_it_is_formed(
    mass: MusicAssistant,
    continuous: bool,
    layouts: tuple[str | None, str | None],
    per_track: int,
    in_one_stream: int,
) -> None:
    """A group without a leader yet is prepared for the channels it pulls when it plays."""
    members = [
        await _add_client(mass, client_id, layout)
        for client_id, layout in zip((PHONE, TABLET), layouts, strict=True)
    ]
    _refresh(mass, *members)
    group = await _create_group(mass, PHONE, TABLET)
    assert _protocol(group).sync_leader is None

    idle = _channels(mass, group.player_id)
    # asking leaves the group as it is
    assert _protocol(group).sync_leader is None
    await _form(mass, group, PHONE, TABLET)

    channels = in_one_stream if continuous else per_track
    assert (idle, _channels(mass, group.player_id)) == (channels, channels)

    await _protocol(group)._dissolve_syncgroup()
    await _wait_for(lambda: _clients_with(_sendspin(mass), PHONE) == {PHONE})
    assert _channels(mass, group.player_id) == channels


@pytest.mark.parametrize("set_leads", [True, False])
async def test_an_idle_group_with_a_multi_channel_player_is_prepared_for_its_layout(
    mass: MusicAssistant, continuous: bool, set_leads: bool
) -> None:
    """The speakers of a multi-channel player count as that player in a group to be."""
    sendspin = _sendspin(mass)
    player, _ = await _compose_wide(mass, sendspin, SPEAKERS_5_1)
    phone = await _add_client(mass, PHONE)
    _refresh(mass, player.player_id, phone)
    member_ids = [player.player_id, phone] if set_leads else [phone, player.player_id]
    group = await mass.players.create_group_player("sync_group", "Everywhere", member_ids, True)

    idle = _channels(mass, group.player_id)
    await _form(mass, group, PHONE, _set_of(sendspin, player).protocol_id, *SPEAKERS_5_1)

    channels = 2 if continuous else 8
    assert (idle, _channels(mass, group.player_id)) == (channels, channels)


async def test_a_member_that_can_not_play_does_not_count_for_an_idle_group(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 5.1 member that is away when the group is asked does not make it a surround group."""
    monkeypatch.setattr(SendspinPlayer, "playback_method", PlaybackMethod.PLAYER_QUEUE)
    phone, cinema = await _add_client(mass, PHONE), await _add_client(mass, CINEMA, "5.1")
    _refresh(mass, phone, cinema)
    group = await _create_group(mass, PHONE, CINEMA)
    assert _channels(mass, group.player_id) == 8
    protocol = cast("SendspinPlayer", _sendspin(mass).get_protocol(CINEMA))
    protocol._attr_available = False
    _refresh(mass, cinema, phone)

    assert _channels(mass, group.player_id) == 2
