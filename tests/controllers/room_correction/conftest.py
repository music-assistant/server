"""Fixtures of the room correction session tests."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import PlaybackState, PlayerType

from tests.controllers.room_correction.common import ORIGINAL_VOLUME, PLAYER_ID, PlayerDouble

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
        attached_protocols={},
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
async def controller(
    mass: MusicAssistant, player: PlayerDouble, monkeypatch: pytest.MonkeyPatch
) -> RoomCorrectionController:
    """Return the room correction controller with a capped player double and no waiting."""
    real_get_player = mass.players.get_player
    monkeypatch.setattr(
        mass.players,
        "get_player",
        lambda player_id, *args, **kwargs: (
            player if player_id == PLAYER_ID else real_get_player(player_id, *args, **kwargs)
        ),
    )
    return mass.room_correction
