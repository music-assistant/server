"""
Setup flow for the Spotify Connect plugin.

The flow starts with the Soloist step: the download consent that Spotify Soloist
(Spotify's official headless client) needs, followed by a personal API key. That
first step also holds the backend choice, with the community go-librespot daemon
as the other backend. Spotify is phasing go-librespot out, so the choice is an
advanced setting unless the setup runs on it or Soloist cannot run here. When the
plugin is added, a last step asks which players get a Spotify Connect device; the pick
is stored as the regular provider option, which reconfigure leaves alone.
Reconfigure preselects the stored backend and re-runs the branch steps;
switching away from soloist clears the soloist secrets, but only once the new
setup finishes successfully.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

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
from .soloist import ask_soloist_api_key, ask_soloist_terms, find_reusable_api_key

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant.models.setup_flow import SetupSession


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
    # a key another Soloist setup on the server holds comes with its download consent
    reused_key = None if setup_data.get(CONF_API_KEY) else find_reusable_api_key(session)
    consent = bool(setup_data.get(CONF_SOLOIST_CONSENT) or reused_key)
    selected = current
    connected_players: list[str] = []
    choice_errors: dict[str, str | SetupFlowError] | None = None
    while True:
        selected = await ask_soloist_terms(
            session,
            backend_key=CONF_BACKEND,
            other_backend=BACKEND_GO_LIBRESPOT,
            current=current,
            selected=selected,
            consent=consent,
            errors=choice_errors,
        )
        choice_errors = None
        # rebuild from the stored setup data each round so a failed soloist
        # attempt does not leak partial values into a later selection
        collected = dict(setup_data)
        collected[CONF_BACKEND] = selected
        if selected == BACKEND_SOLOIST:
            consent = True
            collected[CONF_SOLOIST_CONSENT] = True
            if reused_key:
                collected[CONF_API_KEY] = reused_key
            else:
                await ask_soloist_api_key(session, collected)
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
