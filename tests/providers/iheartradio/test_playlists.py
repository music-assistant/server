"""Tests for the iHeartRadio playlists, listed with tracks the provider can not play."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

import pytest
from music_assistant_models.enums import MediaType, ProviderFeature
from music_assistant_models.errors import InvalidDataError, MediaNotFoundError

from music_assistant.constants import CONF_USERNAME
from music_assistant.providers.iheartradio.auth import IHeartRadioSession
from music_assistant.providers.iheartradio.constants import (
    COLLECTIONS_PAGE_LIMIT,
    PATH_CATALOG_TRACK,
    PATH_COLLECTION,
    PATH_COLLECTIONS,
)
from music_assistant.providers.iheartradio.provider import ACCOUNT_FEATURES, IHeartRadioProvider

from .conftest import COLLECTION, PROFILE_ID, SESSION_ID, FakeApi

COLLECTION_ID = str(COLLECTION["id"])
PLAYLIST_ITEM_ID = f"{PROFILE_ID}:{COLLECTION_ID}"
COLLECTION_PATH = PATH_COLLECTION.format(owner_id=PROFILE_ID, collection_id=COLLECTION_ID)


def _sign_in(provider: IHeartRadioProvider) -> None:
    """Give the provider the session of a signed-in account."""
    assert provider.auth is not None
    provider.auth.session = IHeartRadioSession(PROFILE_ID, SESSION_ID, "user@example.com")


def _catalog_path(*track_ids: int) -> str:
    """Return the catalog path that answers for the given tracks in one request."""
    return PATH_CATALOG_TRACK.format(track_id=",".join(str(track_id) for track_id in track_ids))


def _catalog_track(track_id: int, title: str) -> dict[str, Any]:
    """Build a catalog track payload."""
    return {"id": track_id, "title": title, "artistId": 1805, "artistName": "Tom Petty"}


def test_playlists_are_an_account_feature() -> None:
    """Library playlists come with a signed-in account only."""
    assert ProviderFeature.LIBRARY_PLAYLISTS in ACCOUNT_FEATURES


def test_playlists_are_a_supported_media_type(provider: IHeartRadioProvider) -> None:
    """The provider serves playlists, with or without an account."""
    assert MediaType.PLAYLIST in provider.supported_media_types
    assert ProviderFeature.LIBRARY_PLAYLISTS not in provider.supported_features
    provider.get_setup_value = Mock(  # type: ignore[method-assign]
        side_effect={CONF_USERNAME: "user@example.com"}.get
    )
    assert ProviderFeature.LIBRARY_PLAYLISTS in provider.supported_features


async def test_library_playlists(provider: IHeartRadioProvider, api: FakeApi) -> None:
    """The account's playlists are listed in one request, skipping entries that are no playlist."""
    _sign_in(provider)
    path = PATH_COLLECTIONS.format(profile_id=PROFILE_ID)
    api.responses[path] = {
        "data": [
            COLLECTION,
            {**COLLECTION, "id": "second", "name": "Second"},
            {**COLLECTION, "userId": None},
            "not a collection",
        ]
    }
    playlists = [playlist async for playlist in provider.get_library_playlists()]
    assert [(playlist.item_id, playlist.name) for playlist in playlists] == [
        (PLAYLIST_ITEM_ID, "Weekly Mixtape"),
        (f"{PROFILE_ID}:second", "Second"),
    ]
    assert api.calls == [
        (
            path,
            {
                "limit": COLLECTIONS_PAGE_LIMIT,
                "includePersonalized": "true",
                "playlistFilter": "all",
            },
        )
    ]


@pytest.mark.parametrize("payload", [None, {}, {"data": {}}])
async def test_library_playlists_reject_an_answer_without_a_list(
    provider: IHeartRadioProvider, api: FakeApi, payload: Any
) -> None:
    """An answer without a list of playlists is rejected, not taken for an empty library."""
    _sign_in(provider)
    api.responses[PATH_COLLECTIONS.format(profile_id=PROFILE_ID)] = payload
    with pytest.raises(InvalidDataError):
        [playlist async for playlist in provider.get_library_playlists()]


async def test_library_playlists_accept_an_empty_list(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """An account without playlists answers with an empty list."""
    _sign_in(provider)
    api.responses[PATH_COLLECTIONS.format(profile_id=PROFILE_ID)] = {"data": []}
    assert [playlist async for playlist in provider.get_library_playlists()] == []


async def test_library_playlists_need_an_account(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """A guest session or no session at all lists no playlists and sends no request."""
    # the fixture's session is a guest session
    assert [playlist async for playlist in provider.get_library_playlists()] == []
    assert provider.auth is not None
    provider.auth.session = None
    assert [playlist async for playlist in provider.get_library_playlists()] == []
    assert api.requests == []


async def test_get_playlist(provider: IHeartRadioProvider, api: FakeApi) -> None:
    """A playlist is read from its owner's collection."""
    api.responses[COLLECTION_PATH] = COLLECTION
    playlist = await provider.get_playlist(PLAYLIST_ITEM_ID)
    assert playlist.item_id == PLAYLIST_ITEM_ID
    assert playlist.name == "Weekly Mixtape"
    assert playlist.is_editable is False


@pytest.mark.parametrize("payload", [{}, None, {**COLLECTION, "userId": None}])
async def test_get_playlist_not_found(
    provider: IHeartRadioProvider, api: FakeApi, payload: Any
) -> None:
    """A collection that is missing or carries no playlist is not found."""
    api.responses[COLLECTION_PATH] = payload
    with pytest.raises(MediaNotFoundError):
        await provider.get_playlist(PLAYLIST_ITEM_ID)


async def test_get_playlist_with_a_malformed_id(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """An item id that names no owner is not found without asking the API."""
    with pytest.raises(MediaNotFoundError):
        await provider.get_playlist(COLLECTION_ID)
    with pytest.raises(MediaNotFoundError):
        await provider.get_playlist_tracks(COLLECTION_ID)
    assert api.requests == []


async def test_playlist_tracks_are_listed_in_order_but_unavailable(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """The tracks keep the playlist's order, leave out unknown ones and none of them plays."""
    api.responses[COLLECTION_PATH] = {
        **COLLECTION,
        "tracks": [{"trackId": 3}, {"trackId": 1}, {"trackId": 99}, {"other": 1}],
    }
    # the catalog answers in its own order, without the track it does not know
    api.responses[_catalog_path(3, 1, 99)] = {
        "tracks": [_catalog_track(1, "Free Fallin'"), _catalog_track(3, "Refugee")]
    }
    tracks = await provider.get_playlist_tracks(PLAYLIST_ITEM_ID)
    assert [(track.item_id, track.name, track.position) for track in tracks] == [
        ("catalog:3", "Refugee", 1),
        ("catalog:1", "Free Fallin'", 2),
    ]
    assert not any(track.available for track in tracks)
    assert tracks[0].artist_str == "Tom Petty"


async def test_playlist_tracks_come_on_the_first_page(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """A later page is empty and asks the API nothing."""
    assert await provider.get_playlist_tracks(PLAYLIST_ITEM_ID, page=1) == []
    assert api.requests == []


async def test_catalog_tracks_are_asked_for_in_batches(
    provider: IHeartRadioProvider, api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The catalog is asked for a batch of tracks at a time, keeping the order asked for."""
    monkeypatch.setattr("music_assistant.providers.iheartradio.api.CATALOG_TRACKS_BATCH", 2)
    api.responses[_catalog_path(5, 4)] = {
        "tracks": [_catalog_track(4, "D"), _catalog_track(5, "E")]
    }
    api.responses[_catalog_path(3, 2)] = {"tracks": [_catalog_track(2, "B")]}
    api.responses[_catalog_path(1)] = {"tracks": [_catalog_track(1, "A")]}
    tracks = await provider.api.get_catalog_tracks(("5", "4", "3", "2", "1"))
    assert [track["title"] for track in tracks] == ["E", "D", "B", "A"]
    assert [path for path, _ in api.calls] == [
        _catalog_path(5, 4),
        _catalog_path(3, 2),
        _catalog_path(1),
    ]


async def test_catalog_tracks_reject_an_answer_without_a_track_list(
    provider: IHeartRadioProvider, api: FakeApi
) -> None:
    """An answer without a track list is rejected, so it is not cached as unknown tracks."""
    api.responses[_catalog_path(1)] = {}
    with pytest.raises(InvalidDataError):
        await provider.api.get_catalog_tracks(("1",))
