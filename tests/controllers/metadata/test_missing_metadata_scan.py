"""Tests for the hourly scan collecting the metadata of items that never had theirs collected."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from music_assistant_models.enums import ImageType, ProviderFeature
from music_assistant_models.media_items import (
    Album,
    Artist,
    MediaItemImage,
    MediaItemMetadata,
    Playlist,
    ProviderMapping,
    UniqueList,
)

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


def _mapping(item_id: str, *, in_library: bool = True) -> set[ProviderMapping]:
    """Return a single qobuz provider mapping, in the qobuz library unless told otherwise."""
    return {
        ProviderMapping(
            item_id=item_id,
            provider_domain="qobuz",
            provider_instance="qobuz_1",
            in_library=in_library,
        )
    }


async def _add_album(
    mass: MusicAssistant,
    name: str,
    *,
    last_refresh: int | None = None,
    artwork: bool = False,
    in_library: bool = True,
) -> Album:
    """Add an album row with the given refresh marker, with or without artwork."""
    metadata = MediaItemMetadata(last_refresh=last_refresh)
    if artwork:
        metadata.images = UniqueList(
            [MediaItemImage(type=ImageType.THUMB, path=f"http://img/{name}", provider="qobuz_1")]
        )
    return await mass.music.albums.add_item_to_library(
        Album(
            item_id="0",
            provider="library",
            name=name,
            artists=UniqueList(),
            provider_mappings=_mapping(name, in_library=in_library),
            metadata=metadata,
        )
    )


async def test_scan_refreshes_albums_without_artwork_that_were_never_refreshed(
    mass: MusicAssistant,
) -> None:
    """An album without artwork is refreshed once; one refreshed before or with artwork is not."""
    bare = await _add_album(mass, "Bare")
    await _add_album(mass, "Refreshed", last_refresh=123)
    await _add_album(mass, "Covered", artwork=True)

    with (
        patch.object(mass.metadata, "_update_album_metadata", AsyncMock()) as update_album,
        patch.object(mass.metadata, "_update_artist_metadata", AsyncMock()) as update_artist,
    ):
        await mass.metadata._scan_missing_metadata()

    update_album.assert_awaited_once()
    assert update_album.await_args is not None
    assert update_album.await_args.args[0].item_id == bare.item_id
    assert update_album.await_args.kwargs == {"force_refresh": False}
    update_artist.assert_not_awaited()


async def test_scan_takes_at_most_four_artists_and_four_albums_per_run(
    mass: MusicAssistant,
) -> None:
    """One run refreshes a small batch of each kind, the next run takes the rest."""
    for index in range(6):
        await _add_album(mass, f"Bare {index}")
        await mass.music.artists.add_item_to_library(
            Artist(
                item_id="0",
                provider="library",
                name=f"Artist {index}",
                provider_mappings=_mapping(f"artist{index}"),
            )
        )

    with (
        patch.object(mass.metadata, "_update_album_metadata", AsyncMock()) as update_album,
        patch.object(mass.metadata, "_update_artist_metadata", AsyncMock()) as update_artist,
    ):
        await mass.metadata._scan_missing_metadata()

    assert update_album.await_count == 4
    assert update_artist.await_count == 4


async def test_playlist_refresh_takes_a_batch_of_25(mass: MusicAssistant) -> None:
    """The daily playlist refresh keeps its larger batch."""
    for index in range(26):
        await mass.music.playlists.add_item_to_library(
            Playlist(
                item_id="0",
                provider="library",
                name=f"Playlist {index}",
                owner="Test",
                provider_mappings=_mapping(f"playlist{index}"),
            )
        )

    with patch.object(mass.metadata, "_update_playlist_metadata", AsyncMock()) as update_playlist:
        await mass.metadata._refresh_playlist_metadata_batch()

    assert update_playlist.await_count == 25


async def test_scan_still_refreshes_artists_without_metadata(mass: MusicAssistant) -> None:
    """An artist without images goes through the artist refresh."""
    artist = await mass.music.artists.add_item_to_library(
        Artist(item_id="0", provider="library", name="Radiohead", provider_mappings=_mapping("rh"))
    )

    with (
        patch.object(mass.metadata, "_update_album_metadata", AsyncMock()) as update_album,
        patch.object(mass.metadata, "_update_artist_metadata", AsyncMock()) as update_artist,
    ):
        await mass.metadata._scan_missing_metadata()

    update_artist.assert_awaited_once()
    assert update_artist.await_args is not None
    assert update_artist.await_args.args[0].item_id == artist.item_id
    assert update_artist.await_args.kwargs == {"force_refresh": False}
    update_album.assert_not_awaited()


async def test_scan_skips_items_while_a_metadata_provider_is_rate_limiting(
    mass: MusicAssistant,
) -> None:
    """An artist waits for the next run while an artist metadata provider is rate limiting."""
    artist = await mass.music.artists.add_item_to_library(
        Artist(item_id="0", provider="library", name="Radiohead", provider_mappings=_mapping("rh"))
    )
    album = await _add_album(mass, "Bare")
    limited = MagicMock(supported_features={ProviderFeature.ARTIST_METADATA}, rate_limited=True)
    clear = MagicMock(supported_features={ProviderFeature.ALBUM_METADATA}, rate_limited=False)

    with (
        patch.object(
            type(mass.metadata),
            "providers",
            new_callable=PropertyMock,
            return_value=[limited, clear],
        ),
        patch.object(mass.metadata, "_update_album_metadata", AsyncMock()) as update_album,
        patch.object(mass.metadata, "_update_artist_metadata", AsyncMock()) as update_artist,
    ):
        await mass.metadata._scan_missing_metadata()
        update_artist.assert_not_awaited()
        update_album.assert_awaited_once()
        assert update_album.await_args is not None
        assert update_album.await_args.args[0].item_id == album.item_id

        # once the rate limit is over, the next run picks the skipped artist up
        limited.rate_limited = False
        await mass.metadata._scan_missing_metadata()
        update_artist.assert_awaited_once()
        assert update_artist.await_args is not None
        assert update_artist.await_args.args[0].item_id == artist.item_id


async def test_scan_skips_artists_and_albums_outside_the_library(mass: MusicAssistant) -> None:
    """A row stored only to support a library item is left alone, however bare it is."""
    album = await _add_album(mass, "Bare")
    await _add_album(mass, "Placeholder", in_library=False)
    artist = await mass.music.artists.add_item_to_library(
        Artist(item_id="0", provider="library", name="Radiohead", provider_mappings=_mapping("rh"))
    )
    await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name="Thom Yorke",
            provider_mappings=_mapping("ty", in_library=False),
        )
    )

    with (
        patch.object(mass.metadata, "_update_album_metadata", AsyncMock()) as update_album,
        patch.object(mass.metadata, "_update_artist_metadata", AsyncMock()) as update_artist,
    ):
        await mass.metadata._scan_missing_metadata()

    assert [call.args[0].item_id for call in update_album.await_args_list] == [album.item_id]
    assert [call.args[0].item_id for call in update_artist.await_args_list] == [artist.item_id]


async def test_scan_leaves_an_artist_with_an_image_but_no_description_alone(
    mass: MusicAssistant,
) -> None:
    """The scan only fills in missing images, a missing description waits for the item's refresh."""
    await mass.music.artists.add_item_to_library(
        Artist(
            item_id="0",
            provider="library",
            name="Radiohead",
            provider_mappings=_mapping("rh"),
            metadata=MediaItemMetadata(
                images=UniqueList(
                    [MediaItemImage(type=ImageType.THUMB, path="http://img/rh", provider="qobuz_1")]
                )
            ),
        )
    )

    with patch.object(mass.metadata, "_update_artist_metadata", AsyncMock()) as update_artist:
        await mass.metadata._scan_missing_metadata()

    update_artist.assert_not_awaited()
