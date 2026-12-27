"""Setup flow for the ListenBrainz metadata provider."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.setup_flow import SetupFlowError
from music_assistant.providers.listenbrainz.provider import CONF_USER_TOKEN

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession

_TOKEN_ENTRY = ConfigEntry(key=CONF_USER_TOKEN, type=ConfigEntryType.SECURE_STRING, required=True)


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: collect the user token and create the provider."""
    errors: dict[str, str | SetupFlowError] | None = None
    setup_data = dict(session.context.setup_data)
    while True:
        entry = replace(_TOKEN_ENTRY, value=setup_data.get(CONF_USER_TOKEN))
        setup_data.update(
            await session.form([entry], step_id="user", errors=errors, last_step=True)
        )
        try:
            await session.finish(setup_data)
            return
        except SetupFlowError as err:
            errors = {"base": err}
