"""Tests for the connection of the MPD Library provider to a real MPD."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from music_assistant_models.errors import ProviderUnavailableError

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant
    from music_assistant.providers.mpd_library.provider import MPDLibraryProvider

    from .conftest import MPDServer


async def test_a_restarted_server_is_used_again(
    provider: MPDLibraryProvider, mpd_server: MPDServer
) -> None:
    """After MPD restarts, the next command opens a new connection; while it is gone, it fails."""
    assert await provider.get_track("Other/untagged.mp3")

    await mpd_server.stop()
    with pytest.raises(ProviderUnavailableError):
        await provider.get_track("Other/untagged.mp3")
    await mpd_server.start()

    assert await provider.get_track("Other/untagged.mp3")


async def test_changes_missed_while_disconnected_are_synced(
    provider: MPDLibraryProvider, mpd_server: MPDServer
) -> None:
    """When the watch on MPD reconnects, the provider plans a sync of what it may have missed."""
    with (
        patch("music_assistant.providers.mpd_library.connection.RECONNECT_DELAY", 0.1),
        patch.object(provider, "_schedule_sync") as schedule_sync,
    ):
        await mpd_server.stop()
        await asyncio.sleep(0.3)
        await mpd_server.start()
        for _ in range(100):
            if schedule_sync.called:
                break
            await asyncio.sleep(0.05)

    assert schedule_sync.called


async def test_the_watch_survives_a_server_not_answering_yet(
    provider: MPDLibraryProvider, mpd_server: MPDServer
) -> None:
    """When MPD can not answer right after a reconnect, the watch tries again."""
    command = provider._connection.command
    failed: list[str] = []

    async def command_failing_once(name: str, *args: str) -> object:
        if name == "stats" and not failed:
            failed.append(name)
            raise ProviderUnavailableError("MPD is still starting")
        return await command(name, *args)

    with (
        patch("music_assistant.providers.mpd_library.connection.RECONNECT_DELAY", 0.1),
        patch.object(provider._connection, "command", command_failing_once),
        patch.object(provider, "_schedule_sync") as schedule_sync,
    ):
        await mpd_server.stop()
        await asyncio.sleep(0.3)
        await mpd_server.start()
        for _ in range(100):
            if schedule_sync.called:
                break
            await asyncio.sleep(0.05)

    assert failed
    assert schedule_sync.called
    assert provider._watch_task is not None
    assert not provider._watch_task.done()


async def test_unloading_stops_watching(
    e2e_mass: MusicAssistant, provider: MPDLibraryProvider
) -> None:
    """Removing the provider stops its watch on MPD."""
    watch_task = provider._watch_task
    assert watch_task is not None

    await e2e_mass.config.remove_provider_config(provider.instance_id)
    await asyncio.sleep(0)

    assert watch_task.done()
