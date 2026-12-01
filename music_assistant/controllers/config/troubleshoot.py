"""
Troubleshooter for the playback problems of a player.

A setup flow that asks what the user notices on a player and offers the change of its settings
that helps with that, which the flow engine saves when the flow finishes. When there is nothing
left to change, the flow ends in a report of the problem instead: the FINISH step
``REPORT_STEP_ID``, whose result holds what the client needs to file it.

The settings it looks at are those of the protocol the player plays through, as the config of
the player holds them.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import PlayerCommandFailed

from music_assistant.constants import (
    CONF_FLOW_MODE,
    CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
    CONF_PLAYBACK_QUALITY,
    CONF_PROTOCOL_KEY_SPLITTER,
    CONF_RADIO_PLAYBACK_QUALITY,
    FOLLOW_THE_STATION,
    SAME_AS_PLAYBACK_QUALITY,
    PlaybackQuality,
)

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol
    from music_assistant.models.setup_flow import SetupSession

# FINISH step that hands the client a report of the problem, with nothing saved; its result
# holds the player_id, the problem (empty when not listed), its summary and the details of the
# player, both in English
REPORT_STEP_ID: Final[str] = "report_issue"
# FINISH step once the chosen settings are saved
SAVED_STEP_ID: Final[str] = "saved"

PROBLEM_DROPOUTS: Final[str] = "dropouts"
PROBLEM_PAUSE_BETWEEN_TRACKS: Final[str] = "pause_between_tracks"
PROBLEM_NOT_LISTED: Final[str] = "not_listed"

CONF_PROBLEM: Final[str] = "troubleshoot_problem"
CONF_DROPOUTS_HINT: Final[str] = "troubleshoot_dropouts_hint"
CONF_FLOW_MODE_HINT: Final[str] = "troubleshoot_flow_mode_hint"
CONF_GROUP_LEADER_NOTE: Final[str] = "troubleshoot_group_leader_note"

# the settings of the protocol a player plays through that the troubleshooter looks at
PLAYBACK_SETTING_KEYS: Final = (
    CONF_PLAYBACK_QUALITY,
    CONF_RADIO_PLAYBACK_QUALITY,
    CONF_LIVE_SOURCE_PLAYBACK_QUALITY,
    CONF_FLOW_MODE,
)
LOSSLESS_LEVELS: Final = (
    PlaybackQuality.LOSSLESS_UNCOMPRESSED,
    PlaybackQuality.LOSSLESS_COMPRESSED,
)


@dataclass
class _PlaybackSettings:
    """The settings of the protocol a player plays through."""

    # protocol: the protocol the player plays through, None while it has none to play through
    protocol: PlayerProtocol | None
    # entries: the entries of those settings in the config of the player, by their bare key
    entries: dict[str, ConfigEntry]


async def run_player_troubleshooter(player: Player, session: SetupSession) -> None:
    """
    Run the troubleshooter of a player as the coroutine of a flow.

    Finishes with the values to save, by the key of their entry in the config of the player, or
    on the ``REPORT_STEP_ID`` step with the problem and the details of the player to report.

    :param player: The player to troubleshoot.
    :param session: The session of the flow.
    """
    settings = await _get_playback_settings(session.mass, player)
    values = await session.form([_create_problem_entry(settings)], step_id="problem")
    problem = str(values[CONF_PROBLEM])
    if problem == PROBLEM_DROPOUTS and (changes := _get_dropout_changes(settings)):
        await _offer_changes(session, player, changes, PROBLEM_DROPOUTS, CONF_DROPOUTS_HINT)
    elif problem == PROBLEM_PAUSE_BETWEEN_TRACKS and (changes := _get_flow_mode_changes(settings)):
        await _offer_changes(
            session, player, changes, PROBLEM_PAUSE_BETWEEN_TRACKS, CONF_FLOW_MODE_HINT
        )
    else:
        reported_problem = "" if problem == PROBLEM_NOT_LISTED else problem
        session.finish_step_id = REPORT_STEP_ID
        await session.finish(
            {
                "problem": reported_problem,
                "summary": _get_report_summary(session.mass, reported_problem),
                "details": _get_report_details(session.mass, player, settings),
            }
        )


async def get_group_leader_values(
    mass: MusicAssistant, player: Player, values: dict[str, ConfigValueType]
) -> tuple[Player, dict[str, ConfigValueType]] | None:
    """
    Return the group leader of a player, with the given playback settings keyed for the leader.

    A player that is synced to a group leader plays the audio the leader fetches for the group,
    so a playback setting of the player takes effect with the leader set the same.

    :param mass: The MusicAssistant instance.
    :param player: The player the settings are for.
    :param values: Playback settings of the player, by the key of their entry in its config.
    :return: The leader and the values for its config; None when the player is not synced to a
        leader that offers any of these settings.
    """
    if not player.synced_to or (leader := mass.players.get_player(player.synced_to)) is None:
        return None
    leader_settings = await _get_playback_settings(mass, leader)
    leader_values: dict[str, ConfigValueType] = {}
    for key, value in values.items():
        entry = leader_settings.entries.get(key.rsplit(CONF_PROTOCOL_KEY_SPLITTER, 1)[-1])
        if entry is not None and _offers(entry, value):
            leader_values[entry.key] = value
    return (leader, leader_values) if leader_values else None


async def _offer_changes(
    session: SetupSession,
    player: Player,
    changes: list[ConfigEntry],
    step_id: str,
    hint_key: str,
) -> None:
    """
    Show the settings that help, set to the proposed values, and finish with what is submitted.

    :param session: The session of the flow.
    :param player: The player the settings are for.
    :param changes: The entries of the settings, with the proposed values.
    :param step_id: The id of the form step.
    :param hint_key: The key of the label that explains the change.
    """
    entries = [
        ConfigEntry(key=hint_key, type=ConfigEntryType.LABEL),
        # what these depend on in the settings, such as the switch of their protocol, is not
        # on this form; required, as clearing one would reset it to its default instead
        *(
            replace(
                entry,
                depends_on=None,
                depends_on_value=None,
                depends_on_value_not=None,
                advanced=False,
                required=True,
            )
            for entry in changes
        ),
    ]
    proposed = {entry.key: entry.value for entry in changes}
    if (leader_values := await get_group_leader_values(session.mass, player, proposed)) is not None:
        leader, _ = leader_values
        entries.append(
            ConfigEntry(
                key=CONF_GROUP_LEADER_NOTE,
                type=ConfigEntryType.LABEL,
                translation_params=[leader.name],
            )
        )
    values = await session.form(entries, step_id=step_id, last_step=True)
    session.finish_step_id = SAVED_STEP_ID
    await session.finish(values)


async def _get_playback_settings(mass: MusicAssistant, player: Player) -> _PlaybackSettings:
    """
    Return the settings of the protocol a player plays through.

    :param mass: The MusicAssistant instance.
    :param player: The player.
    """
    protocol = _get_playback_protocol(mass, player)
    if protocol is None:
        return _PlaybackSettings(protocol=None, entries={})
    # the settings of its own protocol are the unprefixed ones in the config of the player
    prefix = (
        ""
        if protocol is player.own_protocol
        else f"{protocol.protocol_id}{CONF_PROTOCOL_KEY_SPLITTER}"
    )
    config = await mass.config.get_player_config(player.player_id)
    return _PlaybackSettings(
        protocol=protocol,
        entries={
            key: config.values[f"{prefix}{key}"]
            for key in PLAYBACK_SETTING_KEYS
            if f"{prefix}{key}" in config.values
        },
    )


def _get_playback_protocol(mass: MusicAssistant, player: Player) -> PlayerProtocol | None:
    """
    Return the protocol a player plays through: the one it plays on, else the one it would pick.

    :param mass: The MusicAssistant instance.
    :param player: The player.
    """
    if player.active_output_protocol:
        return player.resolve_output_protocol()
    try:
        protocol, _ = mass.players._select_best_output_protocol(player)
    except PlayerCommandFailed:
        # nothing can be played to right now, such as while the device is away
        return player.resolve_output_protocol()
    return protocol


def _create_problem_entry(settings: _PlaybackSettings) -> ConfigEntry:
    """
    Return the entry that asks which problem the user notices, with the problems that apply.

    :param settings: The playback settings of the player.
    """
    problems = [PROBLEM_DROPOUTS]
    # a protocol without the setting plays the queue as one stream already
    if CONF_FLOW_MODE in settings.entries:
        problems.append(PROBLEM_PAUSE_BETWEEN_TRACKS)
    problems.append(PROBLEM_NOT_LISTED)
    return ConfigEntry(
        key=CONF_PROBLEM,
        type=ConfigEntryType.STRING,
        required=True,
        options=[ConfigValueOption(problem) for problem in problems],
        expanded_options=True,
    )


def _get_dropout_changes(settings: _PlaybackSettings) -> list[ConfigEntry]:
    """
    Return the playback quality entries, set to the values that make the player play compressed.

    Empty when everything plays compressed already, or the player has no compressed level to go
    to.

    :param settings: The playback settings of the player.
    """
    quality = settings.entries.get(CONF_PLAYBACK_QUALITY)
    compressed = PlaybackQuality.COMPRESSED.value
    if quality is None or not _offers(quality, compressed):
        return []
    changes: list[ConfigEntry] = []
    if _get_effective_value(quality) != compressed:
        changes.append(replace(quality, value=compressed))
    # radio and live sources follow the playback quality, unless they are set to a lossless
    # level of their own (or default to one)
    radio = settings.entries.get(CONF_RADIO_PLAYBACK_QUALITY)
    if radio is not None and _get_effective_value(radio) in LOSSLESS_LEVELS:
        changes.append(replace(radio, value=FOLLOW_THE_STATION))
    live = settings.entries.get(CONF_LIVE_SOURCE_PLAYBACK_QUALITY)
    if (
        live is not None
        and _get_effective_value(live) in LOSSLESS_LEVELS
        and (live_value := _first_offered(live, SAME_AS_PLAYBACK_QUALITY, compressed)) is not None
    ):
        changes.append(replace(live, value=live_value))
    return changes


def _get_flow_mode_changes(settings: _PlaybackSettings) -> list[ConfigEntry]:
    """
    Return the flow mode entry switched on; empty when it is on already or the player has none.

    :param settings: The playback settings of the player.
    """
    flow_mode = settings.entries.get(CONF_FLOW_MODE)
    if flow_mode is None or flow_mode.value:
        return []
    return [replace(flow_mode, value=True)]


def _get_report_summary(mass: MusicAssistant, problem: str) -> str:
    """
    Return the problem as one line of plain English for a problem report; empty without one.

    :param mass: The MusicAssistant instance.
    :param problem: The problem the user picked, empty when it is not listed.
    """
    if not problem:
        return ""
    key = f"config_entries.{CONF_PROBLEM}.options.{problem}"
    return mass.translations.get_translation(key, owner=mass.players.translation_owner) or problem


def _get_report_details(mass: MusicAssistant, player: Player, settings: _PlaybackSettings) -> str:
    """
    Return the details of a player for a problem report, in plain English.

    Names the device by its make and model, never by the name of the player, which can be
    personal.

    :param mass: The MusicAssistant instance.
    :param player: The player.
    :param settings: The playback settings of the player.
    """
    device_info = player.device_info
    lines = [f"Device: {device_info.manufacturer} {device_info.model}"]
    if settings.protocol is not None:
        lines.append(f"Plays through: {settings.protocol.provider.manifest.name}")
    for entry in settings.entries.values():
        if entry.type == ConfigEntryType.BOOLEAN:
            value = "on" if entry.value else "off"
        else:
            value = _get_english_text(mass, entry, f"options.{entry.value}") or str(entry.value)
        label = _get_english_text(mass, entry, "label") or entry.translation_key or entry.key
        lines.append(f"{label}: {value}")
    return "\n".join(lines)


def _get_english_text(mass: MusicAssistant, entry: ConfigEntry, path: str) -> str | None:
    """
    Return an English text of a config entry, such as its label or the title of an option.

    :param mass: The MusicAssistant instance.
    :param entry: The config entry.
    :param path: The path of the text under the strings of the entry, such as ``label``.
    """
    key = f"config_entries.{entry.translation_key or entry.key}.{path}"
    return mass.translations.get_translation(key, owner=entry.translation_owner)


def _get_effective_value(entry: ConfigEntry) -> ConfigValueType:
    """
    Return the value a config entry takes effect with: one it does not offer falls back to its default.

    :param entry: The config entry.
    """
    return entry.value if _offers(entry, entry.value) else entry.default_value


def _first_offered(entry: ConfigEntry, *values: ConfigValueType) -> ConfigValueType:
    """
    Return the first of the given values a config entry offers, None when it offers none of them.

    :param entry: The config entry.
    :param values: The values, in order of preference.
    """
    return next((value for value in values if _offers(entry, value)), None)


def _offers(entry: ConfigEntry, value: ConfigValueType) -> bool:
    """
    Return whether a config entry can be set to a value: an option of it that is not disabled.

    An entry without options takes any value.

    :param entry: The config entry.
    :param value: The value.
    """
    return not entry.options or any(
        option.value == value and not option.disabled for option in entry.options
    )
