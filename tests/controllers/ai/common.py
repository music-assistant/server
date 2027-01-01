"""Shared helpers of the AI controller tests: a server with fake text engines and a clock."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from music_assistant.constants import CONF_AI
from music_assistant.controllers.ai import AIController
from music_assistant.models.plugin import AIEngine, PluginProvider

if TYPE_CHECKING:
    import pytest

    from music_assistant.mass import MusicAssistant


class Clock:
    """A clock for the limits and the cache of the AI controller, moved by the test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Replace the clock of the AI controller, not the one of the event loop."""
        self.now = 1000.0
        # the waits asked for, a wait ends once the test moves the clock past it
        self.waits: list[float] = []
        monkeypatch.setattr(
            "music_assistant.controllers.ai.helpers.asyncio",
            SimpleNamespace(Lock=asyncio.Lock, sleep=self._sleep),
        )
        for module in ("helpers", "search"):
            monkeypatch.setattr(
                f"music_assistant.controllers.ai.{module}.time",
                SimpleNamespace(monotonic=lambda: self.now),
            )

    async def _sleep(self, delay: float) -> None:
        """Wait until the test moved the clock by a number of seconds."""
        self.waits.append(delay)
        wake_at = self.now + delay
        while self.now < wake_at:
            await asyncio.sleep(0)


def create_text_plugin(*engine_ids: str) -> MagicMock:
    """Create a mock plugin with the given text engines, the first being the default."""
    plugin = MagicMock(spec=PluginProvider)
    plugin.instance_id = "plugin_a"
    plugin.name = "Plugin A"
    plugin.get_ai_engines = AsyncMock(
        return_value=[
            AIEngine(id=engine_id, name=engine_id.title(), provider=plugin)
            for engine_id in engine_ids
        ]
    )
    plugin.ai_query = AsyncMock(return_value='{"candidates": []}')
    return plugin


async def set_up_controller(mass: MusicAssistant, *plugins: MagicMock) -> AIController:
    """Set up the AI controller on a minimal server serving the given plugins."""
    mass.get_providers_supporting_feature = MagicMock(  # type: ignore[method-assign]
        return_value=list(plugins)
    )
    mass.ai = AIController(mass)
    await mass.ai.setup(await mass.config.get_core_config(CONF_AI))
    return mass.ai
