"""
The part of the troubleshooter for a provider, such as a music source or a plugin.

It offers the problems that its state points at: an error that keeps it from loading, and for
a music source what is missing from the library. Next to those come the problems the provider
declares itself. Each either fixes what it can, hands over to the reconfigure flow, explains
what is going on or ends in a report of the problem.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Final

from music_assistant_models.config_entries import ConfigEntry, ConfigValueOption
from music_assistant_models.enums import (
    ConfigEntryType,
    MediaType,
    ProviderStatus,
    ProviderType,
    TaskStatus,
)
from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import MASS_LOGGER_NAME
from music_assistant.controllers.config.troubleshoot.ai import (
    AI_CHANGES_HINT,
    AI_CHANGES_STEP_ID,
    AITarget,
    get_ai_engine,
    run_ai_troubleshooter,
)
from music_assistant.controllers.config.troubleshoot.helpers import (
    CONF_PROBLEM,
    DECLARED_PROBLEM_STEP_ID,
    NOT_LISTED,
    PROBLEM_DESCRIBE,
    PROBLEM_NOT_LISTED,
    PROVIDER_ERROR_STATUSES,
    PROVIDER_SAVED_STEP_ID,
    create_declared_hint,
    create_problem_entry,
    describe_settings,
    finish_with_report,
    get_declared_changes,
    get_problem_summary,
    offer_changes,
    set_target,
)
from music_assistant.helpers.diagnostics import sanitize_text
from music_assistant.helpers.throttle_retry import RATE_LIMIT_TRANSLATION_KEYS
from music_assistant.models.music_provider import LIBRARY_FEATURE_BY_MEDIA_TYPE

if TYPE_CHECKING:
    from music_assistant_models.background_task import BackgroundTask
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.plugin import AIEngine
    from music_assistant.models.provider import Provider
    from music_assistant.models.setup_flow import SetupSession

LOGGER = logging.getLogger(__name__)

PROBLEM_PROVIDER_ERROR: Final[str] = "provider_error"
PROBLEM_LIBRARY_MISSING: Final[str] = "library_missing"

CONF_MEDIA_TYPE: Final[str] = "troubleshoot_media_type"
CONF_LIBRARY_SYNC_HINT: Final[str] = "troubleshoot_library_sync_hint"
CONF_SYNC_FAILURES: Final[str] = "troubleshoot_sync_failures"
CONF_SYNC_ACTION: Final[str] = "troubleshoot_sync_action"
SYNC_ACTION_RETRY: Final[str] = "retry"

PROVIDER_PROBLEM_STEP_ID: Final[str] = "provider_problem"
LIBRARY_MEDIA_TYPE_STEP_ID: Final[str] = "library_media_type"
LIBRARY_SYNC_STEP_ID: Final[str] = "library_sync"
LIBRARY_SYNC_FAILED_STEP_ID: Final[str] = "library_sync_failed"
RELOADING_STEP_ID: Final[str] = "reloading"
# FINISH step that hands over to the reconfigure flow of the provider, whose result holds the
# instance_id to start it for
RECONFIGURE_STEP_ID: Final[str] = "reconfigure"
# FINISH steps that explain how things stand, with nothing saved; their result holds the
# instance_id
RATE_LIMITED_STEP_ID: Final[str] = "rate_limited"
FIXED_STEP_ID: Final[str] = "fixed"
SYNC_RETRIED_STEP_ID: Final[str] = "sync_retried"
SYNC_RUNNING_STEP_ID: Final[str] = "sync_running"


async def run_provider_troubleshooter(session: SetupSession, instance_id: str) -> None:
    """
    Run the part of the troubleshooter for a provider.

    Finishes with the values to save, by the key of their entry in the config of the provider,
    on a step that explains how things stand, on the step that hands over to the reconfigure
    flow or on the report step.

    :param session: The session of the flow.
    :param instance_id: The provider instance to troubleshoot.
    """
    mass = session.mass
    conf = await mass.config.get_provider_config(instance_id)
    manifest = mass.get_provider_manifest(conf.domain)
    set_target(session, domain=conf.domain, instance_id=instance_id)
    provider = mass.get_provider(instance_id, return_unavailable=True)
    if provider is not None and provider.instance_id != instance_id:
        provider = None
    problems: list[str] = []
    if conf.status in PROVIDER_ERROR_STATUSES:
        problems.append(PROBLEM_PROVIDER_ERROR)
    library_media_types = (
        _get_library_media_types(provider, conf)
        if provider is not None and manifest.type == ProviderType.MUSIC
        else []
    )
    if library_media_types:
        problems.append(PROBLEM_LIBRARY_MISSING)
    declared = await provider.get_troubleshoot_problems() if provider is not None else []
    problems.extend(problem.id for problem in declared if problem.id not in problems)
    if (engine := await get_ai_engine(mass)) is not None:
        problems.append(PROBLEM_DESCRIBE)
    problems.append(PROBLEM_NOT_LISTED)
    # the provider labels the problems it declares; its strings fall back to the common ones
    owner = f"provider.{conf.domain}"
    values = await session.form(
        [create_problem_entry(problems, owner)],
        step_id=PROVIDER_PROBLEM_STEP_ID,
        translation_params=[manifest.name],
    )
    problem = str(values[CONF_PROBLEM])
    declared_problem = next((p for p in declared if p.id == problem), None)
    if problem == PROBLEM_PROVIDER_ERROR:
        await _troubleshoot_error(session, conf, manifest)
    elif problem == PROBLEM_LIBRARY_MISSING:
        await _troubleshoot_library(session, conf, manifest, library_media_types)
    elif declared_problem is not None and (
        changes := get_declared_changes(declared_problem, conf.values)
    ):
        await offer_changes(
            session,
            changes,
            step_id=DECLARED_PROBLEM_STEP_ID,
            hint=create_declared_hint(declared_problem, owner),
            finish_step_id=PROVIDER_SAVED_STEP_ID,
        )
    elif problem == PROBLEM_DESCRIBE and engine is not None:
        await _troubleshoot_described(session, conf, manifest, provider, engine)
    else:
        reported_problem = "" if problem == PROBLEM_NOT_LISTED else problem
        settings = (
            [conf.values[key] for key in declared_problem.settings if key in conf.values]
            if declared_problem is not None
            else []
        )
        await _finish_with_provider_report(
            session, conf, manifest, reported_problem, describe_settings(mass, settings)
        )


async def _troubleshoot_error(
    session: SetupSession, conf: ProviderConfig, manifest: ProviderManifest
) -> None:
    """
    Troubleshoot a provider that failed to load.

    :param session: The session of the flow.
    :param conf: The config of the provider.
    :param manifest: The manifest of the provider.
    """
    mass = session.mass
    if conf.status == ProviderStatus.AUTH_REQUIRED and manifest.has_setup_flow:
        await _finish_on(session, RECONFIGURE_STEP_ID, conf.instance_id)
        return
    error_key = conf.last_error.translation_key if conf.last_error is not None else None
    if error_key in RATE_LIMIT_TRANSLATION_KEYS:
        await _finish_on(session, RATE_LIMITED_STEP_ID, conf.instance_id)
        return
    # a system the provider can not run on stays that way, so only another error may go away
    if conf.status != ProviderStatus.INCOMPATIBLE:
        await session.progress_until(
            _reload_provider(mass, conf.instance_id), step_id=RELOADING_STEP_ID
        )
        conf = await mass.config.get_provider_config(conf.instance_id)
        if conf.status == ProviderStatus.LOADED:
            await _finish_on(session, FIXED_STEP_ID, conf.instance_id)
            return
    await _finish_with_provider_report(session, conf, manifest, PROBLEM_PROVIDER_ERROR)


async def _troubleshoot_library(
    session: SetupSession,
    conf: ProviderConfig,
    manifest: ProviderManifest,
    media_types: list[MediaType],
) -> None:
    """
    Troubleshoot items that are missing from the library of a music source.

    :param session: The session of the flow.
    :param conf: The config of the provider.
    :param manifest: The manifest of the provider.
    :param media_types: The media types the provider imports into the library.
    """
    mass = session.mass
    values = await session.form(
        [
            ConfigEntry(
                key=CONF_MEDIA_TYPE,
                type=ConfigEntryType.STRING,
                required=True,
                options=[ConfigValueOption(media_type.value) for media_type in media_types],
                expanded_options=True,
            )
        ],
        step_id=LIBRARY_MEDIA_TYPE_STEP_ID,
    )
    media_type = MediaType(str(values[CONF_MEDIA_TYPE]))
    sync_entry = conf.values[_get_library_sync_key(media_type)]
    if not sync_entry.value:
        await offer_changes(
            session,
            [replace(sync_entry, value=True)],
            step_id=LIBRARY_SYNC_STEP_ID,
            hint=ConfigEntry(key=CONF_LIBRARY_SYNC_HINT, type=ConfigEntryType.LABEL),
            finish_step_id=PROVIDER_SAVED_STEP_ID,
        )
        return
    task = next(
        iter(
            mass.tasks.get_tasks_by_metadata(
                task_domain="music_sync",
                provider_instance=conf.instance_id,
                media_type=media_type.value,
            )
        ),
        None,
    )
    if task is not None and task.status in (TaskStatus.FAILED, TaskStatus.PARTIAL_SUCCESS):
        if await _offer_sync_retry(session, task):
            await _finish_on(session, SYNC_RETRIED_STEP_ID, conf.instance_id)
            return
    elif task is not None and task.status in (TaskStatus.PENDING, TaskStatus.RUNNING):
        await _finish_on(session, SYNC_RUNNING_STEP_ID, conf.instance_id)
        return
    details = describe_settings(mass, [sync_entry])
    if task is not None:
        details.append(f"Last sync: {task.status.value}")
    await _finish_with_provider_report(session, conf, manifest, PROBLEM_LIBRARY_MISSING, details)


async def _troubleshoot_described(
    session: SetupSession,
    conf: ProviderConfig,
    manifest: ProviderManifest,
    provider: Provider | None,
    engine: AIEngine,
) -> None:
    """
    Ask the AI engine about a problem of a provider in the user's own words.

    :param session: The session of the flow.
    :param conf: The config of the provider.
    :param manifest: The manifest of the provider.
    :param provider: The provider, None when it is not loaded.
    :param engine: The AI engine to ask.
    """
    # its errors are logged under its domain until it is loaded, and under its name after
    logger_names = (
        f"{MASS_LOGGER_NAME}.{conf.domain}",
        *((provider.logger.name,) if provider is not None else ()),
    )
    target = AITarget(
        details=[
            f"It is about a provider of the type {manifest.type.value}.",
            *await _get_provider_details(session.mass, conf, manifest),
        ],
        settings=conf.values,
        logger_names=logger_names,
    )
    if (outcome := await run_ai_troubleshooter(session, engine, target)) is None:
        return
    if outcome.changes:
        await offer_changes(
            session,
            outcome.changes,
            step_id=AI_CHANGES_STEP_ID,
            hint=AI_CHANGES_HINT,
            finish_step_id=PROVIDER_SAVED_STEP_ID,
        )
        return
    await _finish_with_provider_report(
        session,
        conf,
        manifest,
        "",
        description=outcome.description,
        ai_analysis=outcome.analysis,
    )


async def _offer_sync_retry(session: SetupSession, task: BackgroundTask) -> bool:
    """
    Show what went wrong in the last sync and offer to run it again.

    :param session: The session of the flow.
    :param task: The sync task that failed.
    :return: Whether the sync runs again; False when the user would rather report the problem.
    """
    failures = task.failure_messages or ([task.last_error] if task.last_error else [])
    values = await session.form(
        [
            ConfigEntry(
                key=CONF_SYNC_FAILURES,
                type=ConfigEntryType.LABEL,
                translation_params=["\n".join(f"- {failure}" for failure in failures)],
            ),
            ConfigEntry(
                key=CONF_SYNC_ACTION,
                type=ConfigEntryType.STRING,
                required=True,
                options=[ConfigValueOption(SYNC_ACTION_RETRY), ConfigValueOption(NOT_LISTED)],
                expanded_options=True,
            ),
        ],
        step_id=LIBRARY_SYNC_FAILED_STEP_ID,
    )
    if values[CONF_SYNC_ACTION] != SYNC_ACTION_RETRY:
        return False
    try:
        session.mass.tasks.retry_task(task.id)
    except InvalidDataError as err:
        # the task changed since it was shown, such as when it runs again already
        LOGGER.debug("Can not retry the sync task %s: %s", task.id, err)
        return False
    return True


async def _finish_with_provider_report(
    session: SetupSession,
    conf: ProviderConfig,
    manifest: ProviderManifest,
    problem: str,
    extra_details: list[str] | None = None,
    description: str = "",
    ai_analysis: str = "",
) -> None:
    """
    Finish the flow on the report step, with the details of a provider.

    :param session: The session of the flow.
    :param conf: The config of the provider.
    :param manifest: The manifest of the provider.
    :param problem: The problem the user picked, empty when it is not listed.
    :param extra_details: More lines of details, in English.
    :param description: The problem in the user's own words, empty without one.
    :param ai_analysis: The analysis of an AI engine, empty without one.
    """
    lines = [*await _get_provider_details(session.mass, conf, manifest), *(extra_details or [])]
    await finish_with_report(
        session,
        problem=problem,
        summary=get_problem_summary(session.mass, problem, f"provider.{conf.domain}"),
        details="\n".join(lines),
        domain=conf.domain,
        instance_id=conf.instance_id,
        description=description,
        ai_analysis=ai_analysis,
    )


async def _get_provider_details(
    mass: MusicAssistant, conf: ProviderConfig, manifest: ProviderManifest
) -> list[str]:
    """
    Return the details of a provider, in plain English: its name, status and error.

    Names the provider by its manifest, never by the name of its instance, which can be
    personal.

    :param mass: The MusicAssistant instance.
    :param conf: The config of the provider.
    :param manifest: The manifest of the provider.
    """
    lines = [f"Provider: {manifest.name}", f"Status: {conf.status}"]
    if (error := conf.last_error) is not None:
        lines.append(f"Error code: {error.error_code}")
        personal_data = await mass.diagnostics.get_personal_data()
        lines.append(f"Error: {sanitize_text(error.message, personal_data)}")
    return lines


async def _finish_on(session: SetupSession, step_id: str, instance_id: str) -> None:
    """
    Finish the flow on a step that saves nothing, with the provider as its result.

    :param session: The session of the flow.
    :param step_id: The FINISH step.
    :param instance_id: The provider instance.
    """
    session.finish_step_id = step_id
    await session.finish({"instance_id": instance_id})


async def _reload_provider(mass: MusicAssistant, instance_id: str) -> None:
    """
    Load a provider again, leaving a failure recorded in its config.

    :param mass: The MusicAssistant instance.
    :param instance_id: The provider instance.
    """
    try:
        await mass.load_provider_config(await mass.config.get_provider_config(instance_id))
    except Exception as err:  # noqa: BLE001 - the failure is what the troubleshooter checks next
        LOGGER.debug("Reloading %s from the troubleshooter failed: %s", instance_id, err)


def _get_library_media_types(provider: Provider, conf: ProviderConfig) -> list[MediaType]:
    """
    Return the media types a music source imports into the library, each behind its own switch.

    :param provider: The loaded provider.
    :param conf: The config of the provider.
    """
    return [
        media_type
        for media_type, feature in LIBRARY_FEATURE_BY_MEDIA_TYPE.items()
        if provider.supports_feature(feature) and _get_library_sync_key(media_type) in conf.values
    ]


def _get_library_sync_key(media_type: MediaType) -> str:
    """
    Return the key of the setting that switches the library sync of a media type.

    :param media_type: The media type.
    """
    return f"library_sync_{media_type.value}s"
