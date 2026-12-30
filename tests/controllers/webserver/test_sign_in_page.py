"""Tests for the sign-in page of the server and the password sign-in it posts."""

from __future__ import annotations

import html
import json
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from aiohttp.streams import StreamReader
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.auth import UserRole
from music_assistant_models.errors import AuthenticationFailed
from yarl import URL

from music_assistant.constants import RESOURCES_DIR
from music_assistant.controllers.webserver.controller import (
    SIGN_IN_CONSENT_HEADERS,
    WebserverController,
)
from music_assistant.controllers.webserver.helpers.auth_providers import BuiltinLoginProvider
from music_assistant.controllers.webserver.helpers.login_flow import (
    MAX_AUTHORIZATION_CODES,
    MAX_PENDING_LOGINS,
    AuthTransport,
)
from music_assistant.helpers.pkce import pkce_challenge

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
VERIFIER = "v" * 64
CHALLENGE = {"code_challenge": pkce_challenge(VERIFIER), "code_challenge_method": "S256"}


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


async def test_the_code_is_a_parameter_of_its_own(webserver: WebserverController) -> None:
    """The code is added next to the parameters of the address, whatever their values end in."""
    next_url = "https://other.example.com/page?"
    response = await _post_login(webserver, return_url=f"http://{SERVER_HOST}/?next={next_url}")

    assert response.status == 200
    answer = _json(response)
    assert parse_qs(urlsplit(answer["redirect_to"]).query) == {
        "next": [next_url],
        "code": [answer["token"]],
    }


async def test_a_sign_in_without_an_address_gets_its_token(
    webserver: WebserverController,
) -> None:
    """A client that gives no return_url gets the token and no address to go to."""
    response = await _post_login(webserver)

    assert response.status == 200
    assert _json(response).keys() == {"success", "token", "user"}
    assert await _count_tokens(webserver) == 1


async def test_a_code_challenge_in_the_query_of_the_return_address_is_not_one_of_the_sign_in(
    webserver: WebserverController,
) -> None:
    """Home Assistant opens the page with an address that has a query of its own."""
    nested = f"state=abc%2B1&code_challenge={'c' * 43}&code_challenge_method=S256"
    return_url = f"http://192.168.1.20:8123/auth/external/callback?{nested}"

    page = await _get_login_page(webserver, return_url=return_url, device_name="Home Assistant")
    response = await _post_login(
        webserver, return_url=return_url, device_name="Home Assistant", return_url_confirmed=True
    )

    assert page.status == 200
    assert ">http://192.168.1.20:8123</p>" in (page.text or "")
    assert response.status == 200
    answer = _json(response)
    assert answer["redirect_to"] == f"{return_url}&code={answer['token']}"
    (token,) = await webserver.auth.database.get_rows("auth_tokens")
    assert token["name"] == "Home Assistant"
    user = await webserver.auth.authenticate_with_token(answer["token"])
    assert user is not None
    assert user.username == CREDENTIALS["username"]

    authorize = make_mocked_request(
        "GET",
        str(URL("/auth/authorize").with_query(provider_id="idp", return_url=return_url)),
        headers={"Host": SERVER_HOST},
        app=web.Application(),
    )
    with patch.object(
        webserver.auth, "get_authorization_url", AsyncMock(return_value=None)
    ) as get_authorization_url:
        await webserver._handle_auth_authorize(authorize)

    get_authorization_url.assert_awaited_once()
    assert get_authorization_url.await_args is not None
    assert get_authorization_url.await_args.args == ("idp", return_url)
    assert get_authorization_url.await_args.kwargs["code_challenge"] is None


@pytest.mark.parametrize("return_url", TRUSTED_RETURN_URLS, ids=["my_ha", "own", "mobile_app"])
async def test_a_password_sign_in_with_a_code_challenge_returns_a_one_time_code(
    webserver: WebserverController, return_url: str
) -> None:
    """
    The client gets a code and no token, and trades the code for its token once.

    :param return_url: The trusted address the client returns to, with a query of its own.
    """
    address = return_url.removesuffix("?state=abc")

    response = await _post_login(webserver, return_url=f"{address}?flow=abc", **CHALLENGE)

    assert response.status == 200
    answer = _json(response)
    assert answer.keys() == {"success", "redirect_to"}
    assert answer["redirect_to"].startswith(f"{address}?")
    query = _query(answer["redirect_to"])
    assert query.keys() == {"flow", "code", "state"}
    assert query["flow"] == "abc"
    assert await _count_tokens(webserver) == 0
    assert webserver.auth.pending_logins._pending._entries == {}

    exchange = webserver.auth.exchange_authorization_code
    result = await exchange(query["state"], query["code"], VERIFIER, "Phone")
    again = await exchange(query["state"], query["code"], VERIFIER)

    assert isinstance(result, dict)
    assert result["user"]["username"] == CREDENTIALS["username"]
    assert not isinstance(again, dict)
    assert await _count_tokens(webserver) == 1


async def test_a_one_time_code_goes_to_another_address_once_the_user_agreed(
    webserver: WebserverController,
) -> None:
    """The question about the address comes before the code is made."""
    fields = {"return_url": HOME_ASSISTANT_RETURN_URL.replace("state", "flow"), **CHALLENGE}

    response = await _post_login(webserver, **fields)

    assert response.status == 200
    assert _json(response) == {"success": True, "confirm_return_url": True}
    assert webserver.auth.authorization_codes._codes._entries == {}

    response = await _post_login(webserver, return_url_confirmed=True, **fields)

    answer = _json(response)
    assert answer.keys() == {"success", "redirect_to"}
    assert urlsplit(answer["redirect_to"]).netloc == "192.168.1.20:8123"
    assert _query(answer["redirect_to"]).keys() == {"flow", "code", "state"}
    assert await _count_tokens(webserver) == 0


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({**CHALLENGE, "code_challenge_method": "plain"}, "Invalid code_challenge"),
        ({"code_challenge": CHALLENGE["code_challenge"]}, "Invalid code_challenge"),
        ({"code_challenge_method": "S256"}, "Invalid code_challenge"),
        ({**CHALLENGE, "code_challenge": "short"}, "Invalid code_challenge"),
        ({**CHALLENGE, "code_challenge": 5}, "Invalid code_challenge"),
        ({**CHALLENGE, "return_url": None}, "code_challenge requires a return_url"),
    ],
    ids=["plain", "no_method", "no_challenge", "short", "number", "no_return_url"],
)
async def test_a_password_sign_in_with_an_unusable_code_challenge_is_refused(
    webserver: WebserverController, fields: dict[str, Any], error: str
) -> None:
    """
    A client that asks for a one-time code never gets a token instead.

    :param fields: The fields of the request that ask for the code.
    :param error: The reason the client is told.
    """
    response = await _post_login(webserver, **{"return_url": TRUSTED_RETURN_URLS[0], **fields})

    assert response.status == 400
    assert _json(response) == {"success": False, "error": error}
    assert await _count_tokens(webserver) == 0


async def test_a_wrong_password_or_a_blocked_address_gives_no_one_time_code(
    webserver: WebserverController,
) -> None:
    """The credentials and the address are checked as for a sign-in with a token."""
    wrong_password = await _post_login(
        webserver, password="wrong", return_url=TRUSTED_RETURN_URLS[0], **CHALLENGE
    )
    blocked_address = await _post_login(webserver, return_url=BLOCKED_RETURN_URL, **CHALLENGE)

    assert wrong_password.status == 401
    assert _json(wrong_password) == {"success": False, "error": "Invalid username or password"}
    assert blocked_address.status == 400
    assert blocked_address.text == "Invalid return_url"
    assert webserver.auth.authorization_codes._codes._entries == {}


@pytest.mark.parametrize("full", ["pending_logins", "authorization_codes"])
async def test_a_one_time_code_beyond_the_limit_is_refused(
    webserver: WebserverController, full: str
) -> None:
    """
    The client is told to try later, and a sign-in for a token still works.

    :param full: The store that holds as many sign-ins as it takes.
    """
    auth = webserver.auth
    if full == "pending_logins":
        for _ in range(MAX_PENDING_LOGINS):
            auth.pending_logins.start("idp", AuthTransport.DIRECT, "", "v" * 43)
    else:
        for _ in range(MAX_AUTHORIZATION_CODES):
            await _post_login(webserver, return_url=TRUSTED_RETURN_URLS[0], **CHALLENGE)

    refused = await _post_login(webserver, return_url=TRUSTED_RETURN_URLS[0], **CHALLENGE)
    with_token = await _post_login(webserver, return_url=TRUSTED_RETURN_URLS[0])

    assert refused.status == 429
    assert _json(refused).keys() == {"success", "error"}
    assert _json(refused)["success"] is False
    assert _json(with_token)["token"]


async def test_the_server_redeems_a_one_time_code_without_a_token(
    webserver: WebserverController,
) -> None:
    """A caller inside the server gets the user who signed in, once."""
    state, code = await _get_sign_in_code(webserver)

    user = await webserver.auth.redeem_sign_in_code(state, code, VERIFIER)

    assert user.username == CREDENTIALS["username"]
    assert await _count_tokens(webserver) == 0
    with pytest.raises(AuthenticationFailed):
        await webserver.auth.redeem_sign_in_code(state, code, VERIFIER)


@pytest.mark.parametrize("reason", ["state", "code", "verifier", "disabled_user"])
async def test_the_server_redeems_a_one_time_code_only_for_its_own_sign_in(
    webserver: WebserverController, reason: str
) -> None:
    """
    The state, the code and the verifier belong together, and the user may still sign in.

    :param reason: What does not hold.
    """
    state, code = await _get_sign_in_code(webserver)
    if reason == "disabled_user":
        username = {"username": CREDENTIALS["username"]}
        await webserver.auth.database.update("users", username, {"enabled": 0})

    with pytest.raises(AuthenticationFailed) as raised:
        await webserver.auth.redeem_sign_in_code(
            "other" if reason == "state" else state,
            "other" if reason == "code" else code,
            "w" * 64 if reason == "verifier" else VERIFIER,
        )

    expected = "user_account_disabled" if reason == "disabled_user" else "sign_in_expired"
    assert raised.value.translation_key == expected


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


def test_the_page_passes_the_code_challenge_on_for_every_sign_in_method() -> None:
    """The password sign-in posts it, a redirect sign-in is started with it."""
    page = RESOURCES_DIR.joinpath("login.html").read_text(encoding="utf-8")

    assert "for (const name of ['code_challenge', 'code_challenge_method'])" in page
    assert "credentials: { username, password },\n                    ...pkceParams" in page
    assert "of Object.entries(pkceParams)" in page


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


async def _get_sign_in_code(webserver: WebserverController) -> tuple[str, str]:
    """
    Sign in with the password of the user, return the state and the one-time code of the client.

    :param webserver: The controller handling the request.
    """
    response = await _post_login(
        webserver, return_url="musicassistant://auth/callback", **CHALLENGE
    )
    query = _query(_json(response)["redirect_to"])
    return query["state"], query["code"]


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


def _query(url: str) -> dict[str, str]:
    """
    Return the query parameters of a URL.

    :param url: The URL.
    """
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
