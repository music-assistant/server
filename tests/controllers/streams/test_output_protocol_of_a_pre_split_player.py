"""Tests for the protocol the streams take their settings from, for a player from before the split."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import IdentifierType

from music_assistant.models.player_protocol import PlaybackQuirk

# the real server with fake providers, for a player whose id is also that of its protocol
from tests.scenarios.conftest import scenario  # noqa: F401
from tests.scenarios.harness import FakeProtocol

if TYPE_CHECKING:
    from tests.scenarios.harness import Scenario


@pytest.fixture(autouse=True)
def dlna_requires_content_length(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the fake DLNA protocols need a content length, and no other fake protocol."""
    monkeypatch.setattr(
        FakeProtocol,
        "default_playback_quirks",
        property(
            lambda protocol: (
                {PlaybackQuirk.REQUIRES_CONTENT_LENGTH}
                if protocol.provider.domain == "dlna"
                else set()
            )
        ),
    )


# a player from before the split keeps the id of its native protocol
PLAYER_ID = "RINCON_KITCHEN"
KITCHEN = {IdentifierType.MAC_ADDRESS: "54:78:C9:E6:0D:A0"}


async def _playing_through_dlna(
    scenario: Scenario,  # noqa: F811
) -> None:
    """Boot on a pre-split player with a DLNA protocol, and play to it through DLNA."""
    sonos = await scenario.add_provider("sonos")
    dlna = await scenario.add_provider("dlna")
    sonos.protocol(PLAYER_ID, "Kitchen", identifiers=KITCHEN)
    dlna.protocol("dlna_kitchen", "Kitchen", role="audio", identifiers=KITCHEN)
    scenario.set_present(PLAYER_ID, True)
    scenario.set_present("dlna_kitchen", True)
    await scenario.seed_pre_split_config(
        {
            PLAYER_ID: {
                "player_id": PLAYER_ID,
                "provider": sonos.instance_id,
                "player_type": "player",
                "enabled": True,
                "default_name": "Kitchen",
                "values": {"linked_protocol_ids": ["dlna_kitchen"]},
            },
            "dlna_kitchen": {
                "player_id": "dlna_kitchen",
                "provider": dlna.instance_id,
                "player_type": "protocol",
                "enabled": True,
                "default_name": "Kitchen",
                "values": {"protocol_parent_id": PLAYER_ID},
            },
        }
    )
    await scenario.idle()
    await scenario.configure_player(PLAYER_ID, preferred_output_protocol="dlna_kitchen")
    await scenario.play(PLAYER_ID)
    player = scenario.mass.players.get_player(PLAYER_ID)
    assert player is not None
    assert player.active_output_protocol == "dlna_kitchen"


async def test_announcement_is_served_with_the_content_length_of_the_output_that_renders(
    scenario: Scenario,  # noqa: F811
) -> None:
    """An announcement for the player is served as its rendering protocol expects."""
    await _playing_through_dlna(scenario)

    fixed_content_length = scenario.mass.streams._announcement_requires_content_length(
        PLAYER_ID,
        {
            "announcement_url": "",
            "pre_announce": False,
            "pre_announce_url": "",
            "announce_player_id": None,
        },
    )

    assert fixed_content_length is True
