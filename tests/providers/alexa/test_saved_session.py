"""Tests for restoring the saved Amazon session when the Alexa provider loads."""

from __future__ import annotations

from http.cookies import SimpleCookie
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from alexapy import AlexaAPI, AlexaLogin
from yarl import URL

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME
from music_assistant.providers.alexa import CONF_URL, AlexaProvider
from tests.scenarios.harness import Scenario

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

USERNAME = "user@example.com"
CUSTOMER_ID = "A1CUSTOMER"
# The same cookie name holds a different value on each Amazon domain.
SAVED_COOKIES = {".amazon.fr": "session-fr", ".amazon.com": "session-com"}


@pytest.fixture
async def scenario(tmp_path: Path) -> AsyncGenerator[Scenario]:
    """
    Boot a real server.

    :param tmp_path: Temporary directory for the server's storage.
    """
    scenario = Scenario(tmp_path)
    try:
        await scenario.start()
        yield scenario
    finally:
        await scenario.close()


def _saved_jar() -> aiohttp.CookieJar:
    """Return the cookie jar of a signed-in session on amazon.fr."""
    jar = aiohttp.CookieJar()
    for domain, value in SAVED_COOKIES.items():
        cookie: SimpleCookie = SimpleCookie()
        cookie["session-id"] = value
        cookie["session-id"]["domain"] = domain
        cookie["session-id"]["path"] = "/"
        cookie["session-id"]["expires"] = "Tue, 01 Jan 2036 00:00:00 GMT"
        jar.update_cookies(cookie, URL(f"https://www{domain}/"))
    return jar


def _cookie_path(scenario: Scenario) -> str:
    """Return the path of the saved session the provider reads."""
    cookie_dir = Path(scenario.mass.storage_path, ".alexa")
    cookie_dir.mkdir(parents=True, exist_ok=True)
    return str(cookie_dir / f"alexa_media.{USERNAME}.pickle")


async def _load_provider(scenario: Scenario) -> AlexaProvider:
    """
    Load the provider against a fake Amazon that only accepts the saved session.

    Amazon recognises the session only when the cookies alexapy sends to
    alexa.amazon.fr are the saved ones, unchanged.

    :param scenario: The running server.
    """
    fake: Any = await scenario.add_provider("alexa")
    provider = AlexaProvider(scenario.mass, fake.manifest, fake.config, set())
    setup_values = {CONF_URL: "amazon.fr", CONF_USERNAME: USERNAME, CONF_PASSWORD: "secret"}

    async def validate_identity(login: AlexaLogin) -> dict[str, Any] | None:
        assert login._session is not None
        sent = login._session.cookie_jar.filter_cookies(URL("https://alexa.amazon.fr/api/users/me"))
        if sent.get("session-id") is None or sent["session-id"].value != "session-fr":
            return None
        return {"id": CUSTOMER_ID, "email": USERNAME}

    with (
        patch.object(provider, "get_setup_value", side_effect=setup_values.get),
        patch.object(AlexaLogin, "_validate_cookie_identity", validate_identity),
        patch.object(AlexaLogin, "_api_csrf", return_value="csrf"),
        patch.object(AlexaLogin, "_has_api_cookies", return_value=True),
        # a refused session must not reach Amazon's sign-in page from a test
        patch.object(AlexaLogin, "_login_with_credentials", AsyncMock()),
        patch.object(AlexaAPI, "get_devices", AsyncMock(return_value=None)),
    ):
        await provider.loaded_in_mass()
    return provider


async def _customer_id(provider: AlexaProvider) -> str | None:
    """Return the Amazon customer the provider signed in as, then close its session."""
    customer_id: str | None = provider.login.customer_id
    await provider.login.close()
    return customer_id


async def test_the_session_saved_by_the_setup_flow_is_restored(scenario: Scenario) -> None:
    """The cookie file the setup flow writes signs the provider back in."""
    # the setup flow saves the session with aiohttp's own cookie format
    _saved_jar().save(_cookie_path(scenario))

    provider = await _load_provider(scenario)

    assert await _customer_id(provider) == CUSTOMER_ID


async def test_the_session_saved_by_alexapy_is_restored(scenario: Scenario) -> None:
    """The cookie file alexapy rewrites after a successful login signs the provider back in."""
    login = AlexaLogin(url="amazon.fr", email=USERNAME, password="secret", outputpath=lambda x: x)
    login._cookiefile = [_cookie_path(scenario)]
    if login._session is not None:
        await login._session.close()
    login._session = aiohttp.ClientSession(cookie_jar=_saved_jar())
    login.status = {"login_successful": True}
    with (
        patch.object(AlexaLogin, "_api_csrf", return_value="csrf"),
        patch.object(AlexaLogin, "_has_api_cookies", return_value=True),
    ):
        await login.save_cookiefile()
    await login.close()

    provider = await _load_provider(scenario)

    assert await _customer_id(provider) == CUSTOMER_ID
