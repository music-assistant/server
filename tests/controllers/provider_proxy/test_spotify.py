"""Spotify's catalog requests through the provider proxy, as the Spotify session sends them."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.errors import MediaNotFoundError, RetriesExhausted

from music_assistant.controllers.provider_proxy import routes
from music_assistant.helpers.throttle_retry import ThrottlerManager
from music_assistant.providers.spotify import session as spotify_session
from music_assistant.providers.spotify.session import SpotifySession

from .conftest import BUDGET_429, DIRECT_BODY, PROXIED_BODY, Answer

if TYPE_CHECKING:
    from .conftest import Rig

SPOTIFY_ROUTE = next(route for route in routes.ROUTES if route.key == "spotify")
USER_TOKEN = "user-token"


@pytest.fixture
async def spotify(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """Return the registered rig with the Spotify route, and the Spotify Web API at its provider."""
    await rig.register()
    rig.route = dataclasses.replace(SPOTIFY_ROUTE, hosts=rig.route.hosts)
    monkeypatch.setattr(routes, "ROUTES", (rig.route,))
    monkeypatch.setattr(spotify_session, "API_URL", str(rig.url("/v1")))
    return rig


async def test_catalog_request_of_the_shared_client_leaves_out_the_login(spotify: Rig) -> None:
    """The proxy answers a catalog request of the shared client, and never sees the user's token."""
    rig = spotify
    session = _make_session(rig, shared_app=True)
    assert await session.get("search", q="daft punk", type="artist") == PROXIED_BODY
    [seen] = rig.proxy.requests
    assert seen.raw_path == "/v1/spotify/v1/search?q=daft+punk&type=artist&market=NL&country=NL"
    assert seen.headers["Authorization"] == "Bearer token-1"
    assert not any(USER_TOKEN in value for value in seen.headers.values())
    assert rig.provider.requests == []


async def test_custom_client_id_goes_direct(spotify: Rig) -> None:
    """A catalog request of a custom Client ID goes directly, with the user's token."""
    rig = spotify
    assert await _make_session(rig, shared_app=False).get("tracks/abc") == DIRECT_BODY
    assert rig.proxy.requests == []
    assert rig.provider.requests[0].headers["Authorization"] == f"Bearer {USER_TOKEN}"


async def test_relayed_error_raises_media_not_found(spotify: Rig) -> None:
    """A 404 relayed with the proxy's own error body is an item Spotify does not have."""
    rig = spotify
    rig.proxy.answers.append(Answer(404, {"X-Cache": "MISS"}, {"error": "Upstream request failed"}))
    with pytest.raises(MediaNotFoundError, match="albums/abc not found"):
        await _make_session(rig, shared_app=True).get("albums/abc")
    assert rig.provider.requests == []


async def test_used_up_budget_holds_back_user_requests(spotify: Rig) -> None:
    """A user request waits out a used-up budget too: its direct call spends MA's app quota."""
    rig = spotify
    session = _make_session(rig, shared_app=True)
    rig.proxy.answers.append(BUDGET_429)
    with pytest.raises(RetriesExhausted) as err:
        await session.get("artists/abc")
    assert err.value.translation_key == "rate_limited_minutes"
    # a failing proxy sends nothing directly during the wait either
    rig.proxy.default_answer = Answer(504, {}, {"message": "Gateway Timeout"})
    with pytest.raises(RetriesExhausted):
        await session.get("artists/abc/top-tracks")
    assert rig.provider.requests == []
    assert rig.counters() == {"budget_limited": 2}
    # the wait holds back neither the session's other requests nor its throttler
    assert session.throttler.cooldown_remaining == 0
    assert await session.get("me") == DIRECT_BODY


def _make_session(rig: Rig, shared_app: bool) -> SpotifySession:
    """
    Return a Spotify session that sends its requests through the rig's shared http session.

    :param rig: The rig whose shared http session to use.
    :param shared_app: Return the session of the shared client instead of a custom Client ID.
    """
    mass = MagicMock()
    mass.metadata.locale = "en_US"
    mass.http_session = rig.mass.http_session
    return SpotifySession(
        mass,
        MagicMock(),
        "global" if shared_app else "dev",
        "shared client" if shared_app else "custom Client ID",
        ThrottlerManager(rate_limit=100, period=1),
        get_auth=AsyncMock(return_value={"access_token": USER_TOKEN}),
        on_unauthorized=MagicMock(),
        get_country=lambda: "NL",
        has_fallback=not shared_app,
        shared_app=shared_app,
    )
