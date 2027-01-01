"""Tests for the per-queue config layer (migration + parsing)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest
from music_assistant_models.config_entries import ConfigEntry, PlayerQueueConfig
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import (
    CONF_CROSSFADE_MODE,
    CONF_ENTRY_CROSSFADE_DURATION,
    CONF_PLAYER_QUEUES,
    CONF_SMART_CROSSFADE_STYLE,
)
from music_assistant.controllers.config import ConfigController
from music_assistant.controllers.config.migrations import _migrate_player_queue_settings
from music_assistant.controllers.player_queues.constants import (
    CONF_AUTOPLAY_PLAYLIST,
)
from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


def _migrate(data: dict[str, Any]) -> bool:
    """Run the (settings.json) queue-settings migration against a raw data dict."""
    return _migrate_player_queue_settings(data)


def test_migrate_player_queue_settings_moves_only_queue_keys() -> None:
    """Queue-scoped values move to the per-queue config, player-scoped ones stay put."""
    data: dict[str, Any] = {
        "players": {
            "p1": {
                "player_id": "p1",
                "values": {
                    "crossfade_duration": 12,
                    "volume_normalization": False,
                    "tts_pre_announce": False,  # player-scoped -> stays on the player
                    "smart_fades_mode": "disabled",  # legacy off -> consumed, nothing carried over
                },
            },
            "p2": {"player_id": "p2", "values": {}},  # nothing to move
        }
    }
    assert _migrate(data) is True
    # moved keys (and the consumed legacy smart_fades_mode) are gone from the player config
    assert data["players"]["p1"]["values"] == {"tts_pre_announce": False}
    # ...and now live under the per-queue config, under the player id
    assert data["player_queues"]["p1"]["values"] == {
        "crossfade_duration": 12,
        "volume_normalization": False,
    }
    # players without queue-scoped values don't get a queue config entry
    assert "p2" not in data.get("player_queues", {})


def test_migrate_player_queue_settings_noop_when_nothing_to_move() -> None:
    """Migration reports no change when there are no queue-scoped values to move."""
    data: dict[str, Any] = {
        "players": {"p1": {"player_id": "p1", "values": {"tts_pre_announce": False}}}
    }
    assert _migrate(data) is False
    assert "player_queues" not in data


def test_migrate_player_queue_settings_maps_legacy_smart_fades_mode() -> None:
    """smart_fades_mode is consumed and standard/smart carry over to crossfade_mode."""
    data: dict[str, Any] = {
        "players": {
            "p1": {"player_id": "p1", "values": {"smart_fades_mode": "standard_crossfade"}},
            "p2": {"player_id": "p2", "values": {"smart_fades_mode": "smart_crossfade"}},
            "p3": {"player_id": "p3", "values": {"smart_fades_mode": "disabled"}},
        }
    }
    assert _migrate(data) is True
    # the legacy key is removed from every player
    assert all(cfg["values"] == {} for cfg in data["players"].values())
    # standard/smart carry over to the new crossfade_mode select
    assert data["player_queues"]["p1"]["values"] == {"crossfade_mode": "standard_crossfade"}
    assert data["player_queues"]["p2"]["values"] == {"crossfade_mode": "smart_crossfade"}
    # disabled just means crossfade is off -> nothing written
    assert "p3" not in data.get("player_queues", {})


def test_migrate_player_queue_settings_keeps_existing_queue_value() -> None:
    """An already-stored queue value is not clobbered by the migration."""
    data: dict[str, Any] = {
        "players": {"p1": {"player_id": "p1", "values": {"crossfade_duration": 12}}},
        "player_queues": {"p1": {"queue_id": "p1", "values": {"crossfade_duration": 5}}},
    }
    assert _migrate(data) is True
    assert data["player_queues"]["p1"]["values"]["crossfade_duration"] == 5
    assert "crossfade_duration" not in data["players"]["p1"]["values"]


def test_player_queue_config_parse_roundtrip() -> None:
    """A stored queue config parses its values back via the current entries."""
    config = cast(
        "PlayerQueueConfig",
        PlayerQueueConfig.parse(
            [CONF_ENTRY_CROSSFADE_DURATION],
            {"queue_id": "q1", "values": {"crossfade_duration": 9}},
        ),
    )
    assert config.queue_id == "q1"
    assert config.get_value("crossfade_duration") == 9


async def test_get_player_queue_config_for_api_populates_playlist_options() -> None:
    """The 'get' command resolves the autoplay playlist dropdown from the library playlists."""
    entry = ConfigEntry(
        key=CONF_AUTOPLAY_PLAYLIST, type=ConfigEntryType.STRING, options=[], required=False
    )
    config = cast(
        "PlayerQueueConfig",
        PlayerQueueConfig.parse([entry], {"queue_id": "q1", "values": {}}),
    )

    async def _playlists() -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(uri="library://playlist/1", name="Chill")
        yield SimpleNamespace(uri="library://playlist/2", name="Party")

    fake = MagicMock()
    fake.get_player_queue_config = MagicMock(return_value=config)
    fake.mass.music.playlists.iter_library_items = lambda: _playlists()
    # bind the real helper so the command exercises the actual option-building logic
    fake._library_playlist_options = lambda: ConfigController._library_playlist_options(fake)

    result = await ConfigController.get_player_queue_config_for_api(fake, "q1")

    options = result.values[CONF_AUTOPLAY_PLAYLIST].options
    assert [(opt.title, opt.value) for opt in options] == [
        ("Chill", "library://playlist/1"),
        ("Party", "library://playlist/2"),
    ]


async def test_core_config_get_populates_playlist_options(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The core 'get' command offers the library playlists for the global autoplay playlist."""

    async def _playlists() -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(uri="library://playlist/1", name="Chill")
        yield SimpleNamespace(uri="library://playlist/2", name="Party")

    monkeypatch.setattr(mass.music.playlists, "iter_library_items", _playlists)

    assert mass.command_handlers["config/core/get"].target == mass.config.get_core_config_for_api
    config = await mass.config.get_core_config_for_api(CONF_PLAYER_QUEUES)

    options = config.values[CONF_AUTOPLAY_PLAYLIST].options
    assert [(opt.title, opt.value) for opt in options] == [
        ("Chill", "library://playlist/1"),
        ("Party", "library://playlist/2"),
    ]
    # the config the server reads itself does no library lookup
    internal = await mass.config.get_core_config(CONF_PLAYER_QUEUES)
    assert internal.values[CONF_AUTOPLAY_PLAYLIST].options == []


@pytest.mark.parametrize("per_queue", [False, True], ids=["global", "queue"])
async def test_smart_crossfade_style_is_kept_while_it_is_not_offered(
    mass: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    per_queue: bool,
) -> None:
    """A chosen style outlives a save of another setting while the analysis is not used."""

    async def _save(values: dict[str, Any]) -> None:
        if per_queue:
            await mass.config.save_player_queue_config("q1", values)
        else:
            await mass.config.save_core_config(CONF_PLAYER_QUEUES, values)

    async def _style() -> Any:
        if per_queue:
            return mass.config.get_player_queue_config("q1").get_value(CONF_SMART_CROSSFADE_STYLE)
        config = await mass.config.get_core_config(CONF_PLAYER_QUEUES)
        return config.get_value(CONF_SMART_CROSSFADE_STYLE)

    monkeypatch.setattr(AudioAnalysisController, "smart_fades_provider_available", True)
    await _save({CONF_SMART_CROSSFADE_STYLE: "radio"})
    assert await _style() == "radio"

    monkeypatch.setattr(AudioAnalysisController, "smart_fades_provider_available", False)
    caplog.clear()
    await _save({CONF_CROSSFADE_MODE: "smart_crossfade"})
    assert await _style() is None
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []

    monkeypatch.setattr(AudioAnalysisController, "smart_fades_provider_available", True)
    assert await _style() == "radio"
