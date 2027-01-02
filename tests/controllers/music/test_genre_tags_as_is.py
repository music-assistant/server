"""Tests for the option that uses genre tags as they are, without the curated genre catalog."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import (
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_ALBUMS,
    DB_TABLE_GENRE_MEDIA_ITEM_MAPPING,
    DB_TABLE_PROVIDER_MAPPINGS,
    DB_TABLE_TRACKS,
    DEFAULT_PODCAST_GENRE_MAPPING,
)
from music_assistant.controllers.music.constants import (
    CONF_GENRE_REBUILD_DUE,
    CONF_KEEP_REMASTERS_APART,
    CONF_USE_GENRE_TAGS_AS_IS,
)
from tests.controllers.music.test_genres import (
    _add_test_album,
    _add_test_podcast,
    _add_test_track,
    _make_genre,
    _set_podcast_genres,
)

if TYPE_CHECKING:
    from music_assistant_models.media_items import Genre

    from music_assistant.controllers.music.media.genres import GenreController
    from music_assistant.mass import MusicAssistant

CATALOG_HIP_HOP = "hip hop"
CATALOG_POP = "pop"
RAP_TAG = "Rap"
# an alias of the catalog Hip Hop genre
HIP_HOP_ALIAS_TAG = "Cloud Rap"
USER_GENRE = "Mine"


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant) -> MusicAssistant:
    """Return a library-only instance."""
    return music_mass


@pytest.fixture(name="genres")
def genres_fixture(mass: MusicAssistant) -> GenreController:
    """Return the genre controller, with the background scan queue replaced by a mock."""
    mass.music.genres._queue_genre_mapping_scan_task = MagicMock()  # type: ignore[method-assign]
    return mass.music.genres


async def _set_as_is(mass: MusicAssistant, value: bool) -> None:
    await mass.config.save_core_config("music", {CONF_USE_GENRE_TAGS_AS_IS: value})


async def _tagged_album(mass: MusicAssistant, name: str, tags: list[str]) -> int:
    """Add an album carrying the given genre tags."""
    album = await _add_test_album(mass, name)
    await mass.music.database.execute(
        f"UPDATE {DB_TABLE_ALBUMS} SET metadata = json_set(metadata, '$.genres', json(:genres)) "
        "WHERE item_id = :id",
        {"genres": json.dumps(tags), "id": int(album.item_id)},
    )
    await mass.music.database.commit()
    return int(album.item_id)


async def _genre_names(genres: GenreController, album_id: int) -> set[str]:
    mapped = await genres.get_genres_for_media_item(MediaType.ALBUM, album_id)
    return {genre.name for genre in mapped}


async def _all_genre_names(genres: GenreController) -> set[str]:
    return {g.name for g in await genres.library_items(limit=0, hide_empty=False)}


async def _genre_by_name(genres: GenreController, name: str) -> Genre:
    return next(g for g in await genres.library_items(limit=0, hide_empty=False) if g.name == name)


async def test_curated_folds_a_rap_tag_into_hip_hop(genres: GenreController) -> None:
    """With the setting off, the catalog alias sends a Rap tag to Hip-Hop."""
    found = await genres._find_genres_for_alias(RAP_TAG, None)

    hip_hop = await genres.get_library_item(found[0])
    assert len(found) == 1
    assert hip_hop.name == CATALOG_HIP_HOP


async def test_as_tagged_makes_rap_its_own_genre(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """With the setting on, a Rap tag becomes a genre of its own."""
    await _set_as_is(mass, True)

    found = await genres._find_genres_for_alias(RAP_TAG, None)

    rap = await genres.get_library_item(found[0])
    assert len(found) == 1
    assert rap.name == RAP_TAG


async def test_as_tagged_matches_a_genre_by_primary_name(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """A tag equal to an existing genre's primary name maps to that genre."""
    await _set_as_is(mass, True)
    existing = await genres.add_item_to_library(_make_genre("Garage"))

    assert await genres._find_genres_for_alias("garage", None) == [int(existing.item_id)]


async def test_as_tagged_writes_no_aliases(mass: MusicAssistant, genres: GenreController) -> None:
    """The scanners leave the aliases of existing genres alone while the setting is on."""
    hip_hop_before = await genres.get_library_item(
        (await _genre_by_name(genres, CATALOG_HIP_HOP)).item_id
    )
    await _set_as_is(mass, True)
    album_id = await _tagged_album(mass, "Album", [CATALOG_HIP_HOP, RAP_TAG])

    await genres._bulk_scan_media_genres()
    await genres._bulk_scan_unmapped_genres()

    assert await _genre_names(genres, album_id) == {CATALOG_HIP_HOP, RAP_TAG}
    hip_hop = await genres.get_library_item(hip_hop_before.item_id)
    assert hip_hop.genre_aliases == hip_hop_before.genre_aliases
    rap = await genres.get_library_item((await _genre_by_name(genres, RAP_TAG)).item_id)
    assert rap.genre_aliases == {RAP_TAG}


async def test_as_tagged_sync_ignores_aliases(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """The sync fast path does not resolve a tag through a cached alias lookup."""
    album_id = await _tagged_album(mass, "Album", [])
    await genres.sync_media_item_genres(MediaType.ALBUM, album_id, {RAP_TAG})
    assert await _genre_names(genres, album_id) == {CATALOG_HIP_HOP}

    await _set_as_is(mass, True)
    await genres.sync_media_item_genres(MediaType.ALBUM, album_id, {RAP_TAG})

    assert await _genre_names(genres, album_id) == {RAP_TAG}


async def test_as_tagged_restore_seeds_nothing(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """A partial restore is refused and a full restore seeds nothing while the setting is on."""
    await _set_as_is(mass, True)

    with pytest.raises(InvalidDataError):
        await genres.restore_default_genres(full_restore=False)
    assert await genres.restore_default_genres(full_restore=True) == []

    assert await genres.library_count() == 0


async def test_full_restore_as_tagged_rebuilds_from_the_tags(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """A full restore while the setting is on wipes the genres and maps the tags again."""
    album_id = await _tagged_album(mass, "Album", [RAP_TAG])
    await _set_as_is(mass, True)

    await genres.restore_default_genres(full_restore=True)

    assert await _genre_names(genres, album_id) == {RAP_TAG}
    assert await _all_genre_names(genres) == {RAP_TAG}


async def test_switching_wipes_and_rebuilds_in_both_directions(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """Each switch wipes all genre data and rebuilds it from the tags, seeding only when off."""
    catalog_names = await _all_genre_names(genres)
    tagged_id = await _tagged_album(mass, "Tagged", [RAP_TAG])
    manual_id = await _tagged_album(mass, "Manual", [])
    excluded_id = await _tagged_album(mass, "Excluded", [HIP_HOP_ALIAS_TAG])
    pop = await _genre_by_name(genres, CATALOG_POP)
    hip_hop = await _genre_by_name(genres, CATALOG_HIP_HOP)
    await genres.add_item_to_library(_make_genre(USER_GENRE))
    await genres.add_media_mapping(pop.item_id, MediaType.ALBUM, manual_id)
    await genres.exclude_genre_from_media_item(hip_hop.item_id, MediaType.ALBUM, excluded_id)
    await genres._bulk_scan_media_genres()
    assert await _genre_names(genres, tagged_id) == {CATALOG_HIP_HOP}
    assert await _genre_names(genres, excluded_id) == set()

    await _set_as_is(mass, True)
    genres._queue_genre_mapping_scan_task.assert_called_once()  # type: ignore[attr-defined]
    await genres._scan_genre_mappings()

    assert await _genre_names(genres, tagged_id) == {RAP_TAG}
    assert await _genre_names(genres, manual_id) == set()
    assert await _genre_names(genres, excluded_id) == {HIP_HOP_ALIAS_TAG}
    assert await _all_genre_names(genres) == {RAP_TAG, HIP_HOP_ALIAS_TAG}
    assert await genres.get_global_genre_exclusions() == []
    assert not genres._rebuild_pending

    await genres.add_item_to_library(_make_genre(USER_GENRE))
    await _set_as_is(mass, False)
    await genres._scan_genre_mappings()

    assert await _genre_names(genres, tagged_id) == {CATALOG_HIP_HOP}
    assert await _genre_names(genres, manual_id) == set()
    assert await _genre_names(genres, excluded_id) == {CATALOG_HIP_HOP}
    assert await _all_genre_names(genres) == catalog_names


async def test_an_unrelated_config_change_does_not_queue_the_rebuild(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """Only a change of the tags-as-is setting rebuilds the genre library."""
    await mass.config.save_core_config("music", {CONF_KEEP_REMASTERS_APART: True})

    genres._queue_genre_mapping_scan_task.assert_not_called()  # type: ignore[attr-defined]
    assert not genres._rebuild_pending


async def test_a_fresh_install_seeds_no_genres_while_tags_are_used_as_is(
    mass: MusicAssistant,
) -> None:
    """The first database setup with the setting on leaves the genre catalog empty."""
    await mass.music.database.close()
    (Path(mass.storage_path) / "library.db").unlink()
    mass.music.use_genre_tags_as_is = True

    await mass.music._setup_database()

    assert await mass.music.genres.library_count() == 0


async def test_a_fresh_install_seeds_the_catalog_while_the_setting_is_off(
    mass: MusicAssistant,
) -> None:
    """The first database setup with the setting off seeds the default genres."""
    await mass.music.database.close()
    (Path(mass.storage_path) / "library.db").unlink()

    await mass.music._setup_database()

    assert await mass.music.genres.library_count() > 0


async def test_switching_while_a_scan_runs_does_not_queue_another(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """A running scan is not raced: the rebuild is left for the next scan."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(genres), "_genre_scan_running", True)
        await _set_as_is(mass, True)

    genres._queue_genre_mapping_scan_task.assert_not_called()  # type: ignore[attr-defined]
    assert genres._rebuild_pending


async def test_alias_based_actions_are_refused_while_tags_are_used_as_is(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """Adding an alias, promoting one and merging genres raise while the setting is on."""
    first = await genres.add_item_to_library(_make_genre("First"))
    second = await genres.add_item_to_library(_make_genre("Second"))
    await _set_as_is(mass, True)

    with pytest.raises(InvalidDataError) as err:
        await genres.add_alias(first.item_id, "Alias")
    assert err.value.translation_owner == "core.music"
    with pytest.raises(InvalidDataError):
        await genres.promote_alias_to_genre(first.item_id, "Alias")
    with pytest.raises(InvalidDataError):
        await genres.merge_genres([second.item_id], first.item_id)


async def test_a_switch_during_a_rebuild_is_not_lost(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """A flag set again while the rebuild runs makes the scan go around once more."""
    await _set_as_is(mass, True)
    calls = 0
    real_rebuild = genres._rebuild_genre_library

    async def rebuild_and_switch_again() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            genres._rebuild_pending = True
        await real_rebuild()

    with patch.object(genres, "_rebuild_genre_library", rebuild_and_switch_again):
        await genres._scan_genre_mappings()

    assert calls == 2
    assert not genres._rebuild_pending


async def test_a_failed_rebuild_keeps_the_flag(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """The rebuild stays due when it fails."""
    await _set_as_is(mass, True)

    with patch.object(genres, "_rebuild_genre_library", AsyncMock(side_effect=OSError)):
        await genres._scan_genre_mappings()

    assert genres._rebuild_pending


async def test_a_pending_rebuild_is_queued_again_at_startup(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """The due flag survives in the config, and resuming it queues the scan."""
    await _set_as_is(mass, True)
    genres._queue_genre_mapping_scan_task.reset_mock()  # type: ignore[attr-defined]

    genres.resume_pending_rebuild()

    genres._queue_genre_mapping_scan_task.assert_called_once()  # type: ignore[attr-defined]
    assert mass.config.get_raw_core_config_value("music", CONF_GENRE_REBUILD_DUE, False) is True


async def test_derived_mappings_come_back_after_the_rebuild(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """The album of a tagged track gets its derived mapping again, now to the as-tagged genre."""
    instance_id = "fs_local_instance_rebuild"
    track = await _add_test_track(mass, "Track")
    album = await _add_test_album(mass, "Album")
    track_id, album_id = int(track.item_id), int(album.item_id)
    await mass.music.database.execute(
        f"UPDATE {DB_TABLE_TRACKS} SET metadata = json_set(metadata, '$.genres', json(:genres)) "
        "WHERE item_id = :id",
        {"genres": json.dumps([RAP_TAG]), "id": track_id},
    )
    await mass.music.database.insert(
        DB_TABLE_ALBUM_TRACKS,
        {"track_id": track_id, "album_id": album_id, "disc_number": 1, "track_number": 1},
    )
    await mass.music.database.insert(
        DB_TABLE_PROVIDER_MAPPINGS,
        {
            "media_type": "track",
            "item_id": track_id,
            "provider_domain": "filesystem_local",
            "provider_instance": instance_id,
            "provider_item_id": f"track_{track_id}",
        },
    )
    await mass.music.database.commit()
    provider = MagicMock()
    provider.domain = "filesystem_local"
    provider.instance_id = instance_id

    with (
        patch.object(
            type(mass.music), "providers", new_callable=PropertyMock, return_value=[provider]
        ),
        patch.object(mass.config, "get_provider_config_value", new=AsyncMock(return_value=True)),
    ):
        await genres._bulk_scan_media_genres()
        assert await _genre_names(genres, album_id) == {CATALOG_HIP_HOP}
        await _set_as_is(mass, True)
        await genres._scan_genre_mappings()

    rows = await mass.music.database.get_rows_from_query(
        f"SELECT is_derived FROM {DB_TABLE_GENRE_MEDIA_ITEM_MAPPING} "
        "WHERE media_id = :mid AND media_type = 'album'",
        {"mid": album_id},
        limit=0,
    )
    assert [row["is_derived"] for row in rows] == [1]
    assert await _genre_names(genres, album_id) == {RAP_TAG}


async def test_a_podcast_tag_becomes_a_genre_of_the_podcast_taxonomy(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """In as-tagged mode a podcast alias tag gets its own podcast genre, not the music one."""
    entry = next(e for e in DEFAULT_PODCAST_GENRE_MAPPING if e.get("aliases"))
    tag = entry["aliases"][0]
    podcast = await _add_test_podcast(mass, "Podcast")
    await _set_podcast_genres(mass, int(podcast.item_id), [tag])
    await _set_as_is(mass, True)

    await genres._scan_genre_mappings()

    mapped = await genres.get_genres_for_media_item(MediaType.PODCAST, podcast.item_id)
    assert [(g.name, g.content_type) for g in mapped] == [(tag, MediaType.PODCAST)]


async def test_as_tagged_mapped_genres_appear_in_default_listing_count_and_search(
    mass: MusicAssistant, genres: GenreController
) -> None:
    """Mapped as-tagged genres show up in default listing, library_count, and search."""
    await _tagged_album(mass, "Album", [RAP_TAG, HIP_HOP_ALIAS_TAG])
    await _set_as_is(mass, True)
    await genres._scan_genre_mappings()

    items = await genres.library_items(limit=0)
    assert {g.name for g in items} == {RAP_TAG, HIP_HOP_ALIAS_TAG}
    assert await genres.library_count() == 2

    literal = await genres.search(HIP_HOP_ALIAS_TAG, "library")
    assert [g.name for g in literal] == [HIP_HOP_ALIAS_TAG]
    tolerant = await genres.search_library_tolerant("Clood Rap")
    assert [g.name for g in tolerant] == [HIP_HOP_ALIAS_TAG]
