"""Setup flow for the Open Subsonic provider."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import CONF_PASSWORD, CONF_PATH, CONF_PORT, CONF_USERNAME
from music_assistant.models.setup_flow import SetupFlowError
from music_assistant.providers.opensubsonic.sonic_provider import (
    CONF_API_KEY,
    CONF_BASE_URL,
    CONF_ENABLE_LEGACY_AUTH,
    CONF_MUSIC_FOLDER_ID,
)

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession

_ENTRIES = (
    ConfigEntry(key=CONF_BASE_URL, type=ConfigEntryType.STRING, required=True),
    ConfigEntry(key=CONF_API_KEY, type=ConfigEntryType.SECURE_STRING, required=False),
    ConfigEntry(key=CONF_USERNAME, type=ConfigEntryType.STRING, required=False),
    ConfigEntry(key=CONF_PASSWORD, type=ConfigEntryType.SECURE_STRING, required=False),
    ConfigEntry(
        key=CONF_ENABLE_LEGACY_AUTH,
        type=ConfigEntryType.BOOLEAN,
        required=True,
        default_value=False,
    ),
    ConfigEntry(key=CONF_PORT, type=ConfigEntryType.INTEGER, required=False),
    ConfigEntry(key=CONF_PATH, type=ConfigEntryType.STRING, required=False),
    ConfigEntry(key=CONF_MUSIC_FOLDER_ID, type=ConfigEntryType.INTEGER, required=False),
)


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: collect the connection details and create the provider."""
    errors: dict[str, str | SetupFlowError] | None = None
    setup_data = dict(session.context.setup_data)
    while True:
        entries = [
            replace(entry, value=setup_data.get(entry.key, entry.value)) for entry in _ENTRIES
        ]
        submitted = await session.form(entries, step_id="user", errors=errors, last_step=True)
        # Secret fields are never prefilled in the form. A blank submission must
        # retain the saved credential rather than erase it during reconfiguration.
        setup_data.update(
            (key, value)
            for key, value in submitted.items()
            if key not in (CONF_API_KEY, CONF_PASSWORD) or value not in (None, "")
        )
        if submitted.get(CONF_API_KEY):
            setup_data[CONF_PASSWORD] = None
        elif submitted.get(CONF_PASSWORD):
            setup_data[CONF_API_KEY] = None
        try:
            await session.finish(setup_data)
            return
        except SetupFlowError as err:
            errors = {"base": err}
