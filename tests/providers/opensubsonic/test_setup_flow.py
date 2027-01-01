"""Tests for Open Subsonic connection setup."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant.constants import CONF_PASSWORD, CONF_PATH, CONF_PORT, CONF_USERNAME
from music_assistant.models.setup_flow import SetupFlowError, SetupSession
from music_assistant.providers.opensubsonic.setup_flow import (
    AUTH_METHOD_API_KEY,
    AUTH_METHOD_PASSWORD,
    CONF_AUTH_METHOD,
    run_setup,
)
from music_assistant.providers.opensubsonic.sonic_provider import (
    CONF_API_KEY,
    CONF_BASE_URL,
    CONF_ENABLE_LEGACY_AUTH,
    CONF_MUSIC_FOLDER_ID,
)

ADDRESS = "https://navidrome.example"
SECRETS = {AUTH_METHOD_PASSWORD: CONF_PASSWORD, AUTH_METHOD_API_KEY: CONF_API_KEY}


def _session(setup_data: dict[str, Any], *submitted: dict[str, Any]) -> MagicMock:
    """Return a session with this saved data, on which the user submits these forms in turn."""
    session = MagicMock(spec=SetupSession)
    session.context = SimpleNamespace(setup_data=setup_data)
    session.form = AsyncMock(side_effect=submitted)
    session.finish = AsyncMock()
    return session


def _shown(session: MagicMock, form: int) -> dict[str, Any]:
    """Return the fields of the given form by their key."""
    return {entry.key: entry for entry in session.form.await_args_list[form].args[0]}


@pytest.mark.parametrize(
    ("method", "fields"),
    [
        (
            AUTH_METHOD_PASSWORD,
            {
                CONF_BASE_URL: False,
                CONF_USERNAME: False,
                CONF_PASSWORD: False,
                CONF_ENABLE_LEGACY_AUTH: True,
                CONF_MUSIC_FOLDER_ID: True,
            },
        ),
        (
            AUTH_METHOD_API_KEY,
            {CONF_BASE_URL: False, CONF_API_KEY: False, CONF_MUSIC_FOLDER_ID: True},
        ),
    ],
)
async def test_form_only_asks_for_the_chosen_method(method: str, fields: dict[str, bool]) -> None:
    """Each way to sign in asks for its own fields, with the rarely used ones as advanced."""
    secret = SECRETS[method]
    session = _session({}, {CONF_AUTH_METHOD: method}, {CONF_BASE_URL: ADDRESS, secret: "secret"})

    await run_setup(session)

    shown = _shown(session, 1)
    assert {key: entry.advanced for key, entry in shown.items()} == fields
    assert shown[secret].required


@pytest.mark.parametrize(
    ("setup_data", "method"),
    [
        ({}, AUTH_METHOD_PASSWORD),
        ({CONF_USERNAME: "listener", CONF_PASSWORD: "saved"}, AUTH_METHOD_PASSWORD),
        ({CONF_USERNAME: "listener", CONF_API_KEY: "saved"}, AUTH_METHOD_API_KEY),
    ],
)
async def test_method_in_use_is_preselected(setup_data: dict[str, Any], method: str) -> None:
    """The setup starts on the way the provider signs in now."""
    session = _session(
        setup_data,
        {CONF_AUTH_METHOD: method},
        {CONF_BASE_URL: ADDRESS, SECRETS[method]: "secret"},
    )

    await run_setup(session)

    assert _shown(session, 0)[CONF_AUTH_METHOD].default_value == method


@pytest.mark.parametrize("method", [AUTH_METHOD_PASSWORD, AUTH_METHOD_API_KEY])
@pytest.mark.parametrize("submitted_secret", [None, "", "replacement"])
async def test_reconfigure_preserves_or_replaces_secret(
    method: str, submitted_secret: str | None
) -> None:
    """An empty secret keeps the saved one, which the form tells."""
    secret = SECRETS[method]
    original = {CONF_BASE_URL: ADDRESS, CONF_USERNAME: "listener", secret: "saved"}
    session = _session(
        dict(original),
        {CONF_AUTH_METHOD: method},
        {CONF_BASE_URL: ADDRESS, secret: submitted_secret},
    )

    await run_setup(session)

    field = _shown(session, 1)[secret]
    assert not field.required
    assert field.translation_key == f"{secret}_saved"
    saved = session.finish.await_args.args[0]
    assert saved[secret] == (submitted_secret or "saved")
    assert saved[CONF_USERNAME] == "listener"
    assert session.context.setup_data == original


@pytest.mark.parametrize(
    ("method", "dropped"),
    [(AUTH_METHOD_PASSWORD, CONF_API_KEY), (AUTH_METHOD_API_KEY, CONF_PASSWORD)],
)
async def test_switching_drops_the_other_secret(method: str, dropped: str) -> None:
    """Only the secret of the chosen way to sign in is stored."""
    secret = SECRETS[method]
    session = _session(
        {dropped: "old"},
        {CONF_AUTH_METHOD: method},
        {CONF_BASE_URL: ADDRESS, secret: "new"},
    )

    await run_setup(session)

    saved = session.finish.await_args.args[0]
    assert saved[secret] == "new"
    assert saved[dropped] is None


async def test_retry_keeps_newly_entered_password() -> None:
    """Retrying a failed connection must not discard the password from the previous submit."""
    session = _session(
        {CONF_PASSWORD: "old-password"},
        {CONF_AUTH_METHOD: AUTH_METHOD_PASSWORD},
        {CONF_BASE_URL: ADDRESS, CONF_PASSWORD: "new-password"},
        {CONF_BASE_URL: ADDRESS, CONF_PASSWORD: None},
    )
    session.finish.side_effect = [SetupFlowError("Connection failed"), None]

    await run_setup(session)

    assert session.finish.await_count == 2
    assert session.finish.await_args.args[0][CONF_PASSWORD] == "new-password"


@pytest.mark.parametrize(
    ("address", "base_url", "port", "path"),
    [
        ("http://192.168.1.4:4533", "http://192.168.1.4", 4533, None),
        (" https://music.example.com/ ", "https://music.example.com", None, None),
        ("https://example.com/music/", "https://example.com", None, "music"),
        ("https://example.com:8443/my/music", "https://example.com", 8443, "my/music"),
    ],
)
async def test_address_is_stored_in_parts_and_shown_as_one(
    address: str, base_url: str, port: int | None, path: str | None
) -> None:
    """The user enters one address, also when it has a port or a path."""
    session = _session(
        {CONF_PORT: 80, CONF_PATH: "old"},
        {CONF_AUTH_METHOD: AUTH_METHOD_PASSWORD},
        {CONF_BASE_URL: address, CONF_PASSWORD: "secret"},
    )
    await run_setup(session)
    saved = session.finish.await_args.args[0]
    assert (saved[CONF_BASE_URL], saved[CONF_PORT], saved[CONF_PATH]) == (base_url, port, path)

    session = _session(
        saved,
        {CONF_AUTH_METHOD: AUTH_METHOD_PASSWORD},
        {CONF_BASE_URL: address, CONF_PASSWORD: None},
    )
    await run_setup(session)
    assert _shown(session, 1)[CONF_BASE_URL].value == address.strip().rstrip("/")


@pytest.mark.parametrize(
    ("port", "path", "shown"),
    [
        (4533, None, "http://192.168.1.4:4533"),
        (None, "music", "http://192.168.1.4/music"),
        (4533, "/music/", "http://192.168.1.4:4533/music"),
    ],
)
async def test_saved_address_with_a_trailing_slash_stays_the_same_server(
    port: int | None, path: str | None, shown: str
) -> None:
    """Confirming a saved address that ends with a slash keeps the port and the path."""
    session = _session(
        {CONF_BASE_URL: "http://192.168.1.4/", CONF_PORT: port, CONF_PATH: path},
        {CONF_AUTH_METHOD: AUTH_METHOD_PASSWORD},
        {CONF_BASE_URL: shown, CONF_PASSWORD: "secret"},
    )

    await run_setup(session)

    assert _shown(session, 1)[CONF_BASE_URL].value == shown
    saved = session.finish.await_args.args[0]
    assert saved[CONF_BASE_URL] == "http://192.168.1.4"
    assert saved[CONF_PORT] == port
    assert saved[CONF_PATH] == (path and "music")


@pytest.mark.parametrize("address", ["192.168.1.4:4533", "music.example.com", "http://", "ftp://x"])
async def test_incomplete_address_is_refused_at_the_field(address: str) -> None:
    """An address that is not a full web address is asked again, with what was entered."""
    session = _session(
        {},
        {CONF_AUTH_METHOD: AUTH_METHOD_PASSWORD},
        {CONF_BASE_URL: address, CONF_USERNAME: "listener", CONF_PASSWORD: "secret"},
        {CONF_BASE_URL: ADDRESS, CONF_USERNAME: "listener", CONF_PASSWORD: None},
    )

    await run_setup(session)

    assert session.form.await_args_list[2].kwargs["errors"] == {CONF_BASE_URL: "invalid_address"}
    shown = _shown(session, 2)
    assert shown[CONF_BASE_URL].value == address
    assert shown[CONF_USERNAME].value == "listener"
    session.finish.assert_awaited_once()
    assert session.finish.await_args.args[0][CONF_PASSWORD] == "secret"
