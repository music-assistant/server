"""Test browsing the categories of the ARD Sounds provider."""

from collections.abc import Sequence
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import BrowseFolder, Podcast

from music_assistant.providers.ard_audiothek import (
    BROWSE_CATEGORIES,
    CATEGORY_SHOWS_LIMIT,
    SUPPORTED_FEATURES,
    ARDAudiothek,
)
from music_assistant.providers.ard_audiothek.database_queries import (
    editorial_categories_query,
    editorial_category_shows_query,
    organizations_query,
)
from tests.common import use_real_create_task

ROOT = "ard_audiothek://"
HOERBUCH = "urn:ard:page:456250451bf5b187"


def _category(core_id: str, title: str, image: dict[str, Any] | None) -> dict[str, Any]:
    """Return a category as the API lists it."""
    return {"id": "1", "coreId": core_id, "title": title, "image": image}


def _show(core_id: str | None, title: str, episodes: int) -> dict[str, Any]:
    """Return a show of a category as the API lists it."""
    return {
        "coreId": core_id,
        "title": title,
        "synopsis": "A book read aloud.",
        "items": {"totalCount": episodes},
        "publicationService": {
            "title": "WDR 5",
            "genre": None,
            "synopsis": None,
            "homepageUrl": None,
            "socialMediaAccounts": [],
        },
        "editorialCategoriesList": [{"title": "Hörbuch"}],
        "imagesList": [
            {
                "title": None,
                "url": "https://img.example/{width}",
                "width": 400,
                "aspectRatio": "1x1",
            }
        ],
    }


def _provider(answers: dict[Any, dict[str, Any]]) -> tuple[ARDAudiothek, Mock]:
    """Return a provider whose API answers each query with the given data, and the session."""
    config = Mock(instance_id="ard_audiothek--test", enabled=True)
    config.get_value.side_effect = lambda key, default=None: (
        "INFO" if key == "log_level" else default
    )
    provider = ARDAudiothek(Mock(), Mock(domain="ard_audiothek"), config, SUPPORTED_FEATURES)
    provider.mass.cache = Mock(
        get_with_freshness=AsyncMock(return_value=(None, False, False)), set=AsyncMock()
    )
    use_real_create_task(provider.mass)

    async def _execute(query: Any) -> dict[str, Any]:
        return answers[query]

    session = Mock(execute=AsyncMock(side_effect=_execute))
    client = Mock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock())
    provider.get_client = AsyncMock(return_value=client)  # type: ignore[method-assign]
    return provider, session


def _folders(items: Sequence[object]) -> list[BrowseFolder]:
    """Return browse results that must all be folders."""
    assert all(isinstance(item, BrowseFolder) for item in items)
    return [item for item in items if isinstance(item, BrowseFolder)]


async def test_root_starts_with_the_categories() -> None:
    """The categories come first, the organizations follow as before."""
    organizations = {
        "organizations": {
            "nodes": [
                {
                    "coreId": "urn:ard:institution:wdr",
                    "name": "WDR",
                    "title": "WDR",
                    "publicationServicesByOrganizationName": {
                        "nodes": [
                            {"coreId": "urn:ard:publisher:wdr", "title": "WDR", "imagesList": []}
                        ]
                    },
                }
            ]
        }
    }
    provider, _ = _provider({organizations_query: organizations})

    items = _folders(await provider.browse(ROOT))

    assert [item.path for item in items] == [
        ROOT + BROWSE_CATEGORIES,
        ROOT + "urn:ard:institution:wdr",
    ]
    assert items[0].translation_key == BROWSE_CATEGORIES


async def test_categories_are_listed_with_their_picture() -> None:
    """A category shows its square picture, a trimmed name and opens its own folder."""
    categories = {
        "editorialCategories": {
            "nodes": [
                _category(
                    HOERBUCH,
                    "Hörbuch ",
                    {
                        "url": "https://img.example/wide?w={width}",
                        "url1X1": "https://img.example/square?w={width}",
                    },
                ),
                _category(
                    "urn:ard:page:wissen",
                    "Wissen",
                    {"url": "https://img.example/wide?w={width}", "url1X1": None},
                ),
                _category("urn:ard:page:empty", "  ", None),
                _category("urn:ard:page:retro", "Retro", None),
            ]
        }
    }
    provider, _ = _provider({editorial_categories_query: categories})

    items = _folders(await provider.browse(ROOT + BROWSE_CATEGORIES))

    assert [item.name for item in items] == ["Hörbuch", "Wissen", "Retro"]
    assert [item.path for item in items] == [
        f"{ROOT}{BROWSE_CATEGORIES}/{HOERBUCH}",
        f"{ROOT}{BROWSE_CATEGORIES}/urn:ard:page:wissen",
        f"{ROOT}{BROWSE_CATEGORIES}/urn:ard:page:retro",
    ]
    images = [item.image.path if item.image else None for item in items]
    assert images == ["https://img.example/square?w=600", "https://img.example/wide?w=600", None]


async def test_category_lists_its_shows() -> None:
    """A category lists its shows as podcasts and leaves out the ones without episodes."""
    shows = {
        "editorialCategoryByCoreId": {
            "programSets": {
                "nodes": [
                    _show("urn:ard:show:schloss", "Kafka: Das Schloss", 31),
                    _show("urn:ard:show:empty", "Nothing yet", 0),
                    _show(None, "No id", 4),
                ]
            }
        }
    }
    provider, session = _provider({editorial_category_shows_query: shows})

    items = await provider.browse(f"{ROOT}{BROWSE_CATEGORIES}/{HOERBUCH}")

    assert [item.item_id for item in items] == ["urn:ard:show:schloss"]
    podcast = items[0]
    assert isinstance(podcast, Podcast)
    assert podcast.name == "Kafka: Das Schloss"
    assert podcast.total_episodes == 31
    assert editorial_category_shows_query.variable_values == {
        "coreId": HOERBUCH,
        "first": CATEGORY_SHOWS_LIMIT,
    }
    session.execute.assert_awaited_once()


async def test_unknown_category_is_not_found() -> None:
    """A category ARD no longer knows raises instead of showing an empty folder."""
    provider, _ = _provider({editorial_category_shows_query: {"editorialCategoryByCoreId": None}})

    with pytest.raises(MediaNotFoundError):
        await provider.browse(f"{ROOT}{BROWSE_CATEGORIES}/urn:ard:page:gone")
