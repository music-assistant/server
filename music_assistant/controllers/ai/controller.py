"""Core controller holding the default AI engines the features of Music Assistant use."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Final

from music_assistant_models.auth import Scope
from music_assistant_models.errors import ResourceTemporarilyUnavailable

from music_assistant.constants import CONF_AI
from music_assistant.helpers.api import api_command
from music_assistant.helpers.plugin_engines import (
    EngineInfo,
    EngineKind,
    EngineUsage,
    create_default_engine_config_entries,
    get_default_engine,
    list_engine_usage,
    list_engines,
)
from music_assistant.helpers.throttle_retry import MAX_RETRY_AFTER
from music_assistant.models.core_controller import CoreController

from .helpers import (
    CallLimit,
    no_text_engine_error,
    text_engine_busy_error,
    text_engine_failed_error,
)
from .search import AISearch, AISearchInfo, AISearchSuggestion

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, CoreConfig
    from music_assistant_models.enums import MediaType

    from music_assistant.mass import MusicAssistant

MAX_TEXT_ENGINE_CALLS_PER_MINUTE: Final[int] = 10
# seconds without calls to an engine that failed, unless it asked for a longer wait
TEXT_ENGINE_BACKOFF: Final[int] = 60


class AIController(CoreController):
    """Holds the default text, speech and image engine the features use."""

    domain: str = CONF_AI

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize the AI controller."""
        super().__init__(mass)
        self.manifest.name = "AI"
        self.manifest.description = "The default AI engines the features of Music Assistant use."
        self.manifest.icon = "creation"
        self._text_engine_limit = CallLimit(MAX_TEXT_ENGINE_CALLS_PER_MINUTE)
        # until when (monotonic) an engine that failed is not called, by engine uid
        self._text_engine_backoff: dict[str, float] = {}
        self._search = AISearch(self)

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the pickers of the default engine of each kind."""
        return (
            *await create_default_engine_config_entries(self.mass, EngineKind.TEXT),
            *await create_default_engine_config_entries(self.mass, EngineKind.SPEECH),
            *await create_default_engine_config_entries(self.mass, EngineKind.IMAGE),
        )

    @api_command("ai/engines", required_scope=Scope.CONFIG_CORE_READ)
    async def get_engines(self, kind: EngineKind | None = None) -> list[EngineInfo]:
        """
        Return the available engines, of one kind or of all kinds.

        :param kind: The kind of engine to return, or None for all kinds.
        """
        return await list_engines(self.mass, kind)

    @api_command("ai/usage", required_scope=Scope.CONFIG_CORE_READ)
    async def get_usage(self) -> list[EngineUsage]:
        """Return each engine setting of the core modules and providers, with its engine."""
        return await list_engine_usage(self.mass)

    async def setup(self, config: CoreConfig) -> None:
        """Async initialize of the AI controller."""
        # the config read takes the stored block before it builds the entries, so a default
        # adopted while building them only shows when that block already exists
        self.mass.config.ensure_core_config_base(self.domain)

    @api_command("ai/search/info", required_scope=Scope.LIBRARY_READ)
    async def get_search_info(self) -> AISearchInfo | None:
        """Return what AI search works with, None when the calling user can not use it."""
        return await self._search.get_info()

    @api_command("ai/search/suggestions", required_scope=Scope.LIBRARY_READ)
    async def get_search_suggestions(
        self, search_query: str, media_types: list[MediaType] | None = None
    ) -> list[AISearchSuggestion]:
        """
        Return up to three searches for what a text most likely means, the most likely first.

        Sends the text to the default text engine, so only call this when the user asks for it.

        :param search_query: The text as the user typed it.
        :param media_types: The media types to suggest: any of track, album, artist, radio,
            podcast and audiobook. None for all of them.
        """
        return await self._search.get_suggestions(search_query, media_types)

    async def query_text_engine(self, prompt: str, *, timeout: float) -> str:
        """
        Return the reply of the default text engine to a prompt.

        :param prompt: The prompt.
        :param timeout: How many seconds the engine gets to reply.
        :raises ActionUnavailable: When no default text engine is available.
        :raises ResourceBusyError: When the engine is not called, because it was called too often
            in the last minute or failed a moment ago.
        :raises ResourceTemporarilyUnavailable: When the engine failed or did not reply in time.
        """
        engine = await get_default_engine(self.mass, EngineKind.TEXT)
        if engine is None:
            raise no_text_engine_error()
        backs_off = time.monotonic() < self._text_engine_backoff.get(engine.uid, 0)
        if backs_off or not self._text_engine_limit.take():
            raise text_engine_busy_error()
        deadline = asyncio.timeout(timeout)
        try:
            async with deadline:
                return await engine.provider.ai_query(prompt, engine_id=engine.id)
        # the engine is a plugin, it can fail in any way
        except (Exception, asyncio.CancelledError) as err:
            # an engine that loses its connection can cancel the reply it waits for, which is no
            # cancellation of the caller
            task = asyncio.current_task()
            if isinstance(err, asyncio.CancelledError) and (task is None or task.cancelling()):
                raise
            # the error of an engine can hold the prompt or the reply, so neither its text nor
            # the error itself (as the cause) may leave this method
            if deadline.expired():
                raise ResourceTemporarilyUnavailable(
                    "The AI engine did not reply in time",
                    translation_key="text_engine_timeout",
                    translation_owner=self.translation_owner,
                ) from None
            backoff = TEXT_ENGINE_BACKOFF
            if isinstance(err, ResourceTemporarilyUnavailable):
                backoff = max(backoff, min(err.backoff_time, MAX_RETRY_AFTER))
            self._text_engine_backoff[engine.uid] = time.monotonic() + backoff
            self.logger.warning("The AI engine %s failed: %s", engine.uid, type(err).__name__)
            raise text_engine_failed_error() from None
