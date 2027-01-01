"""Tests for Audiobookshelf connection setup."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME, CONF_VERIFY_SSL
from music_assistant.models.setup_flow import SetupFlowError, SetupSession
from music_assistant.providers.audiobookshelf.constants import (
    CONF_API_TOKEN,
    CONF_OLD_TOKEN,
    CONF_URL,
)
from music_assistant.providers.audiobookshelf.setup_flow import (
    AUTH_METHOD_API_KEY,
    AUTH_METHOD_PASSWORD,
    CONF_AUTH_METHOD,
    run_setup,
)

ADDRESS = "http://192.168.1.4:13378"
PASSWORD_LOGIN = {CONF_USERNAME: "reader", CONF_PASSWORD: "secret"}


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
    ("method", "submitted", "fields", "dropped"),
    [
        (
            AUTH_METHOD_PASSWORD,
            PASSWORD_LOGIN,
            [CONF_URL, CONF_USERNAME, CONF_PASSWORD, CONF_VERIFY_SSL],
            [CONF_API_TOKEN, CONF_OLD_TOKEN],
        ),
        (
            AUTH_METHOD_API_KEY,
            {CONF_API_TOKEN: "key"},
            [CONF_URL, CONF_API_TOKEN, CONF_VERIFY_SSL],
            [CONF_USERNAME, CONF_PASSWORD, CONF_OLD_TOKEN],
        ),
    ],
)
async def test_only_the_chosen_method_is_asked_and_stored(
    method: str, submitted: dict[str, Any], fields: list[str], dropped: list[str]
) -> None:
    """Each way to sign in asks for its own fields and drops the credentials of the other."""
    session = _session(
        dict.fromkeys(dropped, "old"), {CONF_AUTH_METHOD: method}, {CONF_URL: ADDRESS, **submitted}
    )

    await run_setup(session)

    assert list(_shown(session, 1)) == fields
    saved = session.finish.await_args.args[0]
    assert saved == {CONF_URL: ADDRESS, **submitted, **dict.fromkeys(dropped)}


@pytest.mark.parametrize(
    ("setup_data", "method"),
    [
        ({}, AUTH_METHOD_PASSWORD),
        (PASSWORD_LOGIN, AUTH_METHOD_PASSWORD),
        ({CONF_API_TOKEN: "key"}, AUTH_METHOD_API_KEY),
        ({CONF_OLD_TOKEN: "token"}, AUTH_METHOD_API_KEY),
    ],
)
async def test_method_in_use_is_preselected(setup_data: dict[str, Any], method: str) -> None:
    """The setup starts on the way the provider signs in now."""
    session = _session(setup_data, {CONF_AUTH_METHOD: method}, {CONF_URL: ADDRESS})

    await run_setup(session)

    assert _shown(session, 0)[CONF_AUTH_METHOD].default_value == method


async def test_an_old_token_is_not_offered_as_the_saved_api_key() -> None:
    """A token of an older Audiobookshelf version is replaced by an API key."""
    session = _session(
        {CONF_URL: ADDRESS, CONF_OLD_TOKEN: "token"},
        {CONF_AUTH_METHOD: AUTH_METHOD_API_KEY},
        {CONF_URL: ADDRESS, CONF_API_TOKEN: "key"},
    )

    await run_setup(session)

    assert _shown(session, 1)[CONF_API_TOKEN].required
    saved = session.finish.await_args.args[0]
    assert (saved[CONF_API_TOKEN], saved[CONF_OLD_TOKEN]) == ("key", None)


@pytest.mark.parametrize("blank", [None, ""])
async def test_an_empty_password_keeps_the_saved_one(blank: str | None) -> None:
    """Reconfiguring only the address does not ask for the password again."""
    session = _session(
        {CONF_URL: "http://old", **PASSWORD_LOGIN},
        {CONF_AUTH_METHOD: AUTH_METHOD_PASSWORD},
        {CONF_URL: ADDRESS, CONF_USERNAME: "reader", CONF_PASSWORD: blank},
    )

    await run_setup(session)

    field = _shown(session, 1)[CONF_PASSWORD]
    assert not field.required
    assert field.translation_key == "password_saved"
    saved = session.finish.await_args.args[0]
    assert (saved[CONF_URL], saved[CONF_PASSWORD]) == (ADDRESS, "secret")


async def test_retry_keeps_what_was_entered() -> None:
    """A failed connection shows the form again with the values of the previous attempt."""
    error = SetupFlowError("Login failed")
    session = _session(
        {},
        {CONF_AUTH_METHOD: AUTH_METHOD_PASSWORD},
        {CONF_URL: ADDRESS, **PASSWORD_LOGIN},
        {CONF_URL: ADDRESS, CONF_USERNAME: "reader", CONF_PASSWORD: None},
    )
    session.finish.side_effect = [error, None]

    await run_setup(session)

    assert session.form.await_args_list[2].kwargs["errors"] == {"base": error}
    shown = _shown(session, 2)
    assert (shown[CONF_URL].value, shown[CONF_USERNAME].value) == (ADDRESS, "reader")
    assert session.finish.await_args.args[0][CONF_PASSWORD] == "secret"
