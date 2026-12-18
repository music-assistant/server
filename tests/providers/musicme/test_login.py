"""Test signing in to the MusicMe API."""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import (
    ClientPayloadError,
    ClientResponseError,
    ConnectionTimeoutError,
    RequestInfo,
)
from multidict import CIMultiDict, CIMultiDictProxy
from music_assistant_models.errors import (
    LoginFailed,
    MusicAssistantError,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from yarl import URL

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME
from music_assistant.providers.musicme.provider import MusicMeProvider

EMAIL = "someone+music@example.com"
PASSWORD = "p&ss=w%rd #+é"
SIGNED_IN = {"results": {"user": {"id": "0123456789abcdef"}}}
LIBRARY_SIGNED_IN = {
    "results": {"user": {"id": "0123456789abcdef"}, "library": {"id": 1, "name": "Library"}}
}
UNKNOWN_USER = {"code": 201, "type": "ResourceNotFound", "message": "User not found"}


def _encrypt(payload: dict[str, Any]) -> str:
    """Return a payload the way the MusicMe API sends it."""
    hex_chars = "".join(f"{ord(char) ^ 0xAA:02X}" for char in json.dumps(payload))
    swapped_length = len(hex_chars) // 2 - (len(hex_chars) // 2) % 2
    split = len(hex_chars) - swapped_length
    return "0" * 11 + "8" + hex_chars[split:] + hex_chars[:split] + "0" * 8


def _mock_session(
    status: int = 200, body: str = "", headers: dict[str, str] | None = None
) -> MagicMock:
    """Return a client session that answers every request with the given response."""
    response = MagicMock(status=status, reason="Forbidden", headers=headers or {})
    response.text = AsyncMock(return_value=body)
    request = MagicMock()
    request.__aenter__ = AsyncMock(return_value=response)
    request.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock(closed=False)
    session.get = MagicMock(return_value=request)
    session.close = AsyncMock()
    return session


async def _init_provider(provider: MusicMeProvider, session: MagicMock) -> None:
    """Initialize the provider with test credentials on top of a mocked session."""
    setup_data = {CONF_USERNAME: EMAIL, CONF_PASSWORD: PASSWORD}
    with (
        patch.object(provider, "get_setup_value", side_effect=setup_data.get),
        patch(
            "music_assistant.providers.musicme.provider.create_clientsession",
            return_value=session,
        ),
    ):
        await provider.handle_async_init()


async def test_sign_in_stores_the_user_id(provider: MusicMeProvider) -> None:
    """Test that the user id of the sign-in response is used by the calls that follow."""
    session = _mock_session(body=_encrypt(SIGNED_IN))

    await _init_provider(provider, session)

    assert "userid=0123456789abcdef" in provider._build_base_params()
    session.close.assert_not_called()


async def test_sign_in_sends_the_credentials_unaltered(provider: MusicMeProvider) -> None:
    """Test that special characters in the credentials reach the API as typed."""
    session = _mock_session(body=_encrypt(SIGNED_IN))

    await _init_provider(provider, session)

    url = URL(session.get.call_args.args[0])
    assert url.path.endswith("/medialibrary/signin")
    assert url.query["login"] == EMAIL
    assert url.query["password"] == PASSWORD


@pytest.mark.parametrize(
    ("signed_in", "streamable", "available"),
    [
        (SIGNED_IN, 0, False),
        (SIGNED_IN, 1, False),
        (SIGNED_IN, 2, True),
        (LIBRARY_SIGNED_IN, 0, False),
        (LIBRARY_SIGNED_IN, 1, True),
        (LIBRARY_SIGNED_IN, 2, True),
    ],
)
async def test_only_library_accounts_play_the_library_catalogue(
    provider: MusicMeProvider, signed_in: dict[str, Any], streamable: int, available: bool
) -> None:
    """Test that what other accounts only get a sample of is available to a library account."""
    await _init_provider(provider, _mock_session(body=_encrypt(signed_in)))

    album = provider._parse_album({"barcode": "001", "name": "Album", "streamable": streamable})
    track = provider._parse_track({"barcode": "001-01_01", "streamable": streamable})

    assert album.available is available
    assert track.available is available


async def test_refused_sign_in_tells_why(provider: MusicMeProvider) -> None:
    """Test that a refused sign-in fails the login with the reason MusicMe gives."""
    session = _mock_session(body=_encrypt(UNKNOWN_USER))

    with pytest.raises(LoginFailed, match="User not found"):
        await _init_provider(provider, session)

    session.close.assert_awaited_once()


async def test_unreadable_response_is_not_a_refused_login(provider: MusicMeProvider) -> None:
    """Test that an unreadable response is reported as temporary, so loading is retried."""
    session = _mock_session(body="<html>maintenance</html>")

    with pytest.raises(ResourceTemporarilyUnavailable):
        await _init_provider(provider, session)

    session.close.assert_awaited_once()


@pytest.mark.parametrize(
    "payload",
    [
        {"message": "invalid credentials", "results": []},
        {"message": "invalid credentials", "results": None},
        {"message": "invalid credentials", "results": {"user": None}},
        {"message": "invalid credentials", "results": {"user": []}},
    ],
)
async def test_refused_sign_in_without_a_user_tells_why(
    provider: MusicMeProvider, payload: dict[str, Any]
) -> None:
    """Test that a refusal is recognized whatever MusicMe puts in place of the user."""
    with pytest.raises(LoginFailed, match="invalid credentials"):
        await _init_provider(provider, _mock_session(body=_encrypt(payload)))


async def test_unauthorized_sign_in_is_a_refused_login(provider: MusicMeProvider) -> None:
    """Test that a 401 asks for other credentials instead of being retried."""
    with pytest.raises(LoginFailed):
        await _init_provider(provider, _mock_session(status=401))


async def test_rate_limit_outlives_a_reload(provider: MusicMeProvider) -> None:
    """Test that loading again sends nothing while MusicMe still asks to wait."""
    limited = _mock_session(status=429, headers={"Retry-After": "300"})
    with pytest.raises(RetriesExhausted):
        await _init_provider(provider, limited)

    reloaded = _mock_session(body=_encrypt(SIGNED_IN))
    with pytest.raises(RetriesExhausted):
        await _init_provider(provider, reloaded)

    reloaded.get.assert_not_called()


@pytest.mark.parametrize("status", [500, 502, 504, 520])
async def test_server_error_is_temporary(provider: MusicMeProvider, status: int) -> None:
    """Test that loading is retried when MusicMe has a server error."""
    with pytest.raises(RetriesExhausted):
        await _init_provider(provider, _mock_session(status=status))


async def test_cancelled_sign_in_closes_the_session(provider: MusicMeProvider) -> None:
    """Test that the session is closed when loading the provider takes too long."""
    session = _mock_session()
    session.get.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _init_provider(provider, session)

    session.close.assert_awaited_once()


def _errors_with_url() -> list[Exception]:
    """Return the errors aiohttp raises with the requested url in their message."""
    url = URL("https://api/signin").with_query(login=EMAIL, password=PASSWORD)
    request = RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
    return [
        ClientResponseError(request, (), status=400, message="Invalid header token"),
        ConnectionTimeoutError(f"Connection timeout to host {url}"),
        ClientPayloadError(f"Response payload is not completed: {url}"),
    ]


@pytest.mark.parametrize("error", [None, *_errors_with_url()], ids=lambda err: type(err).__name__)
async def test_failed_request_does_not_expose_the_credentials(
    provider: MusicMeProvider, caplog: pytest.LogCaptureFixture, error: Exception | None
) -> None:
    """Test that no error, traceback or log line holds the credentials sent in the url."""
    session = _mock_session(status=403)
    session.get.side_effect = error

    with caplog.at_level(logging.DEBUG), pytest.raises(MusicAssistantError) as exc_info:
        await _init_provider(provider, session)

    exposed = "".join(traceback.format_exception(exc_info.value)) + caplog.text
    assert "/medialibrary/signin" in exposed
    assert "password=" not in exposed
    assert "example.com" not in exposed
    session.close.assert_awaited_once()
