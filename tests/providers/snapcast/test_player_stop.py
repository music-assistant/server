"""Tests for stopping playback on a Snapcast player."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from music_assistant.providers.snapcast.ma_stream import SnapcastMAStream
from music_assistant.providers.snapcast.player import SnapCastPlayer

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


class _Setup:
    """A player whose group plays the stream music-1 of its queue."""

    def __init__(
        self,
        mass: MusicAssistant,
        other_groups: list[SimpleNamespace] | None = None,
        has_control_script: bool = True,
    ) -> None:
        """Set up the player, its group and the running stream."""
        self.set_streams: list[str] = []
        self.group = SimpleNamespace(name="player_1", stream="music-1", set_stream=self._set_stream)
        self.run_ended = asyncio.Event()
        self.provider = MagicMock(mass=mass)
        self.ma_stream = SnapcastMAStream(
            provider=self.provider,
            media=MagicMock(),
            stream_name="music-1",
            source_id="queue-1",
            filter_settings_owner="player_1",
            use_cntrl_script=has_control_script,
        )
        self.ma_stream.snap_stream = MagicMock(identifier="music-1")
        self.ma_stream._streamer_task = mass.create_task(self._run())
        self.streams = {"music-1": self.ma_stream}
        self.provider.get_snap_ma_stream = self.streams.get
        self.provider.ensure_player_owned_group = AsyncMock(return_value=self.group)
        self.provider._snapserver.groups = [self.group, *(other_groups or [])]
        self.player_by_queue_id = {"queue-1": "room_1"}
        mass.player_queues = MagicMock(player_id_for=self.player_by_queue_id.__getitem__)
        self.player = SnapCastPlayer.__new__(SnapCastPlayer)
        self.player.mass = mass
        self.player._protocol_id = "player_1"
        self.player._player = None
        self.player._provider = self.provider
        self.player._update_worker = None
        self.player._on_detach_callbacks = []
        self.player.snap_client = SimpleNamespace(group=self.group)
        self.player.poke_player_update = MagicMock()  # type: ignore[method-assign]

    async def end_run(self) -> None:
        """End the run of the stream, and let whatever waits for that finish."""
        self.run_ended.set()
        for _ in range(5):
            await asyncio.sleep(0)

    async def _set_stream(self, stream_id: str) -> None:
        self.set_streams.append(stream_id)
        self.group.stream = stream_id

    async def _run(self) -> None:
        await self.run_ended.wait()


async def test_stop_stops_the_stream_the_group_was_playing(mass_minimal: MusicAssistant) -> None:
    """
    Regression: stop must stop the stream, not only move the group to the default stream.

    A stream left running keeps playing the old session, and a replay that reuses it
    plays that audio before the new one.
    """
    setup = _Setup(mass_minimal)

    await setup.player.stop()

    assert setup.group.stream == "default"
    assert setup.ma_stream._stop_requested


async def test_stop_keeps_a_stream_other_groups_still_play(mass_minimal: MusicAssistant) -> None:
    """A stream shared with other groups, e.g. a universal group, keeps playing for them."""
    setup = _Setup(mass_minimal, other_groups=[SimpleNamespace(stream="music-1")])

    await setup.player.stop()

    assert not setup.ma_stream._stop_requested


async def test_group_returns_to_its_stream_once_the_stream_is_idle(
    mass_minimal: MusicAssistant,
) -> None:
    """A stop is silent at once, and the Snapcast client gets its controls back after the run."""
    setup = _Setup(mass_minimal)

    await setup.player.stop()
    await asyncio.sleep(0)
    assert setup.set_streams == ["default"]

    await setup.end_run()
    assert setup.set_streams == ["default", "music-1"]


async def test_second_stop_keeps_the_return_to_the_stream(mass_minimal: MusicAssistant) -> None:
    """A stop of a player that was just stopped does not cost the client its controls."""
    setup = _Setup(mass_minimal)

    await setup.player.stop()
    await setup.player.stop()
    await setup.end_run()

    assert setup.set_streams == ["default", "default", "music-1"]


async def test_group_stays_when_another_player_took_the_queue(mass_minimal: MusicAssistant) -> None:
    """A group does not return to the stream of a queue that another player plays by now."""
    setup = _Setup(mass_minimal)

    await setup.player.stop()
    setup.ma_stream._filter_settings_owner = "player_2"
    await setup.end_run()

    assert setup.set_streams == ["default"]


async def test_group_stays_when_the_queue_moved_to_another_player(
    mass_minimal: MusicAssistant,
) -> None:
    """A client does not get the controls of a queue that plays on another speaker by now."""
    setup = _Setup(mass_minimal)

    await setup.player.stop()
    # a player of another kind leaves the owner of the filter settings as it is
    setup.player_by_queue_id["queue-1"] = "room_2"
    await setup.end_run()

    assert setup.set_streams == ["default"]


async def test_group_stays_when_it_plays_something_else(mass_minimal: MusicAssistant) -> None:
    """A group that was put on another stream meanwhile is left there."""
    setup = _Setup(mass_minimal)

    await setup.player.stop()
    setup.group.stream = "other"
    await setup.end_run()

    assert setup.set_streams == ["default"]


async def test_group_stays_when_it_has_another_owner(mass_minimal: MusicAssistant) -> None:
    """A player that joined the group of another player does not move that group."""
    setup = _Setup(mass_minimal)

    await setup.player.stop()
    setup.group.name = "player_2"
    await setup.end_run()

    assert setup.set_streams == ["default"]


async def test_group_stays_when_the_stream_was_removed(mass_minimal: MusicAssistant) -> None:
    """A group does not return to a stream that no longer exists."""
    setup = _Setup(mass_minimal)

    await setup.player.stop()
    setup.streams.clear()
    await setup.end_run()

    assert setup.set_streams == ["default"]


async def test_group_stays_without_a_control_script(mass_minimal: MusicAssistant) -> None:
    """A stream without controls has nothing to return for."""
    setup = _Setup(mass_minimal, has_control_script=False)

    await setup.player.stop()
    await setup.end_run()

    assert setup.set_streams == ["default"]


async def test_detach_cancels_the_return_and_leaves_the_run_alone(
    mass_minimal: MusicAssistant,
) -> None:
    """A detached player no longer moves its group, and the stream ends its run normally."""
    setup = _Setup(mass_minimal)
    run = setup.ma_stream._streamer_task
    assert run is not None

    await setup.player.stop()
    await setup.player.on_detach()
    await setup.end_run()

    assert setup.set_streams == ["default"]
    assert run.done()
    assert not run.cancelled()


async def test_play_cancels_the_return(mass_minimal: MusicAssistant) -> None:
    """A play command decides itself where the group goes."""
    setup = _Setup(mass_minimal)
    setup.provider.get_snapcast_media_stream = AsyncMock(return_value=None)

    await setup.player.stop()
    await setup.player.play_media(MagicMock())
    await setup.end_run()

    assert setup.set_streams == ["default"]
