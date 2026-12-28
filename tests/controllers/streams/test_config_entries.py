"""Tests for the config entries of the streams controller."""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ProviderType

from music_assistant.controllers.streams.constants import CONF_ALBUM_SOURCE_ORDER

if TYPE_CHECKING:
    from music_assistant.controllers.streams.controller import StreamsController


async def test_config_entries_serialize_with_enum_defaults(
    streams_controller: StreamsController,
) -> None:
    """The entries the API serves for the streams settings serialize their Enum defaults."""
    entries = await streams_controller.mass.config.get_core_config_entries("streams")
    serialized = {entry["key"]: entry for entry in (entry.to_dict() for entry in entries)}

    enum_keys = []
    for entry in entries:
        # typed as plain config values, while a default can be an Enum member at runtime
        default_value: object = entry.default_value
        if not isinstance(default_value, Enum):
            continue
        enum_keys.append(entry.key)
        plain_value = default_value.value
        assert serialized[entry.key]["default_value"] == plain_value, entry.key
        assert type(serialized[entry.key]["default_value"]) is type(plain_value), entry.key
    assert enum_keys


async def test_album_sources_keep_the_order_chosen_in_settings(
    streams_controller: StreamsController,
) -> None:
    """Options follow display names while the saved preference follows instance ids."""
    config = streams_controller.mass.config
    accounts = [
        ProviderConfig(
            values={}, type=ProviderType.MUSIC, domain="music", instance_id="music--a", name="Zebra"
        ),
        ProviderConfig(
            values={}, type=ProviderType.MUSIC, domain="music", instance_id="music--b", name="alpha"
        ),
    ]
    with patch.object(config, "get_provider_configs", AsyncMock(return_value=accounts)):
        entries = await config.get_core_config_entries("streams")
        entry = next(entry for entry in entries if entry.key == CONF_ALBUM_SOURCE_ORDER)
        assert entry.default_value == []
        assert entry.multi_value
        assert [option.value for option in entry.options or []] == ["music--b", "music--a"]
        order = ["music--a", "music--b"]
        await config.save_core_config("streams", {CONF_ALBUM_SOURCE_ORDER: order})
        accounts[0].name = "Renamed"
        assert streams_controller.get_config_value(CONF_ALBUM_SOURCE_ORDER) == order
        await config.save_core_config("streams", {CONF_ALBUM_SOURCE_ORDER: []})
        assert streams_controller.get_config_value(CONF_ALBUM_SOURCE_ORDER) == []
