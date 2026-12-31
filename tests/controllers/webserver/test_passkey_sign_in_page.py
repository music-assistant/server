"""Tests for the page of the server that signs in with a passkey for a client on another address."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from music_assistant_models.auth import User, UserRole
from music_assistant_models.errors import RateLimited

from music_assistant.constants import RESOURCES_DIR
from music_assistant.controllers.webserver.controller import SIGN_IN_CONSENT_HEADERS
from music_assistant.controllers.webserver.helpers import login_flow
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.controllers.webserver.helpers.auth_providers import AuthFailure
from music_assistant.controllers.webserver.helpers.login_flow import (
    MAX_PENDING_LOGINS,
    PENDING_LOGIN_TTL,
    AuthTransport,
)
from music_assistant.helpers.json import json_dumps
from music_assistant.helpers.pkce import pkce_challenge
from tests.controllers.webserver.soft_authenticator import SoftAuthenticator
from tests.controllers.webserver.test_passkeys import (
    APP_ORIGIN,
    ORIGIN,
    _send,
    _set_external_url,
    auth_manager,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from aiohttp import ClientResponse

    from music_assistant.controllers.webserver.auth import AuthenticationManager

__all__ = ("auth_manager",)

VERIFIER = "v" * 64
APP_RETURN_URL = "musicassistant://auth/callback"
LOCAL_RETURN_URL = "http://192.168.1.20:8123/auth/external/callback?flow=abc"
EXPIRED = "This sign-in has expired or was already used"
REFUSED = "does not belong to an account on this server"

THROTTLED = "Too many failed attempts"
MAX_FORM_SIZE = 64 * 1024

type Browser = TestClient[web.Request, web.Application]


@pytest.fixture
async def user(auth_manager: AuthenticationManager) -> User:
    """
    Return a user of the server.

    :param auth_manager: The authentication manager.
    """
    return await auth_manager.create_user(
        username="anna", display_name="Anna Example", email="anna@example.com"
    )


@pytest.fixture
async def passkey(auth_manager: AuthenticationManager, user: User) -> SoftAuthenticator:
    """
    Return the authenticator with the passkey of the user.

    :param auth_manager: The authentication manager.
    :param user: The user.
    """
    authenticator = SoftAuthenticator()
    started = await auth_manager.passkeys.start_registration(user, AuthTransport.DIRECT)
    credential = authenticator.create(started["options"], ORIGIN)
    await auth_manager.passkeys.finish_registration(user, started["challenge_id"], credential)
    return authenticator


@pytest.fixture
async def browser(auth_manager: AuthenticationManager) -> AsyncGenerator[Browser]:
    """
    Provide a browser that opens the sign-in pages of the server, by the routes it registers.

    :param auth_manager: The authentication manager.
    """
    webserver = auth_manager.webserver
    webserver.mass.translations = AsyncMock()
    command: Any = auth_manager.start_passkey_sign_in
    webserver.mass.register_api_command(command.api_cmd, command, authenticated=False)
    server = MagicMock(setup=AsyncMock(), port=8095, bind_ip="127.0.0.1")
    with (
        patch.object(webserver, "_server", server),
        patch.object(auth_manager, "setup", AsyncMock()),
        patch.object(webserver.remote_access, "setup", AsyncMock()),
        patch.object(webserver.mass, "get_server_info", MagicMock()),
    ):
        await webserver.setup(webserver.config)
    app = web.Application(client_max_size=MAX_FORM_SIZE)
    for method, path, handler in server.setup.call_args.kwargs["static_routes"]:
        if path == "/api" or path.startswith("/auth/"):
            app.router.add_route(method, path, handler)
    async with TestClient(TestServer(app)) as client:
        yield client


async def _start(
    auth: AuthenticationManager, return_url: str = APP_RETURN_URL, **args: Any
) -> dict[str, Any]:
    """
    Start a sign-in with a passkey for a client that uses a one-time code.

    :param auth: The authentication manager.
    :param return_url: Where the client gets its code.
    :param args: Other arguments of auth/authorization_url.
    """
    return await auth.get_auth_url(
        "passkey",
        return_url,
        **{
            "code_challenge": pkce_challenge(VERIFIER),
            "code_challenge_method": "S256",
            **args,
        },
    )


async def _answer(
    browser: Browser,
    state: str,
    passkey: SoftAuthenticator,
    origin: str = ORIGIN,
    challenge: dict[str, Any] | None = None,
) -> ClientResponse:
    """
    Use a passkey on the page as its script does, and return what the server answers.

    :param browser: The browser.
    :param state: The state of the sign-in.
    :param passkey: The passkey.
    :param origin: The address the browser shows the page at.
    :param challenge: The options to answer, new ones if omitted.
    """
    challenge = challenge or await _get_challenge(browser)
    return await _post(
        browser,
        state,
        challenge["challenge_id"],
        json_dumps(passkey.get(challenge["options"], origin)),
    )


async def _get_challenge(browser: Browser) -> dict[str, Any]:
    """
    Get the options for the browser as the script of the page does.

    :param browser: The browser.
    """
    async with browser.post(
        "/api", json={"message_id": "passkey", "command": "auth/passkey/login/options"}
    ) as response:
        assert response.status == 200
        challenge: dict[str, Any] = await response.json()
        return challenge


async def _post(browser: Browser, state: str, challenge_id: str, credential: str) -> ClientResponse:
    """
    Post the form of the page and return the answer, without following a redirect.

    :param browser: The browser.
    :param state: The state of the sign-in.
    :param challenge_id: The challenge_id.
    :param credential: The answer of the browser.
    """
    response = await browser.post(
        "/auth/passkey",
        params={"state": state},
        data={"challenge_id": challenge_id, "credential": credential},
        allow_redirects=False,
    )
    await response.read()
    return response


def _query(url: str) -> dict[str, str]:
    """
    Return the query parameters of a URL.

    :param url: The URL.
    """
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


async def test_a_client_on_another_address_signs_in(
    auth_manager: AuthenticationManager, browser: Browser, user: User, passkey: SoftAuthenticator
) -> None:
    """The page hands the client a one-time code, which it trades for its token once."""
    started = await _start(auth_manager)

    assert started["authorization_url"] == f"{ORIGIN}/auth/passkey?state={started['state']}"
    assert started["expires_at"]
    answer = await _answer(browser, started["state"], passkey)
    assert answer.status == 302
    location = answer.headers["Location"]
    assert location.startswith(f"{APP_RETURN_URL}?")
    query = _query(location)
    assert query["state"] == started["state"]
    # no token is made before the client proves that it started the sign-in
    assert await auth_manager.database.get_rows("auth_tokens") == []

    result = await auth_manager.exchange_authorization_code(
        query["state"], query["code"], VERIFIER, "Phone"
    )
    assert isinstance(result, dict)
    token = result.pop("access_token")
    assert result == {
        "success": True,
        "user": {
            "user_id": user.user_id,
            "username": "anna",
            "display_name": "Anna Example",
            "role": "user",
            "has_password": False,
        },
    }
    signed_in = await auth_manager.authenticate_with_token(token)
    assert signed_in is not None
    assert signed_in.user_id == user.user_id
    again = await auth_manager.exchange_authorization_code(query["state"], query["code"], VERIFIER)
    assert isinstance(again, AuthFailure)


async def test_only_the_client_that_started_it_gets_the_sign_in(
    auth_manager: AuthenticationManager, browser: Browser, passkey: SoftAuthenticator
) -> None:
    """A code without the verifier of the client is refused and used up."""
    started = await _start(auth_manager)
    answer = await _answer(browser, started["state"], passkey)
    code = _query(answer.headers["Location"])["code"]

    for verifier in ("w" * 64, VERIFIER):
        result = await auth_manager.exchange_authorization_code(started["state"], code, verifier)
        assert isinstance(result, AuthFailure)
        assert result.translation_key == "sign_in_expired"


async def test_a_state_signs_in_once_and_expires(
    auth_manager: AuthenticationManager, browser: Browser, passkey: SoftAuthenticator
) -> None:
    """A finished or expired sign-in has no page and takes no answer."""
    with patch.object(login_flow, "time") as clock:
        clock.monotonic.return_value = 1000.0
        started = await _start(auth_manager)
        late = await _start(auth_manager)
        assert (await _answer(browser, started["state"], passkey)).status == 302
        again = await _answer(browser, started["state"], passkey)
        assert again.status == 400
        assert EXPIRED in await again.text()

        clock.monotonic.return_value = 1000.0 + PENDING_LOGIN_TTL
        for state in (started["state"], late["state"], "unknown"):
            page = await browser.get("/auth/passkey", params={"state": state})
            answer = await _answer(browser, state, passkey)
            assert (answer.status, page.status) == (400, 400)
            assert EXPIRED in await answer.text()
            assert EXPIRED in await page.text()


async def test_two_answers_at_once_sign_in_once(
    auth_manager: AuthenticationManager, browser: Browser, passkey: SoftAuthenticator
) -> None:
    """The state decides, also when each answer has a challenge of its own."""
    started = await _start(auth_manager)
    challenges = [await _get_challenge(browser) for _ in range(2)]
    verify = auth_manager.passkeys.finish_sign_in
    verified: list[User] = []
    both_verified = asyncio.Event()

    async def _verify_together(challenge_id: str, credential: dict[str, Any]) -> User:
        user = await verify(challenge_id, credential)
        verified.append(user)
        if len(verified) == 2:
            both_verified.set()
        await asyncio.wait_for(both_verified.wait(), timeout=10)
        return user

    with patch.object(auth_manager.passkeys, "finish_sign_in", _verify_together):
        answers = await asyncio.gather(
            *(_answer(browser, started["state"], passkey, challenge=one) for one in challenges)
        )

    assert len(verified) == 2
    assert sorted(answer.status for answer in answers) == [302, 400]


@pytest.mark.parametrize("origin", ["http://192.168.1.50:8095", "https://ma.example.com"])
async def test_a_passkey_used_on_another_address_is_refused(
    auth_manager: AuthenticationManager, browser: Browser, passkey: SoftAuthenticator, origin: str
) -> None:
    """
    The page signs in on the External URL only, and can be tried again there.

    :param origin: The address the browser shows the page at.
    """
    started = await _start(auth_manager)

    refused = await _answer(browser, started["state"], passkey, origin)

    assert refused.status == 400
    assert REFUSED in await refused.text()
    assert 'id="signIn"' in await refused.text()
    assert (await _answer(browser, started["state"], passkey)).status == 302


async def test_the_page_names_the_address_to_open(
    auth_manager: AuthenticationManager, browser: Browser
) -> None:
    """Its script compares the address it is opened at with that of the External URL."""
    started = await _start(auth_manager)

    page = await (await browser.get("/auth/passkey", params={"state": started["state"]})).text()

    assert f'window.location.origin !== "{ORIGIN}"' in page
    assert f'action="passkey?state={started["state"]}"' in page
    link = re.search(r'id="openAddress"[^>]* href="([^"]+)">Open ([^<]+)<', page)
    assert link is not None
    assert html.unescape(link[1]) == started["authorization_url"]
    assert link[2] == ORIGIN


async def test_a_challenge_of_the_page_is_used_once(
    auth_manager: AuthenticationManager, browser: Browser, user: User, passkey: SoftAuthenticator
) -> None:
    """It is a challenge of a passkey sign-in, so not one that adds a passkey either."""
    challenge = await _get_challenge(browser)
    first, second = await _start(auth_manager), await _start(auth_manager)
    registration = await auth_manager.passkeys.start_registration(user, AuthTransport.DIRECT)
    registration["options"]["rpId"] = registration["options"]["rp"]["id"]

    assert (await _answer(browser, first["state"], passkey, challenge=challenge)).status == 302
    for used in (challenge, registration):
        answer = await _answer(browser, second["state"], passkey, challenge=used)
        assert answer.status == 400
        assert REFUSED in await answer.text()


@pytest.mark.usefixtures("passkey")
@pytest.mark.parametrize("credential", ["", "{", "[]", "{}", '{"id": 5}', "null"])
async def test_an_unreadable_answer_shows_the_page_again(
    auth_manager: AuthenticationManager, browser: Browser, credential: str
) -> None:
    """
    An answer that is not a credential is refused like a wrong passkey.

    :param credential: What the form holds.
    """
    started = await _start(auth_manager)
    challenge = await _get_challenge(browser)

    answer = await _post(browser, started["state"], challenge["challenge_id"], credential)

    assert answer.status == 400
    assert REFUSED in await answer.text()
    assert auth_manager.get_passkey_page_sign_in(started["state"]) is not None


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (b"credential=\xff", "application/x-www-form-urlencoded"),
        (b"credential=x", "application/x-www-form-urlencoded; charset=unknown"),
        (b"x", "multipart/form-data"),
        (b"x", "multipart/form-data; boundary=y"),
    ],
)
async def test_a_malformed_form_is_an_unreadable_answer(
    auth_manager: AuthenticationManager,
    browser: Browser,
    caplog: pytest.LogCaptureFixture,
    body: bytes,
    content_type: str,
) -> None:
    """
    The page is shown again while the sign-in is open, and nothing is logged as an error.

    :param body: The body of the post.
    :param content_type: Its content type.
    """
    started = await _start(auth_manager)

    for state, reason in ((started["state"], REFUSED), ("unknown", EXPIRED)):
        answer = await browser.post(
            "/auth/passkey",
            params={"state": state},
            data=body,
            headers={"Content-Type": content_type},
        )
        assert answer.status == 400
        assert reason in await answer.text()

    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


async def test_a_form_that_is_too_large_is_refused_as_such(
    auth_manager: AuthenticationManager, browser: Browser, caplog: pytest.LogCaptureFixture
) -> None:
    """The HTTP errors of the web server itself keep their status."""
    started = await _start(auth_manager)

    answer = await _post(browser, started["state"], "x", "x" * (MAX_FORM_SIZE + 1))

    assert answer.status == 413
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


async def test_failed_tries_on_the_page_are_throttled(
    auth_manager: AuthenticationManager,
    browser: Browser,
    passkey: SoftAuthenticator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The limit is that of auth/passkey/login/verify, and leaves the sign-in open."""
    started = await _start(auth_manager)
    tries = [await _post(browser, started["state"], "x", "{}") for _ in range(4)]
    tries.append(await _answer(browser, started["state"], passkey))

    assert [answer.status for answer in tries] == [400, 400, 400, 429, 429]
    pages = [await answer.text() for answer in tries]
    assert all(REFUSED in page for page in pages[:3])
    assert all(THROTTLED in page for page in pages[3:])
    assert auth_manager.get_passkey_page_sign_in(started["state"]) is not None
    messages = [record.getMessage() for record in caplog.records if "aiohttp" not in record.name]
    assert any("Sign-in with a passkey throttled" in message for message in messages)
    assert not any(started["state"] in message for message in messages)


async def test_failed_tries_count_for_their_own_sign_in(
    auth_manager: AuthenticationManager, browser: Browser, passkey: SoftAuthenticator
) -> None:
    """Visitors that share a network address do not make each other wait."""
    first, second = await _start(auth_manager), await _start(auth_manager)
    tries = [await _post(browser, first["state"], "x", "{}") for _ in range(4)]
    assert tries[-1].status == 429

    assert (await _post(browser, second["state"], "x", "{}")).status == 400
    assert (await _answer(browser, second["state"], passkey)).status == 302

    # those of the finished sign-in are cleared, those of the other one still count
    limiter = auth_manager._passkey_rate_limiter
    assert [limiter.get_attempt_count(key) for key in limiter._failed_attempts] == [3]
    assert (await _post(browser, first["state"], "x", "{}")).status == 429


async def test_another_local_address_is_asked_about_first(
    auth_manager: AuthenticationManager, browser: Browser, passkey: SoftAuthenticator
) -> None:
    """The question of the redirect sign-in names the address the code goes to."""
    started = await _start(auth_manager, LOCAL_RETURN_URL)

    answer = await _answer(browser, started["state"], passkey)

    assert answer.status == 200
    page = await answer.text()
    assert "Sign in at this address?" in page
    assert "http://192.168.1.20:8123<" in page
    assert answer.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    link = re.search(r'id="consentContinue" href="([^"]+)"', page)
    assert link is not None
    query = _query(html.unescape(link[1]))
    assert query["flow"] == "abc"
    result = await auth_manager.exchange_authorization_code(query["state"], query["code"], VERIFIER)
    assert isinstance(result, dict)


async def test_a_client_without_a_code_challenge_gets_its_token(
    auth_manager: AuthenticationManager, browser: Browser, user: User, passkey: SoftAuthenticator
) -> None:
    """The sign-in page of the server starts it over HTTP and the token page ends it."""
    response = await browser.get(
        "/auth/authorize", params={"provider_id": "passkey", "return_url": LOCAL_RETURN_URL}
    )
    state = _query((await response.json())["authorization_url"])["state"]

    answer = await _answer(browser, state, passkey)

    assert answer.status == 200
    page = await answer.text()
    assert "Login Successful" in page
    assert "const requiresConsent = true;" in page
    token = re.search(r'const token = "([^"]+)"', page)
    assert token is not None
    signed_in = await auth_manager.authenticate_with_token(token[1])
    assert signed_in is not None
    assert signed_in.user_id == user.user_id
    (row,) = await auth_manager.database.get_rows("auth_tokens")
    assert row["name"] == "OAuth (passkey)"


@pytest.mark.parametrize("return_url", [APP_RETURN_URL, LOCAL_RETURN_URL], ids=["app", "local"])
async def test_the_sign_in_page_hands_a_client_with_a_code_challenge_a_one_time_code(
    auth_manager: AuthenticationManager,
    browser: Browser,
    user: User,
    passkey: SoftAuthenticator,
    return_url: str,
) -> None:
    """
    A sign-in started over HTTP returns the code like one started with the command.

    :param return_url: Where the client gets its code, asked about first when it is not trusted.
    """
    response = await browser.get(
        "/auth/authorize",
        params={
            "provider_id": "passkey",
            "return_url": return_url,
            "code_challenge": pkce_challenge(VERIFIER),
            "code_challenge_method": "S256",
        },
    )
    state = _query((await response.json())["authorization_url"])["state"]

    answer = await _answer(browser, state, passkey)

    if return_url == APP_RETURN_URL:
        assert answer.status == 302
        location = answer.headers["Location"]
    else:
        assert answer.status == 200
        link = re.search(r'id="consentContinue" href="([^"]+)"', await answer.text())
        assert link is not None
        location = html.unescape(link[1])
    assert location.startswith(return_url)
    query = _query(location)
    assert query["state"] == state
    assert await auth_manager.redeem_sign_in_code(state, query["code"], VERIFIER) == user
    assert await auth_manager.database.get_rows("auth_tokens") == []


@pytest.mark.parametrize(
    ("params", "error"),
    [
        ({"code_challenge_method": "plain"}, "Invalid code_challenge"),
        ({"code_challenge_method": ""}, "Invalid code_challenge"),
        ({"code_challenge": "short"}, "Invalid code_challenge"),
        ({"code_challenge": ""}, "Invalid code_challenge"),
        ({"return_url": ""}, "code_challenge requires a return_url"),
    ],
    ids=["plain", "no_method", "short", "no_challenge", "no_return_url"],
)
async def test_the_sign_in_page_starts_nothing_with_an_unusable_code_challenge(
    auth_manager: AuthenticationManager, browser: Browser, params: dict[str, str], error: str
) -> None:
    """
    A client that asks for a one-time code never gets a token instead.

    :param params: The parameters that make the request unusable.
    :param error: The reason the page is told.
    """
    response = await browser.get(
        "/auth/authorize",
        params={
            "provider_id": "passkey",
            "return_url": APP_RETURN_URL,
            "code_challenge": pkce_challenge(VERIFIER),
            "code_challenge_method": "S256",
            **params,
        },
    )

    assert response.status == 400
    assert await response.text() == error
    assert auth_manager.pending_logins._pending._entries == {}


async def test_the_rules_for_starting_are_those_of_the_redirect_sign_in(
    auth_manager: AuthenticationManager, browser: Browser
) -> None:
    """The return address, the code challenge and the number of open sign-ins are checked."""
    assert (await _start(auth_manager, "javascript:alert(1)"))["error"] == "Invalid return_url"
    assert (await _start(auth_manager, code_challenge="short"))["error"] == "Invalid code_challenge"
    for return_url in ("javascript:alert(1)", "http://user@192.168.1.20/"):
        response = await browser.get(
            "/auth/authorize", params={"provider_id": "passkey", "return_url": return_url}
        )
        assert response.status == 400

    for _ in range(MAX_PENDING_LOGINS):
        await _start(auth_manager)
    with pytest.raises(RateLimited):
        await _start(auth_manager)


async def test_a_passkey_is_not_linked(auth_manager: AuthenticationManager, user: User) -> None:
    """Purpose link is refused, whoever asks."""
    set_current_user(user)
    linking = await _start(auth_manager, purpose="link")
    assert linking["authorization_url"] is None
    set_current_user(None)
    assert (await _start(auth_manager, purpose="link"))["authorization_url"] is None
    for redirect_target in ("server", "app"):
        assert (
            await auth_manager.get_authorization_url(
                "passkey",
                APP_RETURN_URL,
                transport=AuthTransport.REMOTE,
                redirect_target=redirect_target,
                code_challenge=pkce_challenge(VERIFIER),
                link_user_id=user.user_id,
            )
            is None
        )
    assert auth_manager.pending_logins._pending._entries == {}


async def test_the_page_is_not_for_a_sign_in_that_returns_to_the_app(
    auth_manager: AuthenticationManager, browser: Browser, passkey: SoftAuthenticator
) -> None:
    """Such a sign-in has the page of the remote app, and stays open for it."""
    auth_manager.webserver.remote_access._remote_id = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    auth_manager.mass.register_api_command(
        "auth/authorization_url", auth_manager.get_auth_url, authenticated=False
    )
    started = await _send(
        auth_manager,
        None,
        "auth/authorization_url",
        AuthTransport.REMOTE,
        provider_id="passkey",
        return_url=APP_RETURN_URL,
        redirect_target="app",
        code_challenge=pkce_challenge(VERIFIER),
        code_challenge_method="S256",
    )
    state = started["result"]["state"]

    page = await browser.get("/auth/passkey", params={"state": state})
    answer = await _answer(browser, state, passkey)

    assert (page.status, answer.status) == (400, 400)
    assert EXPIRED in await page.text()
    assert EXPIRED in await answer.text()
    assert auth_manager.pending_logins.get(state) is not None
    assert await auth_manager.database.get_rows("auth_tokens") == []


@pytest.mark.parametrize(
    ("external_url", "transport"),
    [
        (None, AuthTransport.DIRECT),
        ("http://ma.example.com", AuthTransport.DIRECT),
        ("https://192.168.1.50", AuthTransport.DIRECT),
        (ORIGIN, AuthTransport.REMOTE),
        (ORIGIN, AuthTransport.INGRESS),
    ],
)
async def test_without_an_address_for_the_page_it_is_not_started(
    auth_manager: AuthenticationManager, external_url: str | None, transport: AuthTransport
) -> None:
    """
    The answer is that of a provider which is not available.

    :param external_url: The External URL.
    :param transport: How the client reaches the server.
    """
    _set_external_url(auth_manager, external_url)

    assert await auth_manager.get_authorization_url("passkey", transport=transport) is None
    if transport is AuthTransport.DIRECT:
        assert await _start(auth_manager) == await auth_manager.get_auth_url("unknown")
    assert auth_manager.pending_logins._pending._entries == {}


async def test_a_disabled_user_ends_the_sign_in(
    auth_manager: AuthenticationManager, browser: Browser, user: User, passkey: SoftAuthenticator
) -> None:
    """The client is told the reason, or the user on the error page when it has no code."""
    admin = await auth_manager.create_user(username="admin", role=UserRole.ADMIN)
    with_code = await _start(auth_manager)
    without = await auth_manager.get_auth_url("passkey", APP_RETURN_URL)
    assert without["state"]
    verified = await _start(auth_manager)
    answer = await _answer(browser, verified["state"], passkey)
    code = _query(answer.headers["Location"])["code"]
    set_current_user(admin)
    await auth_manager.disable_user(user.user_id)

    answer = await _answer(browser, with_code["state"], passkey)
    assert answer.status == 302
    assert _query(answer.headers["Location"]) == {
        "error": "user_account_disabled",
        "error_description": "User account is disabled",
        "state": with_code["state"],
    }
    answer = await _answer(browser, without["state"], passkey)
    assert answer.status == 400
    assert "User account is disabled" in await answer.text()
    assert 'id="signIn"' not in await answer.text()
    assert auth_manager.pending_logins._pending._entries == {}

    # one who was disabled after the passkey was verified
    result = await auth_manager.exchange_authorization_code(verified["state"], code, VERIFIER)
    assert isinstance(result, AuthFailure)
    assert result.translation_key == "user_account_disabled"


async def test_a_user_deleted_meanwhile_gets_no_token(
    auth_manager: AuthenticationManager, browser: Browser, user: User, passkey: SoftAuthenticator
) -> None:
    """A one-time code signs nobody in when its user is gone."""
    started = await _start(auth_manager)
    answer = await _answer(browser, started["state"], passkey)
    await auth_manager.database.delete("users", {"user_id": user.user_id})

    result = await auth_manager.exchange_authorization_code(
        started["state"], _query(answer.headers["Location"])["code"], VERIFIER
    )

    assert isinstance(result, AuthFailure)
    assert await auth_manager.database.get_rows("auth_tokens") == []


async def test_cancel_tells_the_client(
    auth_manager: AuthenticationManager, browser: Browser
) -> None:
    """The page cancels as an identity provider does, which ends the sign-in."""
    started = await _start(auth_manager)
    page = await (await browser.get("/auth/passkey", params={"state": started["state"]})).text()
    link = re.search(r'class="btn btn-secondary" href="([^"]+)"', page)
    assert link is not None

    answer = await browser.get(f"/auth/{html.unescape(link[1])}", allow_redirects=False)

    assert answer.status == 302
    query = _query(answer.headers["Location"])
    assert (query["error"], query["state"]) == ("idp_refused", started["state"])
    page_after = await browser.get("/auth/passkey", params={"state": started["state"]})
    assert EXPIRED in await page_after.text()


async def test_the_callback_signs_nobody_in_for_a_passkey(
    auth_manager: AuthenticationManager, browser: Browser, passkey: SoftAuthenticator
) -> None:
    """Only the page finishes a sign-in with a passkey, and only such a sign-in."""
    started = await _start(auth_manager)
    answer = await browser.get(
        "/auth/callback", params={"code": "x", "state": started["state"]}, allow_redirects=False
    )
    assert "code" not in _query(answer.headers["Location"])

    other = auth_manager.pending_logins.start("oidc--main", AuthTransport.DIRECT, "https://x", "v")
    assert EXPIRED in await (await _answer(browser, other.state, passkey)).text()
    assert (
        EXPIRED in await (await browser.get("/auth/passkey", params={"state": other.state})).text()
    )
    assert auth_manager.pending_logins.get(other.state) is other


async def test_the_page_and_its_options_hold_nothing_about_users(
    auth_manager: AuthenticationManager, browser: Browser, user: User, passkey: SoftAuthenticator
) -> None:
    """Nothing tells who has an account, also not after a refused passkey."""
    started = await _start(auth_manager)
    page = await (await browser.get("/auth/passkey", params={"state": started["state"]})).text()
    refused = await _answer(browser, started["state"], passkey, APP_ORIGIN)
    options = json_dumps(await _get_challenge(browser))

    for text in (page, await refused.text(), options):
        for fact in (user.user_id, "anna", "Anna Example", "anna@example.com"):
            assert fact not in text
        assert "allowCredentials" not in text


async def test_the_page_is_never_framed_or_cached(
    auth_manager: AuthenticationManager, browser: Browser
) -> None:
    """It sends the headers of the page that asks about an address, and runs its own script only."""
    started = await _start(auth_manager)
    first, second = [
        await browser.get("/auth/passkey", params={"state": started["state"]}) for _ in range(2)
    ]

    for name, value in SIGN_IN_CONSENT_HEADERS.items():
        assert value in first.headers[name]
    policy = first.headers["Content-Security-Policy"]
    assert policy.startswith("default-src 'none'; ")
    nonce = re.search(r"script-src 'nonce-([^']+)'", policy)
    assert nonce is not None
    page = await first.text()
    assert re.findall(r"<script[^>]*>", page, re.IGNORECASE) == [f'<script nonce="{nonce[1]}">']
    assert not re.search(r"<style|\sstyle=|\son\w+=", page, re.IGNORECASE)
    assert nonce[1] not in second.headers["Content-Security-Policy"]


async def test_the_log_holds_no_code_or_credential(
    auth_manager: AuthenticationManager,
    browser: Browser,
    passkey: SoftAuthenticator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Neither a refused nor an accepted passkey leaves anything usable in the log."""
    caplog.set_level(logging.DEBUG)
    started = await _start(auth_manager)
    challenge = await _get_challenge(browser)
    refused = passkey.get(challenge["options"], APP_ORIGIN)
    await _post(browser, started["state"], challenge["challenge_id"], json_dumps(refused))
    answer = await _answer(browser, started["state"], passkey)

    messages = "\n".join(
        record.getMessage() for record in caplog.records if "aiohttp" not in record.name
    )
    assert "Sign-in with a passkey refused" in messages
    for secret in (
        started["state"],
        challenge["challenge_id"],
        challenge["options"]["challenge"],
        refused["id"],
        refused["response"]["signature"],
        _query(answer.headers["Location"])["code"],
    ):
        assert secret not in messages


def test_the_sign_in_page_of_the_server_offers_the_passkey_method() -> None:
    """It lists the sign-in methods, which hold the passkey, and starts each the same way."""
    page = RESOURCES_DIR.joinpath("login.html").read_text(encoding="utf-8")

    assert "command: 'auth/signin_methods'" in page
    assert "/auth/providers" not in page
    assert "btn.onclick = () => initiateOAuth(provider.provider_id);" in page
