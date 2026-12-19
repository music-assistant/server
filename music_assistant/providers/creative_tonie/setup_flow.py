"""
Setup flow of the Creative Tonie plugin.

Asks for the mytonies login and checks it. The plugin holds one mytonies account; its
Creative Tonies are managed in the "Creative Tonies" view of the app.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aiohttp import ClientError
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME
from music_assistant.models.setup_flow import AbortFlow, SetupFlowError

from .constants import OWNER
from .tonie_cloud import TonieAuthError, TonieCloud, TonieCloudError

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession


async def run_setup(session: SetupSession) -> None:
    """Run the setup flow: log in, check the account, save."""
    setup_data = dict(session.context.setup_data)
    errors: dict[str, str | SetupFlowError] | None = None
    while True:
        values = await session.form(
            [
                ConfigEntry(
                    key=CONF_USERNAME,
                    type=ConfigEntryType.STRING,
                    required=True,
                    value=setup_data.get(CONF_USERNAME),
                ),
                ConfigEntry(
                    key=CONF_PASSWORD,
                    type=ConfigEntryType.SECURE_STRING,
                    required=True,
                    value=setup_data.get(CONF_PASSWORD),
                ),
            ],
            step_id="user",
            errors=errors,
            last_step=True,
        )
        setup_data.update(values)
        cloud = TonieCloud(
            session.mass.http_session, str(values[CONF_USERNAME]), str(values[CONF_PASSWORD])
        )
        try:
            tonies = await cloud.get_creative_tonies()
        except TonieAuthError:
            errors = _error("login_failed", "Login to the Tonie Cloud failed.")
            continue
        except TonieCloudError, ClientError, TimeoutError:
            errors = _error("cloud_unreachable", "The Tonie Cloud could not be reached.")
            continue
        if not tonies:
            raise AbortFlow("no_tonies")
        break

    # the Creative Tonies are chosen in the view of the app
    await session.finish(setup_data)


def _error(key: str, message: str) -> dict[str, str | SetupFlowError]:
    return {"base": SetupFlowError(message, translation_key=key, translation_owner=OWNER)}
