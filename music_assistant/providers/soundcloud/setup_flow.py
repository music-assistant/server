"""Setup flow for the SoundCloud provider."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.setup_flow import SetupFlowError
from music_assistant.providers.soundcloud import (
    CONF_AUTHORIZATION,
    CONF_CLIENT_ID,
    CONF_REFRESH_TOKEN,
)

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession

_ENTRIES = (
    ConfigEntry(key=CONF_CLIENT_ID, type=ConfigEntryType.SECURE_STRING, required=True),
    ConfigEntry(key=CONF_AUTHORIZATION, type=ConfigEntryType.SECURE_STRING, required=True),
    ConfigEntry(key=CONF_REFRESH_TOKEN, type=ConfigEntryType.SECURE_STRING, required=False),
)


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: collect the credentials and create the provider."""
    errors: dict[str, str] | None = None
    setup_data = dict(session.context.setup_data)
    while True:
        submitted = await session.form(
            list(_ENTRIES), step_id="user", errors=errors, last_step=True
        )
        setup_data.update(submitted)
        try:
            await session.finish(setup_data)
            return
        except SetupFlowError as err:
            errors = {"base": err.translation_key or str(err)}
