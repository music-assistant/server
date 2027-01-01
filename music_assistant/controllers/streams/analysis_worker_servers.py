"""The Music Assistant servers an analysis worker can pair with: found on the network, or typed."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from aiohttp import ClientError, ClientTimeout
from yarl import URL
from zeroconf import IPVersion, ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

from music_assistant.controllers.webserver.controller import DEFAULT_SERVER_PORT

if TYPE_CHECKING:
    from aiohttp import ClientSession
    from zeroconf import Zeroconf

    from music_assistant.mass import MusicAssistant

# the mDNS service a Music Assistant server announces itself with
MASS_SERVICE_TYPE: Final = "_mass._tcp.local."
_LOOKUP_MILLISECONDS: Final = 3000
_INFO_TIMEOUT: Final = ClientTimeout(total=10)


@dataclass(frozen=True)
class FoundServer:
    """A Music Assistant server, as it describes itself."""

    server_id: str
    name: str
    version: str
    # the base URL of its web port
    url: str


class ServerNotFoundError(Exception):
    """Raised when an address does not answer as a Music Assistant server."""


async def server_at(http_session: ClientSession, address: str) -> FoundServer:
    """
    Return the Music Assistant server at an address, as its open /info describes it.

    :param http_session: The HTTP session to ask the server with.
    :param address: The URL of the server, or its host with or without a port: the web port
        of a server when it names none.
    :raises ServerNotFoundError: When the address does not answer as a Music Assistant server.
    """
    url = _server_url(address)
    try:
        async with http_session.get(
            f"{url}/info", timeout=_INFO_TIMEOUT, allow_redirects=False
        ) as response:
            info = await response.json(content_type=None) if response.status == 200 else None
    except (ClientError, OSError, TimeoutError) as err:
        raise ServerNotFoundError(f"Could not reach a Music Assistant server at {url}") from err
    except ValueError:
        info = None
    if not isinstance(info, dict):
        raise ServerNotFoundError(f"{url} does not answer as a Music Assistant server")
    server_id, version = info.get("server_id"), info.get("server_version")
    if not (isinstance(server_id, str) and isinstance(version, str)):
        raise ServerNotFoundError(f"{url} does not answer as a Music Assistant server")
    return FoundServer(server_id, str(info.get("name") or url), version, url)


class ServerFinder:
    """The Music Assistant servers that announce themselves on the network of this machine."""

    def __init__(self, mass: MusicAssistant) -> None:
        """
        Initialize the finder.

        :param mass: The MusicAssistant instance, whose zeroconf the finder listens on.
        """
        self.mass = mass
        # by the mDNS name of the service of each server
        self._servers: dict[str, FoundServer] = {}
        self._browser: AsyncServiceBrowser | None = None

    def start(self) -> None:
        """Start looking for servers."""
        self._browser = AsyncServiceBrowser(
            self.mass.discovery.aiozc.zeroconf,
            MASS_SERVICE_TYPE,
            handlers=[self._on_service_change],
        )

    async def close(self) -> None:
        """Stop looking for servers."""
        if self._browser is not None:
            await self._browser.async_cancel()
            self._browser = None

    @property
    def servers(self) -> list[FoundServer]:
        """Return the servers that are on the network now, by name."""
        return sorted(self._servers.values(), key=lambda server: server.name.casefold())

    def with_id(self, server_id: str) -> FoundServer | None:
        """
        Return the server with an id as it announces itself now, None when it does not.

        :param server_id: The id of the server.
        """
        return next((s for s in self._servers.values() if s.server_id == server_id), None)

    def _on_service_change(
        self, zeroconf: Zeroconf, service_type: str, name: str, state_change: ServiceStateChange
    ) -> None:
        """Take in that a server came, changed or left; zeroconf calls this by these names."""
        if state_change is ServiceStateChange.Removed:
            self._servers.pop(name, None)
            return
        self.mass.create_task(
            self._look_up(zeroconf, service_type, name), task_name="analysis_worker_server_lookup"
        )

    async def _look_up(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        """Ask a server that announced itself what it is and where."""
        info = AsyncServiceInfo(service_type, name)
        if not await info.async_request(zeroconf, _LOOKUP_MILLISECONDS):
            return
        properties = info.decoded_properties
        addresses = info.parsed_addresses(IPVersion.V4Only)
        # the URL the server gives out itself knows whether its web port speaks TLS
        url = properties.get("base_url") or (
            f"http://{addresses[0]}:{info.port}" if addresses else None
        )
        if (server_id := properties.get("server_id")) and url:
            self._servers[name] = FoundServer(
                server_id,
                properties.get("name") or url,
                properties.get("server_version") or "",
                url.rstrip("/"),
            )


def _server_url(address: str) -> str:
    """Return the base URL of the web port that an address stands for."""
    text = address.strip()
    not_an_address = f"{text or 'That'} is not the address of a server"
    try:
        if "://" in text:
            url = URL(text)
        else:
            url = URL(f"http://{text}")
            if url.explicit_port is None:
                url = url.with_port(DEFAULT_SERVER_PORT)
        base_url = str(url.origin())
    except ValueError as err:
        raise ServerNotFoundError(not_an_address) from err
    if url.scheme not in ("http", "https"):
        raise ServerNotFoundError(not_an_address)
    return base_url
