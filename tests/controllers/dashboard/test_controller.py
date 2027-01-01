"""Tests for the DashboardController."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch
from urllib.parse import parse_qs, urlparse

import pytest
from music_assistant_models.dashboard import DashboardDevice, DashboardSession
from music_assistant_models.enums import DashboardType, EventType
from music_assistant_models.errors import (
    ActionUnavailable,
    InsufficientPermissions,
    InvalidCommand,
    MusicAssistantError,
)

from music_assistant.controllers.dashboard import DashboardController
from music_assistant.controllers.dashboard.controller import (
    ALL_DASHBOARD_TYPES,
    DASHBOARD_VIEWER_USERNAME,
    NOW_PLAYING_WAVEFORM_KEY,
    URL_DASHBOARD_EXPIRY_SECONDS,
    VIEWER_KEY_PARAM,
    _Cast,
    _RegisteredDashboard,
)
from music_assistant.mass import MusicAssistant

VIEWER_KEY = "test-viewer-key"
PARTY_KEY = "dashboard.party.show_visualizer"


def _make_controller() -> DashboardController:
    """Build a DashboardController on a mocked mass."""
    mass = MagicMock()
    mass.config.get_raw_core_config_value.return_value = "GLOBAL"
    # neither casting mechanism configured by default: individual tests opt in
    mass.webserver.base_url = ""
    mass.webserver.external_url = None
    mass.webserver.remote_access.is_enabled = False
    mass.webserver.remote_access.remote_id = ""
    mass.version = "0.0.0"
    controller = DashboardController(mass)
    controller.logger = MagicMock()
    return controller


def _add_cast(
    controller: DashboardController,
    dashboard_id: str = "dash1",
    dashboard: DashboardType = DashboardType.PARTY,
    *,
    owner_id: str | None = None,
    viewer_key: str = VIEWER_KEY,
    player_id: str | None = None,
) -> DashboardSession:
    """Put a cast on screen for dashboard_id and return its public session."""
    session = DashboardSession(
        dashboard_id=dashboard_id, name="Living Room", dashboard=dashboard, player_id=player_id
    )
    controller._casts[dashboard_id] = _Cast(
        session=session, viewer_key=viewer_key, owner_id=owner_id
    )
    return session


def _query(url: str) -> dict[str, str]:
    """Parse a URL's query string into a flat dict for easy assertions."""
    return {key: values[0] for key, values in parse_qs(urlparse(url).query).items()}


def _route_query(url: str) -> dict[str, str]:
    """Parse the query string of the frontend route a launched URL points at."""
    route = _query(url)["path"]
    return {key: values[0] for key, values in parse_qs(urlparse(route).query).items()}


async def test_resolve_dashboard_url_uses_https_base_url_when_configured() -> None:
    """An https base url is preferred and used same-origin, without a remote_id."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]
    controller.mass.webserver.remote_access.is_enabled = True  # type: ignore[misc]
    controller.mass.webserver.remote_access.remote_id = "remote123"  # type: ignore[misc]

    with patch.object(
        DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")
    ):
        url = await controller.resolve_dashboard_url(DashboardType.PARTY, None)

    assert url.startswith("https://mass.example.com?")
    query = _query(url)
    assert query == {"dashboard": "code456", "path": "/party"}


async def test_resolve_dashboard_url_uses_remote_access_when_no_https_base() -> None:
    """Falls back to the app.music-assistant.io portal, with the remote_id and the local url."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "http://192.168.1.10:8095"  # type: ignore[misc]
    controller.mass.webserver.remote_access.is_enabled = True  # type: ignore[misc]
    controller.mass.webserver.remote_access.remote_id = "remote123"  # type: ignore[misc]
    controller.mass.version = "2.17.150"

    with patch.object(
        DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")
    ):
        url = await controller.resolve_dashboard_url(DashboardType.PARTY, None)

    assert url.startswith("https://app.music-assistant.io/stable/?")
    query = _query(url)
    assert query == {
        "remote_id": "remote123",
        "local_url": "http://192.168.1.10:8095",
        "dashboard": "code456",
        "path": "/party",
    }


async def test_resolve_dashboard_url_uses_https_external_url_when_base_is_http() -> None:
    """An https external url is used same origin when the base url is plain http."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "http://192.168.1.10:8095"  # type: ignore[misc]
    controller.mass.webserver.external_url = "https://ma.example.com/music"  # type: ignore[misc]
    controller.mass.webserver.remote_access.is_enabled = True  # type: ignore[misc]
    controller.mass.webserver.remote_access.remote_id = "remote123"  # type: ignore[misc]

    with patch.object(
        DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")
    ):
        url = await controller.resolve_dashboard_url(DashboardType.PARTY, None)

    assert url.startswith("https://ma.example.com/music?")
    assert _query(url) == {"dashboard": "code456", "path": "/party"}


async def test_resolve_dashboard_url_ignores_http_external_url() -> None:
    """A plain http external url does not qualify for casting."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "http://192.168.1.10:8095"  # type: ignore[misc]
    controller.mass.webserver.external_url = "http://ma.example.com"  # type: ignore[misc]

    with pytest.raises(ActionUnavailable):
        await controller.resolve_dashboard_url(DashboardType.PARTY, None)


async def test_resolve_dashboard_url_raises_when_neither_configured() -> None:
    """Neither an https base url nor remote access is available: casting is unavailable."""
    controller = _make_controller()

    with pytest.raises(ActionUnavailable):
        await controller.resolve_dashboard_url(DashboardType.PARTY, None)


async def test_resolve_dashboard_url_now_playing_requires_player_id() -> None:
    """The now_playing dashboard cannot be shown without a player_id."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]

    with pytest.raises(InvalidCommand):
        await controller.resolve_dashboard_url(DashboardType.NOW_PLAYING, None)


async def test_resolve_dashboard_url_now_playing_embeds_player_id_in_path() -> None:
    """The now_playing route carries the player_id as its own query param."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]

    with patch.object(
        DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")
    ):
        url = await controller.resolve_dashboard_url(DashboardType.NOW_PLAYING, "player1")

    query = _query(url)
    assert query["path"] == "/now-playing?player=player1"


async def test_resolve_dashboard_url_encodes_player_id() -> None:
    """A player_id with reserved characters is url-encoded in the now_playing route."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]

    with patch.object(
        DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")
    ):
        url = await controller.resolve_dashboard_url(DashboardType.NOW_PLAYING, "a&b=c d")

    query = _query(url)
    assert query["path"] == "/now-playing?player=a%26b%3Dc+d"


@pytest.mark.parametrize(
    ("player_id", "expected"),
    [
        # dlna/wiim UDNs and MAC-based ids (bluesound, squeezelite, samsung_wam)
        ("uuid:FF98F7F4-EEC9-70AF", "uuid:FF98F7F4-EEC9-70AF"),
        ("20:F8:3B:09:6B:92", "20:F8:3B:09:6B:92"),
        # alexa uses the device name the user typed, verbatim
        ("Marvin's Echo (Kitchen)!", "Marvin's+Echo+(Kitchen)!"),
        # every remaining safe character, so the set cannot silently shrink
        ("a*b@c,d;e$f/g", "a*b@c,d;e$f/g"),
    ],
)
async def test_resolve_dashboard_url_keeps_route_safe_chars_literal(
    player_id: str, expected: str
) -> None:
    """The now_playing route leaves the characters the frontend's router keeps literal."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]

    with patch.object(
        DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")
    ):
        url = await controller.resolve_dashboard_url(DashboardType.NOW_PLAYING, player_id)

    assert _query(url)["path"] == f"/now-playing?player={expected}"


@pytest.mark.parametrize(
    ("dashboard", "player_id", "expected_path"),
    [
        (DashboardType.PARTY, None, "/party?dashboard_id=chromecast_abc"),
        (
            DashboardType.NOW_PLAYING,
            "player1",
            "/now-playing?player=player1&dashboard_id=chromecast_abc",
        ),
        (DashboardType.MUSIC_QUIZ, None, "/music-quiz/dashboard?dashboard_id=chromecast_abc"),
    ],
)
async def test_resolve_dashboard_url_embeds_dashboard_id(
    dashboard: DashboardType, player_id: str | None, expected_path: str
) -> None:
    """The endpoint's dashboard id rides along in the route so the viewer knows its session."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]
    _add_cast(controller, "chromecast_abc", dashboard, player_id=player_id)

    with patch.object(
        DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")
    ):
        url = await controller.resolve_dashboard_url(
            dashboard, player_id, dashboard_id="chromecast_abc"
        )

    path = _query(url)["path"]
    assert path.startswith(expected_path)
    assert _route_query(url)[VIEWER_KEY_PARAM] == VIEWER_KEY


async def test_resolve_dashboard_url_viewer_key_is_stable_until_the_session_ends() -> None:
    """Re-resolving keeps the key a showing display carries; hiding drops it."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]
    _add_cast(controller)

    async def resolve() -> str | None:
        with patch.object(
            DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")
        ):
            url = await controller.resolve_dashboard_url(
                DashboardType.PARTY, None, dashboard_id="dash1"
            )
        return _route_query(url).get(VIEWER_KEY_PARAM)

    assert await resolve() == VIEWER_KEY
    assert await resolve() == VIEWER_KEY

    await controller.hide_dashboard("dash1")
    assert await resolve() is None


async def test_resolve_dashboard_url_rejects_unknown_dashboard_type() -> None:
    """An UNKNOWN dashboard type is never a valid target to cast."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]

    with pytest.raises(InvalidCommand):
        await controller.resolve_dashboard_url(DashboardType.UNKNOWN, None)


async def test_resolve_dashboard_url_prefer_local_uses_plain_http_base() -> None:
    """prefer_local returns the plain local base url, bypassing the https/remote requirement."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "http://192.168.1.10:8095"  # type: ignore[misc]
    # neither an https base nor remote access is configured: the default path would raise,
    # but prefer_local skips that gate for native LAN apps
    with patch.object(
        DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")
    ):
        url = await controller.resolve_dashboard_url(
            DashboardType.NOW_PLAYING, "player1", prefer_local=True
        )

    assert url.startswith("http://192.168.1.10:8095?")
    query = _query(url)
    assert query == {"dashboard": "code456", "path": "/now-playing?player=player1"}


@pytest.mark.parametrize(
    ("version", "expected_channel"),
    [
        ("0.0.0", "nightly"),
        ("2.17.150.dev202501271200", "nightly"),
        ("2.17.150b1", "beta"),
        ("2.17.150rc1", "beta"),
        ("2.17.150", "stable"),
    ],
)
def test_frontend_channel_derivation(version: str, expected_channel: str) -> None:
    """The app.music-assistant.io channel is derived from the server version string."""
    controller = _make_controller()
    controller.mass.version = version

    assert controller._frontend_channel() == expected_channel


async def test_register_dashboard_stores_registration_and_signals() -> None:
    """Registering stores the dashboard endpoint and signals DASHBOARDS_UPDATED."""
    controller = _make_controller()

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_client_id",
        return_value="client1",
    ):
        await controller.register_dashboard(
            "dash1", "Living Room", provider_domain_hint="chromecast"
        )

    device = controller._dashboards["dash1"].device
    assert device == DashboardDevice(
        dashboard_id="dash1",
        name="Living Room",
        supported_types=set(ALL_DASHBOARD_TYPES),
        provider_domain_hint="chromecast",
    )
    controller.mass.signal_event.assert_called_once_with(  # type: ignore[attr-defined]
        EventType.DASHBOARDS_UPDATED, data=[device]
    )


async def test_register_dashboard_respects_explicit_supported_types() -> None:
    """Explicit supported_types are stored as given, not defaulted to all types."""
    controller = _make_controller()

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_client_id",
        return_value="client1",
    ):
        await controller.register_dashboard(
            "dash1", "Living Room", supported_types={DashboardType.PARTY}
        )

    assert controller._dashboards["dash1"].device.supported_types == {DashboardType.PARTY}


async def test_register_dashboard_stores_calling_client_id() -> None:
    """The registering websocket client id is captured on the registration."""
    controller = _make_controller()

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_client_id",
        return_value="client123",
    ):
        await controller.register_dashboard("dash1", "Living Room")

    assert controller._dashboards["dash1"].client_id == "client123"


async def test_register_dashboard_requires_websocket_client() -> None:
    """Registering without a websocket client context is rejected."""
    controller = _make_controller()

    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_client_id",
            return_value=None,
        ),
        pytest.raises(InvalidCommand),
    ):
        await controller.register_dashboard("dash1", "Living Room")

    assert "dash1" not in controller._dashboards


async def test_register_dashboard_rejects_empty_supported_types() -> None:
    """An explicitly empty supported_types set is a client bug, not 'supports nothing'."""
    controller = _make_controller()

    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_client_id",
            return_value="client1",
        ),
        pytest.raises(InvalidCommand),
    ):
        await controller.register_dashboard("dash1", "Living Room", supported_types=set())

    assert "dash1" not in controller._dashboards


async def test_register_dashboard_rejects_foreign_owner_collision() -> None:
    """A dashboard_id already registered by another client cannot be taken over."""
    controller = _make_controller()

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_client_id",
        return_value="client1",
    ):
        await controller.register_dashboard("dash1", "Living Room")

    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_client_id",
            return_value="client2",
        ),
        pytest.raises(InvalidCommand),
    ):
        await controller.register_dashboard("dash1", "Kitchen")

    assert controller._dashboards["dash1"].device.name == "Living Room"


async def test_register_dashboard_rejects_callback_owned_collision() -> None:
    """A dashboard_id already registered by an in-server callback cannot be taken over."""
    controller = _make_controller()
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(
        device=device, on_show=AsyncMock(), on_hide=AsyncMock()
    )

    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_client_id",
            return_value="client1",
        ),
        pytest.raises(InvalidCommand),
    ):
        await controller.register_dashboard("dash1", "Kitchen")

    assert controller._dashboards["dash1"].device.name == "Living Room"


async def test_register_dashboard_replaces_existing_registration() -> None:
    """Re-registering an existing dashboard_id replaces it (e.g. client reconnect)."""
    controller = _make_controller()

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_client_id",
        return_value="client1",
    ):
        await controller.register_dashboard("dash1", "Old Name")
        await controller.register_dashboard(
            "dash1", "New Name", supported_types={DashboardType.PARTY}
        )

    assert len(controller._dashboards) == 1
    assert controller._dashboards["dash1"].device.name == "New Name"
    assert controller._dashboards["dash1"].device.supported_types == {DashboardType.PARTY}


async def test_register_dashboard_unchanged_reregistration_does_not_signal() -> None:
    """Re-registering with identical device data does not spam DASHBOARDS_UPDATED."""
    controller = _make_controller()

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_client_id",
        return_value="client1",
    ):
        await controller.register_dashboard("dash1", "Living Room")
        controller.mass.signal_event.reset_mock()  # type: ignore[attr-defined]
        await controller.register_dashboard("dash1", "Living Room")

    controller.mass.signal_event.assert_not_called()  # type: ignore[attr-defined]


async def test_register_dashboard_handler_unchanged_reregistration_does_not_signal() -> None:
    """Handler re-registration with identical device data does not spam DASHBOARDS_UPDATED."""
    controller = _make_controller()
    device = DashboardDevice(
        dashboard_id="dash1", name="Living Room", supported_types={DashboardType.PARTY}
    )

    controller.register_dashboard_handler(device, AsyncMock(), AsyncMock())
    controller.mass.signal_event.reset_mock()  # type: ignore[attr-defined]
    controller.register_dashboard_handler(device, AsyncMock(), AsyncMock())

    controller.mass.signal_event.assert_not_called()  # type: ignore[attr-defined]


async def test_unregister_dashboard_removes_registration_and_session() -> None:
    """Unregistering drops the registration and any active session, signaling both events."""
    controller = _make_controller()
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, client_id="client1")
    _add_cast(controller, owner_id="user-1")

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_client_id",
        return_value="client1",
    ):
        await controller.unregister_dashboard("dash1")

    assert "dash1" not in controller._dashboards
    assert "dash1" not in controller._casts
    controller.mass.signal_event.assert_any_call(  # type: ignore[attr-defined]
        EventType.DASHBOARDS_UPDATED, data=[]
    )
    controller.mass.signal_event.assert_any_call(  # type: ignore[attr-defined]
        EventType.DASHBOARD_SESSIONS_UPDATED, data=[]
    )
    assert controller.mass.signal_event.call_count == 2  # type: ignore[attr-defined]


async def test_unregister_dashboard_without_session_only_signals_dashboards() -> None:
    """Unregistering an endpoint with no active session doesn't signal sessions updated."""
    controller = _make_controller()
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, client_id="client1")

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_client_id",
        return_value="client1",
    ):
        await controller.unregister_dashboard("dash1")

    controller.mass.signal_event.assert_called_once_with(  # type: ignore[attr-defined]
        EventType.DASHBOARDS_UPDATED, data=[]
    )


async def test_unregister_dashboard_unknown_id_is_noop() -> None:
    """Unregistering an unknown dashboard_id is a graceful no-op, no events signaled."""
    controller = _make_controller()

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_client_id",
        return_value="client1",
    ):
        await controller.unregister_dashboard("unknown")

    controller.mass.signal_event.assert_not_called()  # type: ignore[attr-defined]


async def test_unregister_dashboard_requires_websocket_client() -> None:
    """Unregistering without a websocket client context is rejected."""
    controller = _make_controller()

    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_client_id",
            return_value=None,
        ),
        pytest.raises(InvalidCommand),
    ):
        await controller.unregister_dashboard("dash1")


async def test_unregister_dashboard_rejects_foreign_owner() -> None:
    """Unregistering a dashboard_id owned by a different client is rejected."""
    controller = _make_controller()
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, client_id="client1")

    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_client_id",
            return_value="client2",
        ),
        pytest.raises(InvalidCommand),
    ):
        await controller.unregister_dashboard("dash1")

    assert "dash1" in controller._dashboards


async def test_unregister_dashboard_rejects_callback_owned_entry() -> None:
    """A callback-registered (client_id=None) entry cannot be unregistered via the API."""
    controller = _make_controller()
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(
        device=device, on_show=AsyncMock(), on_hide=AsyncMock()
    )

    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_client_id",
            return_value="client1",
        ),
        pytest.raises(InvalidCommand),
    ):
        await controller.unregister_dashboard("dash1")

    assert "dash1" in controller._dashboards


async def test_get_dashboards_returns_all_registered() -> None:
    """All registered dashboard endpoints are returned when no filter is given."""
    controller = _make_controller()
    device1 = DashboardDevice(dashboard_id="dash1", name="Living Room")
    device2 = DashboardDevice(
        dashboard_id="dash2", name="Kitchen", supported_types={DashboardType.PARTY}
    )
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device1)
    controller._dashboards["dash2"] = _RegisteredDashboard(device=device2)

    devices = await controller.get_dashboards()

    assert devices == [device1, device2]


async def test_get_dashboards_filters_by_supported_type() -> None:
    """Only endpoints declaring the requested dashboard type are returned."""
    controller = _make_controller()
    device1 = DashboardDevice(
        dashboard_id="dash1", name="Living Room", supported_types={DashboardType.PARTY}
    )
    device2 = DashboardDevice(
        dashboard_id="dash2", name="Kitchen", supported_types={DashboardType.NOW_PLAYING}
    )
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device1)
    controller._dashboards["dash2"] = _RegisteredDashboard(device=device2)

    devices = await controller.get_dashboards(dashboard=DashboardType.PARTY)

    assert devices == [device1]


async def test_show_dashboard_rejects_unknown_dashboard_id() -> None:
    """Showing fails when the dashboard_id does not resolve to a registration."""
    controller = _make_controller()

    with pytest.raises(InvalidCommand):
        await controller.show_dashboard("unknown", DashboardType.PARTY)


async def test_show_dashboard_rejects_unsupported_type() -> None:
    """Showing fails when the registered endpoint doesn't support the requested type."""
    controller = _make_controller()
    device = DashboardDevice(
        dashboard_id="dash1", name="Living Room", supported_types={DashboardType.NOW_PLAYING}
    )
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device)

    with pytest.raises(InvalidCommand):
        await controller.show_dashboard("dash1", DashboardType.PARTY)


async def test_show_dashboard_callback_path_invokes_on_show() -> None:
    """A callback registration delegates to on_show with the dashboard and player_id only."""
    controller = _make_controller()
    device = DashboardDevice(
        dashboard_id="dash1", name="Living Room", supported_types=set(ALL_DASHBOARD_TYPES)
    )
    on_show = AsyncMock()
    controller._dashboards["dash1"] = _RegisteredDashboard(
        device=device, on_show=on_show, on_hide=AsyncMock()
    )

    await controller.show_dashboard("dash1", DashboardType.PARTY)

    # the controller no longer resolves the url; the consumer does that itself
    on_show.assert_awaited_once_with(DashboardType.PARTY, None)

    session = controller._casts["dash1"].session
    assert session == DashboardSession(
        dashboard_id="dash1", name="Living Room", dashboard=DashboardType.PARTY
    )
    controller.mass.signal_event.assert_called_once_with(  # type: ignore[attr-defined]
        EventType.DASHBOARD_SESSIONS_UPDATED, data=[session]
    )


async def test_show_dashboard_callback_error_propagates_without_storing_session() -> None:
    """If on_show raises, the error propagates and no session is ever stored."""
    controller = _make_controller()
    device = DashboardDevice(
        dashboard_id="dash1", name="Living Room", supported_types=set(ALL_DASHBOARD_TYPES)
    )
    on_show = AsyncMock(side_effect=MusicAssistantError("cast failed"))
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, on_show=on_show)

    with pytest.raises(MusicAssistantError):
        await controller.show_dashboard("dash1", DashboardType.PARTY)

    assert "dash1" not in controller._casts
    controller.mass.signal_event.assert_not_called()  # type: ignore[attr-defined]


async def _resolve_key(controller: DashboardController) -> str:
    """Resolve a party url for dash1 and return the viewer key it carries."""
    with patch.object(DashboardController, "_get_dashboard_code", AsyncMock(return_value="code")):
        url = await controller.resolve_dashboard_url(
            DashboardType.PARTY, None, dashboard_id="dash1"
        )
    return _route_query(url)[VIEWER_KEY_PARAM]


def _register_resolving_endpoint(controller: DashboardController, keys: list[str]) -> None:
    """Register dash1 with an on_show that resolves its url like a real consumer."""
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]

    async def on_show(_dashboard: DashboardType, _player_id: str | None) -> None:
        keys.append(await _resolve_key(controller))

    device = DashboardDevice(
        dashboard_id="dash1", name="Living Room", supported_types=set(ALL_DASHBOARD_TYPES)
    )
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, on_show=on_show)


def _register_endpoint(
    controller: DashboardController,
    on_show: Callable[[DashboardType, str | None], Awaitable[None]],
) -> None:
    """Register dash1 as an in-server endpoint for every dashboard type."""
    device = DashboardDevice(
        dashboard_id="dash1", name="Living Room", supported_types=set(ALL_DASHBOARD_TYPES)
    )
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, on_show=on_show)


async def _viewer_prefs_allowed(controller: DashboardController, key: str) -> bool:
    """Whether the given key authorizes reading dash1's viewer preferences."""
    controller.mass.webserver.auth.get_user = AsyncMock(  # type: ignore[method-assign]
        return_value=_owner_user("user-1", {"visualizer_enabled": True})
    )
    try:
        await controller.get_viewer_preferences(dashboard_id="dash1", viewer_key=key)
    except InsufficientPermissions:
        return False
    return True


async def test_show_dashboard_rotates_the_viewer_key_on_every_show() -> None:
    """A replacing show invalidates the previous cast's key."""
    controller = _make_controller()
    keys: list[str] = []
    _register_resolving_endpoint(controller, keys)

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_user",
        return_value=_owner_user("user-1", None),
    ):
        await controller.show_dashboard("dash1", DashboardType.PARTY)
        await controller.show_dashboard("dash1", DashboardType.PARTY)

    first, second = keys
    assert first != second
    assert not await _viewer_prefs_allowed(controller, first)
    assert await _viewer_prefs_allowed(controller, second)


async def test_replacing_show_never_serves_the_previous_casters_preferences() -> None:
    """A viewer up with the new key while the launch is still running reads the new caster."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]
    controller.register_settings_provider(DashboardType.PARTY, frozenset({PARTY_KEY}))
    _add_cast(controller, owner_id="user-1")
    users = {
        "user-1": _owner_user("user-1", {PARTY_KEY: False}),
        "user-2": _owner_user("user-2", {PARTY_KEY: True}),
    }
    controller.mass.webserver.auth.get_user = AsyncMock(side_effect=users.get)  # type: ignore[method-assign]
    seen: list[dict[str, Any]] = []

    async def on_show(_dashboard: DashboardType, _player_id: str | None) -> None:
        key = await _resolve_key(controller)
        seen.append(await controller.get_viewer_preferences(dashboard_id="dash1", viewer_key=key))

    device = DashboardDevice(
        dashboard_id="dash1", name="Living Room", supported_types=set(ALL_DASHBOARD_TYPES)
    )
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, on_show=on_show)

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_user",
        return_value=users["user-2"],
    ):
        await controller.show_dashboard("dash1", DashboardType.PARTY)

    assert seen == [{PARTY_KEY: True}]


async def test_failed_show_leaves_the_previous_cast_its_key_and_owner() -> None:
    """A launch that fails keeps the display that is still showing working."""
    controller = _make_controller()
    keys: list[str] = []
    _register_resolving_endpoint(controller, keys)
    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_user",
        return_value=_owner_user("user-1", None),
    ):
        await controller.show_dashboard("dash1", DashboardType.PARTY)
    previous_session = controller._casts["dash1"].session

    async def failing_on_show(_dashboard: DashboardType, _player_id: str | None) -> None:
        keys.append(await _resolve_key(controller))
        raise MusicAssistantError("launch failed")

    controller._dashboards["dash1"].on_show = failing_on_show
    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_user",
            return_value=_owner_user("user-2", None),
        ),
        pytest.raises(MusicAssistantError),
    ):
        await controller.show_dashboard("dash1", DashboardType.PARTY)

    assert controller._casts["dash1"].viewer_key == keys[0]
    assert controller._casts["dash1"].owner_id == "user-1"
    assert await controller.get_dashboard_sessions() == [previous_session]
    assert await _viewer_prefs_allowed(controller, keys[0])
    assert not await _viewer_prefs_allowed(controller, keys[1])


@pytest.mark.parametrize("fail", [False, True])
async def test_hide_during_launch_stays_hidden(fail: bool) -> None:
    """A hide waits for the device to finish launching, even when the launch fails."""
    controller = _make_controller()
    _add_cast(controller)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def on_show(_dashboard: DashboardType, _player_id: str | None) -> None:
        started.set()
        await finish.wait()
        if fail:
            raise MusicAssistantError("launch failed")

    _register_endpoint(controller, on_show)
    launch = asyncio.create_task(controller.show_dashboard("dash1", DashboardType.PARTY))
    await started.wait()
    hide = asyncio.create_task(controller.hide_dashboard("dash1"))
    await asyncio.sleep(0)
    finish.set()
    assert not hide.done()
    if fail:
        with pytest.raises(MusicAssistantError):
            await launch
    else:
        await launch
    await hide

    assert "dash1" not in controller._casts
    assert "dash1" not in controller._pending_casts


async def test_slow_hide_cannot_clear_a_new_cast() -> None:
    """A show queued behind a slow hide keeps its session and viewer key."""
    controller = _make_controller()
    keys: list[str] = []
    _register_resolving_endpoint(controller, keys)
    await controller.show_dashboard("dash1", DashboardType.PARTY)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def on_hide() -> None:
        started.set()
        await finish.wait()

    controller._dashboards["dash1"].on_hide = on_hide
    hide = asyncio.create_task(controller.hide_dashboard("dash1"))
    await started.wait()
    launch = asyncio.create_task(controller.show_dashboard("dash1", DashboardType.PARTY))
    await asyncio.sleep(0)
    finish.set()
    await asyncio.gather(hide, launch)
    assert await _viewer_prefs_allowed(controller, keys[1])
    assert not await _viewer_prefs_allowed(controller, keys[0])


@pytest.mark.parametrize("fail", [False, True])
async def test_overlapping_shows_keep_the_last_successful_cast(fail: bool) -> None:
    """The first launch stays active if the queued replacement fails."""
    controller = _make_controller()
    started = asyncio.Event()
    finish = asyncio.Event()
    shown: list[DashboardType] = []

    async def on_show(dashboard: DashboardType, _player_id: str | None) -> None:
        if dashboard == DashboardType.PARTY:
            started.set()
            await finish.wait()
        elif fail:
            raise MusicAssistantError("launch failed")
        shown.append(dashboard)

    _register_endpoint(controller, on_show)

    first = asyncio.create_task(controller.show_dashboard("dash1", DashboardType.PARTY))
    await started.wait()
    second = asyncio.create_task(controller.show_dashboard("dash1", DashboardType.MUSIC_QUIZ))
    await asyncio.sleep(0)
    finish.set()
    await first
    if fail:
        with pytest.raises(MusicAssistantError):
            await second
    else:
        await second
    assert shown == (
        [DashboardType.PARTY] if fail else [DashboardType.PARTY, DashboardType.MUSIC_QUIZ]
    )
    assert controller._casts["dash1"].session.dashboard == shown[-1]
    assert "dash1" not in controller._pending_casts


async def test_a_launch_in_flight_is_listed_only_once_it_succeeds() -> None:
    """While a launch runs, sessions still list the cast that is on screen."""
    controller = _make_controller()
    previous_session = _add_cast(controller)
    listed: list[list[DashboardSession]] = []

    async def on_show(_dashboard: DashboardType, _player_id: str | None) -> None:
        listed.append(await controller.get_dashboard_sessions())

    _register_endpoint(controller, on_show)

    await controller.show_dashboard("dash1", DashboardType.MUSIC_QUIZ)

    assert listed == [[previous_session]]
    assert await controller.get_dashboard_sessions() == [controller._casts["dash1"].session]
    assert controller._casts["dash1"].session.dashboard == DashboardType.MUSIC_QUIZ


async def test_end_session_during_a_launch_keeps_the_launch() -> None:
    """The replaced cast ending mid-launch does not cancel the launch that replaced it."""
    controller = _make_controller()
    _add_cast(controller)

    async def on_show(_dashboard: DashboardType, _player_id: str | None) -> None:
        controller.end_session("dash1", "the receiver app was closed")

    _register_endpoint(controller, on_show)

    await controller.show_dashboard("dash1", DashboardType.MUSIC_QUIZ)

    assert controller._casts["dash1"].session.dashboard == DashboardType.MUSIC_QUIZ


async def test_get_url_between_shows_keeps_the_current_viewer_key() -> None:
    """Re-resolving the url after a show does not rotate the key."""
    controller = _make_controller()
    keys: list[str] = []
    _register_resolving_endpoint(controller, keys)

    await controller.show_dashboard("dash1", DashboardType.PARTY)

    assert await _resolve_key(controller) == keys[0]
    await controller.show_dashboard("dash1", DashboardType.PARTY)
    assert await _resolve_key(controller) == keys[1]


async def test_show_dashboard_api_path_emits_event_without_url() -> None:
    """An API registration emits DASHBOARD_SHOW with the session but no url, and stores it."""
    controller = _make_controller()
    device = DashboardDevice(
        dashboard_id="dash1", name="Living Room", supported_types=set(ALL_DASHBOARD_TYPES)
    )
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device)

    await controller.show_dashboard("dash1", DashboardType.NOW_PLAYING, player_id="player1")

    session = DashboardSession(
        dashboard_id="dash1",
        name="Living Room",
        dashboard=DashboardType.NOW_PLAYING,
        player_id="player1",
    )
    show_call = next(
        call
        for call in controller.mass.signal_event.call_args_list  # type: ignore[attr-defined]
        if call.args[0] == EventType.DASHBOARD_SHOW
    )
    assert show_call.kwargs == {"object_id": "dash1", "data": session}
    assert controller._casts["dash1"].session == session


async def test_show_dashboard_api_path_now_playing_requires_player_id() -> None:
    """now_playing without a player_id is rejected before any session/event is committed."""
    controller = _make_controller()
    device = DashboardDevice(
        dashboard_id="dash1", name="Living Room", supported_types=set(ALL_DASHBOARD_TYPES)
    )
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device)

    with pytest.raises(InvalidCommand):
        await controller.show_dashboard("dash1", DashboardType.NOW_PLAYING)

    assert "dash1" not in controller._casts
    controller.mass.signal_event.assert_not_called()  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("dashboard", "player_id", "expected_path"),
    [
        (DashboardType.PARTY, None, "/party"),
        (DashboardType.NOW_PLAYING, "player1", "/now-playing?player=player1"),
        # the viewer-only kiosk view, not the host page (which needs USERS_INVITE)
        (DashboardType.MUSIC_QUIZ, None, "/music-quiz/dashboard"),
    ],
)
def test_dashboard_route_resolves_expected_path(
    dashboard: DashboardType, player_id: str | None, expected_path: str
) -> None:
    """Each supported dashboard type resolves to its own frontend route."""
    controller = _make_controller()

    assert controller._dashboard_route(dashboard, player_id) == expected_path


async def test_hide_dashboard_callback_path_invokes_on_hide() -> None:
    """A callback registration's on_hide is awaited, and the session is dropped."""
    controller = _make_controller()
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    on_hide = AsyncMock()
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, on_hide=on_hide)
    _add_cast(controller, "dash1", DashboardType.PARTY)

    await controller.hide_dashboard("dash1")

    on_hide.assert_awaited_once()
    assert "dash1" not in controller._casts
    controller.mass.signal_event.assert_called_once_with(  # type: ignore[attr-defined]
        EventType.DASHBOARD_SESSIONS_UPDATED, data=[]
    )


async def test_hide_dashboard_callback_error_is_swallowed() -> None:
    """A MusicAssistantError raised by on_hide is caught and logged, not propagated."""
    controller = _make_controller()
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    on_hide = AsyncMock(side_effect=MusicAssistantError("nothing to hide"))
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, on_hide=on_hide)
    _add_cast(controller, "dash1", DashboardType.PARTY)

    await controller.hide_dashboard("dash1")  # should not raise

    assert "dash1" not in controller._casts


async def test_hide_dashboard_api_path_emits_event() -> None:
    """An API registration emits DASHBOARD_HIDE and drops the session."""
    controller = _make_controller()
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device)
    _add_cast(controller, "dash1", DashboardType.PARTY)

    await controller.hide_dashboard("dash1")

    controller.mass.signal_event.assert_any_call(  # type: ignore[attr-defined]
        EventType.DASHBOARD_HIDE, object_id="dash1"
    )
    controller.mass.signal_event.assert_any_call(  # type: ignore[attr-defined]
        EventType.DASHBOARD_SESSIONS_UPDATED, data=[]
    )
    assert "dash1" not in controller._casts


async def test_hide_dashboard_unknown_id_is_graceful_noop() -> None:
    """Hiding an unknown dashboard_id just drops any stale session, never raises."""
    controller = _make_controller()

    await controller.hide_dashboard("unknown")  # should not raise

    controller.mass.signal_event.assert_called_once_with(  # type: ignore[attr-defined]
        EventType.DASHBOARD_SESSIONS_UPDATED, data=[]
    )


async def test_end_session_removes_session_and_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ending an active session drops it, signals sessions updated, and logs a warning."""
    controller = _make_controller()
    controller.logger = logging.getLogger("test.dashboard")
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device)
    _add_cast(controller, "dash1", DashboardType.PARTY)

    with caplog.at_level(logging.WARNING, logger="test.dashboard"):
        controller.end_session("dash1", "the receiver app was closed")

    assert "dash1" not in controller._casts
    controller.mass.signal_event.assert_called_once_with(  # type: ignore[attr-defined]
        EventType.DASHBOARD_SESSIONS_UPDATED, data=[]
    )
    assert "Living Room" in caplog.text
    assert "the receiver app was closed" in caplog.text


async def test_end_session_unknown_id_is_noop() -> None:
    """Ending a session for an id without an active session is a silent no-op."""
    controller = _make_controller()

    controller.end_session("unknown", "some reason")

    controller.mass.signal_event.assert_not_called()  # type: ignore[attr-defined]


async def test_get_dashboard_sessions_returns_stored_sessions() -> None:
    """The sessions command returns all currently tracked sessions."""
    controller = _make_controller()
    session = _add_cast(controller)

    sessions = await controller.get_dashboard_sessions()

    assert sessions == [session]


async def test_get_url_for_dashboard_allows_users_invite_scope() -> None:
    """A user holding the users.invite scope may resolve any dashboard url."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]
    user = MagicMock()

    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_user",
            return_value=user,
        ),
        patch(
            "music_assistant.controllers.dashboard.controller.has_scope",
            return_value=True,
        ),
        patch.object(DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")),
    ):
        url = await controller.get_url_for_dashboard(DashboardType.PARTY)

    assert _query(url)["dashboard"] == "code456"
    assert urlparse(_query(url)["path"]).path == "/party"
    assert _route_query(url).keys() == {"dashboard_id", VIEWER_KEY_PARAM}


async def test_get_url_for_dashboard_allows_owner_with_matching_session() -> None:
    """A client owning a dashboard with a matching active session may resolve its own url."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, client_id="client1")
    _add_cast(controller, "dash1", DashboardType.PARTY)

    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_user",
            return_value=None,
        ),
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_client_id",
            return_value="client1",
        ),
        patch.object(DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")),
    ):
        url = await controller.get_url_for_dashboard(DashboardType.PARTY)

    # the caller's own dashboard id and viewer key are embedded so its viewer can identify
    # and authorize its session
    assert _query(url)["dashboard"] == "code456"
    route_query = _route_query(url)
    assert route_query["dashboard_id"] == "dash1"
    assert route_query[VIEWER_KEY_PARAM] == VIEWER_KEY


async def test_get_url_omits_preferences_for_ambiguous_display() -> None:
    """Two matching displays on one connection cannot be told apart by get_url."""
    controller = _make_controller()
    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_client_id",
            return_value="bridge",
        ),
        patch.object(DashboardController, "_get_dashboard_code", AsyncMock(return_value="code")),
    ):
        for name in ("left", "right"):
            await controller.register_dashboard(name, name)
            _add_cast(controller, name, owner_id=name, viewer_key=name)
        url = await controller.get_url_for_dashboard(DashboardType.PARTY, prefer_local=True)
    assert _query(url) == {"dashboard": "code", "path": "/party"}


async def test_get_url_for_dashboard_rejects_owner_without_session() -> None:
    """Owning a dashboard endpoint alone, without an active matching session, isn't enough."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, client_id="client1")

    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_user",
            return_value=None,
        ),
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_client_id",
            return_value="client1",
        ),
        pytest.raises(InsufficientPermissions),
    ):
        await controller.get_url_for_dashboard(DashboardType.PARTY)


async def test_get_url_for_dashboard_now_playing_session_must_match_player() -> None:
    """A now_playing session for a different player does not authorize this request."""
    controller = _make_controller()
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]
    device = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device, client_id="client1")
    _add_cast(controller, dashboard=DashboardType.NOW_PLAYING, player_id="player1")

    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_user",
            return_value=None,
        ),
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_client_id",
            return_value="client1",
        ),
        pytest.raises(InsufficientPermissions),
    ):
        await controller.get_url_for_dashboard(DashboardType.NOW_PLAYING, player_id="player2")


async def _get_now_playing_url_query(controller: DashboardController) -> dict[str, str]:
    """Return the Now Playing route query for user-1 with the users.invite scope."""
    controller.mass.webserver.base_url = "https://mass.example.com"  # type: ignore[misc]
    with (
        patch(
            "music_assistant.controllers.dashboard.controller.get_current_user",
            return_value=_owner_user("user-1", None),
        ),
        patch(
            "music_assistant.controllers.dashboard.controller.has_scope",
            return_value=True,
        ),
        patch.object(DashboardController, "_get_dashboard_code", AsyncMock(return_value="code456")),
    ):
        url = await controller.get_url_for_dashboard(DashboardType.NOW_PLAYING, player_id="player1")
    return _route_query(url)


async def test_url_dashboard_follows_the_callers_preferences() -> None:
    """A URL dashboard follows the caller's settings without appearing in the session list."""
    controller = _make_controller()
    controller.mass.webserver.auth.get_user = AsyncMock(  # type: ignore[method-assign]
        return_value=_owner_user("user-1", {NOW_PLAYING_WAVEFORM_KEY: False, "theme": "dark"})
    )

    route_query = await _get_now_playing_url_query(controller)

    assert route_query["player"] == "player1"
    prefs = await controller.get_viewer_preferences(
        route_query["dashboard_id"], route_query[VIEWER_KEY_PARAM]
    )
    assert prefs == {NOW_PLAYING_WAVEFORM_KEY: False}
    controller.mass.webserver.auth.get_user.assert_awaited_once_with("user-1")
    assert await controller.get_dashboard_sessions() == []


async def test_get_url_skips_url_dashboard_for_ambiguous_display() -> None:
    """Two matching displays prevent URL dashboard creation even with users.invite."""
    controller = _make_controller()
    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_client_id",
        return_value="bridge",
    ):
        for name in ("left", "right"):
            await controller.register_dashboard(name, name)
            _add_cast(controller, name, DashboardType.NOW_PLAYING, player_id="player1")
        route_query = await _get_now_playing_url_query(controller)

    assert route_query == {"player": "player1"}
    assert controller._url_dashboards == {}


async def test_url_dashboard_receives_preference_changes() -> None:
    """A changed setting notifies the URL dashboard viewer without listing a session."""
    controller = _make_controller()
    await _get_now_playing_url_query(controller)

    controller.notify_user_preferences_changed(
        "user-1", {NOW_PLAYING_WAVEFORM_KEY: True}, {NOW_PLAYING_WAVEFORM_KEY: False}
    )

    controller.mass.signal_event.assert_called_once_with(  # type: ignore[attr-defined]
        EventType.DASHBOARD_SESSIONS_UPDATED, data=[]
    )


async def test_url_dashboard_expires() -> None:
    """A URL dashboard expires even if the viewer stays connected."""
    controller = _make_controller()
    controller.mass.webserver.auth.get_user = AsyncMock(  # type: ignore[method-assign]
        return_value=_owner_user("user-1", {NOW_PLAYING_WAVEFORM_KEY: False})
    )
    route_query = await _get_now_playing_url_query(controller)
    dashboard_id, viewer_key = route_query["dashboard_id"], route_query[VIEWER_KEY_PARAM]
    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_client_id",
        return_value="viewer1",
    ):
        assert await controller.get_viewer_preferences(dashboard_id, viewer_key) == {
            NOW_PLAYING_WAVEFORM_KEY: False
        }
        delay, expire, *args = controller.mass.call_later.call_args.args  # type: ignore[attr-defined]
        assert delay == URL_DASHBOARD_EXPIRY_SECONDS
        expire(*args)

        with pytest.raises(InsufficientPermissions):
            await controller.get_viewer_preferences(dashboard_id, viewer_key)


async def test_handle_client_disconnected_removes_owned_registrations_and_sessions() -> None:
    """Disconnecting a client drops only that client's registrations and their sessions."""
    controller = _make_controller()
    device1 = DashboardDevice(dashboard_id="dash1", name="Living Room")
    device2 = DashboardDevice(dashboard_id="dash2", name="Kitchen")
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device1, client_id="client-a")
    controller._dashboards["dash2"] = _RegisteredDashboard(device=device2, client_id="client-b")
    _add_cast(controller, "dash1", DashboardType.PARTY)

    controller.handle_client_disconnected("client-a")

    assert "dash1" not in controller._dashboards
    assert "dash1" not in controller._casts
    assert "dash2" in controller._dashboards
    controller.mass.signal_event.assert_any_call(  # type: ignore[attr-defined]
        EventType.DASHBOARDS_UPDATED, data=[device2]
    )
    controller.mass.signal_event.assert_any_call(  # type: ignore[attr-defined]
        EventType.DASHBOARD_SESSIONS_UPDATED, data=[]
    )


async def test_handle_client_disconnected_unknown_client_is_noop() -> None:
    """Disconnecting a client with no registrations doesn't touch other clients' state."""
    controller = _make_controller()
    device1 = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device1, client_id="client-a")

    controller.handle_client_disconnected("client-other")

    assert "dash1" in controller._dashboards
    controller.mass.signal_event.assert_not_called()  # type: ignore[attr-defined]


async def test_handle_client_disconnected_only_signals_sessions_when_changed() -> None:
    """Sessions-updated is only signaled when a session was actually dropped."""
    controller = _make_controller()
    device1 = DashboardDevice(dashboard_id="dash1", name="Living Room")
    controller._dashboards["dash1"] = _RegisteredDashboard(device=device1, client_id="client-a")

    controller.handle_client_disconnected("client-a")

    controller.mass.signal_event.assert_called_once_with(  # type: ignore[attr-defined]
        EventType.DASHBOARDS_UPDATED, data=[]
    )


async def test_get_dashboard_code_creates_viewer_user_and_code(mass: MusicAssistant) -> None:
    """A dashboard code can be exchanged for a token belonging to the cast viewer user."""
    code = await mass.dashboard._get_dashboard_code()

    assert code
    result = await mass.webserver.auth.exchange_join_code(code)

    assert isinstance(result, dict)
    assert result["success"] is True
    user = await mass.webserver.auth.authenticate_with_token(result["access_token"])
    assert user is not None
    assert user.username == DASHBOARD_VIEWER_USERNAME


async def test_get_dashboard_code_mints_fresh_code_each_call(mass: MusicAssistant) -> None:
    """Two consecutive mints return different codes and both can be exchanged."""
    code1 = await mass.dashboard._get_dashboard_code()
    code2 = await mass.dashboard._get_dashboard_code()

    assert code1 != code2

    result1 = await mass.webserver.auth.exchange_join_code(code1)
    result2 = await mass.webserver.auth.exchange_join_code(code2)

    assert isinstance(result1, dict)
    assert isinstance(result2, dict)
    assert result1["success"] is True
    assert result2["success"] is True


def _owner_user(user_id: str, preferences: dict[str, Any] | None) -> MagicMock:
    """Build a user-shaped mock carrying the given preferences."""
    user = MagicMock()
    user.user_id = user_id
    user.preferences = preferences
    return user


def test_controller_follows_user_preference_changes() -> None:
    """The controller subscribes to stored preference changes when it is created."""
    controller = _make_controller()

    controller.mass.webserver.auth.subscribe_user_preferences_changed.assert_called_once_with(  # type: ignore[attr-defined]
        controller.notify_user_preferences_changed
    )


async def test_viewer_preferences_follow_the_casting_user_for_the_cast_type() -> None:
    """A viewer receives its caster's saved values of the settings registered for its type."""
    controller = _make_controller()
    controller.register_settings_provider(
        DashboardType.PARTY, frozenset({PARTY_KEY, "visualizer_preset"})
    )
    _add_cast(controller, "dash1", owner_id="user-1", viewer_key="key-party")
    _add_cast(
        controller,
        "dash2",
        DashboardType.NOW_PLAYING,
        owner_id="user-1",
        viewer_key="key-now-playing",
        player_id="player1",
    )
    owner = _owner_user(
        "user-1",
        {
            PARTY_KEY: True,
            "visualizer_preset": "martin - mandelbox explorer",
            NOW_PLAYING_WAVEFORM_KEY: False,
            "visualizer_enabled.player1": False,
            "theme": "dark",
        },
    )
    controller.mass.webserver.auth.get_user = AsyncMock(return_value=owner)  # type: ignore[method-assign]

    party = await controller.get_viewer_preferences("dash1", "key-party")
    now_playing = await controller.get_viewer_preferences("dash2", "key-now-playing")

    assert party == {PARTY_KEY: True, "visualizer_preset": "martin - mandelbox explorer"}
    assert now_playing == {NOW_PLAYING_WAVEFORM_KEY: False}


async def test_viewer_preferences_resolve_each_display_by_dashboard_id() -> None:
    """Two displays showing the same dashboard each follow their own caster's preferences."""
    controller = _make_controller()
    controller.register_settings_provider(DashboardType.PARTY, frozenset({PARTY_KEY}))
    for dashboard_id, owner_id in (("dash1", "user-1"), ("dash2", "user-2")):
        _add_cast(controller, dashboard_id, owner_id=owner_id, viewer_key=f"key-{dashboard_id}")
    users = {
        "user-1": _owner_user("user-1", {PARTY_KEY: True}),
        "user-2": _owner_user("user-2", {PARTY_KEY: False}),
    }
    controller.mass.webserver.auth.get_user = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda uid: users.get(uid)
    )

    prefs1 = await controller.get_viewer_preferences(dashboard_id="dash1", viewer_key="key-dash1")
    prefs2 = await controller.get_viewer_preferences(dashboard_id="dash2", viewer_key="key-dash2")

    assert prefs1 == {PARTY_KEY: True}
    assert prefs2 == {PARTY_KEY: False}


async def test_viewer_preferences_require_the_sessions_viewer_key() -> None:
    """A wrong key is rejected, even for a real dashboard_id."""
    controller = _make_controller()
    controller.register_settings_provider(DashboardType.PARTY, frozenset({PARTY_KEY}))
    _add_cast(controller, owner_id="user-1")
    controller.mass.webserver.auth.get_user = AsyncMock(  # type: ignore[method-assign]
        return_value=_owner_user("user-1", {PARTY_KEY: True})
    )

    with pytest.raises(InsufficientPermissions):
        await controller.get_viewer_preferences("dash1", "x")
    right = await controller.get_viewer_preferences("dash1", VIEWER_KEY)
    assert right == {PARTY_KEY: True}


async def test_dashboard_sessions_do_not_expose_the_viewer_key() -> None:
    """dashboard/sessions is readable by guests, so the key must not appear in it."""
    controller = _make_controller()
    _add_cast(controller, owner_id="user-1")

    sessions = await controller.get_dashboard_sessions()

    assert VIEWER_KEY not in str([session.to_dict() for session in sessions])
    assert "user-1" not in str([session.to_dict() for session in sessions])


async def test_viewer_preferences_with_a_valid_key_but_no_owner_are_empty() -> None:
    """A valid key whose session has no owner, or whose owner is gone, yields empty preferences."""
    controller = _make_controller()
    _add_cast(controller)
    assert await controller.get_viewer_preferences("dash1", VIEWER_KEY) == {}

    _add_cast(controller, owner_id="user-gone")
    controller.mass.webserver.auth.get_user = AsyncMock(return_value=None)  # type: ignore[method-assign]
    assert await controller.get_viewer_preferences("dash1", VIEWER_KEY) == {}


async def test_viewer_preferences_for_an_unknown_dashboard_are_rejected() -> None:
    """A dashboard_id with no stored key is rejected rather than answered with nothing."""
    controller = _make_controller()
    with pytest.raises(InsufficientPermissions):
        await controller.get_viewer_preferences("dash1", VIEWER_KEY)


async def test_settings_provider_registration_reaches_showing_viewers() -> None:
    """Registering and unregistering keys pings casts of that type and changes what they read."""
    controller = _make_controller()
    session = _add_cast(controller, owner_id="user-1")
    controller.mass.webserver.auth.get_user = AsyncMock(  # type: ignore[method-assign]
        return_value=_owner_user("user-1", {PARTY_KEY: True})
    )

    controller.register_settings_provider(DashboardType.MUSIC_QUIZ, frozenset({"other"}))
    controller.mass.signal_event.assert_not_called()  # type: ignore[attr-defined]

    unregister = controller.register_settings_provider(DashboardType.PARTY, frozenset({PARTY_KEY}))
    assert await controller.get_viewer_preferences("dash1", VIEWER_KEY) == {PARTY_KEY: True}
    unregister()
    assert await controller.get_viewer_preferences("dash1", VIEWER_KEY) == {}
    assert controller.mass.signal_event.call_args_list == [  # type: ignore[attr-defined]
        call(EventType.DASHBOARD_SESSIONS_UPDATED, data=[session]),
        call(EventType.DASHBOARD_SESSIONS_UPDATED, data=[session]),
    ]


async def test_waveform_setting_outlives_a_plugin_unregistering() -> None:
    """The built-in waveform key stays readable after a plugin drops its Now Playing keys."""
    controller = _make_controller()
    _add_cast(controller, dashboard=DashboardType.NOW_PLAYING, owner_id="user-1", player_id="p1")
    controller.mass.webserver.auth.get_user = AsyncMock(  # type: ignore[method-assign]
        return_value=_owner_user("user-1", {NOW_PLAYING_WAVEFORM_KEY: False, "plugin_key": 1})
    )

    unregister = controller.register_settings_provider(
        DashboardType.NOW_PLAYING, frozenset({"plugin_key"})
    )
    unregister()

    prefs = await controller.get_viewer_preferences("dash1", VIEWER_KEY)
    assert prefs == {NOW_PLAYING_WAVEFORM_KEY: False}


async def test_preferences_change_signals_only_for_session_owners() -> None:
    """A preference change pings sessions of that owner and nobody else."""
    controller = _make_controller()
    controller.register_settings_provider(DashboardType.PARTY, frozenset({PARTY_KEY}))
    session = _add_cast(controller, owner_id="user-1")
    before = {PARTY_KEY: False}
    after = {PARTY_KEY: True}

    controller.notify_user_preferences_changed("someone-else", before, after)
    controller.mass.signal_event.assert_not_called()  # type: ignore[attr-defined]

    controller.notify_user_preferences_changed("user-1", before, after)
    controller.mass.signal_event.assert_called_once_with(  # type: ignore[attr-defined]
        EventType.DASHBOARD_SESSIONS_UPDATED, data=[session]
    )


async def test_preferences_change_ignores_settings_a_viewer_never_sees() -> None:
    """Preferences are written whole, so only a change to the cast type's keys is worth a ping."""
    controller = _make_controller()
    controller.register_settings_provider(DashboardType.PARTY, frozenset({PARTY_KEY}))
    session = _add_cast(controller, owner_id="user-1")

    controller.notify_user_preferences_changed(
        "user-1",
        {PARTY_KEY: True, "theme": "light", NOW_PLAYING_WAVEFORM_KEY: True},
        {PARTY_KEY: True, "theme": "dark", NOW_PLAYING_WAVEFORM_KEY: False},
    )
    controller.mass.signal_event.assert_not_called()  # type: ignore[attr-defined]

    controller.notify_user_preferences_changed("user-1", None, {PARTY_KEY: True, "theme": "dark"})
    controller.mass.signal_event.assert_called_once_with(  # type: ignore[attr-defined]
        EventType.DASHBOARD_SESSIONS_UPDATED, data=[session]
    )


async def test_preferences_change_signals_a_revert_and_a_removal() -> None:
    """Reverting a registered key, or dropping it from the replacement, each signal."""
    controller = _make_controller()
    controller.register_settings_provider(DashboardType.PARTY, frozenset({PARTY_KEY}))
    _add_cast(controller, owner_id="user-1")

    controller.notify_user_preferences_changed("user-1", {PARTY_KEY: True}, {PARTY_KEY: False})
    controller.notify_user_preferences_changed("user-1", {PARTY_KEY: False}, {})
    assert controller.mass.signal_event.call_count == 2  # type: ignore[attr-defined]


async def test_preferences_change_reaches_a_launch_in_flight() -> None:
    """A viewer already up with a pending launch's key hears about its caster's changes."""
    controller = _make_controller()
    controller.register_settings_provider(DashboardType.PARTY, frozenset({PARTY_KEY}))

    async def on_show(_dashboard: DashboardType, _player_id: str | None) -> None:
        controller.notify_user_preferences_changed("user-1", {}, {PARTY_KEY: True})

    _register_endpoint(controller, on_show)

    with patch(
        "music_assistant.controllers.dashboard.controller.get_current_user",
        return_value=_owner_user("user-1", None),
    ):
        await controller.show_dashboard("dash1", DashboardType.PARTY)

    # one ping from the change during the launch, one for the launch itself
    assert controller.mass.signal_event.call_count == 2  # type: ignore[attr-defined]
