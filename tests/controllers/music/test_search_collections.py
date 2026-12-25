"""Tests for finding collections with the global search."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import (
    Audiobook,
    MediaItemCollection,
    Playlist,
    ProviderMapping,
    SearchResults,
    UniqueList,
)

from music_assistant.constants import CONF_PROVIDERS

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

ACCOUNT_A = "test--a"
ACCOUNT_B = "test--b"


@pytest.fixture(name="mass")
def mass_fixture(music_mass_with_audio_analysis: MusicAssistant) -> MusicAssistant:
    """Return a library-only instance with two accounts of the same service."""
    for account in (ACCOUNT_A, ACCOUNT_B):
        music_mass_with_audio_analysis.config.set(f"{CONF_PROVIDERS}/{account}", {"domain": "test"})
    return music_mass_with_audio_analysis


def _item[ItemT: (Playlist, Audiobook)](
    item_cls: type[ItemT], name: str, collection: MediaItemCollection, account: str = ACCOUNT_A
) -> ItemT:
    item = item_cls(
        item_id=name,
        provider=account,
        name=name,
        provider_mappings={
            ProviderMapping(
                item_id=name,
                provider_domain="test",
                provider_instance=account,
                in_library=True,
                is_unique=True,
            )
        },
    )
    item.metadata.collections = UniqueList([collection])
    return item


def _folder(title: str, *parents: str, account: str = ACCOUNT_A) -> MediaItemCollection:
    return MediaItemCollection(title=title, parents=list(parents), provider_instance=account)


async def _found(mass: MusicAssistant, search_query: str, limit: int = 25) -> dict[str, list[str]]:
    """Return the names of the items in each collection the search finds, by collection id."""
    result = await mass.music.search(search_query, limit=limit)
    # read them from the cache as well, which stores them serialized
    assert await mass.music.search(search_query, limit=limit) == result
    return {x.item_id: [item.name for item in x.items] for x in result.collections}


async def _add_library(mass: MusicAssistant) -> None:
    for book in (
        _item(Audiobook, "Elantris", MediaItemCollection(title="Cosmere", sequence=1)),
        # the same series from another provider
        _item(Audiobook, "Warbreaker", MediaItemCollection(title="Cosmere", sequence=2), ACCOUNT_B),
        _item(Audiobook, "Arcanum", MediaItemCollection(title="Cosmere Stories")),
    ):
        await mass.music.audiobooks.add_item_to_library(book)
    for playlist in (
        _item(Playlist, "Live 1", _folder("Live", "Rock", "Alternative")),
        _item(Playlist, "Live 2", _folder("Live", account=ACCOUNT_B), ACCOUNT_B),
        _item(Playlist, "Read along", _folder("Cosmere")),
    ):
        await mass.music.playlists.add_item_to_library(playlist)


@pytest.mark.parametrize(
    ("search_query", "limit", "expected"),
    [
        # the exact names come first
        (
            "cosmere",
            25,
            {
                "audiobook___Cosmere": ["Elantris", "Warbreaker"],
                f"playlist___{ACCOUNT_A}___Cosmere": ["Read along"],
                "audiobook___Cosmere Stories": ["Arcanum"],
            },
        ),
        ("cosmere", 1, {"audiobook___Cosmere": ["Elantris", "Warbreaker"]}),
        (
            "live",
            25,
            {
                f"playlist___{ACCOUNT_A}___Rock/Alternative/Live": ["Live 1"],
                f"playlist___{ACCOUNT_B}___Live": ["Live 2"],
            },
        ),
        # a folder that holds nothing but another folder
        ("alternative", 25, {f"playlist___{ACCOUNT_A}___Rock/Alternative": ["Live"]}),
        ("mistborn", 25, {}),
        ("???", 25, {}),
    ],
)
async def test_search_finds_collections_at_every_level(
    mass: MusicAssistant, search_query: str, limit: int, expected: dict[str, list[str]]
) -> None:
    """Series and folders are found by a part of their name, wherever they are."""
    await _add_library(mass)
    found = await _found(mass, search_query, limit)
    assert found == expected
    assert list(found) == list(expected)


async def test_search_hides_the_folders_of_a_hidden_account(mass: MusicAssistant) -> None:
    """A folder the user may not see takes no place of one they may."""
    await _add_library(mass)
    with patch.object(mass.music.playlists, "_hidden_sources", return_value={ACCOUNT_A}):
        assert await _found(mass, "live", limit=1) == {f"playlist___{ACCOUNT_B}___Live": ["Live 2"]}


async def test_search_knows_the_collections_of_all_providers_after_a_sync(
    mass: MusicAssistant,
) -> None:
    """A sync of one provider adds its new series and keeps those of the others."""
    mass.webserver.auth.cleanup_user_shortcuts = AsyncMock()  # type: ignore[method-assign]
    audiobooks = mass.music.audiobooks
    await audiobooks.add_item_to_library(
        _item(Audiobook, "a1", MediaItemCollection(title="Saga A"))
    )
    gone = await audiobooks.add_item_to_library(
        _item(Audiobook, "a2", MediaItemCollection(title="Saga Gone"))
    )
    assert len(await audiobooks.search_collections("saga")) == 2

    await audiobooks.add_item_to_library(
        _item(Audiobook, "b1", MediaItemCollection(title="Saga B"), ACCOUNT_B)
    )
    await audiobooks.remove_item_from_library(gone.item_id)
    # what is gone is dropped right away, what is new waits for the end of the sync
    assert [x.name for x in await audiobooks.search_collections("saga")] == ["Saga A"]

    mass.music._handle_sync_completion_check()
    await asyncio.gather(*mass._tracked_tasks.values())
    assert [x.name for x in await audiobooks.search_collections("saga")] == ["Saga A", "Saga B"]


@pytest.mark.parametrize(
    ("media_types", "expected"),
    [([], True), ([MediaType.COLLECTION], True), ([MediaType.AUDIOBOOK], False)],
)
async def test_search_asks_only_the_library_for_collections(
    mass: MusicAssistant, media_types: list[MediaType], expected: bool
) -> None:
    """Collections are part of a search for everything, but no provider is asked for them."""
    await _add_library(mass)
    search_provider = AsyncMock(return_value=SearchResults())
    with (
        patch.object(mass.music, "get_unique_providers", return_value=[ACCOUNT_A]),
        patch.object(mass.music, "get_visible_provider"),
        patch.object(mass.music, "_search_provider", search_provider),
    ):
        result = await mass.music.search("cosmere", media_types)
    assert bool(result.collections) is expected
    asked = [call.args[2] for call in search_provider.await_args_list]
    assert len(asked) == (media_types != [MediaType.COLLECTION])
    assert all(MediaType.COLLECTION not in x for x in asked)
