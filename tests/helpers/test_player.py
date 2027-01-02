"""Tests for the player helpers."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from music_assistant_models.enums import EventType, MediaType, PlayerType
from music_assistant_models.event import MassEvent
from music_assistant_models.player import PlayerMedia, PlayerSource

from music_assistant.constants import MASS_LOGO_ONLINE
from music_assistant.controllers.players import PlayerController
from music_assistant.helpers.player import (
    PlayerAvailabilityTracker,
    StreamPositionCounter,
    can_start_playback,
    get_active_queue_or_source,
    get_available_player,
    get_source_list_entry,
    served_duration,
    without_track_info,
)
from tests.common import use_queue_id_binding

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.fixture
def advance_time(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Hold the time of day still, and return a function that moves it on by some seconds."""
    now = time.time()

    def _advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(time, "time", lambda: now)
    return _advance


def _make_mass(players: dict[str, bool]) -> Any:
    """
    Create a mass mock whose registry holds the given players.

    :param players: Registered player ids mapped to their (state) availability; the
        caller may change it afterwards.
    """
    mass = MagicMock()

    def _player(player_id: str) -> SimpleNamespace:
        return SimpleNamespace(player_id=player_id, available=players[player_id])

    mass.players.get_player.side_effect = lambda player_id: (
        _player(player_id) if player_id in players else None
    )
    mass.players.iter_players.side_effect = lambda **_kwargs: [
        _player(player_id) for player_id, available in players.items() if available
    ]
    return mass


def _event(event: EventType, player_id: str | None = "p1") -> MassEvent:
    """Build a player event."""
    return MassEvent(event=event, object_id=player_id)


def _registered(
    player_id: str,
    available: bool = True,
    player_type: PlayerType = PlayerType.PLAYER,
    group_members: list[str] | None = None,
    static_group_members: list[str] | None = None,
    offline_by_power_control: bool = False,
) -> SimpleNamespace:
    """Build the published state of a registered player."""
    return SimpleNamespace(
        player_id=player_id,
        available=available,
        type=player_type,
        group_members=group_members or [],
        static_group_members=static_group_members or [],
        offline_by_power_control=offline_by_power_control,
    )


def _make_registry(*players: SimpleNamespace) -> Any:
    """
    Create a mass mock whose registry holds the given player states.

    :param players: The registered players; the caller may change them afterwards.
    """
    mass = MagicMock()
    mass.players.get_player.side_effect = {player.player_id: player for player in players}.get
    return mass


def test_get_available_player_returns_an_available_player() -> None:
    """An available player is returned, an unavailable or unknown one is not."""
    mass = _make_mass({"p1": True, "p2": False})

    available = get_available_player(mass, "p1")
    assert available is not None
    assert available.player_id == "p1"
    assert get_available_player(mass, "p2") is None
    assert get_available_player(mass, "unknown") is None


def test_an_available_player_can_start_playback() -> None:
    """A player that is available can start playback, an unavailable or unknown one cannot."""
    mass = _make_registry(_registered("p1"), _registered("p2", available=False))

    assert can_start_playback(mass, "p1")
    assert not can_start_playback(mass, "p2")
    assert not can_start_playback(mass, "unknown")


def test_a_player_switched_off_at_its_power_control_can_start_playback() -> None:
    """A start powers a player on that is switched off at its power control."""
    mass = _make_registry(_registered("p1", offline_by_power_control=True))

    assert can_start_playback(mass, "p1")


def test_a_group_starts_playback_on_one_of_its_speakers() -> None:
    """A group can start playback while one of its speakers is available, else not."""
    speaker = _registered("m2")
    mass = _make_registry(
        _registered("g1", player_type=PlayerType.GROUP, group_members=["m1", "m2"]),
        _registered("m1", available=False),
        speaker,
    )

    assert can_start_playback(mass, "g1")
    speaker.available = False
    assert not can_start_playback(mass, "g1")


def test_a_group_starts_playback_on_a_speaker_switched_off_at_its_power_control() -> None:
    """A start of a group powers its speakers on that are switched off at their power control."""
    mass = _make_registry(
        _registered("g1", player_type=PlayerType.GROUP, group_members=["m1"]),
        _registered("m1", offline_by_power_control=True),
    )

    assert can_start_playback(mass, "g1")


def test_a_group_starts_playback_on_a_static_member_left_out_of_its_current_members() -> None:
    """A static member that was off when the group started counts once it is back."""
    mass = _make_registry(
        _registered("g1", player_type=PlayerType.GROUP, static_group_members=["m1"]),
        _registered("m1"),
    )

    assert can_start_playback(mass, "g1")


@pytest.mark.parametrize(
    ("member_type", "can_start"),
    [
        (PlayerType.MULTI_CHANNEL, True),
        (PlayerType.DISPLAY, False),
        (PlayerType.LIGHT, False),
    ],
)
def test_a_group_starts_playback_only_on_a_member_that_renders_audio(
    member_type: PlayerType, can_start: bool
) -> None:
    """A display or lighting member follows the group's playback but cannot play it."""
    mass = _make_registry(
        _registered("g1", player_type=PlayerType.GROUP, group_members=["m1"]),
        _registered("m1", player_type=member_type),
    )

    assert can_start_playback(mass, "g1") is can_start


def test_tracker_ignores_players_available_at_creation() -> None:
    """A player that is already available is not reported on its next event."""
    mass = _make_mass({"p1": True})
    tracker = PlayerAvailabilityTracker(mass)

    assert not tracker.became_available(_event(EventType.PLAYER_UPDATED))


def test_tracker_reports_a_registering_player_once() -> None:
    """A player that registers available is reported once, its later updates are not."""
    players: dict[str, bool] = {}
    mass = _make_mass(players)
    tracker = PlayerAvailabilityTracker(mass)

    players["p1"] = True
    assert tracker.became_available(_event(EventType.PLAYER_ADDED))
    assert not tracker.became_available(_event(EventType.PLAYER_UPDATED))


def test_tracker_reports_a_registered_player_turning_available() -> None:
    """A registered player that turns available again is reported."""
    players = {"p1": True}
    mass = _make_mass(players)
    tracker = PlayerAvailabilityTracker(mass)

    players["p1"] = False
    assert not tracker.became_available(_event(EventType.PLAYER_UPDATED))
    players["p1"] = True
    assert tracker.became_available(_event(EventType.PLAYER_UPDATED))


def test_tracker_reports_a_player_that_registers_again() -> None:
    """A player that was unregistered for a while is reported when it registers again."""
    players = {"p1": True}
    mass = _make_mass(players)
    tracker = PlayerAvailabilityTracker(mass)

    # a temporary unregister drops the player and fires PLAYER_UPDATED
    del players["p1"]
    assert not tracker.became_available(_event(EventType.PLAYER_UPDATED))
    players["p1"] = True
    assert tracker.became_available(_event(EventType.PLAYER_ADDED))


def test_tracker_treats_a_removal_as_unavailable() -> None:
    """A player that is added again after its removal is reported, also when still registered."""
    mass = _make_mass({"p1": True})
    tracker = PlayerAvailabilityTracker(mass)

    assert not tracker.became_available(_event(EventType.PLAYER_REMOVED))
    assert tracker.became_available(_event(EventType.PLAYER_ADDED))


def test_tracker_ignores_an_event_without_player() -> None:
    """An event without an object id reports nothing."""
    mass = _make_mass({})
    tracker = PlayerAvailabilityTracker(mass)

    assert not tracker.became_available(_event(EventType.PLAYER_ADDED, player_id=None))


_BASE_URL = "http://192.168.1.124:8097"
_FLOW_URL = f"{_BASE_URL}/flow/session1/queue1/q2/player1.flac"
_SINGLE_URL = f"{_BASE_URL}/single/session1/queue1/q2/player1.flac"


@pytest.mark.parametrize(
    ("url", "duration"), [(_FLOW_URL, 198), (_SINGLE_URL, 4)], ids=["flow", "single_item"]
)
def test_only_a_flow_gets_the_whole_track_after_a_seek(url: str, duration: int) -> None:
    """A stream of one item ends after the seconds left; a flow carries on into the next track."""
    media = PlayerMedia(uri="library://track/1", duration=198, stream_duration=4)

    assert served_duration(media, url) == duration


@pytest.mark.parametrize("url", [_FLOW_URL, _SINGLE_URL], ids=["flow", "single_item"])
def test_a_track_played_from_its_start_gets_its_duration(url: str) -> None:
    """Without a seek, the duration is the track's own."""
    media = PlayerMedia(uri="library://track/1", duration=198)

    assert served_duration(media, url) == 198


@pytest.mark.parametrize("url", [_FLOW_URL, _SINGLE_URL], ids=["flow", "single_item"])
@pytest.mark.parametrize("duration", [None, 0], ids=["none", "zero"])
def test_media_without_a_duration_has_none(url: str, duration: float | None) -> None:
    """A radio station or other endless stream has no duration to tell."""
    media = PlayerMedia(uri="library://radio/1", duration=duration)

    assert served_duration(media, url) is None


@pytest.mark.parametrize(
    ("duration", "served"), [(198, 198), (198.0, 198), (198.4, 198), (198.6, 199)]
)
def test_a_player_is_told_whole_seconds(duration: float, served: int) -> None:
    """A whole duration is told as it is, one with a fraction as the nearest second."""
    media = PlayerMedia(uri="library://track/1", duration=duration)

    assert served_duration(media, _SINGLE_URL) == served
    assert type(served_duration(media, _SINGLE_URL)) is int


@pytest.mark.parametrize(
    ("url", "served"), [(_FLOW_URL, 199), (_SINGLE_URL, 4)], ids=["flow", "single_item"]
)
def test_the_seconds_left_after_a_seek_are_told_whole(url: str, served: int) -> None:
    """The fraction of what is left of a track is rounded like that of the track itself."""
    media = PlayerMedia(uri="library://track/1", duration=198.6, stream_duration=4.4)

    assert served_duration(media, url) == served
    assert type(served_duration(media, url)) is int


def test_media_without_track_info_still_names_its_queue_item() -> None:
    """The media shows as Music Assistant, and still resolves to the stream of its queue."""
    media = PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        title="Buena",
        artist="Morphine",
        album="Cure for Pain",
        image_url="http://cover",
        duration=198,
        stream_duration=4,
        source_id="queue1",
        queue_item_id="q2",
        queue_session_id="session1",
    )

    assert without_track_info(media) == PlayerMedia(
        uri="library://track/1",
        media_type=MediaType.TRACK,
        title="Music Assistant",
        image_url=MASS_LOGO_ONLINE,
        source_id="queue1",
        queue_item_id="q2",
        queue_session_id="session1",
    )


def _make_players(*players: SimpleNamespace, queues: dict[str, Any] | None = None) -> Any:
    """
    Create a mass mock that knows the given players, and the queues they play.

    :param players: The players, by their player_id.
    :param queues: The active queue of a player, by its player_id.
    """
    mass = MagicMock()
    mass.config.get_raw_core_config_value.return_value = "INFO"
    mass.players = PlayerController(mass)
    mass.players._players.update({player.player_id: player for player in players})
    mass.player_queues.get.side_effect = (queues or {}).get
    use_queue_id_binding(mass.player_queues)
    return mass


def _player(player_id: str, **attributes: Any) -> Any:
    """Return a player that plays on its own, with the given attributes set."""
    values: dict[str, Any] = {
        "available": True,
        "enabled": True,
        "synced_to": None,
        "active_group": None,
        "active_source": None,
        "source_list": [],
    }
    return SimpleNamespace(player_id=player_id, **{**values, **attributes})


def test_a_group_member_plays_the_source_of_its_group() -> None:
    """The source a group plays is looked up on the group, not on its member."""
    source = PlayerSource(id="source://input", name="Input")
    group = _player("group", active_source=source.id, source_list=[source])
    member = _player("member", active_group="group", active_source=source.id)
    mass = _make_players(group, member)

    assert get_active_queue_or_source(mass, member) is source


def test_a_sync_child_plays_the_queue_of_its_leader() -> None:
    """The queue a sync child plays is the active queue of its leader."""
    queue: Any = SimpleNamespace(queue_id="leader")
    member = _player("member", synced_to="leader")
    leader = _player("leader", active_source="leader")
    mass = _make_players(member, leader, queues={"leader": queue})

    assert get_active_queue_or_source(mass, member) is queue


def test_the_own_queue_of_a_registering_player_is_not_known() -> None:
    """A player that names its own queue before that queue exists plays nothing known."""
    player = _player(
        "player",
        active_source="player",
        source_list=[PlayerSource(id="player", name="Music Assistant Queue")],
    )

    assert get_active_queue_or_source(_make_players(player), player) is None


def test_the_own_queue_by_its_id_of_a_registering_player_is_not_known() -> None:
    """A player that holds its own queue by the queue's id before that queue exists plays nothing known."""
    player = _player(
        "player",
        active_source="queue_of_player",
        source_list=[PlayerSource(id="player", name="Music Assistant Queue")],
    )
    mass = _make_players(player)
    mass.player_queues.queue_id_for = MagicMock(side_effect=lambda pid: f"queue_of_{pid}")
    mass.player_queues.player_id_for = MagicMock(
        side_effect=lambda queue_id: queue_id.removeprefix("queue_of_")
    )

    assert get_active_queue_or_source(mass, player) is None


# what a player lists: its own queue under the id of the player, and an input of its device
QUEUE_ENTRY = PlayerSource(id="kitchen", name="Music Assistant Queue")
INPUT_ENTRY = PlayerSource(id="hdmi", name="HDMI")


def _mass_with_queue_ids() -> Any:
    """Return a mass mock that gives the queue of a player an id of its own."""
    mass = MagicMock()
    mass.player_queues.player_id_for = MagicMock(
        side_effect=lambda queue_id: queue_id.removeprefix("queue_of_")
    )
    return mass


@pytest.mark.parametrize("source", ["queue_of_kitchen", "kitchen"])
def test_the_own_queue_finds_the_entry_listed_under_the_players_id(source: str) -> None:
    """The own queue is listed by the id of the player, and its own id finds that entry."""
    player = _player("kitchen", source_list=[QUEUE_ENTRY, INPUT_ENTRY])

    assert get_source_list_entry(_mass_with_queue_ids(), player, source) is QUEUE_ENTRY


@pytest.mark.parametrize(
    ("source", "expected"), [("hdmi", INPUT_ENTRY), ("tv", None), (None, None)]
)
def test_a_source_that_is_no_queue_finds_the_entry_with_its_own_id(
    source: str | None, expected: PlayerSource | None
) -> None:
    """Any other source is looked up as it is, and no source has no entry."""
    player = _player("kitchen", source_list=[QUEUE_ENTRY, INPUT_ENTRY])

    assert get_source_list_entry(_mass_with_queue_ids(), player, source) is expected


def test_a_position_counts_on_where_the_count_of_the_player_starts_anew(
    advance_time: Callable[[float], None],
) -> None:
    """Each restart of the player's count adds what it played before."""
    counter = StreamPositionCounter()
    counter.start()

    assert counter.count_on(3, is_playing=True) == 3
    advance_time(30)
    assert counter.count_on(33, is_playing=True) == 33
    advance_time(10)
    assert counter.count_on(0, is_playing=True) == pytest.approx(43)
    advance_time(25)
    assert counter.count_on(1, is_playing=True) == pytest.approx(68)


@pytest.mark.parametrize("reported_again", [True, False], ids=["reported", "missed"])
def test_a_position_that_stands_still_while_the_player_stalls_is_no_restart(
    advance_time: Callable[[float], None], reported_again: bool
) -> None:
    """The time a player does not play on is not counted as played."""
    counter = StreamPositionCounter()
    counter.start()
    counter.count_on(40, is_playing=True)

    advance_time(20)
    if reported_again:
        assert counter.count_on(40, is_playing=False) == 40
    else:
        counter.interrupt()
    advance_time(20)

    assert counter.count_on(41, is_playing=True) == 41


def test_a_stopped_counter_returns_the_position_as_reported(
    advance_time: Callable[[float], None],
) -> None:
    """Without a stream to count on in, a jump back is a jump back."""
    counter = StreamPositionCounter()
    counter.start()
    counter.count_on(40, is_playing=True)
    counter.count_on(0, is_playing=True)
    counter.stop()

    assert counter.count_on(12, is_playing=True) == 12
    advance_time(10)
    assert counter.count_on(2, is_playing=True) == 2
