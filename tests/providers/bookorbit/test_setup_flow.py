"""Tests for the BookOrbit setup flow."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest import mock

import pytest
from music_assistant_models.enums import FlowStepType

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME, CONF_VERIFY_SSL
from music_assistant.models.setup_flow import SetupFlowContext, SetupFlowError, SetupSession
from music_assistant.providers.bookorbit.constants import (
    AUTH_METHOD_API_KEY,
    AUTH_METHOD_PASSWORD,
    CONF_API_KEY,
    CONF_AUTH_METHOD,
    CONF_URL,
    DOMAIN,
)
from music_assistant.providers.bookorbit.setup_flow import run_setup


def _make_session(
    finish_handler: Any,
    mass: Any,
    *,
    setup_data: dict[str, Any] | None = None,
) -> SetupSession:
    context = SetupFlowContext(
        kind="reconfigure" if setup_data else "setup",
        reason="user",
        domain=DOMAIN,
        setup_data=setup_data or {},
    )
    return SetupSession(mass, "flow-test", context, finish_handler)


async def _wait_for(predicate: Any, timeout: float = 5.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met within timeout")


async def _wait_for_form(
    session: SetupSession,
    *,
    step_id: str | None = None,
    with_errors: bool = False,
) -> Any:
    return await _wait_for(
        lambda: (
            session.current_step
            if session.current_step
            and session.current_step.type == FlowStepType.FORM
            and (step_id is None or session.current_step.step_id == step_id)
            and (session.current_step.errors if with_errors else True)
            else None
        )
    )


async def _choose_method(session: SetupSession, method: str) -> Any:
    """Wait for the sign-in method step, submit ``method``, and return the next form step."""
    step = await _wait_for_form(session, step_id="auth_method")
    assert session.handle_submit({CONF_AUTH_METHOD: method}) is None
    next_step_id = "api_key" if method == AUTH_METHOD_API_KEY else "user"
    return step, await _wait_for_form(session, step_id=next_step_id)


@pytest.mark.asyncio
async def test_run_setup_password_finishes_and_persists_values() -> None:
    """Fresh setup with username/password persists submitted values and clears api_key."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    session = _make_session(finish, mock.Mock())
    task = asyncio.create_task(run_setup(session))
    method_step, creds_step = await _choose_method(session, AUTH_METHOD_PASSWORD)
    assert method_step.entries[0].default_value == AUTH_METHOD_API_KEY
    assert [e.key for e in creds_step.entries] == [
        CONF_URL,
        CONF_USERNAME,
        CONF_PASSWORD,
        CONF_VERIFY_SSL,
    ]
    assert next(e for e in creds_step.entries if e.key == CONF_PASSWORD).required is True

    assert (
        session.handle_submit(
            {
                CONF_URL: "http://bo",
                CONF_USERNAME: "u",
                CONF_PASSWORD: "p",
                CONF_VERIFY_SSL: True,
            }
        )
        is None
    )
    await _wait_for(lambda: session.finished)
    await task

    assert collected[CONF_URL] == "http://bo"
    assert collected[CONF_USERNAME] == "u"
    assert collected[CONF_PASSWORD] == "p"
    assert collected[CONF_API_KEY] is None


@pytest.mark.asyncio
async def test_run_setup_api_key_finishes_and_persists_values() -> None:
    """Fresh setup with an API key works without username/password (e.g. OIDC/SSO)."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    session = _make_session(finish, mock.Mock())
    task = asyncio.create_task(run_setup(session))
    _method_step, key_step = await _choose_method(session, AUTH_METHOD_API_KEY)
    assert [e.key for e in key_step.entries] == [CONF_URL, CONF_API_KEY, CONF_VERIFY_SSL]
    assert next(e for e in key_step.entries if e.key == CONF_API_KEY).required is True

    # Whitespace-only API key is rejected before calling finish.
    assert (
        session.handle_submit(
            {
                CONF_URL: "http://bo",
                CONF_API_KEY: "   ",
                CONF_VERIFY_SSL: True,
            }
        )
        is None
    )
    err_step = await _wait_for_form(session, step_id="api_key", with_errors=True)
    assert err_step.errors == {CONF_API_KEY: "required"}

    assert (
        session.handle_submit(
            {
                CONF_URL: "http://bo",
                CONF_API_KEY: "  bok_secret_key  ",
                CONF_VERIFY_SSL: True,
            }
        )
        is None
    )
    await _wait_for(lambda: session.finished)
    await task

    assert collected[CONF_URL] == "http://bo"
    assert collected[CONF_API_KEY] == "bok_secret_key"
    assert collected[CONF_USERNAME] is None
    assert collected[CONF_PASSWORD] is None


@pytest.mark.asyncio
async def test_run_setup_reconfigure_blank_password_keeps_stored() -> None:
    """Reconfigure defaults to password mode and keeps the saved password when left blank."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    session = _make_session(
        finish,
        mock.Mock(),
        setup_data={
            CONF_URL: "http://bo",
            CONF_USERNAME: "u",
            CONF_PASSWORD: "stored-secret",
            CONF_VERIFY_SSL: True,
        },
    )
    task = asyncio.create_task(run_setup(session))
    method_step, creds_step = await _choose_method(session, AUTH_METHOD_PASSWORD)
    assert method_step.entries[0].default_value == AUTH_METHOD_PASSWORD
    pw_entry = next(e for e in creds_step.entries if e.key == CONF_PASSWORD)
    assert pw_entry.required is False
    assert pw_entry.value is None

    assert (
        session.handle_submit(
            {
                CONF_URL: "http://bo",
                CONF_USERNAME: "u",
                CONF_PASSWORD: None,
                CONF_VERIFY_SSL: True,
            }
        )
        is None
    )
    await _wait_for(lambda: session.finished)
    await task

    assert collected[CONF_PASSWORD] == "stored-secret"


@pytest.mark.asyncio
async def test_run_setup_keeps_replacement_password_after_finish_error() -> None:
    """After a failed finish with a new password, a blank-password retry keeps it."""
    collected: dict[str, Any] = {}
    attempts = 0

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise SetupFlowError(
                "Login failed.",
                translation_key="login_failed",
                translation_owner=DOMAIN,
            )
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    session = _make_session(
        finish,
        mock.Mock(),
        setup_data={
            CONF_URL: "http://bo",
            CONF_USERNAME: "u",
            CONF_PASSWORD: "stored-secret",
            CONF_VERIFY_SSL: True,
        },
    )
    task = asyncio.create_task(run_setup(session))
    await _choose_method(session, AUTH_METHOD_PASSWORD)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_USERNAME: "u",
            CONF_PASSWORD: "replacement-secret",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for_form(session, step_id="user", with_errors=True)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_USERNAME: "u",
            CONF_PASSWORD: None,
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task

    assert attempts == 2
    assert collected[CONF_PASSWORD] == "replacement-secret"


@pytest.mark.asyncio
async def test_run_setup_reconfigure_changed_username_requires_new_password() -> None:
    """Changing the username on reconfigure clears the stored password and requires a new one."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    session = _make_session(
        finish,
        mock.Mock(),
        setup_data={
            CONF_URL: "http://bo",
            CONF_USERNAME: "alice",
            CONF_PASSWORD: "alice-secret",
            CONF_VERIFY_SSL: True,
        },
    )
    task = asyncio.create_task(run_setup(session))
    await _choose_method(session, AUTH_METHOD_PASSWORD)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_USERNAME: "bob",
            CONF_PASSWORD: None,
            CONF_VERIFY_SSL: True,
        }
    )
    err_step = await _wait_for_form(session, step_id="user", with_errors=True)
    assert err_step.errors == {CONF_PASSWORD: "required"}
    assert next(e for e in err_step.entries if e.key == CONF_PASSWORD).required is True

    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_USERNAME: "bob",
            CONF_PASSWORD: "bob-secret",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task

    assert collected[CONF_USERNAME] == "bob"
    assert collected[CONF_PASSWORD] == "bob-secret"


@pytest.mark.asyncio
async def test_run_setup_reconfigure_blank_api_key_keeps_stored() -> None:
    """Reconfigure defaults to API key mode and keeps the stored key when left blank."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    session = _make_session(
        finish,
        mock.Mock(),
        setup_data={
            CONF_URL: "http://bo",
            CONF_API_KEY: "bok_stored",
            CONF_VERIFY_SSL: True,
        },
    )
    task = asyncio.create_task(run_setup(session))
    method_step, key_step = await _choose_method(session, AUTH_METHOD_API_KEY)
    assert method_step.entries[0].default_value == AUTH_METHOD_API_KEY
    key_entry = next(e for e in key_step.entries if e.key == CONF_API_KEY)
    assert key_entry.required is False
    assert key_entry.value is None

    session.handle_submit(
        {
            CONF_URL: "http://bo-new",
            CONF_API_KEY: None,
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task

    assert collected[CONF_URL] == "http://bo-new"
    assert collected[CONF_API_KEY] == "bok_stored"


@pytest.mark.asyncio
async def test_run_setup_keeps_replacement_api_key_after_finish_error() -> None:
    """After a failed finish with a new API key, a blank-key retry keeps it."""
    collected: dict[str, Any] = {}
    attempts = 0

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise SetupFlowError("Temporary failure")
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    session = _make_session(
        finish,
        mock.Mock(),
        setup_data={
            CONF_URL: "http://bo",
            CONF_API_KEY: "bok_stored",
            CONF_VERIFY_SSL: True,
        },
    )
    task = asyncio.create_task(run_setup(session))
    await _choose_method(session, AUTH_METHOD_API_KEY)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_API_KEY: "bok_replacement",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for_form(session, step_id="api_key", with_errors=True)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_API_KEY: None,
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task

    assert attempts == 2
    assert collected[CONF_API_KEY] == "bok_replacement"


@pytest.mark.asyncio
async def test_run_setup_reconfigure_switches_between_password_and_api_key() -> None:
    """Reconfigure can switch from username/password to API key and back."""
    collected_key: dict[str, Any] = {}

    async def finish_key(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected_key.update(values)
        return {"instance_id": "bookorbit--test"}

    # Password -> API key: api_key is required, url is prefilled, old password is cleared.
    session = _make_session(
        finish_key,
        mock.Mock(),
        setup_data={
            CONF_URL: "http://bo",
            CONF_USERNAME: "alice",
            CONF_PASSWORD: "secret",
            CONF_VERIFY_SSL: True,
        },
    )
    task = asyncio.create_task(run_setup(session))
    _method_step, key_step = await _choose_method(session, AUTH_METHOD_API_KEY)
    assert next(e for e in key_step.entries if e.key == CONF_URL).value == "http://bo"
    assert next(e for e in key_step.entries if e.key == CONF_API_KEY).required is True
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_API_KEY: "bok_switched",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task
    assert collected_key[CONF_API_KEY] == "bok_switched"
    assert collected_key[CONF_USERNAME] is None
    assert collected_key[CONF_PASSWORD] is None

    # API key -> Username + password: password is required, url is prefilled, old key is cleared.
    collected_pw: dict[str, Any] = {}

    async def finish_pw(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected_pw.update(values)
        return {"instance_id": "bookorbit--test"}

    session2 = _make_session(
        finish_pw,
        mock.Mock(),
        setup_data={
            CONF_URL: "http://bo",
            CONF_API_KEY: "bok_switched",
            CONF_VERIFY_SSL: True,
        },
    )
    task2 = asyncio.create_task(run_setup(session2))
    _method_step2, pw_step = await _choose_method(session2, AUTH_METHOD_PASSWORD)
    assert next(e for e in pw_step.entries if e.key == CONF_URL).value == "http://bo"
    assert next(e for e in pw_step.entries if e.key == CONF_PASSWORD).required is True
    session2.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_USERNAME: "bob",
            CONF_PASSWORD: "new-password",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session2.finished)
    await task2
    assert collected_pw[CONF_API_KEY] is None
    assert collected_pw[CONF_USERNAME] == "bob"
    assert collected_pw[CONF_PASSWORD] == "new-password"
