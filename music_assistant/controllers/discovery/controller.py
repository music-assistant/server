"""Discovery core controller."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import re
import socket
import sys
from collections import defaultdict
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.enums import EventType
from zeroconf import (  # type: ignore[attr-defined]  # these DNS classes are missing in __all__
    AddressResolver,
    DNSIncoming,
    DNSOutgoing,
    DNSPointer,
    DNSQuestion,
    IPVersion,
    NonUniqueNameException,
    RecordUpdate,
    RecordUpdateListener,
    ServiceStateChange,
    Zeroconf,
    current_time_millis,
)
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf
from zeroconf.const import (
    _CLASS_IN,
    _DNS_PACKET_HEADER_LEN,
    _FLAGS_QR_QUERY,
    _MAX_MSG_TYPICAL,
    _MDNS_PORT,
    _TYPE_PTR,
    _TYPE_SRV,
)

from music_assistant.constants import (
    CONF_BIND_IP,
    CONF_VALUE_ALL_NETWORKS,
    INGRESS_SERVER_PORT,
    VERBOSE_LOG_LEVEL,
    WILDCARD_BIND_IPS,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import system_auth_context
from music_assistant.helpers.build_info import release_channel
from music_assistant.helpers.hassio import SupervisorError, supervisor_request
from music_assistant.helpers.util import (
    get_ip_per_network,
    get_ip_pton,
    get_publish_ip_candidates,
    get_zeroconf_args,
)
from music_assistant.models.core_controller import CoreController

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from async_upnp_client.utils import CaseInsensitiveDict
    from music_assistant_models.config_entries import CoreConfig
    from music_assistant_models.event import MassEvent
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.models import ProviderInstanceType

# RAOP cache keys prefix the device name with the device MAC, e.g. "aabbccddeeff@Kelder".
# Cache keys are lowercased, so the hex is matched in lowercase.
RAOP_MAC_PREFIX = re.compile(r"^[0-9a-f]{12}@")

# from the headers of Linux, the socket module has no name for it
_IP_MULTICAST_ALL: Final = 49

UPNP_DISCOVERY_INTERVAL = 300
UPNP_SEARCH_TIMEOUT: Final = 4  # seconds
UPNP_DISCOVERY_TASK_ID = "discovery_upnp_cycle"
UPNP_DISCOVERY_TIMER_ID = "discovery_upnp_timer"

# mDNS service types that devices of any kind announce: seeing one says nothing about a provider
GENERIC_MDNS_TYPES: Final = frozenset({"_http._tcp.local."})

# A cached mDNS service last heard longer ago than this is asked on the network before it is
# replayed: a device that stops a service without a goodbye stays cached until its TTL runs out
MDNS_REPLAY_TRUSTED_AGE: Final = 30.0  # seconds
MDNS_CONFIRM_RESEND: Final = 0.5  # seconds
MDNS_CONFIRM_TIMEOUT: Final = 1.5  # seconds
# A device that restarts its network, as some do when they renew their DHCP lease, says goodbye
# to its services and only announces them again a few seconds later
MDNS_RETURN_TIMEOUT: Final = 5.0  # seconds

# The mDNS hostname a server claims when no other host on the network answers for it
MASS_MDNS_HOSTNAME: Final = "musicassistant.local."
MASS_MDNS_HOSTNAME_PROBE_TIMEOUT: Final = 1000  # milliseconds
MASS_SERVICE_TASK_ID: Final = "discovery_register_mass_service"

# Re-announce daily so the HA integration token rotates before expiry, also on long uptimes
HA_ANNOUNCE_INTERVAL = 86400
HA_ANNOUNCE_TIMER_ID = "discovery_ha_announce_timer"


async def async_upnp_search(*args: Any, **kwargs: Any) -> None:
    """Run async_upnp_client SSDP search with lazy import."""
    from async_upnp_client.search import async_search  # noqa: PLC0415

    await async_search(*args, **kwargs)


class DiscoveryController(CoreController):
    """Core controller that manages mDNS/Zeroconf and SSDP/UPnP discovery."""

    domain = "discovery"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize discovery controller."""
        super().__init__(*args, **kwargs)
        self.manifest.name = "Discovery"
        self.manifest.description = (
            "Handles mDNS/Zeroconf, SSDP/UPnP discovery and Music Assistant network broadcast."
        )
        self.manifest.icon = "radar"
        self._aiozc: AsyncZeroconf | None = None
        self._aiozc_args: dict[str, Any] = {}
        # searches for players while the user picked one network for them, else aiozc does
        self._player_aiozc: AsyncZeroconf | None = None
        self._player_search_ip: str | None = None
        self._mdns_browser: AsyncServiceBrowser | None = None
        self._mass_service_info: AsyncServiceInfo | None = None
        self._mass_service_lock = asyncio.Lock()
        self._mass_hostname: str | None = None
        self._mdns_locks: dict[str, asyncio.Lock] = {}
        self._upnp_locks: dict[str, asyncio.Lock] = {}
        self._upnp_run_lock = asyncio.Lock()
        self._mdns_waiters: list[asyncio.Event] = []
        # the path of the MCP server offered to Home Assistant, None when not offered
        self._mcp_path: str | None = None
        self._mcp_discovery_uuid: str | None = None
        self._mcp_refusal_logged = False

    @property
    def aiozc(self) -> AsyncZeroconf:
        """
        Return the shared AsyncZeroconf instance, which lives for the whole server run.

        It is on every local network, to announce services on and to resolve names with. Use
        player_aiozc to find players and other devices.
        """
        assert self._aiozc is not None, "DiscoveryController is not initialized"
        return self._aiozc

    @property
    def player_aiozc(self) -> AsyncZeroconf:
        """
        Return the AsyncZeroconf instance to find players and other devices with.

        It is only on the network the user picked for them, if any. Another instance takes over
        when that network changes, so a provider that holds on to it sets
        reload_on_streams_network_change.
        """
        return self._player_aiozc or self.aiozc

    async def start_zeroconf(self) -> None:
        """Create the shared zeroconf instance (aiozc), once per server run and ahead of setup."""
        if self._aiozc is None:
            # the streams controller, which owns this setting, does not exist yet at this point
            bind_ip = self.mass.config.get_raw_core_config_value("streams", CONF_BIND_IP)
            self._aiozc_args = get_zeroconf_args(bind_ip == CONF_VALUE_ALL_NETWORKS)
            self.logger.debug("Zeroconf configuration: %s", self._aiozc_args)
            self._aiozc = AsyncZeroconf(**self._aiozc_args)

    async def setup(self, config: CoreConfig) -> None:
        """Initialize discovery controller."""
        self.config = config
        self._configure_library_loggers()
        await self.follow_player_network()
        # claiming the hostname probes the network, which must not delay the startup
        self.mass.create_task(self._register_mass_service(), task_id=MASS_SERVICE_TASK_ID)
        # the mdns record embeds the server info, so refresh it when that info
        # changes (e.g. the server was renamed or its state/urls changed)
        self.mass.subscribe(self._on_core_state_updated, EventType.CORE_STATE_UPDATED)
        if self.mass.running_as_hass_addon:
            # (re)announce to HA supervisor to make sure that HA picks it up
            await self._announce_to_homeassistant()
            self._schedule_periodic_ha_announce()
        self._schedule_periodic_upnp_discovery()

    async def close(self) -> None:
        """Handle logic on server stop."""
        self.mass.cancel_timer(UPNP_DISCOVERY_TIMER_ID)
        self.mass.cancel_task(UPNP_DISCOVERY_TASK_ID)
        self.mass.cancel_timer(HA_ANNOUNCE_TIMER_ID)
        self.mass.cancel_task(MASS_SERVICE_TASK_ID)

        await self._cancel_mdns_browser()

        aiozc = self._aiozc
        if self._mass_service_info:
            with contextlib.suppress(Exception):
                assert aiozc is not None
                await aiozc.async_unregister_service(self._mass_service_info)
            self._mass_service_info = None

        self._mdns_locks.clear()
        self._upnp_locks.clear()
        if aiozc is not None:
            with contextlib.suppress(Exception):
                await aiozc.async_close()
            self._aiozc = None
        if self._player_aiozc is not None:
            with contextlib.suppress(Exception):
                await self._player_aiozc.async_close()
            self._player_aiozc = None

    async def run_provider_discovery(self, provider: ProviderInstanceType) -> None:
        """Run discovery for a specific provider."""
        if provider.manifest.mdns_discovery:
            await self._replay_mdns_discovery(provider)
        if provider.manifest.upnp_discovery:
            await self._run_upnp_discovery_cycle(set(provider.manifest.upnp_discovery))
        self._schedule_periodic_upnp_discovery()

    def on_provider_unload(self, instance_id: str) -> None:
        """Clean up provider-specific discovery state."""
        self._mdns_locks.pop(instance_id, None)
        self._upnp_locks.pop(instance_id, None)
        self._schedule_periodic_upnp_discovery()

    async def follow_player_network(self) -> None:
        """Search for players on the network(s) the streams controller serves them on."""
        zc_args = await asyncio.to_thread(get_zeroconf_args, self.mass.streams.use_all_networks)
        if zc_args != self._aiozc_args:
            await self.aiozc.async_update_interfaces(**zc_args)
            self._aiozc_args = zc_args
        previous = None
        if (search_ip := await self._get_player_search_ip()) != self._player_search_ip:
            previous = self._player_aiozc
            self._player_aiozc = await _create_player_aiozc(search_ip) if search_ip else None
            self._player_search_ip = search_ip
            if search_ip:
                self.logger.info("Searching for players on the network of %s only", search_ip)
        try:
            # a new browser asks for the services on every network it is on now
            await self._setup_mdns_browser()
        finally:
            if previous is not None:
                await previous.async_close()
        self.mass.create_task(self._run_upnp_discovery_cycle(), task_id=UPNP_DISCOVERY_TASK_ID)

    async def refresh_mdns_browser(self) -> None:
        """Make the mDNS browser follow the service types of the registered manifests."""
        await self._setup_mdns_browser()

    async def search_upnp_devices(
        self,
        on_response: Callable[[CaseInsensitiveDict], Coroutine[Any, Any, None]],
        search_target: str,
        timeout: int = UPNP_SEARCH_TIMEOUT,
    ) -> None:
        """
        Search for UPnP devices on every network players can be on.

        :param on_response: Called for every answer, which can be more than one per device.
        :param search_target: The SSDP search target to look for.
        :param timeout: How long to wait for answers in seconds.
        """
        # None leaves the choice of the network to the OS
        source_ips: list[str | None] = [*await self.mass.streams.get_source_ips()] or [None]
        await asyncio.gather(
            *(
                self._search_upnp_network(on_response, search_target, timeout, source_ip)
                for source_ip in source_ips
            )
        )

    async def announce_mcp_server(self, path: str) -> None:
        """
        Offer the MCP server to Home Assistant, now and on every daily re-announce.

        Only has effect when running as Home Assistant add-on.

        :param path: The path of the MCP endpoint on the internal (ingress) webserver.
        """
        self._mcp_path = path
        await self._announce_mcp_server()

    async def withdraw_mcp_server(self) -> None:
        """Withdraw the offer of the MCP server to Home Assistant."""
        self._mcp_path = None
        if (discovery_uuid := self._mcp_discovery_uuid) is None:
            return
        self._mcp_discovery_uuid = None
        try:
            await supervisor_request(self.mass, "delete", f"/discovery/{discovery_uuid}")
        except SupervisorError as err:
            self.logger.debug("Failed to withdraw the MCP server from Home Assistant: %s", err)

    async def async_find_mdns_service(
        self, service_type: str, name_filter: str | None = None, timeout: float = 3.0
    ) -> AsyncServiceInfo | None:
        """
        Find an mDNS service of the given type, checking cache first then waiting.

        :param service_type: The mDNS service type (e.g., "_raop._tcp.local.").
        :param name_filter: Device name that must exactly match the service name portion,
            or None to accept whichever instance of the service type answers first.
        :param timeout: Maximum time to wait in seconds.
        """
        deadline = asyncio.get_event_loop().time() + timeout
        # Cache keys are lowercased DNS names, so we must match case-insensitively
        name_filter_lower = None if name_filter is None else name_filter.lower()
        service_type_lower = service_type.lower()
        event = asyncio.Event()
        self._mdns_waiters.append(event)
        try:
            while True:
                # Clear before scanning so events arriving during the scan are not lost
                event.clear()
                # Check cache for matching entries
                candidates: list[str] = []
                for mdns_name in set(self.player_aiozc.zeroconf.cache.cache):
                    if service_type_lower not in mdns_name or mdns_name == service_type_lower:
                        continue
                    if name_filter_lower is not None:
                        # Use exact matching on the device name portion to prevent a device named
                        # "Foo" from cross-matching another device named "ATV Foo".
                        # mDNS names are either "MAC@DeviceName.service.local."
                        # or "DeviceName.service.local".
                        # Strip the MAC prefix only when present, so device names that legitimately
                        # contain "@" are not truncated.
                        device_part = mdns_name.split(".")[0]
                        device_name = RAOP_MAC_PREFIX.sub("", device_part, count=1)
                        if device_name != name_filter_lower:
                            continue
                    candidates.append(mdns_name)
                for index, mdns_name in enumerate(candidates):
                    # Share what is left of the budget between the candidates still to try, so a
                    # record that never answers can neither push the wait past the caller's
                    # timeout nor starve a live one behind it in the (unordered) cache.
                    remaining = deadline - asyncio.get_event_loop().time()
                    if remaining <= 0:
                        return None
                    # An unfiltered lookup keeps one share back so a candidate that goes
                    # unanswered cannot swallow the deadline an instance announcing itself
                    # mid-request needs to be rescanned into. A named lookup wants one specific
                    # record, which no rescan can produce sooner, so it spends the lot.
                    rescan_share = 1 if name_filter_lower is None else 0
                    attempt_timeout = remaining / (len(candidates) - index + rescan_share)
                    info = AsyncServiceInfo(service_type, mdns_name)
                    if await info.async_request(self.player_aiozc.zeroconf, attempt_timeout * 1000):
                        return info
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    return None
                # Wait for the next mDNS state change event, then re-check the cache
                try:
                    await asyncio.wait_for(event.wait(), timeout=remaining)
                except TimeoutError:
                    return None
        finally:
            self._mdns_waiters.remove(event)

    async def async_confirm_mdns_service(self, service_type: str, name: str, address: str) -> bool:
        """
        Ask a device at its own address whether it still offers an mDNS service.

        Its answer goes into the mDNS cache, so a service the browser had removed is reported as
        added again. A device that is away for a moment gets a few seconds to answer or to
        announce the service again.

        :param service_type: The mDNS service type, e.g. "_raop._tcp.local.".
        :param name: The service instance name.
        :param address: The IP address of the device.
        """
        # Asked from a port of our own, the device answers to that port (RFC 6762, section 6.7).
        # An answer to port 5353 could go to another mDNS stack on this host instead, such as
        # Home Assistant next to the add-on.
        query = DNSOutgoing(_FLAGS_QR_QUERY, multicast=False)
        # the browser follows a service by its pointer record, so ask that back as well
        query.add_question(DNSQuestion(service_type, _TYPE_PTR, _CLASS_IN))
        query.add_question(DNSQuestion(name, _TYPE_SRV, _CLASS_IN))
        try:
            transport, protocol = await self.mass.loop.create_datagram_endpoint(
                lambda: _DirectMdnsAnswerProtocol(self.player_aiozc.zeroconf, name),
                remote_addr=(address, _MDNS_PORT),
            )
        except OSError as err:
            self.logger.debug("Cannot ask %s at %s: %s", name, address, err)
            return False
        try:
            give_up_at = self.mass.loop.time() + MDNS_RETURN_TIMEOUT
            while self.mass.loop.time() < give_up_at:
                for packet in query.packets():
                    transport.sendto(packet)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(protocol.answered.wait(), MDNS_CONFIRM_RESEND)
                    return True
                # not every device answers a direct question, but all announce their return
                if name.lower() in self.get_mdns_service_names(service_type):
                    return True
        finally:
            transport.close()
        return False

    def get_mdns_service_names(self, service_type: str) -> set[str]:
        """
        Return the names of the services of an mDNS type on the network, in lowercase.

        :param service_type: The mDNS service type, e.g. "_raop._tcp.local.".
        """
        now = current_time_millis()
        # the browser keeps the pointers fresh, a service's own records can expire before them
        return {
            record.alias_key
            for record in self.player_aiozc.zeroconf.cache.async_all_by_details(
                service_type, _TYPE_PTR, _CLASS_IN
            )
            if isinstance(record, DNSPointer) and not record.is_expired(now)
        }

    def is_seen_on_mdns(self, manifest: ProviderManifest, *, identifying: bool = False) -> bool:
        """
        Return whether a service of one of the provider's mDNS types was seen on the network.

        :param manifest: The manifest of the provider, with the types in its mdns_discovery.
        :param identifying: Leave out the types that devices of any kind announce, so that a
            match means a device of this provider is there.
        """
        return any(
            not (identifying and mdns_type in GENERIC_MDNS_TYPES)
            for mdns_type, _ in self._get_mdns_services(manifest)
        )

    def _configure_library_loggers(self) -> None:
        """Align third-party discovery logging with the discovery controller log level."""
        library_log_level = (
            logging.DEBUG
            if self.logger.isEnabledFor(VERBOSE_LOG_LEVEL)
            else self.logger.getEffectiveLevel() + 10
        )
        for logger_name in ("async_upnp_client", "zeroconf"):
            logging.getLogger(logger_name).setLevel(library_log_level)

    async def _get_player_search_ip(self) -> str | None:
        """Return the address to keep the search for players to, None to search with aiozc."""
        bind_ip = self.mass.streams.bind_ip
        if bind_ip in WILDCARD_BIND_IPS or ":" in bind_ip:
            return None
        # empty for a loopback address, which is not on a network with players
        picked_network = await get_ip_per_network([bind_ip])
        local_networks = await get_ip_per_network(await get_publish_ip_candidates())
        # nothing to leave out when the picked network is the only one aiozc is on
        if not picked_network or picked_network.keys() == local_networks.keys():
            return None
        return bind_ip

    async def _setup_mdns_browser(self) -> None:
        """Create the global mDNS browser for all subscribed provider types."""
        await self._cancel_mdns_browser()

        all_types: set[str] = set()
        for manifest in self.mass.get_provider_manifests():
            all_types.update(mdns_type for mdns_type, _ in _get_mdns_subscriptions(manifest))

        if not all_types:
            return

        self._mdns_browser = AsyncServiceBrowser(
            self.player_aiozc.zeroconf,
            list(all_types),
            handlers=[self._on_mdns_service_state_change],
        )

    async def _cancel_mdns_browser(self) -> None:
        """Cancel the active mDNS browser if one is running."""
        if not self._mdns_browser:
            return

        async_cancel = getattr(self._mdns_browser, "async_cancel", None)
        cancel = getattr(self._mdns_browser, "cancel", None)
        if callable(async_cancel):
            result = async_cancel()
            if inspect.isawaitable(result):
                await result
            elif callable(cancel):
                cancel()
        elif callable(cancel):
            cancel()
        self._mdns_browser = None

    async def _register_mass_service(self) -> None:
        """Register the Music Assistant server on the network via Zeroconf."""
        async with self._mass_service_lock:
            zeroconf_type = "_mass._tcp.local."
            server_id = self.mass.server_id
            self.logger.debug("Starting Zeroconf broadcast...")
            addresses = [
                await get_ip_pton(address) for address in self.mass.webserver.publish_addresses
            ]
            if self._mass_hostname is None:
                self._mass_hostname = await self._choose_mass_hostname(addresses)
            info = AsyncServiceInfo(
                zeroconf_type,
                name=f"{server_id}.{zeroconf_type}",
                addresses=addresses,
                port=self.mass.webserver.publish_port,
                properties=self.mass.get_server_info().to_dict(),
                server=self._mass_hostname,
            )
            try:
                if self._mass_service_info:
                    await self.aiozc.async_update_service(info)
                else:
                    await self.aiozc.async_register_service(info)
                self._mass_service_info = info
            except NonUniqueNameException:
                self.logger.error(
                    "Music Assistant instance with identical name present in the local network!"
                )

    async def _choose_mass_hostname(self, own_addresses: list[bytes]) -> str:
        """
        Return the mDNS hostname to advertise the server on.

        :param own_addresses: The packed IP addresses the server publishes.
        """
        fallback = f"musicassistant-{self.mass.server_id[:6]}.local."
        if release_channel(self.mass.version) == "nightly":
            self.logger.debug("Using mDNS hostname %s", fallback)
            return fallback
        resolver = AddressResolver(MASS_MDNS_HOSTNAME)
        await resolver.async_request(self.aiozc.zeroconf, MASS_MDNS_HOSTNAME_PROBE_TIMEOUT)
        # an answer with only our own addresses comes from this host, which may carry the name
        if set(resolver.addresses_by_version(IPVersion.All)) - set(own_addresses):
            self.logger.info(
                "Another host on the network uses %s, using %s instead",
                MASS_MDNS_HOSTNAME,
                fallback,
            )
            return fallback
        self.logger.debug("Using mDNS hostname %s", MASS_MDNS_HOSTNAME)
        return MASS_MDNS_HOSTNAME

    async def _on_core_state_updated(self, event: MassEvent) -> None:
        """Refresh the advertised mdns record after the server info changed."""
        if self._aiozc is None or self.mass.closing:
            return
        await self._register_mass_service()

    def _on_mdns_service_state_change(
        self,
        zeroconf: Zeroconf,
        service_type: str,
        name: str,
        state_change: ServiceStateChange,
    ) -> None:
        """Handle mDNS service state callbacks."""

        async def process_mdns_state_change(provider: ProviderInstanceType) -> None:
            lock = self._mdns_locks.setdefault(provider.instance_id, asyncio.Lock())
            if state_change == ServiceStateChange.Removed:
                info = None
                # before the lock, so a device that does not answer holds up no other device
                with system_auth_context():
                    if not await provider.confirm_mdns_service_removed(name):
                        return
            else:
                info = AsyncServiceInfo(service_type, name)
                await info.async_request(zeroconf, 3000)
            async with lock:
                # providers handle discovery as the server: the browser keeps the context it
                # was created in, which can be that of a user's call
                with system_auth_context():
                    await provider.on_mdns_service_state_change(name, state_change, info)

        self.logger.log(
            VERBOSE_LOG_LEVEL,
            "Service %s of type %s state changed: %s",
            name,
            service_type,
            state_change,
        )
        # Notify any waiters that a new mDNS event arrived
        for waiter in self._mdns_waiters:
            waiter.set()
        for provider in list(self.mass.providers):
            if not provider.available:
                continue
            if any(
                mdns_type == service_type and fnmatchcase(name.lower(), name_pattern)
                for mdns_type, name_pattern in _get_mdns_subscriptions(provider.manifest)
            ):
                self.mass.create_task(
                    process_mdns_state_change(provider),
                    task_name=f"mdns_state_change_{provider.instance_id}",
                )

    def _get_mdns_services(self, manifest: ProviderManifest) -> list[tuple[str, str]]:
        """Return the type and lowercase name of each service on the network for a provider."""
        return [
            (mdns_type, mdns_name)
            for mdns_type, name_pattern in _get_mdns_subscriptions(manifest)
            for mdns_name in self.get_mdns_service_names(mdns_type)
            if fnmatchcase(mdns_name, name_pattern)
        ]

    async def _replay_mdns_discovery(self, provider: ProviderInstanceType) -> None:
        """Replay the cached mDNS services of a provider that are still on the network."""
        zeroconf = self.player_aiozc.zeroconf
        services = self._get_mdns_services(provider.manifest)
        trusted_since = current_time_millis() - MDNS_REPLAY_TRUSTED_AGE * 1000
        unconfirmed = {
            mdns_name
            for _, mdns_name in services
            if all(
                record.created < trusted_since
                for record in zeroconf.cache.async_entries_with_name(mdns_name)
            )
        }
        if unconfirmed:
            unconfirmed -= await self._async_confirm_mdns_services(unconfirmed)
        lock = self._mdns_locks.setdefault(provider.instance_id, asyncio.Lock())
        async with lock:
            for mdns_type, mdns_name in services:
                if mdns_name in unconfirmed:
                    self.logger.debug("Not replaying %s: it no longer answers", mdns_name)
                    continue
                info = AsyncServiceInfo(mdns_type, mdns_name)
                if await info.async_request(zeroconf, 3000):
                    # as the server, also when a user's action asked for this discovery
                    with system_auth_context():
                        await provider.on_mdns_service_state_change(
                            mdns_name, ServiceStateChange.Added, info
                        )

    async def _async_confirm_mdns_services(self, names: set[str]) -> set[str]:
        """
        Ask the network for the given mDNS services and return the ones that answer.

        :param names: The (lowercase) mDNS service instance names to ask for.
        """
        zeroconf = self.player_aiozc.zeroconf
        listener = _MdnsAnswerListener(names)
        zeroconf.async_add_listener(listener, None)
        try:
            for timeout in (MDNS_CONFIRM_RESEND, MDNS_CONFIRM_TIMEOUT - MDNS_CONFIRM_RESEND):
                # AsyncServiceInfo would answer from our cache, so ask without known answers
                for out in _mdns_srv_queries(names - listener.answered):
                    zeroconf.async_send(out)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(listener.all_answered.wait(), timeout)
                    break
        finally:
            zeroconf.async_remove_listener(listener)
        return listener.answered

    def _schedule_periodic_upnp_discovery(self) -> None:
        """Ensure the periodic SSDP discovery cycle matches active subscriptions."""
        if not self._get_upnp_subscriptions():
            self.mass.cancel_timer(UPNP_DISCOVERY_TIMER_ID)
            self.mass.cancel_task(UPNP_DISCOVERY_TASK_ID)
            return

        def run_discovery() -> None:
            self.mass.create_task(
                self._run_upnp_discovery_cycle(),
                task_id=UPNP_DISCOVERY_TASK_ID,
            )

        self.mass.call_later(
            UPNP_DISCOVERY_INTERVAL,
            run_discovery,
            task_id=UPNP_DISCOVERY_TIMER_ID,
        )

    def _get_upnp_subscriptions(self) -> dict[str, list[ProviderInstanceType]]:
        """Return active SSDP subscriptions keyed by search target."""
        subscriptions: dict[str, list[ProviderInstanceType]] = defaultdict(list)
        for provider in list(self.mass.providers):
            if not provider.available or not provider.manifest.upnp_discovery:
                continue
            for search_target in provider.manifest.upnp_discovery:
                subscriptions[search_target].append(provider)
        return subscriptions

    async def _run_upnp_discovery_cycle(self, search_targets: set[str] | None = None) -> None:
        """Run one SSDP discovery cycle for all active subscriptions."""
        try:
            async with self._upnp_run_lock:
                subscriptions = self._get_upnp_subscriptions()
                if search_targets is not None:
                    subscriptions = {
                        search_target: providers
                        for search_target, providers in subscriptions.items()
                        if search_target in search_targets
                    }
                if not subscriptions:
                    return

                for search_target, providers in subscriptions.items():
                    await self._run_upnp_search(search_target, providers)
        finally:
            self._schedule_periodic_upnp_discovery()

    async def _run_upnp_search(
        self,
        search_target: str,
        providers: list[ProviderInstanceType],
    ) -> None:
        """Run one SSDP search and dispatch matching responses to subscribed providers."""
        seen_results: set[tuple[str | None, str | None, str | None]] = set()

        async def on_response(discovery_info: CaseInsensitiveDict) -> None:
            dedupe_key = (
                discovery_info.get("usn"),
                discovery_info.get("location"),
                discovery_info.get("_host"),
            )
            if dedupe_key in seen_results:
                return
            seen_results.add(dedupe_key)
            for provider in providers:
                if not provider.available:
                    continue
                await self._dispatch_upnp_discovery(provider, search_target, discovery_info)

        await self.search_upnp_devices(on_response, search_target)

    async def _search_upnp_network(
        self,
        on_response: Callable[[CaseInsensitiveDict], Coroutine[Any, Any, None]],
        search_target: str,
        timeout: int,
        source_ip: str | None,
    ) -> None:
        """
        Search one network for UPnP devices.

        :param on_response: Called for every answer.
        :param search_target: The SSDP search target to look for.
        :param timeout: How long to wait for answers in seconds.
        :param source_ip: Address of this host on the network to search, None to let the OS pick.
        """
        try:
            await async_upnp_search(
                on_response,
                timeout=timeout,
                search_target=search_target,
                source=(source_ip, 0) if source_ip else None,
            )
        except OSError as err:
            self.logger.warning(
                "UPnP discovery for %s failed%s: %s",
                search_target,
                f" from {source_ip}" if source_ip else "",
                err,
            )

    async def _dispatch_upnp_discovery(
        self,
        provider: ProviderInstanceType,
        search_target: str,
        discovery_info: CaseInsensitiveDict,
    ) -> None:
        """Dispatch one SSDP discovery result to a provider callback."""
        lock = self._upnp_locks.setdefault(provider.instance_id, asyncio.Lock())
        async with lock:
            try:
                # as the server: the periodic search keeps the context it was first armed in,
                # which can be that of a user's call
                with system_auth_context():
                    await provider.on_upnp_service_discovered(search_target, discovery_info)
            except Exception as err:
                self.logger.warning(
                    "Error handling UPnP discovery for %s: %s",
                    provider.name,
                    err,
                    exc_info=err if self.logger.isEnabledFor(logging.DEBUG) else None,
                )

    async def _announce_to_homeassistant(self) -> None:
        """Announce Music Assistant Ingress server to Home Assistant via Supervisor API."""
        addon_hostname = os.environ["HOSTNAME"]
        ha_integration_token = await self.mass.webserver.auth.get_homeassistant_system_user_token()
        discovery_payload = {
            "service": "music_assistant",
            "config": {
                "host": addon_hostname,
                "port": INGRESS_SERVER_PORT,
                "auth_token": ha_integration_token,
            },
        }
        try:
            result = await supervisor_request(
                self.mass, "post", "/discovery", json_data=discovery_payload
            )
            self.logger.debug(
                "Successfully announced to Home Assistant. Discovery UUID: %s",
                result.get("uuid") if isinstance(result, dict) else None,
            )
        except (SupervisorError, ValueError) as err:
            self.logger.warning("Failed to announce to Home Assistant: %s", err)
        await self._announce_mcp_server()

    async def _announce_mcp_server(self) -> None:
        """Announce the MCP server to Home Assistant via Supervisor API, when offered."""
        if self._mcp_path is None or not self.mass.running_as_hass_addon:
            return
        discovery_payload = {
            "service": "mcp",
            "config": {
                "url": f"http://{os.environ['HOSTNAME']}:{INGRESS_SERVER_PORT}{self._mcp_path}",
                "token": await self.mass.webserver.auth.get_homeassistant_system_user_token(),
            },
        }
        try:
            result = await supervisor_request(
                self.mass, "post", "/discovery", json_data=discovery_payload
            )
        except SupervisorError as err:
            # an add-on whose config does not list the mcp discovery service yet is refused
            if err.status == 403:
                if not self._mcp_refusal_logged:
                    self._mcp_refusal_logged = True
                    self.logger.info(
                        "Home Assistant does not accept the MCP server discovery yet: %s", err
                    )
                return
            self.logger.warning("Failed to announce the MCP server to Home Assistant: %s", err)
            return
        self._mcp_discovery_uuid = result.get("uuid") if isinstance(result, dict) else None

    def _schedule_periodic_ha_announce(self) -> None:
        """Schedule the periodic (re)announce to Home Assistant."""

        def run_announce() -> None:
            self.mass.create_task(self._announce_to_homeassistant())
            self._schedule_periodic_ha_announce()

        self.mass.call_later(
            HA_ANNOUNCE_INTERVAL,
            run_announce,
            task_id=HA_ANNOUNCE_TIMER_ID,
        )


class _MdnsAnswerListener(RecordUpdateListener):
    """Collect which of a set of mDNS service names receive a record from the network."""

    def __init__(self, names: set[str]) -> None:
        """
        Initialize the listener.

        :param names: The (lowercase) mDNS service instance names to watch.
        """
        super().__init__()
        self._names = names
        self.answered: set[str] = set()
        self.all_answered = asyncio.Event()

    def async_update_records(self, zc: Zeroconf, now: float, records: list[RecordUpdate]) -> None:
        """Mark the watched names that received a record."""
        for record_update in records:
            if (name := record_update.new.key) in self._names:
                self.answered.add(name)
        if self.answered == self._names:
            self.all_answered.set()


class _DirectMdnsAnswerProtocol(asyncio.DatagramProtocol):
    """Hand zeroconf the answer of a device that was asked for an mDNS service directly."""

    def __init__(self, zeroconf: Zeroconf, name: str) -> None:
        """
        Initialize the protocol.

        :param zeroconf: The zeroconf instance that takes the answer.
        :param name: The mDNS service instance name that was asked for.
        """
        self._zeroconf = zeroconf
        self._name = name.lower()
        self.answered = asyncio.Event()

    def datagram_received(self, data: bytes, addr: tuple[str | Any, int]) -> None:
        """Take the first answer that names the service."""
        msg = DNSIncoming(data)
        if self.answered.is_set() or not msg.valid or msg.is_query():
            return
        if any(record.key == self._name for record in msg.answers()):
            # an answer to a port of our own carries a TTL of 10 s, but zeroconf keeps a
            # pointer record for at least 1125 s, and the browser follows the service by it
            self._zeroconf.record_manager.async_updates_from_response(msg)
            self.answered.set()


async def _create_player_aiozc(source_ip: str) -> AsyncZeroconf:
    """
    Return an AsyncZeroconf instance that only hears the devices on one network.

    :param source_ip: The IPv4 address of this host on that network.
    """
    aiozc = AsyncZeroconf(interfaces=[source_ip], ip_version=IPVersion.V4Only)
    try:
        await aiozc.zeroconf.async_wait_for_start()
        if sys.platform == "linux":
            # Linux gives a multicast socket what arrives for a group on any network another
            # socket of this host joined it on, so without this it hears the networks of aiozc
            # as well
            for reader in aiozc.zeroconf.engine.readers:
                reader.sock.setsockopt(socket.IPPROTO_IP, _IP_MULTICAST_ALL, 0)
    except BaseException:
        await aiozc.async_close()
        raise
    return aiozc


def _get_mdns_subscriptions(manifest: ProviderManifest) -> list[tuple[str, str]]:
    """Return the service type and lowercase name pattern of each mdns_discovery entry."""
    subscriptions: list[tuple[str, str]] = []
    for entry in manifest.mdns_discovery or ():
        # an entry is a type ("_sonos._tcp.local."), with or without a name pattern before it
        mdns_type = ".".join(entry.rsplit(".", 4)[-4:])
        subscriptions.append((mdns_type, "*" if entry == mdns_type else entry.lower()))
    return subscriptions


def _mdns_srv_queries(names: set[str]) -> list[DNSOutgoing]:
    """
    Return SRV queries for the given mDNS service names, each small enough for one packet.

    :param names: The mDNS service instance names to ask for.
    """
    # zeroconf flags every packet but the last of a split query as truncated, and responders
    # then wait 400-500 ms for the rest before they answer (RFC 6762, section 7.2)
    queries: list[DNSOutgoing] = []
    size = _MAX_MSG_TYPICAL
    for name in names:
        # the uncompressed name (a length byte per label plus the root) and its type and class
        question_size = len(name.encode()) + 1 + 4
        if size + question_size > _MAX_MSG_TYPICAL:
            queries.append(DNSOutgoing(_FLAGS_QR_QUERY))
            size = _DNS_PACKET_HEADER_LEN
        queries[-1].add_question(DNSQuestion(name, _TYPE_SRV, _CLASS_IN))
        size += question_size
    return queries
