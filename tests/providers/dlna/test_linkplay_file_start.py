"""Tests for where a LinkPlay device that plays through DLNA starts the file it is handed."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from async_upnp_client.profiles.dlna import TransportState
from music_assistant_models.enums import PlaybackState

from music_assistant.models.player import PlayerMedia
from music_assistant.providers.dlna import player as dlna_player
from music_assistant.providers.dlna.player import DLNAPlayer
from tests.common import MockProvider

STREAM_URL = "http://192.168.1.2:8097/single/session1/queue1/q2/renderer.wav"
NEXT_URL = "http://192.168.1.2:8097/single/session1/queue1/q3/renderer.wav"
LINKPLAY = "Linkplay Technology Inc."
MEDIA = PlayerMedia(uri="library://track/1", title="Buena", duration=198, queue_item_id="q2")
LOADING = TransportState.TRANSITIONING
PLAYING = TransportState.PLAYING


@pytest.fixture(autouse=True)
def no_wait_between_reads() -> Iterator[None]:
    """Read the device again at once, so a test does not wait for the interval."""
    with patch.object(dlna_player, "FILE_START_CHECK_INTERVAL", 0):
        yield


def _player(
    reads: list[tuple[int, int, TransportState]],
    manufacturer: str = LINKPLAY,
    served_as_file: bool = True,
) -> tuple[DLNAPlayer, MagicMock]:
    """
    Return a renderer and its mocked device, which reports the given reads one by one.

    :param reads: The position, duration and transport state of the file at each read; the
        last one is repeated.
    :param manufacturer: The manufacturer the device reports.
    :param served_as_file: Whether the stream of the track is answered as a file.
    """
    provider = MockProvider("dlna", instance_id="dlna_test")
    provider.mass.streams.resolve_stream_url = AsyncMock(side_effect=[STREAM_URL, NEXT_URL])
    provider.mass.streams.stream_url_serves_as_file = MagicMock(return_value=served_as_file)
    provider.mass.create_task = MagicMock(side_effect=asyncio.ensure_future)
    device = MagicMock()
    device.manufacturer = manufacturer
    device.profile_device.available = True
    device.has_next_transport_uri = True
    device.can_stop = True
    device.current_track_uri = STREAM_URL
    for command in (
        "async_stop",
        "async_set_transport_uri",
        "async_set_next_transport_uri",
        "async_wait_for_can_play",
        "async_play",
    ):
        setattr(device, command, AsyncMock())
    remaining = list(reads)

    async def _read(*_args: object, **_kwargs: object) -> None:
        position, duration, state = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        device.media_position = position
        device.media_position_updated_at = datetime.now(UTC)
        device.media_duration = duration
        device.transport_state = state

    device._async_poll_state_variables = AsyncMock(side_effect=_read)
    player = DLNAPlayer(
        provider,  # type: ignore[arg-type]
        "renderer",
        "http://192.168.1.50:8080/description.xml",
        device,
    )
    player._attr_available = True
    player.update_state = MagicMock()  # type: ignore[misc,method-assign]
    return player, device


async def _play(player: DLNAPlayer) -> None:
    """
    Hand the renderer the track and let the check of its start run to its end.

    :param player: The renderer to hand the track to.
    """
    await player.play_media(MEDIA)
    if player._file_start_check is not None:
        await player._file_start_check


@pytest.mark.parametrize("position", [1, 10, 250])
async def test_a_file_the_device_loads_further_in_is_handed_over_again_once(
    position: int,
) -> None:
    """A device that loads a new file where an earlier seek on it went gets the file again."""
    player, device = _player([(position, 198, LOADING), (position, 198, PLAYING)])

    await _play(player)

    first = device.async_set_transport_uri.await_args_list[0]
    assert device.async_set_transport_uri.await_args_list == [first, first]
    assert first.args[0] == STREAM_URL
    assert device.async_play.await_count == 2
    assert player.elapsed_time == 0


async def test_the_position_the_device_loaded_the_file_at_first_is_not_shown() -> None:
    """The old seek target the device reported before the second handover is no position."""
    player, device = _player([(40, 198, LOADING)])

    await _play(player)
    player._update_elapsed_time(PlaybackState.PLAYING, PlaybackState.PLAYING)

    assert device.async_set_transport_uri.await_count == 2
    assert player._attr_elapsed_time == 0


def _take_position(player: DLNAPlayer) -> float | None:
    """
    Take the position the device reports over, as its state event does.

    :param player: The renderer whose elapsed time is updated.
    :return: The elapsed time after it.
    """
    playback_state = player._get_playback_state()
    assert playback_state is not None
    player._update_elapsed_time(playback_state, PlaybackState.PLAYING)
    return player._attr_elapsed_time


def _publish_each_read(player: DLNAPlayer, device: MagicMock) -> list[float | None]:
    """
    Take the position over after each read of the device.

    :param player: The renderer whose elapsed time is updated.
    :param device: Its mocked device.
    :return: The elapsed time after each read, in order.
    """
    shown: list[float | None] = []
    read = device._async_poll_state_variables.side_effect

    async def _read_and_publish(*args: object, **kwargs: object) -> None:
        await read(*args, **kwargs)
        shown.append(_take_position(player))

    device._async_poll_state_variables.side_effect = _read_and_publish
    return shown


async def test_the_old_seek_target_is_never_the_elapsed_time() -> None:
    """The position of a file the device loads at an old seek target is not taken over."""
    player, device = _player([(10, 198, LOADING)])
    shown = _publish_each_read(player, device)

    await _play(player)
    shown.append(_take_position(player))

    assert device.async_set_transport_uri.await_count == 2
    assert shown == [0, 0]


async def test_a_stop_right_after_a_start_at_an_old_seek_target_leaves_no_position() -> None:
    """A file stopped while its start is checked keeps MA's own position, not the old target."""
    player, device = _player([(10, 198, LOADING)])
    shown = _publish_each_read(player, device)
    stopped = asyncio.Event()

    async def _hand_over(*_args: object) -> None:
        if device.async_set_transport_uri.await_count > 1:
            await stopped.wait()

    device.async_set_transport_uri.side_effect = _hand_over
    await player.play_media(MEDIA)
    check = player._file_start_check
    assert check is not None
    await asyncio.sleep(0)

    await player.stop()
    stopped.set()
    await asyncio.wait([check])
    device.transport_state = TransportState.STOPPED
    _take_position(player)

    assert shown == [0]
    assert player._attr_elapsed_time == 0
    assert device.async_play.await_count == 1


async def test_a_file_the_device_starts_at_its_beginning_is_not_handed_over_again() -> None:
    """The check ends once the device plays the file from its start."""
    player, device = _player([(0, 198, LOADING), (0, 198, PLAYING), (10, 198, PLAYING)])

    await _play(player)

    assert device.async_set_transport_uri.await_count == 1
    assert device._async_poll_state_variables.await_count == 2


async def test_the_start_of_a_file_is_checked_until_the_device_plays_it() -> None:
    """A report at 0 s while the device loads the file does not end the check of its start."""
    player, device = _player([(0, 198, LOADING), (10, 198, LOADING)])

    await _play(player)

    assert device.async_set_transport_uri.await_count == 2


async def test_a_file_reported_at_its_end_is_not_handed_over_again() -> None:
    """The report of a file at its end, which the device gives before it loads it, is no start."""
    player, device = _player([(198, 198, PLAYING), (0, 198, PLAYING)])

    await _play(player)

    assert device.async_set_transport_uri.await_count == 1


async def test_the_check_ends_when_the_device_does_not_play_the_file_in_time() -> None:
    """A device that keeps reporting the start of a file it does not play is left alone."""
    player, device = _player([(0, 198, LOADING)])

    with patch.object(dlna_player, "FILE_START_CHECK_TIMEOUT", 0.05):
        await _play(player)

    assert device.async_set_transport_uri.await_count == 1


@pytest.mark.parametrize(
    ("manufacturer", "served_as_file"),
    [("Sonos, Inc.", True), ("Lautsprecher Teufel GmbH", True), (LINKPLAY, False)],
)
async def test_only_a_file_on_linkplay_firmware_is_checked(
    manufacturer: str, served_as_file: bool
) -> None:
    """Another renderer, or a stream without parts, is never handed over a second time."""
    player, device = _player(
        [(10, 198, LOADING)], manufacturer=manufacturer, served_as_file=served_as_file
    )

    await _play(player)

    assert player._file_start_check is None
    device._async_poll_state_variables.assert_not_awaited()
    assert device.async_set_transport_uri.await_count == 1


async def test_a_file_the_device_moved_on_from_is_not_handed_over_again() -> None:
    """A device that reports another track than the file it was handed is left alone."""
    player, device = _player([(10, 198, LOADING)])
    device.current_track_uri = "http://192.168.1.9/other.mp3"

    await _play(player)

    assert device.async_set_transport_uri.await_count == 1


async def test_a_file_that_was_stopped_is_not_handed_over_again() -> None:
    """A file Music Assistant stopped before the device played it stays stopped."""
    player, device = _player([(10, 198, LOADING)])
    read_due = asyncio.Event()
    read = device._async_poll_state_variables.side_effect

    async def _late_read(*args: object, **kwargs: object) -> None:
        await read_due.wait()
        await read(*args, **kwargs)

    device._async_poll_state_variables.side_effect = _late_read
    await player.play_media(MEDIA)
    check = player._file_start_check
    assert check is not None
    await asyncio.sleep(0)

    await player.stop()
    read_due.set()
    await asyncio.wait([check])

    assert check.cancelled()
    assert device.async_set_transport_uri.await_count == 1
    assert device.async_play.await_count == 1


async def test_the_next_track_is_handed_over_after_the_second_handover() -> None:
    """The next track the queue hands over while the start is checked is kept."""
    player, device = _player([(10, 198, LOADING), (0, 198, PLAYING)])
    read_due = asyncio.Event()
    read = device._async_poll_state_variables.side_effect

    async def _late_read(*args: object, **kwargs: object) -> None:
        await read_due.wait()
        await read(*args, **kwargs)

    device._async_poll_state_variables.side_effect = _late_read
    commands = MagicMock()
    commands.attach_mock(device.async_set_transport_uri, "uri")
    commands.attach_mock(device.async_set_next_transport_uri, "next_uri")
    await player.play_media(MEDIA)
    enqueue = asyncio.ensure_future(
        player.enqueue_next_media(
            PlayerMedia(uri="library://track/2", title="Next", queue_item_id="q3")
        )
    )
    await asyncio.sleep(0)

    read_due.set()
    await enqueue

    handed_over = [c for c in commands.mock_calls if c != call.next_uri("", "", "")]
    assert [(name, args[0]) for name, args, _ in handed_over] == [
        ("uri", STREAM_URL),
        ("uri", STREAM_URL),
        ("next_uri", NEXT_URL),
    ]
