"""
Setup flow for the AirPlay Receiver plugin.

The flow asks for the players to advertise an AirPlay receiver for, both when the
plugin is added and on reconfigure (prefilled with the current players). They are
stored as the regular provider option; the flow collects no setup data.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from music_assistant.helpers.config_entries import (
    CONF_CONNECTED_PLAYERS,
    create_connected_players_entry,
)
from music_assistant.models.setup_flow import SetupFlowError

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession


async def run_setup(session: SetupSession) -> None:
    """
    Configure the players the AirPlay Receiver plugin advertises a receiver for.

    :param session: The setup session driving the flow.
    """
    selected = cast("list[str]", session.context.values.get(CONF_CONNECTED_PLAYERS) or [])
    errors: dict[str, str | SetupFlowError] | None = None
    while True:
        entry = create_connected_players_entry(session.mass, selected)
        if not entry.options:
            # no player to pick: finish without touching the connected players
            await session.finish({})
            return
        values = await session.form([entry], step_id="players", errors=errors, last_step=True)
        selected = cast("list[str]", values[CONF_CONNECTED_PLAYERS])
        try:
            await session.finish({}, {CONF_CONNECTED_PLAYERS: selected})
            return
        except SetupFlowError as err:
            errors = {"base": err}
