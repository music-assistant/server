"""Tests for mapping the state of a Samsung WAM speaker onto its player."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import PlaybackState
from pywam.lib.exceptions import PywamError

from music_assistant.constants import ATTR_ANNOUNCEMENT_IN_PROGRESS
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)
from music_assistant.providers.samsung_wam.features.state_sync.mapper import StateSyncMapper
from music_assistant.providers.samsung_wam.features.state_sync.models import (
    WamSpeakerAttributes,
)
from music_assistant.providers.samsung_wam.player import WamPlayer
from tests.common import use_real_create_task

from .conftest import LEADER_MAC, MAC_ADDRESS, speaker_attributes

# speaker commands retry after a wait, which these tests skip
pytestmark = pytest.mark.usefixtures("no_retry_wait")

HANDLER = "music_assistant.providers.samsung_wam.features.state_sync.handler"


def test_aux_and_optical_are_marked_as_inputs() -> None:
    """AUX and Optical are inputs, the other known sources are not, unknown ones are left out."""
    player = MagicMock()
    attributes = WamSpeakerAttributes(
        mac="AA:BB:CC:DD:EE:FF",
        name="Speaker",
        model=None,
        software_version=None,
        source="Wi-Fi",
        source_list=["Wi-Fi", "HDMI", "Bluetooth", "AUX", "Optical", "TV SoundConnect"],
        group_leader_mac=None,
        is_group_child=False,
        volume=None,
        muted=None,
        play_status=None,
    )

    StateSyncMapper.apply_attributes_to_player(
        cast("WamPlayer", player), attributes, group_children=set(), stream_active=False
    )

    assert {x.id: x.is_input for x in player._attr_source_list} == {
        "Wi-Fi": False,
        "Bluetooth": False,
        "AUX": True,
        "Optical": True,
        "TV SoundConnect": False,
    }


@pytest.mark.parametrize(
    ("play_status", "expected"),
    [
        ("play", PlaybackState.PLAYING),
        ("pause", PlaybackState.PAUSED),
        ("buffering", PlaybackState.IDLE),
    ],
)
def test_playback_state_follows_the_speaker(
    player: WamPlayer, play_status: str, expected: PlaybackState
) -> None:
    """The speaker's play status maps onto the player, anything unknown counts as idle."""
    StateSyncMapper.apply_attributes_to_player(
        player, _attributes(play_status=play_status), group_children=set(), stream_active=False
    )

    assert player.playback_state == expected


@pytest.mark.parametrize(("stream_active", "expected"), [(True, MAC_ADDRESS), (False, "Bluetooth")])
def test_active_source_is_our_stream_while_it_plays(
    player: WamPlayer, stream_active: bool, expected: str
) -> None:
    """While our stream plays the player itself is the source, otherwise the speaker's input."""
    StateSyncMapper.apply_attributes_to_player(
        player, _attributes(source="Bluetooth"), group_children=set(), stream_active=stream_active
    )

    assert player.active_source == expected


def test_missing_volume_and_mute_keep_the_last_known(player: WamPlayer) -> None:
    """A snapshot without volume or mute keeps the values the player already had."""
    StateSyncMapper.apply_attributes_to_player(
        player, _attributes(volume=35, muted=True), group_children=set(), stream_active=False
    )
    StateSyncMapper.apply_attributes_to_player(
        player, _attributes(volume=None, muted=None), group_children=set(), stream_active=False
    )

    assert player.volume_level == 35
    assert player.volume_muted is True


def test_a_group_leader_lists_its_members(player: WamPlayer) -> None:
    """A leader lists itself first and then its members, and follows nobody."""
    StateSyncMapper.apply_attributes_to_player(
        player,
        _attributes(),
        group_children={"AA:BB:CC:00:00:09", "AA:BB:CC:00:00:03"},
        stream_active=False,
    )

    assert player.group_members == [MAC_ADDRESS, "AA:BB:CC:00:00:03", "AA:BB:CC:00:00:09"]
    assert player.synced_to is None


def test_a_group_member_follows_its_leader(player: WamPlayer) -> None:
    """A member follows its leader and lists no members of its own."""
    StateSyncMapper.apply_attributes_to_player(
        player,
        _attributes(is_group_child=True, group_leader_mac=LEADER_MAC),
        group_children={"AA:BB:CC:00:00:03"},
        stream_active=False,
    )

    assert player.synced_to == LEADER_MAC
    assert player.group_members == []


def test_missing_raw_values_become_defaults(speaker: MagicMock) -> None:
    """Values pywam does not know yet become safe defaults."""
    speaker.attribute = speaker_attributes(
        mac=None,
        name=None,
        model=None,
        software_version=None,
        source=None,
        source_list=[],
        master_mac=None,
        is_slave=None,
        volume=None,
        muted=None,
        _playstatus=None,
    )

    attributes = StateSyncMapper.create_speaker_attributes(speaker)

    assert attributes == WamSpeakerAttributes(
        mac="",
        name="Unknown",
        model=None,
        software_version=None,
        source=None,
        source_list=[],
        group_leader_mac=None,
        is_group_child=False,
        volume=None,
        muted=None,
        play_status=None,
    )


async def test_switching_to_bluetooth_ends_our_stream(
    player: WamPlayer, speaker: MagicMock
) -> None:
    """When the speaker switches to Bluetooth by itself, our queue and its open stream end."""
    use_real_create_task(player.mass)
    player.stream_active = True
    speaker.attribute = speaker_attributes(source="Bluetooth")
    speaker.select_source.side_effect = lambda source: setattr(speaker.attribute, "source", source)

    player.state_sync.refresh_state()
    await asyncio.gather(*cast("MagicMock", player.mass)._tracked_tasks.values())

    assert player.stream_active is False
    assert player.active_source == "Bluetooth"
    cast("AsyncMock", player.mass.player_queues.stop).assert_awaited_once_with("kitchen")
    # the speaker only drops our stream after briefly going back to Wi-Fi and pausing
    assert [call.args[0] for call in speaker.select_source.await_args_list] == [
        "Wi-Fi",
        "Bluetooth",
    ]
    speaker.cmd_pause.assert_awaited_once()
    # set on the switch, and once more after the detour over Wi-Fi
    set_source = cast("MagicMock", player.player).set_active_mass_source
    assert set_source.call_args_list == [call("Bluetooth"), call("Bluetooth")]


def test_the_named_item_lasts_as_long_as_our_stream(player: WamPlayer, speaker: MagicMock) -> None:
    """The item stays named at the end of its track, and is dropped once our stream is not on."""
    media = MagicMock()
    player._attr_current_media = media
    player.stream_active = True
    speaker.attribute = speaker_attributes(_playstatus="stop")

    player.state_sync.refresh_state()

    assert player.playback_state == PlaybackState.IDLE
    assert player.current_media is media

    # a stop, or an input chosen on the speaker or in Music Assistant
    player.stream_active = False
    player.state_sync.refresh_state()

    assert player.current_media is None


def test_staying_on_wifi_keeps_our_stream(player: WamPlayer) -> None:
    """A refresh while the speaker stays on Wi-Fi changes nothing about our stream."""
    player.stream_active = True

    player.state_sync.refresh_state()

    assert player.stream_active is True
    assert player.active_source == MAC_ADDRESS
    assert not cast("MagicMock", player.mass).started_tasks


@pytest.mark.parametrize(
    ("playtime", "announcement", "expected"),
    [("42.5", False, 42.5), ("42.5", True, None), ("n/a", False, None)],
    ids=["normal", "announcement", "unreadable"],
)
def test_speaker_event_updates_the_elapsed_time(
    player: WamPlayer, playtime: str, announcement: bool, expected: float | None
) -> None:
    """A readable play time event moves the elapsed time, except while an announcement plays."""
    cast("MagicMock", player.player).extra_data = (
        {ATTR_ANNOUNCEMENT_IN_PROGRESS: True} if announcement else {}
    )

    player.state_sync.on_speaker_event(SimpleNamespace(data={"playtime": playtime}))

    assert player.elapsed_time == expected


async def test_poll_reads_the_play_time_of_a_playing_speaker(
    player: WamPlayer, speaker: MagicMock
) -> None:
    """A poll of a playing speaker that answers again fetches the play position and comes back."""
    player._attr_playback_state = PlaybackState.PLAYING
    player._attr_available = False
    speaker.client.request.side_effect = [None, SimpleNamespace(data={"playtime": "120"})]

    await player.state_sync.poll()

    assert speaker.client.request.await_count == 2
    assert player.elapsed_time == 120
    # a speaker that answers again is shown as back online
    assert player.available is True


async def test_unreachable_speaker_is_marked_unavailable(
    player: WamPlayer, speaker: MagicMock
) -> None:
    """A speaker that stops answering is disconnected and shown as unavailable and idle."""
    player._attr_playback_state = PlaybackState.PLAYING
    player.stream_active = True
    speaker.client.request.side_effect = PywamError("no answer")

    await player.state_sync.poll()

    assert player.available is False
    assert player.playback_state == PlaybackState.IDLE
    assert player.stream_active is False
    speaker.disconnect.assert_awaited()


async def test_a_group_member_does_not_end_the_stream(
    player: WamPlayer, speaker: MagicMock
) -> None:
    """A speaker that follows a group leader leaves the stream to its leader."""
    player.synced_to_internal = LEADER_MAC

    await player.state_sync._terminate_wifi_stream("Bluetooth")

    speaker.select_source.assert_not_awaited()


async def test_poll_reconnects_a_disconnected_speaker(
    player: WamPlayer, speaker: MagicMock
) -> None:
    """A poll that finds the speaker gone shows it as unavailable and connects to it again."""
    player._attr_playback_state = PlaybackState.PLAYING
    player.stream_active = True
    speaker.is_connected = False
    reconnected = MagicMock()
    for command in ("connect", "update", "disconnect"):
        setattr(reconnected, command, AsyncMock())
    reconnected.client.request = AsyncMock()
    reconnected.attribute = speaker_attributes()

    with patch(f"{HANDLER}.Speaker", return_value=reconnected):
        await player.state_sync.poll()

    reconnected.connect.assert_awaited_once()
    assert player.speaker is reconnected
    assert player.available is True
    # the playback that was cut off is not shown as still running
    assert player.playback_state == PlaybackState.IDLE
    assert player.stream_active is False
    speaker.disconnect.assert_awaited()


async def test_reconnect_within_a_user_command_runs_as_the_server(
    player: WamPlayer, speaker: MagicMock
) -> None:
    """A speaker reconnected by a user's command reports to the server, not to that user."""
    speaker.is_connected = False
    connecting_users: list[User | None] = []
    reconnected = MagicMock()
    reconnected.connect = AsyncMock(side_effect=lambda: connecting_users.append(get_current_user()))
    reconnected.update = AsyncMock()
    reconnected.disconnect = AsyncMock()
    reconnected.attribute = speaker_attributes()

    with (
        patch(f"{HANDLER}.Speaker", return_value=reconnected),
        user_auth_context(User(user_id="user-a", username="a", role=UserRole.USER)),
    ):
        await player.state_sync.ensure_speaker_connected()

    assert connecting_users == [None]
    assert player.speaker is reconnected


async def test_reconnect_to_another_speaker_is_refused(player: WamPlayer) -> None:
    """A speaker that answers on the address with another MAC address is disconnected again."""
    stranger = MagicMock()
    stranger.connect = AsyncMock()
    stranger.update = AsyncMock()
    stranger.disconnect = AsyncMock()
    stranger.attribute = speaker_attributes(mac="AA:BB:CC:00:00:99")
    old_speaker = player.speaker

    with (
        patch(f"{HANDLER}.Speaker", return_value=stranger),
        pytest.raises(ConnectionError, match="MAC address"),
    ):
        await player.state_sync._reconnect_speaker()

    stranger.disconnect.assert_awaited_once()
    assert player.speaker is old_speaker


def _attributes(**overrides: Any) -> WamSpeakerAttributes:
    """
    Return a speaker snapshot of a Wi-Fi speaker playing on its own.

    :param overrides: Fields to replace.
    """
    fields: dict[str, Any] = {
        "mac": MAC_ADDRESS,
        "name": "Kitchen",
        "model": None,
        "software_version": None,
        "source": "Wi-Fi",
        "source_list": ["Wi-Fi"],
        "group_leader_mac": None,
        "is_group_child": False,
        "volume": 20,
        "muted": False,
        "play_status": "play",
    }
    fields.update(overrides)
    return WamSpeakerAttributes(**fields)
