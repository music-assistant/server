"""Setup flow for the BookOrbit provider."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME, CONF_VERIFY_SSL
from music_assistant.models.setup_flow import SetupFlowError
from music_assistant.providers.bookorbit.constants import CONF_API_KEY, CONF_URL

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession

_ENTRIES = (
    ConfigEntry(
        key="label",
        type=ConfigEntryType.LABEL,
    ),
    ConfigEntry(
        key=CONF_URL,
        type=ConfigEntryType.STRING,
        required=True,
    ),
    ConfigEntry(
        key=CONF_API_KEY,
        type=ConfigEntryType.SECURE_STRING,
        required=False,
    ),
    ConfigEntry(
        key=CONF_USERNAME,
        type=ConfigEntryType.STRING,
        required=False,
    ),
    ConfigEntry(
        key=CONF_PASSWORD,
        type=ConfigEntryType.SECURE_STRING,
        required=False,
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
    """Run the setup flow: collect the connection details and create the provider."""
    errors: dict[str, str | SetupFlowError] | None = None
    setup_data = dict(session.context.setup_data)
    while True:
        entries = [
            replace(entry, value=setup_data.get(entry.key, entry.value)) for entry in _ENTRIES
        ]
        submitted = await session.form(entries, step_id="user", errors=errors, last_step=True)
        prior_username = _normalized_str(setup_data.get(CONF_USERNAME))
        submitted_api_key = _normalized_str(submitted.get(CONF_API_KEY))
        submitted_username = _normalized_str(submitted.get(CONF_USERNAME))
        submitted_password = submitted.get(CONF_PASSWORD) or None
        setup_data.update(
            {
                key: value
                for key, value in submitted.items()
                if key not in (CONF_API_KEY, CONF_USERNAME, CONF_PASSWORD)
            }
        )
        # Secret fields are never prefilled in the form. Entering either credential
        # switches authentication mode and clears the other; leaving both blank
        # preserves the in-progress credential unless the username changed.
        if submitted_api_key:
            setup_data[CONF_API_KEY] = submitted_api_key
            setup_data[CONF_USERNAME] = None
            setup_data[CONF_PASSWORD] = None
        elif submitted_password:
            setup_data[CONF_API_KEY] = None
            setup_data[CONF_USERNAME] = submitted_username
            setup_data[CONF_PASSWORD] = submitted_password
        elif submitted_username != prior_username:
            setup_data[CONF_USERNAME] = submitted_username
            setup_data[CONF_PASSWORD] = None
            if submitted_username:
                setup_data[CONF_API_KEY] = None
        has_api_key = bool(_normalized_str(setup_data.get(CONF_API_KEY)))
        has_user_pass = bool(
            _normalized_str(setup_data.get(CONF_USERNAME)) and setup_data.get(CONF_PASSWORD)
        )
        if not has_api_key and not has_user_pass:
            errors = {"base": "credentials_required"}
            continue
        try:
            # session.finish loads the provider (auth check) and maps load errors to setup errors.
            await session.finish(setup_data)
            return
        except SetupFlowError as err:
            errors = {"base": err}
