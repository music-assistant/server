"""
The part of the troubleshooter that asks an AI engine about a problem in the user's own words.

The user describes the problem on a step that names the engine it goes to. Besides the
description the prompt holds what the problem is about, those of its settings that take a value
from a fixed set and the recent errors of its provider. So it holds no setting with free text
such as a name, an address or a password, and the names the user gave players and providers are
taken out of the rest. The engine explains what is going on and can suggest settings, which are
only offered when they are settings in the prompt, set to a value they take and do not have yet.
The answer notes it when the engine suggests settings that are not offered.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlparse

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import CONF_PROVIDERS
from music_assistant.controllers.config.troubleshoot.helpers import (
    describe_settings,
    get_effective_value,
    get_english_text,
    offers,
)
from music_assistant.helpers.json import (
    JSON_DECODE_EXCEPTIONS,
    json_dumps,
    json_loads,
    strip_code_fence,
)
from music_assistant.helpers.plugin_engines import (
    EngineKind,
    engine_display_name,
    get_default_engine,
)
from music_assistant.helpers.security import contains_encrypted_value
from music_assistant.models.plugin import AIEngine

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.player import Player
    from music_assistant.models.player_protocol import PlayerProtocol
    from music_assistant.models.setup_flow import SetupSession

LOGGER = logging.getLogger(__name__)

CONF_DESCRIPTION: Final[str] = "troubleshoot_description"
CONF_AI_NOTE: Final[str] = "troubleshoot_ai_note"
CONF_AI_ANSWER: Final[str] = "troubleshoot_ai_answer"
CONF_AI_FAILED: Final[str] = "troubleshoot_ai_failed"
CONF_AI_ACTION: Final[str] = "troubleshoot_ai_action"

ACTION_APPLY: Final[str] = "apply"
ACTION_REPORT: Final[str] = "report"
ACTION_DONE: Final[str] = "done"
ACTION_RETRY: Final[str] = "retry"

DESCRIBE_STEP_ID: Final[str] = "describe"
AI_THINKING_STEP_ID: Final[str] = "ai_thinking"
AI_ANSWER_STEP_ID: Final[str] = "ai_answer"
AI_FAILED_STEP_ID: Final[str] = "ai_failed"
# the step that offers the settings the engine suggests
AI_CHANGES_STEP_ID: Final[str] = "ai_change_settings"
# FINISH step once the answer of the engine helped, with nothing saved
AI_ANSWERED_STEP_ID: Final[str] = "ai_answered"

# the label that explains the settings the engine suggests
AI_CHANGES_HINT: Final = ConfigEntry(key="troubleshoot_ai_changes_hint", type=ConfigEntryType.LABEL)
# the note below an answer that suggests settings which are not offered
AI_SKIPPED_NOTE: Final = ConfigEntry(key="troubleshoot_ai_skipped_note", type=ConfigEntryType.LABEL)

# the format of a string entry that the client shows as a text area
MULTILINE_FORMAT: Final[str] = "multiline"
MAX_DESCRIPTION_CHARS: Final[int] = 1000
# small models that run on the user's own hardware often take no more than a few thousand tokens
MAX_PROMPT_CHARS: Final[int] = 10_000
MAX_SETTING_DESCRIPTION_CHARS: Final[int] = 160
MAX_ERRORS: Final[int] = 5
MAX_SUGGESTIONS: Final[int] = 3
MAX_ANSWER_CHARS: Final[int] = 2000
# the analysis goes into the link that opens the problem report, whose length is limited
MAX_ANALYSIS_CHARS: Final[int] = 2000
AI_QUERY_TIMEOUT: Final[int] = 150
# a host name with a dot and a letter in its last part, such as "music.example.net"
HOST_NAME_PATTERN: Final = re.compile(
    r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z0-9-]*[a-z][a-z0-9-]*", re.IGNORECASE
)

PROMPT_INSTRUCTIONS: Final[str] = """\
You help a user of Music Assistant, a server that plays music from streaming services and \
local files on the speakers in a home. Below is a problem in the user's own words, followed by \
what it is about and its settings.

Reply with a single JSON object and nothing else, in this form:
{"answer": "...", "settings": [{"key": "...", "value": ...}], "analysis": "..."}

- answer: what most likely causes the problem and what the user can try, in plain text, in the \
language of the user's description, at most 120 words. Name any setting you suggest by its \
label.
- settings: at most 3 changes of the settings listed below that are likely to help, each with \
a key from the list and a value from its options or range that differs from its current value. \
Leave it empty when no change of a setting helps.
- analysis: the likely cause, for the developers of Music Assistant, in English, at most 120 \
words."""


@dataclass(frozen=True)
class AITarget:
    """What a problem in the user's own words is about, as far as an AI engine gets to see it."""

    # details: lines of plain English that describe the target, without personal names
    details: list[str]
    # settings: the entries of the settings of the target, by the key the prompt names them by;
    # only those that take a value from a fixed set go into the prompt
    settings: dict[str, ConfigEntry] = field(default_factory=dict)
    # logger_names: the loggers whose recent errors go into the prompt, with their children
    logger_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class AIOutcome:
    """What the user goes on with after asking the AI engine."""

    # description: the problem in the user's own words
    description: str
    # analysis: the analysis of the engine for a problem report, in English where the engine
    # wrote one; empty without one
    analysis: str = ""
    # changes: the settings the engine suggests, set to the suggested values, when the user
    # wants to change them; empty when the user wants to report the problem
    changes: list[ConfigEntry] = field(default_factory=list)


@dataclass(frozen=True)
class AIReply:
    """The reply of an AI engine, as far as it could be read."""

    # answer: the answer for the user, in the language of the description
    answer: str
    # analysis: the analysis for a problem report, in English where the engine wrote one
    analysis: str
    # settings: the suggested settings as the engine gave them, not validated
    settings: list[Any] = field(default_factory=list)


async def get_ai_engine(mass: MusicAssistant) -> AIEngine | None:
    """
    Return the AI engine the troubleshooter asks, None when no default text engine is set up.

    :param mass: The MusicAssistant instance.
    """
    engine = await get_default_engine(mass, EngineKind.TEXT)
    return engine if isinstance(engine, AIEngine) else None


async def run_ai_troubleshooter(
    session: SetupSession, engine: AIEngine, target: AITarget
) -> AIOutcome | None:
    """
    Ask the user to describe the problem, and ask the engine about it.

    :param session: The session of the flow.
    :param engine: The AI engine to ask.
    :param target: What the problem is about.
    :return: What the user goes on with: the suggested settings to offer, or a problem to report.
        None when the flow finished because the answer helped.
    """
    mass = session.mass
    description = await _ask_description(session, engine)
    prompt, settings = _build_prompt(mass, description, target)
    if (reply := await _get_reply(session, engine, prompt)) is None:
        return AIOutcome(description=description)
    suggestions = get_suggested_changes(reply.settings, settings)
    answer = ConfigEntry(
        key=CONF_AI_ANSWER,
        type=ConfigEntryType.LABEL,
        translation_params=[engine_display_name(engine), reply.answer[:MAX_ANSWER_CHARS]],
    )
    # the answer can still name a suggested setting that is left out
    labels = [answer, *([AI_SKIPPED_NOTE] if len(suggestions) < len(reply.settings) else [])]
    actions = [*([ACTION_APPLY] if suggestions else []), ACTION_REPORT, ACTION_DONE]
    action = await _ask_action(session, AI_ANSWER_STEP_ID, labels, actions)
    outcome = AIOutcome(
        description=description,
        analysis=_get_report_analysis(mass, reply.analysis, suggestions),
        changes=suggestions if action == ACTION_APPLY else [],
    )
    return await _finish_unless_reported(session, action, outcome)


def parse_ai_reply(reply: str) -> AIReply:
    """
    Return the reply of an AI engine as far as it can be read: the whole text when it is no JSON.

    :param reply: The reply of the engine.
    :raises ValueError: When the reply holds no answer.
    """
    text = strip_code_fence(reply)
    data: Any = None
    # a model can write a sentence around the JSON object
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            data = json_loads(text[start : end + 1])
        except JSON_DECODE_EXCEPTIONS:
            data = None
    if not isinstance(data, dict):
        if not text:
            raise ValueError("The AI engine gave an empty answer")
        return AIReply(answer=text, analysis=text)
    answer = _get_text(data, "answer")
    analysis = _get_text(data, "analysis")
    if not answer and not analysis:
        raise ValueError("The AI engine gave no answer")
    settings = data.get("settings")
    return AIReply(
        answer=answer or analysis,
        analysis=analysis or answer,
        settings=settings if isinstance(settings, list) else [],
    )


def get_suggested_changes(
    suggested: list[Any], settings: dict[str, ConfigEntry]
) -> list[ConfigEntry]:
    """
    Return the entries of the suggested settings, set to the suggested values.

    Leaves out a suggestion for a setting that is not in the prompt, with a value that setting
    does not take or that is in effect already, and any beyond the first three.

    :param suggested: The suggested settings as the engine gave them.
    :param settings: The settings in the prompt, by the key the prompt names them by.
    """
    changes: list[ConfigEntry] = []
    suggested_keys: set[str] = set()
    for suggestion in suggested:
        if len(changes) == MAX_SUGGESTIONS:
            break
        key = suggestion.get("key") if isinstance(suggestion, dict) else None
        if (
            not isinstance(key, str)
            or key in suggested_keys
            or (entry := settings.get(key)) is None
        ):
            LOGGER.debug("Left out the suggested setting %s, which is not offered", suggestion)
            continue
        value = _get_valid_value(entry, suggestion.get("value"))
        if value is None or value == get_effective_value(entry):
            LOGGER.debug("Left out the suggested value of %s: %s", key, suggestion.get("value"))
            continue
        suggested_keys.add(key)
        changes.append(replace(entry, value=value))
    return changes


def _build_prompt(
    mass: MusicAssistant, description: str, target: AITarget
) -> tuple[str, dict[str, ConfigEntry]]:
    """
    Return the prompt for a problem, and the settings it holds by the key of their entry.

    Leaves out the descriptions of the settings, and then the recent errors, when the prompt gets
    too long for a small model.

    :param mass: The MusicAssistant instance.
    :param description: The problem in the user's own words.
    :param target: What the problem is about.
    """
    settings = {
        key: entry for key, entry in target.settings.items() if _takes_fixed_value(mass, entry)
    }
    personal_names = _get_personal_names(mass)
    details = [_redact(line, personal_names) for line in target.details]
    errors = [_redact(line, personal_names) for line in _get_error_lines(mass, target.logger_names)]
    prompt = ""
    for with_descriptions, with_errors in ((True, True), (False, True), (False, False)):
        prompt = "\n\n".join(
            part
            for part in (
                PROMPT_INSTRUCTIONS,
                f"Music Assistant version: {mass.version}\n"
                f"Runs as a Home Assistant add-on: {'yes' if mass.running_as_hass_addon else 'no'}",
                f'The problem in the user\'s own words:\n"""\n{description}\n"""',
                "\n".join(details),
                _get_settings_part(mass, settings, with_descriptions),
                "Recent errors:\n" + "\n".join(errors) if errors and with_errors else "",
            )
            if part
        )
        if len(prompt) <= MAX_PROMPT_CHARS:
            break
    return prompt, settings


async def _ask_description(session: SetupSession, engine: AIEngine) -> str:
    """
    Ask the user to describe the problem, noting the engine it goes to, and return the description.

    :param session: The session of the flow.
    :param engine: The AI engine the description goes to.
    """
    entries = [
        ConfigEntry(
            key=CONF_DESCRIPTION,
            type=ConfigEntryType.STRING,
            required=True,
            format=MULTILINE_FORMAT,
        ),
        ConfigEntry(
            key=CONF_AI_NOTE,
            type=ConfigEntryType.LABEL,
            translation_params=[engine_display_name(engine)],
        ),
    ]
    errors: dict[str, str] = {}
    while True:
        values = await session.form(entries, step_id=DESCRIBE_STEP_ID, errors=errors)
        if description := str(values[CONF_DESCRIPTION]).strip():
            return description[:MAX_DESCRIPTION_CHARS]
        # a text of only spaces passes the check of a required entry
        errors = {CONF_DESCRIPTION: "required"}


async def _get_reply(session: SetupSession, engine: AIEngine, prompt: str) -> AIReply | None:
    """
    Return the reply of the engine to a prompt, asking again for as long as the user wants.

    :param session: The session of the flow.
    :param engine: The AI engine.
    :param prompt: The prompt.
    :return: The reply, None when the engine gave none and the user wants to report the problem.
    """
    failed = ConfigEntry(key=CONF_AI_FAILED, type=ConfigEntryType.LABEL)
    while True:
        try:
            return await session.progress_until(
                _ask_engine(engine, prompt), step_id=AI_THINKING_STEP_ID
            )
        except Exception as err:  # noqa: BLE001 - the engine is a plugin, whose failure ends the same way
            LOGGER.warning("The AI engine %s gave no answer: %r", engine.uid, err)
        actions = [ACTION_RETRY, ACTION_REPORT]
        if await _ask_action(session, AI_FAILED_STEP_ID, [failed], actions) != ACTION_RETRY:
            return None


async def _ask_engine(engine: AIEngine, prompt: str) -> AIReply:
    """
    Return the reply of the engine to a prompt.

    :param engine: The AI engine.
    :param prompt: The prompt.
    """
    async with asyncio.timeout(AI_QUERY_TIMEOUT):
        reply = await engine.provider.ai_query(prompt, engine_id=engine.id)
    return parse_ai_reply(reply)


async def _ask_action(
    session: SetupSession, step_id: str, labels: list[ConfigEntry], actions: list[str]
) -> str:
    """
    Show labels and ask the user what to do next.

    :param session: The session of the flow.
    :param step_id: The id of the form step.
    :param labels: The labels to show above the actions, in order.
    :param actions: The actions to offer, in order.
    """
    values = await session.form(
        [
            *labels,
            ConfigEntry(
                key=CONF_AI_ACTION,
                type=ConfigEntryType.STRING,
                required=True,
                options=[ConfigValueOption(action) for action in actions],
                expanded_options=True,
            ),
        ],
        step_id=step_id,
    )
    return str(values[CONF_AI_ACTION])


async def _finish_unless_reported(
    session: SetupSession, action: str, outcome: AIOutcome
) -> AIOutcome | None:
    """
    Finish the flow when the user is done, else return what the user goes on with.

    :param session: The session of the flow.
    :param action: The action the user picked.
    :param outcome: What the user goes on with.
    """
    if action != ACTION_DONE:
        return outcome
    session.finish_step_id = AI_ANSWERED_STEP_ID
    await session.finish({})
    return None


def _takes_fixed_value(mass: MusicAssistant, entry: ConfigEntry) -> bool:
    """
    Return whether a setting takes a value from a fixed set: a switch, a number or an option.

    :param mass: The MusicAssistant instance.
    :param entry: The entry of the setting.
    """
    if entry.hidden or entry.read_only or entry.multi_value:
        return False
    if entry.type == ConfigEntryType.BOOLEAN:
        return True
    if entry.options:
        # options without strings of their own are built at runtime, such as a list of
        # entities, and can hold personal names; so can a value that is no option, such as an
        # entity of a plugin that is not loaded
        return entry.value in (None, *(option.value for option in entry.options)) and all(
            get_english_text(mass, entry, f"options.{option.value}") for option in entry.options
        )
    return entry.type in (ConfigEntryType.INTEGER, ConfigEntryType.FLOAT)


def _get_settings_part(
    mass: MusicAssistant, settings: dict[str, ConfigEntry], with_descriptions: bool
) -> str:
    """
    Return the part of the prompt that lists the settings, one per line.

    :param mass: The MusicAssistant instance.
    :param settings: The entries of the settings, by the key the prompt names them by.
    :param with_descriptions: Whether to add the first sentence of the description of each.
    """
    lines: list[str] = []
    for key, entry in settings.items():
        label = get_english_text(mass, entry, "label") or key
        line = (
            f"- key {json_dumps(key)} ({label}): {json_dumps(entry.value)}, "
            f"default {json_dumps(entry.default_value)}"
        )
        if entry.options:
            options = ", ".join(
                f"{json_dumps(option.value)} "
                f"({get_english_text(mass, entry, f'options.{option.value}')})"
                for option in entry.options
                if not option.disabled
            )
            line += f", options {options}"
        elif entry.range:
            line += f", range {entry.range[0]} to {entry.range[1]}"
        if with_descriptions and (text := get_english_text(mass, entry, "description")):
            line += f". {_get_first_sentence(text)}"
        lines.append(line)
    return "Settings:\n" + "\n".join(lines) if lines else ""


def _get_first_sentence(text: str) -> str:
    """
    Return the first sentence or line of a text, shortened to a word boundary when it is long.

    :param text: The text.
    """
    # a dot after a single letter, as in "e.g.", ends no sentence
    sentence = re.split(r"(?<=\w\w\.)\s|\n", text.strip(), maxsplit=1)[0].rstrip(".")
    if len(sentence) <= MAX_SETTING_DESCRIPTION_CHARS:
        return sentence
    return sentence[:MAX_SETTING_DESCRIPTION_CHARS].rsplit(" ", 1)[0] + "..."


def _get_error_lines(mass: MusicAssistant, logger_names: tuple[str, ...]) -> list[str]:
    """
    Return the recent errors that the given loggers logged, sanitized, one line each.

    :param mass: The MusicAssistant instance.
    :param logger_names: The loggers, whose children count as well.
    """
    if not logger_names:
        return []
    return [
        f"- {error['type']}, {error['count']} times, at {error['origin']}: {error['message']}"
        for error in mass.diagnostics.get_recent_exceptions(logger_names, MAX_ERRORS)
    ]


def _get_personal_names(mass: MusicAssistant) -> dict[str, str]:
    """
    Return the personal names of all players and providers, with what replaces them.

    These are the names of the players and of their devices, and the names of the providers,
    which by default hold an account or a server, as in "Spotify [account]". The names of those
    the user may not see count as well, as errors can mention them.

    :param mass: The MusicAssistant instance.
    """
    names: dict[str, str] = {}
    devices: list[Player | PlayerProtocol] = [
        *mass.players.iter_players(return_unavailable=True, return_disabled=True),
        *mass.players.iter_protocols(),
    ]
    # a device named after its make or model has no personal name
    models = [
        f"{device.device_info.manufacturer} {device.device_info.model}".casefold()
        for device in devices
    ]
    for device in devices:
        if device.name and not any(device.name.casefold() in model for model in models):
            names[device.name] = "<player>"
    for raw_conf in mass.config.get(CONF_PROVIDERS, {}).values():
        try:
            manifest_name: str | None = mass.get_provider_manifest(raw_conf["domain"]).name
        except KeyError:
            manifest_name = None
        for name in (raw_conf.get("name"), raw_conf.get("default_name")):
            if not name or name == manifest_name:
                continue
            names[name] = "<provider>"
            if account := re.fullmatch(r".*\[(.+)\]", name):
                names[account.group(1)] = "<provider>"
        # the server a provider connects to, which an error about reaching it names
        for value in (raw_conf.get("values") or {}).values():
            if host := _get_host(value):
                names[host] = "<host>"
    return names


def _get_host(value: object) -> str | None:
    """
    Return the host name a setting holds, as in a server address; None for any other value.

    :param value: The stored value of the setting.
    """
    if not isinstance(value, str) or contains_encrypted_value(value):
        return None
    text = value.strip()
    if "://" in text:
        return urlparse(text).hostname
    # without a scheme only a name with a dot is taken for a host, as "example.com:8096";
    # an IP address is masked by the sanitizer already
    host = text.rsplit(":", 1)[0] if text.count(":") == 1 else text
    return host if HOST_NAME_PATTERN.fullmatch(host) else None


def _redact(text: str, personal_names: dict[str, str]) -> str:
    """
    Return a text with its personal names replaced.

    :param text: The text.
    :param personal_names: The personal names, each with what replaces it.
    """
    # the longest names first, so a name that holds another one is replaced as a whole
    for name in sorted(personal_names, key=len, reverse=True):
        pattern = rf"(?<!\w){re.escape(name)}(?!\w)"
        text = re.sub(pattern, personal_names[name], text, flags=re.IGNORECASE)
    return text


def _get_valid_value(entry: ConfigEntry, value: object) -> ConfigValueType:
    """
    Return a suggested value as the entry of a setting takes it, None when it does not take it.

    :param entry: The entry of the setting.
    :param value: The suggested value.
    """
    if entry.options:
        # a model can give the value of an option as a string or as a number
        option = next((option for option in entry.options if str(option.value) == str(value)), None)
        return option.value if option is not None and offers(entry, option.value) else None
    if entry.type == ConfigEntryType.BOOLEAN:
        return value if isinstance(value, bool) else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number: int | float = value
    if entry.type == ConfigEntryType.INTEGER:
        if number != int(number):
            return None
        number = int(number)
    if entry.range and not entry.range[0] <= number <= entry.range[1]:
        return None
    return number


def _get_report_analysis(mass: MusicAssistant, analysis: str, changes: list[ConfigEntry]) -> str:
    """
    Return the analysis of the engine for a problem report, with the settings it suggests.

    :param mass: The MusicAssistant instance.
    :param analysis: The analysis of the engine.
    :param changes: The entries of the suggested settings, set to the suggested values.
    """
    lines = [analysis[:MAX_ANALYSIS_CHARS]]
    if changes:
        lines.append("\nSuggested settings:")
        lines.extend(f"- {line}" for line in describe_settings(mass, changes))
    return "\n".join(lines)


def _get_text(data: dict[str, Any], key: str) -> str:
    """
    Return a text of the reply of an engine, empty when it has none.

    :param data: The reply of the engine.
    :param key: The key of the text.
    """
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ""
