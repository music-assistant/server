"""Tests for the Provider base class serialization contract."""

from __future__ import annotations

import logging
from dataclasses import fields
from typing import cast
from unittest.mock import MagicMock

import pytest
from music_assistant_models.access import ProviderAccess
from music_assistant_models.enums import EventType, ProviderSharing, ProviderType
from music_assistant_models.errors import LoginFailed
from music_assistant_models.provider import ProviderInstance

from music_assistant.constants import VERBOSE_LOG_LEVEL
from music_assistant.models.provider import Provider
from tests.common import set_music_source_access


def _make_base_provider(log_level: str = "GLOBAL") -> Provider:
    """Construct a minimal base Provider with stubbed mass/manifest/config."""
    mass = MagicMock()
    manifest = MagicMock()
    manifest.type = ProviderType.MUSIC
    manifest.domain = "test_provider"
    config = MagicMock()
    config.name = "Test Provider"
    config.instance_id = "test_instance"
    config.get_value = MagicMock(return_value=log_level)
    return Provider(mass, manifest, config, supported_features=set())


def test_to_dict_matches_provider_instance_schema() -> None:
    """to_dict() emits the fields declared by the ProviderInstance model, and the owner."""
    result = _make_base_provider().to_dict()
    assert set(result) == {f.name for f in fields(ProviderInstance)} | {"owner"}
    # the served payload must also deserialize back into the model
    ProviderInstance.from_dict(result)


@pytest.mark.parametrize(
    ("provider_type", "access", "owner"),
    [
        pytest.param(
            ProviderType.MUSIC,
            ProviderAccess(owner="user-owner", sharing=ProviderSharing.EVERYONE),
            "user-owner",
            id="owned",
        ),
        pytest.param(
            ProviderType.MUSIC,
            ProviderAccess(sharing=ProviderSharing.EVERYONE),
            None,
            id="shared-without-owner",
        ),
        pytest.param(ProviderType.MUSIC, None, None, id="no-access-record"),
        pytest.param(ProviderType.PLAYER, None, None, id="player-provider"),
    ],
)
def test_to_dict_names_the_owner_of_a_music_source(
    provider_type: ProviderType, access: ProviderAccess | None, owner: str | None
) -> None:
    """Clients read who owns a music source from the provider itself."""
    provider = _make_base_provider()
    provider.manifest.type = provider_type
    set_music_source_access(cast("MagicMock", provider.mass), {"test_instance": access})

    result = provider.to_dict()

    assert "owner" in result
    assert result["owner"] == owner


def test_default_name_uses_instance_number_fallback() -> None:
    """A multi-instance provider without a custom postfix uses its instance number."""
    provider = _make_base_provider()
    provider.config.name = None
    provider.config.instance_id = "test_instance_2"
    provider.manifest.name = "Test Provider"
    cast("MagicMock", provider.mass.config.get).return_value = {
        "test_instance_1": {
            "domain": "test_provider",
            "instance_id": "test_instance_1",
        },
        "test_instance_2": {
            "domain": "test_provider",
            "instance_id": "test_instance_2",
        },
    }

    assert provider.default_name == "Test Provider [2]"


def test_signal_provider_event() -> None:
    """signal_provider_event() emits a PROVIDER_EVENT with the instance_id as object_id."""
    provider = _make_base_provider()
    provider.signal_provider_event({"foo": "bar"})
    cast("MagicMock", provider.mass).signal_event.assert_called_once_with(
        EventType.PROVIDER_EVENT, object_id="test_instance", data={"foo": "bar"}
    )


def test_signal_provider_event_with_sub_scope() -> None:
    """signal_provider_event() appends the sub_scope to the object_id."""
    provider = _make_base_provider()
    provider.signal_provider_event({"round": 1}, sub_scope="game_state")
    cast("MagicMock", provider.mass).signal_event.assert_called_once_with(
        EventType.PROVIDER_EVENT, object_id="test_instance/game_state", data={"round": 1}
    )


def test_unload_with_error_schedules_error_unload() -> None:
    """unload_with_error schedules unload_provider_with_error so the error is recorded."""
    provider = _make_base_provider()
    provider.unload_with_error("boom")
    mass = cast("MagicMock", provider.mass)
    mass.call_later.assert_called_once_with(
        1, mass.unload_provider_with_error, "test_instance", "boom"
    )


def test_unload_with_error_forwards_exception() -> None:
    """An exception is forwarded unchanged so its error code + localized message are preserved."""
    provider = _make_base_provider()
    err = LoginFailed("token revoked")
    provider.unload_with_error(err)
    mass = cast("MagicMock", provider.mass)
    mass.call_later.assert_called_once_with(
        1, mass.unload_provider_with_error, "test_instance", err
    )


async def test_config_change_arms_the_reload_under_the_load_task_id() -> None:
    """A config change arms the reload so a (re)load starting first cancels it."""
    provider = _make_base_provider()
    config = MagicMock()
    config.instance_id = "test_instance"
    await provider.update_config(config, {"values/some_setting"})
    mass = cast("MagicMock", provider.mass)
    mass.call_later.assert_called_once_with(
        1, mass.load_provider_config, config, task_id="load_provider_test_instance"
    )


def test_verbose_log_level_stays_scoped_to_the_provider() -> None:
    """A provider on VERBOSE logs its own records without un-gating unrelated loggers."""
    logging.addLevelName(VERBOSE_LOG_LEVEL, "VERBOSE")
    root_logger = logging.getLogger()
    # a library that never gets an explicit level, so it follows the root logger
    third_party_logger = logging.getLogger("test_unconfigured_library")
    emitted: list[str] = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            emitted.append(record.name)

    handler = _CaptureHandler()
    previous_root_level = root_logger.level
    root_logger.setLevel(logging.INFO)
    try:
        provider = _make_base_provider("VERBOSE")
        assert provider.logger.level == VERBOSE_LOG_LEVEL
        assert root_logger.level == logging.INFO
        assert not third_party_logger.isEnabledFor(logging.DEBUG)

        # the provider's own records must still reach the root handlers
        root_logger.addHandler(handler)
        provider.logger.log(VERBOSE_LOG_LEVEL, "verbose record")
        assert emitted == [provider.logger.name]
    finally:
        root_logger.removeHandler(handler)
        root_logger.setLevel(previous_root_level)
