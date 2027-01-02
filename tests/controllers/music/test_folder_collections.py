"""Tests for folders of a provider account shown as collections, such as playlist folders."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import (
    CollectionType,
    ImageType,
    MediaType,
    ProviderSharing,
    ProviderType,
)
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Audiobook,
    MediaCollection,
    MediaItemCollection,
    MediaItemImage,
    Playlist,
    ProviderMapping,
    UniqueList,
)

from music_assistant.constants import CONF_LOG_LEVEL, CONF_PROVIDERS, DB_TABLE_MEDIA_PROGRESS
from music_assistant.controllers.player_queues.media_resolver import MediaResolver
from music_assistant.helpers.collections import (
    CollectionPath,
    flatten_collection,
    get_collection_path_from_item_id,
)
from music_assistant.models.music_provider import MusicProvider
from tests.common import set_music_source_access

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.mass import MusicAssistant

ACCOUNT_A = "test--a"
ACCOUNT_B = "test--b"
GET_CURRENT_USER = "music_assistant.controllers.music.media.base.get_current_user"
USER = User(user_id="user", username="user", role=UserRole.USER)


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant) -> MusicAssistant:
    """Return a library-only instance with two accounts of the same service."""
    for account in (ACCOUNT_A, ACCOUNT_B):
        music_mass.config.set(f"{CONF_PROVIDERS}/{account}", {"domain": "test"})
    return music_mass


class _Provider(MusicProvider):
    """A provider whose library is whatever the test hands it."""

    playlists: list[Playlist]

    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        for playlist in self.playlists:
            yield playlist


def _provider(mass: MusicAssistant, instance_id: str) -> _Provider:
    manifest = MagicMock()
    manifest.type = ProviderType.MUSIC
    manifest.domain = "test"
    config = MagicMock()
    config.instance_id = instance_id
    config.domain = "test"
    config.get_value.side_effect = lambda key, default=None: (
        "GLOBAL" if key == CONF_LOG_LEVEL else default
    )
    return _Provider(mass, manifest, config)


def _folder(
    path: str, sequence: float | None = None, account: str = ACCOUNT_A
) -> MediaItemCollection:
    """Return the folder with the given path, whose titles are separated by " > "."""
    *parents, title = path.split(" > ")
    return MediaItemCollection(
        title=title,
        collection_type=CollectionType.FOLDER,
        parents=parents,
        sequence=sequence,
        provider_instance=account,
    )


def _item[ItemT: (Playlist, Audiobook)](
    item_cls: type[ItemT],
    name: str,
    folders: list[MediaItemCollection] | None,
    accounts: tuple[str, ...] = (ACCOUNT_A,),
) -> ItemT:
    item = item_cls(
        item_id=name,
        provider=accounts[0],
        name=name,
        provider_mappings={
            ProviderMapping(
                item_id=name,
                provider_domain="test",
                provider_instance=account,
                in_library=True,
                is_unique=True,
            )
            for account in accounts
        },
    )
    item.metadata.collections = None if folders is None else UniqueList(folders)
    item.metadata.images = UniqueList(
        [MediaItemImage(type=ImageType.THUMB, path=name, provider="test", remotely_accessible=True)]
    )
    return item


async def _add_playlists(mass: MusicAssistant, *playlists: Playlist) -> None:
    for playlist in playlists:
        await mass.music.playlists.add_item_to_library(playlist)


async def _listing(mass: MusicAssistant, **kwargs: object) -> dict[str, list[str] | None]:
    """Return the collapsed playlists: the playlists of a folder by its id, None for a playlist."""
    items = await mass.music.playlists.library_items(collapse_collections=True, **kwargs)  # type: ignore[call-overload]
    return {
        item.item_id if isinstance(item, MediaCollection) else item.name: [
            x.name for x in item.items
        ]
        if isinstance(item, MediaCollection)
        else None
        for item in items
    }


async def _stored(mass: MusicAssistant, name: str) -> list[MediaItemCollection]:
    playlist = await mass.music.playlists.get_library_item_by_prov_id(name, "test")
    assert playlist is not None
    return list(playlist.metadata.collections or [])


async def _add_nested(mass: MusicAssistant) -> None:
    # added out of order, so the order cannot come from the insertion
    await _add_playlists(
        mass,
        _item(Playlist, "Rock 2", [_folder("Rock", 2)]),
        _item(Playlist, "Rock 1", [_folder("Rock", 1)]),
        _item(Playlist, "Punk 1", [_folder("Rock > Punk", 1)]),
        _item(Playlist, "Live 1", [_folder("Rock > Alternative > Live", 1)]),
        _item(Playlist, "Alternative 1", [_folder("Rock > Alternative", 1)]),
        _item(Playlist, "Loose", []),
    )


NESTED_ORDER = ["Live 1", "Alternative 1", "Punk 1", "Rock 1", "Rock 2"]


async def test_listing_shows_the_top_level_folders(mass: MusicAssistant) -> None:
    """A folder holds all playlists below it, in the order of its subfolders and sequence."""
    await _add_nested(mass)

    assert await _listing(mass) == {"Loose": None, f"playlist___{ACCOUNT_A}___Rock": NESTED_ORDER}


async def test_folder_content(mass: MusicAssistant) -> None:
    """A folder shows its subfolders, then its own playlists, and counts everything below it."""
    await _add_nested(mass)
    controller = mass.music.playlists
    (listed,) = await controller.library_items(collapse_collections=True, search="rock")
    assert isinstance(listed, MediaCollection)

    rock = await controller.get_collection(listed.item_id)
    alternative = rock.items[0]
    assert isinstance(alternative, MediaCollection)

    assert [x.name for x in rock.items] == ["Alternative", "Punk", "Rock 1", "Rock 2"]
    assert rock.metadata == listed.metadata
    assert rock.metadata.total_items == 5
    assert [x.path for x in rock.metadata.images or []] == NESTED_ORDER[:3]
    assert [x.name for x in alternative.items] == ["Live 1", "Alternative 1"]

    opened = await controller.get_collection(alternative.item_id)
    assert (opened.item_id, opened.name) == (alternative.item_id, "Alternative")
    assert [x.name for x in opened.items] == ["Live", "Alternative 1"]
    assert opened.metadata == alternative.metadata

    page = await controller.get_collection(listed.item_id, limit=2, offset=1)
    assert [x.name for x in page.items] == ["Punk", "Rock 1"]
    # by the name of a subfolder, of a playlist in one and of a playlist in the folder itself
    for search, names in (
        ("punk", {"Punk": ["Punk 1"]}),
        ("live 1", {"Alternative": ["Live 1"]}),
        ("rock 1", {"Rock 1": None}),
    ):
        found = await controller.get_collection(listed.item_id, search=search)
        assert {
            x.name: [y.name for y in x.items] if isinstance(x, MediaCollection) else None
            for x in found.items
        } == names


async def test_folder_favorites_narrow_the_subfolders(mass: MusicAssistant) -> None:
    """A subfolder stays in the favorites of a folder when it holds one, with only those."""
    await _add_nested(mass)
    alternative = await mass.music.playlists.get_library_item_by_prov_id("Alternative 1", "test")
    assert alternative is not None
    await mass.music.favorites.set(
        MediaType.PLAYLIST, int(alternative.item_id), True, [USER.user_id]
    )

    with patch(GET_CURRENT_USER, return_value=USER):
        rock = await mass.music.playlists.get_collection(
            f"playlist___{ACCOUNT_A}___Rock", favorite=True
        )

    (subfolder,) = rock.items
    assert isinstance(subfolder, MediaCollection)
    assert [x.name for x in subfolder.items] == ["Alternative 1"]


async def test_folders_of_two_accounts_stay_apart(mass: MusicAssistant) -> None:
    """Folders of the same name are not merged, and follow the provider filter."""
    await _add_playlists(
        mass,
        _item(Playlist, "Mine", [_folder("Rock")]),
        _item(Playlist, "Theirs", [_folder("Rock", account=ACCOUNT_B)], (ACCOUNT_B,)),
        _item(
            Playlist,
            "Both",
            [_folder("Rock"), _folder("Party", account=ACCOUNT_B)],
            (ACCOUNT_A, ACCOUNT_B),
        ),
    )

    assert await _listing(mass) == {
        f"playlist___{ACCOUNT_B}___Party": ["Both"],
        f"playlist___{ACCOUNT_A}___Rock": ["Both", "Mine"],
        f"playlist___{ACCOUNT_B}___Rock": ["Theirs"],
    }
    assert await _listing(mass, provider=ACCOUNT_A) == {
        f"playlist___{ACCOUNT_A}___Rock": ["Both", "Mine"]
    }


async def test_folder_of_a_hidden_account_is_not_shown(mass: MusicAssistant) -> None:
    """A user who may not see an account does not learn its folder names."""
    await _add_playlists(
        mass,
        _item(
            Playlist,
            "Both",
            [_folder("Secret", account=ACCOUNT_B)],
            (ACCOUNT_A, ACCOUNT_B),
        ),
    )
    folder_id = f"playlist___{ACCOUNT_B}___Secret"
    assert await _listing(mass) == {folder_id: ["Both"]}
    assert await _stored(mass, "Both") == [_folder("Secret", account=ACCOUNT_B)]

    set_music_source_access(
        mass,
        {
            ACCOUNT_A: None,
            ACCOUNT_B: ProviderAccess(owner="other", sharing=ProviderSharing.PRIVATE),
        },
    )
    with patch(GET_CURRENT_USER, return_value=USER):
        assert await _listing(mass) == {"Both": None}
        with pytest.raises(MediaNotFoundError):
            await mass.music.playlists.get_collection(folder_id)
        assert await _stored(mass, "Both") == []
        # an update by this user does not lose what it can not see
        (playlist,) = await mass.music.playlists.library_items()
        await mass.music.playlists.update_item_in_library(
            playlist.item_id, await mass.music.playlists.get_library_item(playlist.item_id), True
        )

    assert await _listing(mass) == {folder_id: ["Both"]}


async def test_folder_needs_the_playlist_in_the_library_of_its_account(
    mass: MusicAssistant,
) -> None:
    """A playlist the account dropped leaves its folder, and stays listed for the other one."""
    await _add_playlists(mass, _item(Playlist, "Both", [_folder("Rock")], (ACCOUNT_A, ACCOUNT_B)))
    (playlist,) = await mass.music.playlists.library_items()

    for mapping in playlist.provider_mappings:
        mapping.in_library = mapping.provider_instance != ACCOUNT_A
    await mass.music.playlists.set_provider_mappings(playlist.item_id, playlist.provider_mappings)

    assert await _listing(mass) == {"Both": None}


@pytest.mark.parametrize(
    ("listed", "expected"),
    [
        ([_folder("Pop", 3)], [_folder("Pop", 3)]),
        ([_folder("Rock > Punk", 1)], [_folder("Rock > Punk", 1)]),
        ([_folder("Rock", 2)], [_folder("Rock", 2)]),
        ([], []),
        # None: the provider does not know the folders
        (None, [_folder("Rock", 1)]),
    ],
    ids=["moved", "nested", "reordered", "removed", "unknown"],
)
async def test_sync_updates_only_the_folders_of_its_account(
    mass: MusicAssistant,
    listed: list[MediaItemCollection] | None,
    expected: list[MediaItemCollection],
) -> None:
    """A playlist whose folder is all that changed is updated, the other account's folder stays."""
    theirs = _folder("Theirs", account=ACCOUNT_B)
    await _add_playlists(
        mass, _item(Playlist, "Both", [_folder("Rock", 1), theirs], (ACCOUNT_A, ACCOUNT_B))
    )
    provider = _provider(mass, ACCOUNT_A)
    provider.playlists = [_item(Playlist, "Both", listed)]

    await provider._sync_library_playlists()
    assert sorted(await _stored(mass, "Both"), key=lambda x: x.title) == sorted(
        [*expected, theirs], key=lambda x: x.title
    )

    with patch.object(mass.music.playlists, "update_item_in_library") as update:
        await provider._sync_library_playlists()
    update.assert_not_called()


async def test_manual_refresh_keeps_the_folders(mass: MusicAssistant) -> None:
    """The refreshed playlist comes without folders, which only the library listing knows."""
    await _add_playlists(mass, _item(Playlist, "Mine", [_folder("Rock")]))
    (playlist,) = await mass.music.playlists.library_items()

    await mass.music.playlists.update_item_in_library(
        playlist.item_id, _item(Playlist, "Mine", None), overwrite=True
    )

    assert await _stored(mass, "Mine") == [_folder("Rock")]


async def test_merged_playlists_keep_the_folders_of_both_accounts(mass: MusicAssistant) -> None:
    """Merging two library playlists puts the result in the folders of both."""
    mine = await mass.music.playlists.add_item_to_library(
        _item(Playlist, "Mine", [_folder("Rock")])
    )
    theirs = await mass.music.playlists.add_item_to_library(
        _item(Playlist, "Theirs", [_folder("Party", account=ACCOUNT_B)], (ACCOUNT_B,))
    )

    await mass.music.playlists.merge_library_items(mine.item_id, theirs.item_id)

    assert set(await _stored(mass, "Mine")) == {
        _folder("Rock"),
        _folder("Party", account=ACCOUNT_B),
    }


async def test_second_account_adds_its_folder_but_keeps_the_series(mass: MusicAssistant) -> None:
    """The series is shared by all accounts of the book, a folder belongs to one."""
    saga = MediaItemCollection(title="Saga", sequence=1)
    book = await mass.music.audiobooks.add_item_to_library(
        _item(Audiobook, "Book A", [saga, _folder("Mine")])
    )
    theirs = _folder("Theirs", account=ACCOUNT_B)
    update = _item(Audiobook, "Book B", [MediaItemCollection(title="Other"), theirs], (ACCOUNT_B,))

    for _ in range(2):
        await mass.music.audiobooks.update_item_in_library(book.item_id, update)

    stored = (await mass.music.audiobooks.get_library_item(book.item_id)).metadata.collections
    assert set(stored or []) == {saga, _folder("Mine"), theirs}


async def test_audiobook_folders_next_to_a_series(mass: MusicAssistant) -> None:
    """A folder and a series of the same name stay apart, also with nested folders."""
    for name, collections, duration, played in (
        ("Book 1", [_folder("Saga > Part 1"), MediaItemCollection(title="Saga")], 10, True),
        ("Book 2", [_folder("Saga"), MediaItemCollection(title="Saga")], 20, False),
        ("Book 3", [_folder("Saga")], 40, False),
    ):
        book = _item(Audiobook, name, collections)
        book.duration = duration
        db_book = await mass.music.audiobooks.add_item_to_library(book)
        if played:
            await mass.music.database.insert(
                DB_TABLE_MEDIA_PROGRESS,
                {
                    "item_id": db_book.item_id,
                    "provider": "library",
                    "media_type": "audiobook",
                    "name": name,
                    "fully_played": True,
                    "seconds_played": duration,
                    "timestamp": 1,
                    "userid": USER.user_id,
                },
            )
    controller = mass.music.audiobooks
    with patch(GET_CURRENT_USER, return_value=USER):
        listing = await controller.library_items(collapse_collections=True)
        collections_by_id = {x.item_id: x for x in listing if isinstance(x, MediaCollection)}
        opened = {
            item_id: await controller.get_collection(item_id) for item_id in collections_by_id
        }
    assert {item_id: [x.name for x in c.items] for item_id, c in collections_by_id.items()} == {
        "audiobook___Saga": ["Book 1", "Book 2"],
        f"audiobook___{ACCOUNT_A}___Saga": ["Book 1", "Book 2", "Book 3"],
    }
    for by_id in (collections_by_id, opened):
        assert {item_id: c.collection_type for item_id, c in by_id.items()} == {
            "audiobook___Saga": CollectionType.SERIES,
            f"audiobook___{ACCOUNT_A}___Saga": CollectionType.FOLDER,
        }
    # combined from the subfolders and the own books, but the same as in the listing
    assert {x: c.metadata for x, c in opened.items()} == {
        x: c.metadata for x, c in collections_by_id.items()
    }
    folder = opened[f"audiobook___{ACCOUNT_A}___Saga"]
    assert [x.name for x in folder.items] == ["Part 1", "Book 2", "Book 3"]
    assert (folder.metadata.duration, folder.metadata.in_progress) == (70, True)


async def test_nested_series_is_placed_by_its_first_book(mass: MusicAssistant) -> None:
    """A nested series sits among the books of its parent, at every level."""
    books: tuple[tuple[str, str, str | None, list[float | str | None]], ...] = (
        ("Book 10", "Saga", "10", []),
        ("Book 1", "Saga", "1", []),
        ("Book 4", "Saga", "4", []),
        ("No number", "Saga", None, []),
        ("Book 3", "Arc", "2", ["3"]),
        ("Book 2", "Arc", "1", ["2"]),
        ("Book 11", "Late Arc", "1", ["11"]),
        ("Extra", "Unplaced", "1", [None]),
        ("Book 2b", "Inner Arc", "1", ["2.5", "1.5"]),
    )
    for name, title, sequence, parent_sequences in books:
        entry = MediaItemCollection(
            title=title,
            parents=["Saga", "Arc"][: len(parent_sequences)],
            provider_instance=ACCOUNT_A,
            sequence=sequence,
            parent_sequences=parent_sequences,
        )
        await mass.music.audiobooks.add_item_to_library(_item(Audiobook, name, [entry]))

    saga = await mass.music.audiobooks.get_collection(f"audiobook___{ACCOUNT_A}___Saga")

    assert [x.name for x in saga.items] == [
        "Unplaced",
        "Book 1",
        "Arc",
        "Book 4",
        "Book 10",
        "Late Arc",
        "No number",
    ]
    assert [x.name for x in flatten_collection(saga.items)][2:5] == ["Book 2", "Book 2b", "Book 3"]


@pytest.mark.parametrize(
    ("played", "expected", "expected_next"),
    [
        ([], "Book 1", "Book 2"),
        (["Book 1"], "Book 2", "Book 5"),
        (["Book 1", "Book 2"], "Book 5", "Book 3"),
        (["Book 1", "Book 2", "Book 5"], "Book 3", "Book 4"),
        (["Book 1", "Book 2", "Book 3", "Book 4", "Book 5"], "Book 1", None),
    ],
)
async def test_playing_a_series_finishes_a_nested_one_first(
    mass: MusicAssistant, played: list[str], expected: str, expected_next: str | None
) -> None:
    """The first unplayed book starts, the same from the library listing as from the series."""
    # by title, the nested series sort the other way round
    for name, title in (
        ("Book 1", "Zeta"),
        ("Book 2", "Zeta"),
        ("Book 3", "Alpha"),
        ("Book 4", "Alpha"),
        ("Book 5", "Zeta"),
    ):
        entry = MediaItemCollection(
            title=title,
            parents=["Saga"],
            provider_instance=ACCOUNT_A,
            sequence=name[-1],
            parent_sequences=[name[-1]],
        )
        await mass.music.audiobooks.add_item_to_library(_item(Audiobook, name, [entry]))
    (listed,) = await mass.music.audiobooks.library_items(collapse_collections=True)
    assert isinstance(listed, MediaCollection)
    opened = await mass.music.audiobooks.get_collection(listed.item_id)
    resolver = MediaResolver(MagicMock(mass=mass))

    with patch.object(
        mass.music,
        "get_resume_position",
        AsyncMock(side_effect=lambda book, userid=None: (book.name in played, 0)),  # noqa: ARG005
    ):
        started = [(await resolver._resolve_media_items(x))[0].item for x in (listed, opened)]
        following = [await resolver.get_next_audiobook(cast("Audiobook", x)) for x in started]
        # as an author page lists it, with only the books of that author
        listed.items = UniqueList(x for x in listed.items if x.name == "Book 4")
        (by_author,) = await resolver._resolve_media_items(listed)

    assert [x.name for x in started] == [expected, expected]
    assert [x and x.name for x in following] == [expected_next, expected_next]
    assert by_author.item.name == "Book 4"


async def test_playing_an_author_follows_the_nested_order(mass: MusicAssistant) -> None:
    """The books of a nested series play at its place in the larger one."""
    arc = MediaItemCollection(
        title="Arc",
        parents=["Saga"],
        provider_instance=ACCOUNT_A,
        sequence="1",
        parent_sequences=["2"],
    )
    # by name, the nested book is listed first
    for name, entry in (
        ("Arc book", arc),
        (
            "First book",
            MediaItemCollection(title="Saga", provider_instance=ACCOUNT_A, sequence="1"),
        ),
        ("Last book", MediaItemCollection(title="Saga", provider_instance=ACCOUNT_A, sequence="3")),
    ):
        await mass.music.audiobooks.add_item_to_library(_item(Audiobook, name, [entry]))
    books = await mass.music.audiobooks.library_items(summary=False)
    resolver = MediaResolver(MagicMock(mass=mass))

    with patch.object(mass.music.artists, "audiobooks", AsyncMock(return_value=books)):
        played = await resolver.get_author_narrator_audiobooks(MagicMock(), None)

    assert [x.name for x in books] == ["Arc book", "First book", "Last book"]
    assert [x.name for x in played] == ["First book", "Arc book", "Last book"]


async def test_playing_an_author_includes_a_book_that_left_its_account(
    mass: MusicAssistant,
) -> None:
    """A book still in the library of another account plays, though its series leaves it out."""
    for name, sequence in (("Book 1", "1"), ("Book 2", "2")):
        entry = MediaItemCollection(title="Saga", provider_instance=ACCOUNT_A, sequence=sequence)
        book = _item(Audiobook, name, [entry], (ACCOUNT_A, ACCOUNT_B))
        for mapping in book.provider_mappings:
            mapping.in_library = name == "Book 1" or mapping.provider_instance == ACCOUNT_B
        await mass.music.audiobooks.add_item_to_library(book)
    books = await mass.music.audiobooks.library_items(summary=False)
    resolver = MediaResolver(MagicMock(mass=mass))

    with patch.object(mass.music.artists, "audiobooks", AsyncMock(return_value=books)):
        played = await resolver.get_author_narrator_audiobooks(MagicMock(), None)

    assert [x.name for x in played] == ["Book 2", "Book 1"]


async def test_nested_series_sorts_like_a_flat_one(mass: MusicAssistant) -> None:
    """A nested series orders its numbers and texts the way the database orders a series."""
    for sequence in ("10a", "01", "1-3", "2", "b", "1e1", "9", None):
        entries = [
            MediaItemCollection(title="Flat", sequence=sequence),
            MediaItemCollection(
                title="Arc",
                parents=["Saga"],
                provider_instance=ACCOUNT_A,
                sequence=sequence,
                parent_sequences=["1"],
            ),
        ]
        await mass.music.audiobooks.add_item_to_library(
            _item(Audiobook, f"Book {sequence}", entries)
        )

    flat = await mass.music.audiobooks.get_collection("audiobook___Flat")
    saga = await mass.music.audiobooks.get_collection(f"audiobook___{ACCOUNT_A}___Saga")

    assert [x.name for x in flatten_collection(saga.items)] == [x.name for x in flat.items]


async def test_collection_stored_without_a_type_is_a_series(mass: MusicAssistant) -> None:
    """An entry an older server stored is shown as the series it is."""
    await mass.music.audiobooks.add_item_to_library(
        _item(Audiobook, "Book 1", [MediaItemCollection(title="Saga")])
    )
    await mass.music.database.execute(
        "UPDATE audiobooks SET metadata = json_remove(metadata, '$.collections[0].collection_type')"
    )

    (listed,) = await mass.music.audiobooks.library_items(collapse_collections=True)
    assert isinstance(listed, MediaCollection)
    opened = await mass.music.audiobooks.get_collection(listed.item_id)
    assert listed.collection_type == opened.collection_type == CollectionType.SERIES


async def test_item_in_several_subfolders_counts_once(mass: MusicAssistant) -> None:
    """A folder counts an item once, however many of its subfolders hold it."""
    for name, folders, duration in (
        ("Book 1", [_folder("Saga > Guards"), _folder("Saga > Wizards"), _folder("Saga")], 10),
        ("Book 2", [_folder("Saga > Wizards")], 20),
    ):
        book = _item(Audiobook, name, folders)
        book.duration = duration
        await mass.music.audiobooks.add_item_to_library(book)
    controller = mass.music.audiobooks

    (listed,) = await controller.library_items(collapse_collections=True)
    assert isinstance(listed, MediaCollection)
    opened = await controller.get_collection(listed.item_id)

    assert [x.name for x in listed.items] == ["Book 1", "Book 2"]
    assert [x.name for x in opened.items] == ["Guards", "Wizards", "Book 1"]
    for metadata in (listed.metadata, opened.metadata):
        assert (metadata.total_items, metadata.duration) == (2, 30)
        assert [x.path for x in metadata.images or []] == ["Book 1", "Book 2"]


@pytest.mark.parametrize(
    ("folder", "path"),
    [
        (_folder("Rock/Pop > 90%___best"), CollectionPath(("Rock/Pop", "90%___best"), ACCOUNT_A)),
        (
            _folder('"Quoted","List" > Täglich'),
            CollectionPath(('"Quoted","List"', "Täglich"), ACCOUNT_A),
        ),
        (MediaItemCollection(title="Part___One/Two"), CollectionPath(("Part___One/Two",))),
    ],
)
async def test_special_characters_in_a_title(
    mass: MusicAssistant, folder: MediaItemCollection, path: CollectionPath
) -> None:
    """The id of a collection leads back to it, whatever its titles hold."""
    await _add_playlists(mass, _item(Playlist, "Mine", [folder]))
    (item,) = await mass.music.playlists.library_items(collapse_collections=True)
    while isinstance(item, MediaCollection) and item.name != folder.title:
        opened = await mass.music.playlists.get_collection(item.item_id)
        (item,) = opened.items

    assert get_collection_path_from_item_id(item.item_id, {ACCOUNT_A}) == path
    opened = await mass.music.playlists.get_collection(item.item_id)
    assert [x.name for x in opened.items] == ["Mine"]
