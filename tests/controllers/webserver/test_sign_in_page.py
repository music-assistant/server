"""Tests for the sign-in page of the server and the password sign-in it posts."""

from __future__ import annotations

import html
import json
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from aiohttp.streams import StreamReader
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.auth import UserRole
from yarl import URL

from music_assistant.constants import RESOURCES_DIR
from music_assistant.controllers.webserver.controller import (
    SIGN_IN_CONSENT_HEADERS,
    WebserverController,
)
from music_assistant.controllers.webserver.helpers.auth_providers import BuiltinLoginProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.mass import MusicAssistant

SERVER_HOST = "192.168.1.50:8095"
HOME_ASSISTANT_RETURN_URL = "http://192.168.1.20:8123/auth/external/callback?state=abc"
BLOCKED_RETURN_URL = "javascript:alert(1)"
TRUSTED_RETURN_URLS = [
    "https://my.home-assistant.io/redirect/oauth?state=abc",
    f"http://{SERVER_HOST}/?state=abc",
    "musicassistant://auth/callback?state=abc",
]
CREDENTIALS = {"username": "person", "password": "correct horse battery"}


@pytest.fixture
async def webserver(mass_minimal: MusicAssistant) -> AsyncGenerator[WebserverController]:
    """
    Provide a webserver controller with one user who signs in with a password.

    :param mass_minimal: The minimal server to run the controller on.
    """
    # creating a user migrates playlog rows through the music controller
    mass_minimal.music = MagicMock()
    mass_minimal.music.database.execute = AsyncMock()
    mass_minimal.music.database.commit = AsyncMock()
    webserver = WebserverController(mass_minimal)
    mass_minimal.webserver = webserver
    webserver.config = await mass_minimal.config.get_core_config("webserver")
    await webserver.auth.setup()
    try:
        builtin = webserver.auth.login_providers["builtin"]
        assert isinstance(builtin, BuiltinLoginProvider)
        await builtin.create_user_with_password(
            CREDENTIALS["username"], CREDENTIALS["password"], role=UserRole.ADMIN
        )
        yield webserver
    finally:
        await webserver.auth.close()


async def test_a_password_sign_in_asks_before_it_returns_to_another_address(
    webserver: WebserverController,
) -> None:
    """Home Assistant on the local network gets the token once the user agreed to its address."""
    response = await _post_login(webserver, return_url=HOME_ASSISTANT_RETURN_URL)

    assert response.status == 200
    assert _json(response) == {"success": True, "confirm_return_url": True}
    assert await _count_tokens(webserver) == 0

    response = await _post_login(
        webserver, return_url=HOME_ASSISTANT_RETURN_URL, return_url_confirmed=True
    )

    assert response.status == 200
    answer = _json(response)
    assert "confirm_return_url" not in answer
    redirect_to = urlsplit(answer["redirect_to"])
    assert redirect_to.netloc == "192.168.1.20:8123"
    assert parse_qs(redirect_to.query) == {"state": ["abc"], "code": [answer["token"]]}
    assert await _count_tokens(webserver) == 1


@pytest.mark.parametrize("confirmed", ["true", 1, False, None])
async def test_only_a_true_flag_confirms_the_address(
    webserver: WebserverController, confirmed: Any
) -> None:
    """
    A flag that is not the JSON value true leaves the question open.

    :param confirmed: The flag the request holds.
    """
    response = await _post_login(
        webserver, return_url=HOME_ASSISTANT_RETURN_URL, return_url_confirmed=confirmed
    )

    assert _json(response) == {"success": True, "confirm_return_url": True}
    assert await _count_tokens(webserver) == 0


@pytest.mark.parametrize("flag", [{}, {"return_url_confirmed": True}], ids=["asks", "confirmed"])
async def test_a_wrong_password_gives_no_token_and_no_question(
    webserver: WebserverController, flag: dict[str, Any]
) -> None:
    """
    The credentials are checked before the address is asked about or agreed to.

    :param flag: The part of the request that confirms the address, if any.
    """
    response = await _post_login(
        webserver, password="wrong", return_url=HOME_ASSISTANT_RETURN_URL, **flag
    )

    assert response.status == 401
    assert _json(response) == {"success": False, "error": "Invalid username or password"}
    assert await _count_tokens(webserver) == 0


@pytest.mark.parametrize("flag", [{}, {"return_url_confirmed": True}], ids=["asks", "confirmed"])
async def test_a_blocked_address_is_refused_without_a_token(
    webserver: WebserverController, flag: dict[str, Any]
) -> None:
    """
    An address that is not valid can not be agreed to.

    :param flag: The part of the request that confirms the address, if any.
    """
    response = await _post_login(webserver, return_url=BLOCKED_RETURN_URL, **flag)

    assert response.status == 400
    assert response.text == "Invalid return_url"
    assert await _count_tokens(webserver) == 0


@pytest.mark.parametrize("return_url", TRUSTED_RETURN_URLS, ids=["my_ha", "own", "mobile_app"])
async def test_a_trusted_address_needs_no_flag(
    webserver: WebserverController, return_url: str
) -> None:
    """
    A sign-in returns to a trusted address at once.

    :param return_url: The trusted address.
    """
    response = await _post_login(webserver, return_url=return_url)

    assert response.status == 200
    answer = _json(response)
    assert answer["redirect_to"] == f"{return_url}&code={answer['token']}"
    assert await _count_tokens(webserver) == 1


async def test_a_sign_in_without_an_address_gets_its_token(
    webserver: WebserverController,
) -> None:
    """A client that gives no return_url gets the token and no address to go to."""
    response = await _post_login(webserver)

    assert response.status == 200
    assert _json(response).keys() == {"success", "token", "user"}
    assert await _count_tokens(webserver) == 1


async def test_the_page_carries_the_question_for_another_address(
    webserver: WebserverController,
) -> None:
    """The page can ask about the address, and Cancel tells the client the user declined."""
    response = await _get_login_page(webserver, return_url=HOME_ASSISTANT_RETURN_URL)

    assert response.status == 200
    page = response.text or ""
    assert ">http://192.168.1.20:8123</p>" in page
    assert response.headers.items() >= SIGN_IN_CONSENT_HEADERS.items()
    continue_url, cancel_url = (
        html.unescape(link) for link in re.findall(r'<a [^>]*href="([^"]*)"', page)
    )
    assert continue_url == "#"
    assert cancel_url.startswith("http://192.168.1.20:8123/auth/external/callback?")
    assert parse_qs(urlsplit(cancel_url).query) == {
        "state": ["abc"],
        "error": ["access_denied"],
        "error_description": ["The sign-in was cancelled"],
    }


@pytest.mark.parametrize(
    "return_url",
    [BLOCKED_RETURN_URL, *TRUSTED_RETURN_URLS],
    ids=["blocked", "my_ha", "own", "mobile_app"],
)
async def test_the_page_carries_no_question_for_an_address_it_does_not_ask_about(
    webserver: WebserverController, return_url: str
) -> None:
    """
    The page is the plain sign-in form when there is nothing to ask.

    :param return_url: The address the page is opened with.
    """
    response = await _get_login_page(webserver, return_url=return_url)

    assert response.status == 200
    template = RESOURCES_DIR.joinpath("login.html").read_text()
    assert template.count("{CONSENT_CARD}") == 1
    assert response.text == template.replace("{CONSENT_CARD}", "")
    assert not response.headers.keys() & SIGN_IN_CONSENT_HEADERS.keys()


@pytest.mark.parametrize(
    ("query", "location"),
    [
        ({}, "./"),
        ({"join": "ABCDEFGH"}, "./?join=ABCDEFGH"),
        (
            {"return_url": "", "device_name": "Kitchen tablet"},
            "./?return_url=&device_name=Kitchen+tablet",
        ),
    ],
    ids=["plain", "join_code", "empty_address"],
)
async def test_the_page_opens_the_web_app_when_no_client_waits_for_the_sign_in(
    webserver: WebserverController, query: dict[str, str], location: str
) -> None:
    """
    Without an address to return to, the browser goes on to the web app with its query kept.

    :param query: The query the page is opened with.
    :param location: Where the browser is expected to be sent.
    """
    response = await _get_login_page(webserver, **query)

    assert response.status == 302
    assert response.headers["Location"] == location
    assert not response.text


async def _post_login(
    webserver: WebserverController, password: str = CREDENTIALS["password"], **fields: Any
) -> web.Response:
    """
    Post the password sign-in of the user.

    :param webserver: The controller handling the request.
    :param password: The password to sign in with.
    :param fields: The other fields of the JSON body.
    """
    body = {"credentials": {**CREDENTIALS, "password": password}, **fields}
    payload = StreamReader(MagicMock(), limit=2**16)
    payload.feed_data(json.dumps(body).encode())
    payload.feed_eof()
    request = make_mocked_request(
        "POST",
        "/auth/login",
        headers={"Content-Type": "application/json", "Host": SERVER_HOST},
        app=web.Application(),
        payload=payload,
    )
    return await webserver._handle_auth_login(request)


async def _get_login_page(webserver: WebserverController, **query: str) -> web.Response:
    """
    Open the sign-in page.

    :param webserver: The controller handling the request.
    :param query: The query the page is opened with, such as the return_url of a client.
    """
    path = URL("/login").with_query(query)
    request = make_mocked_request(
        "GET", str(path), headers={"Host": SERVER_HOST}, app=web.Application()
    )
    return await webserver._handle_login_page(request)


async def _count_tokens(webserver: WebserverController) -> int:
    """
    Return how many tokens the server has given out.

    :param webserver: The controller whose tokens to count.
    """
    return await webserver.auth.database.get_count("auth_tokens")


def _json(response: web.Response) -> dict[str, Any]:
    """
    Return the JSON object a response carries.

    :param response: The response a handler returned.
    """
    answer: dict[str, Any] = json.loads(response.text or "")
    return answer
