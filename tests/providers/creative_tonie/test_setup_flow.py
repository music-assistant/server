"""Tests for the Creative Tonie setup flow."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME
from music_assistant.models.setup_flow import AbortFlow
from music_assistant.providers.creative_tonie import setup_flow
from music_assistant.providers.creative_tonie.tonie_cloud import TonieAuthError, TonieCloudError

LOGIN = {CONF_USERNAME: "parent@example.com", CONF_PASSWORD: "secret"}


def _session(*answers: dict[str, str]) -> MagicMock:
    session = MagicMock()
    session.context.setup_data = {}
    session.form = AsyncMock(side_effect=list(answers))
    session.finish = AsyncMock()
    return session


def _cloud(*results: object) -> MagicMock:
    """Return a TonieCloud class whose instances answer get_creative_tonies with results."""
    instance = MagicMock()
    instance.get_creative_tonies = AsyncMock(side_effect=list(results))
    return MagicMock(return_value=instance)


async def test_saves_the_login_when_it_works() -> None:
    """A working login with at least one tonie is saved."""
    session = _session(LOGIN)
    with patch.object(setup_flow, "TonieCloud", _cloud([MagicMock()])):
        await setup_flow.run_setup(session)

    session.finish.assert_awaited_once_with(LOGIN)


@pytest.mark.parametrize(
    ("error", "key"),
    [(TonieAuthError("wrong"), "login_failed"), (TonieCloudError("down"), "cloud_unreachable")],
)
async def test_asks_again_after_an_error(error: Exception, key: str) -> None:
    """A failed login shows the form again with the error."""
    session = _session({**LOGIN, CONF_PASSWORD: "wrong"}, LOGIN)
    with patch.object(setup_flow, "TonieCloud", _cloud(error, [MagicMock()])):
        await setup_flow.run_setup(session)

    second_form = session.form.await_args_list[1]
    assert second_form.kwargs["errors"]["base"].translation_key == key
    session.finish.assert_awaited_once_with(LOGIN)


async def test_aborts_without_creative_tonies() -> None:
    """An account without a Creative Tonie can not be set up."""
    session = _session(LOGIN)
    with (
        patch.object(setup_flow, "TonieCloud", _cloud([])),
        pytest.raises(AbortFlow) as raised,
    ):
        await setup_flow.run_setup(session)

    assert raised.value.reason == "no_tonies"
    session.finish.assert_not_awaited()
