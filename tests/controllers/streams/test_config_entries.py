"""Tests for the config entries of the streams controller."""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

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
