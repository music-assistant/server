"""Fixtures for the MusicCast provider tests."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientConnectionError
from aiomusiccast.capabilities import (
    BinarySensor,
    BinarySetter,
    EntityType,
    NumberSensor,
    NumberSetter,
    OptionSetter,
    TextSensor,
)
from aiomusiccast.exceptions import MusicCastConnectionException, MusicCastUnsupportedException
from aiomusiccast.features import DeviceFeature

from music_assistant.providers.musiccast.constants import (
    CONF_PLAYER_HANDLE_SOURCE_DISABLED,
    CONF_PLAYER_SWITCH_SOURCE_NON_NET,
    CONF_PLAYER_TURN_OFF_ON_LEAVE,
    MC_DEVICE_INFO_ENDPOINT,
    MC_NULL_GROUP,
    MC_SOURCE_MC_LINK,
    PLAYER_ZONE_SPLITTER,
)
from music_assistant.providers.musiccast.musiccast import (
    MusicCastController,
    MusicCastPhysicalDevice,
    MusicCastZoneDevice,
)
from music_assistant.providers.musiccast.player import MusicCastPlayer
from music_assistant.providers.musiccast.provider import MusicCastPlayerHelper, MusicCastProvider
from tests.common import use_queue_id_binding

# the real server with fake providers, for the tests of MusicCast zones on a running server
from tests.scenarios.conftest import scenario  # noqa: F401

if TYPE_CHECKING:
    from music_assistant_models.player import PlayerMedia

INPUT_LIST = ["server", "spotify", "audio1", "audio2", "main_sync", "mc_link"]

DESCRIPTION_GEN2 = """<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
  <device>
    <deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>
    <serviceList>
      <service>
        <serviceType>urn:schemas-upnp-org:service:RenderingControl:1</serviceType>
        <controlURL>/RenderingControl/ctrl</controlURL>
      </service>
      <service>
        <serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
        <controlURL>/AVTransport/ctrl</controlURL>
      </service>
    </serviceList>
  </device>
</root>"""


def description_url_gen2(ip: str) -> str:
    """Return the UPnP description url a Gen-2 device serves."""
    return f"http://{ip}:49154/MediaRenderer/desc.xml"


def avt_control_url_gen2(ip: str) -> str:
    """Return the AVTransport control url of a Gen-2 device."""
    return f"http://{ip}:49154/AVTransport/ctrl"


class FakeHttpSession:
    """GET answers of the devices on the network; any other url fails to connect."""

    def __init__(self) -> None:
        """Init a network without devices."""
        self.responses: dict[str, Any] = {}

    @asynccontextmanager
    async def get(self, url: str, **kwargs: Any) -> AsyncIterator[SimpleNamespace]:
        """Answer a GET request."""
        if url not in self.responses:
            raise ClientConnectionError(url)
        body = self.responses[url]
        yield SimpleNamespace(json=AsyncMock(return_value=body), text=AsyncMock(return_value=body))

    def serve_device(
        self, ip: str, device_id: str, description_url: str, description: str | None
    ) -> None:
        """Serve the device info and, if given, the UPnP description of a device."""
        self.responses[f"http://{ip}/{MC_DEVICE_INFO_ENDPOINT}"] = {"device_id": device_id}
        if description is not None:
            self.responses[description_url] = description


class FakeMusicCastDevice:
    """State-keeping stand-in for aiomusiccast's MusicCastDevice and its AsyncDevice."""

    fail_fetch = False
    fail_restart = False

    def __init__(self, ip: str, device_id: str, upnp_description: str = "") -> None:
        """Init a powered device with zones main, zone2 and zone3 on audio1, audio2 and audio3."""
        self.ip = ip
        self.upnp_description = upnp_description
        self.transport: object | None = None
        self.fetch_count = 0
        # playback commands the device got through its own API
        self.commands: list[str] = []
        self.group_reduce_by_source = False
        self.media_image_url = None
        self.features = DeviceFeature.NONE
        self.netusb_seekable = False
        self.device = self
        self.build_capabilities = MagicMock()
        self.register_callback = MagicMock()
        self.register_group_update_callback = MagicMock()
        self.data = SimpleNamespace(
            device_id=device_id,
            model_name="RX-V6A",
            system_version="1.0",
            zones={
                "main": self._zone("Living", "audio1"),
                "zone2": self._zone("Patio", "audio2"),
                "zone3": self._zone("Garage", "audio3"),
            },
            input_names={},
            netusb_input="server",
            netusb_playback="play",
            netusb_track=None,
            netusb_artist=None,
            netusb_album=None,
            netusb_play_time=None,
            netusb_play_time_updated=None,
            netusb_total_time=None,
            cd_playback="stop",
            cd_track=None,
            cd_artist=None,
            cd_album=None,
            cd_play_time=None,
            cd_play_time_updated=None,
            cd_total_time=None,
            group_role="none",
            group_id=MC_NULL_GROUP,
            group_client_list=[],
            group_server_zone="main",
            group_update_lock=asyncio.Lock(),
            capabilities=[],
        )

    @staticmethod
    def _zone(name: str, input_: str) -> SimpleNamespace:
        return SimpleNamespace(
            name=name,
            power="on",
            input=input_,
            input_list=list(INPUT_LIST),
            current_volume=40,
            min_volume=0,
            max_volume=100,
            mute=False,
            sound_program=None,
            sound_program_list=[],
            capabilities=[],
            signal_info=None,
        )

    async def fetch(self) -> None:
        """Fetch the device state."""
        if self.fail_fetch:
            raise MusicCastConnectionException
        self.fetch_count += 1

    async def enable_polling(self) -> None:
        """Open the UDP transport."""
        self.transport = object()

    def disable_polling(self) -> None:
        """Close the UDP transport."""
        self.transport = None

    async def turn_on(self, zone: str) -> None:
        """Power the zone on."""
        self.data.zones[zone].power = "on"

    async def turn_off(self, zone: str) -> None:
        """Put the zone in standby."""
        self.data.zones[zone].power = "standby"

    async def select_source(self, zone: str, source: str, mode: str = "") -> None:
        """Select the zone input."""
        self.data.zones[zone].input = source

    async def netusb_play(self) -> None:
        """Play the net source."""
        self.commands.append("netusb_play")

    async def netusb_pause(self) -> None:
        """Pause the net source."""
        self.commands.append("netusb_pause")

    async def netusb_stop(self) -> None:
        """Stop the net source."""
        self.commands.append("netusb_stop")

    async def netusb_next_track(self) -> None:
        """Skip to the next track of the net source."""
        self.commands.append("netusb_next_track")

    async def netusb_previous_track(self) -> None:
        """Skip to the previous track of the net source."""
        self.commands.append("netusb_previous_track")

    async def netusb_seek(self, position: float) -> None:
        """Seek in the track of the net source."""
        if not self.netusb_seekable:
            raise MusicCastUnsupportedException
        self.data.netusb_play_time = int(position)

    async def cd_play(self) -> None:
        """Play the CD."""
        self.commands.append("cd_play")
        self.data.cd_playback = "play"

    async def cd_pause(self) -> None:
        """Pause the CD."""
        self.commands.append("cd_pause")
        self.data.cd_playback = "pause"

    async def cd_stop(self) -> None:
        """Stop the CD."""
        self.commands.append("cd_stop")
        self.data.cd_playback = "stop"

    async def cd_next_track(self) -> None:
        """Skip to the next track of the CD."""
        self.commands.append("cd_next_track")

    async def cd_previous_track(self) -> None:
        """Skip to the previous track of the CD."""
        self.commands.append("cd_previous_track")

    async def tuner_next_station(self) -> None:
        """Tune to the next station."""
        self.commands.append("tuner_next_station")

    async def tuner_previous_station(self) -> None:
        """Tune to the previous station."""
        self.commands.append("tuner_previous_station")

    async def reboot(self) -> None:
        """Restart the device."""
        if self.fail_restart:
            raise MusicCastConnectionException
        self.commands.append("reboot")

    async def reboot_network_module(self) -> None:
        """Restart the network module."""
        if self.fail_restart:
            raise MusicCastConnectionException
        self.commands.append("reboot_network_module")

    async def zone_join(self, zone: str) -> None:
        """Join the zone to the group the device is a client of."""
        self.data.zones[zone].input = MC_SOURCE_MC_LINK

    async def zone_unjoin(self, zone: str) -> None:
        """Switch the zone to a non-net input and put it in standby."""
        self.data.zones[zone].input = "audio1"
        self.data.zones[zone].power = "standby"

    async def mc_client_unjoin(self) -> None:
        """Leave the group the device is a client of."""
        self.data.group_role = "none"
        self.data.group_id = MC_NULL_GROUP

    async def mc_server_group_reduce(
        self, zone: str, client_ips: list[str], distribution_num: int
    ) -> None:
        """Remove the clients from the group served by the zone."""
        for client_ip in client_ips:
            self.data.group_client_list.remove(client_ip)

    async def mc_server_group_close(self) -> None:
        """Close the group served by the device."""
        self.data.group_role = "none"
        self.data.group_id = MC_NULL_GROUP
        self.data.group_client_list.clear()

    async def mc_client_join(self, server_ip: str, group_id: str, zone: str) -> None:
        """Join the zone to a group as client."""
        self.data.group_role = "client"
        self.data.group_id = group_id
        self.data.zones[zone].input = MC_SOURCE_MC_LINK

    async def mc_server_group_extend(
        self, zone: str, client_ips: list[str], group_id: str, distribution_num: int
    ) -> None:
        """Serve a group from the zone and add the clients to it."""
        self.data.group_role = "server"
        self.data.group_id = group_id
        self.data.group_server_zone = zone
        self.data.group_client_list.extend(client_ips)


def link(server: MusicCastZoneDevice, client: MusicCastZoneDevice) -> None:
    """Put the client zone into the MusicCast group served by the server zone."""
    server.device.data.group_role = "server"
    server.device.data.group_id = "GROUP"
    server.device.data.group_server_zone = server.zone_name
    server.device.data.group_client_list.append(client.device.ip)
    server.device.data.zones[server.zone_name].input = "server"
    client.device.data.group_role = "client"
    client.device.data.group_id = "GROUP"
    client.device.data.zones[client.zone_name].input = MC_SOURCE_MC_LINK


class FakeAVTransport:
    """Stand-in for the UPnP AVTransport of a receiver that logs the requests it gets."""

    def __init__(self) -> None:
        """Init a renderer that reports no current uri."""
        self.requests: list[str] = []
        self.current_uri: str | None = None

    async def play(self) -> None:
        """Play."""
        self.requests.append("play")

    async def stop(self) -> None:
        """Stop."""
        self.requests.append("stop")

    async def next(self) -> None:
        """Next."""
        self.requests.append("next")

    async def previous(self) -> None:
        """Previous."""
        self.requests.append("previous")

    async def set_url(
        self, player_media: PlayerMedia, enqueue: bool = False, served_as_file: bool = False
    ) -> None:
        """Set the url to play, or with enqueue the url to play next."""
        self.requests.append(f"{'set_next_url' if enqueue else 'set_url'} {player_media.uri}")

    async def get_media_info(self) -> str:
        """Return the GetMediaInfo response."""
        return f"<CurrentURI>{self.current_uri}</CurrentURI>" if self.current_uri else ""


def add_capabilities(zone_data: SimpleNamespace) -> dict[str, Any]:
    """Give the zone one capability of each kind and return the values behind them."""
    values: dict[str, Any] = {
        "zone_PARTY_MODE": False,
        "zone_ENHANCER": True,
        "zone_DIALOGUE_LEVEL": 2,
        "zone_TONE_CONTROL_bass": 0,
        "zone_SOUND_FORMAT": "Dolby Atmos",
        "zone_SLEEP": 0,
        # a receiver showing its volume in numbers, not in dB
        "zone_ACTUAL_VOLUME": None,
    }

    def _get(key: str) -> Callable[[], Any]:
        return lambda: values[key]

    def _set(key: str) -> Callable[[Any], Awaitable[None]]:
        async def _store(value: Any) -> None:
            values[key] = value

        return _store

    regular = EntityType.REGULAR
    zone_data.capabilities = [
        BinarySensor("zone_PARTY_MODE", "Party Mode", regular, _get("zone_PARTY_MODE")),
        BinarySetter(
            "zone_ENHANCER", "Enhancer", regular, _get("zone_ENHANCER"), _set("zone_ENHANCER")
        ),
        NumberSensor("zone_DIALOGUE_LEVEL", "Dialogue Level", regular, _get("zone_DIALOGUE_LEVEL")),
        NumberSetter(
            "zone_TONE_CONTROL_bass",
            "Tone Control Bass",
            regular,
            _get("zone_TONE_CONTROL_bass"),
            _set("zone_TONE_CONTROL_bass"),
            min_value=-6,
            max_value=6,
            step=1,
        ),
        TextSensor("zone_SOUND_FORMAT", "Sound Format", regular, _get("zone_SOUND_FORMAT")),
        OptionSetter(
            "zone_SLEEP",
            "Sleep Timer",
            regular,
            _get("zone_SLEEP"),
            _set("zone_SLEEP"),
            options={0: "Off", 30: "30 min"},
        ),
        NumberSetter(
            "zone_ACTUAL_VOLUME",
            "Volume (dB)",
            EntityType.CONFIG,
            _get("zone_ACTUAL_VOLUME"),
            _set("zone_ACTUAL_VOLUME"),
            min_value=-80.5,
            max_value=16.5,
            step=0.5,
        ),
    ]
    return values


class MusicCastNetwork:
    """Provider with fake devices, a registry of attached protocols and per zone config values."""

    def __init__(self) -> None:
        """Init an empty network."""
        self.registry: dict[str, MusicCastPlayer] = {}
        # protocol ids of the zones whose player the user disabled
        self.disabled: set[str] = set()
        self.tasks: list[asyncio.Future[Any]] = []
        self.config_values: dict[str, Any] = {
            CONF_PLAYER_HANDLE_SOURCE_DISABLED: False,
            CONF_PLAYER_SWITCH_SOURCE_NON_NET: "audio1",
            CONF_PLAYER_TURN_OFF_ON_LEAVE: False,
        }
        mass = MagicMock()
        mass.players.get_protocol.side_effect = self.registry.get
        mass.players.register.side_effect = self._attach
        mass.players.wants_protocol.side_effect = lambda protocol_id: (
            protocol_id not in self.disabled
        )
        mass.create_task.side_effect = self._create_task
        mass.streams.base_url = "http://ma:8097"
        self.http = FakeHttpSession()
        mass.http_session.get = self.http.get
        use_queue_id_binding(mass.player_queues)
        mass.config.get_base_protocol_config.side_effect = self._protocol_config
        self.mass = mass
        config = MagicMock(instance_id="musiccast")
        config.get_value.return_value = None
        provider = MusicCastProvider(mass, MagicMock(domain="musiccast"), config, set())
        provider.mc_controller = MusicCastController(logger=provider.logger)
        self.provider = provider

    def add_device(self, ip: str, device_id: str) -> MusicCastPhysicalDevice:
        """Add a known device with attached protocols for all its zones."""
        physical_device = MusicCastPhysicalDevice(
            device=FakeMusicCastDevice(ip, device_id),
            controller=self.provider.mc_controller,
            avt_control_url=avt_control_url_gen2(ip),
        )
        self.http.serve_device(ip, device_id, description_url_gen2(ip), DESCRIPTION_GEN2)
        helper = MusicCastPlayerHelper(device_id=device_id, physical_device=physical_device)
        for zone_name in physical_device.device.data.zones:
            zone_device = MusicCastZoneDevice(zone_name, physical_device)
            physical_device.zone_devices[zone_name] = zone_device
            player = MusicCastPlayer(
                provider=self.provider,
                protocol_id=f"{device_id}{PLAYER_ZONE_SPLITTER}{zone_name}",
                physical_device=physical_device,
                zone_device=zone_device,
            )
            self.registry[player.protocol_id] = player
            setattr(helper, f"player_{zone_name}", player)
        self.provider.musiccast_player_helpers[device_id] = helper
        return physical_device

    def player(self, protocol_id: str) -> MusicCastPlayer:
        """Return the protocol of a zone, attached or not."""
        device_id, _, zone_name = protocol_id.partition(PLAYER_ZONE_SPLITTER)
        player = getattr(self.provider.musiccast_player_helpers[device_id], f"player_{zone_name}")
        assert isinstance(player, MusicCastPlayer)
        return player

    def _create_task(self, coro: Coroutine[Any, Any, Any], **kwargs: Any) -> asyncio.Future[Any]:
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task

    async def _attach(self, player: MusicCastPlayer) -> None:
        # the controller attaches nothing for a disabled player
        if player.protocol_id not in self.disabled:
            self.registry[player.protocol_id] = player

    def _protocol_config(self, protocol_id: str, provider_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            name=None,
            default_name=None,
            enabled=True,
            get_value=lambda key, default=None: self.config_values.get(key, default),
        )


@pytest.fixture
def network() -> MusicCastNetwork:
    """Two MusicCast receivers A and B, each with a main zone, a zone2 and a zone3."""
    network = MusicCastNetwork()
    network.add_device("192.168.1.10", "A")
    network.add_device("192.168.1.20", "B")
    return network


@pytest.fixture
def avt(monkeypatch: pytest.MonkeyPatch) -> FakeAVTransport:
    """Return the UPnP AVTransport all receivers of the network share."""
    fake = FakeAVTransport()
    monkeypatch.setattr(MusicCastPlayer, "avt", property(lambda _: fake))
    return fake
