"""
Tests for the position a Sonos speaker reports while it plays a stream from its stream url.

A speaker that plays a radio station, a live source or a queue in flow mode from its stream url
starts its count at 0 again at every new title in the stream. The position Music Assistant reports
runs on from the start of the load, so the queue, the titles and the UI follow what the listener
hears.
"""

import asyncio
import time
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from aiosonos.api.models import MusicService
from aiosonos.api.models import PlayBackState as SonosPlayBackState
from music_assistant_models.enums import MediaType, PlaybackState

from music_assistant.constants import (
    CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
    CONF_PLAYBACK_QUALITY,
    CONF_RADIO_PLAYBACK_QUALITY,
)
from music_assistant.providers.sonos.player import SonosPlayer
from tests.providers.sonos.test_player import _actions, _connected_player
from tests.providers.sonos.test_session_and_announcements import _session_error
from tests.providers.sonos.test_stream_route import _make_speaker, _media

PLAYING = SonosPlayBackState.PLAYBACK_STATE_PLAYING
BUFFERING = SonosPlayBackState.PLAYBACK_STATE_BUFFERING

pytestmark = pytest.mark.usefixtures("virtual_clock")


def _speaker(monkeypatch: pytest.MonkeyPatch, *, flow_mode: bool = False) -> SonosPlayer:
    """
    Create a speaker that reports its state and plays every stream without an end compressed.

    :param monkeypatch: The fixture that sets the flow mode of the speaker.
    :param flow_mode: Whether the speaker plays its queue in flow mode.
    """
    speaker, group = _make_speaker(monkeypatch, flow_mode=flow_mode)
    _set_radio_quality(speaker, "compressed")
    speaker._sleeps = False
    speaker._own_airplay_session = False
    speaker._reported_bonded_ids = set()
    speaker._attr_group_members = []
    speaker._attr_can_group_with = set()
    speaker._attr_source_list = []
    speaker._attr_active_source = None
    speaker._attr_current_media = None
    speaker._attr_playback_state = PlaybackState.IDLE
    speaker.discovery_info = cast(
        "Any", {"device": {"modelDisplayName": "Era 100", "capabilities": ["PLAYBACK"]}}
    )
    speaker.update_state = MagicMock()  # type: ignore[misc, method-assign]
    client = cast("MagicMock", speaker.client)
    client.player.is_coordinator = True
    client.player.group_members = [speaker.protocol_id]
    client.player.is_stereo_pair = False
    group.container_type = None
    group.active_service = MusicService.MUSIC_ASSISTANT
    group.playback_metadata = {}
    group.playback_actions = _actions({})
    group.playback_item_id = None
    return speaker


def _set_radio_quality(speaker: SonosPlayer, radio_quality: str) -> None:
    """
    Pick the playback quality the speaker gets radio in, with compressed for everything else.

    :param speaker: The speaker.
    :param radio_quality: The playback quality picked for radio.
    """
    settings = {
        CONF_PLAYBACK_QUALITY: "compressed",
        CONF_LIVE_SOURCE_PLAYBACK_QUALITY: "compressed",
        CONF_RADIO_PLAYBACK_QUALITY: radio_quality,
    }
    cast("MagicMock", speaker.config).get_value = MagicMock(
        side_effect=lambda key, default=None: settings.get(key) or default
    )


def _report(group: MagicMock, state: SonosPlayBackState, seconds: float) -> None:
    """
    Let a group report a playback status, read as the speaker's client reads it.

    :param group: The group, as its coordinator's connection holds it.
    :param state: The playback state the status names.
    :param seconds: The position the status names.
    """
    reported_at = time.time()
    group.playback_state = state
    # the client counts on from the status while the speaker plays
    type(group).position = property(
        lambda _group: seconds + (time.time() - reported_at if state == PLAYING else 0)
    )


def _read(*speakers: SonosPlayer) -> None:
    """Let each speaker read what its group reports, in the given order."""
    for speaker in speakers:
        speaker.update_attributes()


async def _play_until_a_new_title(speaker: SonosPlayer, *members: SonosPlayer) -> None:
    """
    Let a speaker that just loaded a stream play it, and start its count anew at a new title.

    As measured on a Sonos Move 2: one status as the stream starts, none while it plays on, and
    one at 0:00 as the next title plays, 60 seconds in.

    :param speaker: The speaker that loaded the stream.
    :param members: The members of its group, which read each report too, the one at the new
        title before the speaker does.
    """
    group = cast("MagicMock", speaker.client.player.group)
    _report(group, BUFFERING, 0)
    _read(speaker, *members)
    await asyncio.sleep(3)
    _report(group, PLAYING, 0.35)
    _read(speaker, *members)
    await asyncio.sleep(60)
    _report(group, PLAYING, 0.01)
    _read(*members, speaker)


@pytest.mark.parametrize(
    ("media_type", "flow_mode"),
    [(MediaType.RADIO, False), (MediaType.AUDIO_SOURCE, False), (MediaType.TRACK, True)],
    ids=["radio", "live_source", "flow_mode"],
)
async def test_the_position_runs_on_when_the_speaker_counts_anew_at_a_new_title(
    monkeypatch: pytest.MonkeyPatch, media_type: MediaType, flow_mode: bool
) -> None:
    """A stream without an end counts on over the titles, from the start of the load."""
    speaker = _speaker(monkeypatch, flow_mode=flow_mode)
    group = cast("MagicMock", speaker.client.player.group)
    await speaker.play_media(_media(media_type))

    await _play_until_a_new_title(speaker)

    assert speaker.elapsed_time == pytest.approx(60.35, abs=0.01)
    await asyncio.sleep(55)
    assert speaker.corrected_elapsed_time == pytest.approx(115.35, abs=0.01)
    _report(group, PLAYING, 0)
    _read(speaker)
    assert speaker.elapsed_time == pytest.approx(115.35, abs=0.01)
    # a status that puts the count a little back is a correction, no new title
    await asyncio.sleep(10)
    _report(group, PLAYING, 8)
    _read(speaker)
    assert speaker.elapsed_time == pytest.approx(123.35, abs=0.01)


async def test_a_new_load_starts_the_count_at_0(monkeypatch: pytest.MonkeyPatch) -> None:
    """Playing the station again counts from 0, also past a last report of the replaced stream."""
    speaker = _speaker(monkeypatch)
    group = cast("MagicMock", speaker.client.player.group)
    await speaker.play_media(_media(MediaType.RADIO))
    await _play_until_a_new_title(speaker)
    await asyncio.sleep(200)
    assert speaker.corrected_elapsed_time == pytest.approx(260.35, abs=0.01)

    await speaker.play_media(_media(MediaType.RADIO))
    # the speaker reports the stream it replaced once more, before the one it loaded
    _read(speaker)
    _report(group, BUFFERING, 0)
    _read(speaker)
    _report(group, PLAYING, 0.4)
    _read(speaker)

    assert speaker.elapsed_time == pytest.approx(0.4, abs=0.01)


async def test_a_track_after_the_station_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """The position in a track goes back with a seek, and is not counted on."""
    speaker = _speaker(monkeypatch)
    group = cast("MagicMock", speaker.client.player.group)
    await speaker.play_media(_media(MediaType.RADIO))
    await _play_until_a_new_title(speaker)
    assert speaker.elapsed_time == pytest.approx(60.35, abs=0.01)

    await speaker.play_media(_media(MediaType.TRACK))
    _report(group, PLAYING, 100)
    _read(speaker)
    _report(group, PLAYING, 20)
    _read(speaker)

    group.play_cloud_queue.assert_awaited_once()
    assert speaker.elapsed_time == pytest.approx(20, abs=0.01)


async def test_a_lossless_station_as_live_hls_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A station out of the cloud queue carries no titles, so its count is taken as reported."""
    speaker = _speaker(monkeypatch)
    group = cast("MagicMock", speaker.client.player.group)
    await speaker.play_media(_media(MediaType.RADIO))
    await _play_until_a_new_title(speaker)
    assert speaker.elapsed_time == pytest.approx(60.35, abs=0.01)
    _set_radio_quality(speaker, "lossless_compressed")

    await speaker.play_media(_media(MediaType.RADIO))
    await _play_until_a_new_title(speaker)

    group.play_cloud_queue.assert_awaited_once()
    assert speaker.elapsed_time == pytest.approx(0.01, abs=0.01)


async def test_a_member_of_the_group_reports_the_count_of_its_coordinator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member reads the group through its coordinator, also when it reads first."""
    speaker = _speaker(monkeypatch)
    member, mass, client = _connected_player()
    client.player.is_coordinator = False
    client.player.group.coordinator_id = speaker.protocol_id
    mass.players.get_protocol.return_value = speaker
    await speaker.play_media(_media(MediaType.RADIO))

    await _play_until_a_new_title(speaker, member)

    assert member.elapsed_time == pytest.approx(60.35, abs=0.01)
    assert speaker.elapsed_time == pytest.approx(60.35, abs=0.01)


async def test_a_source_the_sonos_app_starts_over_the_station_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once another app took the speaker over, the position of what it plays is not counted on."""
    speaker = _speaker(monkeypatch)
    group = cast("MagicMock", speaker.client.player.group)
    await speaker.play_media(_media(MediaType.RADIO))
    await _play_until_a_new_title(speaker)
    assert speaker.elapsed_time == pytest.approx(60.35, abs=0.01)

    speaker._on_session_error(_session_error("ERROR_SESSION_EVICTED", "stream-session"))
    group.active_service = MusicService.SPOTIFY
    _report(group, PLAYING, 100)
    _read(speaker)
    _report(group, PLAYING, 20)
    _read(speaker)

    assert speaker.elapsed_time == pytest.approx(20, abs=0.01)
