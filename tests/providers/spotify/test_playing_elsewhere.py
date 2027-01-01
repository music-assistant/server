"""
Tests for the Spotify answer to where an account plays outside Music Assistant.

A fresh Soloist run takes the account over from whatever device plays it, so
before one starts the provider asks Spotify where the account plays: only when
another source can play the item, or when the account is set to be left playing.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from music_assistant_models.errors import MediaNotFoundError, RetriesExhausted

from music_assistant.providers.spotify import provider as provider_module
from music_assistant.providers.spotify.backends.librespot import LibrespotBackend
from music_assistant.providers.spotify.backends.soloist import SoloistBackend
from music_assistant.providers.spotify.constants import (
    BACKEND_LIBRESPOT,
    BACKEND_SOLOIST,
    CONF_PLAYBACK_BACKEND,
    CONF_PLAYING_ELSEWHERE,
    PLAYING_ELSEWHERE_LEAVE_PLAYING,
    PLAYING_ELSEWHERE_TAKE_OVER,
    SOLOIST_DEVICE_NAME,
)
from music_assistant.providers.spotify.provider import SpotifyProvider


def _playback(device_name: str | None, is_playing: bool = True) -> dict[str, Any]:
    """Return what Spotify answers for the playback of an account on a device."""
    return {"is_playing": is_playing, "device": {"id": "device-1", "name": device_name}}


ON_PHONE = _playback("Phone")


def _make_provider(
    setting: str | None = None, backend: str = BACKEND_SOLOIST, answer: Any = ON_PHONE
) -> SpotifyProvider:
    """
    Return a SpotifyProvider (bypassing __init__) whose Web API answers with the given playback.

    :param setting: The stored playing_elsewhere option, None for an account never configured.
    :param backend: The playback backend the instance was set up with.
    :param answer: What the playback request returns, or the exception it raises.
    """
    prov = object.__new__(SpotifyProvider)
    config = MagicMock(instance_id="spotify--test")
    values = {CONF_PLAYING_ELSEWHERE: setting} if setting is not None else {}
    config.get_value = MagicMock(side_effect=lambda key, default=None: values.get(key, default))
    config.values = {}
    prov.config = config
    prov.manifest = MagicMock(domain="spotify")
    prov.logger = MagicMock()
    prov.available = True
    mass = MagicMock()
    mass.config.get = MagicMock(return_value={CONF_PLAYBACK_BACKEND: backend})
    mass.config.get_raw_provider_config_value = MagicMock(return_value=None)
    mass.config.decrypt_string = MagicMock(side_effect=lambda value: value)
    prov.mass = mass
    prov.backend = SoloistBackend(prov) if backend == BACKEND_SOLOIST else LibrespotBackend(prov)
    answers = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
    prov._get_data = AsyncMock(**answers)  # type: ignore[method-assign]
    return prov


async def test_another_device_that_plays_the_account_is_named() -> None:
    """With another source for the item, Spotify is asked and the device is named."""
    prov = _make_provider()

    assert await prov.playing_elsewhere(alternative_available=True) == "Phone"
    prov._get_data.assert_awaited_once_with("me/player")  # type: ignore[attr-defined]


async def test_an_account_left_playing_is_asked_about_without_an_alternative() -> None:
    """An account set to be left playing is refused even when nothing else can play the item."""
    prov = _make_provider(PLAYING_ELSEWHERE_LEAVE_PLAYING)

    assert await prov.playing_elsewhere(alternative_available=False) == "Phone"


@pytest.mark.parametrize("setting", [None, PLAYING_ELSEWHERE_TAKE_OVER])
async def test_a_take_over_without_an_alternative_asks_nothing(setting: str | None) -> None:
    """The account is taken over anyway, so a single-account home pays no request for it."""
    prov = _make_provider(setting)

    assert await prov.playing_elsewhere(alternative_available=False) is None
    prov._get_data.assert_not_awaited()  # type: ignore[attr-defined]


async def test_nothing_is_asked_while_a_run_of_ours_is_up() -> None:
    """While our run plays, Music Assistant itself is the device the account plays on."""
    prov = _make_provider(PLAYING_ELSEWHERE_LEAVE_PLAYING)
    assert isinstance(prov.backend, SoloistBackend)
    prov.backend._run = MagicMock(stopped=False)

    assert await prov.playing_elsewhere(alternative_available=True) is None
    prov._get_data.assert_not_awaited()  # type: ignore[attr-defined]


async def test_nothing_is_asked_between_two_items_of_a_queue() -> None:
    """Each item is its own run: right after one, the account is still Music Assistant's."""
    prov = _make_provider(PLAYING_ELSEWHERE_LEAVE_PLAYING)
    assert isinstance(prov.backend, SoloistBackend)
    prov.backend._account_held_until = asyncio.get_running_loop().time() + 5

    assert await prov.playing_elsewhere(alternative_available=True) is None
    prov._get_data.assert_not_awaited()  # type: ignore[attr-defined]


async def test_a_run_that_is_stopping_does_not_answer_for_the_account() -> None:
    """A run on its way out plays nothing anymore, so Spotify is asked."""
    prov = _make_provider()
    assert isinstance(prov.backend, SoloistBackend)
    prov.backend._run = MagicMock(stopped=True)

    assert await prov.playing_elsewhere(alternative_available=True) == "Phone"


async def test_librespot_is_never_asked_about() -> None:
    """Librespot fetches each item on its own and never takes the account over."""
    prov = _make_provider(PLAYING_ELSEWHERE_LEAVE_PLAYING, backend=BACKEND_LIBRESPOT)

    assert await prov.playing_elsewhere(alternative_available=True) is None
    prov._get_data.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "answer",
    [
        _playback(SOLOIST_DEVICE_NAME),
        _playback("Phone", is_playing=False),
        # what a 204 (no device plays the account) comes back as
        {},
    ],
    ids=["our_own_device", "paused", "nothing_active"],
)
async def test_an_account_that_plays_nowhere_else_is_free(answer: dict[str, Any]) -> None:
    """Only a device other than our own that plays right now keeps the account."""
    prov = _make_provider(PLAYING_ELSEWHERE_LEAVE_PLAYING, answer=answer)

    assert await prov.playing_elsewhere(alternative_available=True) is None


@pytest.mark.parametrize(
    "error",
    [
        RetriesExhausted("Spotify rate limited the shared client"),
        MediaNotFoundError("me/player not found"),
        aiohttp.ClientConnectionError(),
    ],
    ids=["rate_limited", "refused", "connection"],
)
async def test_a_failed_answer_lets_the_stream_start(error: Exception) -> None:
    """Not knowing where the account plays never keeps the item from playing."""
    prov = _make_provider(PLAYING_ELSEWHERE_LEAVE_PLAYING, answer=error)

    assert await prov.playing_elsewhere(alternative_available=True) is None


async def test_a_slow_answer_lets_the_stream_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """A playback start does not wait on Spotify beyond a short timeout."""
    monkeypatch.setattr(provider_module, "PLAYING_ELSEWHERE_TIMEOUT", 0.01)
    prov = _make_provider(PLAYING_ELSEWHERE_LEAVE_PLAYING)

    async def _never_answers(_endpoint: str) -> dict[str, Any]:
        await asyncio.Event().wait()
        return ON_PHONE

    prov._get_data = AsyncMock(side_effect=_never_answers)  # type: ignore[method-assign]

    assert await asyncio.wait_for(prov.playing_elsewhere(alternative_available=True), 5) is None


async def test_a_device_without_a_name_is_still_named() -> None:
    """The refusal still reads well when Spotify names no device."""
    prov = _make_provider(answer=_playback(None))

    assert await prov.playing_elsewhere(alternative_available=True) == "another device"


@pytest.mark.parametrize(
    ("answer", "idle"),
    [
        ({}, True),
        (ON_PHONE, False),
        (_playback("Phone", is_playing=False), False),
        (RetriesExhausted("Spotify rate limited the shared client"), False),
    ],
    ids=["nothing_active", "playing", "paused", "no_answer"],
)
async def test_an_account_is_idle_only_when_spotify_says_so(answer: Any, *, idle: bool) -> None:
    """A device that plays or is paused uses the account, and no answer confirms nothing."""
    assert await _make_provider(answer=answer).account_is_idle() is idle


async def test_the_option_is_offered_for_soloist_only() -> None:
    """Librespot never takes the account over, so there is nothing to decide there."""
    soloist = await _make_provider().get_config_entries()
    entry = next(entry for entry in soloist if entry.key == CONF_PLAYING_ELSEWHERE)
    assert entry.hidden is False
    # an account nobody configured is taken over, as nothing else can play the item then
    assert entry.default_value == PLAYING_ELSEWHERE_TAKE_OVER
    assert [option.value for option in entry.options or []] == [
        PLAYING_ELSEWHERE_TAKE_OVER,
        PLAYING_ELSEWHERE_LEAVE_PLAYING,
    ]
    librespot = await _make_provider(backend=BACKEND_LIBRESPOT).get_config_entries()
    assert next(entry for entry in librespot if entry.key == CONF_PLAYING_ELSEWHERE).hidden
