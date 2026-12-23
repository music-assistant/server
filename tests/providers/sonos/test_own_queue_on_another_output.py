"""Tests for the streams of a Sonos speaker's own queue while its player selects another output."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

from aiosonos.api.models import SonosCapability
from music_assistant_models.enums import IdentifierType, PlaybackState, QueueOption

from music_assistant.controllers.streams.controller import (
    _resolve_queue_item,
    _resolve_queue_request,
)
from music_assistant.providers.sonos.player import SonosPlayer
from tests.providers.sonos.test_cloud_queue import _loads_into_a_session
from tests.providers.sonos.test_lifecycle import _Subscriptions
from tests.providers.sonos.test_member_queue_through_a_leader import _renderer_in

# the real server with fake speakers
from tests.scenarios.conftest import scenario  # noqa: F401
from tests.scenarios.harness import TEST_TRACK_URI
from tests.scenarios.test_grouping import GROUPING, _device, _load_music, _player_id

if TYPE_CHECKING:
    from aiosonos.api.models import DiscoveryInfo

    from music_assistant.providers.sonos.player import SonosQueueWindow
    from tests.scenarios.harness import FakeProtocol, Scenario

UID = "RINCON_F0F6C1AA000101400"
SPEAKER_A = {IdentifierType.MAC_ADDRESS: "F0:F6:C1:AA:00:01"}


async def _attach_speaker_a(scenario: Scenario) -> tuple[SonosPlayer, MagicMock]:  # noqa: F811
    """
    Attach Sonos speaker A, the way discovery sets it up, with a connection that answers.

    :return: The speaker, and the group its connection reports.
    """
    provider: Any = await scenario.add_provider("sonos")
    # the UPnP of all speakers, which the Sonos provider sets up
    provider.upnp = MagicMock()
    discovery_info = cast(
        "DiscoveryInfo",
        {
            "device": {
                "id": UID,
                "name": "Speaker A",
                "modelDisplayName": "Era 100",
                "capabilities": [SonosCapability.PLAYBACK],
                "deviceFeatures": [],
            }
        },
    )
    speaker = SonosPlayer(provider, UID, discovery_info=discovery_info)
    speaker.device_info.add_identifier(IdentifierType.IP_ADDRESS, "192.168.1.61")
    client = MagicMock()
    client.disconnect = AsyncMock()
    client.subscribe.side_effect = _Subscriptions()
    client.player.has_fixed_volume = False
    client.player.is_passive = False
    with (
        patch("music_assistant.providers.sonos.player.SonosLocalApiClient", return_value=client),
        patch.object(speaker, "_connect", AsyncMock()),
    ):
        await speaker.setup()
    speaker.connected = True
    speaker._attr_available = True
    speaker._attr_needs_poll = False
    speaker.update_state()
    await scenario.settle()
    return speaker, cast("MagicMock", client.player.group)


async def _airplay_of_a_and_a_receiver(scenario: Scenario) -> tuple[FakeProtocol, FakeProtocol]:  # noqa: F811
    """Attach the AirPlay protocol of speaker A, and a receiver that only groups over AirPlay."""
    airplay = await scenario.add_provider("airplay")
    airplay_a, receiver = (
        airplay.protocol(
            protocol_id,
            name,
            role="audio",
            identifiers=identifiers,
            supported_features=set(GROUPING),
            can_group_with={other},
        )
        for protocol_id, name, identifiers, other in (
            ("airplay_a", "Speaker A", SPEAKER_A, "airplay_receiver"),
            ("airplay_receiver", "Receiver", _device(30), "airplay_a"),
        )
    )
    for protocol in (airplay_a, receiver):
        await scenario.register(protocol)
    await scenario.idle()
    return airplay_a, receiver


async def _play_two_tracks_and_pause(
    scenario: Scenario,  # noqa: F811
    speaker: SonosPlayer,
    group: MagicMock,
) -> SonosQueueWindow:
    """
    Play two tracks of the queue of speaker A item by item, and pause it in place.

    :return: The window the speaker read at its load.
    """
    assert speaker.player is not None
    player_id = speaker.player.player_id
    queues = scenario.mass.player_queues
    await _load_music(scenario)
    for _ in range(2):
        await queues.play_media(player_id, TEST_TRACK_URI, option=QueueOption.ADD)
    windows: list[SonosQueueWindow] = []

    async def _read_window(*_args: object, item_id: str, **_kwargs: object) -> None:
        windows.append(await speaker.build_cloud_queue_window(item_id))

    _loads_into_a_session(group, _read_window)
    await scenario.command(queues.play_index(player_id, 0))
    await scenario.advance(1)
    # the speaker reports that it plays the first item
    group.playback_item_id = windows[-1].wire_ids[0]
    speaker._attr_playback_state = PlaybackState.PLAYING
    speaker._attr_current_media = windows[-1].items[0]
    speaker._attr_elapsed_time = 0
    speaker.update_state()
    await scenario.advance(5)
    group.pause = AsyncMock()
    await scenario.command(scenario.mass.players.cmd_pause(player_id))
    group.pause.assert_awaited_once()
    speaker._attr_playback_state = PlaybackState.PAUSED
    speaker.update_state()
    await scenario.advance(5)
    return windows[-1]


async def test_the_url_of_a_paused_own_queue_stays_with_the_speaker_on_another_output(
    scenario: Scenario,  # noqa: F811
) -> None:
    """
    A URL Sonos speaker A fetched for its own queue is served for it while AirPlay is selected.

    A plays two tracks of its own queue item by item and pauses in place. A receiver that only
    groups over AirPlay joins, so A's player selects its AirPlay output, while the Sonos speaker
    keeps its paused load. The next position under the URL it fetched is still told to the
    Sonos speaker, and a new window still holds both positions as items of their own.
    """
    speaker, group = await _attach_speaker_a(scenario)
    airplay_a, receiver = await _airplay_of_a_and_a_receiver(scenario)
    assert speaker.player is not None
    player_id = speaker.player.player_id
    assert _player_id(scenario, airplay_a) == player_id
    players, queues = scenario.mass.players, scenario.mass.player_queues
    queue_id = queues.queue_id_for(player_id)
    loaded = await _play_two_tracks_and_pause(scenario, speaker, group)
    assert len(loaded.items) == 2
    renderer_id = _renderer_in(loaded.items[1].uri)
    assert renderer_id == queue_id
    session_id = queues.queue_data(queue_id).session_id
    assert session_id is not None

    await scenario.command(
        players.cmd_set_members(player_id, player_ids_to_add=[_player_id(scenario, receiver)])
    )
    await scenario.advance(20)

    assert speaker.player.active_output_protocol == airplay_a.protocol_id
    # the Sonos speaker still holds its paused load, under the session it loaded
    group.play_cloud_queue.assert_awaited_once()
    group.stop.assert_not_called()
    assert (speaker.cloud_queue_id, speaker._loaded_session_id) == (queue_id, session_id)
    assert queues.queue_data(queue_id).session_id == session_id
    assert players.get_output_protocol(renderer_id) is speaker
    _, _, renderer = _resolve_queue_request(scenario.mass, queue_id, session_id, renderer_id)
    assert renderer is speaker
    served = {
        protocol: MagicMock(wraps=protocol.on_queue_position_served)
        for protocol in (speaker, airplay_a)
    }
    for protocol, on_position_served in served.items():
        protocol.on_queue_position_served = on_position_served  # type: ignore[method-assign]
    request = MagicMock(method="GET", match_info={"queue_index": "1"})
    item = _resolve_queue_item(scenario.mass, request, queue_id, renderer)
    served[speaker].assert_called_once_with(1, item.queue_item_id)
    served[airplay_a].assert_not_called()
    window = await speaker.build_cloud_queue_window(None)
    assert [media.uri for media in window.items] == [media.uri for media in loaded.items]
