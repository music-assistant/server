"""
Tests for the Spotify setup flow's Soloist playback branch.

The soloist branch collects download consent, the user's personal API key and a
paired session, and must recover gracefully from refusals, unsupported
platforms, partial key pastes and pairing timeouts — every failure loops back
to a form instead of aborting the already-authorized flow. The pairing helper
itself is covered as well.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.errors import LoginFailed

from music_assistant.models.setup_flow import StepExpiredError
from music_assistant.providers.spotify import helpers as spotify_helpers
from music_assistant.providers.spotify import setup_flow
from music_assistant.providers.spotify.constants import (
    BACKEND_LIBRESPOT,
    BACKEND_SOLOIST,
    CONF_LIBRESPOT_CREDENTIALS,
    CONF_PLAYBACK_BACKEND,
    CONF_SOLOIST_API_KEY,
    CONF_SOLOIST_CONSENT,
    CONF_SOLOIST_SESSION_DIR,
    SOLOIST_DATA_DIR_NAME,
)
from music_assistant.providers.spotify.helpers import (
    pair_soloist_session,
    soloist_session_account,
)
from music_assistant.providers.spotify_connect.soloist import (
    UnsupportedPlatformError,
    setup_steps,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

_SOLOIST_WITH_CONSENT = {CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST, CONF_SOLOIST_CONSENT: True}


async def test_soloist_branch_collects_consent_key_and_pairing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The soloist branch stores consent, API key and the flow-private session dir."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    paired_dirs = _record_pairing(monkeypatch)
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            {CONF_SOLOIST_API_KEY: "k" * 20},
        ],
    )
    setup_data: dict[str, Any] = {}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    assert setup_data[CONF_PLAYBACK_BACKEND] == BACKEND_SOLOIST
    assert setup_data[CONF_SOLOIST_CONSENT] is True
    assert setup_data[CONF_SOLOIST_API_KEY] == "k" * 20
    assert setup_data[CONF_SOLOIST_SESSION_DIR] == "spotify/pairing/flow1"
    # a leftover librespot credential is of no further use
    assert setup_data[CONF_LIBRESPOT_CREDENTIALS] is None
    assert paired_dirs == [tmp_path / "spotify" / "pairing" / "flow1"]
    assert _step_ids(session) == ["soloist_terms", "soloist_api_key"]


async def test_soloist_without_consent_stays_on_the_soloist_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Going on with soloist without the download consent re-shows the step with an error."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    monkeypatch.setattr(setup_flow, "_authorize_playback", AsyncMock(return_value="creds"))
    session = _make_session(
        tmp_path,
        [
            {CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST, CONF_SOLOIST_CONSENT: False},
            {CONF_PLAYBACK_BACKEND: BACKEND_LIBRESPOT, CONF_SOLOIST_CONSENT: False},
        ],
    )
    setup_data: dict[str, Any] = {}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    assert _step_ids(session) == ["soloist_terms", "soloist_terms"]
    retry_call = session.form.await_args_list[1]
    assert retry_call.kwargs["errors"] == {CONF_SOLOIST_CONSENT: "soloist_consent_required"}
    assert setup_data[CONF_PLAYBACK_BACKEND] == BACKEND_LIBRESPOT
    assert setup_data[CONF_LIBRESPOT_CREDENTIALS] == "creds"
    # switching away from soloist wipes its secrets
    assert setup_data[CONF_SOLOIST_API_KEY] is None
    assert setup_data[CONF_SOLOIST_CONSENT] is False
    assert setup_data[CONF_SOLOIST_SESSION_DIR] is None


async def test_unsupported_platform_falls_back_to_librespot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where soloist cannot run the step says so, before and after soloist is picked."""
    monkeypatch.setattr(
        setup_steps,
        "verify_platform_supported",
        MagicMock(side_effect=UnsupportedPlatformError("x")),
    )
    monkeypatch.setattr(setup_flow, "_authorize_playback", AsyncMock(return_value="creds"))
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            {CONF_PLAYBACK_BACKEND: BACKEND_LIBRESPOT},
        ],
    )
    setup_data: dict[str, Any] = {}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    assert _step_ids(session) == ["soloist_terms", "soloist_terms"]
    for call in session.form.await_args_list:
        assert call.kwargs["errors"] == {"base": "soloist_unsupported_platform"}
        # the way out is on the form without asking for the advanced settings
        backend_entry = call.args[0][0]
        assert backend_entry.value == BACKEND_LIBRESPOT
        assert backend_entry.advanced is False
    # what was filled in stays on the form
    assert session.form.await_args_list[1].args[0][1].value is True
    assert setup_data[CONF_PLAYBACK_BACKEND] == BACKEND_LIBRESPOT


async def test_short_api_key_is_rejected_and_reasked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partial API key paste re-shows the key form until a plausible key is entered."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    _record_pairing(monkeypatch)
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            {CONF_SOLOIST_API_KEY: "short"},
            {CONF_SOLOIST_API_KEY: "k" * 20},
        ],
    )
    setup_data: dict[str, Any] = {}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    api_key_calls = [
        call for call in session.form.await_args_list if call.kwargs["step_id"] == "soloist_api_key"
    ]
    assert len(api_key_calls) == 2
    assert api_key_calls[0].kwargs["errors"] is None
    assert api_key_calls[1].kwargs["errors"] == {CONF_SOLOIST_API_KEY: "soloist_api_key_invalid"}
    assert setup_data[CONF_SOLOIST_API_KEY] == "k" * 20


async def test_pairing_timeout_reshows_the_key_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pairing step that expires re-shows the key form; a retry can then complete."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    paired_dirs = _record_pairing(monkeypatch)
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            {CONF_SOLOIST_API_KEY: "k" * 20},
            # the stored key is kept on the retry by leaving the field empty
            {},
        ],
    )
    attempts = {"count": 0}

    async def _expire_first(awaitable: Any, **_kwargs: Any) -> Any:
        attempts["count"] += 1
        if attempts["count"] == 1:
            # never awaited: drop the pairing coroutine without a warning
            awaitable.close()
            raise StepExpiredError
        return await awaitable

    session.progress_until = AsyncMock(side_effect=_expire_first)
    setup_data: dict[str, Any] = {}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    api_key_calls = [
        call for call in session.form.await_args_list if call.kwargs["step_id"] == "soloist_api_key"
    ]
    assert len(api_key_calls) == 2
    assert api_key_calls[1].kwargs["errors"] == {"base": "soloist_pairing_not_completed"}
    assert setup_data[CONF_SOLOIST_SESSION_DIR] == "spotify/pairing/flow1"
    # only the successful retry ran the pairing
    assert len(paired_dirs) == 1


async def test_reconfigure_keeps_the_existing_paired_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Declining a re-pair keeps the existing session and skips the pairing step."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    paired_dirs = _record_pairing(monkeypatch)
    canonical = tmp_path / "spotify" / "spotify--test" / SOLOIST_DATA_DIR_NAME
    (canonical / "settings" / "Users" / "spotify-user-user").mkdir(parents=True)
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            {setup_flow.CONF_SOLOIST_REPAIR: False},
            # keep the stored API key
            {},
        ],
    )
    session.context.instance_id = "spotify--test"
    setup_data: dict[str, Any] = {
        CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST,
        CONF_SOLOIST_CONSENT: True,
        CONF_SOLOIST_API_KEY: "k" * 20,
    }
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    assert _step_ids(session) == ["soloist_terms", "soloist_repair", "soloist_api_key"]
    assert paired_dirs == []
    # the kept session stays where it is; no freshly paired dir is left to adopt
    assert setup_data[CONF_SOLOIST_SESSION_DIR] is None
    assert setup_data[CONF_SOLOIST_API_KEY] == "k" * 20


async def test_a_key_set_up_elsewhere_prefills_consent_and_skips_the_key_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key from another Soloist setup is taken over with its consent; pairing still runs."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    monkeypatch.setattr(setup_flow, "find_reusable_api_key", MagicMock(return_value="r" * 20))
    paired_keys = _record_pairing_keys(monkeypatch)
    session = _make_session(tmp_path, [_SOLOIST_WITH_CONSENT])
    setup_data: dict[str, Any] = {}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    assert _step_ids(session) == ["soloist_terms"]
    assert _consent_entry(session).value is True
    assert paired_keys == ["r" * 20]
    assert setup_data[CONF_SOLOIST_API_KEY] == "r" * 20
    assert setup_data[CONF_SOLOIST_CONSENT] is True
    assert setup_data[CONF_SOLOIST_SESSION_DIR] == "spotify/pairing/flow1"


async def test_a_taken_over_key_is_asked_again_when_pairing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed pairing with a taken-over key re-shows the key step, which keeps it."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    monkeypatch.setattr(setup_flow, "find_reusable_api_key", MagicMock(return_value="r" * 20))
    paired_keys = _record_pairing_keys(monkeypatch, fail_first=True)
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            # keep the taken-over key by leaving the field empty
            {},
        ],
    )
    setup_data: dict[str, Any] = {}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    assert _step_ids(session) == ["soloist_terms", "soloist_api_key"]
    key_call = session.form.await_args_list[1]
    assert key_call.kwargs["errors"] == {"base": "soloist_pairing_failed"}
    assert paired_keys == ["r" * 20, "r" * 20]
    assert setup_data[CONF_SOLOIST_API_KEY] == "r" * 20


async def test_a_stored_key_takes_over_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reconfigure with a stored key asks for the key, whatever other setups hold."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    find_key = MagicMock(return_value="r" * 20)
    monkeypatch.setattr(setup_flow, "find_reusable_api_key", find_key)
    _record_pairing(monkeypatch)
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            {},
        ],
    )
    session.context.kind = "reconfigure"
    setup_data: dict[str, Any] = {
        CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST,
        CONF_SOLOIST_CONSENT: True,
        CONF_SOLOIST_API_KEY: "k" * 20,
    }
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    assert _step_ids(session) == ["soloist_terms", "soloist_api_key"]
    find_key.assert_not_called()
    assert setup_data[CONF_SOLOIST_API_KEY] == "k" * 20


def test_the_paired_account_is_read_from_the_session(tmp_path: Path) -> None:
    """The engine records the paired account as its per-user state directory."""
    data_dir = tmp_path / "soloist-data"
    assert soloist_session_account(data_dir) is None
    users = data_dir / "settings" / "Users"
    users.mkdir(parents=True)
    (users / "marcelveldt3-user").mkdir()
    assert soloist_session_account(data_dir) == "marcelveldt3"
    # state for more than one account cannot say which one paired
    (users / "someoneelse-user").mkdir()
    assert soloist_session_account(data_dir) is None


def test_unrelated_directories_are_not_read_as_an_account(tmp_path: Path) -> None:
    """Only the engine's per-user state dirs count."""
    users = tmp_path / "soloist-data" / "settings" / "Users"
    users.mkdir(parents=True)
    (users / "scratch").mkdir()
    assert soloist_session_account(tmp_path / "soloist-data") is None


async def test_pairing_from_another_account_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pairing from a Spotify app signed in as someone else is refused and re-asked."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    paired_dirs = _record_pairing(monkeypatch, account="someoneelse")
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            {CONF_SOLOIST_API_KEY: "k" * 20},
            # the second attempt pairs with the right account
            {CONF_SOLOIST_API_KEY: "k" * 20},
        ],
    )
    setup_data: dict[str, Any] = {}

    async def _second_attempt_is_correct(_mass: Any, _key: str, data_dir: Path) -> None:
        account = "someoneelse" if len(paired_dirs) == 0 else "spotify-user"
        paired_dirs.append(data_dir)
        users = data_dir / "settings" / "Users" / f"{account}-user"
        users.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(setup_flow, "pair_soloist_session", _second_attempt_is_correct)
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    assert setup_data[CONF_PLAYBACK_BACKEND] == BACKEND_SOLOIST
    # the key step was shown again, with the mismatch reported
    assert _step_ids(session).count("soloist_api_key") == 2
    errors = session.form.await_args_list[-1].kwargs["errors"]
    assert errors == {"base": "soloist_account_mismatch"}


async def test_a_matching_pairing_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pairing from the same account completes on the first attempt."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    _record_pairing(monkeypatch, account="spotify-user")
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            {CONF_SOLOIST_API_KEY: "k" * 20},
        ],
    )
    setup_data: dict[str, Any] = {}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    assert _step_ids(session).count("soloist_api_key") == 1
    assert setup_data[CONF_SOLOIST_SESSION_DIR] == "spotify/pairing/flow1"


async def test_an_unknown_account_never_blocks_pairing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sign-in whose account could not be read must not turn a good pairing away."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    _record_pairing(monkeypatch, account="someoneelse")
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            {CONF_SOLOIST_API_KEY: "k" * 20},
        ],
    )
    await setup_flow._setup_playback(session, {}, None)
    assert _step_ids(session).count("soloist_api_key") == 1


async def test_a_kept_session_on_another_account_forces_a_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keeping a pairing that belongs to another account is not offered: it is redone."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    _record_pairing(monkeypatch, account="spotify-user")
    stored = tmp_path / "spotify" / "spotify--test" / SOLOIST_DATA_DIR_NAME / "settings" / "Users"
    (stored / "someoneelse-user").mkdir(parents=True)
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            {setup_flow.CONF_SOLOIST_REPAIR: False},
            {CONF_SOLOIST_API_KEY: "k" * 20},
            {CONF_SOLOIST_API_KEY: "k" * 20},
        ],
    )
    session.context.instance_id = "spotify--test"
    setup_data: dict[str, Any] = {CONF_SOLOIST_API_KEY: "k" * 20}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    # the kept pairing was refused, so a fresh one was made instead
    assert setup_data[CONF_SOLOIST_SESSION_DIR] == "spotify/pairing/flow1"


async def test_a_fresh_setup_preselects_soloist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh install lands on soloist, the engine that serves every account."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    session = _make_session(tmp_path, [{CONF_PLAYBACK_BACKEND: BACKEND_LIBRESPOT}])
    monkeypatch.setattr(setup_flow, "_authorize_playback", AsyncMock(return_value="creds"))
    await setup_flow._setup_playback(session, {}, "spotify-user")
    entries = session.form.await_args_list[0].args[0]
    assert entries[0].value == BACKEND_SOLOIST


async def test_a_reconfigure_without_a_stored_choice_preselects_librespot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An instance predating the backend choice runs librespot, so a reconfigure keeps it there."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    session = _make_session(tmp_path, [{CONF_PLAYBACK_BACKEND: BACKEND_LIBRESPOT}])
    session.context.kind = "reconfigure"
    monkeypatch.setattr(setup_flow, "_authorize_playback", AsyncMock(return_value="creds"))
    await setup_flow._setup_playback(session, {}, "spotify-user")
    entries = session.form.await_args_list[0].args[0]
    assert entries[0].value == BACKEND_LIBRESPOT


@pytest.mark.parametrize(
    ("kind", "stored", "advanced"),
    [
        ("setup", None, True),
        ("reconfigure", BACKEND_SOLOIST, True),
        ("reconfigure", BACKEND_LIBRESPOT, False),
        # an instance predating the choice runs librespot
        ("reconfigure", None, False),
    ],
)
async def test_the_backend_choice_is_advanced_unless_the_setup_is_on_librespot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    stored: str | None,
    advanced: bool,
) -> None:
    """Librespot is only offered without asking to a setup that already runs on it."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    monkeypatch.setattr(setup_flow, "_authorize_playback", AsyncMock(return_value="creds"))
    session = _make_session(tmp_path, [{CONF_PLAYBACK_BACKEND: BACKEND_LIBRESPOT}])
    session.context.kind = kind
    setup_data = {CONF_PLAYBACK_BACKEND: stored} if stored else {}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    entries = session.form.await_args_list[0].args[0]
    assert entries[0].advanced is advanced


@pytest.mark.parametrize(
    ("kind", "stored", "advanced"),
    [
        ("setup", None, True),
        ("reconfigure", BACKEND_LIBRESPOT, False),
    ],
)
async def test_the_backend_choice_after_soloist_without_consent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    stored: str | None,
    advanced: bool,
) -> None:
    """Only a setup on librespot keeps the choice in sight when the consent is missing."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    monkeypatch.setattr(setup_flow, "_authorize_playback", AsyncMock(return_value="creds"))
    session = _make_session(
        tmp_path,
        [
            {CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST, CONF_SOLOIST_CONSENT: False},
            {CONF_PLAYBACK_BACKEND: BACKEND_LIBRESPOT},
        ],
    )
    session.context.kind = kind
    setup_data = {CONF_PLAYBACK_BACKEND: stored} if stored else {}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    retry_call = session.form.await_args_list[1]
    assert retry_call.kwargs["errors"] == {CONF_SOLOIST_CONSENT: "soloist_consent_required"}
    retry_entry = retry_call.args[0][0]
    assert retry_entry.value == BACKEND_SOLOIST
    assert retry_entry.advanced is advanced


async def test_backend_choice_uses_expanded_options_for_card_rendering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The backend choice shows options as expanded cards with descriptions.

    Its ConfigEntry uses expanded_options=True for visual grouping,
    preselects the stored choice or soloist by default.
    """
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    session = _make_session(tmp_path, [{CONF_PLAYBACK_BACKEND: BACKEND_LIBRESPOT}])
    monkeypatch.setattr(setup_flow, "_authorize_playback", AsyncMock(return_value="creds"))
    await setup_flow._setup_playback(session, {}, "spotify-user")
    entries = session.form.await_args_list[0].args[0]
    assert [entry.key for entry in entries] == [CONF_PLAYBACK_BACKEND, CONF_SOLOIST_CONSENT]
    entry = entries[0]
    assert entry.expanded_options is True
    assert [opt.value for opt in entry.options] == [BACKEND_SOLOIST, BACKEND_LIBRESPOT]
    assert entry.default_value == BACKEND_SOLOIST


async def test_the_consent_belongs_to_the_soloist_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The download consent can only be given while soloist is the picked backend."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    session = _make_session(tmp_path, [{CONF_PLAYBACK_BACKEND: BACKEND_LIBRESPOT}])
    monkeypatch.setattr(setup_flow, "_authorize_playback", AsyncMock(return_value="creds"))
    await setup_flow._setup_playback(session, {}, "spotify-user")
    consent_entry = _consent_entry(session)
    assert consent_entry.depends_on == CONF_PLAYBACK_BACKEND
    assert consent_entry.depends_on_value == BACKEND_SOLOIST
    # a new setup has given no consent yet
    assert consent_entry.value is False


async def test_a_consent_given_earlier_is_prefilled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reconfigure shows the consent the setup already holds."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    session = _make_session(tmp_path, [{CONF_PLAYBACK_BACKEND: BACKEND_LIBRESPOT}])
    session.context.kind = "reconfigure"
    monkeypatch.setattr(setup_flow, "_authorize_playback", AsyncMock(return_value="creds"))
    setup_data = {CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST, CONF_SOLOIST_CONSENT: True}
    await setup_flow._setup_playback(session, setup_data, "spotify-user")
    assert _consent_entry(session).value is True


async def test_a_stored_choice_is_preselected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reconfigure preselects whatever this instance already uses."""
    monkeypatch.setattr(setup_steps, "verify_platform_supported", MagicMock())
    _record_pairing(monkeypatch)
    session = _make_session(
        tmp_path,
        [
            _SOLOIST_WITH_CONSENT,
            {CONF_SOLOIST_API_KEY: "k" * 20},
        ],
    )
    session.context.kind = "reconfigure"
    await setup_flow._setup_playback(
        session, {CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST}, "spotify-user"
    )
    entries = session.form.await_args_list[0].args[0]
    assert entries[0].value == BACKEND_SOLOIST


async def test_pairing_captures_its_output_and_redacts_the_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The pairing daemon's output is captured, not inherited, and never carries the key."""
    api_key = "k" * 20
    spawns: list[tuple[list[str], dict[str, Any]]] = []
    _install_fake_soloist(
        monkeypatch,
        0,
        on_wait=lambda: _store_session(tmp_path / "data"),
        spawns=spawns,
        output_lines=(f"starting with --api-key {api_key}",),
    )
    (tmp_path / "data").mkdir()
    with caplog.at_level(logging.DEBUG):
        await pair_soloist_session(MagicMock(), api_key, tmp_path / "data")
    args, kwargs = spawns[0]
    assert args[args.index("--integrator-name") + 1] == "music-assistant"
    # an unset stdout is inherited, which would put the argv on the server console
    assert kwargs["stdout"] is True
    assert kwargs["stderr"] == asyncio.subprocess.STDOUT
    assert api_key not in caplog.text
    assert "<redacted>" in caplog.text


async def test_pairing_failure_exit_code_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A nonzero pairing exit code surfaces as a login failure."""
    _install_fake_soloist(monkeypatch, returncode=1)
    with pytest.raises(LoginFailed, match="exit code 1"):
        await pair_soloist_session(MagicMock(), "k" * 20, tmp_path / "pairdir")


async def test_pairing_without_a_stored_session_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit code 0 without a stored session still fails: pairing never completed."""
    _install_fake_soloist(monkeypatch, returncode=0)
    with pytest.raises(LoginFailed, match="did not store"):
        await pair_soloist_session(MagicMock(), "k" * 20, tmp_path / "pairdir")


async def test_pairing_success_stores_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pairing run that stores a session completes without error."""
    data_dir = tmp_path / "pairdir"
    _install_fake_soloist(monkeypatch, returncode=0, on_wait=lambda: _store_session(data_dir))
    await pair_soloist_session(MagicMock(), "k" * 20, data_dir)
    assert (data_dir / "settings" / "Users" / "spotify-user-user").is_dir()


async def test_a_pairing_that_stored_no_account_is_not_mistaken_for_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run leaving only what every spawn leaves behind never paired: it must not be adopted."""
    data_dir = tmp_path / "pairdir"

    def _leave_spawn_debris() -> None:
        (data_dir / "settings").mkdir(parents=True)
        (data_dir / "settings" / "prefs").write_text("audio.normalize_v2=false\n", encoding="utf-8")
        (data_dir / "soloist.pid").write_text("42", encoding="utf-8")

    _install_fake_soloist(monkeypatch, returncode=0, on_wait=_leave_spawn_debris)
    with pytest.raises(LoginFailed, match="did not store"):
        await pair_soloist_session(MagicMock(), "k" * 20, data_dir)


def _store_session(data_dir: Path, account: str = "spotify-user") -> None:
    """Write a paired session the way the engine records it."""
    (data_dir / "settings" / "Users" / f"{account}-user").mkdir(parents=True, exist_ok=True)


async def _run_awaitable(awaitable: Any, **_kwargs: Any) -> Any:
    """Stand in for session.progress_until, which awaits the work it displays progress for."""
    return await awaitable


def _make_session(tmp_path: Path, form_answers: list[dict[str, Any]]) -> MagicMock:
    """Return a setup-session mock answering its forms from the given sequence."""
    session = MagicMock()
    session.form = AsyncMock(side_effect=form_answers)
    session.progress_until = AsyncMock(side_effect=_run_awaitable)
    session.mass.storage_path = str(tmp_path)
    session.context.kind = "setup"
    session.context.instance_id = None
    session.flow_id = "flow1"
    return session


def _step_ids(session: MagicMock) -> list[str]:
    """Return the step ids of every form shown, in order."""
    return [call.kwargs["step_id"] for call in session.form.await_args_list]


def _consent_entry(session: MagicMock) -> Any:
    """Return the download consent entry of the first form shown."""
    entries = session.form.await_args_list[0].args[0]
    return next(entry for entry in entries if entry.key == CONF_SOLOIST_CONSENT)


def _record_pairing(monkeypatch: pytest.MonkeyPatch, account: str | None = None) -> list[Path]:
    """
    Replace pair_soloist_session with a recording no-op, returning the recorded dirs.

    :param account: The Spotify username the fake pairing lands on, written the
        way the engine records it. None leaves the account unreadable.
    """
    paired_dirs: list[Path] = []

    async def _fake_pair(_mass: Any, _api_key: str, data_dir: Path) -> None:
        paired_dirs.append(data_dir)
        if account is not None:
            (data_dir / "settings" / "Users" / f"{account}-user").mkdir(parents=True)

    monkeypatch.setattr(setup_flow, "pair_soloist_session", _fake_pair)
    return paired_dirs


def _record_pairing_keys(monkeypatch: pytest.MonkeyPatch, fail_first: bool = False) -> list[str]:
    """
    Replace pair_soloist_session with a fake that records the API key of every attempt.

    :param fail_first: Let the first attempt fail the way a rejected key does.
    """
    paired_keys: list[str] = []

    async def _fake_pair(_mass: Any, api_key: str, _data_dir: Path) -> None:
        paired_keys.append(api_key)
        if fail_first and len(paired_keys) == 1:
            raise LoginFailed("rejected")

    monkeypatch.setattr(setup_flow, "pair_soloist_session", _fake_pair)
    return paired_keys


def _install_fake_soloist(
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    on_wait: Callable[[], object] | None = None,
    spawns: list[tuple[list[str], dict[str, Any]]] | None = None,
    output_lines: tuple[str, ...] = (),
) -> None:
    """
    Replace the binary manager and pairing process in helpers with canned fakes.

    :param spawns: Collects the (argv, kwargs) of every spawn, for assertions.
    :param output_lines: Lines the fake daemon writes to its stdout.
    """
    recorded = spawns if spawns is not None else []
    manager = MagicMock()
    manager.ensure_fresh = AsyncMock(return_value=Path("/fake/soloist"))
    monkeypatch.setattr(spotify_helpers, "SoloistBinaryManager", MagicMock(return_value=manager))

    class _FakePairProcess:
        """AsyncProcess stand-in for the soloist --pair run."""

        def __init__(self, args: list[str], **kwargs: Any) -> None:
            recorded.append((args, kwargs))

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def iter_stdout(self) -> AsyncGenerator[str]:
            # the daemon echoes its own argv, api key included
            for line in output_lines:
                yield line

        async def wait(self) -> int:
            if on_wait is not None:
                on_wait()
            return returncode

    monkeypatch.setattr(spotify_helpers, "AsyncProcess", _FakePairProcess)


@pytest.mark.parametrize(
    ("stored", "account_id", "differs"),
    [
        # the engine records the canonical (lowercased) signed-in id
        ("u1", "u1", False),
        ("u2", "u1", True),
        # non-ASCII usernames come back percent-encoded; still the same account
        ("us%C3%A9rnam%C3%A9", "usérnamé", False),
        # and a percent-encoded name that decodes to someone else is still spotted
        ("s%C3%B6meone_else", "usérnamé", True),
        # nothing stored, or no signed-in id: never block the setup
        (None, "u1", False),
        ("u1", None, False),
    ],
)
async def test_paired_account_comparison(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stored: str | None,
    account_id: str | None,
    differs: bool,
) -> None:
    """A soloist session paired by another Spotify account is spotted, and only that."""
    monkeypatch.setattr(setup_flow, "soloist_session_account", MagicMock(return_value=stored))

    assert await setup_flow._paired_account_differs(tmp_path, account_id) is differs
