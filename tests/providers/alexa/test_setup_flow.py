"""Tests for the setup flow of the Alexa provider."""

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import make_mocked_request

from music_assistant.models.setup_flow import SetupFlowContext, SetupSession
from music_assistant.providers.alexa.setup_flow import _proxy_login


async def test_login_over_remote_access_resumes_the_setup_on_the_server() -> None:
    """The login page is one of this server, which resumes the setup itself after the login."""
    routes: dict[str, Any] = {}
    mass = MagicMock()
    mass.webserver.base_url = "http://test.local:8095"
    mass.webserver.register_dynamic_route = lambda path, handler: (
        routes.update({path: handler}) or (lambda: routes.pop(path))
    )
    session = SetupSession(
        mass,
        "flow-test",
        SetupFlowContext(kind="setup", reason="user", domain="alexa"),
        AsyncMock(),
        server_url="https://ma.example.org",
        remote_id="KDMFRYEYL3GH6YCBRKXQZRNLLA",
    )
    proxy = MagicMock()
    proxy.return_value.all_handler = AsyncMock(
        return_value=SimpleNamespace(text="Successfully logged in")
    )
    requested: list[str] = []

    async def get(url: str) -> None:
        requested.append(url)
        path = url.removeprefix("http://test.local:8095")
        await routes[path](make_mocked_request("GET", path))

    http = MagicMock()
    http.return_value.__aenter__ = AsyncMock(return_value=SimpleNamespace(get=get))
    http.return_value.__aexit__ = AsyncMock(return_value=False)
    login = MagicMock(test_loggedin=AsyncMock(return_value=True))

    with (
        patch("music_assistant.providers.alexa.setup_flow.AlexaProxy", proxy),
        patch("music_assistant.providers.alexa.setup_flow.aiohttp.ClientSession", http),
    ):
        task = asyncio.create_task(_proxy_login(session, login))
        await session.wait_for_step_change(5)
        assert session.current_step is not None
        login_path = "/setup_flow/alexa_proxy/flow-test/"
        assert session.current_step.url == f"https://ma.example.org{login_path}"
        await routes[f"{login_path}*"](cast("Any", make_mocked_request("GET", login_path)))
        assert await asyncio.wait_for(task, 5) is True

    assert requested == ["http://test.local:8095/setup_flow/callback/flow-test"]
