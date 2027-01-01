"""Setup steps shared by the setup flows of the providers that run Soloist."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from .api_key import CONF_SOLOIST_API_KEY, CONF_SOLOIST_CONSENT
from .runtime import UnsupportedPlatformError, verify_platform_supported

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupFlowError, SetupSession

# every provider running Soloist stores it under this value in its backend choice
BACKEND_SOLOIST: Final = "soloist"

# Minimum plausible length of a pasted Soloist API key: anything shorter is a
# partial paste. No further format rules are applied locally — Spotify rejects
# an invalid key when soloist authenticates.
MIN_API_KEY_LENGTH: Final = 16


async def ask_soloist_terms(
    session: SetupSession,
    *,
    backend_key: str,
    other_backend: str,
    current: str,
    selected: str,
    consent: bool,
    errors: dict[str, str | SetupFlowError] | None = None,
) -> str:
    """
    Show the Soloist step until a usable backend is selected.

    The step asks for the Soloist download consent. Its backend choice is an
    advanced setting while the setup is on Soloist and Soloist is preselected.

    :param session: The setup session driving the flow.
    :param backend_key: Key of the provider's backend choice.
    :param other_backend: The backend the provider offers next to Soloist.
    :param current: Backend the setup runs on, Soloist for a new setup.
    :param selected: Backend to preselect (the stored or previously chosen one).
    :param consent: Whether the Soloist download consent is already given.
    :param errors: Optional errors to display on the first render.
    :return: The selected backend; Soloist only with the download consent given.
    """
    soloist_supported = _soloist_supported()
    while True:
        if selected == BACKEND_SOLOIST and not soloist_supported:
            # Soloist cannot run here: the way out is preselected and in sight
            selected = other_backend
            errors = {"base": "soloist_unsupported_platform"}
        values = await session.form(
            [
                ConfigEntry(
                    key=backend_key,
                    type=ConfigEntryType.STRING,
                    required=True,
                    default_value=BACKEND_SOLOIST,
                    value=selected,
                    options=[
                        ConfigValueOption(BACKEND_SOLOIST),
                        ConfigValueOption(other_backend),
                    ],
                    expanded_options=True,
                    # the other backend is on its way out at Spotify: only a setup that is
                    # on it, or that cannot run Soloist, gets the choice without asking
                    advanced=current == selected == BACKEND_SOLOIST,
                ),
                ConfigEntry(
                    key=CONF_SOLOIST_CONSENT,
                    type=ConfigEntryType.BOOLEAN,
                    required=False,
                    default_value=False,
                    value=consent,
                    depends_on=backend_key,
                    depends_on_value=BACKEND_SOLOIST,
                ),
            ],
            step_id="soloist_terms",
            errors=errors,
        )
        selected = str(values[backend_key])
        consent = bool(values.get(CONF_SOLOIST_CONSENT))
        if selected != BACKEND_SOLOIST:
            return selected
        if soloist_supported:
            if consent:
                return selected
            errors = {CONF_SOLOIST_CONSENT: "soloist_consent_required"}


async def ask_soloist_api_key(
    session: SetupSession,
    setup_data: dict[str, Any],
    errors: dict[str, str | SetupFlowError] | None = None,
) -> None:
    """
    Collect the Soloist API key.

    An already stored key (reconfigure) is kept when the field is left empty;
    it is never shown back to the user.

    :param session: The setup session driving the flow.
    :param setup_data: The setup data collected so far, updated in place.
    :param errors: Optional errors to display on the first render.
    """
    has_stored_key = bool(setup_data.get(CONF_SOLOIST_API_KEY))
    while True:
        entries = [
            ConfigEntry(
                key=CONF_SOLOIST_API_KEY,
                type=ConfigEntryType.SECURE_STRING,
                required=not has_stored_key,
            ),
        ]
        if has_stored_key:
            entries.insert(0, ConfigEntry(key="soloist_api_key_hint", type=ConfigEntryType.LABEL))
        values = await session.form(entries, step_id="soloist_api_key", errors=errors)
        api_key = str(values.get(CONF_SOLOIST_API_KEY) or "").strip()
        if api_key or not has_stored_key:
            if len(api_key) < MIN_API_KEY_LENGTH:
                errors = {CONF_SOLOIST_API_KEY: "soloist_api_key_invalid"}
                continue
            setup_data[CONF_SOLOIST_API_KEY] = api_key
        return


def _soloist_supported() -> bool:
    """Return whether Spotify Soloist has a build for this system."""
    try:
        verify_platform_supported()
    except UnsupportedPlatformError:
        return False
    return True
