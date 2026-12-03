"""Tests for the URL used to reach the in-process Sendspin server."""

from unittest.mock import MagicMock, Mock

import pytest
from music_assistant_models.auth import User, UserRole

from music_assistant.controllers.webserver.controller import WebserverController

_GUEST_USER = User(user_id="guest", username="guest", role=UserRole.GUEST)
_FULL_USER = User(user_id="user", username="user", role=UserRole.USER)


@pytest.fixture
def webserver(mock_mass: MagicMock) -> WebserverController:
    """Create a WebserverController backed by a mocked Music Assistant instance."""
    return WebserverController(mock_mass)


def _with_sendspin_server(mock_mass: MagicMock, *, port: int = 8927) -> None:
    mock_mass.streams.bind_ip = "0.0.0.0"
    mock_mass.streams.publish_ip = "192.168.1.5"
    mock_mass.get_provider.return_value = Mock(server_port=port)


@pytest.mark.parametrize(
    ("bind_ip", "publish_ip", "expected"),
    [
        # pinned to a single interface: loopback would not reach the server
        ("192.168.1.5", "192.168.1.5", "ws://192.168.1.5:8927/sendspin"),
        ("fd00::5", "fd00::5", "ws://[fd00::5]:8927/sendspin"),
        # wildcard bind: loopback reaches the server, whatever is advertised.
        # a publish_ip that only exists outside a container/NAT must never be dialed
        ("0.0.0.0", "203.0.113.10", "ws://127.0.0.1:8927/sendspin"),
        ("::", "192.168.1.5", "ws://127.0.0.1:8927/sendspin"),
        ("0.0.0.0", "fd00::1", "ws://[::1]:8927/sendspin"),
        ("::", "fd00::1", "ws://[::1]:8927/sendspin"),
        ("", "192.168.1.5", "ws://127.0.0.1:8927/sendspin"),
    ],
)
def test_url_follows_the_bind_address(
    webserver: WebserverController,
    mock_mass: MagicMock,
    bind_ip: str,
    publish_ip: str,
    expected: str,
) -> None:
    """Verify the URL resolves to an address that exists on this host."""
    mock_mass.streams.bind_ip = bind_ip
    mock_mass.streams.publish_ip = publish_ip
    mock_mass.get_provider.return_value = Mock(server_port=8927)

    assert webserver.internal_sendspin_url == expected


def test_url_uses_the_port_sendspin_listens_on(
    webserver: WebserverController, mock_mass: MagicMock
) -> None:
    """Verify the URL names the port the Sendspin server listens on."""
    mock_mass.streams.bind_ip = "0.0.0.0"
    mock_mass.streams.publish_ip = "192.168.1.5"
    mock_mass.get_provider.return_value = Mock(server_port=9027)

    assert webserver.internal_sendspin_url == "ws://127.0.0.1:9027/sendspin"


def test_no_url_without_the_sendspin_provider(
    webserver: WebserverController, mock_mass: MagicMock
) -> None:
    """Verify there is no URL while the Sendspin provider is not loaded."""
    mock_mass.get_provider.return_value = None

    assert webserver.internal_sendspin_url is None


def test_a_user_who_may_control_is_forwarded_without_withholding(
    webserver: WebserverController, mock_mass: MagicMock
) -> None:
    """A user who may control players keeps every role on its Sendspin connection."""
    _with_sendspin_server(mock_mass)

    assert webserver.internal_sendspin_url_for_user(_FULL_USER) == "ws://127.0.0.1:8927/sendspin"


def test_a_guest_is_forwarded_with_the_controller_role_withheld(
    webserver: WebserverController, mock_mass: MagicMock
) -> None:
    """A guest may not control players, so its Sendspin connection withholds the controller role."""
    _with_sendspin_server(mock_mass)

    assert (
        webserver.internal_sendspin_url_for_user(_GUEST_USER)
        == "ws://127.0.0.1:8927/sendspin?withhold_roles=controller"
    )


def test_an_unauthenticated_connection_withholds_the_controller_role(
    webserver: WebserverController, mock_mass: MagicMock
) -> None:
    """Without a signed-in user the controller role is withheld as well."""
    _with_sendspin_server(mock_mass)

    assert (
        webserver.internal_sendspin_url_for_user(None)
        == "ws://127.0.0.1:8927/sendspin?withhold_roles=controller"
    )


def test_no_url_for_a_user_without_the_sendspin_provider(
    webserver: WebserverController, mock_mass: MagicMock
) -> None:
    """Verify there is no URL for a user while the Sendspin provider is not loaded."""
    mock_mass.get_provider.return_value = None

    assert webserver.internal_sendspin_url_for_user(_GUEST_USER) is None
