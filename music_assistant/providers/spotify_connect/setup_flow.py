"""
Setup flow for the Spotify Connect plugin.

The flow starts with the backend step: Spotify Soloist (Spotify's official
headless client, guarded by a download consent step and a personal API key)
or the community go-librespot daemon. Spotify is phasing go-librespot out, so
the choice is an advanced setting unless the setup runs on it. When the plugin
is added, a last step asks which players get a Spotify Connect device; the pick
is stored as the regular provider option, which reconfigure leaves alone.
Reconfigure preselects the stored backend and re-runs the branch steps;
switching away from soloist clears the soloist secrets, but only once the new
setup finishes successfully.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from music_assistant.helpers.config_entries import (
    CONF_CONNECTED_PLAYERS,
    create_connected_players_entry,
)
from music_assistant.models.setup_flow import SetupFlowError

from . import (
    BACKEND_GO_LIBRESPOT,
    BACKEND_SOLOIST,
    CONF_API_KEY,
    CONF_BACKEND,
    CONF_SOLOIST_CONSENT,
)
from .soloist import UnsupportedPlatformError, find_reusable_api_key, verify_platform_supported

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant.models.setup_flow import SetupSession

# Minimum plausible length of a pasted Soloist API key: anything shorter is a
# partial paste. No further format rules are applied locally — Spotify rejects
# an invalid key when soloist authenticates.
MIN_API_KEY_LENGTH = 16


async def run_setup(session: SetupSession) -> None:
    """
    Configure the Spotify Connect playback backend.

    :param session: The setup session driving the flow.
    """
    setup_data = dict(session.context.setup_data)
    stored_backend = str(
        setup_data.get(CONF_BACKEND) or session.context.values.get(CONF_BACKEND) or ""
    )
    # a setup that predates the choice runs on go-librespot
    current = stored_backend or (
        BACKEND_SOLOIST if session.context.kind == "setup" else BACKEND_GO_LIBRESPOT
    )
    selected = current
    connected_players: list[str] = []
    choice_errors: dict[str, str | SetupFlowError] | None = None
    while True:
        selected = await _choose_backend(session, current, selected, choice_errors)
        choice_errors = None
        # rebuild from the stored setup data each round so a refused soloist
        # attempt does not leak partial values into a later selection
        collected = dict(setup_data)
        collected[CONF_BACKEND] = selected
        if selected == BACKEND_SOLOIST:
            if not await _run_soloist_steps(session, collected):
                # consent refused: back to the backend choice with a clear error
                choice_errors = {"base": "soloist_consent_required"}
                continue
        elif stored_backend == BACKEND_SOLOIST:
            # switching away from soloist: overwrite the soloist secrets; they
            # only reach the stored setup_data when finish() succeeds, so an
            # aborted or failed switch keeps them intact
            collected[CONF_API_KEY] = ""
            collected[CONF_SOLOIST_CONSENT] = False
        options: dict[str, ConfigValueType] = {}
        if session.context.kind == "setup":
            connected_players = await _choose_players(session, connected_players)
            options[CONF_CONNECTED_PLAYERS] = connected_players
        try:
            await session.finish(collected, options)
            return
        except SetupFlowError as err:
            choice_errors = {"base": err}


async def _choose_backend(
    session: SetupSession,
    current: str,
    preselect: str,
    errors: dict[str, str | SetupFlowError] | None,
) -> str:
    """
    Show the backend step until a usable backend is selected.

    The choice is an advanced setting while the setup is on Soloist and Soloist
    is preselected.

    :param session: The setup session driving the flow.
    :param current: Backend the setup runs on, Soloist for a new setup.
    :param preselect: Backend to preselect (the stored or previously chosen one).
    :param errors: Optional errors to display on the first render.
    """
    while True:
        values = await session.form(
            [
                ConfigEntry(
                    key=CONF_BACKEND,
                    type=ConfigEntryType.STRING,
                    required=True,
                    default_value=BACKEND_SOLOIST,
                    value=preselect,
                    options=[
                        ConfigValueOption(BACKEND_SOLOIST),
                        ConfigValueOption(BACKEND_GO_LIBRESPOT),
                    ],
                    expanded_options=True,
                    # go-librespot is on its way out at Spotify: only a setup that is on
                    # it, or that cannot run Soloist, gets the choice without asking
                    advanced=current == preselect == BACKEND_SOLOIST,
                ),
            ],
            step_id="backend",
            errors=errors,
        )
        selected = str(values[CONF_BACKEND])
        if selected == BACKEND_SOLOIST:
            try:
                verify_platform_supported()
            except UnsupportedPlatformError:
                errors = {"base": "soloist_unsupported_platform"}
                preselect = BACKEND_GO_LIBRESPOT
                continue
        return selected


async def _run_soloist_steps(session: SetupSession, collected: dict[str, Any]) -> bool:
    """
    Run the soloist branch: the download consent step, then the API key step.

    Both steps are skipped when this setup has no key yet and another Soloist setup on
    the server has one to take over.

    :param session: The setup session driving the flow.
    :param collected: The values collected so far; updated in place.
    :return: True when the branch completed, False when consent was refused.
    """
    if not collected.get(CONF_API_KEY) and (api_key := find_reusable_api_key(session)):
        collected[CONF_API_KEY] = api_key
        collected[CONF_SOLOIST_CONSENT] = True
        return True
    if not await _ask_consent(session, bool(collected.get(CONF_SOLOIST_CONSENT))):
        return False
    collected[CONF_SOLOIST_CONSENT] = True
    await _ask_api_key(session, collected)
    return True


async def _ask_consent(session: SetupSession, prefill: bool) -> bool:
    """
    Show the soloist warning/consent step and return whether consent was given.

    :param session: The setup session driving the flow.
    :param prefill: Whether consent was already given on an earlier run.
    """
    values = await session.form(
        [
            ConfigEntry(
                key=CONF_SOLOIST_CONSENT,
                type=ConfigEntryType.BOOLEAN,
                required=False,
                default_value=False,
                value=prefill,
            ),
        ],
        step_id="soloist_terms",
    )
    return bool(values.get(CONF_SOLOIST_CONSENT))


async def _ask_api_key(session: SetupSession, collected: dict[str, Any]) -> None:
    """
    Collect the Soloist API key.

    An already stored key (reconfigure) is kept when the field is left empty;
    it is never shown back to the user.

    :param session: The setup session driving the flow.
    :param collected: The values collected so far; updated in place.
    """
    has_stored_key = bool(collected.get(CONF_API_KEY))
    errors: dict[str, str] | None = None
    while True:
        entries = [
            ConfigEntry(
                key=CONF_API_KEY,
                type=ConfigEntryType.SECURE_STRING,
                required=not has_stored_key,
            ),
        ]
        if has_stored_key:
            entries.insert(0, ConfigEntry(key="soloist_api_key_hint", type=ConfigEntryType.LABEL))
        values = await session.form(entries, step_id="soloist_api_key", errors=errors)
        api_key = str(values.get(CONF_API_KEY) or "").strip()
        if api_key or not has_stored_key:
            if len(api_key) < MIN_API_KEY_LENGTH:
                errors = {CONF_API_KEY: "soloist_api_key_invalid"}
                continue
            collected[CONF_API_KEY] = api_key
        return


async def _choose_players(session: SetupSession, selected: list[str]) -> list[str]:
    """
    Show the step picking the players to expose a Spotify Connect device for.

    The step is skipped when no player can be picked.

    :param session: The setup session driving the flow.
    :param selected: The player ids to preselect.
    :return: The picked player ids (the preselected ones when the step was skipped).
    """
    entry = create_connected_players_entry(session.mass, selected)
    if not entry.options:
        return selected
    values = await session.form([entry], step_id="players", last_step=True)
    return cast("list[str]", values[CONF_CONNECTED_PLAYERS])
