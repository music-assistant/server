"""Unit tests for the Sonos S1 player."""

from __future__ import annotations

import asyncio
import threading
import time
from functools import partial
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import IdentifierType, MediaType, PlaybackState, PlayerFeature
from music_assistant_models.errors import PlayerCommandFailed
from soco.core import SoCo
from soco.exceptions import SoCoException

from music_assistant.constants import MAIN_ZONE, PlaybackQuality
from music_assistant.mass import MusicAssistant
from music_assistant.models.player import PlayerMedia
from music_assistant.models.player_protocol import PlaybackQuirk
from music_assistant.providers.sonos_s1 import player as player_module
from music_assistant.providers.sonos_s1.constants import (
    AVAILABILITY_TIMEOUT,
    POLL_INTERVAL,
    SOURCE_LINEIN_OF,
    SOURCE_TV,
    SUBSCRIPTION_SERVICES,
    TRANSITION_POLL_INTERVAL,
)
from music_assistant.providers.sonos_s1.helpers import SonosUpdateError
from music_assistant.providers.sonos_s1.player import SonosPlayer

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

STREAM_URL = "http://192.168.1.2:8097/single/sessionabc/queue1/item1/player1.flac"
OTHER_SPEAKER = "RINCON_000E58BBBBBB01400"
LINE_IN_OF_OTHER = f"{SOURCE_LINEIN_OF}{OTHER_SPEAKER}"
OWN_LINE_IN = f"{SOURCE_LINEIN_OF}RINCON_000E58AAAAAA01400"


def _make_soco(uid: str = "RINCON_000E58AAAAAA01400", name: str = "Test Sonos") -> MagicMock:
    """Create a mocked soco device."""
    soco = MagicMock()
    soco.uid = uid
    soco.household_id = "Sonos_household"
    soco.player_name = name
    soco._player_name = name
    soco.ip_address = "127.0.0.1"
    soco.speaker_info = {"model_name": "Sonos Play:1"}
    return soco


@pytest.fixture
def sonos_player() -> SonosPlayer:
    """Create a SonosPlayer with a mocked soco device and provider."""
    provider = MagicMock()
    provider.mass.streams.resolve_stream_url = AsyncMock(return_value=STREAM_URL)
    return SonosPlayer(provider=provider, soco=_make_soco(), fixed_volume=False)


@pytest.fixture
def advance_time(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Hold the time of day still, and return a function that moves it on by some seconds."""
    now = time.time()

    def _advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(time, "time", lambda: now)
    return _advance


@pytest.fixture
async def timer_mass() -> AsyncGenerator[MusicAssistant]:
    """Create a bare MusicAssistant exposing the real call_later/cancel_timer machinery."""
    mass = object.__new__(MusicAssistant)
    mass.loop = asyncio.get_running_loop()
    mass.loop_thread_id = threading.get_ident()
    mass._tracked_timers = {}
    mass._tracked_tasks = {}
    mass.config = MagicMock()
    mass.players = MagicMock()
    yield mass
    for handle in mass._tracked_timers.values():
        handle.cancel()
    for task in mass._tracked_tasks.values():
        task.cancel()


def _make_player(mass: MusicAssistant, uid: str, name: str) -> SonosPlayer:
    """Create a SonosPlayer bound to the given MusicAssistant."""
    provider = MagicMock()
    provider.mass = mass
    provider.topology_condition = asyncio.Condition()
    provider.get_protocol = lambda protocol_id: mass.players.get_protocol(protocol_id)
    provider.protocols = []
    return SonosPlayer(provider=provider, soco=_make_soco(uid, name), fixed_volume=False)


def _poll_id(player: SonosPlayer) -> str:
    """Return the task id that debounces the follow-up poll of the given speaker."""
    return f"sonos_poll_{player.protocol_id}"


def _pending_polls(mass: MusicAssistant) -> list[str]:
    """Return the task ids of all pending speaker polls."""
    return sorted(task_id for task_id in mass._tracked_timers if task_id.startswith("sonos_poll_"))


def _make_media() -> PlayerMedia:
    """Return PlayerMedia as built by the queue controller, with an MA media uri."""
    return PlayerMedia(
        uri="library://track/123",
        media_type=MediaType.TRACK,
        title="Test Track",
        artist="Test Artist",
        album="Test Album",
        duration=180,
        source_id="queue1",
        queue_item_id="item1",
    )


async def test_enqueue_next_media_builds_didl_from_stream_url(
    sonos_player: SonosPlayer,
) -> None:
    """The enqueue metadata res element must contain the stream url, not the MA media uri."""
    await sonos_player.enqueue_next_media(_make_media())
    call_args = sonos_player.soco.avTransport.SetNextAVTransportURI.call_args
    args = dict(call_args.args[0])
    assert args["NextURI"] == STREAM_URL
    assert STREAM_URL in args["NextURIMetaData"]
    assert "library://track/123" not in args["NextURIMetaData"]


async def test_play_media_builds_didl_from_stream_url(sonos_player: SonosPlayer) -> None:
    """The play metadata res element must contain the stream url, not the MA media uri."""
    await sonos_player.play_media(_make_media())
    call_args = sonos_player.soco.play_uri.call_args
    assert call_args.args[0] == STREAM_URL
    assert STREAM_URL in call_args.kwargs["meta"]
    assert "library://track/123" not in call_args.kwargs["meta"]


BASE_URL = "http://192.168.1.2:8097"
RADIO = PlayerMedia(
    uri="library://radio/1",
    media_type=MediaType.RADIO,
    title="Radio A",
    source_id="queue1",
    queue_item_id="item1",
)
LIVE_SOURCE = PlayerMedia(
    uri="source://line_in",
    media_type=MediaType.AUDIO_SOURCE,
    title="Line-in",
    source_id="line_in",
    queue_session_id="sessionabc",
)
GROUP_STREAM = PlayerMedia(
    uri=f"{BASE_URL}/ugp/ugp_a.mp3?player_id=player1",
    media_type=MediaType.FLOW_STREAM,
    title="Syncgroup Z",
    source_id="ugp_a",
)
ENDLESS_STREAMS = [
    pytest.param(RADIO, "/single/sessionabc/queue1/item1/player1", "", id="radio"),
    pytest.param(_make_media(), "/flow/sessionabc/queue1/item1/player1", "", id="flow"),
    pytest.param(LIVE_SOURCE, "/source/sessionabc/line_in/player1", "", id="live_source"),
    pytest.param(GROUP_STREAM, "/ugp/ugp_a", "?player_id=player1", id="group_stream"),
]


async def _play(sonos_player: SonosPlayer, media: PlayerMedia, stream_url: str) -> MagicMock:
    """Play the media on a stream URL as `resolve_stream_url` gives it; return the play call."""
    resolve_stream_url = cast("AsyncMock", sonos_player.provider.mass.streams.resolve_stream_url)
    resolve_stream_url.return_value = stream_url
    with patch.object(sonos_player, "schedule_poll"):
        await sonos_player.play_media(media)
    return cast("MagicMock", sonos_player.soco.play_uri.call_args)


@pytest.mark.parametrize(("media", "path", "query"), ENDLESS_STREAMS)
async def test_an_endless_mp3_stream_is_played_as_radio(
    sonos_player: SonosPlayer, media: PlayerMedia, path: str, query: str
) -> None:
    """A stream without an end that is compressed to MP3 reaches the speaker as radio."""
    stream_url = f"{BASE_URL}{path}.mp3{query}"

    call_args = await _play(sonos_player, media, stream_url)

    assert call_args.args[0] == stream_url
    assert call_args.kwargs["force_radio"] is True


@pytest.mark.parametrize("extension", [".wav", ".flac"])
@pytest.mark.parametrize(("media", "path", "query"), ENDLESS_STREAMS)
async def test_an_endless_lossless_stream_is_played_as_it_is(
    sonos_player: SonosPlayer, media: PlayerMedia, path: str, query: str, extension: str
) -> None:
    """A lossless stream without an end reaches the speaker in its own codec, not as radio."""
    stream_url = f"{BASE_URL}{path}{extension}{query}"

    call_args = await _play(sonos_player, media, stream_url)

    assert call_args.args[0] == stream_url
    assert call_args.kwargs["force_radio"] is False


@pytest.mark.parametrize("extension", [".mp3", ".wav", ".flac"])
async def test_a_track_is_not_played_as_radio(sonos_player: SonosPlayer, extension: str) -> None:
    """A track with a duration reaches the speaker in its own codec, not as radio."""
    stream_url = f"{BASE_URL}/single/sessionabc/queue1/item1/player1{extension}"

    call_args = await _play(sonos_player, _make_media(), stream_url)

    assert call_args.args[0] == stream_url
    assert call_args.kwargs["force_radio"] is False


async def test_an_announcement_is_not_played_as_radio(sonos_player: SonosPlayer) -> None:
    """An announcement reaches the speaker as it is, not as radio."""
    stream_url = f"{BASE_URL}/announcement/player1.mp3"
    media = PlayerMedia(uri=stream_url, media_type=MediaType.ANNOUNCEMENT, title="Announcement")

    call_args = await _play(sonos_player, media, stream_url)

    assert call_args.args[0] == stream_url
    assert call_args.kwargs["force_radio"] is False


def test_a_speaker_defaults_to_lossless_uncompressed(sonos_player: SonosPlayer) -> None:
    """A speaker the user picked no playback quality for is streamed lossless, uncompressed."""
    assert sonos_player.default_playback_quality is PlaybackQuality.LOSSLESS_UNCOMPRESSED


def test_a_speaker_fetches_files(sonos_player: SonosPlayer) -> None:
    """A speaker is built around files, so it gets a track as a file where that is possible."""
    assert PlaybackQuirk.FETCHES_FILES in sonos_player.declared_playback_quirks


def test_a_speaker_gets_complete_files(sonos_player: SonosPlayer) -> None:
    """A file that ends short of the length it declared is filled up with silence for a speaker."""
    assert PlaybackQuirk.REQUIRES_COMPLETE_FILES in sonos_player.declared_playback_quirks


@pytest.mark.parametrize(("served_as_file", "flag"), [(True, "01"), (False, "00")])
async def test_the_metadata_of_a_track_tells_whether_its_stream_answers_parts(
    sonos_player: SonosPlayer, served_as_file: bool, flag: str
) -> None:
    """A speaker gets the byte seek flag for a track it can fetch as a file, and only then."""
    serves_as_file = cast("MagicMock", sonos_player.provider.mass.streams.stream_url_serves_as_file)
    serves_as_file.return_value = served_as_file

    await sonos_player.play_media(_make_media())
    await sonos_player.enqueue_next_media(_make_media())

    played = sonos_player.soco.play_uri.call_args.kwargs["meta"]
    enqueued = dict(sonos_player.soco.avTransport.SetNextAVTransportURI.call_args.args[0])
    for didl in (played, enqueued["NextURIMetaData"]):
        assert f"DLNA.ORG_OP={flag};" in didl
    serves_as_file.assert_called_with(STREAM_URL)


def test_pause_is_advertised_as_a_supported_feature(sonos_player: SonosPlayer) -> None:
    """Without the feature the player controller converts every pause into a stop."""
    assert PlayerFeature.PAUSE in sonos_player.supported_features


def test_volume_is_advertised_for_a_regular_speaker(sonos_player: SonosPlayer) -> None:
    """A speaker with its own amplifier is driven over its native volume control."""
    assert PlayerFeature.VOLUME_SET in sonos_player.supported_features
    assert PlayerFeature.VOLUME_MUTE in sonos_player.supported_features


def test_volume_is_not_advertised_for_a_fixed_volume_speaker() -> None:
    """A speaker with fixed line-out rejects volume commands, so it must not offer them."""
    player = SonosPlayer(provider=MagicMock(), soco=_make_soco(), fixed_volume=True)
    assert PlayerFeature.VOLUME_SET not in player.supported_features
    assert PlayerFeature.VOLUME_MUTE not in player.supported_features


class _RecordingSoco:
    """Minimal soco stand-in that records the thread its speaker query ran on."""

    def __init__(self, actions: list[str]) -> None:
        self._actions = actions
        self.query_threads: list[int] = []
        self.paused = False

    @property
    def available_actions(self) -> list[str]:
        """Return the transport actions the speaker currently offers."""
        self.query_threads.append(threading.get_ident())
        return self._actions

    def pause(self) -> None:
        """Pause playback on the speaker."""
        self.paused = True


async def test_pause_queries_the_speaker_off_the_event_loop(sonos_player: SonosPlayer) -> None:
    """Asking a speaker whether it can pause must not stall the event loop."""
    soco = _RecordingSoco(["Play", "Stop", "Pause"])
    sonos_player.soco = soco

    await sonos_player.pause()

    assert len(soco.query_threads) == 1
    assert soco.query_threads[0] != threading.get_ident()
    assert soco.paused


async def test_pause_falls_back_to_stop_when_the_speaker_cannot_pause(
    sonos_player: SonosPlayer,
) -> None:
    """A speaker that offers no pause action is stopped instead."""
    soco = _RecordingSoco(["Play", "Stop"])
    sonos_player.soco = soco

    with patch.object(sonos_player, "stop", AsyncMock()) as stop:
        await sonos_player.pause()

    stop.assert_awaited_once()
    assert not soco.paused


def _set_transport_state(sonos_player: SonosPlayer, state: str) -> None:
    """Make the mocked speaker report the given transport state."""
    sonos_player.soco.get_current_transport_info.return_value = {"current_transport_state": state}


def _set_track_info(sonos_player: SonosPlayer, uri: str, position: str = "") -> None:
    """Make the mocked speaker report the given track uri, classified as SoCo would."""
    sonos_player.soco.get_current_track_info.return_value = {"uri": uri, "position": position}
    sonos_player.soco.music_source_from_uri = SoCo.music_source_from_uri


def test_transitional_state_shortens_the_poll_interval(sonos_player: SonosPlayer) -> None:
    """A transitional transport state keeps the last known state and is watched closely."""
    sonos_player._attr_playback_state = PlaybackState.IDLE
    _set_transport_state(sonos_player, "TRANSITIONING")

    sonos_player.poll_media()

    assert sonos_player._attr_playback_state == PlaybackState.IDLE
    assert sonos_player.poll_interval == TRANSITION_POLL_INTERVAL


def test_settled_state_restores_the_poll_interval(sonos_player: SonosPlayer) -> None:
    """A usable transport state returns the speaker to the regular poll interval."""
    sonos_player._attr_poll_interval = TRANSITION_POLL_INTERVAL

    _set_transport_state(sonos_player, "PLAYING")
    with (
        patch.object(sonos_player, "_set_basic_track_info"),
        patch.object(sonos_player, "update_player"),
    ):
        sonos_player.poll_media()

    assert sonos_player.poll_interval == POLL_INTERVAL


async def test_transitional_event_shortens_the_poll_interval(sonos_player: SonosPlayer) -> None:
    """A transitional state delivered by subscription event is watched closely too."""
    event = MagicMock()
    event.variables = {"transport_state": "TRANSITIONING"}

    await sonos_player._handle_avtransport_event(event)

    assert sonos_player.poll_interval == TRANSITION_POLL_INTERVAL


async def test_avtransport_event_queries_the_speaker_off_the_event_loop(
    sonos_player: SonosPlayer,
) -> None:
    """Fetching track info for a playback event must not stall the event loop."""
    query_threads: list[int] = []

    def _get_current_track_info() -> dict[str, str]:
        query_threads.append(threading.get_ident())
        return {"uri": "x-rincon-mp3radio://radio.example/stream", "position": ""}

    sonos_player.soco.get_current_track_info.side_effect = _get_current_track_info
    sonos_player.soco.music_source_from_uri = SoCo.music_source_from_uri
    event = MagicMock()
    event.variables = {
        "transport_state": "PLAYING",
        "enqueued_transport_uri": "x-rincon-mp3radio://radio.example/stream",
        "current_track_uri": "",
        "current_track_meta_data": None,
        "enqueued_transport_uri_meta_data": None,
    }

    with patch.object(sonos_player, "update_player"):
        await sonos_player._handle_avtransport_event(event)

    assert sonos_player._attr_playback_state == PlaybackState.PLAYING
    assert len(query_threads) == 1
    assert query_threads[0] != threading.get_ident()


@pytest.mark.parametrize("scheme", ["", "http://"], ids=["swapped", "added"])
def test_a_stream_started_as_radio_reports_the_url_it_was_started_with(
    sonos_player: SonosPlayer, scheme: str
) -> None:
    """The queue can follow a radio stream, which the speaker reports as x-rincon-mp3radio."""
    stream_url = "http://192.168.1.2:8097/single/sessionabc/queue1/item1/player1.mp3"
    reported_url = stream_url.replace("http://", f"x-rincon-mp3radio://{scheme}", 1)
    _set_track_info(sonos_player, reported_url, "0:00:42")

    sonos_player._set_basic_track_info()

    assert sonos_player._attr_current_media is not None
    assert sonos_player._attr_current_media.uri == stream_url


def _read_position(sonos_player: SonosPlayer, stream_url: str, position: str) -> float | None:
    """Read the state while the speaker plays a stream as radio, and return the position."""
    _set_transport_state(sonos_player, "PLAYING")
    _set_track_info(sonos_player, stream_url.replace("http", "x-rincon-mp3radio", 1), position)
    with patch.object(sonos_player, "update_player"):
        sonos_player.poll_media()
    return sonos_player._attr_elapsed_time


@pytest.mark.parametrize(("media", "path", "query"), ENDLESS_STREAMS)
async def test_the_position_runs_on_when_the_speaker_counts_anew_at_a_new_title(
    sonos_player: SonosPlayer,
    advance_time: Callable[[float], None],
    media: PlayerMedia,
    path: str,
    query: str,
) -> None:
    """The speaker starts its count at 0 again at every title in a stream it plays as radio."""
    stream_url = f"{BASE_URL}{path}.mp3{query}"
    await _play(sonos_player, media, stream_url)

    assert _read_position(sonos_player, stream_url, "0:00:05") == 5
    advance_time(30)
    # nothing changes while the position runs on as expected
    assert _read_position(sonos_player, stream_url, "0:00:00") == 5
    advance_time(10)
    _read_position(sonos_player, stream_url, "0:00:10")

    assert sonos_player.corrected_elapsed_time == pytest.approx(45)

    # a new load starts at 0 again
    await _play(sonos_player, media, stream_url)
    assert _read_position(sonos_player, stream_url, "0:00:02") == 2


async def test_the_position_of_a_stream_of_another_app_is_taken_as_reported(
    sonos_player: SonosPlayer, advance_time: Callable[[float], None]
) -> None:
    """A radio station started in the Sonos app has a position of its own."""
    stream_url = f"{BASE_URL}/single/sessionabc/queue1/item1/player1.mp3"
    await _play(sonos_player, RADIO, stream_url)
    assert _read_position(sonos_player, stream_url, "0:01:00") == 60
    advance_time(30)

    assert _read_position(sonos_player, "http://radio.example/stream.mp3", "0:00:04") == 4


def test_line_in_is_reported_as_the_active_source(sonos_player: SonosPlayer) -> None:
    """A speaker playing line-in reports it as its source and offers it in the source list."""
    _set_track_info(sonos_player, "x-rincon-stream:RINCON_000E58AAAAAA01400")

    sonos_player._set_basic_track_info()

    assert sonos_player._attr_active_source == OWN_LINE_IN
    assert [source.id for source in sonos_player._attr_source_list] == [OWN_LINE_IN]


@pytest.mark.parametrize(
    ("uri", "source_id"),
    [
        ("x-rincon-stream:RINCON_000E58AAAAAA01400", OWN_LINE_IN),
        ("x-sonos-htastream:RINCON_000E58AAAAAA01400:spdif", SOURCE_TV),
    ],
)
def test_an_input_of_the_speaker_is_listed_as_an_input(
    sonos_player: SonosPlayer, uri: str, source_id: str
) -> None:
    """The line-in and TV input of the speaker itself are listed as inputs."""
    _set_track_info(sonos_player, uri)

    sonos_player._set_basic_track_info()

    assert [(x.id, x.is_input) for x in sonos_player._attr_source_list] == [(source_id, True)]


def test_the_line_in_of_another_speaker_is_listed_as_the_input_of_that_speaker(
    sonos_player: SonosPlayer,
) -> None:
    """The line-in of another speaker that plays is an entry of its own, naming that speaker."""
    _set_track_info(sonos_player, f"x-rincon-stream:{OTHER_SPEAKER}")

    sonos_player._set_basic_track_info()

    assert sonos_player._attr_active_source == LINE_IN_OF_OTHER
    assert [
        (x.id, x.name, x.is_input, x.owner_player_id) for x in sonos_player._attr_source_list
    ] == [(LINE_IN_OF_OTHER, "Line-in", True, OTHER_SPEAKER)]


def test_the_own_line_in_keeps_its_entry_next_to_the_one_of_another_speaker(
    sonos_player: SonosPlayer,
) -> None:
    """Once the speaker plays its own line-in after another speaker's, both are listed."""
    _set_track_info(sonos_player, f"x-rincon-stream:{OTHER_SPEAKER}")
    sonos_player._set_basic_track_info()

    _set_track_info(sonos_player, "x-rincon-stream:RINCON_000E58AAAAAA01400")
    sonos_player._set_basic_track_info()

    assert sonos_player._attr_active_source == OWN_LINE_IN
    assert [(x.id, x.is_input, x.owner_player_id) for x in sonos_player._attr_source_list] == [
        (LINE_IN_OF_OTHER, True, OTHER_SPEAKER),
        (OWN_LINE_IN, True, None),
    ]


def test_the_tv_input_of_another_speaker_is_not_an_input(sonos_player: SonosPlayer) -> None:
    """The TV input stays with its own speaker: played elsewhere, it is no input there."""
    _set_track_info(sonos_player, f"x-sonos-htastream:{OTHER_SPEAKER}:spdif")

    sonos_player._set_basic_track_info()

    assert sonos_player._attr_active_source == SOURCE_TV
    assert [(x.id, x.is_input) for x in sonos_player._attr_source_list] == [(SOURCE_TV, False)]


@pytest.mark.parametrize(
    ("source", "line_in_of"),
    [(LINE_IN_OF_OTHER, OTHER_SPEAKER), (OWN_LINE_IN, None)],
    ids=["other_speaker", "own"],
)
async def test_selecting_a_line_in_switches_to_the_speaker_it_belongs_to(
    sonos_player: SonosPlayer, source: str, line_in_of: str | None
) -> None:
    """The line-in of another speaker is played from that speaker, the own from this one."""
    other = SonosPlayer(
        provider=MagicMock(), soco=_make_soco(OTHER_SPEAKER, "Den"), fixed_volume=False
    )
    provider = cast("MagicMock", sonos_player.provider)
    provider.get_protocol = MagicMock(return_value=other)

    with patch.object(sonos_player, "schedule_poll"):
        await sonos_player.select_source(source)

    sonos_player.soco.switch_to_line_in.assert_called_once_with(other.soco if line_in_of else None)
    if line_in_of:
        provider.get_protocol.assert_called_once_with(line_in_of)


@pytest.mark.parametrize(
    ("coordinator_source", "listed"),
    [(OWN_LINE_IN, True), (LINE_IN_OF_OTHER, False), (None, False)],
    ids=["its_line_in", "another_line_in", "nothing"],
)
def test_a_member_lists_its_line_in_while_its_group_plays_it(
    sonos_player: SonosPlayer, coordinator_source: str | None, listed: bool
) -> None:
    """A speaker that joins the group playing its own line-in has it in its list, as its own."""
    coordinator = SonosPlayer(
        provider=MagicMock(), soco=_make_soco(OTHER_SPEAKER, "Den"), fixed_volume=False
    )
    coordinator._attr_active_source = coordinator_source
    cast("MagicMock", sonos_player.provider).get_protocol = MagicMock(return_value=coordinator)

    with patch.object(SonosPlayer, "synced_to", OTHER_SPEAKER):
        entries = [(x.id, x.owner_player_id) for x in sonos_player.source_list]

    assert entries == ([(OWN_LINE_IN, None)] if listed else [])


def test_the_input_the_speaker_reports_counts_as_its_source(sonos_player: SonosPlayer) -> None:
    """The speaker reports only the input it plays, so the line-in of any speaker counts."""
    assert sonos_player.trusts_reported_source is True


async def test_the_line_in_of_a_speaker_that_is_gone_can_not_be_selected(
    sonos_player: SonosPlayer,
) -> None:
    """A speaker Music Assistant no longer has can not play its line-in elsewhere."""
    cast("MagicMock", sonos_player.provider).get_protocol = MagicMock(return_value=None)

    with pytest.raises(PlayerCommandFailed):
        await sonos_player.select_source(LINE_IN_OF_OTHER)

    sonos_player.soco.switch_to_line_in.assert_not_called()


async def test_stopping_the_line_in_of_another_speaker_empties_the_transport(
    sonos_player: SonosPlayer,
) -> None:
    """The line-in of another speaker is stopped like the own one, with an empty uri."""
    sonos_player._attr_active_source = LINE_IN_OF_OTHER

    with patch.object(sonos_player, "schedule_poll"), patch.object(sonos_player, "update_state"):
        await sonos_player.stop()

    sonos_player.soco.play_uri.assert_called_once_with("")
    sonos_player.soco.stop.assert_not_called()


def test_source_is_cleared_once_the_speaker_has_nothing_loaded(sonos_player: SonosPlayer) -> None:
    """Stopping line-in empties the transport, which must not leave the source behind."""
    _set_track_info(sonos_player, "x-rincon-stream:RINCON_000E58AAAAAA01400")
    sonos_player._set_basic_track_info()

    _set_track_info(sonos_player, "")
    sonos_player._set_basic_track_info()

    assert sonos_player._attr_active_source is None


def test_media_is_cleared_once_the_speaker_has_nothing_loaded(sonos_player: SonosPlayer) -> None:
    """A stopped speaker must not keep reporting the track it was playing."""
    _set_track_info(sonos_player, "http://192.168.1.2:8097/track.flac", position="0:00:42")
    sonos_player._set_basic_track_info()

    _set_track_info(sonos_player, "")
    sonos_player._set_basic_track_info()

    assert sonos_player._attr_current_media is None
    assert sonos_player._attr_elapsed_time is None
    assert sonos_player._attr_elapsed_time_last_updated is None


def test_spotify_connect_is_not_reported_as_a_source(sonos_player: SonosPlayer) -> None:
    """Line-in and TV are the only sources this provider reports."""
    _set_track_info(sonos_player, "x-sonos-vli:RINCON_000E58AAAAAA01400:2,spotify:abc")

    sonos_player._set_basic_track_info()

    assert sonos_player._attr_active_source is None
    assert sonos_player._attr_source_list == []


async def test_repeated_commands_collapse_to_one_pending_poll(
    timer_mass: MusicAssistant,
) -> None:
    """A burst of commands leaves a single pending poll instead of one poll per command."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")

    await player.volume_set(30)
    first_handle = timer_mass._tracked_timers[_poll_id(player)]
    await player.volume_set(40)
    await player.volume_mute(True)
    await player.play()

    assert _pending_polls(timer_mass) == [_poll_id(player)]
    assert first_handle.cancelled()


async def test_a_seek_on_the_speaker_reads_the_new_position_back(
    timer_mass: MusicAssistant,
) -> None:
    """A speaker that asks for its file again after a seek of its own reports where it is."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    player.soco.group.coordinator.uid = player.protocol_id
    player.soco.group.members = [player.soco.group.coordinator]
    _set_transport_state(player, "PLAYING")
    _set_track_info(player, STREAM_URL, "0:00:26")
    await player.poll()
    assert player.elapsed_time == 26

    player.on_file_requested_again()
    assert _pending_polls(timer_mass) == [_poll_id(player)]
    poll_due_in = timer_mass._tracked_timers[_poll_id(player)].when() - timer_mass.loop.time()
    assert poll_due_in < player.poll_interval
    _set_track_info(player, STREAM_URL, "0:01:00")
    await player.poll()

    assert player.elapsed_time == 60


async def test_each_speaker_keeps_its_own_pending_poll(timer_mass: MusicAssistant) -> None:
    """Commands to different speakers are polled independently."""
    kitchen = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    study = _make_player(timer_mass, "RINCON_000E58BBBBBB01400", "Study")

    await kitchen.volume_set(30)
    await study.volume_set(40)

    assert _pending_polls(timer_mass) == sorted([_poll_id(kitchen), _poll_id(study)])


async def test_set_members_polls_the_speakers_it_regrouped(timer_mass: MusicAssistant) -> None:
    """Grouping polls each speaker that was joined or unjoined, not the coordinator."""
    kitchen = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    study = _make_player(timer_mass, "RINCON_000E58BBBBBB01400", "Study")
    hallway = _make_player(timer_mass, "RINCON_000E58CCCCCC01400", "Hallway")
    cast("MagicMock", timer_mass.players).get_protocol.side_effect = {
        study.protocol_id: study,
        hallway.protocol_id: hallway,
    }.get

    await kitchen.set_members(player_ids_to_add=[study.protocol_id, hallway.protocol_id])

    assert _pending_polls(timer_mass) == sorted([_poll_id(study), _poll_id(hallway)])


async def test_join_failure_names_the_speaker_that_refused(
    timer_mass: MusicAssistant,
) -> None:
    """A speaker that refuses to join is named in the failure, not the group leader."""
    kitchen = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    study = _make_player(timer_mass, "RINCON_000E58BBBBBB01400", "Study")
    cast("MagicMock", timer_mass.players).get_protocol.side_effect = {study.protocol_id: study}.get
    study.soco.join.side_effect = SoCoException("the speaker refused to join")

    with pytest.raises(PlayerCommandFailed, match="Study") as exc_info:
        await kitchen.set_members(player_ids_to_add=[study.protocol_id])

    assert "Kitchen" not in str(exc_info.value)


async def test_grouping_leaves_the_speakers_after_a_failure_untouched(
    timer_mass: MusicAssistant,
) -> None:
    """Speakers joined before a failure keep their poll, the ones after it are never reached."""
    kitchen = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    study = _make_player(timer_mass, "RINCON_000E58BBBBBB01400", "Study")
    hallway = _make_player(timer_mass, "RINCON_000E58CCCCCC01400", "Hallway")
    attic = _make_player(timer_mass, "RINCON_000E58DDDDDD01400", "Attic")
    cast("MagicMock", timer_mass.players).get_protocol.side_effect = {
        study.protocol_id: study,
        hallway.protocol_id: hallway,
        attic.protocol_id: attic,
    }.get
    hallway.soco.join.side_effect = SoCoException("the speaker refused to join")

    with pytest.raises(PlayerCommandFailed, match="Hallway"):
        await kitchen.set_members(
            player_ids_to_add=[study.protocol_id, hallway.protocol_id, attic.protocol_id]
        )

    assert _pending_polls(timer_mass) == [_poll_id(study)]
    attic.soco.join.assert_not_called()


async def test_unjoin_failure_names_the_speaker_that_refused(
    timer_mass: MusicAssistant,
) -> None:
    """A speaker that refuses to leave a group is named in the failure, not the group leader."""
    kitchen = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    study = _make_player(timer_mass, "RINCON_000E58BBBBBB01400", "Study")
    cast("MagicMock", timer_mass.players).get_protocol.side_effect = {study.protocol_id: study}.get
    study.soco.unjoin.side_effect = SoCoException("the speaker refused to leave")

    with pytest.raises(PlayerCommandFailed, match="Study") as exc_info:
        await kitchen.set_members(player_ids_to_remove=[study.protocol_id])

    assert "Kitchen" not in str(exc_info.value)


async def test_detach_cancels_the_pending_poll(timer_mass: MusicAssistant) -> None:
    """A detached speaker is not polled by a command that was still in flight."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    await player.volume_set(30)
    handle = timer_mass._tracked_timers[_poll_id(player)]

    await player.on_detach()

    assert _pending_polls(timer_mass) == []
    assert handle.cancelled()


async def test_detach_cancels_a_poll_that_already_started(
    timer_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll that started just before the speaker was detached is aborted."""
    monkeypatch.setattr(player_module, "COMMAND_POLL_DELAY", 0)
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    polling = asyncio.Event()

    async def _slow_poll() -> None:
        polling.set()
        await asyncio.sleep(5)

    monkeypatch.setattr(player, "poll", _slow_poll)
    player.schedule_poll()
    await polling.wait()
    task = timer_mass._tracked_tasks[_poll_id(player)]

    await player.on_detach()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_detached_player_ignores_results_from_a_running_poll(
    timer_mass: MusicAssistant,
) -> None:
    """A poll left running in its worker thread cannot update a detached speaker."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    await player.on_detach()

    with patch.object(player, "_update_attributes") as update_attributes:
        player.update_player()

    update_attributes.assert_not_called()


async def test_detached_player_ignores_group_topology_updates(
    timer_mass: MusicAssistant,
) -> None:
    """A group update raised by a running poll cannot update a detached speaker."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    # let the speaker report itself as coordinator of a two-speaker group, so a
    # topology update would regroup and signal the change if it were not detached
    member = MagicMock(uid="RINCON_000E58BBBBBB01400", is_visible=True)
    player.soco.group.coordinator.uid = player.protocol_id
    player.soco.group.members = [player.soco.group.coordinator, member]
    await player.on_detach()

    with patch.object(player, "update_state") as update_state:
        await player.create_update_groups_coro()
        await asyncio.sleep(0)

    assert player.group_members == []
    update_state.assert_not_called()


async def test_on_detach_unsubscribes_from_soco_events(timer_mass: MusicAssistant) -> None:
    """Detaching a speaker also tears down its soco event subscriptions."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    subscription = MagicMock()
    subscription.unsubscribe = AsyncMock()
    player._subscriptions = [subscription]

    await player.on_detach()

    subscription.unsubscribe.assert_awaited_once()
    assert player._subscriptions == []


async def test_on_detach_unsubscribes_even_when_already_unavailable(
    timer_mass: MusicAssistant,
) -> None:
    """Unlike offline(), on_detach() must still tear down an unavailable speaker's events."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    subscription = MagicMock()
    subscription.unsubscribe = AsyncMock()
    player._subscriptions = [subscription]
    player._attr_available = False

    await player.on_detach()

    subscription.unsubscribe.assert_awaited_once()
    assert player._subscriptions == []


async def test_detached_player_is_not_resubscribed_by_a_late_poll(
    timer_mass: MusicAssistant,
) -> None:
    """A poll that reaches a detached speaker must not subscribe it to events again."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    # the speaker was marked unavailable earlier, so it carries no subscriptions and
    # detaching it leaves that unavailable state behind for a late poll to act on
    player._attr_available = False
    await player.on_detach()

    with patch.object(player, "subscribe", AsyncMock()) as subscribe:
        await player.poll()

    subscribe.assert_not_called()
    assert player._attr_available is False


async def test_speaker_answering_a_poll_again_is_resubscribed(
    timer_mass: MusicAssistant,
) -> None:
    """A speaker that answers a poll after being unavailable is subscribed to events again."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    player.soco.group.coordinator.uid = player.protocol_id
    player.soco.group.members = [player.soco.group.coordinator]
    player._attr_available = False

    with patch.object(player, "subscribe", AsyncMock()) as subscribe:
        await player.poll()

    subscribe.assert_called_once()
    assert player._attr_available is True


async def test_failed_poll_keeps_a_recently_active_speaker_available(
    timer_mass: MusicAssistant,
) -> None:
    """A failed poll does not mark a recently active speaker unavailable."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    player._last_activity = time.monotonic()

    with (
        patch.object(player, "poll_media", side_effect=SonosUpdateError("no response")),
        patch.object(player, "ping") as ping,
    ):
        await player.poll()

    ping.assert_not_called()
    assert player._attr_available is True


async def test_speaker_silent_too_long_and_unreachable_is_marked_unavailable(
    timer_mass: MusicAssistant,
) -> None:
    """A speaker that is silent too long and fails a ping is marked unavailable."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    player._last_activity = time.monotonic() - AVAILABILITY_TIMEOUT

    with (
        patch.object(player, "poll_media", side_effect=SonosUpdateError("no response")),
        patch.object(player, "ping", side_effect=SonosUpdateError("no response")),
        patch.object(player, "offline", AsyncMock()) as offline,
    ):
        await player.poll()

    offline.assert_awaited_once()


async def test_successful_poll_counts_as_speaker_activity(
    timer_mass: MusicAssistant,
) -> None:
    """A successful poll counts as activity, so the speaker is not pinged."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    player.soco.group.coordinator.uid = player.protocol_id
    player.soco.group.members = [player.soco.group.coordinator]
    before = time.monotonic()

    with patch.object(player, "ping") as ping:
        await player.poll()

    ping.assert_not_called()
    assert player._last_activity >= before


async def test_unavailable_speaker_is_pinged_despite_recent_activity(
    timer_mass: MusicAssistant,
) -> None:
    """A speaker taken offline by a failed renewal is pinged so it can recover quickly."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    player.soco.group.coordinator.uid = player.protocol_id
    player.soco.group.members = [player.soco.group.coordinator]
    player._attr_available = False
    player._last_activity = time.monotonic()

    with (
        patch.object(player, "ping") as ping,
        patch.object(player, "subscribe", AsyncMock()) as subscribe,
    ):
        await player.poll()

    ping.assert_called_once_with()
    subscribe.assert_called_once()
    assert player._attr_available is True


async def test_detaching_mid_subscribe_keeps_no_subscriptions(
    timer_mass: MusicAssistant,
) -> None:
    """A speaker detached while subscribing must not keep the subscriptions it created."""
    player = _make_player(timer_mass, "RINCON_000E58AAAAAA01400", "Kitchen")
    subscribing = asyncio.Event()
    speaker_responds = asyncio.Event()

    async def _slow_subscribe_target(_target: object, _callback: object) -> None:
        subscribing.set()
        await speaker_responds.wait()
        player._subscriptions.append(MagicMock(unsubscribe=AsyncMock()))

    with patch.object(player, "_subscribe_target", _slow_subscribe_target):
        subscribe_task = asyncio.create_task(player.subscribe())
        await subscribing.wait()

        detach_task = asyncio.create_task(player.on_detach())
        await asyncio.sleep(0)
        assert not detach_task.done()

        speaker_responds.set()
        async with asyncio.timeout(5):
            await asyncio.gather(subscribe_task, detach_task)

    assert player._subscriptions == []


def _make_rediscovered_soco(ip_address: str = "127.0.0.2") -> MagicMock:
    """Create the mocked soco device that discovery hands over for a speaker that moved."""
    soco = _make_soco()
    soco.ip_address = ip_address
    return soco


async def test_update_ip_talks_to_the_rediscovered_speaker(sonos_player: SonosPlayer) -> None:
    """A speaker found at another address is reached through the newly discovered device."""
    sonos_player._attr_available = False
    new_soco = _make_rediscovered_soco()

    with patch.object(sonos_player, "setup", AsyncMock()) as setup:
        await sonos_player.update_ip(new_soco)

    assert sonos_player.soco is new_soco
    setup.assert_awaited_once()
    assert sonos_player.device_info.identifiers[IdentifierType.IP_ADDRESS] == "127.0.0.2"
    assert sonos_player.device_info.identifiers[IdentifierType.ZONE] == MAIN_ZONE


async def test_update_ip_probes_the_speaker_off_the_event_loop(sonos_player: SonosPlayer) -> None:
    """Probing the rediscovered speaker must not stall the event loop."""
    sonos_player._attr_available = False
    new_soco = _make_rediscovered_soco()
    probing = threading.Event()
    probe_may_finish = threading.Event()

    def _blocking_probe(*_args: object, **_kwargs: object) -> None:
        probing.set()
        probe_may_finish.wait(5)

    new_soco.renderingControl.GetVolume.side_effect = _blocking_probe

    # a probe held on the event loop would starve this block until it hits the timeout
    with patch.object(sonos_player, "setup", AsyncMock()) as setup:
        async with asyncio.timeout(2):
            update = asyncio.create_task(sonos_player.update_ip(new_soco))
            await asyncio.to_thread(probing.wait, 5)
            probe_may_finish.set()
            await update

    setup.assert_awaited_once()


async def test_update_ip_marks_the_recovered_speaker_available(sonos_player: SonosPlayer) -> None:
    """A speaker that answers at its new address counts as reachable again."""
    sonos_player._attr_available = False
    new_soco = _make_rediscovered_soco()

    with patch.object(sonos_player, "setup", AsyncMock()):
        await sonos_player.update_ip(new_soco)

    assert sonos_player.available


async def test_update_ip_skips_setup_when_the_new_address_stays_silent(
    sonos_player: SonosPlayer,
) -> None:
    """An unanswered probe leaves the speaker for the regular poll to pick up."""
    sonos_player._attr_available = False
    new_soco = _make_rediscovered_soco()
    new_soco.renderingControl.GetVolume.side_effect = SoCoException("no answer")

    with patch.object(sonos_player, "setup", AsyncMock()) as setup:
        await sonos_player.update_ip(new_soco)

    setup.assert_not_awaited()
    assert sonos_player.soco is new_soco


async def test_update_ip_leaves_a_detached_speaker_alone(sonos_player: SonosPlayer) -> None:
    """A detached speaker must not be reconnected, its subscriptions would leak."""
    sonos_player._attr_available = False
    sonos_player._unloaded = True
    original_soco = sonos_player.soco

    with patch.object(sonos_player, "setup", AsyncMock()) as setup:
        await sonos_player.update_ip(_make_rediscovered_soco())

    assert sonos_player.soco is original_soco
    setup.assert_not_awaited()


async def test_update_ip_leaves_a_responding_speaker_alone(sonos_player: SonosPlayer) -> None:
    """A speaker that is still reachable keeps the device it is already talking to."""
    original_soco = sonos_player.soco

    with patch.object(sonos_player, "setup", AsyncMock()) as setup:
        await sonos_player.update_ip(_make_rediscovered_soco())

    assert sonos_player.soco is original_soco
    setup.assert_not_awaited()


async def test_setup_reads_the_speaker_off_the_event_loop(sonos_player: SonosPlayer) -> None:
    """Reading the initial state of a speaker must not stall the event loop."""
    attach = cast("MagicMock", sonos_player.mass.players).register = AsyncMock()
    reading_threads: list[int] = []

    with (
        patch.object(
            sonos_player,
            "update_groups",
            lambda: reading_threads.append(threading.get_ident()),
        ),
        patch.object(sonos_player, "poll_media"),
        patch.object(sonos_player, "subscribe", AsyncMock()),
    ):
        await sonos_player.setup()

    assert len(reading_threads) == 1
    assert reading_threads[0] != threading.get_ident()
    attach.assert_awaited_once_with(sonos_player)


async def test_unsubscribe_drops_subscriptions_even_when_cancelled() -> None:
    """A cancelled unsubscribe must not leave stale entries that block resubscribing."""
    provider = MagicMock()
    player = SonosPlayer(provider=provider, soco=_make_soco(), fixed_volume=False)
    subscription = MagicMock()
    subscription.unsubscribe = AsyncMock(side_effect=partial(asyncio.sleep, 5))
    player._subscriptions = [subscription]

    task = asyncio.create_task(player.unsubscribe())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert player._subscriptions == []
    assert player.missing_subscriptions == SUBSCRIPTION_SERVICES


async def _subscribe_with_failing_speaker(player: SonosPlayer) -> None:
    """Let the given player attempt to subscribe to a speaker that cannot be reached."""
    with (
        patch.object(player, "_subscribe_target", AsyncMock(side_effect=OSError("unreachable"))),
        patch.object(player, "update_state"),
    ):
        async with asyncio.timeout(5):
            await player.subscribe()


async def test_failed_subscribe_marks_the_speaker_offline() -> None:
    """A failed subscription must take the speaker offline and release the lock."""
    player = SonosPlayer(provider=MagicMock(), soco=_make_soco(), fixed_volume=False)

    await _subscribe_with_failing_speaker(player)

    assert player.available is False
    assert not player._subscription_lock.locked()


async def test_speaker_can_resubscribe_after_a_failed_subscribe() -> None:
    """A speaker that failed to subscribe must still be able to subscribe later."""
    player = SonosPlayer(provider=MagicMock(), soco=_make_soco(), fixed_volume=False)
    await _subscribe_with_failing_speaker(player)

    with patch.object(player, "_subscribe_target", AsyncMock()) as subscribe_target:
        async with asyncio.timeout(5):
            await player.subscribe()

    assert subscribe_target.await_count == len(SUBSCRIPTION_SERVICES)


async def test_speaker_taken_offline_mid_subscribe_keeps_no_subscriptions() -> None:
    """A speaker that goes offline while subscribing must not keep the subscriptions it created."""
    player = SonosPlayer(provider=MagicMock(), soco=_make_soco(), fixed_volume=False)
    subscribing = asyncio.Event()
    speaker_responds = asyncio.Event()

    async def _slow_subscribe_target(_target: object, _callback: object) -> None:
        subscribing.set()
        await speaker_responds.wait()
        player._subscriptions.append(MagicMock(unsubscribe=AsyncMock()))

    with (
        patch.object(player, "_subscribe_target", _slow_subscribe_target),
        patch.object(player, "update_state"),
    ):
        subscribe_task = asyncio.create_task(player.subscribe())
        await subscribing.wait()

        offline_task = asyncio.create_task(player.offline())
        await asyncio.sleep(0)
        assert not offline_task.done()

        speaker_responds.set()
        async with asyncio.timeout(5):
            await asyncio.gather(subscribe_task, offline_task)

    assert player.available is False
    assert player._subscriptions == []
    assert player.missing_subscriptions == SUBSCRIPTION_SERVICES


async def test_speaker_going_offline_is_not_resubscribed_halfway() -> None:
    """No new subscriptions may be created while a speaker is still going offline."""
    player = SonosPlayer(provider=MagicMock(), soco=_make_soco(), fixed_volume=False)
    unsubscribing = asyncio.Event()
    speaker_responds = asyncio.Event()

    async def _slow_unsubscribe() -> None:
        unsubscribing.set()
        await speaker_responds.wait()

    player._subscriptions = [MagicMock(unsubscribe=_slow_unsubscribe)]

    with (
        patch.object(player, "_subscribe_target", AsyncMock()) as subscribe_target,
        patch.object(player, "update_state"),
    ):
        offline_task = asyncio.create_task(player.offline())
        await unsubscribing.wait()

        subscribe_task = asyncio.create_task(player.subscribe())
        await asyncio.sleep(0)
        subscribe_target.assert_not_called()

        speaker_responds.set()
        async with asyncio.timeout(5):
            await asyncio.gather(offline_task, subscribe_task)

    assert subscribe_target.await_count == len(SUBSCRIPTION_SERVICES)
