"""Tests that a library sync stores changed audiobook metadata, and then settles."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import ArtistType, ProviderSharing, ProviderType
from music_assistant_models.media_items import (
    Artist,
    Audiobook,
    MediaItemCollection,
    ProviderMapping,
    UniqueList,
)

from music_assistant.constants import (
    CONF_LOG_LEVEL,
    DB_TABLE_ARTISTS,
    DB_TABLE_AUDIOBOOK_ARTISTS,
    DB_TABLE_AUDIOBOOKS,
)
from music_assistant.controllers.metadata.enrichment import MetadataEnrichmentMixin
from music_assistant.controllers.music.media.base import AudiobookSyncDetails
from music_assistant.helpers.json import json_loads
from music_assistant.models.music_provider import MusicProvider
from tests.common import set_music_source_access

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator

    from music_assistant_models.enums import MediaType

    from music_assistant.mass import MusicAssistant

INSTANCE_A = "test--a"
INSTANCE_B = "test--b"
ACCOUNTS = (INSTANCE_A, INSTANCE_B)
# a folder of an account that the user may not see
HIDDEN_ACCOUNT = "other_account"
HIDDEN_FOLDER = MediaItemCollection(title="Classics", provider_instance=HIDDEN_ACCOUNT)


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance: these tests only touch the library."""
    return music_mass


class _Provider(MusicProvider):
    """A provider whose library is whatever the test hands it."""

    books: list[Audiobook]
    artist_types: set[ArtistType]

    @property
    def supported_artist_types(self) -> set[ArtistType]:
        return self.artist_types

    async def get_library_audiobooks(self) -> AsyncGenerator[Audiobook]:
        for book in self.books:
            yield book


@pytest.fixture(autouse=True)
def strict_sync_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test when the sync loop swallows a per-item failure."""

    def _raise(
        self: MusicProvider, media_type: MediaType, item_ref: str | None, err: Exception
    ) -> None:
        del self, media_type
        raise AssertionError(f"sync swallowed a failure for {item_ref}: {err!r}")

    monkeypatch.setattr(MusicProvider, "_handle_sync_item_failure", _raise)


def _provider(mass: MusicAssistant, instance_id: str, linked: bool) -> _Provider:
    manifest = MagicMock()
    manifest.type = ProviderType.MUSIC
    manifest.domain = "test"
    config = MagicMock()
    config.instance_id = instance_id
    config.domain = "test"
    config.get_value.side_effect = lambda key, default=None: (
        "GLOBAL" if key == CONF_LOG_LEVEL else default
    )
    provider = _Provider(mass, manifest, config)
    provider.artist_types = {ArtistType.AUTHOR, ArtistType.NARRATOR} if linked else set()
    return provider


def _mapping(item_id: str, instance_id: str) -> set[ProviderMapping]:
    return {
        ProviderMapping(
            item_id=item_id,
            provider_domain="test",
            provider_instance=instance_id,
            in_library=True,
        )
    }


def _artist(item_id: str, name: str, artist_type: ArtistType, instance_id: str) -> Artist:
    return Artist(
        item_id=item_id,
        provider=instance_id,
        name=name,
        artist_type=artist_type,
        provider_mappings=_mapping(item_id, instance_id),
    )


def _book(
    authors: list[str | Artist] | None = None,
    narrators: list[str | Artist] | None = None,
    instance_id: str = INSTANCE_A,
) -> Audiobook:
    book_id = f"book-{instance_id}"
    book = Audiobook(
        item_id=book_id,
        provider=instance_id,
        name="Emma",
        provider_mappings=_mapping(book_id, instance_id),
    )
    book.authors.set(authors or [])
    book.narrators.set(narrators or [])
    return book


def _book_with(column: str, values: list[str | Artist]) -> Audiobook:
    return _book(authors=values) if column == "authors" else _book(narrators=values)


async def _sync(provider: _Provider, book: Audiobook) -> int:
    """Run the provider's audiobook sync over this one book and return its library id."""
    provider.books = [book]
    (db_id,) = await provider._sync_library_audiobooks()
    return db_id


async def _settled(mass: MusicAssistant, provider: _Provider, book: Audiobook) -> bool:
    """Return True when a further sync of the same book finds nothing to update."""
    details = await mass.music.audiobooks.get_library_item_sync_details(book.provider_mappings)
    assert isinstance(details, AudiobookSyncDetails)
    return not (
        provider._library_item_needs_update(details, book)
        or details.authors_narrators_changed(book)
        or details.collections_changed(book)
    )


async def _linked(mass: MusicAssistant, db_id: int, artist_type: ArtistType) -> set[str]:
    rows = await mass.music.database.get_rows_from_query(
        f"SELECT {DB_TABLE_ARTISTS}.name FROM {DB_TABLE_AUDIOBOOK_ARTISTS} "
        f"JOIN {DB_TABLE_ARTISTS} "
        f"ON {DB_TABLE_ARTISTS}.item_id = {DB_TABLE_AUDIOBOOK_ARTISTS}.artist_id "
        "WHERE audiobook_id = :db_id AND artist_type = :artist_type",
        {"db_id": db_id, "artist_type": artist_type.value},
    )
    return {row["name"] for row in rows}


async def _stored_names(mass: MusicAssistant, db_id: int, column: str) -> list[str]:
    row = await mass.music.database.get_row(DB_TABLE_AUDIOBOOKS, {"item_id": db_id})
    assert row is not None
    return list(json_loads(row[column]))


@pytest.mark.parametrize("corrected", [[MediaItemCollection(title="Saga", sequence="3")], []])
async def test_sole_provider_replaces_the_series(
    mass: MusicAssistant, corrected: list[MediaItemCollection]
) -> None:
    """A corrected series is stored, and so is its removal."""
    provider = _provider(mass, INSTANCE_A, linked=False)
    book = _book()
    book.metadata.collections = UniqueList([MediaItemCollection(title="Saga", sequence="2")])
    db_id = await _sync(provider, book)

    book.metadata.collections = UniqueList(corrected)
    await _sync(provider, book)

    assert (await mass.music.audiobooks.get_library_item(db_id)).metadata.collections == corrected
    assert await _settled(mass, provider, book)


@pytest.mark.parametrize("column", ["authors", "narrators"])
async def test_corrected_plain_name_is_stored(mass: MusicAssistant, column: str) -> None:
    """The update without overwrite used to keep the stored names, on every sync."""
    provider = _provider(mass, INSTANCE_A, linked=False)
    db_id = await _sync(provider, _book_with(column, ["Jane Austin"]))

    corrected = _book_with(column, ["Jane Austen"])
    await _sync(provider, corrected)

    assert await _stored_names(mass, db_id, column) == ["Jane Austen"]
    assert await _settled(mass, provider, corrected)


@pytest.mark.parametrize(
    ("column", "artist_type"),
    [("authors", ArtistType.AUTHOR), ("narrators", ArtistType.NARRATOR)],
)
async def test_corrected_linked_artist_replaces_the_old_one(
    mass: MusicAssistant, column: str, artist_type: ArtistType
) -> None:
    """The old link used to stay next to the new one, so the names never matched again."""
    provider = _provider(mass, INSTANCE_A, linked=True)
    db_id = await _sync(
        provider, _book_with(column, [_artist("wrong", "Jane Austin", artist_type, INSTANCE_A)])
    )

    corrected = _book_with(column, [_artist("right", "Jane Austen", artist_type, INSTANCE_A)])
    await _sync(provider, corrected)

    assert await _linked(mass, db_id, artist_type) == {"Jane Austen"}
    assert await _settled(mass, provider, corrected)


async def test_library_side_artist_name_is_no_change(mass: MusicAssistant) -> None:
    """A library artist renamed by the user or a lookup must not count as a change forever."""
    provider = _provider(mass, INSTANCE_A, linked=True)
    book = _book(authors=[_artist("tolkien", "J. R. R. Tolkien", ArtistType.AUTHOR, INSTANCE_A)])
    db_id = await _sync(provider, book)
    (artist_id,) = [
        row["artist_id"]
        for row in await mass.music.database.get_rows(
            DB_TABLE_AUDIOBOOK_ARTISTS, {"audiobook_id": db_id}
        )
    ]
    await mass.music.database.update(
        DB_TABLE_ARTISTS, {"item_id": artist_id}, {"name": "J.R.R. Tolkien"}
    )

    assert await _settled(mass, provider, book)


async def test_linked_artists_replaced_by_plain_names(mass: MusicAssistant) -> None:
    """The old links used to stay, hiding the new names and flagging every sync."""
    db_id = await _sync(
        _provider(mass, INSTANCE_A, linked=True),
        _book(authors=[_artist("austen", "Jane Austen", ArtistType.AUTHOR, INSTANCE_A)]),
    )

    provider = _provider(mass, INSTANCE_A, linked=False)
    plain = _book(authors=["Jane Austen"])
    await _sync(provider, plain)

    assert await _linked(mass, db_id, ArtistType.AUTHOR) == set()
    assert (await mass.music.audiobooks.get_library_item(db_id)).authors == ["Jane Austen"]
    assert await _settled(mass, provider, plain)


async def test_plain_names_replaced_by_linked_artists(mass: MusicAssistant) -> None:
    """The one direction the old check handled keeps working."""
    db_id = await _sync(_provider(mass, INSTANCE_A, linked=False), _book(authors=["Jane Austen"]))

    provider = _provider(mass, INSTANCE_A, linked=True)
    linked = _book(authors=[_artist("austen", "Jane Austen", ArtistType.AUTHOR, INSTANCE_A)])
    await _sync(provider, linked)

    assert await _linked(mass, db_id, ArtistType.AUTHOR) == {"Jane Austen"}
    assert await _settled(mass, provider, linked)


async def test_provider_naming_nobody_leaves_the_stored_names_alone(
    mass: MusicAssistant,
) -> None:
    """A provider reporting nobody does not mean the book has nobody."""
    provider = _provider(mass, INSTANCE_A, linked=False)
    db_id = await _sync(provider, _book(authors=["Jane Austen"]))

    await _sync(provider, _book())

    assert await _stored_names(mass, db_id, "authors") == ["Jane Austen"]
    assert await _settled(mass, provider, _book())


async def test_each_provider_replaces_only_its_own_links(mass: MusicAssistant) -> None:
    """A merged book holds both providers' artists, so one provider's correction is its own."""
    provider_a = _provider(mass, INSTANCE_A, linked=True)
    provider_b = _provider(mass, INSTANCE_B, linked=True)
    book_a = _book(
        authors=[_artist("jane", "Jane Austen", ArtistType.AUTHOR, INSTANCE_A)],
        instance_id=INSTANCE_A,
    )
    db_id = await _sync(provider_a, book_a)
    # what the sync of the second provider does once it matched the book
    await mass.music.audiobooks.update_item_in_library(
        db_id,
        _book(
            authors=[_artist("wrong", "Cassandra Austin", ArtistType.AUTHOR, INSTANCE_B)],
            instance_id=INSTANCE_B,
        ),
    )

    corrected_b = _book(
        authors=[_artist("right", "Cassandra Austen", ArtistType.AUTHOR, INSTANCE_B)],
        instance_id=INSTANCE_B,
    )
    await _sync(provider_b, corrected_b)

    assert await _linked(mass, db_id, ArtistType.AUTHOR) == {"Jane Austen", "Cassandra Austen"}
    assert await _settled(mass, provider_a, book_a)
    assert await _settled(mass, provider_b, corrected_b)


@pytest.mark.parametrize(
    ("series_a", "stored"),
    [
        (
            [MediaItemCollection(title="Saga", sequence="2")],
            [MediaItemCollection(title="Saga", sequence="2")],
        ),
        ([], [MediaItemCollection(title="Other", sequence="4")]),
    ],
)
async def test_second_provider_only_fills_a_missing_series(
    mass: MusicAssistant, series_a: list[MediaItemCollection], stored: list[MediaItemCollection]
) -> None:
    """Series are shared by all providers of the book, so differing ones must settle."""
    provider_a = _provider(mass, INSTANCE_A, linked=False)
    provider_b = _provider(mass, INSTANCE_B, linked=False)
    book_a = _book(instance_id=INSTANCE_A)
    book_a.metadata.collections = UniqueList(series_a)
    book_b = _book(instance_id=INSTANCE_B)
    db_id = await _sync(provider_a, book_a)
    # what the sync of the second provider does once it matched the book
    await mass.music.audiobooks.update_item_in_library(db_id, book_b)

    book_b.metadata.collections = UniqueList([MediaItemCollection(title="Other", sequence="4")])
    await _sync(provider_b, book_b)
    # an update for another reason than the series follows the same rule
    await mass.music.audiobooks.update_item_in_library(db_id, book_b)
    await _sync(provider_a, book_a)

    assert (await mass.music.audiobooks.get_library_item(db_id)).metadata.collections == stored
    assert await _settled(mass, provider_a, book_a)
    assert await _settled(mass, provider_b, book_b)


async def test_two_accounts_of_one_service_count_as_one_provider(mass: MusicAssistant) -> None:
    """A book both accounts are linked to takes over corrections, whichever account syncs."""
    accounts = [_provider(mass, instance_id, linked=False) for instance_id in ACCOUNTS]
    # with both accounts loaded, a book of one of them is linked to the other as well
    for account in accounts:
        account.available = True
        mass._providers[account.instance_id] = account
    saga = MediaItemCollection(title="Saga", sequence="2")
    universe = MediaItemCollection(title="Universe")

    def _reported(
        instance_id: str, author: str, collections: list[MediaItemCollection]
    ) -> Audiobook:
        book = _book(authors=[author], instance_id=instance_id)
        book.item_id = "book"
        book.provider_mappings = _mapping("book", instance_id)
        book.metadata.collections = UniqueList(collections)
        return book

    db_id = await _sync(accounts[0], _reported(INSTANCE_A, "Jane Austin", []))
    library_item = await mass.music.audiobooks.get_library_item(db_id)
    assert {x.provider_instance for x in library_item.provider_mappings} == set(ACCOUNTS)
    # the first sync of the second account marks the book as in its library
    await _sync(accounts[1], _reported(INSTANCE_B, "Jane Austin", []))

    for syncing, series in ((0, [saga, universe]), (1, [saga]), (0, [])):
        await _sync(accounts[syncing], _reported(ACCOUNTS[syncing], "Jane Austen", series))

        library_item = await mass.music.audiobooks.get_library_item(db_id)
        assert library_item.metadata.collections == series
        assert library_item.authors == ["Jane Austen"]
        for account in accounts:
            # the order of the series differs per request
            again = _reported(account.instance_id, "Jane Austen", series[::-1])
            assert await _settled(mass, account, again)


async def test_plain_names_of_two_providers_do_not_take_turns(mass: MusicAssistant) -> None:
    """Plain names cannot be told apart per provider, so differing spellings must settle."""
    provider_a = _provider(mass, INSTANCE_A, linked=False)
    provider_b = _provider(mass, INSTANCE_B, linked=False)
    book_a = _book(authors=["Jane Austen"], instance_id=INSTANCE_A)
    book_b = _book(authors=["J. Austen"], instance_id=INSTANCE_B)
    db_id = await _sync(provider_a, book_a)
    await mass.music.audiobooks.update_item_in_library(db_id, book_b)

    await _sync(provider_b, book_b)
    await _sync(provider_a, book_a)

    assert await _stored_names(mass, db_id, "authors") == ["Jane Austen"]
    assert await _settled(mass, provider_a, book_a)
    assert await _settled(mass, provider_b, book_b)


async def test_same_name_under_a_new_id_settles(mass: MusicAssistant) -> None:
    """The new id is merged into the existing artist by name, which then holds both ids."""
    provider = _provider(mass, INSTANCE_A, linked=True)
    db_id = await _sync(
        provider, _book(authors=[_artist("old", "Jane Austen", ArtistType.AUTHOR, INSTANCE_A)])
    )

    reissued = _book(authors=[_artist("new", "Jane Austen", ArtistType.AUTHOR, INSTANCE_A)])
    await _sync(provider, reissued)

    assert await _linked(mass, db_id, ArtistType.AUTHOR) == {"Jane Austen"}
    assert await _settled(mass, provider, reissued)


async def test_one_id_for_both_roles_settles(mass: MusicAssistant) -> None:
    """One artist row serves both roles and is stored as author, so its narrator role is kept."""
    provider = _provider(mass, INSTANCE_A, linked=True)
    book = _book(
        authors=[_artist("fry", "Stephen Fry", ArtistType.AUTHOR, INSTANCE_A)],
        narrators=[_artist("fry", "Stephen Fry", ArtistType.NARRATOR, INSTANCE_A)],
    )
    db_id = await _sync(provider, book)
    await _sync(provider, book)

    assert await _linked(mass, db_id, ArtistType.AUTHOR) == {"Stephen Fry"}
    assert await _settled(mass, provider, book)


def _own_folder(instance_id: str) -> MediaItemCollection:
    return MediaItemCollection(title="Mine", provider_instance=instance_id)


@contextmanager
def _limited_user(mass: MusicAssistant) -> Iterator[None]:
    """Act as a user who may see all accounts but the hidden one."""
    private = ProviderAccess(owner="other", sharing=ProviderSharing.PRIVATE)
    set_music_source_access(mass, {**dict.fromkeys(ACCOUNTS), HIDDEN_ACCOUNT: private})
    with patch(
        "music_assistant.controllers.music.media.base.get_current_user",
        return_value=User(user_id="user", username="user", role=UserRole.USER),
    ):
        yield


@pytest.mark.parametrize(
    ("listed", "expected"),
    [
        pytest.param([["Austen"]], ["Austen"], id="moved"),
        pytest.param([[]], [], id="removed"),
        pytest.param([None], ["Emma"], id="unknown"),
        pytest.param([[], ["Austen"]], ["Austen"], id="only the second provider has one"),
        pytest.param(["unreachable", ["Austen"]], ["Emma"], id="first provider unreachable"),
        pytest.param(["gone", ["Austen"]], ["Austen"], id="first provider lost the book"),
        pytest.param(["folder", ["Austen"]], ["Austen"], id="first provider has only folders"),
        pytest.param(["folder", []], [], id="one provider has only folders and one nothing"),
    ],
)
async def test_metadata_refresh_replaces_the_series(
    mass: MusicAssistant, listed: list[list[str] | str | None], expected: list[str]
) -> None:
    """A refresh stores the series the providers list now and keeps another account's folder."""
    reported = dict(zip(ACCOUNTS, listed, strict=False))
    stored = _book()
    stored.metadata.collections = UniqueList([HIDDEN_FOLDER, MediaItemCollection(title="Emma")])
    db_id = await _sync(_provider(mass, INSTANCE_A, linked=False), stored)
    for instance in reported:
        mappings = _book(instance_id=instance).provider_mappings
        for mapping in mappings:
            # a copy in the library goes before one that is not
            mapping.in_library = instance == INSTANCE_A
        await mass.music.audiobooks.add_provider_mappings(db_id, mappings)
    enrichment = MetadataEnrichmentMixin()
    enrichment.logger = MagicMock()
    enrichment.mass = mass

    def _get_provider(instance: str, **_: object) -> Mock | None:
        if reported[instance] == "unreachable":
            return None
        return Mock(domain="test", instance_id=instance, is_streaming_provider=False)

    async def _get_provider_item(_item_id: str, instance: str) -> Audiobook:
        titles = reported[instance]
        if titles == "gone":
            return await mass.music.audiobooks.get_library_item(db_id)
        book = _book(instance_id=instance)
        if titles == "folder":
            book.metadata.collections = UniqueList([_own_folder(instance)])
        elif titles is not None:
            book.metadata.collections = UniqueList([MediaItemCollection(title=x) for x in titles])
        return book

    with (
        patch.object(mass, "get_provider", _get_provider),
        patch.object(mass.config, "get_raw_provider_config_value", return_value=True),
        patch.object(mass.music.audiobooks, "get_provider_item", _get_provider_item),
        _limited_user(mass),
    ):
        await enrichment._update_audiobook_metadata(
            await mass.music.audiobooks.get_library_item(db_id), force_refresh=True
        )

    library_book = await mass.music.audiobooks.get_library_item(db_id)
    assert library_book.metadata.collections == [
        HIDDEN_FOLDER,
        *(_own_folder(instance) for instance, x in reported.items() if x == "folder"),
        *(MediaItemCollection(title=x) for x in expected),
    ]


@pytest.mark.parametrize(
    ("listed", "expected"),
    [
        pytest.param([None, ["Austen"]], ["Emma"], id="preferred provider unreachable"),
        pytest.param([None, []], ["Emma"], id="unreachable, the other has no series"),
        pytest.param([["Austen"], ["Emma"]], ["Austen"], id="moved at the preferred provider"),
        pytest.param([["Austen"]], ["Austen"], id="moved at the only provider"),
    ],
)
async def test_refresh_item_keeps_the_other_providers(
    mass: MusicAssistant, listed: list[list[str] | None], expected: list[str]
) -> None:
    """Refreshing a book from one provider keeps its links to the others, and their series."""
    reported = dict(zip(ACCOUNTS, listed, strict=False))
    stored = _book()
    stored.metadata.collections = UniqueList([HIDDEN_FOLDER, MediaItemCollection(title="Emma")])
    db_id = await _sync(_provider(mass, INSTANCE_A, linked=False), stored)
    loaded = {}
    for instance, titles in reported.items():
        book = _book(instance_id=instance)
        for mapping in book.provider_mappings:
            # a copy in the library goes before one that is not
            mapping.in_library = instance == INSTANCE_A
        await mass.music.audiobooks.add_provider_mappings(db_id, book.provider_mappings)
        if titles is None:
            continue
        book.metadata.collections = UniqueList([MediaItemCollection(title=x) for x in titles])
        provider = loaded[instance] = _provider(mass, instance, linked=False)
        provider.available = True
        provider.get_audiobook = AsyncMock(return_value=book)  # type: ignore[method-assign]
    enrichment = MetadataEnrichmentMixin()
    enrichment.logger = MagicMock()
    enrichment.mass = mass

    with (
        patch.dict(mass._providers, loaded),
        patch.object(_Provider, "is_streaming_provider", False),
        patch.object(mass.config, "get_raw_provider_config_value", return_value=True),
        patch.object(mass.metadata, "update_metadata", enrichment._update_audiobook_metadata),
        patch("music_assistant.controllers.music.controller.invalidate_listings", AsyncMock()),
        _limited_user(mass),
    ):
        refreshed = await mass.music.refresh_item(
            await mass.music.audiobooks.get_library_item(db_id)
        )

    library_book = await mass.music.audiobooks.get_library_item(db_id)
    series = [MediaItemCollection(title=x) for x in expected]
    assert refreshed is not None
    assert refreshed.metadata.collections == series
    assert library_book.metadata.collections == [HIDDEN_FOLDER, *series]
    assert {x.provider_instance for x in library_book.provider_mappings} == set(reported)
