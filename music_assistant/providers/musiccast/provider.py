"""MusicCast Provider."""

import asyncio
import logging
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlparse
from xml.etree.ElementTree import Element, ParseError

import defusedxml.ElementTree as DefusedET
from aiohttp import ClientTimeout
from aiohttp.client_exceptions import ClientError
from aiomusiccast.musiccast_device import MusicCastDevice
from zeroconf import ServiceStateChange

from music_assistant.constants import VERBOSE_LOG_LEVEL
from music_assistant.helpers.util import format_ip_for_url
from music_assistant.mass import MusicAssistant
from music_assistant.models.player_provider import PlayerProvider
from music_assistant.providers.musiccast.constants import (
    MC_DEVICE_INFO_ENDPOINT,
    MC_DEVICE_PROBE_TIMEOUT,
    MC_DEVICE_UPNP_ENDPOINT,
    MC_DEVICE_UPNP_PORT,
    PLAYER_ZONE_SPLITTER,
)
from music_assistant.providers.sonos.helpers import get_primary_ip_address

from .musiccast import MusicCastController, MusicCastPhysicalDevice, MusicCastZoneDevice
from .player import MusicCastPlayer

if TYPE_CHECKING:
    from async_upnp_client.utils import CaseInsensitiveDict
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.enums import ProviderFeature
    from music_assistant_models.provider import ProviderManifest
    from zeroconf.asyncio import AsyncServiceInfo


@dataclass(kw_only=True)
class MusicCastPlayerHelper:
    """
    MusicCastPlayerHelper.

    Helper class to store MA player alongside physical device.
    """

    device_id: str  # device_id without ZONE_SPLITTER zone
    player_main: MusicCastPlayer | None = None  # mass player
    player_zone2: MusicCastPlayer | None = None  # mass player
    # I can only test up to zone 2
    player_zone3: MusicCastPlayer | None = None  # mass player
    player_zone4: MusicCastPlayer | None = None  # mass player

    # log allowed sources for a device with multiple sources once. see "_handle_zone_grouping"
    _log_allowed_sources: bool = True

    physical_device: MusicCastPhysicalDevice


class MusicCastProvider(PlayerProvider):
    """MusicCast Player Provider."""

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature],
    ) -> None:
        """Init."""
        super().__init__(mass, manifest, config, supported_features)
        # str is device_id here:
        self.musiccast_player_helpers: dict[str, MusicCastPlayerHelper] = {}
        # per device_id, serializes device (re)registration with re-enabling single players
        self._registration_locks: dict[str, asyncio.Lock] = {}

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        return ()

    async def unload(self, is_removed: bool = False) -> None:
        """Call on unload."""
        # all devices of the controller, also those still being registered
        for physical_device in list(self.mc_controller.physical_devices):
            physical_device.remove()

    async def discover_players(self) -> None:
        """Attach the zones of the known devices that have no attached protocol."""
        for device_id, musiccast_player_helper in list(self.musiccast_player_helpers.items()):
            for zone_name in list(musiccast_player_helper.physical_device.zone_devices):
                await self._register_known_zone(f"{device_id}{PLAYER_ZONE_SPLITTER}{zone_name}")

    async def forget_player(self, protocol_id: str) -> None:
        """
        Let go of a removed zone, so the next discovery sets up its device again.

        The other zones of the device keep working until then and are taken over by that
        new setup.

        :param protocol_id: ID of the protocol of the removed zone.
        """
        device_id, _, zone_name = protocol_id.partition(PLAYER_ZONE_SPLITTER)
        async with self._registration_locks.setdefault(device_id, asyncio.Lock()):
            if (musiccast_player_helper := self.musiccast_player_helpers.get(device_id)) is None:
                return
            setattr(musiccast_player_helper, f"player_{zone_name}", None)
            physical_device = musiccast_player_helper.physical_device
            if not any(
                self.get_protocol(f"{device_id}{PLAYER_ZONE_SPLITTER}{zone}")
                for zone in physical_device.zone_devices
            ):
                physical_device.remove()
                del self.musiccast_player_helpers[device_id]

    async def handle_async_init(self) -> None:
        """Async init."""
        self.mc_controller = MusicCastController(logger=self.logger)
        # aiomusiccast logs all fetch requests after udp message as debug.
        # same approach as in upnp
        if self.logger.isEnabledFor(VERBOSE_LOG_LEVEL):
            logging.getLogger("aiomusiccast").setLevel(logging.DEBUG)
        else:
            logging.getLogger("aiomusiccast").setLevel(self.logger.level + 10)

    async def on_mdns_service_state_change(
        self, name: str, state_change: ServiceStateChange, info: AsyncServiceInfo | None
    ) -> None:
        """Discovery via mdns."""
        if state_change == ServiceStateChange.Removed:
            # Wait for connection to fail, same as sonos.
            return
        if info is None:
            return
        device_ip = get_primary_ip_address(info)
        if device_ip is None:
            return
        device_id = await self._get_device_id(device_ip)
        if device_id is None:
            return
        description_url = (
            f"http://{format_ip_for_url(device_ip)}:{MC_DEVICE_UPNP_PORT}/{MC_DEVICE_UPNP_ENDPOINT}"
        )
        await self._device_discovered(
            device_id=device_id, device_ip=device_ip, description_url=description_url
        )

    async def on_upnp_service_discovered(
        self, search_target: str, discovery_info: CaseInsensitiveDict
    ) -> None:
        """Discovery via SSDP, for devices not serving their UPnP description on the default port."""
        description_url: str | None = discovery_info.get("location")
        if description_url is None:
            return
        device_ip = urlparse(description_url).hostname
        if device_ip is None:
            return
        device_id = await self._get_device_id(device_ip)
        if device_id is None:
            return
        await self._device_discovered(
            device_id=device_id, device_ip=device_ip, description_url=description_url
        )

    async def _device_discovered(
        self, device_id: str, device_ip: str, description_url: str
    ) -> None:
        """Handle discovered MusicCast player."""
        avt_control_url = await self._get_avt_control_url(description_url)
        if avt_control_url is None:
            return

        async with self._registration_locks.setdefault(device_id, asyncio.Lock()):
            mc_player_known = self.musiccast_player_helpers.get(device_id)
            if mc_player_known is not None and (
                mc_player_known.player_main is not None
                # mDNS and SSDP may announce different description urls of the same device
                and mc_player_known.physical_device.avt_control_url == avt_control_url
                and mc_player_known.player_main.available
                # a zone whose player got removed is set up again with the whole device
                and all(
                    getattr(mc_player_known, f"player_{zone_device.zone_name}", None) is not None
                    for zone_device in mc_player_known.physical_device.zone_devices.values()
                    if zone_device.zone_data is not None and zone_device.zone_data.name is not None
                )
            ):
                # nothing to do, device is already connected
                return
            # new or updated player detected
            physical_device = MusicCastPhysicalDevice(
                device=MusicCastDevice(
                    client=self.mass.http_session,
                    ip=device_ip,
                    upnp_description=description_url,
                ),
                controller=self.mc_controller,
                avt_control_url=avt_control_url,
            )
            try:
                success = await physical_device.async_init()  # fetch + polling
                if success:
                    await self._register_player(physical_device, device_id)
            except BaseException:
                physical_device.remove()
                raise
            if not success:
                physical_device.remove()
                self.logger.debug(
                    "Had trouble setting up device at %s. Will be retried on next discovery.",
                    device_ip,
                )

    async def _register_known_zone(self, protocol_id: str) -> None:
        """Register a zone of a known device that has no attached protocol, such as a re-enabled one."""
        device_id, _, zone_name = protocol_id.partition(PLAYER_ZONE_SPLITTER)
        async with self._registration_locks.setdefault(device_id, asyncio.Lock()):
            # a discovery still queued must not register zones for an unloaded instance
            if self.unloading:
                return
            # a known device only lacks the protocol of the zone, which got detached when
            # its player was disabled or removed
            musiccast_player_helper = self.musiccast_player_helpers.get(device_id)
            zone_device = (
                musiccast_player_helper.physical_device.zone_devices.get(zone_name)
                if musiccast_player_helper is not None
                else None
            )
            if (
                musiccast_player_helper is None
                or zone_device is None
                or zone_device.zone_data is None
                or zone_device.zone_data.name is None
            ):
                return
            if self.get_protocol(protocol_id) is None and self.mass.players.wants_protocol(
                protocol_id
            ):
                player = await self._setup_zone_player(musiccast_player_helper, zone_device)
                await self.mass.players.register(player)
                setattr(musiccast_player_helper, f"player_{zone_device.zone_name}", player)

    async def _register_player(
        self, physical_device: MusicCastPhysicalDevice, device_id: str
    ) -> None:
        """Register player including zones."""
        main_device = physical_device.zone_devices.get("main")
        if (
            main_device is None
            or main_device.zone_data is None
            or main_device.zone_data.name is None
        ):
            physical_device.remove()
            return

        musiccast_player_helper = MusicCastPlayerHelper(
            device_id=device_id,
            physical_device=physical_device,
        )

        # set up every zone before attaching any, so a failing zone leaves no protocol
        # attached on this device
        players = [
            await self._setup_zone_player(musiccast_player_helper, zone_device)
            for zone_device in physical_device.zone_devices.values()
            if zone_device.zone_data is not None and zone_device.zone_data.name is not None
        ]
        for player in players:
            await self.mass.players.register(player)
            setattr(musiccast_player_helper, f"player_{player.zone_device.zone_name}", player)
            physical_device.register_callback(partial(self._on_udp_update, player.protocol_id))

        if (
            musiccast_player_helper.player_zone2 is not None
            and musiccast_player_helper._log_allowed_sources
        ):
            musiccast_player_helper._log_allowed_sources = False
            player_main = musiccast_player_helper.player_main
            assert player_main is not None
            self.logger.info(
                "The player %s has multiple zones. "
                "Please use the player config to configure a non-net source for grouping. ",
                player_main.display_name or player_main.name,
            )

        if (mc_player_known := self.musiccast_player_helpers.get(device_id)) is not None:
            # the stale device must not stay in the controller next to its replacement
            mc_player_known.physical_device.remove()
        self.musiccast_player_helpers[device_id] = musiccast_player_helper

    async def _setup_zone_player(
        self, musiccast_player_helper: MusicCastPlayerHelper, zone_device: MusicCastZoneDevice
    ) -> MusicCastPlayer:
        # player features
        # NOTE: There is seek in the upnp desc
        # http://{ip}:49154/AVTransport/desc.xml
        # however, it appears not to work as it should, so we remain at MA's own
        # seek implementation
        player = MusicCastPlayer(
            provider=self,
            protocol_id=f"{musiccast_player_helper.device_id}{PLAYER_ZONE_SPLITTER}{zone_device.zone_name}",
            physical_device=musiccast_player_helper.physical_device,
            zone_device=zone_device,
        )
        await player.setup()
        return player

    def _on_udp_update(self, protocol_id: str, physical_device: MusicCastPhysicalDevice) -> None:
        # resolved per update: a re-enabled zone replaces the disabled one without a new callback
        player = self.get_protocol(protocol_id)
        if isinstance(player, MusicCastPlayer) and player.physical_device is physical_device:
            player._non_async_udp_callback(physical_device)

    async def _get_device_id(self, device_ip: str) -> str | None:
        try:
            async with self.mass.http_session.get(
                f"http://{format_ip_for_url(device_ip)}/{MC_DEVICE_INFO_ENDPOINT}",
                raise_for_status=True,
                timeout=ClientTimeout(total=MC_DEVICE_PROBE_TIMEOUT),
            ) as device_info:
                device_info_json = await device_info.json()
        # ContentTypeError: the device answers, but not with json
        except ClientError, TimeoutError:
            return None
        device_id: str | None = device_info_json.get("device_id")
        return device_id

    async def _get_avt_control_url(self, description_url: str) -> str | None:
        try:
            async with self.mass.http_session.get(
                description_url,
                raise_for_status=True,
                timeout=ClientTimeout(total=MC_DEVICE_PROBE_TIMEOUT),
            ) as description:
                description_xml = await description.text()
        except ClientError, TimeoutError:
            return None
        try:
            root: Element = DefusedET.fromstring(description_xml)
        except ParseError:
            return None
        base_url = root.findtext("{*}URLBase") or description_url
        for service in root.iterfind(".//{*}service"):
            if ":service:AVTransport:" in (service.findtext("{*}serviceType") or "") and (
                control_url := service.findtext("{*}controlURL")
            ):
                return urljoin(base_url, control_url)
        return None
