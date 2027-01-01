"""Tests for what the diagnostics report tells about how the players get their audio."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from music_assistant_models.enums import IdentifierType
from music_assistant_models.player import DeviceInfo

from music_assistant.helpers.json import json_dumps
from music_assistant.models.player_protocol import PlaybackQuirk
from tests.scenarios.harness import FakeProtocol, Scenario

if TYPE_CHECKING:
    from collections.abc import Iterator

DECLARED = {PlaybackQuirk.REQUIRES_COMPLETE_FILES, PlaybackQuirk.FETCHES_FILES}


@pytest.fixture(autouse=True)
def declared_quirks() -> Iterator[None]:
    """Let every speaker of the scenario declare two quirks."""
    with patch.object(FakeProtocol, "default_playback_quirks", DECLARED):
        yield


async def _speaker(scenario: Scenario) -> FakeProtocol:
    """Return a DLNA speaker that is registered."""
    provider = await scenario.add_provider("dlna")
    speaker = provider.protocol(
        "dlna-b827eb0a1b2c",
        "Alices Bedroom",
        identifiers={
            IdentifierType.MAC_ADDRESS: "B8:27:EB:0A:1B:2C",
            IdentifierType.IP_ADDRESS: "192.168.1.23",
        },
    )
    speaker._attr_device_info = DeviceInfo(
        model="SYMFONISK Bookshelf",
        manufacturer="Sonos, Inc.",
        identifiers=dict(speaker.device_info.identifiers),
    )
    await scenario.register(speaker)
    await scenario.idle()
    return speaker


async def _player_entries(scenario: Scenario) -> list[dict[str, Any]]:
    """Return what the (sanitized) diagnostics report tells about each player."""
    task = await scenario.command(scenario.mass.diagnostics.get_report())
    # the report measures the lag of the event loop for a moment
    await scenario.advance(0.2)
    report = await task
    entries: list[dict[str, Any]] = report["sections"]["core.players"]["player_protocols"]
    return entries


async def test_a_player_is_reported_with_its_device_and_quirks(scenario: Scenario) -> None:
    """The report holds the make, model and quirks of a player, and nothing that is personal."""
    speaker = await _speaker(scenario)

    entries = await _player_entries(scenario)

    assert entries == [
        {
            "type": "player",
            "manufacturer": "Sonos, Inc.",
            "model": "SYMFONISK Bookshelf",
            "available": True,
            "protocols": [
                {
                    "domain": "dlna",
                    "role": "native",
                    "available": True,
                    "active": False,
                    "playback_quirks": ["fetches_files", "requires_complete_files"],
                }
            ],
        }
    ]
    assert speaker.player is not None
    text = json_dumps(entries).lower()
    for personal in (
        "Alices Bedroom",
        speaker.protocol_id,
        speaker.player.player_id,
        *speaker.device_info.identifiers.values(),
    ):
        assert personal.lower() not in text


@pytest.mark.parametrize(
    ("tried", "reported"),
    [
        (
            {PlaybackQuirk.REQUIRES_ZERO_WAV_DATA_SIZE, PlaybackQuirk.REQUIRES_CONTENT_LENGTH},
            ["requires_content_length", "requires_zero_wav_data_size"],
        ),
        (set(), []),
    ],
)
async def test_a_try_is_reported_next_to_the_declared_quirks(
    scenario: Scenario, tried: set[PlaybackQuirk], reported: list[str]
) -> None:
    """While the user tries other quirks, also none at all, the report holds both sets."""
    speaker = await _speaker(scenario)
    await scenario.mass.players.override_playback_quirks(speaker, tried)

    ((entry,),) = [player["protocols"] for player in await _player_entries(scenario)]

    assert entry["playback_quirks"] == reported
    assert entry["declared_playback_quirks"] == ["fetches_files", "requires_complete_files"]

    await scenario.mass.players.override_playback_quirks(speaker, set(DECLARED))

    ((entry,),) = [player["protocols"] for player in await _player_entries(scenario)]
    assert entry["playback_quirks"] == ["fetches_files", "requires_complete_files"]
    assert "declared_playback_quirks" not in entry


async def test_a_protocol_that_is_not_loaded_has_no_quirks(scenario: Scenario) -> None:
    """A player whose protocol is detached is still reported, without quirks."""
    await scenario.unregister(await _speaker(scenario))
    await scenario.idle()

    (player,) = await _player_entries(scenario)

    assert player["model"] == "SYMFONISK Bookshelf"
    assert [protocol["available"] for protocol in player["protocols"]] == [False]
    assert "playback_quirks" not in player["protocols"][0]
