"""Core controller holding the default AI engines the features of Music Assistant use."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import TYPE_CHECKING, Final

from music_assistant_models.auth import Scope
from music_assistant_models.errors import InvalidDataError, ResourceTemporarilyUnavailable

from music_assistant.constants import CONF_AI
from music_assistant.helpers.api import api_command
from music_assistant.helpers.plugin_engines import (
    EngineInfo,
    EngineKind,
    EngineUsage,
    create_default_engine_config_entries,
    list_engine_usage,
    list_engines,
    resolve_ai_engine,
    resolve_ai_engine_setting,
)
from music_assistant.models.core_controller import CoreController

from .helpers import (
    TextEngineGate,
    no_text_engine_error,
    text_engine_failed_error,
)
from .search import AISearch, AISearchInfo, AISearchSuggestion

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, CoreConfig
    from music_assistant_models.enums import MediaType

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.plugin import AIEngine, WebSearchMode

# per engine
MAX_TEXT_ENGINE_CALLS_PER_MINUTE: Final[int] = 10
# the part of those that calls no person waits for can use, so they leave room for the others
MAX_BACKGROUND_TEXT_ENGINE_CALLS_PER_MINUTE: Final[int] = 5


class AIController(CoreController):
    """Holds the default text, speech and image engine the features use."""

    domain: str = CONF_AI

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize the AI controller."""
        super().__init__(mass)
        self.manifest.name = "AI"
        self.manifest.description = "The default AI engines the features of Music Assistant use."
        self.manifest.icon = "creation"
        # by engine uid
        self._text_engine_gates: defaultdict[str, TextEngineGate] = defaultdict(
            lambda: TextEngineGate(
                MAX_TEXT_ENGINE_CALLS_PER_MINUTE, MAX_BACKGROUND_TEXT_ENGINE_CALLS_PER_MINUTE
            )
        )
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

    async def query_text_engine(
        self,
        prompt: str,
        *,
        timeout: float,
        engine: AIEngine | None = None,
        background: bool = False,
        web_search: WebSearchMode = "disabled",
    ) -> str:
        """
        Return the reply of a text engine to a prompt.

        :param prompt: The prompt.
        :param timeout: How many seconds the engine gets to reply.
        :param engine: The engine to ask, None for the default text engine.
        :param background: Whether no person waits for the reply. Such a call waits for its turn
            when the engine was called too often in the last minute, on top of the timeout.
        :param web_search: Whether the engine may ("allow") or must ("force") search the web for
            the reply. An engine that can not search the web replies without a search.
        :raises ActionUnavailable: When no engine is given and there is no default text engine,
            or when the engine is gone by the time a background call gets its turn.
        :raises ResourceBusyError: When the engine is not called, because it keeps failing
            or asked for a wait. Also when it was called too often in the last minute, unless
            this is a background call.
        :raises ResourceTemporarilyUnavailable: When the engine failed or did not reply in time.
            For an engine that failed, its backoff_time tells how many seconds it is not called,
            0 when it can be called again right away.
        """
        if engine is None:
            # no selection follows the default
            engine = await resolve_ai_engine_setting(self.mass, None)
        if engine is None:
            raise no_text_engine_error()
        gate = self._text_engine_gates[engine.uid]
        if background:
            await gate.enter_background()
            # the plugin of the engine can be unloaded during the wait
            engine = await resolve_ai_engine(self.mass, engine.uid)
            if engine is None:
                raise no_text_engine_error()
        else:
            gate.enter()
        deadline = asyncio.timeout(timeout)
        try:
            async with deadline:
                if web_search == "disabled":
                    reply = await engine.provider.ai_query(prompt, engine_id=engine.id)
                else:
                    reply = await engine.provider.ai_query_with_web_search(
                        prompt, engine_id=engine.id, web_search=web_search
                    )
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
            # an engine that refuses the request itself works, so that is not held against it
            if not isinstance(err, InvalidDataError):
                gate.report_error(
                    err.backoff_time if isinstance(err, ResourceTemporarilyUnavailable) else None
                )
            self.logger.warning("The AI engine %s failed: %s", engine.uid, type(err).__name__)
            raise text_engine_failed_error(gate.get_back_off()) from None
        gate.report_reply()
        return reply
