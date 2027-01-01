"""
The part of the troubleshooter for the playback problems of a player.

It asks what the user notices on a player and offers the change of its settings that helps,
which the flow engine saves when the flow finishes. When the player reaches Music Assistant on
another address than the one players fetch the audio from, it offers that address first. A
problem its protocol declares can also hand over to something else that helps. For a problem
that no setting fixes, such as a weak Wi-Fi signal or a firewall, it explains what the user can
do. When nothing of that helps, the flow ends in a report of the problem instead. A player that
fetches its audio over HTTP can first try other playback quirks, on the advice of a maintainer:
those count until the server restarts and are never saved.

The settings it looks at are those of the protocol the player plays through, as the config of
the player holds them. Its playback quality settings can be those of another protocol: a bridge
can follow the quality of the protocol it rides on. Besides its own problems it offers the ones
that the protocol the player plays through declares.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final, cast

from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, ProtocolRole, ProviderType

from music_assistant.constants import (
    CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
    CONF_PLAYBACK_METHOD,
    CONF_PLAYBACK_QUALITY,
    CONF_PLUGIN_KEY_SPLITTER,
    CONF_PREFERRED_OUTPUT_PROTOCOL,
    CONF_PROTOCOL_KEY_SPLITTER,
    CONF_PUBLISH_IP,
    CONF_RADIO_PLAYBACK_QUALITY,
    FOLLOW_THE_STATION,
    OUTPUT_PROTOCOL_NATIVE,
    SAME_AS_PLAYBACK_QUALITY,
    PlaybackMethod,
    PlaybackQuality,
)
from music_assistant.controllers.config.troubleshoot.ai import (
    AI_CHANGES_HINT,
    AI_CHANGES_STEP_ID,
    AITarget,
    get_ai_engine,
    run_ai_troubleshooter,
)
from music_assistant.controllers.config.troubleshoot.helpers import (
    CONF_GROUP_LEADER_NOTE,
    CONF_PROBLEM,
    DECLARED_FIX_STEP_ID,
    DECLARED_PROBLEM_STEP_ID,
    NOT_LISTED,
    PLAYER_SAVED_STEP_ID,
    PROBLEM_DESCRIBE,
    PROBLEM_NOT_LISTED,
    PROVIDER_ERROR_STATUSES,
    STREAMS_SAVED_STEP_ID,
    caller_has_scope,
    create_declared_fix_entry,
    create_declared_hint,
    create_problem_entry,
    describe_settings,
    finish_with_report,
    first_offered,
    get_declared_changes,
    get_effective_value,
    get_problem_summary,
    get_provider_title,
    offer_changes,
    offer_guidance,
    offers,
    set_target,
)
from music_assistant.helpers.util import get_publish_ip_candidates, is_on_local_subnet
from music_assistant.models.player_protocol import PlaybackQuirk

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from music_assistant_models.config_entries import ConfigValueType, ProviderConfig

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol
    from music_assistant.models.plugin import AIEngine
    from music_assistant.models.setup_flow import SetupSession

PROBLEM_NO_SOUND: Final[str] = "no_sound"
PROBLEM_DROPOUTS: Final[str] = "dropouts"
PROBLEM_PAUSE_BETWEEN_TRACKS: Final[str] = "pause_between_tracks"
PROBLEM_OUTPUT_PROTOCOL: Final[str] = "output_protocol"
# the volume, the track info or the controls of a player do not follow what it does
PROBLEM_NOT_UPDATING: Final[str] = "not_updating"
# the problem of a player that is not found, reported when no provider explains it
PROBLEM_PLAYER_NOT_FOUND: Final[str] = "player_not_found"

CONF_VIA: Final[str] = "troubleshoot_via"
CONF_NO_SOUND_HINT: Final[str] = "troubleshoot_no_sound_hint"
CONF_DROPOUTS_HINT: Final[str] = "troubleshoot_dropouts_hint"
CONF_CONTINUOUS_STREAM_HINT: Final[str] = "troubleshoot_continuous_stream_hint"
CONF_OUTPUT_PROTOCOL_HINT: Final[str] = "troubleshoot_output_protocol_hint"
CONF_PLAYER_PROVIDER: Final[str] = "troubleshoot_player_provider"
CONF_PUBLISH_IP_HINT: Final[str] = "troubleshoot_publish_ip_hint"

# the step that offers the address the player reaches Music Assistant on as the published one
PUBLISH_IP_STEP_ID: Final[str] = "publish_ip"

CONF_DELIVERY_ACTION: Final[str] = "troubleshoot_delivery_action"
CONF_DELIVERY_LEADER_NOTE: Final[str] = "troubleshoot_delivery_leader_note"
CONF_DELIVERY_HINT: Final[str] = "troubleshoot_delivery_hint"
CONF_DELIVERY_OPTIONS: Final[str] = "troubleshoot_delivery_options"
DELIVERY_REPORT: Final[str] = "report"
DELIVERY_TRY: Final[str] = "try"
DELIVERY_RESET: Final[str] = "reset"
# the step that offers to try other playback quirks, called delivery options there, or report
DELIVERY_ACTION_STEP_ID: Final[str] = "report_or_try"
# the step with the playback quirks to try
DELIVERY_OPTIONS_STEP_ID: Final[str] = "delivery_options"
# FINISH steps once the audio is delivered by the quirks to try, or by the declared ones again,
# with nothing saved; the result holds the player_id
DELIVERY_TRIED_STEP_ID: Final[str] = "delivery_options_tried"
DELIVERY_RESET_STEP_ID: Final[str] = "delivery_options_reset"

# the steps that explain what the user can do about a problem no setting fixes, by the problem
GUIDANCE_STEP_IDS: Final = {
    PROBLEM_DROPOUTS: "wifi_checklist",
    PROBLEM_NOT_UPDATING: "reach_music_assistant",
}

# the step that offers the player providers with an error, for a player that is not found
PLAYER_PROVIDERS_STEP_ID: Final[str] = "player_providers"
# the step that explains how to get a player found, before the report
PLAYER_NOT_FOUND_STEP_ID: Final[str] = "player_not_found"

# the playback quality settings, which can be those of the protocol a bridge rides on
QUALITY_SETTING_KEYS: Final = (
    CONF_PLAYBACK_QUALITY,
    CONF_RADIO_PLAYBACK_QUALITY,
    CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
)
# the settings of the protocol a player plays through that the troubleshooter looks at
PLAYBACK_SETTING_KEYS: Final = (*QUALITY_SETTING_KEYS, CONF_PLAYBACK_METHOD)
LOSSLESS_LEVELS: Final = (
    PlaybackQuality.LOSSLESS_UNCOMPRESSED,
    PlaybackQuality.LOSSLESS_COMPRESSED,
)


@dataclass
class _PlaybackSettings:
    """The settings that decide how the protocol a player plays through plays."""

    # protocol: the protocol the player plays through, None while it has none to play through
    protocol: PlayerProtocol | None
    # entries: the entries of those settings in the config of the player, by their bare key
    entries: dict[str, ConfigEntry]
    # output_protocol: the entry of the preferred output protocol of the player, None without one
    output_protocol: ConfigEntry | None = None


async def run_player_troubleshooter(session: SetupSession, player: Player) -> None:
    """
    Run the part of the troubleshooter for a player.

    Finishes with the values to save, by the key of their entry in the config of the player, on
    the step a declared problem hands over on, on the step for guidance that helps, on a step
    for the playback quirks the user tries, or on the report step with the problem and the
    details of the player to report.

    :param session: The session of the flow.
    :param player: The player to troubleshoot.
    """
    mass = session.mass
    set_target(
        session,
        domain=_get_player_domain(player),
        instance_id=player.provider_id,
        player_id=player.player_id,
    )
    protocol = mass.players.get_playback_protocol(player)
    declared = await protocol.get_troubleshoot_problems() if protocol is not None else []
    declared_keys = [key for problem in declared for key in problem.settings]
    settings = await _get_playback_settings(mass, player, protocol, declared_keys)
    publish_ip_change = await _get_publish_ip_change(mass, player)
    engine = await get_ai_engine(mass)
    # the protocol labels the problems it declares; its strings fall back to the common ones
    problem_owner = protocol.translation_owner if protocol is not None else None
    entries: list[ConfigEntry] = []
    if protocol is not None:
        entries.append(
            ConfigEntry(
                key=CONF_VIA,
                type=ConfigEntryType.LABEL,
                translation_params=[protocol.provider.manifest.name],
            )
        )
    entries.append(
        create_problem_entry(
            _get_problems(
                settings,
                [p.id for p in declared],
                describe=engine is not None,
                publish_ip_change=publish_ip_change is not None,
            ),
            problem_owner,
        )
    )
    values = await session.form(entries, step_id="problem")
    problem = str(values[CONF_PROBLEM])
    declared_problem = next((p for p in declared if p.id == problem), None)
    if problem in (PROBLEM_NO_SOUND, PROBLEM_DROPOUTS) and publish_ip_change is not None:
        # no other setting helps while the player can not reach the address it gets
        await _offer_publish_ip_change(session, publish_ip_change)
    elif problem == PROBLEM_NO_SOUND and (changes := _get_no_sound_changes(settings)):
        hint = ConfigEntry(key=CONF_NO_SOUND_HINT, type=ConfigEntryType.LABEL)
        await _offer_player_changes(session, player, changes, PROBLEM_NO_SOUND, hint)
    elif problem == PROBLEM_DROPOUTS and (changes := _get_dropout_changes(settings)):
        hint = ConfigEntry(key=CONF_DROPOUTS_HINT, type=ConfigEntryType.LABEL)
        await _offer_player_changes(session, player, changes, PROBLEM_DROPOUTS, hint)
    elif problem == PROBLEM_PAUSE_BETWEEN_TRACKS and (
        changes := _get_continuous_stream_changes(settings)
    ):
        hint = ConfigEntry(key=CONF_CONTINUOUS_STREAM_HINT, type=ConfigEntryType.LABEL)
        await _offer_player_changes(session, player, changes, PROBLEM_PAUSE_BETWEEN_TRACKS, hint)
    elif problem == PROBLEM_OUTPUT_PROTOCOL and (changes := _get_output_protocol_changes(settings)):
        hint = ConfigEntry(key=CONF_OUTPUT_PROTOCOL_HINT, type=ConfigEntryType.LABEL)
        await _offer_player_changes(session, player, changes, PROBLEM_OUTPUT_PROTOCOL, hint)
    elif (
        declared_problem is not None
        and protocol is not None
        and (changes := get_declared_changes(declared_problem, settings.entries))
    ):
        if declared_problem.handover_step_id is not None:
            fix_entry = create_declared_fix_entry(declared_problem, protocol.translation_owner)
            values = await session.form([fix_entry], step_id=DECLARED_FIX_STEP_ID)
            if values[fix_entry.key] == declared_problem.handover_step_id:
                session.finish_step_id = declared_problem.handover_step_id
                session.finish_translation_owner = protocol.translation_owner
                await session.finish({"player_id": player.player_id})
                return
        await _offer_player_changes(
            session,
            player,
            changes,
            DECLARED_PROBLEM_STEP_ID,
            create_declared_hint(declared_problem, protocol.translation_owner),
        )
    elif problem == PROBLEM_DESCRIBE and engine is not None:
        await _troubleshoot_described(session, player, settings, engine)
    else:
        if (guidance_step_id := GUIDANCE_STEP_IDS.get(problem)) and await offer_guidance(
            session, guidance_step_id
        ):
            return
        if problem == PROBLEM_NOT_LISTED and await _offer_delivery_options(
            session, player, protocol
        ):
            return
        reported_problem = "" if problem == PROBLEM_NOT_LISTED else problem
        await finish_with_report(
            session,
            problem=reported_problem,
            summary=get_problem_summary(mass, reported_problem, problem_owner),
            details=_get_report_details(mass, player, settings),
            domain=_get_player_domain(player),
            player_id=player.player_id,
        )


async def run_player_not_listed(session: SetupSession) -> str | None:
    """
    Run the part of the troubleshooter for a player that is not found.

    Offers the player providers that failed to load, which can keep a player from being found.
    Without one, or when the user picks none of them, it explains how a player gets found and
    finishes on the report step.

    :param session: The session of the flow.
    :return: The player provider the user picked to look into, None when the flow finished.
    """
    mass = session.mass
    failing = await _get_failing_player_providers(mass)
    if failing:
        options = [
            ConfigValueOption(value=conf.instance_id, title=get_provider_title(mass, conf))
            for conf in failing
        ]
        values = await session.form(
            [
                ConfigEntry(
                    key=CONF_PLAYER_PROVIDER,
                    type=ConfigEntryType.STRING,
                    required=True,
                    options=[*options, ConfigValueOption(NOT_LISTED)],
                    expanded_options=True,
                )
            ],
            step_id=PLAYER_PROVIDERS_STEP_ID,
        )
        if (instance_id := str(values[CONF_PLAYER_PROVIDER])) != NOT_LISTED:
            return instance_id
    await session.form([], step_id=PLAYER_NOT_FOUND_STEP_ID)
    player_providers = await mass.config.get_provider_configs(provider_type=ProviderType.PLAYER)
    names = sorted(
        mass.get_provider_manifest(conf.domain).name for conf in player_providers if conf.enabled
    )
    await finish_with_report(
        session,
        problem=PROBLEM_PLAYER_NOT_FOUND,
        summary=get_problem_summary(mass, PROBLEM_PLAYER_NOT_FOUND, None),
        details=f"Player providers: {', '.join(names) or 'none'}",
    )
    return None


async def get_group_leader_values(
    mass: MusicAssistant, player: Player, values: dict[str, ConfigValueType]
) -> tuple[Player, dict[str, ConfigValueType]] | None:
    """
    Return the group leader of a player, with the given playback settings keyed for the leader.

    A player that is synced to a group leader plays the audio the leader fetches for the group,
    so a playback setting of the player takes effect with the leader set the same. The playback
    quality is left out for a player or leader on a bridge that follows another protocol's.

    :param mass: The MusicAssistant instance.
    :param player: The player the settings are for.
    :param values: Playback settings of the player, by the key of their entry in its config.
    :return: The leader and the values for its config; None when the player is not synced to a
        leader that offers any of these settings.
    """
    if not player.synced_to or (leader := mass.players.get_player(player.synced_to)) is None:
        return None
    leader_protocol = mass.players.get_playback_protocol(leader)
    leader_settings = await _get_playback_settings(mass, leader, leader_protocol)
    # each member of such a group is sent its audio in the quality of its own settings
    own_quality = any(
        protocol is not None and protocol.playback_quality_protocol_id != protocol.protocol_id
        for protocol in (mass.players.get_playback_protocol(player), leader_protocol)
    )
    leader_values: dict[str, ConfigValueType] = {}
    for key, value in values.items():
        bare_key = key.rsplit(CONF_PROTOCOL_KEY_SPLITTER, 1)[-1]
        if own_quality and bare_key in QUALITY_SETTING_KEYS:
            continue
        entry = leader_settings.entries.get(bare_key)
        if entry is not None and offers(entry, value):
            leader_values[entry.key] = value
    return (leader, leader_values) if leader_values else None


async def _troubleshoot_described(
    session: SetupSession, player: Player, settings: _PlaybackSettings, engine: AIEngine
) -> None:
    """
    Ask the AI engine about a problem of a player in the user's own words.

    :param session: The session of the flow.
    :param player: The player.
    :param settings: The playback settings of the player.
    :param engine: The AI engine to ask.
    """
    mass = session.mass
    target = await _get_ai_target(mass, player, settings)
    if (outcome := await run_ai_troubleshooter(session, engine, target)) is None:
        return
    if outcome.changes:
        await _offer_player_changes(
            session, player, outcome.changes, AI_CHANGES_STEP_ID, AI_CHANGES_HINT
        )
        return
    await finish_with_report(
        session,
        problem="",
        summary="",
        details=_get_report_details(mass, player, settings),
        domain=_get_player_domain(player),
        player_id=player.player_id,
        description=outcome.description,
        ai_analysis=outcome.analysis,
    )


async def _offer_player_changes(
    session: SetupSession,
    player: Player,
    changes: list[ConfigEntry],
    step_id: str,
    hint: ConfigEntry,
) -> None:
    """
    Offer changes of the settings of a player, noting the group leader that gets them too.

    :param session: The session of the flow.
    :param player: The player the settings are for.
    :param changes: The entries of the settings, with the proposed values.
    :param step_id: The id of the form step.
    :param hint: The label that explains the change.
    """
    notes: list[ConfigEntry] = []
    proposed = {entry.key: entry.value for entry in changes}
    if (leader_values := await get_group_leader_values(session.mass, player, proposed)) is not None:
        leader, _ = leader_values
        notes.append(
            ConfigEntry(
                key=CONF_GROUP_LEADER_NOTE,
                type=ConfigEntryType.LABEL,
                translation_params=[leader.name],
            )
        )
    await offer_changes(
        session,
        changes,
        step_id=step_id,
        hint=hint,
        finish_step_id=PLAYER_SAVED_STEP_ID,
        notes=notes,
    )


async def _offer_delivery_options(
    session: SetupSession, player: Player, protocol: PlayerProtocol | None
) -> bool:
    """
    Offer to try other playback quirks on a player, before its problem is reported.

    A player that does not fetch its audio over HTTP has none to try, and is asked nothing. One
    that is synced to a leader is pointed to that leader, which fetches the audio of the group.

    :param session: The session of the flow.
    :param player: The player.
    :param protocol: The protocol the player plays through.
    :return: Whether the flow finished; False when the user goes on to report the problem.
    """
    # the streams of a group that Music Assistant forms go by the quirks of its members
    if (
        protocol is None
        or not protocol.uses_http_streaming
        or protocol.role == ProtocolRole.VIRTUAL
    ):
        return False
    players = session.mass.players
    entries: list[ConfigEntry] = []
    actions = [DELIVERY_REPORT]
    if (leader := _get_group_leader(session.mass, player)) is None:
        actions.append(DELIVERY_TRY)
    else:
        entries.append(
            ConfigEntry(
                key=CONF_DELIVERY_LEADER_NOTE,
                type=ConfigEntryType.LABEL,
                translation_params=[leader.name],
            )
        )
    if players.get_playback_quirks_override(protocol.protocol_id) is not None:
        actions.append(DELIVERY_RESET)
    entries.append(
        ConfigEntry(
            key=CONF_DELIVERY_ACTION,
            type=ConfigEntryType.STRING,
            required=True,
            options=[ConfigValueOption(action) for action in actions],
            expanded_options=True,
        )
    )
    values = await session.form(entries, step_id=DELIVERY_ACTION_STEP_ID)
    if (action := values[CONF_DELIVERY_ACTION]) == DELIVERY_REPORT:
        return False
    declared = protocol.declared_playback_quirks
    quirks = declared
    if action == DELIVERY_TRY:
        applicable = protocol.applicable_playback_quirks
        choices = [quirk for quirk in PlaybackQuirk if quirk in applicable]
        values = await session.form(
            [
                ConfigEntry(key=CONF_DELIVERY_HINT, type=ConfigEntryType.LABEL),
                ConfigEntry(
                    key=CONF_DELIVERY_OPTIONS,
                    type=ConfigEntryType.STRING,
                    multi_value=True,
                    # a client puts the default back when the last option is taken out, so an
                    # empty one is what lets the user take out the only quirk of a player
                    default_value=[],
                    value=[quirk.value for quirk in choices if quirk in protocol.playback_quirks],
                    required=False,
                    options=[ConfigValueOption(quirk.value) for quirk in choices],
                ),
            ],
            step_id=DELIVERY_OPTIONS_STEP_ID,
            last_step=True,
        )
        quirks = {
            PlaybackQuirk(value) for value in cast("list[str]", values[CONF_DELIVERY_OPTIONS])
        }
    await players.override_playback_quirks(protocol, quirks)
    session.finish_step_id = (
        DELIVERY_RESET_STEP_ID if quirks == declared else DELIVERY_TRIED_STEP_ID
    )
    await session.finish({"player_id": player.player_id})
    return True


async def _get_publish_ip_change(mass: MusicAssistant, player: Player) -> ConfigEntry | None:
    """Return the Published IP address entry set to the address the player reaches us on, or None."""
    if not (player_ip := player.device_info.ip_address) or not caller_has_scope(
        Scope.CONFIG_CORE_WRITE
    ):
        return None
    publish_ip = mass.streams.publish_ip
    source_ip = await mass.streams.get_source_ip(player_ip)
    if (
        not source_ip
        or source_ip == publish_ip
        # an address of the other IP family would no longer reach the players of this one
        or (":" in source_ip) != (":" in publish_ip)
        # not the address of a container, VM or VPN interface
        or source_ip not in await get_publish_ip_candidates(include_ipv6=True)
        # a player on another network reaches this host through a router or NAT, such as a
        # container on a bridged network, where the published address may be right
        or not await is_on_local_subnet(source_ip, player_ip)
        # the player reaches the published address on its own network already
        or await is_on_local_subnet(publish_ip, player_ip)
    ):
        return None
    for other in mass.players.iter_players():
        other_ip = other.device_info.ip_address
        if other is player or not other_ip:
            continue
        # a player on the network of the published address would no longer reach it
        if await is_on_local_subnet(publish_ip, other_ip) and not await is_on_local_subnet(
            source_ip, other_ip
        ):
            return None
    config = await mass.config.get_core_config(mass.streams.domain)
    return replace(config.values[CONF_PUBLISH_IP], value=source_ip)


async def _offer_publish_ip_change(session: SetupSession, change: ConfigEntry) -> None:
    """Offer the address the player reaches this host on as the Published IP address."""
    hint = ConfigEntry(
        key=CONF_PUBLISH_IP_HINT,
        type=ConfigEntryType.LABEL,
        translation_params=[session.mass.streams.publish_ip, str(change.value)],
    )
    await offer_changes(
        session,
        [change],
        step_id=PUBLISH_IP_STEP_ID,
        hint=hint,
        finish_step_id=STREAMS_SAVED_STEP_ID,
    )


async def _get_playback_settings(
    mass: MusicAssistant,
    player: Player,
    protocol: PlayerProtocol | None,
    extra_keys: Iterable[str] = (),
) -> _PlaybackSettings:
    """
    Return the settings of the protocol a player plays through.

    The playback quality settings are those of the protocol that decides its quality.

    :param mass: The MusicAssistant instance.
    :param player: The player.
    :param protocol: The protocol the player plays through.
    :param extra_keys: The bare keys of other settings of that protocol to include.
    """
    if protocol is None:
        return _PlaybackSettings(protocol=None, entries={})
    config = await mass.config.get_player_config(player.player_id)
    own_protocol_id = player.own_protocol.protocol_id if player.own_protocol else None
    entries: dict[str, ConfigEntry] = {}
    for key in (*PLAYBACK_SETTING_KEYS, *extra_keys):
        protocol_id = (
            protocol.playback_quality_protocol_id
            if key in QUALITY_SETTING_KEYS
            else protocol.protocol_id
        )
        # the settings of its own protocol are the unprefixed ones in the config of the player
        prefix = (
            "" if protocol_id == own_protocol_id else f"{protocol_id}{CONF_PROTOCOL_KEY_SPLITTER}"
        )
        if (entry := config.values.get(f"{prefix}{key}")) is not None:
            entries[key] = entry
    return _PlaybackSettings(
        protocol=protocol,
        entries=entries,
        output_protocol=config.values.get(CONF_PREFERRED_OUTPUT_PROTOCOL),
    )


def _get_problems(
    settings: _PlaybackSettings, declared: list[str], describe: bool, publish_ip_change: bool
) -> list[str]:
    """
    Return the problems that apply to a player, in the order to offer them.

    :param settings: The playback settings of the player.
    :param declared: The ids of the problems the protocol it plays through declares.
    :param describe: Whether to offer to describe the problem to an AI engine.
    :param publish_ip_change: Whether the Published IP address is offered for the player.
    """
    problems = [PROBLEM_NO_SOUND] if publish_ip_change or _get_no_sound_changes(settings) else []
    problems.append(PROBLEM_DROPOUTS)
    # a protocol that offers no other method than the continuous stream plays the queue as one
    # stream already
    playback_method = settings.entries.get(CONF_PLAYBACK_METHOD)
    if playback_method is not None and any(
        not option.disabled and option.value != PlaybackMethod.CONTINUOUS
        for option in playback_method.options
    ):
        problems.append(PROBLEM_PAUSE_BETWEEN_TRACKS)
    problems.extend(problem for problem in declared if problem not in problems)
    if _get_output_protocol_changes(settings):
        problems.append(PROBLEM_OUTPUT_PROTOCOL)
    problems.append(PROBLEM_NOT_UPDATING)
    if describe:
        problems.append(PROBLEM_DESCRIBE)
    problems.append(PROBLEM_NOT_LISTED)
    return problems


def _get_no_sound_changes(settings: _PlaybackSettings) -> list[ConfigEntry]:
    """
    Return the playback quality entries, set to the next level down that the player can play.

    Radio and live sources on the level in effect, or a higher one, are set to follow it. Empty
    when the player has no lower level to go to.

    :param settings: The playback settings of the player.
    """
    quality = settings.entries.get(CONF_PLAYBACK_QUALITY)
    if quality is None:
        return []
    # PlaybackQuality lists the levels from high to low
    levels = list(PlaybackQuality)
    below_in_effect = levels.index(PlaybackQuality(str(get_effective_value(quality)))) + 1
    next_level = first_offered(quality, *(level.value for level in levels[below_in_effect:]))
    if next_level is None:
        return []
    return [
        replace(quality, value=next_level),
        *_get_radio_and_live_changes(settings, levels[:below_in_effect], next_level),
    ]


def _get_dropout_changes(settings: _PlaybackSettings) -> list[ConfigEntry]:
    """
    Return the playback quality entries, set to the values that make the player play compressed.

    Empty when everything plays compressed already, or the player has no compressed level to go
    to.

    :param settings: The playback settings of the player.
    """
    quality = settings.entries.get(CONF_PLAYBACK_QUALITY)
    compressed = PlaybackQuality.COMPRESSED.value
    if quality is None or not offers(quality, compressed):
        return []
    changes: list[ConfigEntry] = []
    if get_effective_value(quality) != compressed:
        changes.append(replace(quality, value=compressed))
    # radio and live sources follow the playback quality, unless they are set to a lossless
    # level of their own (or default to one)
    changes.extend(_get_radio_and_live_changes(settings, LOSSLESS_LEVELS, compressed))
    return changes


def _get_radio_and_live_changes(
    settings: _PlaybackSettings, levels: Collection[PlaybackQuality], level: ConfigValueType
) -> list[ConfigEntry]:
    """
    Return the radio and live source entries on one of the levels, set to follow playback quality.

    :param settings: The playback settings of the player.
    :param levels: The playback quality levels to move radio and live sources off.
    :param level: The level live sources take when they cannot follow the playback quality.
    """
    changes: list[ConfigEntry] = []
    radio = settings.entries.get(CONF_RADIO_PLAYBACK_QUALITY)
    if radio is not None and get_effective_value(radio) in levels:
        changes.append(replace(radio, value=FOLLOW_THE_STATION))
    live = settings.entries.get(CONF_LIVE_SOURCE_PLAYBACK_QUALITY)
    if (
        live is not None
        and get_effective_value(live) in levels
        and (live_value := first_offered(live, SAME_AS_PLAYBACK_QUALITY, level)) is not None
    ):
        changes.append(replace(live, value=live_value))
    return changes


def _get_continuous_stream_changes(settings: _PlaybackSettings) -> list[ConfigEntry]:
    """
    Return the playback method entry set to the continuous stream.

    Empty when the player plays a continuous stream already, or cannot play one.

    :param settings: The playback settings of the player.
    """
    playback_method = settings.entries.get(CONF_PLAYBACK_METHOD)
    continuous = PlaybackMethod.CONTINUOUS.value
    if (
        playback_method is None
        or not offers(playback_method, continuous)
        or get_effective_value(playback_method) == continuous
    ):
        return []
    return [replace(playback_method, value=continuous)]


def _get_output_protocol_changes(settings: _PlaybackSettings) -> list[ConfigEntry]:
    """
    Return the preferred output protocol entry, set to another protocol the player can play through.

    That is the first one in the order the player prefers its protocols. Empty when the player has
    no other protocol to play through.

    :param settings: The playback settings of the player.
    """
    entry, protocol = settings.output_protocol, settings.protocol
    if entry is None or protocol is None or protocol.player is None:
        return []
    # the protocol the player plays through is offered by its id, or as native for its own
    in_use = (
        OUTPUT_PROTOCOL_NATIVE if protocol is protocol.player.own_protocol else protocol.protocol_id
    )
    other = next(
        (
            option.value
            for option in entry.options
            if not option.disabled and option.value not in (in_use, "auto")
        ),
        None,
    )
    return [] if other is None else [replace(entry, value=other)]


def _get_report_details(mass: MusicAssistant, player: Player, settings: _PlaybackSettings) -> str:
    """
    Return the details of a player for a problem report, in plain English.

    Names the device by its make and model, never by the name of the player, which can be
    personal.

    :param mass: The MusicAssistant instance.
    :param player: The player.
    :param settings: The playback settings of the player.
    """
    lines = _get_device_lines(player, settings.protocol)
    lines.extend(_get_playback_quirks_lines(mass, player, settings.protocol))
    lines.extend(describe_settings(mass, list(settings.entries.values())))
    return "\n".join(lines)


async def _get_ai_target(
    mass: MusicAssistant, player: Player, playback_settings: _PlaybackSettings
) -> AITarget:
    """
    Return what an AI engine gets to see of a player: its device, state and settings.

    The settings are its own and those of the protocol it plays through, by their bare key, with
    the playback quality settings that decide what that protocol is sent; the errors are those of
    the provider of that protocol.

    :param mass: The MusicAssistant instance.
    :param player: The player.
    :param playback_settings: The playback settings of the player.
    """
    protocol = playback_settings.protocol
    config = await mass.config.get_player_config(player.player_id)
    # the settings of the player and its own protocol have no prefix in its config, and those
    # of another protocol a prefix that holds the id of the device
    settings = {
        key: entry
        for key, entry in config.values.items()
        if CONF_PROTOCOL_KEY_SPLITTER not in key and CONF_PLUGIN_KEY_SPLITTER not in key
    }
    if protocol is not None and protocol is not player.own_protocol:
        # they take the place of the settings of its own protocol with the same key
        prefix = f"{protocol.protocol_id}{CONF_PROTOCOL_KEY_SPLITTER}"
        settings |= {
            key.removeprefix(prefix): entry
            for key, entry in config.values.items()
            if key.startswith(prefix)
        }
    # a bridge can follow the quality of the protocol it rides on
    settings |= {
        key: entry
        for key, entry in playback_settings.entries.items()
        if key in QUALITY_SETTING_KEYS
    }
    details = [
        "It is about a player.",
        *_get_device_lines(player, protocol),
        f"Available: {'yes' if player.available else 'no'}",
        f"Playback state: {player.playback_state.value}",
    ]
    if player.synced_to:
        details.append("It is synced to another player, which leads the group.")
    elif len(player.group_members) > 1:
        details.append(f"It leads a group of {len(player.group_members)} players.")
    provider = protocol.provider if protocol is not None else mass.get_provider(player.provider_id)
    return AITarget(
        details=details,
        settings=settings,
        logger_names=(provider.logger.name,) if provider is not None else (),
    )


def _get_device_lines(player: Player, protocol: PlayerProtocol | None) -> list[str]:
    """
    Return the device of a player and the protocol it plays through, in plain English.

    Names the device by its make and model, never by the name of the player, which can be
    personal.

    :param player: The player.
    :param protocol: The protocol the player plays through.
    """
    device_info = player.device_info
    lines = [f"Device: {device_info.manufacturer} {device_info.model}"]
    if protocol is not None:
        lines.append(f"Plays through: {protocol.provider.manifest.name}")
    return lines


def _get_playback_quirks_lines(
    mass: MusicAssistant, player: Player, protocol: PlayerProtocol | None
) -> list[str]:
    """
    Return the playback quirks the user tries against the declared ones, in plain English.

    Includes those of the group leader the player is synced to, unless they say the same. Empty
    while the declared ones count.

    :param mass: The MusicAssistant instance.
    :param player: The player.
    :param protocol: The protocol the player plays through.
    """
    changes = _get_tried_quirks(protocol)
    lines = [f"Delivery options switched {state} to try: {quirks}" for state, quirks in changes]
    if (leader := _get_group_leader(mass, player)) is not None:
        leader_changes = _get_tried_quirks(mass.players.get_playback_protocol(leader))
        if leader_changes != changes:
            lines.extend(
                f"Delivery options switched {state} to try on the group leader: {quirks}"
                for state, quirks in leader_changes
            )
    return lines


def _get_tried_quirks(protocol: PlayerProtocol | None) -> list[tuple[str, str]]:
    """
    Return the playback quirks the user switched on and off to try on a protocol.

    :param protocol: The protocol a player plays through.
    :return: "on" or "off" with the quirks, for each that has any.
    """
    if protocol is None:
        return []
    declared, tried = protocol.declared_playback_quirks, protocol.playback_quirks
    return [
        (state, ", ".join(sorted(quirk.value for quirk in quirks)))
        for state, quirks in (("on", tried - declared), ("off", declared - tried))
        if quirks
    ]


def _get_group_leader(mass: MusicAssistant, player: Player) -> Player | None:
    """
    Return the leader a player is synced to, None when it is not synced.

    :param mass: The MusicAssistant instance.
    :param player: The player.
    """
    return mass.players.get_player(player.synced_to) if player.synced_to else None


async def _get_failing_player_providers(mass: MusicAssistant) -> list[ProviderConfig]:
    """
    Return the player providers that failed to load, which the caller may manage.

    :param mass: The MusicAssistant instance.
    """
    return [
        conf
        for conf in await mass.config.get_provider_configs(provider_type=ProviderType.PLAYER)
        if conf.status in PROVIDER_ERROR_STATUSES
        and mass.config.can_manage_provider(conf.instance_id)
    ]


def _get_player_domain(player: Player) -> str:
    """
    Return the domain of the provider of a player.

    :param player: The player.
    """
    return player.provider_id.split("--", maxsplit=1)[0]
