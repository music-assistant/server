"""Tests for removing tracks from a Spotify playlist."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from music_assistant.providers.spotify.provider import SpotifyProvider

from .test_session import _make_session, _stub_response

PLAYLIST_ID = "playlist"
# a track that is unavailable in the account's country, and the copy Spotify plays instead
ORIGINAL_ID = "original"
COPY_ID = "playable-copy"


def _make_provider(items: list[dict[str, Any]]) -> tuple[SpotifyProvider, MagicMock]:
    """
    Return a provider on a Spotify stand-in with one playlist, and the mock of its requests.

    :param items: The tracks and episodes the playlist holds.
    """
    session = _make_session()
    respond = _stub_response(session)

    def _request(method: str, url: str, **kwargs: Any) -> Any:
        if method == "GET":
            params = kwargs["params"]
            page = [dict(item) for item in items[params["offset"] :][: params["limit"]]]
            for item in page:
                if "market" in params and item["id"] == ORIGINAL_ID:
                    item["id"] = COPY_ID
            payload = {"total": len(items), "items": [{"item": item} for item in page]}
        else:
            payload = {"snapshot_id": "snapshot"}
        context = respond(method, url, **kwargs)
        context.__aenter__.return_value.json = AsyncMock(return_value=payload)
        return context

    request = MagicMock(side_effect=_request)
    session.mass.http_session.request = request  # type: ignore[method-assign]
    provider = object.__new__(SpotifyProvider)
    provider.logger = MagicMock()
    provider._global_session = session
    return provider, request


def _removed_uris(request: MagicMock) -> list[str]:
    """Return the uris the one removal request named."""
    (removed,) = _removals(request)
    return removed


def _removals(request: MagicMock) -> list[list[str]]:
    """Return the uris that each removal request named."""
    return [
        [item["uri"] for item in call.kwargs["json"]["items"]]
        for call in request.call_args_list
        if call.args[0] == "DELETE"
    ]


async def test_removes_the_track_the_playlist_holds() -> None:
    """A track Spotify plays from a copy is removed by its own id, which is the one it matches."""
    provider, request = _make_provider([{"id": "other"}, {"id": ORIGINAL_ID}])
    await provider.remove_playlist_tracks(PLAYLIST_ID, (2,))
    assert _removed_uris(request) == [f"spotify:track:{ORIGINAL_ID}"]


async def test_removes_tracks_and_episodes_at_their_positions() -> None:
    """Each position is removed with the uri type of the item it holds."""
    provider, request = _make_provider(
        [{"id": "one"}, {"id": "two"}, {"id": "three", "type": "episode"}]
    )
    await provider.remove_playlist_tracks(PLAYLIST_ID, (1, 3))
    assert _removed_uris(request) == ["spotify:track:one", "spotify:episode:three"]


async def test_looks_up_positions_close_to_each_other_in_one_request() -> None:
    """The positions that fit on one page of the playlist take a single lookup."""
    provider, request = _make_provider([{"id": f"t{number}"} for number in range(1, 121)])
    # not in playlist order, and the last one is a page away from the others
    await provider.remove_playlist_tracks(PLAYLIST_ID, (60, 11, 12, 120))
    assert _removed_uris(request) == [f"spotify:track:t{number}" for number in (11, 12, 60, 120)]
    lookups = [
        (call.kwargs["params"]["offset"], call.kwargs["params"]["limit"])
        for call in request.call_args_list
        if call.args[0] == "GET"
    ]
    assert lookups == [(10, 50), (119, 1)]


async def test_removes_a_long_selection_in_the_portions_spotify_accepts() -> None:
    """All positions are looked up first, then removed at most 100 per request."""
    provider, request = _make_provider([{"id": f"t{number}"} for number in range(1, 131)])
    await provider.remove_playlist_tracks(PLAYLIST_ID, tuple(range(1, 121)))
    assert _removals(request) == [
        [f"spotify:track:t{number}" for number in range(1, 101)],
        [f"spotify:track:t{number}" for number in range(101, 121)],
    ]
    methods = [call.args[0] for call in request.call_args_list]
    assert methods == ["GET"] * 3 + ["DELETE"] * 2
