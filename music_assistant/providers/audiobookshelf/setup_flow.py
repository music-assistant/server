"""Setup flow for the Audiobookshelf provider."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME, CONF_VERIFY_SSL
from music_assistant.models.setup_flow import SetupFlowError
from music_assistant.providers.audiobookshelf.constants import (
    CONF_API_TOKEN,
    CONF_OLD_TOKEN,
    CONF_URL,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant.models.setup_flow import SetupSession

CONF_AUTH_METHOD = "auth_method"
AUTH_METHOD_PASSWORD = "password"  # noqa: S105 - option value
AUTH_METHOD_API_KEY = "api_key"

_URL_ENTRY = ConfigEntry(key=CONF_URL, type=ConfigEntryType.STRING)
_VERIFY_SSL_ENTRY = ConfigEntry(
    key=CONF_VERIFY_SSL,
    type=ConfigEntryType.BOOLEAN,
    required=False,
    advanced=True,
    default_value=True,
)
_PASSWORD_ENTRIES = (
    _URL_ENTRY,
    ConfigEntry(key=CONF_USERNAME, type=ConfigEntryType.STRING),
    ConfigEntry(key=CONF_PASSWORD, type=ConfigEntryType.SECURE_STRING),
    _VERIFY_SSL_ENTRY,
)
_API_KEY_ENTRIES = (
    _URL_ENTRY,
    ConfigEntry(key=CONF_API_TOKEN, type=ConfigEntryType.SECURE_STRING),
    _VERIFY_SSL_ENTRY,
)


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: choose how to sign in, then connect to the server that way."""
    saved = session.context.setup_data
    uses_token = saved.get(CONF_API_TOKEN) or saved.get(CONF_OLD_TOKEN)
    submitted = await session.form(
        [
            ConfigEntry(
                key=CONF_AUTH_METHOD,
                type=ConfigEntryType.STRING,
                required=True,
                default_value=AUTH_METHOD_API_KEY if uses_token else AUTH_METHOD_PASSWORD,
                options=[
                    ConfigValueOption(AUTH_METHOD_PASSWORD),
                    ConfigValueOption(AUTH_METHOD_API_KEY),
                ],
                expanded_options=True,
            )
        ],
        step_id="auth_method",
    )
    # the provider signs in with a token whenever there is one, so the credentials
    # of the other way to sign in are dropped
    if submitted[CONF_AUTH_METHOD] == AUTH_METHOD_API_KEY:
        unused = {CONF_USERNAME: None, CONF_PASSWORD: None, CONF_OLD_TOKEN: None}
        await _connect(session, "api_key", _API_KEY_ENTRIES, unused)
    else:
        unused = {CONF_API_TOKEN: None, CONF_OLD_TOKEN: None}
        await _connect(session, "user", _PASSWORD_ENTRIES, unused)


async def _connect(
    session: SetupSession,
    step_id: str,
    form_entries: tuple[ConfigEntry, ...],
    unused: dict[str, None],
) -> None:
    """
    Collect the connection details for one way to sign in and create the provider.

    :param session: The setup session driving the flow.
    :param step_id: The form step that asks for the details.
    :param form_entries: The fields of the form.
    :param unused: The credentials of the other way to sign in, without a value.
    """
    errors: dict[str, str | SetupFlowError] | None = None
    setup_data: dict[str, ConfigValueType] = dict(session.context.setup_data)
    while True:
        entries = [replace(entry, value=setup_data.get(entry.key)) for entry in form_entries]
        for entry in entries:
            if entry.type == ConfigEntryType.SECURE_STRING and entry.value:
                entry.required = False
                entry.translation_key = f"{entry.key}_saved"
        submitted = await session.form(entries, step_id=step_id, errors=errors, last_step=True)
        # secrets are never sent to the client, so an empty field means "keep the saved one"
        setup_data.update(
            (key, value)
            for key, value in submitted.items()
            if value or key not in (CONF_PASSWORD, CONF_API_TOKEN)
        )
        try:
            await session.finish({**setup_data, **unused})
            return
        except SetupFlowError as err:
            errors = {"base": err}
