"""Tests for setting up the ListenBrainz provider and for a user token that is rejected."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import ClientConnectionError
from music_assistant_models.enums import ConfigEntryType, ExternalID
from music_assistant_models.errors import (
    InvalidToken,
    LoginFailed,
    RetriesExhausted,
    SetupFailedError,
)
from music_assistant_models.media_items import Artist

from music_assistant.constants import CONF_PROVIDERS
from music_assistant.models.setup_flow import SetupFlowError
from music_assistant.providers.listenbrainz.client import ListenBrainzClient
from music_assistant.providers.listenbrainz.provider import CONF_USER_TOKEN
from music_assistant.providers.listenbrainz.setup_flow import run_setup

from .helpers import (
    RADIOHEAD_MBID,
    USER_TOKEN,
    answer_listenbrainz,
    loaded_provider,
    own_throttler,
    unloaded_provider,
)

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


def _artist(provider: str = "library") -> Artist:
    return Artist(
        item_id="1",
        provider=provider,
        name="Radiohead",
        external_ids={(ExternalID.MB_ARTIST, RADIOHEAD_MBID)},
        provider_mappings=set(),
    )


@pytest.fixture(name="mass")
def mass_fixture(mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> MusicAssistant:
    """Return an instance on which the setup flow stored a user token."""
    monkeypatch.setattr(ListenBrainzClient, "throttler", own_throttler())
    mass_minimal.config.set(
        f"{CONF_PROVIDERS}/listenbrainz/setup_data",
        {CONF_USER_TOKEN: mass_minimal.config.encrypt_string(USER_TOKEN)},
    )
    return mass_minimal


async def test_stored_token_is_checked_when_the_provider_loads(mass: MusicAssistant) -> None:
    """The provider loads with the token the user entered, once ListenBrainz accepts it."""
    get = answer_listenbrainz(mass, body={"valid": True})

    await unloaded_provider(mass).handle_async_init()

    assert get.call_args.kwargs["headers"]["Authorization"] == f"Token {USER_TOKEN}"


async def test_provider_does_not_load_with_an_invalid_token(mass: MusicAssistant) -> None:
    """A token ListenBrainz does not know asks the user for another one."""
    answer_listenbrainz(mass, body={"valid": False})

    with pytest.raises(InvalidToken) as raised:
        await unloaded_provider(mass).handle_async_init()

    assert raised.value.translation_key == "token_invalid"


@pytest.mark.parametrize(
    "error", [ClientConnectionError("no route"), TimeoutError()], ids=["unreachable", "timeout"]
)
async def test_provider_does_not_load_when_listenbrainz_is_out_of_reach(
    mass: MusicAssistant, error: Exception
) -> None:
    """Trouble reaching ListenBrainz is not blamed on the token."""
    answer_listenbrainz(mass, error=error)

    with pytest.raises(SetupFailedError) as raised:
        await unloaded_provider(mass).handle_async_init()

    assert raised.value.translation_key == "connection_failed"


async def test_loading_again_sends_nothing_while_listenbrainz_asks_to_wait(
    mass: MusicAssistant,
) -> None:
    """A rate limit is reported as such, and loading the provider again respects the wait."""
    get = answer_listenbrainz(mass, status=429, headers={"X-RateLimit-Reset-In": "120"})

    for _ in range(2):
        with pytest.raises(RetriesExhausted) as raised:
            await unloaded_provider(mass).handle_async_init()
        assert raised.value.translation_key == "rate_limited_minutes"

    assert get.call_count == 1


async def test_token_rejected_later_unloads_the_provider(mass: MusicAssistant) -> None:
    """A token that stops working is reported to the user instead of tried over and over."""
    await mass.cache._setup_database()
    provider = loaded_provider(mass)
    answer_listenbrainz(mass, status=401, body={"code": 401})

    with patch.object(provider, "unload_with_error") as unload, pytest.raises(LoginFailed) as err:
        await provider.get_artist_toptracks(_artist())

    unload.assert_called_once_with(err.value)


async def test_only_library_artists_are_looked_up(mass: MusicAssistant) -> None:
    """The tracks are matched with those of the library artist, so any other artist has none."""
    get = answer_listenbrainz(mass)

    assert await loaded_provider(mass).get_artist_toptracks(_artist("spotify")) == []

    get.assert_not_called()


def _session(*answers: dict[str, Any], finish: list[Exception | None] | None = None) -> Mock:
    """Return a setup session the user answers with the given form values."""
    session = Mock(context=SimpleNamespace(setup_data={}))
    session.form = AsyncMock(side_effect=answers)
    session.finish = AsyncMock(side_effect=finish)
    return session


async def test_setup_flow_asks_for_the_user_token() -> None:
    """The setup flow asks for the token as a secret and stores it."""
    session = _session({CONF_USER_TOKEN: USER_TOKEN})

    await run_setup(session)

    ((entry,),) = [call.args[0] for call in session.form.await_args_list]
    assert entry.key == CONF_USER_TOKEN
    assert entry.type == ConfigEntryType.SECURE_STRING
    assert entry.required
    session.finish.assert_awaited_once_with({CONF_USER_TOKEN: USER_TOKEN})


async def test_setup_flow_asks_again_for_a_rejected_token() -> None:
    """A token ListenBrainz rejects brings the form back with the reason."""
    rejected = SetupFlowError("Rejected", translation_key="token_invalid")
    session = _session(
        {CONF_USER_TOKEN: "wrong"}, {CONF_USER_TOKEN: USER_TOKEN}, finish=[rejected, None]
    )

    await run_setup(session)

    assert session.form.await_args_list[1].kwargs["errors"] == {"base": rejected}
    assert session.finish.await_args.args == ({CONF_USER_TOKEN: USER_TOKEN},)
