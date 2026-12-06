"""
Troubleshooter: a setup flow that helps the user with a problem.

It asks what the problem is about, a player, a provider such as a music source, or something
else, unless it starts at a player or provider already. It then asks what the user notices and
offers what helps: a change of settings that the flow engine saves when the flow finishes, a
reload, a retry, or a hand-over to the reconfigure flow. With an AI engine set up, the user can
also describe the problem in their own words and ask that engine about it. When nothing helps it
ends in a report of the problem: the FINISH step ``REPORT_STEP_ID``, whose result holds what the
client needs to file it.

The caller only gets to pick what it may change: players with the scope to change their
settings, providers it may manage.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, ProviderType
from music_assistant_models.errors import InsufficientPermissions

from music_assistant.controllers.config.troubleshoot.ai import (
    AITarget,
    get_ai_engine,
    run_ai_troubleshooter,
)
from music_assistant.controllers.config.troubleshoot.helpers import (
    NOT_LISTED,
    finish_with_report,
    get_provider_title,
)
from music_assistant.controllers.config.troubleshoot.player import (
    run_player_not_listed,
    run_player_troubleshooter,
)
from music_assistant.controllers.config.troubleshoot.provider import run_provider_troubleshooter
from music_assistant.helpers.config_entries import PLAYBACK_TARGET_TYPES

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.models.setup_flow import SetupSession

AREA_PLAYER: Final[str] = "player"
AREA_PROVIDER: Final[str] = "provider"
AREA_OTHER: Final[str] = "other"

CONF_AREA: Final[str] = "troubleshoot_area"
CONF_PLAYER: Final[str] = "troubleshoot_player"
CONF_PROVIDER: Final[str] = "troubleshoot_provider"
CONF_OTHER: Final[str] = "troubleshoot_other"

AREA_STEP_ID: Final[str] = "area"
PICK_PLAYER_STEP_ID: Final[str] = "pick_player"
PICK_PROVIDER_STEP_ID: Final[str] = "pick_provider"
OTHER_STEP_ID: Final[str] = "other"

OTHER_DESCRIBE: Final[str] = "describe"
OTHER_REPORT: Final[str] = "report"

# the types of provider the user picks from, besides the player providers that come up for a
# player that is not found
TROUBLESHOOT_PROVIDER_TYPES: Final = (
    ProviderType.MUSIC,
    ProviderType.PLUGIN,
    ProviderType.METADATA,
)


async def run_troubleshooter(
    session: SetupSession,
    player: Player | None = None,
    instance_id: str | None = None,
    area: str | None = None,
) -> None:
    """
    Run the troubleshooter as the coroutine of a flow, from its start or at a given target.

    :param session: The session of the flow.
    :param player: The player to start at, which the caller may change the settings of.
    :param instance_id: The provider instance to start at, which the caller may manage.
    :param area: The area to start at instead of asking it: ``AREA_PLAYER`` or ``AREA_PROVIDER``.
    """
    if player is not None:
        await run_player_troubleshooter(session, player)
        return
    if instance_id is not None:
        await run_provider_troubleshooter(session, instance_id)
        return
    mass = session.mass
    providers = await _get_troubleshoot_providers(mass)
    areas = [
        *([AREA_PLAYER] if may_troubleshoot_players() else []),
        *([AREA_PROVIDER] if providers else []),
        AREA_OTHER,
    ]
    if area is None:
        values = await session.form(
            [
                ConfigEntry(
                    key=CONF_AREA,
                    type=ConfigEntryType.STRING,
                    required=True,
                    options=[ConfigValueOption(option) for option in areas],
                    expanded_options=True,
                )
            ],
            step_id=AREA_STEP_ID,
        )
        area = str(values[CONF_AREA])
    if area == AREA_PLAYER and AREA_PLAYER in areas:
        await _run_player_area(session)
    elif area == AREA_PROVIDER and AREA_PROVIDER in areas:
        await _run_provider_area(session, providers)
    else:
        await _run_other_area(session)


def may_troubleshoot_players() -> bool:
    """Return whether the calling user may change the settings of players."""
    # imported here: the webserver helpers pull in the full auth stack,
    # which must not be imported with the config controller at startup
    from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415
        get_current_user,
        has_scope,
    )

    user = get_current_user()
    return user is None or has_scope(user, Scope.CONFIG_PLAYERS_WRITE)


async def _run_player_area(session: SetupSession) -> None:
    """
    Ask which player the problem is on, and troubleshoot it.

    :param session: The session of the flow.
    """
    mass = session.mass
    players = sorted(
        mass.players.all_players(return_unavailable=True, return_disabled=False),
        key=lambda player: player.name.casefold(),
    )
    values = await session.form(
        [
            ConfigEntry(
                key=CONF_PLAYER,
                type=ConfigEntryType.STRING,
                required=True,
                options=[
                    *(
                        ConfigValueOption(value=player.player_id, title=player.name)
                        for player in players
                        if player.type in PLAYBACK_TARGET_TYPES
                    ),
                    ConfigValueOption(NOT_LISTED),
                ],
                expanded_options=True,
            )
        ],
        step_id=PICK_PLAYER_STEP_ID,
    )
    player_id = str(values[CONF_PLAYER])
    if player_id != NOT_LISTED and (player := mass.players.get_player(player_id)) is not None:
        await run_player_troubleshooter(session, player)
    elif (instance_id := await run_player_not_listed(session)) is not None:
        _check_provider_permission(mass, instance_id)
        await run_provider_troubleshooter(session, instance_id)


async def _run_provider_area(session: SetupSession, providers: list[ProviderConfig]) -> None:
    """
    Ask which provider the problem is about, and troubleshoot it.

    :param session: The session of the flow.
    :param providers: The providers the user may pick from.
    """
    mass = session.mass
    values = await session.form(
        [
            ConfigEntry(
                key=CONF_PROVIDER,
                type=ConfigEntryType.STRING,
                required=True,
                options=[
                    *(
                        ConfigValueOption(
                            value=conf.instance_id, title=get_provider_title(mass, conf)
                        )
                        for conf in providers
                    ),
                    ConfigValueOption(NOT_LISTED),
                ],
                expanded_options=True,
            )
        ],
        step_id=PICK_PROVIDER_STEP_ID,
    )
    instance_id = str(values[CONF_PROVIDER])
    if instance_id == NOT_LISTED:
        await finish_with_report(session, problem="", summary="", details="")
        return
    _check_provider_permission(mass, instance_id)
    await run_provider_troubleshooter(session, instance_id)


async def _run_other_area(session: SetupSession) -> None:
    """
    Report a problem with something else, or ask the AI engine about it when the user wants.

    :param session: The session of the flow.
    """
    mass = session.mass
    if (engine := await get_ai_engine(mass)) is None or not await _wants_ai_help(session):
        await finish_with_report(session, problem="", summary="", details="")
        return
    provider_names = sorted({provider.manifest.name for provider in mass.providers})
    target = AITarget(
        details=[
            "It is not about one player or provider.",
            f"Providers in use: {', '.join(provider_names)}",
        ]
    )
    if (outcome := await run_ai_troubleshooter(session, engine, target)) is not None:
        await finish_with_report(
            session,
            problem="",
            summary="",
            details="",
            description=outcome.description,
            ai_analysis=outcome.analysis,
        )


async def _wants_ai_help(session: SetupSession) -> bool:
    """
    Ask whether the user wants the help of the AI engine, or report the problem right away.

    :param session: The session of the flow.
    """
    values = await session.form(
        [
            ConfigEntry(
                key=CONF_OTHER,
                type=ConfigEntryType.STRING,
                required=True,
                options=[ConfigValueOption(OTHER_DESCRIBE), ConfigValueOption(OTHER_REPORT)],
                expanded_options=True,
            )
        ],
        step_id=OTHER_STEP_ID,
    )
    return values[CONF_OTHER] == OTHER_DESCRIBE


async def _get_troubleshoot_providers(mass: MusicAssistant) -> list[ProviderConfig]:
    """
    Return the enabled providers the calling user may manage and pick from, by name.

    :param mass: The MusicAssistant instance.
    """
    providers = [
        conf
        for conf in await mass.config.get_provider_configs()
        if conf.type in TROUBLESHOOT_PROVIDER_TYPES
        and conf.enabled
        and mass.config.can_manage_provider(conf.instance_id)
    ]
    return sorted(providers, key=lambda conf: get_provider_title(mass, conf).casefold())


def _check_provider_permission(mass: MusicAssistant, instance_id: str) -> None:
    """
    Raise when the calling user may not manage the provider it picked.

    :param mass: The MusicAssistant instance.
    :param instance_id: The provider instance.
    """
    if not mass.config.can_manage_provider(instance_id):
        raise InsufficientPermissions(f"You may not manage {instance_id}")
