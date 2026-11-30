"""Shared fixtures for the Samsung WAM tests: a real player on a faked speaker and server."""

from __future__ import annotations

from collections.abc import Coroutine, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from music_assistant.providers.samsung_wam.player import WamPlayer

MAC_ADDRESS = "AA:BB:CC:00:00:02"
LEADER_MAC = "AA:BB:CC:00:00:01"


def speaker_attributes(**overrides: Any) -> SimpleNamespace:
    """
    Return the raw attributes pywam reports for a speaker playing over Wi-Fi.

    :param overrides: Attributes to replace.
    """
    attributes: dict[str, Any] = {
        "mac": MAC_ADDRESS,
        "name": "Kitchen",
        "model": "HW-K950",
        "software_version": "1.0",
        "source": "Wi-Fi",
        "source_list": ["Wi-Fi", "Bluetooth", "AUX"],
        "master_mac": None,
        "is_slave": False,
        "volume": 20,
        "muted": False,
        "_playstatus": "play",
    }
    attributes.update(overrides)
    return SimpleNamespace(**attributes)


@pytest.fixture
def speaker() -> MagicMock:
    """Return a connected pywam speaker stand-in that records the commands it gets."""
    speaker = MagicMock()
    speaker.is_connected = True
    speaker.attribute = speaker_attributes()
    for command in ("cmd_play", "cmd_pause", "play_url", "select_source", "disconnect"):
        setattr(speaker, command, AsyncMock())
    speaker.client.request = AsyncMock()
    return speaker


@pytest.fixture
def player(speaker: MagicMock) -> WamPlayer:
    """Return a real WAM player attached to a faked server, playing on the given speaker."""
    provider = MagicMock()
    provider.instance_id = "samsung_wam"
    provider.groups.states = {}
    wam_player = WamPlayer(provider, "192.168.1.97", "udn-1", MAC_ADDRESS, speaker)
    provider.get_protocol.side_effect = lambda protocol_id: (
        wam_player if protocol_id == MAC_ADDRESS else None
    )
    mass = provider.mass
    mass.player_queues.stop = AsyncMock()
    mass.player_queues.resume = AsyncMock()
    mass.player_queues.get.return_value = SimpleNamespace(queue_id="kitchen")
    mass.streams.resolve_stream_url = AsyncMock(return_value="http://ma/single/kitchen.flac")
    # background tasks are recorded by name and not run
    mass.started_tasks = []
    mass.create_task.side_effect = lambda coro, *_args, **_kwargs: _record_task(
        mass.started_tasks, coro
    )
    attached = MagicMock(player_id="kitchen", extra_data={})
    attached.attached_protocols = {MAC_ADDRESS: wam_player}
    wam_player.set_player(attached)
    return wam_player


@pytest.fixture
def no_retry_wait() -> Iterator[AsyncMock]:
    """
    Retry failed speaker commands without waiting.

    Only for tests without a running server: this replaces asyncio.sleep everywhere.
    """
    with patch(
        "music_assistant.providers.samsung_wam.features.base.asyncio.sleep", new=AsyncMock()
    ) as sleep:
        yield sleep


def _record_task(started: list[str], coro: Any) -> MagicMock:
    """Record the name of a background task and close it without running it."""
    if isinstance(coro, Coroutine):
        started.append(coro.__qualname__)
        coro.close()
    return MagicMock()
