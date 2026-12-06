"""Tests for adding, removing and reordering the tracks of a Plex playlist."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import plexapi.exceptions
import pytest
from music_assistant_models.errors import InvalidDataError

from music_assistant.providers.plex import PlexProvider
from music_assistant.providers.plex.constants import COLLECTION_ID_PREFIX, MIX_ITEM_PREFIX
from music_assistant.providers.plex.helpers import SUPPORTED_FEATURES

PLAYLIST_KEY = "/playlists/9"


class _FakePlaylistEntry:
    """A track as a Plex playlist lists it: the same track can fill several entries."""

    def __init__(self, playlist_item_id: int, rating_key: int) -> None:
        self.playlistItemID = playlist_item_id
        self.ratingKey = rating_key
        self.key = f"/library/metadata/{rating_key}"


class _FakePlaylist:
    """Plex playlist stub that fails the test when plexapi's ratingKey based edits are used."""

    def __init__(self, entries: list[_FakePlaylistEntry], smart: bool = False) -> None:
        self.key = PLAYLIST_KEY
        self.smart = smart
        self.items = MagicMock(return_value=entries)
        self.addItems = MagicMock()
        self.removeItems = MagicMock(side_effect=AssertionError("removeItems must not be used"))
        self.moveItem = MagicMock(side_effect=AssertionError("moveItem must not be used"))


def _make_provider(playlist: _FakePlaylist) -> Any:
    """
    Create a PlexProvider that knows the given playlist.

    :param playlist: The playlist every playlist lookup returns.
    """
    mock_mass = MagicMock()
    mock_config = MagicMock()
    mock_config.instance_id = "plex_instance_1"
    config_values = {"library_type": "music", "log_level": "INFO"}
    mock_config.get_value = lambda key: config_values.get(key)
    setup_data = {"library_type": "music", "token": "local_auth"}
    mock_mass.config.get = lambda key, default=None: (
        setup_data if str(key).endswith("/setup_data") else default
    )
    mock_mass.config.get_raw_provider_config_value = lambda _instance_id, _key: None
    mock_mass.config.decrypt_string = lambda value: value
    mock_manifest = MagicMock()
    mock_manifest.type = "music"
    mock_manifest.domain = "plex"

    provider: Any = PlexProvider(mock_mass, mock_manifest, mock_config, SUPPORTED_FEATURES)
    provider._plex_server = MagicMock()
    provider._plex_library = MagicMock()
    provider._myplex_account = MagicMock()
    provider._get_data = AsyncMock(return_value=playlist)
    return provider


def _playlist_of(*rating_keys: int) -> _FakePlaylist:
    """
    Create a playlist whose entry at position n has playlistItemID 100 + n.

    :param rating_keys: The rating key of the track at each position.
    """
    return _FakePlaylist(
        [
            _FakePlaylistEntry(100 + position, rating_key)
            for position, rating_key in enumerate(rating_keys, start=1)
        ]
    )


def _requests(provider: Any) -> list[tuple[str, str]]:
    """Return the (http method, key) of every request the provider sent to the server."""
    session = provider._plex_server._session
    names = {session.put: "PUT", session.delete: "DELETE"}
    return [
        (names[call.kwargs["method"]], call.args[0])
        for call in provider._plex_server.query.call_args_list
    ]


def _apply_moves(playlist: _FakePlaylist, requests: list[tuple[str, str]]) -> list[int]:
    """
    Return the playlistItemIDs in the order a Plex server holds them after the requests.

    :param playlist: The playlist the requests were sent for.
    :param requests: The (http method, key) pairs sent to the server.
    """
    order = [entry.playlistItemID for entry in playlist.items()]
    for method, key in requests:
        assert method == "PUT"
        path, _, query = key.partition("?")
        prefix, item_id, action = path.rsplit("/", 2)
        assert (prefix, action) == (f"{PLAYLIST_KEY}/items", "move")
        order.remove(int(item_id))
        if query:
            name, _, after = query.partition("=")
            assert name == "after"
            order.insert(order.index(int(after)) + 1, int(item_id))
        else:
            order.insert(0, int(item_id))
    return order


async def test_add_playlist_tracks_appends_in_requested_order() -> None:
    """Tracks are resolved in one request and added with one call, in the order asked."""
    playlist = _playlist_of(1)
    provider = _make_provider(playlist)
    provider._plex_library.fetchItems = MagicMock(
        side_effect=lambda keys, _cls: [_FakePlaylistEntry(0, key) for key in reversed(keys)]
    )

    await provider.add_playlist_tracks(
        PLAYLIST_KEY, ["/library/metadata/7", "/library/metadata/5", "/library/metadata/6"]
    )

    assert provider._plex_library.fetchItems.call_count == 1
    assert provider._plex_library.fetchItems.call_args.args[0] == [7, 5, 6]
    playlist.addItems.assert_called_once()
    assert [track.ratingKey for track in playlist.addItems.call_args.args[0]] == [7, 5, 6]
    playlist.items.assert_not_called()


async def test_add_playlist_tracks_reports_unknown_track_and_adds_the_rest() -> None:
    """A track Plex does not know is reported as a task failure, the others are still added."""
    playlist = _playlist_of(1)
    provider = _make_provider(playlist)
    provider._plex_library.fetchItems = MagicMock(
        side_effect=lambda keys, _cls: [_FakePlaylistEntry(0, key) for key in keys if key != 8]
    )

    with patch("music_assistant.providers.plex.report_current_task_failure") as report_failure:
        await provider.add_playlist_tracks(
            PLAYLIST_KEY, ["/library/metadata/7", "/library/metadata/8", "not-a-plex-key"]
        )

    assert [track.ratingKey for track in playlist.addItems.call_args.args[0]] == [7]
    reported = [call.args[0] for call in report_failure.call_args_list]
    assert len(reported) == 2
    assert "/library/metadata/8" in reported[0]
    assert "not-a-plex-key" in reported[1]


async def test_add_playlist_tracks_adds_nothing_when_no_track_is_known() -> None:
    """Plex answers a lookup of only unknown keys with a 404, which adds nothing."""
    playlist = _playlist_of(1)
    provider = _make_provider(playlist)
    provider._plex_library.fetchItems = MagicMock(side_effect=plexapi.exceptions.NotFound("404"))

    with patch("music_assistant.providers.plex.report_current_task_failure") as report_failure:
        await provider.add_playlist_tracks(PLAYLIST_KEY, ["/library/metadata/8"])

    playlist.addItems.assert_not_called()
    report_failure.assert_called_once()


async def test_remove_playlist_tracks_deletes_entries_at_positions() -> None:
    """Exactly the entries at the given positions are deleted, by playlistItemID."""
    playlist = _playlist_of(1, 2, 3, 4)
    provider = _make_provider(playlist)

    await provider.remove_playlist_tracks(PLAYLIST_KEY, (4, 2))

    assert _requests(provider) == [
        ("DELETE", f"{PLAYLIST_KEY}/items/102"),
        ("DELETE", f"{PLAYLIST_KEY}/items/104"),
    ]


async def test_remove_playlist_tracks_removes_the_chosen_duplicate() -> None:
    """Removing the second copy of a track leaves the first copy in place."""
    playlist = _playlist_of(5, 6, 5)
    provider = _make_provider(playlist)

    await provider.remove_playlist_tracks(PLAYLIST_KEY, (3,))

    assert _requests(provider) == [("DELETE", f"{PLAYLIST_KEY}/items/103")]
    playlist.removeItems.assert_not_called()


@pytest.mark.parametrize(
    ("from_position", "to_position", "expected_key"),
    [
        (3, 1, f"{PLAYLIST_KEY}/items/103/move"),
        (4, 2, f"{PLAYLIST_KEY}/items/104/move?after=101"),
        (1, 3, f"{PLAYLIST_KEY}/items/101/move?after=103"),
        (2, 4, f"{PLAYLIST_KEY}/items/102/move?after=104"),
    ],
)
async def test_move_playlist_track_names_the_new_predecessor(
    from_position: int, to_position: int, expected_key: str
) -> None:
    """The entry goes after the entry that precedes its new position, or to the top."""
    playlist = _playlist_of(1, 2, 3, 4)
    provider = _make_provider(playlist)

    await provider.move_playlist_track(PLAYLIST_KEY, from_position, to_position)

    requests = _requests(provider)
    assert requests == [("PUT", expected_key)]
    assert _apply_moves(playlist, requests).index(100 + from_position) == to_position - 1


async def test_move_playlist_track_moves_the_chosen_duplicate() -> None:
    """The copy at the given position moves, not the first entry holding that track."""
    playlist = _playlist_of(5, 6, 5, 7)
    provider = _make_provider(playlist)

    await provider.move_playlist_track(PLAYLIST_KEY, 3, 4)

    assert _requests(provider) == [("PUT", f"{PLAYLIST_KEY}/items/103/move?after=104")]
    playlist.moveItem.assert_not_called()


async def test_move_playlist_track_to_its_own_position_sends_nothing() -> None:
    """An entry that is already in place is not moved."""
    provider = _make_provider(_playlist_of(1, 2, 3))

    await provider.move_playlist_track(PLAYLIST_KEY, 2, 2)

    provider._plex_server.query.assert_not_called()


@pytest.mark.parametrize(
    ("positions", "to_position", "expected_order"),
    [
        ([2, 4], 1, [102, 104, 101, 103, 105]),
        ([1, 2], 3, [103, 104, 101, 102, 105]),
        ([4, 1], 2, [102, 101, 104, 103, 105]),
        ([1, 3], None, [102, 104, 105, 101, 103]),
        ([2, 3], 2, [101, 102, 103, 104, 105]),
    ],
)
async def test_move_playlist_tracks_moves_a_block_in_order(
    positions: list[int], to_position: int | None, expected_order: list[int]
) -> None:
    """The block keeps its order, lands at to_position, and None means the end."""
    playlist = _playlist_of(1, 2, 3, 4, 5)
    provider = _make_provider(playlist)

    await provider.move_playlist_tracks(PLAYLIST_KEY, positions, to_position)

    assert playlist.items.call_count == 1
    requests = _requests(provider)
    assert _apply_moves(playlist, requests) == expected_order
    assert len(requests) <= len(positions)


async def test_move_playlist_tracks_skips_entries_already_in_place() -> None:
    """Only the entries that are out of place cost a request."""
    playlist = _playlist_of(1, 2, 3, 4)
    provider = _make_provider(playlist)

    await provider.move_playlist_tracks(PLAYLIST_KEY, [1, 3], 1)

    assert _requests(provider) == [("PUT", f"{PLAYLIST_KEY}/items/103/move?after=101")]


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("remove_playlist_tracks", ((0,),)),
        ("remove_playlist_tracks", ((1, 4),)),
        ("move_playlist_track", (4, 1)),
        ("move_playlist_track", (1, 4)),
        ("move_playlist_track", (0, 1)),
        ("move_playlist_tracks", ([2, 4], 1)),
        ("move_playlist_tracks", ([1, 2], 3)),
        ("move_playlist_tracks", ([1, 2, 3, 4], None)),
    ],
)
async def test_position_outside_playlist_sends_nothing(method: str, args: tuple[Any, ...]) -> None:
    """A position outside the playlist is refused before anything is sent to Plex."""
    provider = _make_provider(_playlist_of(1, 2, 3))

    with pytest.raises(InvalidDataError):
        await getattr(provider, method)(PLAYLIST_KEY, *args)

    provider._plex_server.query.assert_not_called()


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("add_playlist_tracks", (["/library/metadata/1"],)),
        ("remove_playlist_tracks", ((1,),)),
        ("move_playlist_track", (1, 2)),
        ("move_playlist_tracks", ([1], 2)),
    ],
)
@pytest.mark.parametrize(
    "prov_playlist_id",
    [
        PLAYLIST_KEY,
        f"{COLLECTION_ID_PREFIX}/library/collections/3",
        f"{MIX_ITEM_PREFIX}/library/sections/1/all?mix=3",
    ],
)
async def test_read_only_playlists_are_not_edited(
    method: str, args: tuple[Any, ...], prov_playlist_id: str
) -> None:
    """A smart playlist, a collection and a mix refuse every edit."""
    playlist = _FakePlaylist([_FakePlaylistEntry(101, 1), _FakePlaylistEntry(102, 2)], smart=True)
    provider = _make_provider(playlist)

    with pytest.raises(InvalidDataError):
        await getattr(provider, method)(prov_playlist_id, *args)

    provider._plex_server.query.assert_not_called()
    provider._plex_library.fetchItems.assert_not_called()
    playlist.addItems.assert_not_called()


async def test_playlist_tracks_keep_their_plex_position_after_a_skipped_entry() -> None:
    """A track listed after an entry that fails to parse keeps its place in the Plex playlist."""
    playlist = _playlist_of(1, 2, 3)
    provider = _make_provider(playlist)
    provider._plex_library.fetchItems = MagicMock(return_value=[])

    async def parse_track(plex_track: _FakePlaylistEntry) -> SimpleNamespace:
        if plex_track.ratingKey == 2:
            raise InvalidDataError("no usable media")
        return SimpleNamespace(ratingKey=plex_track.ratingKey, position=0)

    provider._parse_track = parse_track
    provider._parse_or_skip = AsyncMock(side_effect=_parse_or_none)

    get_playlist_tracks: Any = PlexProvider.get_playlist_tracks.__wrapped__  # type: ignore[attr-defined]
    tracks = await get_playlist_tracks(provider, PLAYLIST_KEY)

    assert [(track.ratingKey, track.position) for track in tracks] == [(1, 1), (3, 3)]


async def _parse_or_none(parse_coro: Any, plex_item: Any, _media_type: Any) -> Any:
    """Parse the item like the provider does, without reporting the skipped one."""
    try:
        return await parse_coro(plex_item)
    except InvalidDataError:
        return None
