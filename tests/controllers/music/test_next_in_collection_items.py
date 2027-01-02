"""Tests for the next audiobook of the collections a user can continue."""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock, patch

import pytest
from music_assistant_models.auth import User, UserRole

from music_assistant.controllers.music.controller import _NEXT_IN_COLLECTION_QUERY
from music_assistant.mass import MusicAssistant
from music_assistant.providers.recommendations import (
    SUPPORTED_FEATURES,
    LibraryRecommendationsProvider,
)
from tests.controllers.music.helpers import CollectionBookState, add_collection_audiobook

GET_CURRENT_USER = "music_assistant.controllers.music.controller.get_current_user"
VISIBLE_MUSIC_SOURCES = "music_assistant.controllers.music.controller.visible_music_sources"
USER_A = User(user_id="user-a", username="user-a", role=UserRole.USER)
USER_B = User(user_id="user-b", username="user-b", role=UserRole.USER)


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> MusicAssistant:
    """Run on a library-only instance with one music source."""
    monkeypatch.setattr(music_mass.music, "get_active_provider_instances", lambda: ["local_1"])
    return music_mass


@pytest.mark.parametrize(
    ("books", "expected"),
    [
        pytest.param([(1, "finished"), (2, "unplayed"), (3, "unplayed")], ["2"], id="next"),
        pytest.param(
            [(1, "finished"), (2, "unplayed"), (3, "finished"), (4, "unplayed")],
            ["4"],
            id="skipped_book",
        ),
        pytest.param([(1, "unplayed"), (2, "unplayed")], [], id="not_started"),
        pytest.param([(1, "finished"), (2, "finished")], [], id="all_finished"),
        pytest.param([(1, "unplayed"), (2, "finished")], [], id="last_book_finished"),
        pytest.param(
            [(1, "finished"), (2, "in_progress"), (3, "unplayed")], [], id="book_in_progress"
        ),
        pytest.param(
            [(1, "finished"), (2, "unavailable"), (3, "not_in_library"), (4, "unplayed")],
            ["4"],
            id="first_playable_in_library",
        ),
        pytest.param(
            [("10", "unplayed"), (9, "unplayed"), (1, "finished")], ["2"], id="numeric_order"
        ),
        pytest.param(
            [(None, "unplayed"), ("b", "unplayed"), (2.5, "unplayed"), (1, "finished")],
            ["3"],
            id="numbers_before_text_before_unsequenced",
        ),
        pytest.param(
            [(None, "unplayed"), ("b", "unplayed"), (1, "finished")],
            ["2"],
            id="text_before_unsequenced",
        ),
    ],
)
async def test_next_in_collection(
    mass: MusicAssistant,
    books: list[tuple[float | str | None, CollectionBookState]],
    expected: list[str],
) -> None:
    """The next audiobook is the first unfinished one after the one finished last."""
    for item_id, (sequence, state) in enumerate(books, start=1):
        await add_collection_audiobook(mass, item_id, sequence, state)

    with patch(GET_CURRENT_USER, return_value=USER_A):
        result = await mass.music.in_progress_items(include_next_in_collection=True)
        in_progress = await mass.music.in_progress_items()

    added = [item.item_id for item in result if item not in in_progress]
    assert added == expected


@pytest.mark.parametrize(
    ("trilogy_goes_on", "expected"),
    [
        pytest.param(False, ["3"], id="last_of_one_continues_the_other"),
        pytest.param(True, ["3", "4"], id="both_continue"),
    ],
)
async def test_next_in_collection_book_in_two_collections(
    mass: MusicAssistant, trilogy_goes_on: bool, expected: list[str]
) -> None:
    """A finished book continues each of its collections on its own."""
    await add_collection_audiobook(mass, 1, 1, "finished", collection="Trilogy")
    await add_collection_audiobook(
        mass, 2, 2, "finished", collection="Trilogy", other_collections={"Universe": 1}
    )
    await add_collection_audiobook(mass, 3, 2, collection="Universe")
    if trilogy_goes_on:
        await add_collection_audiobook(mass, 4, 3, collection="Trilogy")

    with patch(GET_CURRENT_USER, return_value=USER_A):
        result = await mass.music.in_progress_items(include_next_in_collection=True)

    assert sorted(item.item_id for item in result) == expected


async def test_next_in_collection_follows_the_book_finished_last(mass: MusicAssistant) -> None:
    """Listening to an earlier book again continues after that one."""
    await add_collection_audiobook(mass, 1, 1, "finished", played_at=300)
    await add_collection_audiobook(mass, 2, 2)
    await add_collection_audiobook(mass, 3, 3, "finished", played_at=200)
    await add_collection_audiobook(mass, 4, 4)

    with patch(GET_CURRENT_USER, return_value=USER_A):
        result = await mass.music.in_progress_items(include_next_in_collection=True)

    assert [item.item_id for item in result] == ["2"]


async def test_damaged_audiobook_is_left_out(mass: MusicAssistant) -> None:
    """An audiobook with unreadable metadata fails neither the startup nor the row."""
    await add_collection_audiobook(mass, 1, 1, "finished")
    await add_collection_audiobook(mass, 2, 2)
    await add_collection_audiobook(mass, 3, 3)
    database = mass.music.database
    await database.execute("DROP INDEX audiobooks_collections_idx")
    await database.update("audiobooks", {"item_id": 2}, {"metadata": '{"broken'})

    # what every start does
    await mass.music._MusicDatabaseSetupMixin__create_database_indexes()  # type: ignore[attr-defined]
    with patch(GET_CURRENT_USER, return_value=USER_A):
        result = await mass.music.in_progress_items(include_next_in_collection=True)

    assert [item.item_id for item in result] == ["3"]


async def test_next_in_collection_joins_in_progress_by_time(mass: MusicAssistant) -> None:
    """Next audiobooks sort into the in-progress items by when their collection was played."""
    await add_collection_audiobook(mass, 1, 1, "finished", collection="Old saga", played_at=100)
    await add_collection_audiobook(mass, 2, 2, collection="Old saga")
    await add_collection_audiobook(
        mass, 3, 1, "in_progress", collection="Standalone", played_at=200
    )
    await add_collection_audiobook(mass, 4, 1, "finished", collection="New saga", played_at=300)
    await add_collection_audiobook(mass, 5, 2, collection="New saga")

    async def item_ids(**kwargs: Any) -> list[str]:
        items = await mass.music.in_progress_items(include_next_in_collection=True, **kwargs)
        return [item.item_id for item in items]

    with patch(GET_CURRENT_USER, return_value=USER_A):
        merged = await mass.music.in_progress_items(include_next_in_collection=True)
        assert [item.item_id for item in await mass.music.in_progress_items()] == ["3"]
        assert await item_ids(limit=2) == ["5", "3"]
        assert await item_ids(providers=["local_1"]) == ["5", "3", "2"]
        assert await item_ids(providers=["audible_1"]) == []
        assert await item_ids(all_users=True) == ["3"]
        with patch(VISIBLE_MUSIC_SOURCES, return_value={"audible_1"}):
            assert await item_ids() == []
    # the played state of user-a is not the one of user-b
    with patch(GET_CURRENT_USER, return_value=USER_B):
        assert await item_ids() == []

    assert [item.item_id for item in merged] == ["5", "3", "2"]
    assert merged[0].name == "Book 5"
    assert merged[0].image is not None
    assert merged[0].image.path == "cover_5"


async def test_next_in_collection_reads_collections_from_index(mass: MusicAssistant) -> None:
    """The books of all collections come from the index, not from the metadata of each book."""
    plan = await mass.music.database.get_rows_from_query(
        f"EXPLAIN QUERY PLAN {_NEXT_IN_COLLECTION_QUERY}",
        {"userid": "user-a", "collection_instances": ["local_1"]},
        limit=0,
    )

    details = [row["detail"] for row in plan]
    # older SQLite versions do not call an index on an expression covering
    assert {
        "SCAN a USING COVERING INDEX audiobooks_collections_idx",
        "SCAN a USING INDEX audiobooks_collections_idx",
    } & set(details)
    assert not any(detail in ("SCAN a", "SCAN m", "SCAN p") for detail in details)


async def test_in_progress_row_offers_next_in_collection(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in progress row adds the next audiobooks only when asked to, also when browsed."""
    config = Mock(instance_id="recommendations")
    config.get_value.side_effect = {"log_level": "INFO"}.get
    provider = LibraryRecommendationsProvider(
        mass, Mock(domain="recommendations"), config, SUPPORTED_FEATURES
    )
    monkeypatch.setattr(mass.music, "get_visible_provider", lambda *_: provider)
    await add_collection_audiobook(mass, 1, 1, "finished")
    await add_collection_audiobook(mass, 2, 2)
    row = "discover://recommendations/in_progress"
    recommendations = mass.music.recommendations

    rows = await provider.get_recommendations()
    with patch(GET_CURRENT_USER, return_value=USER_A):
        default = await recommendations.get_recommendation_items("recommendations", "in_progress")
        included = await recommendations.get_recommendation_items(
            "recommendations", "in_progress", include_next_in_collection=True
        )
        browsed_default = await mass.music.browse(row)
        browsed = await mass.music.browse(
            f"{row}?providers=local_1&include_next_in_collection=true"
        )

    assert [x.item_id for x in rows if x.supports_include_next_in_collection] == ["in_progress"]
    assert default == []
    assert [item.item_id for item in included] == ["2"]
    # the first browse item is the way back
    assert browsed_default[1:] == []
    assert [item.item_id for item in browsed[1:]] == ["2"]
