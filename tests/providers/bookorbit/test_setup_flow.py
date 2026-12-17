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
from music_assistant.providers.bookorbit.constants import CONF_API_KEY, CONF_URL, DOMAIN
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


async def _wait_for_form(session: SetupSession, *, with_errors: bool = False) -> Any:
    return await _wait_for(
        lambda: (
            session.current_step
            if session.current_step
            and session.current_step.type == FlowStepType.FORM
            and (session.current_step.errors if with_errors else True)
            else None
        )
    )


@pytest.mark.asyncio
async def test_run_setup_finishes_and_persists_values() -> None:
    """A successful finish persists the submitted setup data."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    session = _make_session(finish, mock.Mock())
    task = asyncio.create_task(run_setup(session))
    await _wait_for_form(session)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_USERNAME: "u",
            CONF_PASSWORD: "p",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task

    assert collected[CONF_URL] == "http://bo"
    assert collected[CONF_USERNAME] == "u"
    assert collected[CONF_PASSWORD] == "p"


@pytest.mark.asyncio
async def test_run_setup_reconfigure_blank_password_keeps_stored() -> None:
    """Reconfigure with unchanged username and blank password reuses the saved password."""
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
    await _wait_for_form(session)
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
    await _wait_for_form(session)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_USERNAME: "u",
            CONF_PASSWORD: "replacement-secret",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for_form(session, with_errors=True)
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
async def test_run_setup_finishes_with_api_key_only() -> None:
    """Setup accepts an API key without username or password (e.g. OIDC/SSO accounts)."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    session = _make_session(finish, mock.Mock())
    task = asyncio.create_task(run_setup(session))
    await _wait_for_form(session)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_API_KEY: "  bok_secret_key  ",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task

    assert collected[CONF_URL] == "http://bo"
    assert collected[CONF_API_KEY] == "bok_secret_key"
    assert collected[CONF_USERNAME] is None
    assert collected[CONF_PASSWORD] is None


@pytest.mark.asyncio
async def test_run_setup_api_key_takes_precedence_over_username_and_password() -> None:
    """Providing both an API key and username/password stores only the API key."""
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    session = _make_session(finish, mock.Mock())
    task = asyncio.create_task(run_setup(session))
    await _wait_for_form(session)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_API_KEY: "bok_secret_key",
            CONF_USERNAME: "u",
            CONF_PASSWORD: "p",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task

    assert collected[CONF_API_KEY] == "bok_secret_key"
    assert collected[CONF_USERNAME] is None
    assert collected[CONF_PASSWORD] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "submission",
    [
        {CONF_URL: "http://bo", CONF_VERIFY_SSL: True},
        {CONF_URL: "http://bo", CONF_USERNAME: "u", CONF_VERIFY_SSL: True},
        {CONF_URL: "http://bo", CONF_PASSWORD: "p", CONF_VERIFY_SSL: True},
    ],
)
async def test_run_setup_rejects_incomplete_credentials(submission: dict[str, Any]) -> None:
    """Submitting neither an API key nor a username+password pair shows credentials_required."""
    collected: dict[str, Any] = {}
    finish_calls = 0

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        nonlocal finish_calls
        finish_calls += 1
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    session = _make_session(finish, mock.Mock())
    task = asyncio.create_task(run_setup(session))
    await _wait_for_form(session)
    session.handle_submit(submission)
    step = await _wait_for_form(session, with_errors=True)
    assert step.errors == {"base": "credentials_required"}
    assert finish_calls == 0

    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_API_KEY: "bok_recovered",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task
    assert finish_calls == 1
    assert collected[CONF_API_KEY] == "bok_recovered"


@pytest.mark.asyncio
async def test_run_setup_reconfigure_blank_api_key_keeps_stored() -> None:
    """Reconfigure with blank secrets preserves the stored API key."""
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
    step = await _wait_for_form(session)
    assert all(
        entry.value is None for entry in step.entries if entry.key in (CONF_API_KEY, CONF_PASSWORD)
    )
    session.handle_submit(
        {
            CONF_URL: "http://bo-new",
            CONF_API_KEY: None,
            CONF_USERNAME: None,
            CONF_PASSWORD: None,
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task

    assert collected[CONF_URL] == "http://bo-new"
    assert collected[CONF_API_KEY] == "bok_stored"


@pytest.mark.asyncio
async def test_run_setup_keeps_replacement_api_key_after_finish_error() -> None:
    """After a failed finish with a new API key, a blank-secret retry keeps it."""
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
    await _wait_for_form(session)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_API_KEY: "bok_replacement",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for_form(session, with_errors=True)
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
    collected: dict[str, Any] = {}

    async def finish(_session: SetupSession, values: dict[str, Any]) -> dict[str, str]:
        collected.clear()
        collected.update(values)
        return {"instance_id": "bookorbit--test"}

    # Password -> API key (even when prefilled username stays in the form)
    session = _make_session(
        finish,
        mock.Mock(),
        setup_data={
            CONF_URL: "http://bo",
            CONF_USERNAME: "alice",
            CONF_PASSWORD: "secret",
            CONF_VERIFY_SSL: True,
        },
    )
    task = asyncio.create_task(run_setup(session))
    await _wait_for_form(session)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_API_KEY: "bok_switched",
            CONF_USERNAME: "alice",
            CONF_PASSWORD: None,
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task
    assert collected[CONF_API_KEY] == "bok_switched"
    assert collected[CONF_USERNAME] is None
    assert collected[CONF_PASSWORD] is None

    # API key -> Username + password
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
    await _wait_for_form(session2)
    session2.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_API_KEY: None,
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


@pytest.mark.asyncio
async def test_run_setup_reconfigure_api_key_with_new_username_only_requires_password() -> None:
    """Entering a username without a password on an API-key config prompts for credentials."""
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
    await _wait_for_form(session)
    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_API_KEY: None,
            CONF_USERNAME: "bob",
            CONF_PASSWORD: None,
            CONF_VERIFY_SSL: True,
        }
    )
    step = await _wait_for_form(session, with_errors=True)
    assert step.errors == {"base": "credentials_required"}

    session.handle_submit(
        {
            CONF_URL: "http://bo",
            CONF_API_KEY: None,
            CONF_USERNAME: "bob",
            CONF_PASSWORD: "bob-password",
            CONF_VERIFY_SSL: True,
        }
    )
    await _wait_for(lambda: session.finished)
    await task
    assert collected[CONF_API_KEY] is None
    assert collected[CONF_USERNAME] == "bob"
    assert collected[CONF_PASSWORD] == "bob-password"
