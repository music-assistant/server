"""Setup flow for the BookOrbit provider."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME, CONF_VERIFY_SSL
from music_assistant.models.setup_flow import SetupFlowError
from music_assistant.providers.bookorbit.constants import (
    AUTH_METHOD_API_KEY,
    AUTH_METHOD_PASSWORD,
    CONF_API_KEY,
    CONF_AUTH_METHOD,
    CONF_URL,
)

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession

_API_KEY_ENTRIES = (
    ConfigEntry(
        key=CONF_URL,
        type=ConfigEntryType.STRING,
        required=True,
    ),
    ConfigEntry(
        key=CONF_API_KEY,
        type=ConfigEntryType.SECURE_STRING,
        required=True,
    ),
    ConfigEntry(
        key=CONF_VERIFY_SSL,
        type=ConfigEntryType.BOOLEAN,
        required=False,
        advanced=True,
        default_value=True,
    ),
)

_PASSWORD_ENTRIES = (
    ConfigEntry(
        key=CONF_URL,
        type=ConfigEntryType.STRING,
        required=True,
    ),
    ConfigEntry(
        key=CONF_USERNAME,
        type=ConfigEntryType.STRING,
        required=True,
    ),
    ConfigEntry(
        key=CONF_PASSWORD,
        type=ConfigEntryType.SECURE_STRING,
        required=True,
    ),
    ConfigEntry(
        key=CONF_VERIFY_SSL,
        type=ConfigEntryType.BOOLEAN,
        required=False,
        advanced=True,
        default_value=True,
    ),
)


def _normalized_str(value: Any) -> str | None:
    """Return a trimmed non-empty string, or ``None`` when blank."""
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped or None


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: pick sign-in method, collect credentials, and create the provider."""
    default_method = (
        AUTH_METHOD_PASSWORD
        if not _normalized_str(session.context.setup_data.get(CONF_API_KEY))
        and _normalized_str(session.context.setup_data.get(CONF_USERNAME))
        else AUTH_METHOD_API_KEY
    )
    method = str(
        (
            await session.form(
                [
                    ConfigEntry(
                        key=CONF_AUTH_METHOD,
                        type=ConfigEntryType.STRING,
                        required=True,
                        default_value=default_method,
                        options=[
                            ConfigValueOption(value=AUTH_METHOD_API_KEY),
                            ConfigValueOption(value=AUTH_METHOD_PASSWORD),
                        ],
                        expanded_options=True,
                    )
                ],
                step_id="auth_method",
            )
        )[CONF_AUTH_METHOD]
    )
    if method == AUTH_METHOD_API_KEY:
        await _setup_with_api_key(session)
    else:
        await _setup_with_password(session)


async def _setup_with_api_key(session: SetupSession) -> None:
    """Collect the server URL and API key and create or update the provider."""
    errors: dict[str, str | SetupFlowError] | None = None
    setup_data: dict[str, Any] = dict(session.context.setup_data)
    setup_data[CONF_USERNAME] = None
    setup_data[CONF_PASSWORD] = None
    while True:
        has_api_key = bool(_normalized_str(setup_data.get(CONF_API_KEY)))
        entries = [
            replace(
                entry,
                required=not has_api_key if entry.key == CONF_API_KEY else entry.required,
                value=setup_data.get(entry.key, entry.value),
            )
            for entry in _API_KEY_ENTRIES
        ]
        submitted = await session.form(entries, step_id="api_key", errors=errors, last_step=True)
        submitted_api_key = _normalized_str(submitted.get(CONF_API_KEY))
        setup_data.update({key: value for key, value in submitted.items() if key != CONF_API_KEY})
        if submitted_api_key:
            setup_data[CONF_API_KEY] = submitted_api_key
        if not _normalized_str(setup_data.get(CONF_API_KEY)):
            errors = {CONF_API_KEY: "required"}
            continue
        try:
            # session.finish loads the provider (auth check) and maps load errors to setup errors.
            await session.finish(setup_data)
            return
        except SetupFlowError as err:
            errors = {"base": err}


async def _setup_with_password(session: SetupSession) -> None:
    """Collect the server URL, username, and password and create or update the provider."""
    errors: dict[str, str | SetupFlowError] | None = None
    setup_data: dict[str, Any] = dict(session.context.setup_data)
    setup_data[CONF_API_KEY] = None
    while True:
        has_password = bool(setup_data.get(CONF_PASSWORD))
        entries = [
            replace(
                entry,
                required=not has_password if entry.key == CONF_PASSWORD else entry.required,
                value=setup_data.get(entry.key, entry.value),
            )
            for entry in _PASSWORD_ENTRIES
        ]
        submitted = await session.form(entries, step_id="user", errors=errors, last_step=True)
        prior_username = _normalized_str(setup_data.get(CONF_USERNAME))
        submitted_username = _normalized_str(submitted.get(CONF_USERNAME))
        submitted_password = submitted.get(CONF_PASSWORD) or None
        setup_data.update(
            {
                key: value
                for key, value in submitted.items()
                if key not in (CONF_USERNAME, CONF_PASSWORD)
            }
        )
        setup_data[CONF_USERNAME] = submitted_username
        # Blank password on retry must keep the in-progress password when the username is
        # unchanged, but clear it if the user switched to a different username.
        if submitted_password:
            setup_data[CONF_PASSWORD] = submitted_password
        elif submitted_username != prior_username:
            setup_data[CONF_PASSWORD] = None
        if not submitted_username:
            errors = {CONF_USERNAME: "required"}
            continue
        if not setup_data.get(CONF_PASSWORD):
            errors = {CONF_PASSWORD: "required"}
            continue
        try:
            await session.finish(setup_data)
            return
        except SetupFlowError as err:
            errors = {"base": err}
