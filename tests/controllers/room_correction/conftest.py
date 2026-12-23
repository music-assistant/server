"""Fixtures of the room correction session tests."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.constants import PLAYER_CONTROL_NATIVE
from music_assistant_models.enums import PlaybackState, PlayerType

from tests.controllers.room_correction.common import (
    ORIGINAL_VOLUME,
    PLAYER_ID,
    FakeEngine,
    PlayerDouble,
    patch_session,
)

if TYPE_CHECKING:
    from music_assistant.controllers.room_correction.controller import RoomCorrectionController
    from music_assistant.mass import MusicAssistant


@pytest.fixture
def player() -> PlayerDouble:
    """Return a player double."""
    return PlayerDouble(
        player_id=PLAYER_ID,
        name="Living room",
        display_name="Living room",
        type=PlayerType.PLAYER,
        resolve_output_protocol=lambda: None,
        fresh_start_protocol=None,
        attached_protocols={},
        offline_by_power_control=False,
        power_control=PLAYER_CONTROL_NATIVE,
        state=SimpleNamespace(
            available=True,
            volume_level=ORIGINAL_VOLUME,
            volume_control="native",
            synced_to=None,
            active_group=None,
            group_members=[],
            active_source=None,
            playback_state=PlaybackState.IDLE,
            supported_features=set(),
            type=PlayerType.PLAYER,
            powered=None,
            current_media=None,
            channel_layout=None,
            volume_muted=False,
        ),
    )


@pytest.fixture
def overrides(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Record what the session streams in place of the stored DSP: a bypass (bool)."""
    calls: list[Any] = []
    audio = mass.streams.audio
    for name in ("set_dsp_bypass",):
        original = getattr(audio, name)

        def record_spot(dsp_config_id: str, value: Any, original: Any = original) -> None:
            calls.append(value)
            original(dsp_config_id, value)

        monkeypatch.setattr(audio, name, record_spot)
    return calls


@pytest.fixture
async def controller(
    mass: MusicAssistant, player: PlayerDouble, monkeypatch: pytest.MonkeyPatch
) -> RoomCorrectionController:
    """Return the room correction controller with a capped player double and no waiting."""

    async def _set_volume(_player_id: str, volume_level: int) -> None:
        player.state.volume_level = volume_level

    real_get_player = mass.players.get_player
    monkeypatch.setattr(
        mass.players,
        "get_player",
        lambda player_id, *args, **kwargs: (
            player if player_id == PLAYER_ID else real_get_player(player_id, *args, **kwargs)
        ),
    )
    # the player is idle, so only this lookup knows the output it will play through
    monkeypatch.setattr(
        mass.players, "get_fresh_start_protocol", lambda player: player.fresh_start_protocol
    )
    monkeypatch.setattr(mass.players, "cmd_volume_set", AsyncMock(side_effect=_set_volume))
    monkeypatch.setattr(mass.players, "cmd_stop", AsyncMock())
    monkeypatch.setattr(mass.players, "play_media", AsyncMock())
    monkeypatch.setattr(mass.players, "cmd_resume", AsyncMock())
    monkeypatch.setattr(mass.players, "get_active_queue", lambda _player: None)
    monkeypatch.setattr(mass.player_queues, "get_active_queue", lambda _player_id: None)
    monkeypatch.setattr(mass.player_queues, "play_index", AsyncMock())
    for name in (
        "SIGNAL_LEAD_IN_SECONDS",
        "SIGNAL_TAIL_SECONDS",
        "SIGNAL_FETCH_WAIT_SECONDS",
        "SIGNAL_HEAD_MARGIN_SECONDS",
        "LIVE_LEVEL_LEAD_IN_SECONDS",
        "QUIET_CHECK_SECONDS",
        "RESUMED_CHECK_SECONDS",
        "LIVE_LEVEL_FLOOR_SECONDS",
        "LIVE_LEVEL_WINDOW_SECONDS",
    ):
        patch_session(monkeypatch, name, 0.0)
    mass.room_correction.engine = FakeEngine()
    return mass.room_correction
