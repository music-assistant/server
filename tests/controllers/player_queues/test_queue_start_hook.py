"""Tests that plugins hear about newly enqueued media right before it starts playing."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import QueueOption

from .test_atomic_replace import _controller, _load_playing_queue, _playlist


def _with_plugins(ctrl: Any, plugins: dict[str, Exception | None]) -> list[tuple[Any, ...]]:
    """Give the controller plugins, by name and the error their hook raises, and record calls."""
    calls: list[tuple[Any, ...]] = []

    def _plugin(name: str, error: Exception | None) -> Mock:
        async def _on_queue_start(queue_id: str, start_index: int) -> None:
            if error is not None:
                raise error
            calls.append((name, queue_id, start_index))

        plugin = Mock(on_queue_start=_on_queue_start)
        plugin.name = name
        return plugin

    ctrl.mass.get_providers = Mock(
        return_value=[_plugin(name, error) for name, error in plugins.items()]
    )
    ctrl.play_index = AsyncMock(side_effect=lambda *args, **_kw: calls.append(("play", *args)))
    return calls


@pytest.mark.parametrize(
    ("option", "dynamic", "start_index"),
    [
        (QueueOption.REPLACE, False, 0),
        (QueueOption.PLAY, False, 1),
        (QueueOption.REPLACE, True, 0),
    ],
    ids=["replace", "play", "dynamic-replace"],
)
async def test_plugins_hear_about_new_media_before_it_plays(
    option: QueueOption, dynamic: bool, start_index: int
) -> None:
    """Every plugin's hook is awaited with the start index before playback starts there."""
    ctrl = _controller(is_dynamic=dynamic, shuffle_enabled=dynamic)
    _load_playing_queue(ctrl)
    calls = _with_plugins(ctrl, {"first": None, "second": None})

    await ctrl.play_media("q1", _playlist("pl1", dynamic=dynamic), option)

    assert calls == [
        ("first", "q1", start_index),
        ("second", "q1", start_index),
        ("play", "q1", start_index),
    ]


async def test_a_failing_plugin_does_not_stop_playback(caplog: pytest.LogCaptureFixture) -> None:
    """A plugin whose hook raises is logged, and the next plugin and the play start still run."""
    ctrl = _controller()
    _load_playing_queue(ctrl)
    ctrl.logger = logging.getLogger("test_queue_start_hook")
    calls = _with_plugins(ctrl, {"broken": RuntimeError("boom"), "working": None})

    with caplog.at_level(logging.ERROR):
        await ctrl.play_media("q1", _playlist(), QueueOption.REPLACE)

    assert calls == [("working", "q1", 0), ("play", "q1", 0)]
    record = next(record for record in caplog.records if "broken" in record.getMessage())
    assert "q1" in record.getMessage()
    assert record.exc_info is not None
