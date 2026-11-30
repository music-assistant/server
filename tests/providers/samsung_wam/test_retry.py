"""Tests for which Samsung WAM player commands are retried."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.errors import PlayerCommandFailed
from pywam.lib.exceptions import PywamError

from music_assistant.providers.samsung_wam.features.base import WamCommandRefusedError
from music_assistant.providers.samsung_wam.features.playback.handler import PlaybackHandler


async def test_unknown_source_is_refused_without_retrying() -> None:
    """A source the speaker does not have is refused at once, with the reason."""
    player = MagicMock()
    player.state_sync.ensure_speaker_connected = AsyncMock()
    player.speaker.select_source = AsyncMock()
    playback = PlaybackHandler(player)

    with (
        patch(
            "music_assistant.providers.samsung_wam.features.base.asyncio.sleep", new=AsyncMock()
        ) as sleep,
        pytest.raises(WamCommandRefusedError, match="'HDMI' is not a valid source"),
    ):
        await playback.select_source("HDMI")

    sleep.assert_not_awaited()
    player.speaker.select_source.assert_not_awaited()
    player.logger.warning.assert_not_called()


async def test_failed_source_change_is_retried() -> None:
    """A speaker that fails to change source is asked twice more, waiting longer each time."""
    player = MagicMock()
    player.state_sync.ensure_speaker_connected = AsyncMock()
    player.speaker.select_source = AsyncMock(side_effect=PywamError("busy"))
    playback = PlaybackHandler(player)

    with (
        patch(
            "music_assistant.providers.samsung_wam.features.base.asyncio.sleep", new=AsyncMock()
        ) as sleep,
        pytest.raises(PlayerCommandFailed, match="failed after 3 attempts"),
    ):
        await playback.select_source("Bluetooth")

    assert player.speaker.select_source.await_count == 3
    assert [c.args[0] for c in sleep.await_args_list] == [1.0, 2.0]
