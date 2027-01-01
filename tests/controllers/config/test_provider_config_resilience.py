"""
Regression tests for malformed provider config entries (issue #5728).

When a provider failed to load, its ``last_error`` was written back to the
provider config key. If the config had been removed in the meantime (e.g. the
user removed an unsupported provider while a load/retry was still in flight),
the underlying ``set`` helper auto-created the parent dict, leaving a stub entry
with no ``domain`` key. That stub then crashed ``get_provider_configs`` (and
therefore startup, via ``create_builtin_provider_config``) with
``KeyError: 'domain'``.

Two complementary fixes are covered here:
- ``update_provider_last_error`` and ``set_provider_default_name`` only write when the
  config still exists, so a removed provider is never resurrected as a domain-less stub
  (root cause).
- the ``migrate`` settings migration drops any pre-existing orphaned stubs left
  on disk by older versions, before they can reach the read path.
"""

from __future__ import annotations

from typing import Any

from music_assistant_models.config_entries import ProviderError
from music_assistant_models.errors import SetupFailedError

from music_assistant.constants import (
    CONF_AIRPLAY_SYNC_ADJUST_SIGN_MIGRATED,
    CONF_CAST_SENDSPIN_STATIC_DELAYS_MIGRATED,
    CONF_DSP_GAINS_MIGRATED,
    CONF_DSP_LIMITER_MIGRATED,
    CONF_LIBRARY_SYNC_SCHEDULE_MIGRATED,
    CONF_LOCAL_FILES_ALBUM_ARTIST_MIGRATED,
    CONF_LOCAL_FILES_FILE_NAMES_MIGRATED,
    CONF_LOCAL_FILES_FOLDER_NAMES_MIGRATED,
    CONF_MISSING_METADATA_SCAN_HOURLY_MIGRATED,
    CONF_PLAYER_SPLIT_SESSION_ONLY,
    CONF_PLAYER_SPLIT_TREE,
    CONF_PROVIDERS,
    CONF_SENDSPIN_ONE_OUTPUT_MIGRATED,
    CONF_SMART_FADES_BELOW_RECOMMENDED_MIGRATED,
)
from music_assistant.controllers.config.migrations import migrate
from music_assistant.mass import MusicAssistant


async def test_migrate_drops_orphaned_provider_stub() -> None:
    """A stored provider stub lacking a 'domain' key is removed by migration."""
    data: dict[str, Any] = {
        CONF_PROVIDERS: {
            "sonic_analysis--orphan": {"last_error": {"error_code": 999, "message": "x"}},
            "filesystem_local--1": {
                "domain": "filesystem_local",
                "type": "music",
                "instance_id": "filesystem_local--1",
            },
        }
    }
    assert await migrate(data) is True
    # the domain-less stub is gone, the valid entry is untouched
    assert "sonic_analysis--orphan" not in data[CONF_PROVIDERS]
    assert "filesystem_local--1" in data[CONF_PROVIDERS]


async def test_migrate_leaves_valid_provider_configs_alone() -> None:
    """Migration is a no-op for provider configs that all have a 'domain'."""
    data: dict[str, Any] = {
        CONF_DSP_GAINS_MIGRATED: True,
        CONF_DSP_LIMITER_MIGRATED: True,
        CONF_MISSING_METADATA_SCAN_HOURLY_MIGRATED: True,
        CONF_PROVIDERS: {
            "filesystem_local--1": {
                "domain": "filesystem_local",
                "type": "music",
                "instance_id": "filesystem_local--1",
            },
        },
        # the player configs are split already
        CONF_PLAYER_SPLIT_SESSION_ONLY: True,
        CONF_PLAYER_SPLIT_TREE: True,
        CONF_AIRPLAY_SYNC_ADJUST_SIGN_MIGRATED: True,
        CONF_SENDSPIN_ONE_OUTPUT_MIGRATED: True,
        CONF_CAST_SENDSPIN_STATIC_DELAYS_MIGRATED: True,
        CONF_SMART_FADES_BELOW_RECOMMENDED_MIGRATED: True,
        CONF_LOCAL_FILES_ALBUM_ARTIST_MIGRATED: True,
        CONF_LOCAL_FILES_FILE_NAMES_MIGRATED: True,
        CONF_LOCAL_FILES_FOLDER_NAMES_MIGRATED: True,
        CONF_LIBRARY_SYNC_SCHEDULE_MIGRATED: True,
    }
    assert await migrate(data) is False
    assert "filesystem_local--1" in data[CONF_PROVIDERS]


async def test_update_provider_last_error_ignores_removed_entry(
    mass_minimal: MusicAssistant,
) -> None:
    """Writing last_error must not resurrect a removed config as a domain-less stub."""
    config = mass_minimal.config
    instance = "sonic_analysis--xyz"
    # No config entry exists (it was removed).
    error = ProviderError(error_code=SetupFailedError.error_code, message="boom")
    config.update_provider_last_error(instance, error)
    assert config.get(f"{CONF_PROVIDERS}/{instance}") is None


async def test_update_provider_last_error_writes_when_entry_exists(
    mass_minimal: MusicAssistant,
) -> None:
    """When the config entry still exists, last_error is persisted as usual."""
    config = mass_minimal.config
    instance = "filesystem_local--1"
    config.set(
        f"{CONF_PROVIDERS}/{instance}",
        {"domain": "filesystem_local", "type": "music", "instance_id": instance},
    )
    error = ProviderError(error_code=SetupFailedError.error_code, message="boom")
    config.update_provider_last_error(instance, error)
    stored = config.get(f"{CONF_PROVIDERS}/{instance}/last_error")
    assert stored is not None
    assert stored["message"] == "boom"


async def test_set_provider_default_name_ignores_removed_entry(
    mass_minimal: MusicAssistant,
) -> None:
    """Writing the default name must not resurrect a removed config as a domain-less stub."""
    config = mass_minimal.config
    instance = "filesystem_local--xyz"
    # No config entry exists (it was removed).
    config.set_provider_default_name(instance, "Local files [Music]")
    assert config.get(f"{CONF_PROVIDERS}/{instance}") is None


async def test_set_provider_default_name_writes_when_entry_exists(
    mass_minimal: MusicAssistant,
) -> None:
    """When the config entry still exists, the default name is persisted as usual."""
    config = mass_minimal.config
    instance = "filesystem_local--1"
    config.set(
        f"{CONF_PROVIDERS}/{instance}",
        {"domain": "filesystem_local", "type": "music", "instance_id": instance},
    )
    config.set_provider_default_name(instance, "Local files [Music]")
    assert config.get(f"{CONF_PROVIDERS}/{instance}/default_name") == "Local files [Music]"
