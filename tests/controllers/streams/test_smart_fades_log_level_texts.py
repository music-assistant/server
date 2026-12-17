"""Tests for the texts of the Smart Fades log level setting."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from music_assistant_models.translations import TRANSLATION_RESOLVER

from music_assistant.constants import CONF_LOG_LEVEL
from music_assistant.controllers.streams.constants import CONF_SMART_FADES_LOG_LEVEL

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry

    from music_assistant.controllers.streams.controller import StreamsController


async def test_options_show_the_texts_of_the_log_level_setting(
    streams_controller: StreamsController,
) -> None:
    """The options show the texts of the shared log level setting, in English and translated."""
    translations = streams_controller.mass.translations
    await translations.setup(None)  # type: ignore[arg-type]
    await translations.ensure_locale_loaded("nl")
    entries = {
        entry.key: entry
        for entry in await streams_controller.mass.config.get_core_config_entries(
            streams_controller.domain
        )
    }

    def option_titles(entry: ConfigEntry, locale: str) -> list[str]:
        token = TRANSLATION_RESOLVER.set(partial(translations.get_translation, locale=locale))
        try:
            return [option["title"] for option in entry.to_dict()["options"]]
        finally:
            TRANSLATION_RESOLVER.reset(token)

    smart_fades_entry = entries[CONF_SMART_FADES_LOG_LEVEL]
    assert option_titles(smart_fades_entry, "en") == [
        "Global",
        "Info",
        "Warning",
        "Error",
        "Debug",
        "Verbose",
    ]
    assert option_titles(smart_fades_entry, "nl") == option_titles(entries[CONF_LOG_LEVEL], "nl")
