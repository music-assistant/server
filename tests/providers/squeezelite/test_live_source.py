"""Tests for a live source (like Spotify Connect) on squeezelite players on a running server."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aioslimproto.models import EventType as SlimEventType
from aioslimproto.models import MediaDetails, SlimEvent
from music_assistant_models.enums import IdentifierType, PlayerFeature
from music_assistant_models.streamdetails import StreamMetadata

from music_assistant.providers.squeezelite.provider import SqueezelitePlayerProvider
from tests.scenarios.test_paused_live_source import INSTANCE_ID, SOURCE_ID, LiveSource

from .test_grouping import KITCHEN, _player_id, _squeezelite

if TYPE_CHECKING:
    from aioslimproto.models import MediaMetadata

    from music_assistant.providers.squeezelite.player import SqueezelitePlayer
    from tests.scenarios.harness import Scenario


@pytest.fixture
def live_source(scenario: Scenario, monkeypatch: pytest.MonkeyPatch) -> LiveSource:
    """Return a plugin with a live source the server knows."""
    return LiveSource(scenario, monkeypatch)


@pytest.mark.parametrize("kind", ["alone", "linked", "sync_group"])
async def test_the_track_of_a_live_source_reaches_the_client(
    scenario: Scenario, live_source: LiveSource, kind: str
) -> None:
    """
    The client shows the track a live source reports, with the position in that track.

    :param kind: A squeezelite player, one that is controlled over another protocol, or a
        Sync Group of one squeezelite player.
    """
    await scenario.add_provider("squeezelite")
    control = None
    if kind == "linked":
        wiim = await scenario.add_provider("wiim")
        control = wiim.protocol(
            "wiim_1",
            "Kitchen",
            identifiers={IdentifierType.MAC_ADDRESS: KITCHEN},
            supported_features={PlayerFeature.VOLUME_SET},
        )
        await scenario.register(control)
    protocol = await _squeezelite(scenario, KITCHEN, "Kitchen", "WiiM Player")
    _hold_media(protocol)
    await scenario.advance(20)
    player_id = _player_id(protocol)
    if control:
        assert scenario.player_of(control) == player_id
    if kind == "sync_group":
        group = await scenario.mass.players.create_group_player("sync_group", "Group", [player_id])
        await scenario.idle()
        player_id = group.player_id

    await live_source.play(player_id)
    _report(scenario, player_id, "Child in Time", position=100)
    await scenario.advance(5)

    shown = protocol.client.current_media
    assert shown is not None
    assert {key: shown.metadata.get(key) for key in ("title", "artist", "album", "duration")} == {
        "title": "Child in Time",
        "artist": "Deep Purple",
        "album": "In Rock",
        "duration": 617,
    }
    assert _position(scenario, protocol) == pytest.approx(105, abs=0.5)

    await live_source.pause(player_id)
    await scenario.advance(5)
    paused_at = _position(scenario, protocol)
    await scenario.advance(5)
    assert paused_at is not None
    assert _position(scenario, protocol) == paused_at

    await live_source.play(player_id)
    _report(scenario, player_id, "Speed King", position=10)
    await scenario.advance(5)
    shown = protocol.client.current_media
    assert shown is not None
    assert shown.metadata.get("title") == "Speed King"
    assert _position(scenario, protocol) == pytest.approx(15, abs=0.5)
    stop = await scenario.command(scenario.mass.players.cmd_stop(player_id))
    await scenario.advance(12)
    await stop


def _hold_media(protocol: SqueezelitePlayer) -> None:
    """Let the client of a protocol hold the media it was last told about, as a real one does."""
    client = cast("MagicMock", protocol.client)
    start = client.play_url.side_effect

    async def _play_url(*, url: str, metadata: MediaMetadata, **kwargs: Any) -> None:
        client.current_media = MediaDetails(url=url, metadata=metadata)
        await start(url=url, metadata=metadata, **kwargs)

    async def _update_metadata(metadata: MediaMetadata) -> None:
        client.current_media.metadata = metadata
        protocol.handle_slim_event(
            SlimEvent(type=SlimEventType.PLAYER_UPDATED, player_id=protocol.protocol_id)
        )

    client.play_url = AsyncMock(side_effect=_play_url)
    client.update_metadata = AsyncMock(side_effect=_update_metadata)


def _report(scenario: Scenario, player_id: str, title: str, position: int) -> None:
    """Let the live source on a player report the track it plays and the position in it."""
    scenario.mass.players.audio_sources.update_metadata(
        player_id,
        SOURCE_ID,
        INSTANCE_ID,
        StreamMetadata(
            title=title,
            artist="Deep Purple",
            album="In Rock",
            duration=617,
            elapsed_time=position,
            elapsed_time_last_updated=scenario.wall_time(),
        ),
    )


def _position(scenario: Scenario, protocol: SqueezelitePlayer) -> float | None:
    """Return the position the server tells the client of a protocol it is at."""
    provider = MagicMock(mass=scenario.mass)
    provider.bridge_manager.get_bridge.return_value = None
    provider.slimproto.get_player.return_value = protocol.client
    return SqueezelitePlayerProvider._lookup_elapsed(provider, protocol.protocol_id)
