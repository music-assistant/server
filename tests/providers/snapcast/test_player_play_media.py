"""Tests for starting playback on a Snapcast player."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant.providers.snapcast.player import SnapCastPlayer


async def test_play_media_on_the_attached_stream_detaches_until_the_new_run_started() -> None:
    """Play on the stream the group is on detaches the group until the new run started."""
    group = SimpleNamespace(name="player_1", stream="music-1", clients=[])
    set_streams: list[str] = []

    async def set_stream(stream_id: str) -> None:
        set_streams.append(stream_id)
        group.stream = stream_id

    group.set_stream = set_stream
    stream_on_start: list[str] = []

    async def wait_for_started(**_: float) -> None:
        stream_on_start.append(group.stream)

    ma_stream = MagicMock(stream_id="music-1")
    ma_stream.start_stream = AsyncMock()
    ma_stream.wait_for_started = wait_for_started
    provider = MagicMock()
    provider.get_snapcast_media_stream = AsyncMock(return_value=ma_stream)
    provider.ensure_player_owned_group = AsyncMock(return_value=group)
    provider._snapserver.groups = [group]
    player = SnapCastPlayer.__new__(SnapCastPlayer)
    player.mass = MagicMock()
    player._protocol_id = "player_1"
    player._player = None
    player._provider = provider
    player._announcement_clip_playing = False
    player.snap_client = SimpleNamespace(group=group)
    player.poke_player_update = MagicMock()  # type: ignore[method-assign]

    await player.play_media(MagicMock())

    assert stream_on_start == ["default"]
    assert set_streams == ["default", "music-1"]


@pytest.mark.parametrize(
    ("is_queue_stream", "announcement_playing", "expected"),
    [
        pytest.param(True, False, "default", id="queue"),
        pytest.param(False, False, "music-1", id="stream shared by several groups"),
        pytest.param(True, True, "music-1", id="members during an announcement"),
    ],
)
async def test_play_media_takes_other_groups_off_the_stream_of_the_queue(
    is_queue_stream: bool, announcement_playing: bool, expected: str
) -> None:
    """A group that stayed on the stream of a queue does not play along on another player."""
    own_group = _make_group("player_1", "default")
    left_behind = _make_group("player_2", "music-1")
    elsewhere = _make_group("player_3", "music-3")
    stream_on_start: list[str] = []

    async def start_stream(**_: bool) -> None:
        stream_on_start.append(left_behind.stream)

    ma_stream = MagicMock(stream_id="music-1", is_queue_stream=is_queue_stream)
    ma_stream.start_stream = start_stream
    provider = MagicMock()
    provider.get_snapcast_media_stream = AsyncMock(return_value=ma_stream)
    provider.ensure_player_owned_group = AsyncMock(return_value=own_group)
    provider._snapserver.groups = [own_group, left_behind, elsewhere]
    player = SnapCastPlayer.__new__(SnapCastPlayer)
    player.mass = MagicMock()
    player._protocol_id = "player_1"
    player._player = None
    player._provider = provider
    player._announcement_clip_playing = announcement_playing
    player.snap_client = SimpleNamespace(group=own_group)
    player.poke_player_update = MagicMock()  # type: ignore[method-assign]

    await player.play_media(MagicMock())

    assert stream_on_start == [expected]
    assert elsewhere.stream == "music-3"


def _make_group(name: str, stream: str) -> SimpleNamespace:
    """Return a Snapcast group on the given stream."""
    group = SimpleNamespace(name=name, stream=stream, clients=[])

    async def set_stream(stream_id: str) -> None:
        group.stream = stream_id

    group.set_stream = set_stream
    return group
