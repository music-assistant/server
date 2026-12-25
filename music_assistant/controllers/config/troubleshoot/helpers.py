"""The steps, texts and report that the parts of the troubleshooter share."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Final

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType, ProviderStatus

if TYPE_CHECKING:
    from music_assistant_models.auth import Scope
    from music_assistant_models.config_entries import ConfigValueType, ProviderConfig

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.setup_flow import SetupSession
    from music_assistant.models.troubleshoot import TroubleshootProblem

# the namespace the steps of the troubleshooter and its own entries resolve their strings under
TRANSLATION_OWNER: Final[str] = "core.config"

# FINISH step that hands the client a report of the problem, with nothing saved; its result
# holds the player_id, the domain and instance_id of the provider, the problem (empty when not
# listed), its summary and the details, the last two in English, the description of the
# problem in the user's own words and the analysis of an AI engine
REPORT_STEP_ID: Final[str] = "report_issue"
# FINISH step once the chosen settings of a player are saved; its result holds the player_id
PLAYER_SAVED_STEP_ID: Final[str] = "saved"
# FINISH step once the chosen settings of a provider are saved; its result holds the instance_id
PROVIDER_SAVED_STEP_ID: Final[str] = "provider_saved"
# FINISH step once the chosen settings of the stream server are saved; its result holds the
# player_id
STREAMS_SAVED_STEP_ID: Final[str] = "streams_saved"
# FINISH step once the user says the guidance of a guidance step helps, with nothing saved
GUIDANCE_HELPED_STEP_ID: Final[str] = "helped"

PROBLEM_NOT_LISTED: Final[str] = "not_listed"
# the problem the user describes in their own words, to ask an AI engine about
PROBLEM_DESCRIBE: Final[str] = "describe"
# the option of a pick step for a target that is not among the options
NOT_LISTED: Final[str] = "not_listed"

CONF_PROBLEM: Final[str] = "troubleshoot_problem"
CONF_GROUP_LEADER_NOTE: Final[str] = "troubleshoot_group_leader_note"
CONF_GUIDANCE_ACTION: Final[str] = "troubleshoot_guidance_action"
GUIDANCE_DONE: Final[str] = "done"
GUIDANCE_REPORT: Final[str] = "report"
# the step that offers the settings of a problem a provider or player protocol declares
DECLARED_PROBLEM_STEP_ID: Final[str] = "change_settings"
# the step that asks how to fix a declared problem with a hand-over: on the FINISH step it
# declares, whose result holds the player_id, or with its settings
DECLARED_FIX_STEP_ID: Final[str] = "choose_fix"

# the statuses of a provider that failed to load
PROVIDER_ERROR_STATUSES: Final = (
    ProviderStatus.ERROR,
    ProviderStatus.AUTH_REQUIRED,
    ProviderStatus.INCOMPATIBLE,
)


def caller_has_scope(scope: Scope) -> bool:
    """
    Return whether the calling user holds a scope; an internal caller holds every scope.

    :param scope: The scope.
    """
    # imported here: the webserver helpers pull in the full auth stack,
    # which must not be imported with the config controller at startup
    from music_assistant.controllers.webserver.helpers.auth_middleware import (  # noqa: PLC0415
        get_current_user,
        has_scope,
    )

    user = get_current_user()
    return user is None or has_scope(user, scope)


def set_target(
    session: SetupSession,
    *,
    domain: str,
    instance_id: str | None = None,
    player_id: str | None = None,
) -> None:
    """
    Point the context of the flow at what is troubleshot, once it is known.

    :param session: The session of the flow.
    :param domain: The domain of the provider of the target.
    :param instance_id: The provider instance that is troubleshot.
    :param player_id: The player that is troubleshot.
    """
    session.context = replace(
        session.context, domain=domain, instance_id=instance_id, player_id=player_id
    )


def create_problem_entry(problems: list[str], translation_owner: str | None) -> ConfigEntry:
    """
    Return the entry that asks which problem the user notices, picked by its card.

    :param problems: The ids of the problems to offer, in order.
    :param translation_owner: The namespace whose strings label the problems: that of the
        provider that declares some of them, whose strings fall back to the common ones.
    """
    return ConfigEntry(
        key=CONF_PROBLEM,
        type=ConfigEntryType.STRING,
        required=True,
        options=[ConfigValueOption(problem) for problem in problems],
        expanded_options=True,
        translation_owner=translation_owner,
    )


def get_declared_changes(
    problem: TroubleshootProblem, entries: dict[str, ConfigEntry]
) -> list[ConfigEntry]:
    """
    Return the entries of the settings of a declared problem that are left to offer.

    An entry with a proposed value is set to it, and left out while that value is in effect
    already; an entry the user sets keeps its current value. A setting without an entry is
    left out.

    :param problem: The declared problem.
    :param entries: The entries of the settings of the target, by their bare key.
    """
    changes: list[ConfigEntry] = []
    for key, proposed in problem.settings.items():
        if (entry := entries.get(key)) is None:
            continue
        if proposed is None:
            changes.append(entry)
        elif get_effective_value(entry) != proposed and offers(entry, proposed):
            changes.append(replace(entry, value=proposed))
    return changes


def create_declared_hint(problem: TroubleshootProblem, translation_owner: str) -> ConfigEntry:
    """
    Return the label that explains the settings of a declared problem.

    :param problem: The declared problem.
    :param translation_owner: The namespace of the provider that declares it.
    """
    return ConfigEntry(
        key=f"troubleshoot_{problem.id}",
        type=ConfigEntryType.LABEL,
        translation_owner=translation_owner,
    )


def create_declared_fix_entry(problem: TroubleshootProblem, translation_owner: str) -> ConfigEntry:
    """
    Return the entry that asks how to fix a declared problem with a hand-over, picked by its card.

    :param problem: The declared problem, which has a hand-over.
    :param translation_owner: The namespace of the provider that declares it.
    """
    return ConfigEntry(
        key=f"troubleshoot_{problem.id}_fix",
        type=ConfigEntryType.STRING,
        required=True,
        options=[
            ConfigValueOption(str(problem.handover_step_id)),
            ConfigValueOption(DECLARED_PROBLEM_STEP_ID),
        ],
        expanded_options=True,
        translation_owner=translation_owner,
    )


async def offer_changes(
    session: SetupSession,
    changes: list[ConfigEntry],
    *,
    step_id: str,
    hint: ConfigEntry,
    finish_step_id: str,
    notes: list[ConfigEntry] | None = None,
) -> None:
    """
    Show the settings that help, set to the proposed values, and finish with what is submitted.

    :param session: The session of the flow.
    :param changes: The entries of the settings, with the proposed values.
    :param step_id: The id of the form step.
    :param hint: The label that explains the change.
    :param finish_step_id: The FINISH step that saves the submitted values.
    :param notes: Labels to show below the settings.
    """
    entries = [
        hint,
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
        *(notes or []),
    ]
    values = await session.form(entries, step_id=step_id, last_step=True)
    session.finish_step_id = finish_step_id
    await session.finish(values)


async def offer_guidance(session: SetupSession, step_id: str) -> bool:
    """
    Show what the user can do about a problem, and finish the flow when that helps.

    The guidance is the description of the step, under ``setup_flow.<step_id>``.

    :param session: The session of the flow.
    :param step_id: The id of the form step.
    :return: Whether the flow finished; False when the user goes on to report the problem.
    """
    values = await session.form(
        [
            ConfigEntry(
                key=CONF_GUIDANCE_ACTION,
                type=ConfigEntryType.STRING,
                required=True,
                options=[ConfigValueOption(GUIDANCE_DONE), ConfigValueOption(GUIDANCE_REPORT)],
                expanded_options=True,
            )
        ],
        step_id=step_id,
    )
    if values[CONF_GUIDANCE_ACTION] != GUIDANCE_DONE:
        return False
    session.finish_step_id = GUIDANCE_HELPED_STEP_ID
    await session.finish({})
    return True


async def finish_with_report(
    session: SetupSession,
    *,
    problem: str,
    summary: str,
    details: str,
    domain: str = "",
    instance_id: str = "",
    player_id: str = "",
    description: str = "",
    ai_analysis: str = "",
) -> None:
    """
    Finish the flow on the report step, with nothing saved.

    :param session: The session of the flow.
    :param problem: The problem the user picked, empty when it is not listed.
    :param summary: The problem as one line of English, empty without one.
    :param details: The details of the target, in English.
    :param domain: The domain of the provider that the report is about, empty for none.
    :param instance_id: The provider instance that the report is about, empty for none.
    :param player_id: The player that the report is about, empty for none.
    :param description: The problem in the user's own words, empty without one.
    :param ai_analysis: The analysis of an AI engine, empty without one.
    """
    session.finish_step_id = REPORT_STEP_ID
    await session.finish(
        {
            "player_id": player_id,
            "domain": domain,
            "instance_id": instance_id,
            "problem": problem,
            "summary": summary,
            "details": details,
            "description": description,
            "ai_analysis": ai_analysis,
        }
    )


def get_problem_summary(mass: MusicAssistant, problem: str, translation_owner: str | None) -> str:
    """
    Return a problem as one line of plain English for a problem report; empty without one.

    :param mass: The MusicAssistant instance.
    :param problem: The problem the user picked, empty when it is not listed.
    :param translation_owner: The namespace whose strings labeled the problem.
    """
    if not problem:
        return ""
    key = f"config_entries.{CONF_PROBLEM}.options.{problem}"
    return mass.translations.get_translation(key, owner=translation_owner) or problem


def get_provider_title(mass: MusicAssistant, conf: ProviderConfig) -> str:
    """
    Return the name to show for a provider in a step of the troubleshooter.

    :param mass: The MusicAssistant instance.
    :param conf: The config of the provider.
    """
    return conf.name or conf.default_name or mass.get_provider_manifest(conf.domain).name


def describe_settings(mass: MusicAssistant, entries: list[ConfigEntry]) -> list[str]:
    """
    Return each setting with its value, as a line of plain English for a problem report.

    :param mass: The MusicAssistant instance.
    :param entries: The entries of the settings.
    """
    lines: list[str] = []
    for entry in entries:
        if entry.type == ConfigEntryType.BOOLEAN:
            value = "on" if entry.value else "off"
        else:
            value = get_english_text(mass, entry, f"options.{entry.value}") or str(entry.value)
        label = get_english_text(mass, entry, "label") or entry.translation_key or entry.key
        lines.append(f"{label}: {value}")
    return lines


def get_english_text(mass: MusicAssistant, entry: ConfigEntry, path: str) -> str | None:
    """
    Return an English text of a config entry, such as its label or the title of an option.

    :param mass: The MusicAssistant instance.
    :param entry: The config entry.
    :param path: The path of the text under the strings of the entry, such as ``label``.
    """
    key = f"config_entries.{entry.translation_key or entry.key}.{path}"
    return mass.translations.get_translation(key, owner=entry.translation_owner)


def get_effective_value(entry: ConfigEntry) -> ConfigValueType:
    """
    Return the value a config entry takes effect with: one it does not offer falls back to its default.

    :param entry: The config entry.
    """
    return entry.value if offers(entry, entry.value) else entry.default_value


def first_offered(entry: ConfigEntry, *values: ConfigValueType) -> ConfigValueType:
    """
    Return the first of the given values a config entry offers, None when it offers none of them.

    :param entry: The config entry.
    :param values: The values, in order of preference.
    """
    return next((value for value in values if offers(entry, value)), None)


def offers(entry: ConfigEntry, value: ConfigValueType) -> bool:
    """
    Return whether a config entry can be set to a value: an option of it that is not disabled.

    An entry without options takes any value.

    :param entry: The config entry.
    :param value: The value.
    """
    return not entry.options or any(
        option.value == value and not option.disabled for option in entry.options
    )
