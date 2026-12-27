"""Tests for a DLNA renderer attached to its player on a running server."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from async_upnp_client.client_factory import UpnpFactory
from async_upnp_client.exceptions import UpnpResponseError
from music_assistant_models.enums import IdentifierType, PlayerType, ProtocolRole
from music_assistant_models.player import DeviceInfo

from music_assistant.constants import (
    CONF_PLAYER_PROTOCOLS,
    CONF_PROTOCOL_IDENTIFIERS,
    MAIN_ZONE,
)
from music_assistant.controllers.players.protocol_linking import PLAYER_ID_PREFIX
from music_assistant.providers.dlna.player import DLNAPlayer, udn_identifiers
from tests.providers.dlna.test_player_identifiers import DESCRIPTION_XML, _dmr, _Requester
from tests.scenarios.harness import Scenario

if TYPE_CHECKING:
    import pathlib
    from collections.abc import AsyncGenerator

UDN = "uuid:dlna-renderer"
IP_ADDRESS = "192.168.1.41"
MAC_ADDRESS = "00:11:22:33:44:55"


@pytest.fixture
async def scenario(tmp_path: pathlib.Path) -> AsyncGenerator[Scenario]:
    """
    Boot a real server with fake player providers.

    :param tmp_path: Temporary directory for the server's storage.
    """
    scenario = Scenario(tmp_path)
    try:
        await scenario.start()
        yield scenario
    finally:
        await scenario.close()


async def _attach_renderer(scenario: Scenario, udn: str = UDN) -> DLNAPlayer:
    """
    Attach a DLNA renderer the way discovery sets it up.

    :param udn: The UDN of the renderer; every renderer of these tests is on one host.
    """
    provider: Any = scenario.mass.get_provider("dlna") or await scenario.add_provider("dlna")
    scenario.arp[IP_ADDRESS] = MAC_ADDRESS
    device = MagicMock()
    device.name = "Renderer A"
    device.manufacturer = "Acme"
    device.has_play_media = True
    device.can_stop = True
    device.can_pause = True
    for command in ("async_stop", "async_pause", "async_update", "async_unsubscribe_services"):
        setattr(device, command, AsyncMock())
    protocol = DLNAPlayer(provider, udn, f"http://{IP_ADDRESS}/description.xml", device=device)
    protocol._attr_device_info = DeviceInfo(model="Renderer", manufacturer="Acme")
    for identifier_type, value in udn_identifiers(udn):
        protocol._attr_device_info.add_identifier(identifier_type, value)
    protocol._attr_device_info.add_identifier(IdentifierType.IP_ADDRESS, IP_ADDRESS)
    protocol._device_connect = AsyncMock()  # type: ignore[method-assign]
    assert await protocol.setup() is True
    await scenario.settle()
    return protocol


async def test_a_new_renderer_is_the_audio_protocol_of_a_minted_player(
    scenario: Scenario,
) -> None:
    """A renderer of a device nothing else knows becomes a player of its own, as its output."""
    protocol = await _attach_renderer(scenario)

    player = protocol.player
    assert player is not None
    assert player.player_id.startswith(PLAYER_ID_PREFIX)
    assert player.get_role(UDN) == ProtocolRole.AUDIO
    assert player.type == PlayerType.PLAYER


async def test_a_new_renderer_reads_its_settings_from_its_own_record(
    scenario: Scenario,
) -> None:
    """A setting of the renderer is read from its protocol record, not the player's."""
    protocol = await _attach_renderer(scenario)
    assert protocol.player is not None
    assert protocol.player.player_id != UDN

    await scenario.mass.config.save_protocol_config(UDN, {"replace_pause_with_stop": True})
    await scenario.settle()
    device = protocol.device
    assert isinstance(device, MagicMock)
    await protocol.pause()

    device.async_stop.assert_awaited_once()
    device.async_pause.assert_not_awaited()


@pytest.mark.parametrize(
    ("replace_pause_with_stop", "has_stop"), [(True, True), (True, False), (False, True)]
)
async def test_a_renderer_set_to_stop_for_a_pause_stops_on_a_pause(
    scenario: Scenario, replace_pause_with_stop: bool, has_stop: bool
) -> None:
    """
    A renderer stops on a pause when its user replaced its pause with a stop and it has Stop.

    :param replace_pause_with_stop: The setting of the renderer.
    :param has_stop: Whether the renderer has a Stop action.
    """
    protocol = await _attach_renderer(scenario)
    await scenario.mass.config.save_protocol_config(
        UDN, {"replace_pause_with_stop": replace_pause_with_stop}
    )
    await scenario.settle()
    device = protocol.device
    assert isinstance(device, MagicMock)
    device.has_stop = has_stop

    assert protocol.stops_on_pause is (replace_pause_with_stop and has_stop)


async def test_a_renderer_set_to_stop_for_a_pause_stops_despite_stale_transport_actions(
    scenario: Scenario,
) -> None:
    """A renderer whose transport actions omit Stop is still sent Stop, not Pause, on a pause."""
    protocol = await _attach_renderer(scenario)
    await scenario.mass.config.save_protocol_config(UDN, {"replace_pause_with_stop": True})
    await scenario.settle()
    device = protocol.device
    assert isinstance(device, MagicMock)
    device.can_stop = False
    device.has_stop = True
    actions = {name: MagicMock(async_call=AsyncMock()) for name in ("Stop", "Pause")}
    device._action = MagicMock(side_effect=lambda _service, name: actions.get(name))

    await protocol.pause()

    actions["Stop"].async_call.assert_awaited_once_with(InstanceID=0)
    actions["Pause"].async_call.assert_not_awaited()
    device.async_pause.assert_not_awaited()


async def test_two_renderers_on_one_host_are_two_players(scenario: Scenario) -> None:
    """The UDN of a renderer vetoes a match with another renderer of the same host."""
    renderer_a = await _attach_renderer(scenario)
    assert renderer_a.player is not None
    player_a = renderer_a.player.player_id
    # while it is offline, its player has no DLNA protocol attached
    await scenario.mass.players.unregister(UDN)
    await scenario.settle()

    renderer_b = await _attach_renderer(scenario, "uuid:dlna-renderer-b")

    assert renderer_b.player is not None
    assert renderer_b.player.player_id != player_a


async def test_the_renderer_of_a_cast_device_joins_its_player(scenario: Scenario) -> None:
    """A renderer joins the player of a Cast device on the same hardware address."""
    cast = await scenario.add_provider("chromecast")
    tv = cast.protocol(
        "cast-tv",
        "TV",
        identifiers={IdentifierType.MAC_ADDRESS: MAC_ADDRESS, IdentifierType.CAST_UUID: "c1"},
    )
    await scenario.register(tv)

    renderer = await _attach_renderer(scenario)

    assert renderer.player is not None
    assert renderer.player.player_id == scenario.player_of(tv)
    assert renderer.player.get_role(UDN) == ProtocolRole.AUDIO


async def test_a_renderer_that_rejects_event_subscriptions_joins_its_player(
    scenario: Scenario,
) -> None:
    """A renderer that is polled because it rejects event subscriptions joins its device's player."""
    cast = await scenario.add_provider("chromecast")
    tv = cast.protocol("cast-tv", "TV", identifiers={IdentifierType.MAC_ADDRESS: MAC_ADDRESS})
    await scenario.register(tv)
    provider: Any = await scenario.add_provider("dlna")
    provider.upnp_factory = UpnpFactory(_Requester(DESCRIPTION_XML.format(presentation="/")))
    provider.notify_server = MagicMock()
    scenario.arp[IP_ADDRESS] = MAC_ADDRESS

    def polled_device(upnp_device: Any, handler: Any) -> MagicMock:
        device = _dmr(upnp_device, handler)
        device.async_subscribe_services.side_effect = UpnpResponseError(status=412, headers={})
        device.async_unsubscribe_services = AsyncMock()
        return device

    protocol = DLNAPlayer(provider, "uuid:dlna-player", f"http://{IP_ADDRESS}/description.xml")
    with patch("music_assistant.providers.dlna.player.DmrDevice", polled_device):
        assert await protocol.setup() is True
    await scenario.settle()

    assert protocol.device is not None
    assert scenario.player_of(tv) is not None
    assert protocol.player is not None
    assert protocol.player.player_id == scenario.player_of(tv)


async def test_a_renderer_of_a_disabled_player_releases_its_subscriptions(
    scenario: Scenario,
) -> None:
    """A renderer set up for a player the user disabled does not keep its event subscriptions."""
    cast = await scenario.add_provider("chromecast")
    tv = cast.protocol("cast-tv", "TV", identifiers={IdentifierType.MAC_ADDRESS: MAC_ADDRESS})
    await scenario.register(tv)
    player_id = scenario.player_of(tv)
    assert player_id is not None
    await scenario.disable(player_id)

    renderer = await _attach_renderer(scenario)

    assert renderer.player is None
    assert renderer.device is None


async def test_a_renderer_taken_off_its_player_connects_again(scenario: Scenario) -> None:
    """A renderer moved to a player of its own connects to its device again at its next poll."""
    cast = await scenario.add_provider("chromecast")
    tv = cast.protocol("cast-tv", "TV", identifiers={IdentifierType.MAC_ADDRESS: MAC_ADDRESS})
    await scenario.register(tv)
    renderer = await _attach_renderer(scenario)
    assert renderer.player is not None
    old_player_id = renderer.player.player_id
    assert scenario.player_of(tv) == old_player_id
    device = renderer.device
    connect = AsyncMock(side_effect=lambda: setattr(renderer, "device", device))
    renderer._device_connect = connect  # type: ignore[method-assign]

    new_player_id = await scenario.mass.players.unlink_protocol(UDN)
    await scenario.advance(renderer.poll_interval)

    assert renderer.player is not None
    assert renderer.player.player_id == new_player_id != old_player_id
    connect.assert_awaited_once_with()
    assert renderer.device is device


SONOS_UUID = "RINCON_001122334455"


@pytest.mark.parametrize("extra_zone_first", [False, True])
async def test_the_renderer_of_an_extra_sonos_zone_is_not_the_speaker(
    scenario: Scenario, extra_zone_first: bool
) -> None:
    """
    Of the renderers of a Sonos chassis, only the one of its own zone joins the Sonos player.

    An Amp or soundbar with a headphone zone serves a second renderer on the same MAC and IP.
    """
    sonos = await scenario.add_provider("sonos")
    speaker = sonos.protocol(
        f"{SONOS_UUID}01400",
        "Patio",
        identifiers={
            IdentifierType.MAC_ADDRESS: MAC_ADDRESS,
            IdentifierType.UUID: f"{SONOS_UUID}01400",
            IdentifierType.ZONE: MAIN_ZONE,
        },
    )
    await scenario.register(speaker)
    own_udn = f"uuid:{SONOS_UUID}01400_MR"
    extra_udn = f"uuid:{SONOS_UUID}01500_MR"

    if extra_zone_first:
        extra = await _attach_renderer(scenario, extra_udn)
        own = await _attach_renderer(scenario, own_udn)
    else:
        own = await _attach_renderer(scenario, own_udn)
        extra = await _attach_renderer(scenario, extra_udn)

    assert own.player is not None
    assert own.player.player_id == scenario.player_of(speaker)
    assert extra.player is not None
    assert extra.player.player_id != scenario.player_of(speaker)


async def test_a_stored_link_to_an_extra_sonos_zone_is_dropped(scenario: Scenario) -> None:
    """A renderer of an extra zone that an earlier version linked to the speaker leaves it."""
    sonos = await scenario.add_provider("sonos")
    speaker = sonos.protocol(
        f"{SONOS_UUID}01400",
        "Patio",
        identifiers={
            IdentifierType.MAC_ADDRESS: MAC_ADDRESS,
            IdentifierType.UUID: f"{SONOS_UUID}01400",
            IdentifierType.ZONE: MAIN_ZONE,
        },
    )
    await scenario.register(speaker)
    extra_udn = f"uuid:{SONOS_UUID}01500_MR"
    # as an earlier version linked it: the renderer reported no zone
    with patch(
        "tests.providers.dlna.test_lifecycle.udn_identifiers",
        lambda udn: [(IdentifierType.UUID, udn.removeprefix("uuid:").removesuffix("_MR"))],
    ):
        extra = await _attach_renderer(scenario, extra_udn)
    assert extra.player is not None
    assert extra.player.player_id == scenario.player_of(speaker)
    await scenario.mass.players.unregister(extra_udn)
    await scenario.settle()

    extra = await _attach_renderer(scenario, extra_udn)

    assert extra.player is not None
    assert extra.player.player_id != scenario.player_of(speaker)


@pytest.mark.parametrize("identifiers_stored", [True, False])
async def test_an_extra_sonos_zone_back_first_does_not_take_the_speaker(
    scenario: Scenario, identifiers_stored: bool
) -> None:
    """
    After an upgrade, the renderer of an extra zone that reconnects first leaves the speaker.

    An earlier version linked it to the speaker's player. The speaker keeps its player, with
    its settings, whichever of the two is back first. A version from before the player split
    stored no identifiers for the speaker.
    """
    sonos = await scenario.add_provider("sonos")
    speaker = sonos.protocol(
        f"{SONOS_UUID}01400",
        "Patio",
        identifiers={
            IdentifierType.MAC_ADDRESS: MAC_ADDRESS,
            IdentifierType.UUID: f"{SONOS_UUID}01400",
        },
    )
    await scenario.register(speaker)
    speaker_player = scenario.player_of(speaker)
    extra_udn = f"uuid:{SONOS_UUID}01500_MR"
    # as an earlier version linked it: neither side reported a zone
    with patch(
        "tests.providers.dlna.test_lifecycle.udn_identifiers",
        lambda udn: [(IdentifierType.UUID, udn.removeprefix("uuid:").removesuffix("_MR"))],
    ):
        extra = await _attach_renderer(scenario, extra_udn)
    assert extra.player is not None
    assert extra.player.player_id == speaker_player

    # the upgrade: the speaker reports its zone, and is back after the renderer
    speaker._device.identifiers[IdentifierType.ZONE] = MAIN_ZONE
    scenario.set_present(speaker.protocol_id, False)
    values = {} if identifiers_stored else {CONF_PROTOCOL_IDENTIFIERS: None}
    await scenario.seed_config({CONF_PLAYER_PROTOCOLS: {speaker.protocol_id: {"values": values}}})
    extra = await _attach_renderer(scenario, extra_udn)
    scenario.set_present(speaker.protocol_id, True)
    await scenario.register(scenario.protocol(speaker.protocol_id))

    assert scenario.player_of(scenario.protocol(speaker.protocol_id)) == speaker_player
    assert extra.player is not None
    assert extra.player.player_id != speaker_player


async def test_an_extra_sonos_zone_keeps_its_own_renderer_when_that_is_back_first(
    scenario: Scenario,
) -> None:
    """After an upgrade, the renderer of an extra zone that reconnects first stays with it."""
    sonos = await scenario.add_provider("sonos")
    zone_id = f"{SONOS_UUID}01500"
    # as an earlier version stored it: neither side reported a zone
    zone = sonos.protocol(
        zone_id,
        "Patio",
        identifiers={IdentifierType.MAC_ADDRESS: MAC_ADDRESS, IdentifierType.UUID: zone_id},
    )
    await scenario.register(zone)
    zone_player = scenario.player_of(zone)
    with patch(
        "tests.providers.dlna.test_lifecycle.udn_identifiers",
        lambda udn: [(IdentifierType.UUID, udn.removeprefix("uuid:").removesuffix("_MR"))],
    ):
        renderer = await _attach_renderer(scenario, f"uuid:{zone_id}_MR")
    assert renderer.player is not None
    assert renderer.player.player_id == zone_player

    # the upgrade: the zone reports itself, and is back after its renderer
    zone._device.identifiers[IdentifierType.ZONE] = zone_id
    scenario.set_present(zone.protocol_id, False)
    await scenario.restart()
    renderer = await _attach_renderer(scenario, f"uuid:{zone_id}_MR")

    assert renderer.player is not None
    assert renderer.player.player_id == zone_player


async def test_the_speaker_renderer_back_first_does_not_take_an_extra_sonos_zone(
    scenario: Scenario,
) -> None:
    """After an upgrade, the renderer of the speaker that reconnects first leaves an extra zone."""
    sonos = await scenario.add_provider("sonos")
    zone_id = f"{SONOS_UUID}01500"
    zone = sonos.protocol(
        zone_id,
        "Patio",
        identifiers={IdentifierType.MAC_ADDRESS: MAC_ADDRESS, IdentifierType.UUID: zone_id},
    )
    await scenario.register(zone)
    zone_player = scenario.player_of(zone)
    speaker_udn = f"uuid:{SONOS_UUID}01400_MR"
    # as an earlier version linked it: neither side reported a zone
    with patch(
        "tests.providers.dlna.test_lifecycle.udn_identifiers",
        lambda udn: [(IdentifierType.UUID, udn.removeprefix("uuid:").removesuffix("_MR"))],
    ):
        renderer = await _attach_renderer(scenario, speaker_udn)
    assert renderer.player is not None
    assert renderer.player.player_id == zone_player

    # the upgrade: the zone reports itself, and is back after the renderer
    zone._device.identifiers[IdentifierType.ZONE] = zone_id
    scenario.set_present(zone.protocol_id, False)
    await scenario.restart()
    renderer = await _attach_renderer(scenario, speaker_udn)
    scenario.set_present(zone.protocol_id, True)
    await scenario.register(scenario.protocol(zone.protocol_id))

    assert scenario.player_of(scenario.protocol(zone.protocol_id)) == zone_player
    assert renderer.player is not None
    assert renderer.player.player_id != zone_player
