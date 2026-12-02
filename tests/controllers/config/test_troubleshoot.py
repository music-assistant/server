"""Tests for the troubleshooter (config/troubleshoot): its areas, scopes and provider part."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from types import MethodType
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.auth import Scope, User, UserRole
from music_assistant_models.background_task import BackgroundTask
from music_assistant_models.config_entries import (
    ConfigEntry,
    ConfigValueOption,
    ProviderAccess,
    ProviderConfig,
    ProviderError,
)
from music_assistant_models.enums import (
    ConfigEntryType,
    FlowStepType,
    PlayerType,
    ProtocolRole,
    ProviderFeature,
    ProviderSharing,
    ProviderType,
    TaskStatus,
)
from music_assistant_models.errors import InsufficientPermissions, InvalidDataError, LoginFailed
from music_assistant_models.provider import ProviderManifest

from music_assistant.constants import CONF_PROVIDERS, DEFAULT_PROVIDER_CONFIG_ENTRIES
from music_assistant.controllers.config.troubleshoot import CONF_AREA, CONF_PLAYER, CONF_PROVIDER
from music_assistant.controllers.config.troubleshoot.helpers import (
    CONF_PROBLEM,
    PROVIDER_SAVED_STEP_ID,
    REPORT_STEP_ID,
)
from music_assistant.controllers.config.troubleshoot.player import CONF_PLAYER_PROVIDER
from music_assistant.controllers.config.troubleshoot.provider import (
    CONF_MEDIA_TYPE,
    CONF_SYNC_ACTION,
    CONF_SYNC_FAILURES,
)
from music_assistant.controllers.players.controller import PlayerController
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.troubleshoot import TroubleshootProblem
from scripts.build_translations import build_translations_source
from tests.common import use_player_registry

from .helpers import attach_on_config

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType
    from music_assistant_models.setup_flow import SetupFlowStep

    from music_assistant.mass import MusicAssistant

DOMAIN = "test_music"
INSTANCE_ID = f"{DOMAIN}--aaaa"
OTHER_INSTANCE_ID = f"{DOMAIN}--bbbb"
# a name of an instance that is personal, which a report must never hold
INSTANCE_NAME = "Alice's account"
PLAYER_ID = "pl0123456789ab"
OWNER_ID = "owner"
OTHER_ID = "other"
ALL_AREAS = ["player", "provider", "other"]


class _TestMusicProvider(MusicProvider):
    """A music source with a setting of its own and the problems a test gives it."""

    problems: list[TroubleshootProblem]

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return a quality setting with two options and a delay the user sets."""
        return (
            ConfigEntry(
                key="quality",
                type=ConfigEntryType.STRING,
                options=[ConfigValueOption("high"), ConfigValueOption("low")],
                default_value="high",
            ),
            ConfigEntry(key="delay", type=ConfigEntryType.INTEGER, default_value=0, range=(0, 99)),
        )

    async def get_troubleshoot_problems(self) -> list[TroubleshootProblem]:
        """Return the problems the test gave it."""
        return self.problems


@pytest.fixture
async def mass(mass_minimal: MusicAssistant) -> AsyncGenerator[MusicAssistant]:
    """Provide a server with a players registry, a tasks controller stand-in and the strings."""
    players = use_player_registry(mass_minimal)
    players.on_player_config_change = AsyncMock()
    players.on_protocol_config_change = AsyncMock()
    players.all_players = MagicMock(side_effect=lambda **_: list(players.iter_players()))
    for name in ("_select_best_output_protocol", "_get_grouped_output_protocol"):
        setattr(players, name, MethodType(getattr(PlayerController, name), players))
    mass_minimal.player_queues = MagicMock()
    mass_minimal.player_queues.get.return_value = None
    mass_minimal.tasks = MagicMock()
    mass_minimal.tasks.get_tasks_by_metadata.return_value = []
    mass_minimal.translations._source = build_translations_source()
    try:
        yield mass_minimal
    finally:
        for flow in list(mass_minimal.config._setup_flows.values()):
            await mass_minimal.config._abort_flow(flow, reason="aborted")
        if (sweep_handle := mass_minimal.config._flow_sweep_handle) is not None:
            sweep_handle.cancel()


def _add_provider(
    mass: MusicAssistant,
    instance_id: str = INSTANCE_ID,
    *,
    domain: str = DOMAIN,
    provider_type: ProviderType = ProviderType.MUSIC,
    loaded: bool = True,
    last_error: ProviderError | None = None,
    problems: list[TroubleshootProblem] | None = None,
    owner: str | None = None,
    values: dict[str, ConfigValueType] | None = None,
) -> _TestMusicProvider | None:
    """Add a provider with a stored config, loaded unless it says otherwise."""
    manifest = ProviderManifest(
        type=provider_type,
        domain=domain,
        name="Test Music",
        description="",
        codeowners=[],
        multi_instance=True,
        has_setup_flow=True,
    )
    mass._provider_manifests[domain] = manifest
    raw_conf = {
        "type": provider_type.value,
        "domain": domain,
        "instance_id": instance_id,
        "enabled": True,
        "name": INSTANCE_NAME,
        "values": values or {},
        "last_error": last_error.to_dict() if last_error else None,
        "access": (
            ProviderAccess(owner=owner, sharing=ProviderSharing.PRIVATE).to_dict()
            if owner
            else None
        ),
    }
    mass.config.set(f"{CONF_PROVIDERS}/{instance_id}", raw_conf)
    if not loaded:
        return None
    provider = _TestMusicProvider(
        mass,
        manifest,
        cast("ProviderConfig", ProviderConfig.parse(DEFAULT_PROVIDER_CONFIG_ENTRIES, raw_conf)),
        {ProviderFeature.LIBRARY_ARTISTS, ProviderFeature.LIBRARY_TRACKS},
    )
    provider.available = True
    provider.problems = problems or []
    provider.update_config = AsyncMock()  # type: ignore[method-assign]
    mass._providers[instance_id] = provider
    return provider


def _attach_player(mass: MusicAssistant) -> None:
    """Attach a player with a native protocol, both with a stored config."""
    player, _ = attach_on_config(mass, "test_players", "own_1", "Kitchen", player_id=PLAYER_ID)
    mass.config.create_player_record(
        PLAYER_ID, provider="test_players", player_type=PlayerType.PLAYER, default_name=None
    )
    mass.config.create_protocol_record(
        "own_1",
        provider="test_players",
        player_id=PLAYER_ID,
        role=ProtocolRole.NATIVE,
        default_name=None,
    )
    player.refresh_state(signal_event=False)


def _options(step: SetupFlowStep, key: str) -> list[ConfigValueType]:
    """Return the values of the options of an entry of a step."""
    entry = next(entry for entry in step.entries if entry.key == key)
    return [option.value for option in entry.options]


def _labels(step: SetupFlowStep) -> list[str]:
    """Return the keys of the labels of a step."""
    return [entry.key for entry in step.entries if entry.type == ConfigEntryType.LABEL]


async def _start_at_provider(mass: MusicAssistant, problem: str) -> SetupFlowStep:
    """Start the troubleshooter at the provider and pick a problem."""
    step = await mass.config.troubleshoot(instance_id=INSTANCE_ID)
    assert step.step_id == "provider_problem"
    return await mass.config.submit_setup_flow(step.flow_id, {CONF_PROBLEM: problem})


@pytest.mark.parametrize(
    ("role", "own_source", "areas"),
    [
        (UserRole.ADMIN, False, ALL_AREAS),
        # a member troubleshoots its own music sources, never the players
        (UserRole.USER, True, ["provider", "other"]),
        (UserRole.USER, False, ["other"]),
        # a service account changes players, and owns no music source
        (UserRole.SERVICE, False, ["player", "other"]),
    ],
)
async def test_areas_offered_per_caller(
    mass: MusicAssistant, role: str, own_source: bool, areas: list[str]
) -> None:
    """The first step offers the areas the caller may act on."""
    _attach_player(mass)
    _add_provider(mass, owner=OWNER_ID if own_source else None)
    set_current_user(User(user_id=OWNER_ID, username=OWNER_ID, role=role))

    step = await mass.config.troubleshoot()

    assert step.type == FlowStepType.FORM
    assert step.step_id == "area"
    assert step.translation_owner == "core.config"
    assert _options(step, CONF_AREA) == areas


async def test_member_may_not_start_at_a_player(mass: MusicAssistant) -> None:
    """A member may not troubleshoot a player, which changes the settings of the player."""
    _attach_player(mass)
    set_current_user(User(user_id=OWNER_ID, username=OWNER_ID, role=UserRole.USER))

    with pytest.raises(InsufficientPermissions):
        await mass.config.troubleshoot(player_id=PLAYER_ID)


async def test_member_starts_at_its_own_source_only(mass: MusicAssistant) -> None:
    """A member may troubleshoot a music source it owns, not that of someone else."""
    _add_provider(mass, owner=OWNER_ID)
    _add_provider(mass, OTHER_INSTANCE_ID, owner=OTHER_ID)
    set_current_user(User(user_id=OWNER_ID, username=OWNER_ID, role=UserRole.USER))

    step = await mass.config.troubleshoot(instance_id=INSTANCE_ID)

    assert step.step_id == "provider_problem"
    assert mass.config.get_setup_flow_access(step.flow_id) is not None
    with pytest.raises(InsufficientPermissions):
        await mass.config.troubleshoot(instance_id=OTHER_INSTANCE_ID)


async def test_member_may_not_pick_a_source_it_does_not_own(mass: MusicAssistant) -> None:
    """A source of someone else is not offered, and picking it anyway aborts the flow."""
    _add_provider(mass, owner=OWNER_ID)
    _add_provider(mass, OTHER_INSTANCE_ID, owner=OTHER_ID)
    set_current_user(User(user_id=OWNER_ID, username=OWNER_ID, role=UserRole.USER))
    step = await mass.config.troubleshoot()
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_AREA: "provider"})

    assert _options(step, CONF_PROVIDER) == [INSTANCE_ID, "not_listed"]
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_PROVIDER: OTHER_INSTANCE_ID})

    assert step.type == FlowStepType.ABORT


async def test_alias_starts_at_the_player(mass: MusicAssistant) -> None:
    """The players command starts the same flow at the player, for its own scope."""
    _attach_player(mass)

    step = await mass.config.troubleshoot_player(PLAYER_ID)

    assert step.step_id == "problem"
    assert step.translation_owner == "core.config"
    access = mass.config.get_setup_flow_access(step.flow_id)
    assert access is not None
    assert access.required_scope == Scope.CONFIG_PLAYERS_WRITE


async def test_pick_a_player_then_its_problem(mass: MusicAssistant) -> None:
    """The player area lists the players and starts the troubleshooter of the one picked."""
    _attach_player(mass)
    step = await mass.config.troubleshoot()
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_AREA: "player"})

    assert step.step_id == "pick_player"
    assert _options(step, CONF_PLAYER) == [PLAYER_ID, "not_listed"]
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_PLAYER: PLAYER_ID})

    assert step.step_id == "problem"


async def test_start_at_the_player_area(mass: MusicAssistant) -> None:
    """The player area starts at picking the player, for the scope to change players."""
    _attach_player(mass)

    step = await mass.config.troubleshoot(area="player")

    assert step.step_id == "pick_player"
    assert _options(step, CONF_PLAYER) == [PLAYER_ID, "not_listed"]
    access = mass.config.get_setup_flow_access(step.flow_id)
    assert access is not None
    assert access.required_scope == Scope.CONFIG_PLAYERS_WRITE


async def test_member_may_not_start_at_the_player_area(mass: MusicAssistant) -> None:
    """A member may not start at the players, which it may not change."""
    _attach_player(mass)
    set_current_user(User(user_id=OWNER_ID, username=OWNER_ID, role=UserRole.USER))

    with pytest.raises(InsufficientPermissions):
        await mass.config.troubleshoot(area="player")


async def test_start_at_the_provider_area(mass: MusicAssistant) -> None:
    """The provider area starts at picking the provider."""
    _add_provider(mass)

    step = await mass.config.troubleshoot(area="provider")

    assert step.step_id == "pick_provider"
    assert _options(step, CONF_PROVIDER) == [INSTANCE_ID, "not_listed"]


@pytest.mark.parametrize(
    "kwargs",
    [{"area": "other"}, {"area": "player", "player_id": PLAYER_ID}],
)
async def test_invalid_start_is_refused(mass: MusicAssistant, kwargs: dict[str, str]) -> None:
    """An unknown area, or more than one place to start at, is refused."""
    _attach_player(mass)

    with pytest.raises(InvalidDataError):
        await mass.config.troubleshoot(**kwargs)


async def test_player_not_listed_offers_failing_player_providers(mass: MusicAssistant) -> None:
    """A player that is not found leads to a player provider that failed to load."""
    _add_provider(
        mass,
        "test_players--cccc",
        domain="test_players",
        provider_type=ProviderType.PLAYER,
        loaded=False,
        last_error=ProviderError(error_code=999, message="Port in use"),
    )
    step = await mass.config.troubleshoot()
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_AREA: "player"})
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_PLAYER: "not_listed"})

    assert step.step_id == "player_providers"
    assert _options(step, CONF_PLAYER_PROVIDER) == ["test_players--cccc", "not_listed"]
    step = await mass.config.submit_setup_flow(
        step.flow_id, {CONF_PLAYER_PROVIDER: "test_players--cccc"}
    )

    # the provider failed to load, so it offers nothing besides its error
    assert step.step_id == "provider_problem"
    assert _options(step, CONF_PROBLEM) == ["provider_error", "not_listed"]


async def test_player_not_listed_explains_discovery_then_reports(mass: MusicAssistant) -> None:
    """Without a failing player provider it explains how players are found, then reports."""
    _add_provider(mass, "test_players", domain="test_players", provider_type=ProviderType.PLAYER)
    step = await mass.config.troubleshoot()
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_AREA: "player"})
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_PLAYER: "not_listed"})

    assert step.step_id == "player_not_found"
    assert step.entries == []
    step = await mass.config.submit_setup_flow(step.flow_id, {})

    assert step.step_id == REPORT_STEP_ID
    assert step.result == {
        "player_id": "",
        "domain": "",
        "instance_id": "",
        "problem": "player_not_found",
        "summary": "My player is not found",
        "details": "Player providers: Test Music",
    }


async def test_something_else_reports_without_a_provider(mass: MusicAssistant) -> None:
    """A problem about something else goes to the report, which names no provider."""
    step = await mass.config.troubleshoot()
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_AREA: "other"})

    assert step.type == FlowStepType.FINISH
    assert step.step_id == REPORT_STEP_ID
    assert step.result is not None
    assert set(step.result.values()) == {""}


async def test_provider_problems_offered(mass: MusicAssistant) -> None:
    """A loaded music source offers its library, the problems it declares and the report."""
    _add_provider(mass, problems=[TroubleshootProblem("slow", settings={"quality": "low"})])

    step = await mass.config.troubleshoot(instance_id=INSTANCE_ID)

    assert step.translation_params == ["Test Music"]
    assert _options(step, CONF_PROBLEM) == ["library_missing", "slow", "not_listed"]
    # the provider labels the problems it declares, its strings falling back to the common ones
    (entry,) = step.entries
    assert entry.translation_owner == f"provider.{DOMAIN}"


async def test_auth_error_hands_over_to_reconfigure(mass: MusicAssistant) -> None:
    """A provider that has to sign in again hands over to its reconfigure flow."""
    _add_provider(
        mass,
        loaded=False,
        last_error=ProviderError(error_code=LoginFailed.error_code, message="Bad password"),
    )

    step = await _start_at_provider(mass, "provider_error")

    assert step.type == FlowStepType.FINISH
    assert step.step_id == "reconfigure"
    assert step.result == {"instance_id": INSTANCE_ID}


async def test_rate_limited_explains_it_clears_by_itself(mass: MusicAssistant) -> None:
    """A rate limited provider gets an explanation, and is not reloaded or reported."""
    _add_provider(
        mass,
        loaded=False,
        last_error=ProviderError(
            error_code=999, message="Rate limit reached", translation_key="rate_limited_minutes"
        ),
    )
    load_provider_config = AsyncMock()
    mass.load_provider_config = load_provider_config  # type: ignore[method-assign]

    step = await _start_at_provider(mass, "provider_error")

    assert step.step_id == "rate_limited"
    load_provider_config.assert_not_awaited()


async def test_other_error_reloads_and_is_fixed(mass: MusicAssistant) -> None:
    """A provider with another error is reloaded, and ends on a fixed step once it loads."""
    _add_provider(mass, loaded=False, last_error=ProviderError(error_code=999, message="Timed out"))

    async def _load(_config: ProviderConfig) -> None:
        mass.config.update_provider_last_error(INSTANCE_ID, None)
        _add_provider(mass)

    mass.load_provider_config = AsyncMock(side_effect=_load)  # type: ignore[method-assign]

    step = await _start_at_provider(mass, "provider_error")
    # the reload runs behind a progress step
    if step.type == FlowStepType.PROGRESS:
        await mass.config._setup_flows[step.flow_id].session.wait_for_step_change(5)
        step = await mass.config.get_setup_flow(step.flow_id)

    assert step.step_id == "fixed"
    assert step.result == {"instance_id": INSTANCE_ID}


async def test_other_error_that_stays_reports_the_provider(mass: MusicAssistant) -> None:
    """A provider that still fails after the reload is reported, without personal details."""
    _add_provider(mass, loaded=False, last_error=ProviderError(error_code=999, message="Timed out"))

    async def _load(_config: ProviderConfig) -> None:
        mass.config.update_provider_last_error(
            INSTANCE_ID,
            ProviderError(error_code=999, message="Account alice@example.com is blocked"),
        )
        raise RuntimeError("blocked")

    mass.load_provider_config = AsyncMock(side_effect=_load)  # type: ignore[method-assign]
    step = await mass.config.troubleshoot(instance_id=INSTANCE_ID)
    flow = mass.config._setup_flows[step.flow_id]

    await mass.config.submit_setup_flow(step.flow_id, {CONF_PROBLEM: "provider_error"})
    while (current := flow.session.current_step) is not None and current.type not in (
        FlowStepType.FINISH,
        FlowStepType.ABORT,
    ):
        await flow.session.wait_for_step_change(5)
    step = cast("SetupFlowStep", flow.session.current_step)

    assert step.step_id == REPORT_STEP_ID
    assert step.result is not None
    assert step.result["domain"] == DOMAIN
    assert step.result["instance_id"] == INSTANCE_ID
    assert step.result["problem"] == "provider_error"
    assert step.result["summary"] == "It shows an error or does not work"
    details = step.result["details"]
    assert details.splitlines()[:3] == ["Provider: Test Music", "Status: error", "Error code: 999"]
    assert "alice@example.com" not in details
    assert INSTANCE_NAME not in details


async def test_library_sync_switched_off_offers_to_switch_it_on(mass: MusicAssistant) -> None:
    """A media type whose sync is off is offered with the switch on, which is saved."""
    _add_provider(mass, values={"library_sync_tracks": False})
    step = await _start_at_provider(mass, "library_missing")

    assert step.step_id == "library_media_type"
    assert _options(step, CONF_MEDIA_TYPE) == ["artist", "track"]
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_MEDIA_TYPE: "track"})

    assert step.step_id == "library_sync"
    entries = {entry.key: entry.value for entry in step.entries[1:]}
    assert entries == {"library_sync_tracks": True}
    step = await mass.config.submit_setup_flow(step.flow_id, entries)

    assert step.step_id == PROVIDER_SAVED_STEP_ID
    assert step.result == {"instance_id": INSTANCE_ID}
    assert mass.config.get_raw_provider_config_value(INSTANCE_ID, "library_sync_tracks") is True


@pytest.mark.parametrize(
    ("action", "finish_step"), [("retry", "sync_retried"), ("not_listed", REPORT_STEP_ID)]
)
async def test_failed_sync_shows_its_failures_and_offers_a_retry(
    mass: MusicAssistant, action: str, finish_step: str
) -> None:
    """A failed sync shows what went wrong and runs again on request, or is reported."""
    _add_provider(mass)
    task = BackgroundTask(
        name="Sync tracks",
        id=f"music_sync_{INSTANCE_ID}_track",
        status=TaskStatus.PARTIAL_SUCCESS,
        failure_messages=["Track 12 could not be read"],
    )
    mass.tasks.get_tasks_by_metadata.return_value = [task]  # type: ignore[attr-defined]
    step = await _start_at_provider(mass, "library_missing")
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_MEDIA_TYPE: "track"})

    assert step.step_id == "library_sync_failed"
    failures = next(entry for entry in step.entries if entry.key == CONF_SYNC_FAILURES)
    assert failures.translation_params == ["- Track 12 could not be read"]
    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_SYNC_ACTION: action})

    assert step.step_id == finish_step
    retry_task = cast("MagicMock", mass.tasks.retry_task)
    if action == "retry":
        retry_task.assert_called_once_with(task.id)
    else:
        retry_task.assert_not_called()
        assert step.result is not None
        assert "Last sync: partial_success" in step.result["details"]


async def test_running_sync_explains_the_items_still_come(mass: MusicAssistant) -> None:
    """A sync that runs right now ends on a step that explains it."""
    _add_provider(mass)
    mass.tasks.get_tasks_by_metadata.return_value = [  # type: ignore[attr-defined]
        BackgroundTask(name="Sync tracks", status=TaskStatus.RUNNING)
    ]
    step = await _start_at_provider(mass, "library_missing")

    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_MEDIA_TYPE: "track"})

    assert step.step_id == "sync_running"


async def test_library_without_a_cause_reports(mass: MusicAssistant) -> None:
    """A sync that is on and did not fail leaves nothing to suggest, so it is reported."""
    _add_provider(mass)
    step = await _start_at_provider(mass, "library_missing")

    step = await mass.config.submit_setup_flow(step.flow_id, {CONF_MEDIA_TYPE: "artist"})

    assert step.step_id == REPORT_STEP_ID
    assert step.result is not None
    assert step.result["problem"] == "library_missing"


async def test_declared_problem_offers_the_proposed_value(mass: MusicAssistant) -> None:
    """A problem the provider declares offers its setting at the proposed value, and saves it."""
    _add_provider(mass, problems=[TroubleshootProblem("slow", settings={"quality": "low"})])
    step = await _start_at_provider(mass, "slow")

    assert step.step_id == "change_settings"
    hint = step.entries[0]
    assert hint.key == "troubleshoot_slow"
    assert hint.translation_owner == f"provider.{DOMAIN}"
    entries = {entry.key: entry.value for entry in step.entries[1:]}
    assert entries == {"quality": "low"}
    step = await mass.config.submit_setup_flow(step.flow_id, entries)

    assert step.step_id == PROVIDER_SAVED_STEP_ID
    assert mass.config.get_raw_provider_config_value(INSTANCE_ID, "quality") == "low"


async def test_declared_problem_already_in_effect_reports(mass: MusicAssistant) -> None:
    """A declared problem whose proposed value is in effect already goes to the report."""
    _add_provider(
        mass,
        values={"quality": "low"},
        problems=[TroubleshootProblem("slow", settings={"quality": "low"})],
    )

    step = await _start_at_provider(mass, "slow")

    assert step.step_id == REPORT_STEP_ID
    assert step.result is not None
    assert step.result["problem"] == "slow"
    assert "quality: low" in step.result["details"]


async def test_declared_problem_lets_the_user_set_a_value(mass: MusicAssistant) -> None:
    """A setting without a proposed value is offered at its current value for the user to set."""
    _add_provider(
        mass,
        values={"delay": 20},
        problems=[TroubleshootProblem("late", settings={"delay": None, "missing": "x"})],
    )
    step = await _start_at_provider(mass, "late")

    assert {entry.key: entry.value for entry in step.entries[1:]} == {"delay": 20}
    step = await mass.config.submit_setup_flow(step.flow_id, {"delay": 45})

    assert step.step_id == PROVIDER_SAVED_STEP_ID
    assert mass.config.get_raw_provider_config_value(INSTANCE_ID, "delay") == 45
