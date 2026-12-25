"""Setup flow for the Open Subsonic provider."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType
from yarl import URL

from music_assistant.constants import CONF_PASSWORD, CONF_PATH, CONF_PORT, CONF_USERNAME
from music_assistant.models.setup_flow import SetupFlowError
from music_assistant.providers.opensubsonic.sonic_provider import (
    CONF_API_KEY,
    CONF_BASE_URL,
    CONF_ENABLE_LEGACY_AUTH,
    CONF_MUSIC_FOLDER_ID,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant.models.setup_flow import SetupSession

CONF_AUTH_METHOD = "auth_method"
AUTH_METHOD_PASSWORD = "password"  # noqa: S105 - option value
AUTH_METHOD_API_KEY = "api_key"


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: choose how to sign in, then connect to the server that way."""
    submitted = await session.form(
        [
            ConfigEntry(
                key=CONF_AUTH_METHOD,
                type=ConfigEntryType.STRING,
                required=True,
                default_value=(
                    AUTH_METHOD_API_KEY
                    if session.context.setup_data.get(CONF_API_KEY)
                    else AUTH_METHOD_PASSWORD
                ),
                options=[
                    ConfigValueOption(AUTH_METHOD_PASSWORD),
                    ConfigValueOption(AUTH_METHOD_API_KEY),
                ],
                expanded_options=True,
            )
        ],
        step_id="auth_method",
    )
    if submitted[CONF_AUTH_METHOD] == AUTH_METHOD_API_KEY:
        await _connect(session, "api_key", secret_key=CONF_API_KEY, unused_key=CONF_PASSWORD)
    else:
        await _connect(session, "user", secret_key=CONF_PASSWORD, unused_key=CONF_API_KEY)


async def _connect(
    session: SetupSession, step_id: str, *, secret_key: str, unused_key: str
) -> None:
    """
    Collect the connection details for one way to sign in and create the provider.

    :param session: The setup session driving the flow.
    :param step_id: The form step that asks for the details.
    :param secret_key: The secret this way to sign in needs.
    :param unused_key: The secret of the other way to sign in, which is dropped.
    """
    errors: dict[str, str | SetupFlowError] | None = None
    setup_data: dict[str, ConfigValueType] = dict(session.context.setup_data)
    address = _join_address(setup_data)
    while True:
        submitted = await session.form(
            _connection_entries(setup_data, address, secret_key),
            step_id=step_id,
            errors=errors,
            last_step=True,
        )
        # secrets are never sent to the client, so an empty field means "keep the saved one"
        if not submitted[secret_key]:
            submitted.pop(secret_key)
        address = str(submitted.pop(CONF_BASE_URL))
        setup_data.update(submitted)
        if not (address_parts := _split_address(address)):
            errors = {CONF_BASE_URL: "invalid_address"}
            continue
        try:
            await session.finish({**setup_data, **address_parts, unused_key: None})
            return
        except SetupFlowError as err:
            errors = {"base": err}


def _connection_entries(
    setup_data: Mapping[str, ConfigValueType], address: str | None, secret_key: str
) -> list[ConfigEntry]:
    """
    Return the form fields for one way to sign in.

    :param setup_data: The values collected so far, for prefill.
    :param address: The address of the server, for prefill.
    :param secret_key: The secret to ask for: the password (with a username) or the API key.
    """
    has_secret = bool(setup_data.get(secret_key))
    with_password = secret_key == CONF_PASSWORD
    entries = [
        ConfigEntry(key=CONF_BASE_URL, type=ConfigEntryType.STRING, value=address),
    ]
    if with_password:
        entries.append(ConfigEntry(key=CONF_USERNAME, type=ConfigEntryType.STRING))
    entries.append(
        ConfigEntry(
            key=secret_key,
            type=ConfigEntryType.SECURE_STRING,
            required=not has_secret,
            translation_key=f"{secret_key}_saved" if has_secret else None,
        )
    )
    if with_password:
        entries.append(
            ConfigEntry(
                key=CONF_ENABLE_LEGACY_AUTH,
                type=ConfigEntryType.BOOLEAN,
                default_value=False,
                advanced=True,
            )
        )
    entries.append(
        ConfigEntry(
            key=CONF_MUSIC_FOLDER_ID, type=ConfigEntryType.INTEGER, required=False, advanced=True
        )
    )
    for entry in entries:
        if entry.key != CONF_BASE_URL:
            entry.value = setup_data.get(entry.key)
    return entries


def _join_address(setup_data: Mapping[str, ConfigValueType]) -> str | None:
    """Return the saved server address, port and path as the one address the form shows."""
    if not (address := setup_data.get(CONF_BASE_URL)):
        return None
    address = str(address).rstrip("/")
    if port := setup_data.get(CONF_PORT):
        address += f":{port}"
    if path := setup_data.get(CONF_PATH):
        address += f"/{str(path).strip('/')}"
    return address


def _split_address(address: str) -> dict[str, ConfigValueType] | None:
    """
    Return the server address, port and path the provider is stored with.

    :param address: The address as entered, returns None when it is not a full web address.
    """
    try:
        url = URL(address.strip())
        if url.scheme not in ("http", "https") or not url.host:
            return None
        return {
            CONF_BASE_URL: str(url.origin().with_port(None)),
            CONF_PORT: url.explicit_port,
            CONF_PATH: url.path.strip("/") or None,
        }
    except ValueError:
        return None
