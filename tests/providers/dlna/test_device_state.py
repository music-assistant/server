"""Tests for the state the DLNA player reads from its device."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from types import MethodType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from async_upnp_client.exceptions import UpnpError
from async_upnp_client.profiles.dlna import TransportState
from music_assistant_models.enums import PlaybackState, PlayerFeature

from music_assistant.mass import MusicAssistant
from music_assistant.models.player import PlayerMedia
from music_assistant.providers.dlna.player import DLNAPlayer
from tests.common import MockProvider

REPORTED_AT = datetime(2026, 8, 7, 12, 0, 0, tzinfo=UTC)
STALE_POSITION = 120.0
STALE_REPORTED_AT = 1000.0


def _mock_device(**device_state: Any) -> MagicMock:
    """
    Return a mocked device that fully reports its state.

    :param device_state: Attributes to override on the device.
    """
    device = MagicMock()
    device.profile_device.available = True
    device.name = "Living Room Renderer"
    device.volume_level = 0.5
    device.is_volume_muted = False
    device.transport_state = TransportState.PLAYING
    device.current_track_uri = "http://192.168.1.10/stream.mp3"
    device.media_title = "Test Title"
    device.media_artist = "Test Artist"
    device.media_album_name = "Test Album"
    device.media_image_url = "http://192.168.1.10/cover.jpg"
    device.media_duration = 240
    device.media_position = 42
    device.media_position_updated_at = REPORTED_AT
    for name, value in device_state.items():
        setattr(device, name, value)
    return device


def _player(device: MagicMock) -> DLNAPlayer:
    """
    Return a player for the given device that already knows a position.

    :param device: The mocked device to attach to the player.
    """
    provider = MockProvider("dlna", instance_id="dlna_test")
    provider.mass.streams.base_url = "http://192.168.1.2:8097"

    player = DLNAPlayer(
        provider,  # type: ignore[arg-type]
        "uuid:dlna-player",
        "http://192.168.1.10/description.xml",
        device=device,
    )
    player._attr_elapsed_time = STALE_POSITION
    player._attr_elapsed_time_last_updated = STALE_REPORTED_AT
    return player


async def _updated_player(**device_state: Any) -> DLNAPlayer:
    """
    Run a state update on a player that already knows a position, and return it.

    :param device_state: Attributes to override on the fully reporting mocked device.
    """
    player = _player(_mock_device(**device_state))
    await player.set_dynamic_attributes()
    return player


async def test_zero_position_replaces_the_previous_one() -> None:
    """A device restarting a track reports 0, which must not be read as 'unknown'."""
    player = await _updated_player(media_position=0)

    assert player.elapsed_time == 0.0
    assert player.elapsed_time_last_updated == REPORTED_AT.timestamp()


async def test_known_position_is_applied() -> None:
    """A position reported by the device is adopted together with its timestamp."""
    player = await _updated_player(media_position=42)

    assert player.elapsed_time == 42.0
    assert player.elapsed_time_last_updated == REPORTED_AT.timestamp()


async def test_missing_position_keeps_the_previous_one() -> None:
    """A device that reports no position at all leaves the known position alone."""
    player = await _updated_player(media_position=None)

    assert player.elapsed_time == STALE_POSITION
    assert player.elapsed_time_last_updated == STALE_REPORTED_AT


async def test_position_from_before_a_resume_is_not_extrapolated() -> None:
    """
    A position reported from before a resume is anchored at the resume.

    A device does not re-stamp a position that did not change, so the timestamp it
    reports right after a resume still dates from before the pause.
    """
    paused_at = datetime.now(UTC) - timedelta(minutes=10)
    device = _mock_device(
        transport_state=TransportState.PAUSED_PLAYBACK,
        media_position=200,
        media_position_updated_at=paused_at,
    )
    player = _player(device)
    await player.set_dynamic_attributes()

    device.transport_state = TransportState.PLAYING
    resumed_at = time.time()
    await player.set_dynamic_attributes()

    assert player.elapsed_time == 200.0
    assert player.elapsed_time_last_updated is not None
    assert player.elapsed_time_last_updated >= resumed_at


class _Clock:
    """Stand-in for the time module that the test moves forward by hand."""

    def __init__(self, now: float) -> None:
        self.now = now

    def time(self) -> float:
        return self.now


def _mock_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """
    Replace the clock of the player and of its base class by one moved forward by hand.

    :param monkeypatch: The pytest monkeypatch fixture.
    """
    clock = _Clock(REPORTED_AT.timestamp() + 600)
    monkeypatch.setattr("music_assistant.providers.dlna.player.time", clock)
    monkeypatch.setattr("music_assistant.models.player_protocol.time", clock)
    return clock


def _stamp(clock: _Clock) -> datetime:
    """
    Return the current time of the mocked clock as a device position timestamp.

    :param clock: The mocked clock.
    """
    return datetime.fromtimestamp(clock.now, UTC)


async def _start(
    monkeypatch: pytest.MonkeyPatch, media_position: float | None
) -> tuple[DLNAPlayer, MagicMock, _Clock]:
    """
    Start playback on a mocked clock the way play_media does, and return the player.

    :param monkeypatch: The pytest monkeypatch fixture.
    :param media_position: The position the device reports.
    """
    clock = _mock_clock(monkeypatch)
    device = _mock_device(
        transport_state=TransportState.STOPPED,
        media_position=media_position,
        media_position_updated_at=REPORTED_AT,
        async_update=AsyncMock(),
    )
    player = _player(device)
    await player.set_dynamic_attributes()
    # what play_media assumes until the device reports otherwise
    player._attr_playback_state = PlaybackState.PLAYING
    player._attr_elapsed_time = 0
    player._attr_elapsed_time_last_updated = clock.now
    device.transport_state = TransportState.PLAYING
    if media_position is not None:
        device.media_position_updated_at = _stamp(clock)
    await player.set_dynamic_attributes()
    return player, device, clock


async def _set_state(player: DLNAPlayer, device: MagicMock, state: TransportState) -> None:
    """
    Let the device report a new transport state, which polls it first like the event does.

    :param player: The player of the device.
    :param device: The mocked device.
    :param state: The transport state the device reports.
    """
    device.transport_state = state
    await player.poll()
    await player.set_dynamic_attributes()


async def _send_avtransport_event(player: DLNAPlayer, name: str, value: Any) -> None:
    """
    Let the device send an AVTransport event with one state variable, and wait for its handling.

    :param player: The player of the device.
    :param name: The name of the state variable.
    :param value: The value of the state variable.
    """
    tasks: list[Coroutine[Any, Any, Any]] = []
    player.mass.create_task = lambda target, **_kwargs: tasks.append(target)  # type: ignore[assignment]
    service = MagicMock()
    service.service_id = "urn:upnp-org:serviceId:AVTransport"
    state_variable = MagicMock()
    state_variable.name = name
    state_variable.value = value
    player._handle_event(service, [state_variable])
    for task in tasks:
        await task


@pytest.mark.parametrize("media_position", [0, None])
async def test_resume_continues_on_a_device_that_does_not_advance_its_position(
    monkeypatch: pytest.MonkeyPatch, media_position: int | None
) -> None:
    """
    A resume continues from the pause on a device whose position does not move.

    Some LinkPlay devices report 00:00:00 for as long as they play, others no position at
    all, so what the device reports after a resume is no better than before the pause.
    """
    player, device, clock = await _start(monkeypatch, media_position)
    clock.now += 12
    await _set_state(player, device, TransportState.PAUSED_PLAYBACK)
    clock.now += 90
    await _set_state(player, device, TransportState.PLAYING)

    assert player.elapsed_time == 12.0
    assert player.elapsed_time_last_updated == clock.now

    clock.now += 16
    await _set_state(player, device, TransportState.PAUSED_PLAYBACK)
    clock.now += 30
    await _set_state(player, device, TransportState.PLAYING)
    clock.now += 2

    assert player.corrected_elapsed_time == 30.0


async def test_placeholder_position_restamped_during_the_pause_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An event that repeats 00:00:00 during the pause re-stamps it, which changes nothing."""
    player, device, clock = await _start(monkeypatch, 0)
    clock.now += 12
    await _set_state(player, device, TransportState.PAUSED_PLAYBACK)
    clock.now += 40
    device.media_position_updated_at = _stamp(clock)
    await player.set_dynamic_attributes()
    clock.now += 50
    await _set_state(player, device, TransportState.PLAYING)

    assert player.elapsed_time == 12.0
    assert player.elapsed_time_last_updated == clock.now


async def test_normal_device_that_reports_late_after_play_media_is_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device that was slow to start is not taken to be stuck at its first position."""
    player, device, clock = await _start(monkeypatch, None)
    clock.now += 9
    device.media_position = 1
    device.media_position_updated_at = _stamp(clock)
    await _set_state(player, device, TransportState.PLAYING)

    assert player.corrected_elapsed_time == 1.0

    clock.now += 10
    device.volume_level = 0.3
    await player.set_dynamic_attributes()

    assert player.corrected_elapsed_time == 11.0


@pytest.mark.parametrize("media_position", [0, None])
async def test_stop_starts_the_position_over(
    monkeypatch: pytest.MonkeyPatch, media_position: int | None
) -> None:
    """Playback that starts over after a stop starts from 0, or the device's position, again."""
    player, device, clock = await _start(monkeypatch, media_position)
    clock.now += 12
    await _set_state(player, device, TransportState.PAUSED_PLAYBACK)
    await _set_state(player, device, TransportState.STOPPED)
    clock.now += 5
    await _set_state(player, device, TransportState.PLAYING)

    assert player.elapsed_time == 0.0
    assert player.elapsed_time_last_updated == clock.now


async def test_next_track_starts_at_0_on_a_device_that_reports_no_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track the device moves on to by itself starts at 0, not where the last one was."""
    player, device, clock = await _start(monkeypatch, None)
    clock.now += 60
    device.current_track_uri = "http://192.168.1.10/next.mp3"
    await player.set_dynamic_attributes()

    assert player.elapsed_time == 0.0
    assert player.elapsed_time_last_updated == clock.now


async def test_next_track_starts_at_0_when_the_zero_position_keeps_its_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fixed 00:00:00 with an unchanged timestamp does not carry the last track's time over."""
    player, device, clock = await _start(monkeypatch, 0)
    clock.now += 60
    device.current_track_uri = "http://192.168.1.10/next.mp3"
    await player.set_dynamic_attributes()

    assert player.corrected_elapsed_time == 0.0


async def test_position_kept_from_before_a_stop_does_not_count_as_moving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A stopped device that still reports its old position is not taken to advance.

    Otherwise the 00:00:00 it reports once playing differs from that old position, and a
    resume would start the elapsed time over again.
    """
    clock = _mock_clock(monkeypatch)
    device = _mock_device(
        transport_state=TransportState.STOPPED,
        media_position=200,
        media_position_updated_at=REPORTED_AT,
        async_update=AsyncMock(),
    )
    player = _player(device)
    await player.set_dynamic_attributes()
    player._attr_playback_state = PlaybackState.PLAYING
    player._attr_elapsed_time = 0
    player._attr_elapsed_time_last_updated = clock.now
    device.transport_state = TransportState.PLAYING
    device.media_position = 0
    device.media_position_updated_at = _stamp(clock)
    await player.set_dynamic_attributes()
    clock.now += 12
    await _set_state(player, device, TransportState.PAUSED_PLAYBACK)
    clock.now += 30
    await _set_state(player, device, TransportState.PLAYING)

    assert player.elapsed_time == 12.0
    assert player.elapsed_time_last_updated == clock.now


async def _play_media(
    player: DLNAPlayer,
    device: MagicMock,
    *,
    on_stop: Callable[[], Coroutine[Any, Any, None]] | None = None,
    on_load: Callable[[float], Coroutine[Any, Any, None]] | None = None,
    on_play: Callable[[], Coroutine[Any, Any, None]] | None = None,
) -> None:
    """
    Hand the device new media the way the queue does, without waiting for its events.

    :param player: The player of the device.
    :param device: The mocked device.
    :param on_stop: What the device does when it gets the stop command.
    :param on_load: What the device does before it accepts the play command.
    :param on_play: What the device does when it gets the play command.
    """
    player.mass.streams.resolve_stream_url = AsyncMock(  # type: ignore[method-assign]
        return_value="http://192.168.1.2:8097/flow/session/queue/item.flac"
    )
    player.mass.streams.stream_url_serves_as_file = MagicMock(  # type: ignore[method-assign]
        return_value=False
    )
    device.async_stop = AsyncMock(side_effect=on_stop)
    device.async_set_next_transport_uri = AsyncMock()
    device.async_set_transport_uri = AsyncMock()
    device.async_wait_for_can_play = AsyncMock(side_effect=on_load)
    device.async_play = AsyncMock(side_effect=on_play)
    with patch.object(DLNAPlayer, "update_state"):
        await player.play_media(PlayerMedia(uri="library://track/1", title="Track"))
    device.current_track_uri = player._attr_current_media.uri  # type: ignore[union-attr]


@pytest.mark.parametrize("stopped_first", [True, False])
async def test_new_media_does_not_start_where_the_device_was_last_polled(
    monkeypatch: pytest.MonkeyPatch, stopped_first: bool
) -> None:
    """
    New media starts at 0, not at the position the device had before it.

    The device is only polled for its position while it plays or is paused, and its
    transitioning state sends no poll, so until it plays it still holds the old position:
    where it was paused before a stop, or where it was in the media it played before.
    """
    player, device, clock = await _start(monkeypatch, 0)
    clock.now += 26
    device.media_position = 26
    device.media_position_updated_at = _stamp(clock)
    await _set_state(player, device, TransportState.PAUSED_PLAYBACK)
    if stopped_first:
        clock.now += 30
        await _set_state(player, device, TransportState.STOPPED)
    clock.now += 1
    await _play_media(player, device)
    device.transport_state = TransportState.TRANSITIONING
    await _send_avtransport_event(player, "TransportState", TransportState.TRANSITIONING)

    assert player.corrected_elapsed_time == 0.0

    async def _async_update(**_kwargs: Any) -> None:
        """Answer the poll with the position of the new media."""
        device.media_position = 0
        device.media_position_updated_at = _stamp(clock)

    device.async_update = _async_update
    clock.now += 0.2
    device.transport_state = TransportState.PLAYING
    await _send_avtransport_event(player, "TransportState", TransportState.PLAYING)
    clock.now += 2

    assert player.corrected_elapsed_time == 2.0


async def test_device_started_again_after_a_stop_does_not_start_where_it_was_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device that is started again by itself after a stop does not resume the old position."""
    player, device, clock = await _start(monkeypatch, 0)
    clock.now += 26
    device.media_position = 26
    device.media_position_updated_at = _stamp(clock)
    await _set_state(player, device, TransportState.PAUSED_PLAYBACK)
    clock.now += 30
    await _set_state(player, device, TransportState.STOPPED)
    clock.now += 5
    device.transport_state = TransportState.TRANSITIONING
    await _send_avtransport_event(player, "TransportState", TransportState.TRANSITIONING)

    assert player.corrected_elapsed_time == 0.0


async def test_pause_noticed_late_follows_the_position_the_device_paused_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A device that reports where it paused keeps that position until it resumes.

    MA's clock ran on until the pause was noticed, which must not make the device's
    position look stuck once it is reported again.
    """
    player, device, clock = await _start(monkeypatch, 0)
    clock.now += 70
    device.media_position = 70
    device.media_position_updated_at = _stamp(clock)
    await player.set_dynamic_attributes()
    # paused at 100 s, noticed 30 s later
    clock.now += 60
    device.media_position = 100
    device.media_position_updated_at = _stamp(clock)
    await _set_state(player, device, TransportState.PAUSED_PLAYBACK)

    assert player.elapsed_time == 100.0

    clock.now += 10
    await _set_state(player, device, TransportState.PAUSED_PLAYBACK)

    assert player.elapsed_time == 100.0
    clock.now += 30
    await _set_state(player, device, TransportState.PLAYING)

    assert player.elapsed_time == 100.0
    assert player.elapsed_time_last_updated == clock.now


async def test_placeholder_position_restamped_while_playing_is_recognised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device that repeats 00:00:00 every few seconds while playing still pauses in place."""
    player, device, clock = await _start(monkeypatch, 0)
    for _ in range(3):
        clock.now += 4
        device.media_position_updated_at = _stamp(clock)
        await player.set_dynamic_attributes()
    await _set_state(player, device, TransportState.PAUSED_PLAYBACK)

    assert player.elapsed_time == 12.0


@pytest.mark.parametrize("pause", [False, True])
async def test_normal_device_that_stalls_while_restamping_is_followed(
    monkeypatch: pytest.MonkeyPatch, pause: bool
) -> None:
    """A device whose position advanced and then stalls (e.g. buffering) stays where it is."""
    player, device, clock = await _start(monkeypatch, 0)
    for position in (10, 20, 30):
        clock.now += 10
        device.media_position = position
        device.media_position_updated_at = _stamp(clock)
        await player.set_dynamic_attributes()
    # the device re-sends 30 with a fresh timestamp while it buffers
    for _ in range(3):
        clock.now += 5
        device.media_position_updated_at = _stamp(clock)
        await _set_state(player, device, TransportState.PLAYING)

    assert player.corrected_elapsed_time == 30.0
    if pause:
        await _set_state(player, device, TransportState.PAUSED_PLAYBACK)

        assert player.elapsed_time == 30.0

        clock.now += 20
        await _set_state(player, device, TransportState.PLAYING)
    clock.now += 3
    device.media_position = 33
    device.media_position_updated_at = _stamp(clock)
    await _set_state(player, device, TransportState.PLAYING)

    assert player.corrected_elapsed_time == 33.0


async def test_placeholder_position_restamped_after_a_track_change_is_recognised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device that advanced on its last track and re-sends 00:00:00 on the next one."""
    player, device, clock = await _start(monkeypatch, 0)
    clock.now += 10
    device.media_position = 10
    device.media_position_updated_at = _stamp(clock)
    await player.set_dynamic_attributes()
    device.current_track_uri = "http://192.168.1.10/other.mp3"
    device.media_position = 0
    await player.set_dynamic_attributes()
    for _ in range(3):
        clock.now += 4
        device.media_position_updated_at = _stamp(clock)
        await player.set_dynamic_attributes()
    await _set_state(player, device, TransportState.PAUSED_PLAYBACK)

    assert player.elapsed_time == 12.0


async def test_position_of_a_player_found_while_playing_keeps_its_own_anchor() -> None:
    """Without having seen playback start, the timestamp the device reports is all there is."""
    player = await _updated_player(media_position=200, media_position_updated_at=REPORTED_AT)

    assert player.elapsed_time == 200.0
    assert player.elapsed_time_last_updated == REPORTED_AT.timestamp()


async def test_optimistic_playing_state_does_not_hide_the_start_of_playback() -> None:
    """
    Playback starting is tracked from what the device reports, not from what MA assumes.

    A play command marks the player as playing before the device confirms it, which must
    not be mistaken for the player having been playing all along.
    """
    device = _mock_device(
        transport_state=TransportState.STOPPED,
        media_position=200,
        media_position_updated_at=datetime.now(UTC) - timedelta(minutes=10),
    )
    player = _player(device)
    await player.set_dynamic_attributes()

    player._attr_playback_state = PlaybackState.PLAYING
    device.transport_state = TransportState.PLAYING
    started_at = time.time()
    await player.set_dynamic_attributes()

    assert player.elapsed_time_last_updated is not None
    assert player.elapsed_time_last_updated >= started_at


async def test_transport_state_event_polls_before_reading_the_position() -> None:
    """A player that starts playing reports the position of the track it just started."""
    device = _mock_device(
        transport_state=TransportState.STOPPED,
        media_position=200,
        media_position_updated_at=datetime.now(UTC) - timedelta(minutes=10),
    )

    async def _async_update(**_kwargs: Any) -> None:
        """Answer the poll a round trip later with the position of the new track."""
        await asyncio.sleep(0)
        device.transport_state = TransportState.PLAYING
        device.media_position = 0
        device.media_position_updated_at = datetime.now(UTC)

    device.async_update = _async_update

    player = _player(device)
    tasks: list[asyncio.Task[Any]] = []

    def _create_task(target: Coroutine[Any, Any, Any], **_kwargs: Any) -> asyncio.Task[Any]:
        # eager, like the real helper: the stale read happened because the update task
        # ran up to its first suspension before the poll task got its answer
        task: asyncio.Task[Any] = asyncio.Task(
            target, loop=asyncio.get_running_loop(), eager_start=True
        )
        tasks.append(task)
        return task

    player.mass.create_task = _create_task  # type: ignore[assignment]

    service = MagicMock()
    service.service_id = "urn:upnp-org:serviceId:AVTransport"
    state_variable = MagicMock()
    state_variable.name = "TransportState"
    state_variable.value = TransportState.PLAYING

    started_at = time.time()
    player._handle_event(service, [state_variable])
    await asyncio.gather(*tasks)

    assert player.elapsed_time == 0.0
    assert player.elapsed_time_last_updated is not None
    assert player.elapsed_time_last_updated >= started_at


async def test_track_change_event_polls_before_reading_the_position() -> None:
    """A player that moves on to the next track by itself reports the position of that track."""
    device = _mock_device(media_position=100, async_update=AsyncMock())
    player = _player(device)
    await player.set_dynamic_attributes()
    device.media_position = 114
    await player.set_dynamic_attributes()

    async def _async_update(**_kwargs: Any) -> None:
        """Answer the poll with the position of the new track."""
        device.media_position = 0
        device.media_position_updated_at = datetime.now(UTC)

    device.async_update = _async_update
    # the device holds the new uri when the event arrives, without a change of state
    device.current_track_uri = "http://192.168.1.10/next.mp3"
    await _send_avtransport_event(player, "CurrentTrackURI", device.current_track_uri)

    assert player.elapsed_time == 0.0


async def test_event_that_repeats_the_playing_track_does_not_poll() -> None:
    """An event that repeats the uri of the track that plays does not poll the device."""
    device = _mock_device(async_update=AsyncMock())
    player = _player(device)
    await player.set_dynamic_attributes()

    await _send_avtransport_event(player, "CurrentTrackURI", device.current_track_uri)

    device.async_update.assert_not_called()


@pytest.mark.parametrize(("reported", "expected"), [(0.29, 29), (0.5, 50), (0.0, 0), (1.0, 100)])
async def test_volume_level_is_scaled_to_percent(reported: float, expected: int) -> None:
    """The device reports volume as a 0..1 fraction, the player as a percentage."""
    player = await _updated_player(volume_level=reported)

    assert player.volume_level == expected


async def test_unknown_volume_level_stays_unknown() -> None:
    """A device that does not report its volume must not read as volume 0."""
    player = await _updated_player(volume_level=None)

    assert player.volume_level is None


@pytest.mark.parametrize("reported", [True, False])
async def test_mute_state_is_applied(reported: bool) -> None:
    """A mute state reported by the device is adopted as-is."""
    player = await _updated_player(is_volume_muted=reported)

    assert player.volume_muted is reported


async def test_unknown_mute_state_stays_unknown() -> None:
    """A device that does not report its mute state must not read as unmuted."""
    player = await _updated_player(is_volume_muted=None)

    assert player.volume_muted is None


@pytest.mark.parametrize("capable", [True, False])
async def test_spotify_connect_is_exposed_as_controllable_source(capable: bool) -> None:
    """A Spotify Connect session on the device offers the transport controls the device has."""
    player = await _updated_player(
        current_track_uri="spotify:track:4uLU6hMCjMI75M1A2tKUQC",
        has_pause=True,
        has_next=capable,
        has_previous=capable,
        has_seek_rel_time=capable,
        can_seek_rel_time=capable,
    )

    assert player.active_source == "spotify"
    assert len(player.source_list) == 1
    source = player.source_list[0]
    assert source.id == "spotify"
    assert source.passive
    assert source.can_play_pause
    assert source.can_next_previous is capable
    assert source.can_seek is capable


async def test_spotify_seek_follows_live_transport_actions() -> None:
    """Seek isn't offered while the device leaves Seek out of its current transport actions."""
    player = await _updated_player(
        current_track_uri="spotify:track:4uLU6hMCjMI75M1A2tKUQC",
        has_seek_rel_time=True,
        can_seek_rel_time=False,
    )

    assert player.source_list[0].can_seek is False


async def test_spotify_source_is_dropped_when_the_session_ends() -> None:
    """Once the device plays something else, the Spotify source is no longer listed."""
    device = _mock_device(current_track_uri="spotify:track:4uLU6hMCjMI75M1A2tKUQC")
    player = _player(device)
    await player.set_dynamic_attributes()
    device.current_track_uri = "http://192.168.1.2:8097/flow/stream.flac"
    await player.set_dynamic_attributes()

    assert player.active_source is None
    assert player.source_list == []


async def test_transport_features_follow_device_capabilities() -> None:
    """Next/previous and seek are advertised only when the device has those actions."""
    capable = _player(_mock_device(has_next=True, has_previous=True, has_seek_rel_time=True))
    capable.set_static_attributes()
    limited = _player(_mock_device(has_next=True, has_previous=False, has_seek_rel_time=False))
    limited.set_static_attributes()

    assert {PlayerFeature.NEXT_PREVIOUS, PlayerFeature.SEEK} <= capable.supported_features
    assert PlayerFeature.NEXT_PREVIOUS not in limited.supported_features
    assert PlayerFeature.SEEK not in limited.supported_features


async def test_seek_sends_relative_time() -> None:
    """Seeking sends the position to the device as a relative time."""
    device = _mock_device(async_seek_rel_time=AsyncMock())
    player = _player(device)

    await player.seek(83)

    device.async_seek_rel_time.assert_awaited_once_with(timedelta(seconds=83))


@pytest.mark.parametrize(
    ("command", "action_name"), [("next_track", "Next"), ("previous_track", "Previous")]
)
async def test_skip_is_sent_despite_stale_transport_actions(command: str, action_name: str) -> None:
    """A device whose CurrentTransportActions omits Next/Previous still gets the raw action."""
    action = MagicMock(async_call=AsyncMock())
    device = _mock_device(
        can_next=False, can_previous=False, async_next=AsyncMock(), async_previous=AsyncMock()
    )
    device._action = MagicMock(
        side_effect=lambda _service, name: action if name == action_name else None
    )
    player = _player(device)

    await getattr(player, command)()

    device._action.assert_any_call("AVT", action_name)
    action.async_call.assert_awaited_once_with(InstanceID=0)


@pytest.mark.parametrize(
    ("command", "args"), [("seek", (83,)), ("next_track", ()), ("previous_track", ())]
)
async def test_transport_command_reads_the_new_state_back(
    command: str, args: tuple[int, ...]
) -> None:
    """A device that sends no event for a skip or seek still reports its new track and position."""
    device = _mock_device(
        can_next=True,
        can_previous=True,
        async_seek_rel_time=AsyncMock(),
        async_next=AsyncMock(),
        async_previous=AsyncMock(),
    )

    async def _async_update(**_kwargs: Any) -> None:
        """Answer the poll with the state the command left the device in."""
        device.media_title = "New Title"
        device.media_position = 83
        device.media_position_updated_at = datetime.now(UTC)

    device.async_update = _async_update
    player = _player(device)
    await player.set_dynamic_attributes()
    scheduled: list[tuple[float, Any]] = []

    def _call_later(delay: float, target: Any, *_args: Any, **_kwargs: Any) -> None:
        # the base player also schedules synchronous media callbacks, which are not polls
        if inspect.iscoroutinefunction(target):
            scheduled.append((delay, target))

    player.mass.call_later = _call_later  # type: ignore[method-assign,assignment]

    await getattr(player, command)(*args)
    assert scheduled
    for delay, target in scheduled:
        assert delay < player.poll_interval
        await target()

    assert player.current_media is not None
    assert player.current_media.title == "New Title"
    assert player.elapsed_time == 83.0


@pytest.mark.parametrize(
    ("command", "stops_on_pause", "state_before", "state_after", "expected"),
    [
        ("stop", False, TransportState.PLAYING, TransportState.STOPPED, PlaybackState.IDLE),
        (
            "pause",
            False,
            TransportState.PLAYING,
            TransportState.PAUSED_PLAYBACK,
            PlaybackState.PAUSED,
        ),
        ("pause", True, TransportState.PLAYING, TransportState.STOPPED, PlaybackState.IDLE),
        (
            "play",
            False,
            TransportState.PAUSED_PLAYBACK,
            TransportState.PLAYING,
            PlaybackState.PLAYING,
        ),
    ],
)
async def test_play_pause_and_stop_read_the_new_state_back(
    command: str,
    stops_on_pause: bool,
    state_before: TransportState,
    state_after: TransportState,
    expected: PlaybackState,
) -> None:
    """
    A subscribed device that sends no event for a play, pause or stop still reports its new state.

    :param command: The command sent to the player.
    :param stops_on_pause: Whether the player stops for a pause.
    :param state_before: The transport state of the device before the command.
    :param state_after: The transport state the command leaves the device in.
    :param expected: The playback state the player reports after the command.
    """
    device = _mock_device(
        transport_state=state_before,
        can_stop=True,
        can_pause=True,
        async_stop=AsyncMock(),
        async_pause=AsyncMock(),
        async_play=AsyncMock(),
    )

    async def _async_update(do_ping: bool = True) -> None:
        """Answer the poll like a subscribed device, which only reads its transport state on a ping."""
        if do_ping:
            device.transport_state = state_after

    device.async_update = _async_update
    player = _player(device)
    await player.set_dynamic_attributes()
    scheduled: list[tuple[float, Any]] = []

    def _call_later(delay: float, target: Any, *_args: Any, **_kwargs: Any) -> None:
        # the base player also schedules synchronous media callbacks, which are not polls
        if inspect.iscoroutinefunction(target):
            scheduled.append((delay, target))

    player.mass.call_later = _call_later  # type: ignore[method-assign,assignment]

    with patch.object(
        DLNAPlayer, "stops_on_pause", new_callable=PropertyMock, return_value=stops_on_pause
    ):
        await getattr(player, command)()
    assert scheduled
    for delay, target in scheduled:
        assert delay < player.poll_interval
        await target()

    assert player.playback_state == expected


async def _start_new_media(
    monkeypatch: pytest.MonkeyPatch,
    *,
    plays: bool = True,
    loads_for: float = 0,
    refuses: bool = False,
) -> tuple[DLNAPlayer, MagicMock, _Clock, list[float]]:
    """
    Hand new media to a device, which then reports to be stopped before it plays that media.

    :param monkeypatch: The pytest monkeypatch fixture.
    :param plays: Whether the device plays something else until then.
    :param loads_for: How many seconds the device needs before it accepts the play command.
    :param refuses: Whether the device reports it before it answers the play command, with an error.
    :return: The player, its device, the clock, and the times at which the state is read back.
    """
    clock = _mock_clock(monkeypatch)
    device = _mock_device(
        transport_state=TransportState.PLAYING if plays else TransportState.STOPPED,
        can_stop=plays,
        async_update=AsyncMock(),
    )
    player = _player(device)
    await player.set_dynamic_attributes()
    read_back_at: dict[str, float] = {}

    def _call_later(delay: float, _target: Any, *_args: Any, **kwargs: Any) -> None:
        if str(kwargs.get("task_id")).startswith("dlna_refresh"):
            read_back_at[kwargs["task_id"]] = clock.now + delay

    player.mass.call_later = _call_later  # type: ignore[method-assign,assignment]

    async def _load(_max_wait_time: float) -> None:
        clock.now += loads_for

    async def _report_stopped() -> None:
        device.transport_state = TransportState.STOPPED
        await player.set_dynamic_attributes()
        if refuses:
            raise UpnpError("refused")

    if refuses:
        await _play_media(player, device, on_load=_load, on_play=_report_stopped)
    else:
        await _play_media(player, device, on_load=_load)
        clock.now += 0.2
        await _report_stopped()
    return player, device, clock, sorted(read_back_at.values())


async def test_a_device_that_reports_a_stop_while_it_starts_new_media_shows_as_playing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stop before new media does not show, and a stop once that media plays does."""
    player, device, clock, _ = await _start_new_media(monkeypatch)
    assert player.playback_state == PlaybackState.PLAYING

    for state, expected in (
        (TransportState.TRANSITIONING, PlaybackState.PLAYING),
        (TransportState.PLAYING, PlaybackState.PLAYING),
        (TransportState.STOPPED, PlaybackState.IDLE),
    ):
        clock.now += 0.2
        await _set_state(player, device, state)
        assert player.playback_state == expected


async def test_a_device_that_gets_new_media_shows_as_playing_whatever_it_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device does not show as stopped from the stop before new media until it plays that."""
    clock = _mock_clock(monkeypatch)
    device = _mock_device(
        transport_state=TransportState.PLAYING, can_stop=True, async_update=AsyncMock()
    )
    player = _player(device)
    shown: list[PlaybackState] = []

    async def _report(*states: TransportState) -> None:
        for state in states:
            clock.now += 3
            await _set_state(player, device, state)
            shown.append(player.playback_state)

    async def _stop() -> None:
        await _report(TransportState.STOPPED)

    async def _load(_max_wait_time: float) -> None:
        await _report(TransportState.TRANSITIONING, TransportState.STOPPED)

    await _play_media(player, device, on_stop=_stop, on_load=_load)
    await _report(TransportState.STOPPED)

    assert shown == [PlaybackState.PLAYING] * 4


async def test_a_device_that_refuses_to_stop_still_gets_its_new_media() -> None:
    """New media is played on a device that answers the stop before it with an error."""
    device = _mock_device(can_stop=True)

    await _play_media(_player(device), device, on_stop=AsyncMock(side_effect=UpnpError("refused")))

    device.async_play.assert_awaited_once()


@pytest.mark.parametrize(("plays", "loads_for"), [(True, 0), (False, 0), (True, 8)])
async def test_a_device_that_does_not_start_its_new_media_shows_as_stopped(
    monkeypatch: pytest.MonkeyPatch, plays: bool, loads_for: float
) -> None:
    """
    A device that stays stopped shows so once its state is read back for the last time.

    :param monkeypatch: The pytest monkeypatch fixture.
    :param plays: Whether the device played something else before.
    :param loads_for: How many seconds the device needs before it accepts the play command.
    """
    player, _, clock, read_back_at = await _start_new_media(
        monkeypatch, plays=plays, loads_for=loads_for
    )

    clock.now = read_back_at[-1]
    await player._refresh_state()

    assert player.playback_state == PlaybackState.IDLE


async def test_a_stop_while_a_device_starts_new_media_shows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device that is stopped before it plays its new media is not taken to be starting it."""
    player, _, clock, _ = await _start_new_media(monkeypatch)

    await player.stop()
    clock.now += 1
    await player._refresh_state()

    assert player.playback_state == PlaybackState.IDLE


@pytest.mark.parametrize("plays", [True, False])
async def test_a_device_that_refuses_its_new_media_shows_as_stopped(
    monkeypatch: pytest.MonkeyPatch, plays: bool
) -> None:
    """
    A device that reports its stop and then refuses to play shows as stopped at the next read.

    :param monkeypatch: The pytest monkeypatch fixture.
    :param plays: Whether the device played something else before.
    """
    player, _, clock, read_back_at = await _start_new_media(monkeypatch, plays=plays, refuses=True)

    clock.now = read_back_at[0]
    await player._refresh_state()

    assert player.playback_state == PlaybackState.IDLE


async def test_a_seek_on_the_device_reads_the_new_position_back() -> None:
    """A renderer that asks for its file again after a seek of its own reports where it is."""
    device = _mock_device(media_position=26)

    async def _async_update(**_kwargs: Any) -> None:
        """Answer the poll with the position the seek on the device went to."""
        device.media_position = 60
        device.media_position_updated_at = datetime.now(UTC)

    device.async_update = _async_update
    player = _player(device)
    await player.set_dynamic_attributes()
    scheduled: list[tuple[float, Any]] = []

    def _call_later(delay: float, target: Any, *_args: Any, **_kwargs: Any) -> None:
        # the base player also schedules synchronous media callbacks, which are not polls
        if inspect.iscoroutinefunction(target):
            scheduled.append((delay, target))

    player.mass.call_later = _call_later  # type: ignore[method-assign,assignment]

    player.on_file_requested_again()
    assert scheduled
    for delay, target in scheduled:
        assert delay < player.poll_interval
        await target()

    assert player.elapsed_time == 60.0


async def test_the_requests_of_one_seek_read_the_state_back_once() -> None:
    """The requests a renderer sends for one seek give one pair of refreshes."""
    player = _player(_mock_device())
    mass = player.mass
    mass.loop = asyncio.get_running_loop()
    mass._tracked_timers = {}
    mass.call_later = MethodType(MusicAssistant.call_later, mass)  # type: ignore[method-assign]
    create_task = mass.create_task = MagicMock()  # type: ignore[method-assign]
    player._refresh_state = AsyncMock()  # type: ignore[method-assign]

    with patch("music_assistant.providers.dlna.player.COMMAND_REFRESH_DELAYS", (0.01, 0.02)):
        for _ in range(3):
            player.on_file_requested_again()
        await asyncio.sleep(0.05)

    assert create_task.call_count == 2


async def test_pending_refresh_does_not_reconnect_an_unloaded_player() -> None:
    """A refresh timer that fires after the device was disconnected leaves it disconnected."""
    player = _player(_mock_device())
    player.device = None
    player._device_connect = AsyncMock()  # type: ignore[method-assign]

    await player._refresh_state()

    player._device_connect.assert_not_awaited()
    assert player.device is None


def test_listed_formats_are_the_http_formats_other_than_video_and_images() -> None:
    """The formats a renderer lists come once each, without video, images or other protocols."""
    device = _mock_device(
        sink_protocol_info=[
            "http-get:*:audio/flac:*",
            "http-get:*:audio/L16;rate=44100;channels=2:DLNA.ORG_PN=LPCM",
            "http-get:*:audio/flac:DLNA.ORG_PN=FLAC",
            "http-get:*:application/vnd.apple.mpegurl:*",
            "rtsp-rtp-udp:*:audio/wav:*",
            "http-get:*:video/mp4:*",
            "http-get:*:image/jpeg:*",
            "http-get:*:audio/wav",
        ]
    )

    assert _player(device).listed_formats == [
        "application/vnd.apple.mpegurl",
        "audio/L16;rate=44100;channels=2",
        "audio/flac",
    ]


async def test_the_formats_a_renderer_lists_are_logged() -> None:
    """The formats a renderer lists are logged when it reports them."""
    player = _player(_mock_device(sink_protocol_info=["http-get:*:audio/wav:*"]))
    player.mass.create_task = MagicMock()  # type: ignore[method-assign]
    player.logger = MagicMock()
    service = MagicMock()
    service.service_id = "urn:upnp-org:serviceId:ConnectionManager"
    state_variable = MagicMock()
    state_variable.name = "SinkProtocolInfo"

    player._handle_event(service, [state_variable])

    player.logger.debug.assert_called_once_with(
        "%s lists these formats: %s", player.display_name, "audio/wav"
    )
