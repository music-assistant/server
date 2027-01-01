"""Tests for the Spotify Connect setup flow (backend, soloist branch, players, reconfigure)."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
from music_assistant_models.enums import ConfigEntryType, FlowStepType, PlayerType

from music_assistant.helpers.config_entries import CONF_CONNECTED_PLAYERS
from music_assistant.models.setup_flow import SetupFlowContext, SetupFlowError, SetupSession
from music_assistant.providers.spotify_connect import (
    BACKEND_GO_LIBRESPOT,
    BACKEND_SOLOIST,
    CONF_API_KEY,
    CONF_BACKEND,
    CONF_SOLOIST_CONSENT,
)
from music_assistant.providers.spotify_connect import setup_flow as spotify_flow
from music_assistant.providers.spotify_connect.soloist import setup_steps
from music_assistant.providers.spotify_connect.soloist.runtime import UnsupportedPlatformError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant_models.setup_flow import SetupFlowStep

_VALID_API_KEY = "soloist-api-key-0123456789abcdef"

_SOLOIST_WITH_CONSENT: dict[str, Any] = {
    CONF_BACKEND: BACKEND_SOLOIST,
    CONF_SOLOIST_CONSENT: True,
}

_SOLOIST_SETUP_DATA = {
    CONF_BACKEND: BACKEND_SOLOIST,
    CONF_API_KEY: _VALID_API_KEY,
    CONF_SOLOIST_CONSENT: True,
}

_PLAYERS = [
    SimpleNamespace(player_id=player_id, name=name, type=PlayerType.PLAYER, session_only=False)
    for player_id, name in (("player_b", "Player B"), ("player_a", "Player A"))
]


@pytest.fixture(autouse=True)
def platform_check() -> Iterator[mock.Mock]:
    """Let Soloist run on the machine the tests run on, whatever its platform."""
    with mock.patch.object(setup_steps, "verify_platform_supported") as check:
        yield check


def _make_session(
    *,
    kind: str = "setup",
    setup_data: dict[str, Any] | None = None,
    values: dict[str, Any] | None = None,
    finish: Any | None = None,
    players: list[Any] | None = None,
) -> tuple[SetupSession, dict[str, Any]]:
    """Return a real setup session and the values collected by its finish handler."""
    mass = mock.Mock()
    # a server without other provider configs, so no Soloist key to take over
    mass.config.get.return_value = {}
    mass.players.all_players.return_value = players or []
    collected: dict[str, Any] = {}

    async def _default_finish(_session: SetupSession, submitted: dict[str, Any]) -> dict[str, str]:
        collected.update(submitted)
        return {"instance_id": "spotify_connect--test"}

    context = SetupFlowContext(
        kind="reconfigure" if kind == "reconfigure" else "setup",
        reason="user",
        domain="spotify_connect",
        instance_id="spotify_connect--test" if kind == "reconfigure" else None,
        setup_data=setup_data or {},
        values=values or {},
    )
    return SetupSession(mass, "flow-test", context, finish or _default_finish), collected


async def _start_flow(session: SetupSession) -> tuple[asyncio.Task[None], SetupFlowStep]:
    """Start the setup flow and wait for its first form step."""
    task = asyncio.create_task(spotify_flow.run_setup(session))
    return task, await _wait_for_form(session)


async def _wait_for_form(
    session: SetupSession, previous: SetupFlowStep | None = None
) -> SetupFlowStep:
    """Wait until a (new) form step is published and return it."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        step = session.current_step
        if step is not None and step.type == FlowStepType.FORM and step is not previous:
            return step
        await asyncio.sleep(0.01)
    raise AssertionError("form step not published")


async def _submit(session: SetupSession, values: dict[str, Any]) -> SetupFlowStep:
    """Submit form values (which must validate) and return the next published step."""
    previous = session.current_step
    assert previous is not None
    assert session.handle_submit(values) is None
    return await _wait_for_form(session, previous)


async def _wait_finished(session: SetupSession) -> None:
    """Wait for a setup session to finish."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if session.finished:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("setup flow did not finish")


async def _cancel(task: asyncio.Task[None]) -> None:
    """Cancel a still-running flow task."""
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _entry(step: SetupFlowStep, key: str) -> Any:
    """Return the form entry with the given key from a step."""
    return next(entry for entry in step.entries if entry.key == key)


async def test_new_setup_go_librespot_path() -> None:
    """The go-librespot branch finishes right after the backend choice."""
    session, collected = _make_session()
    task, step = await _start_flow(session)

    # the flow opens with the soloist step, which holds an expanded backend choice
    # defaulting to soloist
    assert step.step_id == "soloist_terms"
    assert [entry.key for entry in step.entries] == [CONF_BACKEND, CONF_SOLOIST_CONSENT]
    backend_entry = _entry(step, CONF_BACKEND)
    assert [option.value for option in backend_entry.options] == [
        BACKEND_SOLOIST,
        BACKEND_GO_LIBRESPOT,
    ]
    assert backend_entry.expanded_options is True
    assert backend_entry.default_value == BACKEND_SOLOIST
    assert backend_entry.value == BACKEND_SOLOIST
    # the download consent belongs to the soloist choice and is not given yet
    consent_entry = _entry(step, CONF_SOLOIST_CONSENT)
    assert consent_entry.depends_on == CONF_BACKEND
    assert consent_entry.depends_on_value == BACKEND_SOLOIST
    assert consent_entry.value is False

    session.handle_submit({CONF_BACKEND: BACKEND_GO_LIBRESPOT})
    await _wait_finished(session)
    await task

    assert collected == {CONF_BACKEND: BACKEND_GO_LIBRESPOT}


async def test_new_setup_soloist_path() -> None:
    """The soloist branch collects consent and the API key, then finishes."""
    session, collected = _make_session()
    task, step = await _start_flow(session)

    # going on without the consent blocks the branch: the step shows again with an error
    step = await _submit(session, {CONF_BACKEND: BACKEND_SOLOIST, CONF_SOLOIST_CONSENT: False})
    assert step.step_id == "soloist_terms"
    assert step.errors == {CONF_SOLOIST_CONSENT: "soloist_consent_required"}
    assert not session.finished

    # give consent this time
    step = await _submit(session, _SOLOIST_WITH_CONSENT)
    assert step.step_id == "soloist_api_key"
    key_entry = _entry(step, CONF_API_KEY)
    assert key_entry.type == ConfigEntryType.SECURE_STRING

    # an empty and a too-short key are both rejected
    step = await _submit(session, {CONF_API_KEY: ""})
    assert step.step_id == "soloist_api_key"
    assert step.errors == {CONF_API_KEY: "soloist_api_key_invalid"}
    step = await _submit(session, {CONF_API_KEY: "too-short"})
    assert step.step_id == "soloist_api_key"
    assert step.errors == {CONF_API_KEY: "soloist_api_key_invalid"}

    # a valid key finishes the flow
    session.handle_submit({CONF_API_KEY: _VALID_API_KEY})
    await _wait_finished(session)
    await task

    assert collected == {
        CONF_BACKEND: BACKEND_SOLOIST,
        CONF_SOLOIST_CONSENT: True,
        CONF_API_KEY: _VALID_API_KEY,
    }


async def test_new_setup_takes_over_a_soloist_key_set_up_elsewhere() -> None:
    """A key from another Soloist setup prefills the consent and skips the key step."""
    session, collected = _make_session()
    with mock.patch.object(spotify_flow, "find_reusable_api_key", return_value=_VALID_API_KEY):
        task, step = await _start_flow(session)
        assert _entry(step, CONF_SOLOIST_CONSENT).value is True
        session.handle_submit(_SOLOIST_WITH_CONSENT)
        await _wait_finished(session)
        await task

    assert collected == {
        CONF_BACKEND: BACKEND_SOLOIST,
        CONF_SOLOIST_CONSENT: True,
        CONF_API_KEY: _VALID_API_KEY,
    }


async def test_reconfigure_with_a_stored_key_takes_over_nothing() -> None:
    """A stored key keeps the key step, whatever other setups hold."""
    session, collected = _make_session(kind="reconfigure", setup_data=dict(_SOLOIST_SETUP_DATA))
    with mock.patch.object(
        spotify_flow, "find_reusable_api_key", return_value="other-key-0123456789"
    ) as find_key:
        task, _step = await _start_flow(session)
        step = await _submit(session, _SOLOIST_WITH_CONSENT)
        assert step.step_id == "soloist_api_key"
        session.handle_submit({CONF_API_KEY: ""})
        await _wait_finished(session)
        await task

    find_key.assert_not_called()
    assert collected[CONF_API_KEY] == _VALID_API_KEY


async def test_api_key_never_echoed_on_published_step() -> None:
    """The published API key step never carries a (typed) secret value."""
    session, _collected = _make_session()
    task, _step = await _start_flow(session)
    await _submit(session, _SOLOIST_WITH_CONSENT)

    # after a (failed) submit carrying the secret, the stored step is clean
    step = await _submit(session, {CONF_API_KEY: "too-short"})
    assert _entry(step, CONF_API_KEY).value is None

    await _cancel(task)


@pytest.mark.parametrize(
    ("kind", "stored", "advanced"),
    [
        ("setup", None, True),
        ("reconfigure", BACKEND_SOLOIST, True),
        ("reconfigure", BACKEND_GO_LIBRESPOT, False),
        # a setup predating the choice runs on go-librespot
        ("reconfigure", None, False),
    ],
)
async def test_the_backend_choice_is_advanced_unless_the_setup_is_on_go_librespot(
    kind: str, stored: str | None, advanced: bool
) -> None:
    """go-librespot is only offered without asking to a setup that already runs on it."""
    session, _collected = _make_session(
        kind=kind, setup_data={CONF_BACKEND: stored} if stored else None
    )
    task, step = await _start_flow(session)

    assert _entry(step, CONF_BACKEND).advanced is advanced

    await _cancel(task)


@pytest.mark.parametrize(
    ("kind", "stored", "advanced"),
    [
        ("setup", None, True),
        ("reconfigure", BACKEND_GO_LIBRESPOT, False),
    ],
)
async def test_the_backend_choice_after_soloist_without_consent(
    kind: str, stored: str | None, advanced: bool
) -> None:
    """Only a setup on go-librespot keeps the choice in sight when the consent is missing."""
    session, _collected = _make_session(
        kind=kind, setup_data={CONF_BACKEND: stored} if stored else None
    )
    task, _step = await _start_flow(session)
    step = await _submit(session, {CONF_BACKEND: BACKEND_SOLOIST, CONF_SOLOIST_CONSENT: False})

    assert step.errors == {CONF_SOLOIST_CONSENT: "soloist_consent_required"}
    assert _entry(step, CONF_BACKEND).value == BACKEND_SOLOIST
    assert _entry(step, CONF_BACKEND).advanced is advanced

    await _cancel(task)


async def test_reconfigure_without_a_stored_backend_preselects_go_librespot() -> None:
    """A setup predating the backend choice runs go-librespot, so a reconfigure keeps it there."""
    session, _collected = _make_session(kind="reconfigure")
    task, step = await _start_flow(session)

    assert _entry(step, CONF_BACKEND).value == BACKEND_GO_LIBRESPOT

    await _cancel(task)


async def test_reconfigure_preselects_current_backend() -> None:
    """Reconfiguring an existing soloist config preselects soloist, with its consent."""
    session, _collected = _make_session(kind="reconfigure", setup_data=dict(_SOLOIST_SETUP_DATA))
    task, step = await _start_flow(session)

    assert step.step_id == "soloist_terms"
    assert _entry(step, CONF_BACKEND).value == BACKEND_SOLOIST
    assert _entry(step, CONF_SOLOIST_CONSENT).value is True

    await _cancel(task)


async def test_reconfigure_soloist_keeps_stored_key_on_empty_input() -> None:
    """An existing API key survives the key step when the field is left empty."""
    session, collected = _make_session(kind="reconfigure", setup_data=dict(_SOLOIST_SETUP_DATA))
    task, _step = await _start_flow(session)
    step = await _submit(session, _SOLOIST_WITH_CONSENT)

    # with a stored key the field is optional and a hint label is shown
    assert step.step_id == "soloist_api_key"
    assert _entry(step, CONF_API_KEY).required is False
    assert any(entry.key == "soloist_api_key_hint" for entry in step.entries)
    session.handle_submit({CONF_API_KEY: ""})
    await _wait_finished(session)
    await task

    assert collected[CONF_API_KEY] == _VALID_API_KEY


async def test_switch_soloist_to_go_librespot_clears_secrets_on_finish() -> None:
    """Switching to go-librespot wipes the soloist secrets when finish succeeds."""
    session, collected = _make_session(kind="reconfigure", setup_data=dict(_SOLOIST_SETUP_DATA))
    task, _step = await _start_flow(session)

    session.handle_submit({CONF_BACKEND: BACKEND_GO_LIBRESPOT})
    await _wait_finished(session)
    await task

    assert collected[CONF_BACKEND] == BACKEND_GO_LIBRESPOT
    assert collected[CONF_API_KEY] == ""
    assert collected[CONF_SOLOIST_CONSENT] is False


async def test_cancel_before_finish_persists_nothing() -> None:
    """Cancelling the flow before finish leaves the stored soloist secrets alone."""
    session, collected = _make_session(kind="reconfigure", setup_data=dict(_SOLOIST_SETUP_DATA))
    task, _step = await _start_flow(session)

    await _cancel(task)

    # finish never ran, so nothing was persisted (the stored setup_data is untouched)
    assert collected == {}
    assert not session.finished


async def test_switch_go_librespot_to_soloist_collects_soloist_values() -> None:
    """Switching to soloist takes the consent and the API key, then finishes."""
    session, collected = _make_session(
        kind="reconfigure", setup_data={CONF_BACKEND: BACKEND_GO_LIBRESPOT}
    )
    task, _step = await _start_flow(session)
    step = await _submit(session, _SOLOIST_WITH_CONSENT)
    assert step.step_id == "soloist_api_key"
    session.handle_submit({CONF_API_KEY: _VALID_API_KEY})
    await _wait_finished(session)
    await task

    assert collected == {
        CONF_BACKEND: BACKEND_SOLOIST,
        CONF_SOLOIST_CONSENT: True,
        CONF_API_KEY: _VALID_API_KEY,
    }


async def test_finish_failure_returns_to_backend_choice() -> None:
    """A failed finish re-renders the backend choice with the error; a retry succeeds."""
    collected: dict[str, Any] = {}
    failures = iter([True, False])

    async def finish(_session: SetupSession, submitted: dict[str, Any]) -> dict[str, str]:
        if next(failures):
            raise SetupFlowError("boom")
        collected.update(submitted)
        return {"instance_id": "spotify_connect--test"}

    session, _unused = _make_session(finish=finish)
    task, _step = await _start_flow(session)

    step = await _submit(session, {CONF_BACKEND: BACKEND_GO_LIBRESPOT})
    assert step.step_id == "soloist_terms"
    assert step.errors == {"base": "boom"}
    # the picked go-librespot stays on the form without asking for the advanced settings
    assert _entry(step, CONF_BACKEND).advanced is False

    session.handle_submit({CONF_BACKEND: BACKEND_GO_LIBRESPOT})
    await _wait_finished(session)
    await task

    assert collected == {CONF_BACKEND: BACKEND_GO_LIBRESPOT}


async def test_finish_failure_on_soloist_keeps_the_consent() -> None:
    """A failed finish on soloist shows the soloist step again with the consent given."""
    failures = iter([True, False])

    async def finish(_session: SetupSession, _submitted: dict[str, Any]) -> dict[str, str]:
        if next(failures):
            raise SetupFlowError("boom")
        return {"instance_id": "spotify_connect--test"}

    session, _unused = _make_session(finish=finish)
    task, _step = await _start_flow(session)
    await _submit(session, _SOLOIST_WITH_CONSENT)

    step = await _submit(session, {CONF_API_KEY: _VALID_API_KEY})
    assert step.step_id == "soloist_terms"
    assert step.errors == {"base": "boom"}
    assert _entry(step, CONF_BACKEND).value == BACKEND_SOLOIST
    assert _entry(step, CONF_SOLOIST_CONSENT).value is True

    await _cancel(task)


async def test_unsupported_platform_offers_go_librespot(platform_check: mock.Mock) -> None:
    """Where soloist cannot run the step says so, before and after soloist is picked."""
    platform_check.side_effect = UnsupportedPlatformError("unsupported")
    session, _collected = _make_session()
    task, step = await _start_flow(session)

    for pick_soloist_anyway in (True, False):
        assert step.step_id == "soloist_terms"
        assert step.errors == {"base": "soloist_unsupported_platform"}
        assert _entry(step, CONF_BACKEND).value == BACKEND_GO_LIBRESPOT
        # the way out is on the form without asking for the advanced settings
        assert _entry(step, CONF_BACKEND).advanced is False
        if pick_soloist_anyway:
            step = await _submit(session, _SOLOIST_WITH_CONSENT)
    # what was filled in stays on the form
    assert _entry(step, CONF_SOLOIST_CONSENT).value is True

    await _cancel(task)


async def test_new_setup_asks_for_players_and_stores_them_as_options() -> None:
    """Adding the plugin ends with the players step; the pick is stored as the option."""
    session, collected = _make_session(players=_PLAYERS)
    task, _step = await _start_flow(session)

    step = await _submit(session, {CONF_BACKEND: BACKEND_GO_LIBRESPOT})
    assert step.step_id == "players"
    assert step.last_step is True
    players_entry = _entry(step, CONF_CONNECTED_PLAYERS)
    assert [option.value for option in players_entry.options] == ["player_a", "player_b"]
    assert players_entry.value == []

    session.handle_submit({CONF_CONNECTED_PLAYERS: ["player_b"]})
    await _wait_finished(session)
    await task

    assert collected == {CONF_BACKEND: BACKEND_GO_LIBRESPOT}
    assert session.finish_options == {CONF_CONNECTED_PLAYERS: ["player_b"]}


async def test_new_setup_soloist_path_ends_with_players_step() -> None:
    """On the soloist branch the players step follows the API key step."""
    session, collected = _make_session(players=_PLAYERS)
    task, _step = await _start_flow(session)
    await _submit(session, _SOLOIST_WITH_CONSENT)
    step = await _submit(session, {CONF_API_KEY: _VALID_API_KEY})
    assert step.step_id == "players"

    session.handle_submit({CONF_CONNECTED_PLAYERS: ["player_a", "player_b"]})
    await _wait_finished(session)
    await task

    assert collected[CONF_API_KEY] == _VALID_API_KEY
    assert session.finish_options == {CONF_CONNECTED_PLAYERS: ["player_a", "player_b"]}


async def test_new_setup_without_players_skips_players_step() -> None:
    """Without a player to pick the flow finishes right after the backend choice."""
    session, collected = _make_session()
    task, _step = await _start_flow(session)

    session.handle_submit({CONF_BACKEND: BACKEND_GO_LIBRESPOT})
    await _wait_finished(session)
    await task

    assert collected == {CONF_BACKEND: BACKEND_GO_LIBRESPOT}
    assert session.finish_options == {CONF_CONNECTED_PLAYERS: []}


async def test_reconfigure_does_not_ask_for_players() -> None:
    """Changing the engine never shows the players step nor touches the connected players."""
    session, collected = _make_session(
        kind="reconfigure",
        setup_data={CONF_BACKEND: BACKEND_GO_LIBRESPOT},
        values={CONF_CONNECTED_PLAYERS: ["player_a"]},
        players=_PLAYERS,
    )
    task, _step = await _start_flow(session)

    session.handle_submit({CONF_BACKEND: BACKEND_GO_LIBRESPOT})
    await _wait_finished(session)
    await task

    assert collected == {CONF_BACKEND: BACKEND_GO_LIBRESPOT}
    assert session.finish_options == {}


async def test_finish_failure_shows_picked_players_again() -> None:
    """After a failed finish the retry shows the players step with the earlier pick."""
    failures = iter([True, False])

    async def finish(_session: SetupSession, _submitted: dict[str, Any]) -> dict[str, str]:
        if next(failures):
            raise SetupFlowError("boom")
        return {"instance_id": "spotify_connect--test"}

    session, _unused = _make_session(finish=finish, players=_PLAYERS)
    task, _step = await _start_flow(session)

    await _submit(session, {CONF_BACKEND: BACKEND_GO_LIBRESPOT})
    step = await _submit(session, {CONF_CONNECTED_PLAYERS: ["player_a"]})
    assert step.step_id == "soloist_terms"
    assert step.errors == {"base": "boom"}

    step = await _submit(session, {CONF_BACKEND: BACKEND_GO_LIBRESPOT})
    assert step.step_id == "players"
    assert _entry(step, CONF_CONNECTED_PLAYERS).value == ["player_a"]

    session.handle_submit({CONF_CONNECTED_PLAYERS: ["player_a"]})
    await _wait_finished(session)
    await task

    assert session.finish_options == {CONF_CONNECTED_PLAYERS: ["player_a"]}
