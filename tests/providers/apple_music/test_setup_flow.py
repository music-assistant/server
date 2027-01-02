"""Unit tests for the Apple Music setup flow helpers."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientError
from aiohttp.test_utils import make_mocked_request

from music_assistant.models.setup_flow import SetupFlowContext, SetupSession
from music_assistant.providers.apple_music.setup_flow import (
    _app_token_accepted,
    _musickit_authenticate,
)


class _FakeRequestCtx:
    """Minimal async context manager mimicking aiohttp's request context."""

    def __init__(self, status: int) -> None:
        self._response = MagicMock(status=status)

    async def __aenter__(self) -> MagicMock:
        return self._response

    async def __aexit__(self, *_exc: object) -> bool:
        return False


def _make_mass(status: int) -> MagicMock:
    mass = MagicMock()
    mass.http_session.get = MagicMock(return_value=_FakeRequestCtx(status))
    return mass


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, True),
        (401, False),
        (403, False),
        # a throttled or broken /v1/test says nothing about the token itself
        (429, None),
        (500, None),
        (503, None),
    ],
)
@pytest.mark.asyncio
async def test_app_token_accepted_per_status(status: int, expected: bool | None) -> None:
    """Only an explicit rejection by Apple marks the developer token as invalid."""
    assert await _app_token_accepted(_make_mass(status), "app-token") is expected


@pytest.mark.asyncio
async def test_app_token_accepted_empty_token_is_rejected() -> None:
    """An empty (e.g. not provisioned) token is rejected without calling the API."""
    mass = _make_mass(200)
    assert await _app_token_accepted(mass, "") is False
    mass.http_session.get.assert_not_called()


@pytest.mark.asyncio
async def test_app_token_accepted_network_error_is_inconclusive() -> None:
    """An unreachable API does not make a valid token look invalid."""
    mass = MagicMock()
    mass.http_session.get = MagicMock(side_effect=ClientError("boom"))
    assert await _app_token_accepted(mass, "app-token") is None


async def test_sign_in_page_over_remote_access_returns_to_the_server() -> None:
    """The sign-in page posts its result to the server it comes from."""
    routes: dict[str, Any] = {}
    mass = MagicMock()
    mass.version = "0.0.0"
    mass.webserver.register_dynamic_route = lambda path, handler: (
        routes.update({path: handler}) or (lambda: routes.pop(path))
    )
    session = SetupSession(
        mass,
        "flow-test",
        SetupFlowContext(kind="setup", reason="user", domain="apple_music"),
        AsyncMock(),
        server_url="https://ma.example.org",
        remote_id="KDMFRYEYL3GH6YCBRKXQZRNLLA",
    )
    task = asyncio.create_task(_musickit_authenticate(session, "app-token"))
    await session.wait_for_step_change(5)

    assert session.current_step is not None
    page_path = "/apple_music_auth/flow-test/"
    assert session.current_step.url == f"https://ma.example.org{page_path}index.html"
    script = await routes[f"{page_path}index.js"](make_mocked_request("GET", page_path))
    callback_path = "/setup_flow/callback/flow-test"
    assert f'return_url="https://ma.example.org{callback_path}"' in script.body.decode()
    await routes[callback_path](make_mocked_request("GET", f"{callback_path}?token=abc"))
    assert await asyncio.wait_for(task, 5) == {"token": "abc"}
