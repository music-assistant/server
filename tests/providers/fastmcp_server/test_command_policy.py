"""Command policy and config preflight contract tests."""

from __future__ import annotations

import ast
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, create_autospec

import pytest
from fastmcp.exceptions import ToolError
from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

import music_assistant
from music_assistant.providers.fastmcp_server.capabilities import Capability
from music_assistant.providers.fastmcp_server.command_policy import (
    CommandDecision,
    CommandPreflight,
    preflight_command,
    resolve_command_policy,
    revalidate_preflight_command_sync,
)
from music_assistant.providers.fastmcp_server.command_profiles import (
    COMMAND_PROFILES,
    CommandProfile,
)
from music_assistant.providers.fastmcp_server.policy import (
    PolicyMode,
    PolicyProfile,
    policy_snapshot,
)


def _current_ma_provider_entries_autospec() -> Any:
    """Return an autospec generated from MA's installed provider-entry API source."""
    source_path = Path(music_assistant.__file__).parent / "controllers" / "config" / "providers.py"
    source_tree = ast.parse(source_path.read_text())
    provider_mixin = next(
        node
        for node in source_tree.body
        if isinstance(node, ast.ClassDef) and node.name == "ProviderConfigMixin"
    )
    method = next(
        node
        for node in provider_mixin.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "get_provider_config_entries"
    )
    method.decorator_list = []
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            method,
        ],
        type_ignores=[],
    )
    namespace: dict[str, Any] = {}
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)  # noqa: S102
    return create_autospec(namespace[method.name], spec_set=True)


@pytest.mark.parametrize("command", ["player_queues/delete_item", "player_queues/clear"])
def test_direct_queue_deletes_require_only_the_delete_capability(command: str) -> None:
    """Queue deletion classification has no independent risk or confirmation gate."""
    decision = resolve_command_policy(command, "queues.control", profile=None)
    assert decision.required_capabilities == frozenset({str(Capability.DELETE_QUEUE)})
    assert decision.annotations == {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    }


@pytest.mark.parametrize("command", ["players/merge", "players/unlink_protocol"])
def test_player_merge_and_unlink_need_what_a_player_removal_needs(command: str) -> None:
    """Merging and unlinking change stored players, and a merge deletes one: as players/remove."""
    removal = resolve_command_policy("players/remove", Scope.CONFIG_PLAYERS_WRITE, None)
    decision = resolve_command_policy(command, Scope.CONFIG_PLAYERS_WRITE, None)

    assert decision.required_capabilities == frozenset({str(Capability.CONFIG_WRITE_PLAYER)})
    assert decision.required_capabilities == removal.required_capabilities
    assert decision.annotations == removal.annotations
    assert decision.annotations["destructiveHint"] is True
    assert not decision.hard_denied


def test_system_health_keeps_annotations_separate_from_capability() -> None:
    """Read-only behavior hints do not weaken a debug capability requirement."""
    decision = resolve_command_policy("fastmcp/debug/health", "system.read", profile=None)
    assert decision.required_capabilities == frozenset({str(Capability.DEBUG_PROVIDERS)})
    assert decision.annotations["readOnlyHint"] is True
    assert decision.annotations["destructiveHint"] is False
    assert decision.annotations["idempotentHint"] is True


@pytest.mark.parametrize(
    ("command", "capability"),
    [
        ("music/radios/radio_tracks", Capability.QUERY_LIBRARY),
        ("players/tts_engines", Capability.QUERY_PLAYERS),
    ],
)
def test_current_ma_read_commands_have_explicit_capabilities(
    command: str, capability: Capability
) -> None:
    """New authenticated MA readers remain visible without weakening fail-closed policy."""
    decision = resolve_command_policy(command, "read", profile=None)

    assert decision.hard_denied is False
    assert decision.required_capabilities == frozenset({str(capability)})
    assert decision.annotations == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }


def test_statistics_commands_are_read_only_library_queries() -> None:
    """Statistics endpoints expose only the caller's read-only library data."""
    decision = resolve_command_policy("statistics/top_items", "library.read", profile=None)

    assert decision.hard_denied is False
    assert decision.required_capabilities == frozenset({str(Capability.QUERY_LIBRARY)})
    assert decision.annotations == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }


def test_statistics_history_import_requires_write_capability() -> None:
    """Importing history must not be available to read-only MCP clients."""
    decision = resolve_command_policy("statistics/import_track_play", "library.write", profile=None)

    assert decision.hard_denied is False
    assert decision.required_capabilities == frozenset({str(Capability.EDIT_LIBRARY)})
    assert decision.annotations["readOnlyHint"] is False


def test_track_preview_is_hard_denied() -> None:
    """Provider preview URLs must not leave Music Assistant through MCP."""
    decision = resolve_command_policy("music/tracks/preview", "library.read", None)

    assert decision.hard_denied is True
    assert decision.required_capabilities == frozenset()


@pytest.mark.parametrize(
    "scope",
    [None, "", "*", "unknown", "users.read", "users.impersonate", "library.unheard_of"],
)
def test_unknown_command_without_mapped_scope_fails_closed(scope: str | None) -> None:
    """An unknown family with no scope, or one without a capability, stays hidden."""
    decision = resolve_command_policy("future/new_command", scope, None)
    assert decision.hard_denied is True
    assert decision.required_capabilities == frozenset()


@pytest.mark.parametrize(
    ("scope", "capability", "read_only"),
    [
        (Scope.LIBRARY_READ, Capability.QUERY_LIBRARY, True),
        (Scope.LIBRARY_WRITE, Capability.EDIT_LIBRARY, False),
        (Scope.LIBRARY_MANAGE, Capability.EDIT_LIBRARY, False),
        (Scope.PLAYERS_READ, Capability.QUERY_PLAYERS, True),
        (Scope.PLAYERS_CONTROL, Capability.CONTROL_PLAYERS, False),
        (Scope.QUEUES_READ, Capability.QUERY_QUEUE, True),
        (Scope.QUEUES_CONTROL, Capability.EDIT_QUEUE, False),
        (Scope.PROVIDERS_READ, Capability.DEBUG_PROVIDERS, True),
        (Scope.CONFIG_PLAYERS_READ, Capability.CONFIG_READ, True),
        (Scope.CONFIG_PROVIDERS_READ, Capability.CONFIG_READ, True),
        (Scope.CONFIG_CORE_READ, Capability.CONFIG_READ, True),
        (Scope.CONFIG_PLAYERS_WRITE, Capability.CONFIG_WRITE_PLAYER, False),
        (Scope.CONFIG_PROVIDERS_WRITE, Capability.CONFIG_WRITE_PROVIDER, False),
        (Scope.CONFIG_PROVIDERS_OWN, Capability.CONFIG_WRITE_PROVIDER, False),
        (Scope.CONFIG_CORE_WRITE, Capability.CONFIG_WRITE_CORE, False),
        (Scope.SYSTEM_READ, Capability.SYSTEM_ADMIN, False),
        (Scope.SYSTEM_MANAGE, Capability.SYSTEM_ADMIN, False),
    ],
)
def test_provider_registered_command_is_classified_by_its_scope(
    scope: Scope, capability: Capability, read_only: bool
) -> None:
    """A command outside every known family takes the capability of its declared scope."""
    decision = resolve_command_policy("future_provider/do_thing", scope, None)
    assert decision.hard_denied is False
    assert decision.required_capabilities == frozenset({str(capability)})
    assert decision.annotations["readOnlyHint"] is read_only
    assert decision.annotations["destructiveHint"] is (capability == Capability.SYSTEM_ADMIN)


@pytest.mark.parametrize(
    ("command", "scope", "capability"),
    [
        ("ambient_sounds/remove_sound", Scope.LIBRARY_WRITE, Capability.DELETE_LIBRARY),
        ("future_provider/clear_items", Scope.QUEUES_CONTROL, Capability.DELETE_QUEUE),
        ("future_provider/remove_link", Scope.PLAYERS_CONTROL, Capability.CONTROL_PLAYERS),
    ],
)
def test_destructive_provider_command_uses_the_scope_delete_capability(
    command: str, scope: Scope, capability: Capability
) -> None:
    """A destructive verb selects the scope's delete capability when it has one."""
    decision = resolve_command_policy(command, scope, None)
    assert decision.hard_denied is False
    assert decision.required_capabilities == frozenset({str(capability)})
    assert decision.annotations["destructiveHint"] is True


@pytest.mark.parametrize(
    ("command", "scope"),
    [
        ("future_provider/clear_cache", Scope.LIBRARY_READ),
        ("future_provider/remove_pairing", Scope.PLAYERS_READ),
    ],
)
def test_destructive_provider_command_never_falls_back_to_a_read_capability(
    command: str, scope: Scope
) -> None:
    """A read-only scope cannot guard a destructive command, so it stays hidden."""
    decision = resolve_command_policy(command, scope, None)
    assert decision.hard_denied is True


def test_tuple_scope_provider_command_uses_its_weakest_member() -> None:
    """MA grants a tuple scope when any member is held, so the weakest one classifies it."""
    decision = resolve_command_policy(
        "future_provider/peek", (Scope.SYSTEM_MANAGE, Scope.PLAYERS_READ), None
    )
    assert decision.required_capabilities == frozenset({str(Capability.QUERY_PLAYERS)})


def test_tuple_scope_with_unmapped_member_fails_closed() -> None:
    """One unmapped member leaves the command's real reach unknown."""
    decision = resolve_command_policy(
        "future_provider/peek", (Scope.PLAYERS_READ, Scope.USERS_MANAGE), None
    )
    assert decision.hard_denied is True


@pytest.mark.parametrize(
    ("command", "scope"),
    [
        ("smart_playlists/create", Scope.LIBRARY_WRITE),
        ("smart_playlists/generate", Scope.LIBRARY_WRITE),
        ("smart_playlists/update_rules", Scope.LIBRARY_WRITE),
    ],
)
def test_smart_playlist_writes_respect_a_denied_playlist_capability(
    command: str, scope: Scope
) -> None:
    """A library.write scope must not let playlist edits past a denied edit:playlists."""
    decision = resolve_command_policy(command, scope, None)
    snapshot = policy_snapshot(
        PolicyProfile.CUSTOM,
        {
            Capability.QUERY_LIBRARY: PolicyMode.ALLOW,
            Capability.EDIT_LIBRARY: PolicyMode.ALLOW,
            Capability.EDIT_PLAYLISTS: PolicyMode.DENY,
        },
    )
    assert decision.effective_mode(snapshot) is PolicyMode.DENY


@pytest.mark.parametrize(
    "command",
    ["smart_playlists/list", "smart_playlists/get_rules", "smart_playlists/preview_tracks"],
)
def test_smart_playlist_reads_need_only_library_query(command: str) -> None:
    """Reading smart playlist rules or previews stays a library query."""
    decision = resolve_command_policy(command, Scope.LIBRARY_READ, None)
    assert decision.required_capabilities == frozenset({str(Capability.QUERY_LIBRARY)})


@pytest.mark.parametrize("command", ["party/skip", "party/add_to_queue", "party/boost_queue_item"])
def test_party_playback_commands_respect_a_denied_playback_capability(command: str) -> None:
    """Party commands that skip or start playback need control:playback like core ones."""
    decision = resolve_command_policy(command, Scope.QUEUES_READ, None)
    snapshot = policy_snapshot(
        PolicyProfile.CUSTOM,
        {
            Capability.EDIT_QUEUE: PolicyMode.ALLOW,
            Capability.CONTROL_PLAYBACK: PolicyMode.DENY,
        },
    )
    assert decision.effective_mode(snapshot) is PolicyMode.DENY


@pytest.mark.parametrize(
    ("command", "capabilities"),
    [
        ("party/skip", {Capability.CONTROL_PLAYBACK}),
        ("party/add_to_queue", {Capability.EDIT_QUEUE, Capability.CONTROL_PLAYBACK}),
        ("party/boost_queue_item", {Capability.EDIT_QUEUE, Capability.CONTROL_PLAYBACK}),
    ],
)
def test_party_playback_command_capabilities(command: str, capabilities: set[Capability]) -> None:
    """Queue-changing party commands keep edit:queue on top of playback control."""
    decision = resolve_command_policy(command, Scope.QUEUES_READ, None)
    assert decision.required_capabilities == frozenset(str(c) for c in capabilities)


@pytest.mark.parametrize(
    "command",
    [
        "party/listen_in",
        "party/stop_listen_in",
        "party/can_listen_in",
        "music_quiz/listen_in",
        "music_quiz/stop_listen_in",
        "music_quiz/can_listen_in",
        "sendspin/pair_web_player",
    ],
)
def test_guest_player_commands_need_player_control(command: str) -> None:
    """Commands a guest reaches with a read scope still act on a player or the session."""
    decision = resolve_command_policy(command, Scope.PLAYERS_READ, None)
    assert decision.required_capabilities == frozenset({str(Capability.CONTROL_PLAYERS)})
    assert decision.annotations["readOnlyHint"] is False


def test_party_url_requires_system_admin() -> None:
    """The party URL mints a guest user and join code, so it is not a read."""
    decision = resolve_command_policy("party/url", Scope.PROVIDERS_READ, None)
    assert decision.required_capabilities == frozenset({str(Capability.SYSTEM_ADMIN)})
    assert decision.annotations["readOnlyHint"] is False


@pytest.mark.parametrize(
    ("command", "capability"),
    [
        ("yandex_station/say", Capability.CONTROL_PLAYERS),
        ("yandex_station/command", Capability.SYSTEM_ADMIN),
    ],
)
def test_yandex_station_commands(command: str, capability: Capability) -> None:
    """Free-text Alice commands reach the whole smart home, so they need system admin."""
    decision = resolve_command_policy(command, Scope.PLAYERS_CONTROL, None)
    assert decision.hard_denied is False
    assert decision.required_capabilities == frozenset({str(capability)})


@pytest.mark.parametrize(
    ("command", "scope", "capability"),
    [
        ("music/future_command", "library.read", Capability.QUERY_LIBRARY),
        ("player_queues/future_command", "queues.control", Capability.EDIT_QUEUE),
        ("config/core/future_command", "config.core.read", Capability.CONFIG_READ),
        ("players/cmd/future_command", "players.control", Capability.CONTROL_PLAYERS),
    ],
)
def test_unknown_descendant_of_known_family_uses_the_family_policy(
    command: str, scope: str, capability: Capability
) -> None:
    """The pin list is not a second allowlist; family policy classifies new descendants."""
    decision = resolve_command_policy(command, scope, None)
    assert decision.hard_denied is False
    assert decision.required_capabilities == frozenset({str(capability)})


@pytest.mark.parametrize("command", ["providers_elevated", "config/core_backup/read"])
def test_family_prefix_near_matches_fail_closed(command: str) -> None:
    """A command must match a complete family path segment, not only its text prefix."""
    decision = resolve_command_policy(command, None, None)
    assert decision.hard_denied is True


def test_exact_policy_precedes_profile_and_family_policy() -> None:
    """An ergonomic profile cannot weaken an exact destructive capability."""
    profile = CommandProfile(
        command="player_queues/clear",
        operation_override="control",
        annotations={"destructiveHint": False},
    )
    decision = resolve_command_policy("player_queues/clear", "queues.control", profile)
    assert decision.required_capabilities == frozenset({str(Capability.DELETE_QUEUE)})
    assert decision.annotations["destructiveHint"] is True


def test_safe_queue_extension_keeps_destructive_annotation_and_capability() -> None:
    """The safe-removal extension is controlled only by delete:queue mode."""
    decision = resolve_command_policy("fastmcp/queue/remove_items_safe", "queues.control", None)
    assert decision.required_capabilities == frozenset({str(Capability.DELETE_QUEUE)})
    assert decision.annotations["destructiveHint"] is True


def test_library_remove_with_curated_profile_stays_a_delete() -> None:
    """A curated profile cannot retag library removal as an edit."""
    decision = resolve_command_policy(
        "music/library/remove_item",
        "library.write",
        COMMAND_PROFILES["music/library/remove_item"],
    )
    assert decision.required_capabilities == frozenset({str(Capability.DELETE_LIBRARY)})


def test_curated_destructive_profiles_do_not_claim_write() -> None:
    """Remove, delete, and clear profiles advertise delete, not write."""
    verbs = frozenset({"clear", "delete", "remove", "reset", "revoke"})
    liars = [
        profile.command
        for profile in COMMAND_PROFILES.values()
        if {
            word
            for segment in profile.command.replace("-", "_").split("/")
            for word in segment.split("_")
        }
        & verbs
        and profile.operation_override == "write"
    ]
    assert liars == []


@pytest.mark.parametrize(
    "command", ["player_queues/save_as_playlist", "player_queues/add_to_playlist"]
)
def test_queue_to_playlist_commands_require_the_playlist_edit_capability(command: str) -> None:
    """Putting a queue into a playlist edits library playlists, not the queue."""
    decision = resolve_command_policy(command, "library.write", None)

    assert decision.required_capabilities == frozenset({str(Capability.EDIT_PLAYLISTS)})
    assert decision.hard_denied is False


def test_required_and_alternative_capabilities_have_distinct_mode_semantics() -> None:
    """Required capabilities combine while an any-of path picks its least restrictive mode."""
    decision = CommandDecision(
        annotations={},
        required_capabilities=frozenset(
            {str(Capability.QUERY_LIBRARY), str(Capability.CONFIG_READ)}
        ),
        alternative_capabilities=frozenset(
            {str(Capability.CONFIG_WRITE_PROVIDER), str(Capability.CONFIG_WRITE_PLAYER)}
        ),
    )
    snapshot = policy_snapshot(
        PolicyProfile.CUSTOM,
        {
            Capability.QUERY_LIBRARY: PolicyMode.ALLOW,
            Capability.CONFIG_READ: PolicyMode.CONFIRM,
            Capability.CONFIG_WRITE_PROVIDER: PolicyMode.DENY,
            Capability.CONFIG_WRITE_PLAYER: PolicyMode.ALLOW,
        },
    )
    assert decision.effective_mode(snapshot) is PolicyMode.CONFIRM


def test_provider_reload_uses_config_mode_without_mandatory_confirmation() -> None:
    """Native provider reload has no classifier-owned confirmation behavior."""
    decision = resolve_command_policy("config/providers/reload", "config.providers.write", None)

    assert decision.required_capabilities == frozenset({str(Capability.CONFIG_WRITE_PROVIDER)})
    assert decision.annotations == {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    }


@pytest.mark.parametrize(
    "command",
    [
        "auth/token/create",
        "auth/future_command",
        "dashboard/register",
        "dashboard/unregister",
    ],
)
def test_auth_and_dashboard_families_are_explicitly_hard_denied(command: str) -> None:
    """Credential and dashboard transport families remain unavailable under every policy."""
    decision = resolve_command_policy(command, "system.all", None)
    assert decision.hard_denied is True
    assert decision.required_capabilities == frozenset()


def test_nonregistration_dashboard_commands_require_system_admin() -> None:
    """Dashboard operations outside registration remain system-admin classified."""
    decision = resolve_command_policy("dashboard/show", "users.invite", None)
    assert decision.hard_denied is False
    assert decision.required_capabilities == frozenset({str(Capability.SYSTEM_ADMIN)})


@pytest.mark.parametrize("command", ["audio_analysis/coverage", "logging/get", "tasks/list"])
def test_system_command_families_require_system_admin(command: str) -> None:
    """System commands are decided solely by the system:admin capability mode."""
    decision = resolve_command_policy(command, "system.read", None)
    assert decision.hard_denied is False
    assert decision.required_capabilities == frozenset({str(Capability.SYSTEM_ADMIN)})


@pytest.mark.parametrize(
    ("command", "scope", "capability"),
    [
        ("players/cmd/play", "players.control", Capability.CONTROL_PLAYBACK),
        ("players/cmd/pause", "players.control", Capability.CONTROL_PLAYBACK),
        ("players/cmd/stop", "players.control", Capability.CONTROL_PLAYBACK),
        ("players/cmd/seek", "players.control", Capability.CONTROL_PLAYBACK),
        ("players/cmd/skip", "players.control", Capability.CONTROL_PLAYBACK),
        ("players/cmd/shuffle", "players.control", Capability.CONTROL_PLAYBACK),
        ("players/cmd/repeat", "players.control", Capability.CONTROL_PLAYBACK),
        ("player_queues/skip", "queues.control", Capability.CONTROL_PLAYBACK),
        ("player_queues/play_media", "queues.control", Capability.CONTROL_PLAYBACK),
        ("player_queues/play_index", "queues.control", Capability.CONTROL_PLAYBACK),
        ("players/cmd/play_announcement", "players.control", Capability.CONTROL_MEDIA),
        ("music/mark_played", "library.write", Capability.CONTROL_MEDIA),
        ("music/mark_unplayed", "library.write", Capability.CONTROL_MEDIA),
        ("players/cmd/volume_set", "players.control", Capability.CONTROL_VOLUME),
        ("players/cmd/group_volume", "players.control", Capability.CONTROL_VOLUME),
        ("players/cmd/group_volume_mute", "players.control", Capability.CONTROL_VOLUME),
    ],
)
def test_fine_grained_control_commands_use_their_named_capability(
    command: str,
    scope: str,
    capability: Capability,
) -> None:
    """Playback, media, and volume controls cannot bypass their Custom-policy mode."""
    decision = resolve_command_policy(command, scope, COMMAND_PROFILES.get(command))
    assert decision.required_capabilities == frozenset({str(capability)})


@pytest.mark.parametrize(
    ("command", "scope", "capability"),
    [
        ("music/search", "library.read", Capability.QUERY_LIBRARY),
        ("music/playlists/create_playlist", "library.write", Capability.EDIT_PLAYLISTS),
        (
            "music/playlists/remove_playlist_tracks",
            "library.write",
            Capability.DELETE_PLAYLISTS,
        ),
        ("players/cmd/volume_set", "players.control", Capability.CONTROL_VOLUME),
        ("player_queues/items", "queues.read", Capability.QUERY_QUEUE),
        ("config/core/save", "config.core.write", Capability.CONFIG_WRITE_CORE),
    ],
)
def test_longest_family_policy_assigns_required_capability(
    command: str, scope: str, capability: Capability
) -> None:
    """Family policy selects the narrow stable capability for each operation."""
    decision = resolve_command_policy(command, scope, None)
    assert decision.required_capabilities == frozenset({str(capability)})


def test_config_preflight_metadata_represents_alternatives_and_secret_escalation() -> None:
    """Task 3 can resolve setup-flow alternatives and secret writes per request."""
    flow = resolve_command_policy("config/flows/submit", None, None)
    save = resolve_command_policy("config/providers/save", "config.providers.write", None)
    assert flow.alternative_capabilities == frozenset(
        {str(Capability.CONFIG_WRITE_PROVIDER), str(Capability.CONFIG_WRITE_PLAYER)}
    )
    assert flow.secret_capability == str(Capability.CONFIG_WRITE_SECRET)
    assert save.secret_capability == str(Capability.CONFIG_WRITE_SECRET)


def _config_mass() -> SimpleNamespace:
    entries = [
        ConfigEntry(key="name", type=ConfigEntryType.STRING, label="Name"),
        ConfigEntry(key="token", type=ConfigEntryType.SECURE_STRING, label="Token"),
    ]
    config = SimpleNamespace(
        get_provider_config_entries=AsyncMock(return_value=entries),
        get_core_config_entries=AsyncMock(return_value=entries),
        get_player_config_entries=AsyncMock(return_value=entries),
    )
    return SimpleNamespace(config=config)


def _flow_mass(
    scope: str | None,
    entries: list[ConfigEntry],
) -> SimpleNamespace:
    """Build the current MA setup-flow API surface needed by request preflight."""
    config = SimpleNamespace(
        get_setup_flow_access=lambda _flow_id: (
            None if scope is None else SimpleNamespace(required_scope=scope)
        ),
        get_setup_flow=AsyncMock(return_value=SimpleNamespace(entries=entries)),
    )
    return SimpleNamespace(config=config)


async def test_secure_config_preflight_requires_independent_secret_tag() -> None:
    """Generic provider config-write permission cannot authorize a secret value."""
    mass = _config_mass()
    decision = resolve_command_policy("config/providers/save", "config.providers.write", None)
    arguments = {
        "provider_domain": "demo",
        "instance_id": "demo--1",
        "values": {"token": "secret"},
    }
    preflight = await preflight_command(mass, decision, arguments)
    assert preflight.additional_required == frozenset({str(Capability.CONFIG_WRITE_SECRET)})


async def test_nonsecret_config_preflight_needs_no_secret_tag() -> None:
    """Ordinary config writes remain authorized by their existing family toggle."""
    mass = _config_mass()
    decision = resolve_command_policy("config/providers/save", "config.providers.write", None)
    await preflight_command(
        mass,
        decision,
        {
            "provider_domain": "demo",
            "instance_id": "demo--1",
            "values": {"name": "Kitchen"},
        },
    )


async def test_provider_secure_config_read_uses_current_ma_entries_signature() -> None:
    """Provider secure reads use MA's instance-ID-only schema lookup contract."""
    entries = [ConfigEntry(key="token", type=ConfigEntryType.SECURE_STRING, label="Token")]
    getter = _current_ma_provider_entries_autospec()
    getter.return_value = entries
    config = SimpleNamespace()
    config.get_provider_config_entries = MethodType(getter, config)
    decision = resolve_command_policy("config/providers/get_value", "config.read", None)

    preflight = await preflight_command(
        SimpleNamespace(config=config), decision, {"instance_id": "demo--1", "key": "token"}
    )

    assert preflight.secure_config_value is True
    getter.assert_awaited_once_with(config, "demo--1")


@pytest.mark.parametrize(
    ("command", "arguments", "getter_name", "getter_arguments"),
    [
        (
            "config/core/get_value",
            {"domain": "webserver", "key": "token"},
            "get_core_config_entries",
            ("webserver",),
        ),
        (
            "config/players/get_value",
            {"player_id": "kitchen", "key": "token"},
            "get_player_config_entries",
            ("kitchen",),
        ),
    ],
)
async def test_secure_config_value_reads_retain_secure_preflight_state(
    command: str,
    arguments: dict[str, str],
    getter_name: str,
    getter_arguments: tuple[str, ...],
) -> None:
    """Every config value family masks keys declared as SECURE_STRING."""
    entries = [ConfigEntry(key="token", type=ConfigEntryType.SECURE_STRING, label="Token")]
    config = SimpleNamespace(
        get_core_config_entries=AsyncMock(return_value=entries),
        get_player_config_entries=AsyncMock(return_value=entries),
    )
    decision = resolve_command_policy(command, "config.read", None)

    preflight = await preflight_command(SimpleNamespace(config=config), decision, arguments)

    assert preflight.secure_config_value is True
    getter = getattr(config, getter_name)
    getter.assert_awaited_once_with(*getter_arguments)


async def test_nonsecure_config_value_read_retains_nonsecure_preflight_state() -> None:
    """Ordinary config values pass through unchanged."""
    config = SimpleNamespace(
        get_core_config_entries=AsyncMock(
            return_value=[ConfigEntry(key="name", type=ConfigEntryType.STRING, label="Name")]
        )
    )
    decision = resolve_command_policy("config/core/get_value", "config.core.read", None)

    preflight = await preflight_command(
        SimpleNamespace(config=config), decision, {"domain": "webserver", "key": "name"}
    )

    assert preflight.secure_config_value is False


async def test_runtime_string_secure_type_is_classified_secure() -> None:
    """Runtime string enum values cannot bypass secure-value masking."""
    runtime_type: Any = "secure_string"
    config = SimpleNamespace(
        get_core_config_entries=AsyncMock(
            return_value=[ConfigEntry(key="token", type=runtime_type, label="Token")]
        )
    )
    decision = resolve_command_policy("config/core/get_value", "config.core.read", None)

    preflight = await preflight_command(
        SimpleNamespace(config=config), decision, {"domain": "webserver", "key": "token"}
    )

    assert preflight.secure_config_value is True


async def test_unknown_runtime_config_type_fails_closed() -> None:
    """Unknown runtime config-entry types cannot be treated as nonsecure."""
    runtime_type: Any = "future-secret"
    config = SimpleNamespace(
        get_core_config_entries=AsyncMock(
            return_value=[ConfigEntry(key="token", type=runtime_type, label="Token")]
        )
    )
    decision = resolve_command_policy("config/core/get_value", "config.core.read", None)

    with pytest.raises(ToolError, match="Unable to classify config value"):
        await preflight_command(
            SimpleNamespace(config=config), decision, {"domain": "webserver", "key": "token"}
        )


async def test_unknown_config_value_key_fails_closed() -> None:
    """An unrecognized key cannot bypass secure-value classification."""
    config = SimpleNamespace(get_core_config_entries=AsyncMock(return_value=[]))
    decision = resolve_command_policy("config/core/get_value", "config.core.read", None)

    with pytest.raises(ToolError, match="Unable to classify config value"):
        await preflight_command(
            SimpleNamespace(config=config),
            decision,
            {"domain": "webserver", "key": "future-secret"},
        )


async def test_config_value_schema_failure_fails_closed() -> None:
    """Schema lookup failures cannot expose an unclassified value."""
    config = SimpleNamespace(
        get_player_config_entries=AsyncMock(side_effect=RuntimeError("player disappeared"))
    )
    decision = resolve_command_policy("config/players/get_value", "config.players.read", None)

    with pytest.raises(ToolError, match="Unable to classify config value"):
        await preflight_command(
            SimpleNamespace(config=config), decision, {"player_id": "missing", "key": "token"}
        )


async def test_secret_config_preflight_accepts_explicit_secret_tag() -> None:
    """The dedicated secret toggle authorizes secure config values."""
    mass = _config_mass()
    decision = resolve_command_policy("config/providers/save", "config.providers.write", None)
    await preflight_command(
        mass,
        decision,
        {
            "provider_domain": "demo",
            "instance_id": "demo--1",
            "values": {"token": "secret"},
        },
    )


async def test_provider_setup_flow_secret_requires_secret_tag() -> None:
    """A provider flow cannot submit a secure value without the orthogonal capability."""
    mass = _flow_mass(
        "config.providers.write",
        [ConfigEntry(key="token", type=ConfigEntryType.SECURE_STRING, label="Token")],
    )
    decision = resolve_command_policy("config/flows/submit", None, None)

    preflight = await preflight_command(
        mass, decision, {"flow_id": "provider-flow", "values": {"token": "secret"}}
    )
    assert preflight.additional_required == frozenset(
        {str(Capability.CONFIG_WRITE_PROVIDER), str(Capability.CONFIG_WRITE_SECRET)}
    )


async def test_provider_setup_flow_secret_accepts_provider_and_secret_tags() -> None:
    """A provider flow accepts secure values with both required permissions."""
    mass = _flow_mass(
        "config.providers.write",
        [ConfigEntry(key="token", type=ConfigEntryType.SECURE_STRING, label="Token")],
    )
    decision = resolve_command_policy("config/flows/submit", None, None)

    await preflight_command(
        mass, decision, {"flow_id": "provider-flow", "values": {"token": "secret"}}
    )


async def test_player_setup_flow_allows_player_only_nonsecret_write() -> None:
    """A player flow needs its own category capability, not the provider category."""
    mass = _flow_mass(
        "config.players.write",
        [ConfigEntry(key="name", type=ConfigEntryType.STRING, label="Name")],
    )
    decision = resolve_command_policy("config/flows/submit", None, None)

    await preflight_command(
        mass, decision, {"flow_id": "player-flow", "values": {"name": "Kitchen"}}
    )


async def test_setup_flow_rejects_the_wrong_config_category() -> None:
    """Provider flow submission cannot use the player-write permission."""
    mass = _flow_mass(
        "config.providers.write",
        [ConfigEntry(key="name", type=ConfigEntryType.STRING, label="Name")],
    )
    decision = resolve_command_policy("config/flows/submit", None, None)

    preflight = await preflight_command(
        mass, decision, {"flow_id": "provider-flow", "values": {"name": "Kitchen"}}
    )
    assert preflight.additional_required == frozenset({str(Capability.CONFIG_WRITE_PROVIDER)})


async def test_unknown_setup_flow_fails_closed() -> None:
    """A missing flow scope cannot become an unguarded config write."""
    mass = _flow_mass(None, [])
    decision = resolve_command_policy("config/flows/submit", None, None)

    with pytest.raises(ToolError, match="setup flow"):
        await preflight_command(mass, decision, {"flow_id": "missing-flow", "values": {}})


@pytest.mark.parametrize(
    ("command", "scope", "capability"),
    [
        ("config/providers/setup", Scope.CONFIG_PROVIDERS_OWN, Capability.CONFIG_WRITE_PROVIDER),
        ("config/providers/save", Scope.CONFIG_PROVIDERS_OWN, Capability.CONFIG_WRITE_PROVIDER),
        (
            "config/providers/share_candidates",
            (Scope.CONFIG_PROVIDERS_OWN, Scope.LIBRARY_WRITE),
            Capability.CONFIG_WRITE_PROVIDER,
        ),
        (
            "storage/info",
            (Scope.CONFIG_PROVIDERS_OWN, Scope.CONFIG_PROVIDERS_READ),
            Capability.CONFIG_READ,
        ),
        (
            "storage/network_shares/add",
            Scope.CONFIG_PROVIDERS_WRITE,
            Capability.CONFIG_WRITE_PROVIDER,
        ),
        (
            "storage/local_folders/remove",
            Scope.CONFIG_PROVIDERS_WRITE,
            Capability.CONFIG_WRITE_PROVIDER,
        ),
        ("streams/info", Scope.CONFIG_CORE_READ, Capability.CONFIG_READ),
    ],
)
def test_own_provider_scope_and_scope_tuples_are_classified(
    command: str, scope: Any, capability: Capability
) -> None:
    """Own-provider scopes, any-of scope tuples, and storage/stream commands map to config."""
    decision = resolve_command_policy(command, scope, profile=None)

    assert not decision.hard_denied
    assert decision.required_capabilities == frozenset({str(capability)})


@pytest.mark.parametrize("command", ["storage/network_shares/add", "storage/network_shares/update"])
async def test_network_share_password_requires_the_secret_write_capability(command: str) -> None:
    """A plaintext share password cannot be written with provider-config permission alone."""
    decision = resolve_command_policy(command, Scope.CONFIG_PROVIDERS_WRITE, None)
    arguments = {"name": "nas", "server": "nas.local", "share": "music", "password": "hunter2"}

    preflight = await preflight_command(SimpleNamespace(), decision, arguments)
    revalidated = revalidate_preflight_command_sync(
        SimpleNamespace(), decision, arguments, CommandPreflight()
    )

    assert decision.secret_capability == str(Capability.CONFIG_WRITE_SECRET)
    assert preflight.additional_required == frozenset({str(Capability.CONFIG_WRITE_SECRET)})
    assert revalidated.additional_required == frozenset({str(Capability.CONFIG_WRITE_SECRET)})


async def test_network_share_without_password_needs_no_secret_capability() -> None:
    """Share edits that carry no password stay under provider-config permission."""
    decision = resolve_command_policy(
        "storage/network_shares/update", Scope.CONFIG_PROVIDERS_WRITE, None
    )
    arguments = {"name": "nas", "server": "nas.local", "password": None}

    preflight = await preflight_command(SimpleNamespace(), decision, arguments)
    revalidated = revalidate_preflight_command_sync(
        SimpleNamespace(), decision, arguments, CommandPreflight()
    )

    assert preflight.additional_required == frozenset()
    assert revalidated.additional_required == frozenset()


@pytest.mark.parametrize(
    "command",
    ["music/recommendations", "music/recommendations/items", "music/recently_played_items"],
)
def test_former_metadata_tools_keep_the_metadata_capability(command: str) -> None:
    """Recommendations and recent playback stay behind query:metadata, not query:library."""
    decision = resolve_command_policy(command, Scope.LIBRARY_READ, None)

    assert decision.required_capabilities == frozenset({str(Capability.QUERY_METADATA)})


@pytest.mark.parametrize(
    ("scope", "capability"),
    [
        (Scope.CONFIG_PROVIDERS_OWN, Capability.CONFIG_WRITE_PROVIDER),
        (Scope.CONFIG_PROVIDERS_WRITE, Capability.CONFIG_WRITE_PROVIDER),
        (Scope.CONFIG_PLAYERS_WRITE, Capability.CONFIG_WRITE_PLAYER),
    ],
)
async def test_setup_flow_is_classified_through_mas_flow_access(
    scope: Scope, capability: Capability
) -> None:
    """Submit and abort read MA's real setup-flow access record, including own-provider flows."""
    from music_assistant.controllers.config.flows import SetupFlowAccess  # noqa: PLC0415

    config = SimpleNamespace(
        get_setup_flow_access=lambda _flow_id: SetupFlowAccess(required_scope=scope),
        get_setup_flow=AsyncMock(return_value=SimpleNamespace(entries=[])),
    )
    mass = SimpleNamespace(config=config)

    submit = await preflight_command(
        mass,
        resolve_command_policy("config/flows/submit", None, None),
        {"flow_id": "f1", "values": {"name": "x"}},
    )
    abort = await preflight_command(
        mass, resolve_command_policy("config/flows/abort", None, None), {"flow_id": "f1"}
    )

    assert submit.additional_required == frozenset({str(capability)})
    assert abort.additional_required == frozenset({str(capability)})


async def test_final_revalidation_keeps_the_async_classification_of_plain_config_values() -> None:
    """MA's config-entry getters are async, so the final seal reuses the fresh preflight result."""
    mass = _config_mass()
    read = resolve_command_policy("config/providers/get_value", "config.read", None)
    save = resolve_command_policy("config/providers/save", "config.providers.write", None)
    read_args = {"instance_id": "demo--1", "key": "name"}
    save_args = {"provider_domain": "demo", "instance_id": "demo--1", "values": {"name": "Kitchen"}}

    read_preflight = await preflight_command(mass, read, read_args)
    save_preflight = await preflight_command(mass, save, save_args)

    assert (
        revalidate_preflight_command_sync(mass, read, read_args, read_preflight).secure_config_value
        is False
    )
    assert (
        revalidate_preflight_command_sync(mass, save, save_args, save_preflight).additional_required
        == frozenset()
    )


async def test_final_revalidation_keeps_secret_values_protected() -> None:
    """A secure value stays masked and a secret write still needs the secret capability."""
    mass = _config_mass()
    read = resolve_command_policy("config/providers/get_value", "config.read", None)
    save = resolve_command_policy("config/providers/save", "config.providers.write", None)
    read_args = {"instance_id": "demo--1", "key": "token"}
    save_args = {"provider_domain": "demo", "instance_id": "demo--1", "values": {"token": "s"}}

    read_preflight = await preflight_command(mass, read, read_args)
    save_preflight = await preflight_command(mass, save, save_args)

    assert revalidate_preflight_command_sync(
        mass, read, read_args, read_preflight
    ).secure_config_value
    assert revalidate_preflight_command_sync(
        mass, save, save_args, save_preflight
    ).additional_required == frozenset({str(Capability.CONFIG_WRITE_SECRET)})


@pytest.mark.parametrize(
    ("favorite", "extra"),
    [(None, {str(Capability.DELETE_FAVORITES)}), (True, set()), (False, set())],
)
async def test_clearing_a_favorite_requires_the_delete_capability(
    favorite: bool | None, extra: set[str]
) -> None:
    """`set_item` with favorite=None clears the state, the same action as remove_item."""
    decision = resolve_command_policy("music/favorites/set_item", Scope.LIBRARY_WRITE, None)
    arguments = {"item": "library://track/1", "favorite": favorite}

    preflight = await preflight_command(SimpleNamespace(), decision, arguments)
    revalidated = revalidate_preflight_command_sync(
        SimpleNamespace(), decision, arguments, CommandPreflight()
    )

    assert decision.required_capabilities == frozenset({str(Capability.EDIT_FAVORITES)})
    assert preflight.additional_required == frozenset(extra)
    assert revalidated.additional_required == frozenset(extra)
