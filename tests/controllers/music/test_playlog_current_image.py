"""Tests that the playlog readers show a library item's current image, not the played one."""

from __future__ import annotations

import pytest
from music_assistant_models.enums import ImageType, MediaType
from music_assistant_models.media_items import (
    Album,
    Artist,
    Audiobook,
    MediaItemImage,
    MediaItemMetadata,
    ProviderMapping,
    Track,
    UniqueList,
)

from music_assistant.constants import DB_TABLE_MEDIA_PROGRESS
from music_assistant.helpers.json import serialize_to_json
from music_assistant.mass import MusicAssistant

PROVIDER = "opensubsonic--a"
USER_ID = "user-a"
STALE_PATH = "al-old"
CURRENT_PATH = "al-new"


@pytest.fixture(name="mass")
def mass_fixture(music_mass: MusicAssistant) -> MusicAssistant:
    """Run on a library-only instance: these tests only touch the library."""
    return music_mass


def _thumb(path: str) -> MediaItemImage:
    """Return a thumb image of the provider with this path."""
    return MediaItemImage(type=ImageType.THUMB, path=path, provider=PROVIDER)


def _mappings(item_id: str) -> set[ProviderMapping]:
    """Return an in-library mapping on the test provider."""
    return {
        ProviderMapping(
            item_id=item_id,
            provider_domain="opensubsonic",
            provider_instance=PROVIDER,
            in_library=True,
        )
    }


async def _add_album(mass: MusicAssistant, item_id: str, image_path: str | None) -> Album:
    """Add an album to the library with an optional thumb."""
    metadata = MediaItemMetadata(images=UniqueList([_thumb(image_path)])) if image_path else None
    artist = await mass.music.artists.add_item_to_library(
        Artist(
            item_id=f"ar-{item_id}",
            provider=PROVIDER,
            name=f"Artist {item_id}",
            provider_mappings=_mappings(f"ar-{item_id}"),
        )
    )
    return await mass.music.albums.add_item_to_library(
        Album(
            item_id=item_id,
            provider=PROVIDER,
            name=f"Album {item_id}",
            provider_mappings=_mappings(item_id),
            artists=UniqueList([artist]),
            metadata=metadata or MediaItemMetadata(),
        )
    )


async def _add_playlog(
    mass: MusicAssistant,
    media_type: MediaType,
    item_id: str,
    stored_path: str,
    *,
    provider: str = "library",
    timestamp: int = 2000,
    fully_played: bool = True,
) -> None:
    """Insert a playlog row holding a stored image."""
    await mass.music.database.insert(
        DB_TABLE_MEDIA_PROGRESS,
        {
            "item_id": item_id,
            "provider": provider,
            "media_type": media_type.value,
            "name": f"Item {item_id}",
            "image": serialize_to_json(_thumb(stored_path).to_dict()),
            "timestamp": timestamp,
            "fully_played": fully_played,
            "seconds_played": 180,
            "userid": USER_ID,
            "user_initiated": True,
        },
    )


async def test_recently_played_library_row_shows_current_image(mass: MusicAssistant) -> None:
    """A library row shows the image the item has now, not the one stored when it was played."""
    album = await _add_album(mass, "al-1", CURRENT_PATH)
    await _add_playlog(mass, MediaType.ALBUM, album.item_id, STALE_PATH)

    result = await mass.music.recently_played(
        limit=0, media_types=[MediaType.ALBUM], userid=USER_ID
    )

    assert [item.image.path for item in result if item.image] == [CURRENT_PATH]


async def test_recently_played_provider_row_shows_current_library_image(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A play logged under a provider id shows the image of the library item it maps to."""
    monkeypatch.setattr(mass.music, "get_active_provider_instances", lambda: [PROVIDER])
    await _add_album(mass, "al-2", CURRENT_PATH)
    await _add_playlog(mass, MediaType.ALBUM, "al-2", STALE_PATH, provider=PROVIDER)

    result = await mass.music.recently_played(
        limit=0, media_types=[MediaType.ALBUM], userid=USER_ID
    )

    assert [(item.provider, item.image.path) for item in result if item.image] == [
        (PROVIDER, CURRENT_PATH)
    ]


async def test_recently_played_keeps_stored_image_without_current_one(
    mass: MusicAssistant,
) -> None:
    """A library item without an image falls back to the one stored in the playlog."""
    album = await _add_album(mass, "al-3", None)
    await _add_playlog(mass, MediaType.ALBUM, album.item_id, STALE_PATH)

    result = await mass.music.recently_played(
        limit=0, media_types=[MediaType.ALBUM], userid=USER_ID
    )

    assert [item.image.path for item in result if item.image] == [STALE_PATH]


async def test_recently_played_keeps_stored_image_outside_the_library(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider play with no library item keeps its stored image."""
    monkeypatch.setattr(mass.music, "get_active_provider_instances", lambda: [PROVIDER])
    await _add_playlog(mass, MediaType.ALBUM, "not-in-library", STALE_PATH, provider=PROVIDER)

    result = await mass.music.recently_played(
        limit=0, media_types=[MediaType.ALBUM], userid=USER_ID
    )

    assert [item.image.path for item in result if item.image] == [STALE_PATH]


async def test_recently_played_tracks_show_current_image(mass: MusicAssistant) -> None:
    """A track shows the current cover of its album."""
    album = await _add_album(mass, "al-4", CURRENT_PATH)
    track = await mass.music.tracks.add_item_to_library(
        Track(
            item_id="tr-4",
            provider=PROVIDER,
            name="Track 4",
            provider_mappings=_mappings("tr-4"),
            artists=album.artists,
            album=album,
            disc_number=1,
            track_number=1,
        )
    )
    await _add_playlog(mass, MediaType.TRACK, track.item_id, STALE_PATH)

    result = await mass.music.recently_played_tracks(
        limit=0, played_after_timestamp=0, userid=USER_ID
    )

    assert [played.track.image.path for played in result if played.track.image] == [CURRENT_PATH]


async def test_in_progress_items_show_current_image(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An audiobook in progress shows the image it has now."""
    monkeypatch.setattr(mass.music, "get_active_provider_instances", lambda: [PROVIDER])
    book = await mass.music.audiobooks.add_item_to_library(
        Audiobook(
            item_id="ab-5",
            provider=PROVIDER,
            name="Book 5",
            provider_mappings=_mappings("ab-5"),
            metadata=MediaItemMetadata(images=UniqueList([_thumb(CURRENT_PATH)])),
        )
    )
    await _add_playlog(mass, MediaType.AUDIOBOOK, book.item_id, STALE_PATH, fully_played=False)

    result = await mass.music.in_progress_items(limit=10)

    assert [item.image.path for item in result if item.image] == [CURRENT_PATH]


async def test_playlog_name_and_image_are_the_played_ones(mass: MusicAssistant) -> None:
    """The name and image of a play are returned as stored, only for exactly that item."""
    await _add_playlog(mass, MediaType.PLAYLIST, "pl-1", STALE_PATH, provider=PROVIDER)
    get_name_and_image = mass.music.get_playlog_name_and_image

    assert await get_name_and_image("pl-1", PROVIDER, MediaType.PLAYLIST) == (
        "Item pl-1",
        _thumb(STALE_PATH),
    )
    assert await get_name_and_image("pl-2", PROVIDER, MediaType.PLAYLIST) is None
    assert await get_name_and_image("pl-1", "opensubsonic--b", MediaType.PLAYLIST) is None
    assert await get_name_and_image("pl-1", PROVIDER, MediaType.ALBUM) is None
