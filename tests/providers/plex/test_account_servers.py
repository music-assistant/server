"""Tests for connecting to a Plex server from the account's server list (local, remote, relay)."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from xml.etree import ElementTree as ET

import plexapi
import pytest
import requests
from music_assistant_models.errors import LoginFailed, SetupFailedError
from plexapi.myplex import MyPlexResource

from music_assistant.models.setup_flow import StepExpiredError
from music_assistant.providers.plex import PlexProvider
from music_assistant.providers.plex.constants import (
    CONF_AUTH_TOKEN,
    CONF_LIBRARY_ID,
    CONF_LOCAL_SERVER_IP,
    CONF_LOCAL_SERVER_PORT,
    CONF_LOCAL_SERVER_SSL,
    CONF_LOCAL_SERVER_VERIFY_CERT,
    CONF_SERVER_ID,
    SERVER_CHOICE_MANUAL,
)
from music_assistant.providers.plex.helpers import (
    CONF_LIBRARY_TYPE,
    SUPPORTED_FEATURES,
    PlexAccountServer,
    PlexSectionInfo,
    PlexServerAccessError,
    connect_account_server,
    list_account_servers,
)
from music_assistant.providers.plex.setup_flow import run_setup

ACCOUNT_TOKEN = "account-token"
SERVER_TOKEN = "server-token"
SERVER_ID = "server-abc"
LOCAL_URL = "https://192-168-1-2.abc.plex.direct:32400"
LOCAL_HTTP_URL = "http://192.168.1.2:32400"
REMOTE_URL = "https://203-0-113-1.abc.plex.direct:32400"
RELAY_URL = "https://198-51-100-1.abc.plex.direct:8443"

SECTION = PlexSectionInfo(
    display_name="Server / Music",
    section_title="Music",
    server_name="Server",
    section_type="artist",
    is_tracking_progress=False,
)


def _resource(
    machine_id: str = SERVER_ID,
    name: str = "Server",
    owned: bool = True,
    provides: str = "server",
    product: str = "Plex Media Server",
    remote_url: str = REMOTE_URL,
) -> MyPlexResource:
    """Build a plex.tv resource with a relay, a remote and a local connection, in that order."""
    data = ET.Element(
        "resource",
        {
            "clientIdentifier": machine_id,
            "name": name,
            "owned": str(int(owned)),
            "provides": provides,
            "product": product,
            "accessToken": SERVER_TOKEN,
        },
    )
    connections = ET.SubElement(data, "connections")
    for uri, address, port, local, relay in (
        (RELAY_URL, "198.51.100.1", "8443", "0", "1"),
        (remote_url, "203.0.113.1", "32400", "0", "0"),
        (LOCAL_URL, "192.168.1.2", "32400", "1", "0"),
    ):
        ET.SubElement(
            connections,
            "connection",
            {"uri": uri, "address": address, "port": port, "local": local, "relay": relay},
        )
    return MyPlexResource(MagicMock(), data)


class _Network:
    """A requests session on a network where the given addresses answer as the given servers."""

    def __init__(self, servers: dict[str, str]) -> None:
        self.servers = servers
        # an address in here only answers once its event is set
        self.held: dict[str, threading.Event] = {}
        self.requests: list[tuple[str, str | None, float]] = []

    def get(self, url: str, headers: dict[str, str], timeout: float, **_kwargs: Any) -> Any:
        self.requests.append((url, headers.get("X-Plex-Token"), timeout))
        base_url, _, path = url.rpartition("/")
        if held := self.held.get(base_url):
            held.wait(timeout=5)
        if (machine_id := self.servers.get(base_url)) is None:
            raise requests.exceptions.ConnectTimeout(f"{base_url} timed out")
        if path == "identity":
            body = {"MediaContainer": {"machineIdentifier": machine_id}}
            return MagicMock(status_code=200, json=lambda: body)
        return MagicMock(
            status_code=200, text=f'<MediaContainer machineIdentifier="{machine_id}"/>'
        )


def _connect(network: _Network, resource: MyPlexResource | None = None) -> Any:
    """Connect to SERVER_ID on the given network."""
    account = MagicMock()
    account.resources.return_value = [resource or _resource()]
    with patch("music_assistant.providers.plex.helpers.requests.Session", return_value=network):
        return connect_account_server(ACCOUNT_TOKEN, SERVER_ID, myplex_account=account)


# --- helpers ----------------------------------------------------------------------------


def test_list_account_servers() -> None:
    """Owned servers come first (also one plex.tv lists as "sync"), then shared ones."""
    account = MagicMock()
    account.resources.return_value = [
        _resource("shared", "Alpha", owned=False),
        _resource("phone", "Phone", provides="client,player", product="Plexamp"),
        _resource("synced", "Zulu", provides="sync"),
        _resource("own", "Mike"),
    ]
    assert list_account_servers(ACCOUNT_TOKEN, myplex_account=account) == [
        PlexAccountServer(server_id="own", name="Mike", owned=True),
        PlexAccountServer(server_id="synced", name="Zulu", owned=True),
        PlexAccountServer(server_id="shared", name="Alpha", owned=False),
    ]


@pytest.mark.parametrize(
    ("answering", "expected"),
    [
        ([RELAY_URL, REMOTE_URL, LOCAL_URL], LOCAL_URL),
        ([RELAY_URL, REMOTE_URL], REMOTE_URL),
        ([RELAY_URL], RELAY_URL),
    ],
    ids=["local", "remote", "relay"],
)
def test_connect_prefers_local_then_remote_then_relay(answering: list[str], expected: str) -> None:
    """The most preferred of the connections that answer is used."""
    assert _connect(_Network(dict.fromkeys(answering, SERVER_ID)))._baseurl == expected


def test_connect_does_not_wait_for_a_silent_address() -> None:
    """A preferred address that stays silent does not hold up one that answered."""
    network = _Network({LOCAL_URL: SERVER_ID, RELAY_URL: SERVER_ID})
    network.held[LOCAL_URL] = threading.Event()
    with patch("music_assistant.providers.plex.helpers.SERVER_PREFERRED_CONNECTION_GRACE", 0.1):
        server = _connect(network)
    network.held[LOCAL_URL].set()
    assert server._baseurl == RELAY_URL


def test_connect_refuses_another_server() -> None:
    """Another Plex server that answers at an address is not used and never gets the token."""
    network = _Network({LOCAL_HTTP_URL: "other-server", RELAY_URL: SERVER_ID})
    server = _connect(network)
    assert server._baseurl == RELAY_URL
    assert server.machineIdentifier == SERVER_ID
    assert {url for url, token, _ in network.requests if token} == {f"{RELAY_URL}/"}


@pytest.mark.parametrize(
    ("http_url", "listed_remote_url"),
    [
        ("http://203.0.113.1:32400", REMOTE_URL),
        ("http://198.51.100.1:8443", REMOTE_URL),
        ("http://203.0.113.1:32400", "http://203.0.113.1:32400"),
    ],
    ids=["remote", "relay", "remote listed as http"],
)
def test_remote_and_relay_connections_need_https(http_url: str, listed_remote_url: str) -> None:
    """A remote or relay address is never tried over http, so the token is never sent there."""
    network = _Network({http_url: SERVER_ID})
    with pytest.raises(requests.exceptions.ConnectionError):
        _connect(network, _resource(remote_url=listed_remote_url))
    assert not [url for url, _, _ in network.requests if url.startswith(f"{http_url}/")]


def test_local_connection_may_use_http() -> None:
    """On the local network a server without https is still reached over http."""
    network = _Network({LOCAL_HTTP_URL: SERVER_ID})
    assert _connect(network)._baseurl == LOCAL_HTTP_URL


def test_connected_server_uses_the_default_timeout() -> None:
    """The short timeout for trying the addresses does not apply to later requests."""
    network = _Network({LOCAL_URL: SERVER_ID})
    server = _connect(network)
    server.query("/library")
    assert network.requests[-1] == (f"{LOCAL_URL}/library", ACCOUNT_TOKEN, plexapi.TIMEOUT)


def test_connect_to_shared_server_uses_its_own_token() -> None:
    """A server shared with the account is reached with its own token, not the account's."""
    network = _Network({REMOTE_URL: SERVER_ID})
    assert _connect(network, _resource(owned=False))._token == SERVER_TOKEN


def test_connect_without_an_answer_is_a_connection_error() -> None:
    """When no connection answers, the server is unreachable."""
    with pytest.raises(requests.exceptions.ConnectionError):
        _connect(_Network({}))


# --- provider connection ----------------------------------------------------------------


def _make_provider(setup_data: dict[str, Any]) -> PlexProvider:
    """Create a PlexProvider with the given setup data."""
    mock_mass = MagicMock()
    mock_config = MagicMock()
    mock_config.instance_id = "plex_instance_1"
    config_values = {"library_type": "music", "log_level": "INFO"}
    mock_config.get_value = lambda key, default=None: config_values.get(key, default)
    mock_mass.config.get = lambda key, default=None: (
        setup_data if str(key).endswith("/setup_data") else default
    )
    mock_mass.config.get_raw_provider_config_value = lambda _instance_id, _key: None
    mock_mass.config.decrypt_string = lambda value: value
    mock_manifest = MagicMock()
    mock_manifest.type = "music"
    mock_manifest.domain = "plex"
    provider = PlexProvider(mock_mass, mock_manifest, mock_config, SUPPORTED_FEATURES)
    provider.get_myplex_account_and_refresh_token = AsyncMock(  # type: ignore[method-assign]
        return_value=MagicMock()
    )
    provider._cleanup_stale_library_mappings = AsyncMock()  # type: ignore[method-assign]
    return provider


def _account_server_setup(**extra: Any) -> dict[str, Any]:
    return {
        CONF_AUTH_TOKEN: ACCOUNT_TOKEN,
        CONF_SERVER_ID: SERVER_ID,
        CONF_LIBRARY_ID: "Server / Music",
        CONF_LIBRARY_TYPE: "music",
        **extra,
    }


async def test_provider_connects_to_account_server() -> None:
    """A server picked from the account is reached through plex.tv, not a stored address."""
    provider = _make_provider(
        # an address stored by an earlier setup is ignored once a server is picked
        _account_server_setup(
            **{
                CONF_LOCAL_SERVER_IP: "192.168.1.77",
                CONF_LOCAL_SERVER_PORT: 32400,
                CONF_LOCAL_SERVER_SSL: True,
                CONF_LOCAL_SERVER_VERIFY_CERT: False,
            }
        )
    )
    with (
        patch(
            "music_assistant.providers.plex.connect_account_server",
            return_value=MagicMock(_baseurl=RELAY_URL),
        ) as connect,
        patch("music_assistant.providers.plex.PlexServer") as plex_server,
    ):
        await provider.handle_async_init()
    assert connect.call_args.args == (ACCOUNT_TOKEN, SERVER_ID)
    plex_server.assert_not_called()
    assert provider._baseurl == RELAY_URL
    # plex.direct connections have valid certificates
    assert provider._verify_ssl is True


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (requests.exceptions.ConnectionError("unreachable"), SetupFailedError),
        (PlexServerAccessError("no access"), LoginFailed),
    ],
    ids=["unreachable", "no-access"],
)
async def test_provider_account_server_errors(error: Exception, expected: type[Exception]) -> None:
    """An unreachable server is retried later, one without access needs a new sign-in."""
    provider = _make_provider(_account_server_setup())
    with (
        patch("music_assistant.providers.plex.connect_account_server", side_effect=error),
        pytest.raises(expected),
    ):
        await provider.handle_async_init()


async def test_provider_without_server_id_connects_by_address() -> None:
    """A setup made by address (without a stored server id) connects to that address."""
    provider = _make_provider(
        {
            CONF_AUTH_TOKEN: ACCOUNT_TOKEN,
            CONF_LOCAL_SERVER_IP: "192.168.1.77",
            CONF_LOCAL_SERVER_PORT: 32400,
            CONF_LOCAL_SERVER_SSL: False,
            CONF_LOCAL_SERVER_VERIFY_CERT: False,
            CONF_LIBRARY_ID: "Server / Music",
            CONF_LIBRARY_TYPE: "music",
        }
    )
    with (
        patch("music_assistant.providers.plex.connect_account_server") as connect,
        patch(
            "music_assistant.providers.plex.resolve_server_auth_token",
            return_value=SERVER_TOKEN,
        ),
        patch("music_assistant.providers.plex.PlexServer") as plex_server,
    ):
        await provider.handle_async_init()
    connect.assert_not_called()
    assert plex_server.call_args.args == ("http://192.168.1.77:32400", SERVER_TOKEN)


# --- setup flow -------------------------------------------------------------------------


class _FlowSession:
    """Minimal setup session that answers every form with the given server choices."""

    def __init__(self, server_choices: list[str], setup_data: dict[str, Any] | None = None):
        self.mass = MagicMock()
        self.mass.config.get = lambda _key, default=None: default
        self.context = SimpleNamespace(setup_data=setup_data or {}, instance_id=None)
        self.server_choices = list(server_choices)
        self.forms: list[tuple[str, dict[str, Any] | None]] = []
        self.entries: dict[str, list[Any]] = {}
        self.finished: dict[str, Any] | None = None

    async def form(
        self,
        entries: list[Any],
        step_id: str,
        errors: dict[str, Any] | None = None,
        last_step: bool = False,
    ) -> dict[str, Any]:
        self.forms.append((step_id, errors))
        self.entries[step_id] = entries
        if step_id == "account_server":
            return {CONF_SERVER_ID: self.server_choices.pop(0)}
        if step_id == "server":
            return {
                CONF_LOCAL_SERVER_IP: "192.168.1.77",
                CONF_LOCAL_SERVER_PORT: 32400,
                CONF_LOCAL_SERVER_SSL: False,
                CONF_LOCAL_SERVER_VERIFY_CERT: False,
            }
        return {CONF_LIBRARY_ID: "Server / Music", CONF_LIBRARY_TYPE: "music"}

    async def progress_until(self, awaitable: Any, **_kwargs: Any) -> Any:
        return await awaitable

    async def finish(self, data: dict[str, Any]) -> None:
        self.finished = data


SERVERS = [
    PlexAccountServer(server_id=SERVER_ID, name="Server", owned=True),
    PlexAccountServer(server_id="shared", name="Friend", owned=False),
]


async def _run_account_setup(
    session: _FlowSession,
    account_sections: AsyncMock,
    servers: list[PlexAccountServer] | Exception = SERVERS,
) -> AsyncMock:
    """Run the setup flow signed in, with the given account servers; return get_section_info."""
    address_sections = AsyncMock(return_value=[SECTION])
    list_servers = (
        MagicMock(side_effect=servers)
        if isinstance(servers, Exception)
        else MagicMock(return_value=servers)
    )
    with (
        patch(
            "music_assistant.providers.plex.setup_flow._authenticate",
            AsyncMock(return_value=ACCOUNT_TOKEN),
        ),
        patch("music_assistant.providers.plex.setup_flow.list_account_servers", list_servers),
        patch(
            "music_assistant.providers.plex.setup_flow.discover_local_servers",
            AsyncMock(return_value=(None, None)),
        ),
        patch(
            "music_assistant.providers.plex.setup_flow.get_account_server_section_info",
            account_sections,
        ),
        patch("music_assistant.providers.plex.setup_flow.get_section_info", address_sections),
    ):
        await run_setup(session)  # type: ignore[arg-type]
    return address_sections


async def test_setup_flow_picks_server_from_account() -> None:
    """A signed-in user picks a server from the account and no address is asked for."""
    session = _FlowSession([SERVER_ID])
    account_sections = AsyncMock(return_value=[SECTION])
    address_sections = await _run_account_setup(session, account_sections)
    assert [step for step, _ in session.forms] == ["account_server", "library"]
    options = session.entries["account_server"][0].options
    assert [option.value for option in options] == [SERVER_ID, "shared", SERVER_CHOICE_MANUAL]
    account_sections.assert_awaited_once_with(ACCOUNT_TOKEN, SERVER_ID)
    address_sections.assert_not_called()
    assert session.finished is not None
    assert session.finished[CONF_SERVER_ID] == SERVER_ID
    assert CONF_LOCAL_SERVER_IP not in session.finished


async def test_setup_flow_manual_choice_asks_for_address() -> None:
    """Choosing to enter the address shows the server form and clears a picked server."""
    session = _FlowSession([SERVER_CHOICE_MANUAL], setup_data={CONF_SERVER_ID: SERVER_ID})
    account_sections = AsyncMock()
    address_sections = await _run_account_setup(session, account_sections)
    assert [step for step, _ in session.forms] == ["account_server", "server", "library"]
    account_sections.assert_not_called()
    address_sections.assert_awaited_once()
    assert session.finished is not None
    assert session.finished[CONF_SERVER_ID] == ""
    assert session.finished[CONF_LOCAL_SERVER_IP] == "192.168.1.77"


async def test_setup_flow_unreachable_account_server_asks_again() -> None:
    """A server none of whose connections answer gives an error on the server choice."""
    session = _FlowSession([SERVER_ID, "shared"])
    account_sections = AsyncMock(
        side_effect=[requests.exceptions.ConnectionError("unreachable"), [SECTION]]
    )
    await _run_account_setup(session, account_sections)
    assert session.forms[:2] == [
        ("account_server", None),
        ("account_server", {"base": "cannot_connect_account_server"}),
    ]
    assert session.finished is not None
    assert session.finished[CONF_SERVER_ID] == "shared"


@pytest.mark.parametrize(
    "servers",
    [
        [],
        PlexServerAccessError("plex.tv"),
        requests.exceptions.ReadTimeout("plex.tv"),
        StepExpiredError("loading_servers"),
    ],
    ids=["none", "plex.tv-error", "plex.tv-unreachable", "step-expired"],
)
async def test_setup_flow_without_account_servers_asks_for_address(
    servers: list[PlexAccountServer] | Exception,
) -> None:
    """When plex.tv lists no servers (or fails), the address is entered by hand."""
    session = _FlowSession([])
    await _run_account_setup(session, AsyncMock(), servers=servers)
    assert [step for step, _ in session.forms] == ["server", "library"]
    assert session.finished is not None
    assert session.finished[CONF_SERVER_ID] == ""


async def test_setup_flow_reconfigure_keeps_manual_default() -> None:
    """Reconfiguring a server entered by hand preselects entering the address."""
    session = _FlowSession([SERVER_CHOICE_MANUAL], setup_data={CONF_LOCAL_SERVER_IP: "10.0.0.2"})
    await _run_account_setup(session, AsyncMock())
    assert session.entries["account_server"][0].value == SERVER_CHOICE_MANUAL
