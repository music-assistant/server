"""Tests for the metadata enrichment steps and their resilience to provider failures."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import aiohttp
import pytest
from music_assistant_models.enums import (
    AlbumType,
    ArtistEntityType,
    ExternalID,
    ImageType,
    MediaType,
    ProviderFeature,
)
from music_assistant_models.errors import (
    InvalidDataError,
    MediaNotFoundError,
    ProviderUnavailableError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    ItemMapping,
    MediaItemImage,
    ProviderMapping,
    Track,
)
from music_assistant_models.media_items.metadata import (
    LifeSpan,
    MediaItemLyrics,
    MediaItemLyricsLine,
    MediaItemMetadata,
)
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import VARIOUS_ARTISTS_MBID
from music_assistant.controllers.cache import BYPASS_CACHE
from music_assistant.controllers.cache.controller import CacheController
from music_assistant.controllers.metadata.constants import (
    CONF_ENABLE_ONLINE_METADATA,
    REFRESH_INTERVAL,
    REFRESH_RETRY_INTERVAL,
)
from music_assistant.controllers.metadata.enrichment import MetadataEnrichmentMixin
from music_assistant.controllers.music.helpers import fill_track_from_recording
from music_assistant.controllers.music.listing_cache import Listing
from music_assistant.providers.musicbrainz.models import (
    MusicBrainzArtist,
    MusicBrainzBarcodeRelease,
    MusicBrainzLifeSpan,
    MusicBrainzRecording,
    MusicBrainzRelation,
    MusicBrainzRelease,
    MusicBrainzReleaseGroup,
    MusicBrainzUrl,
)
from music_assistant.providers.musicbrainz.provider import IdentifiedArtist

_ENRICHMENT_TIME = "music_assistant.controllers.metadata.enrichment.time"
NOW = 1_700_000_000
# the provider method and metadata feature each refreshed media type is enriched through
_REFRESHES = {
    MediaType.ARTIST: (ProviderFeature.ARTIST_METADATA, "get_artist_metadata"),
    MediaType.ALBUM: (ProviderFeature.ALBUM_METADATA, "get_album_metadata"),
    MediaType.TRACK: (ProviderFeature.TRACK_METADATA, "get_track_metadata"),
}


def _online_metadata_only(key: str, *_args: Any, **_kwargs: Any) -> bool:
    """Config stub: only online metadata is enabled (prefer-local-genres off)."""
    return key == CONF_ENABLE_ONLINE_METADATA


def _metadata_provider(name: str, feature: ProviderFeature) -> MagicMock:
    """Return a mock metadata provider advertising a single metadata feature."""
    provider = MagicMock()
    provider.name = name
    provider.priority = 0
    provider.supported_features = {feature}
    provider.is_local = False
    return provider


DISCOGS_ID = (ExternalID.DISCOGS, "4321")


def _enrichment(musicbrainz: MagicMock | None = None) -> MetadataEnrichmentMixin:
    """
    Return an enrichment mixin with its library and providers stubbed.

    :param musicbrainz: The MusicBrainz provider, or None when none is loaded.
    """
    enrichment = MetadataEnrichmentMixin()
    enrichment.logger = MagicMock()
    enrichment.mass = MagicMock()
    enrichment.config = MagicMock()
    enrichment.config.get_value = _online_metadata_only
    enrichment.preferred_language = "en"  # type: ignore[misc]
    enrichment.language_changed = 0  # type: ignore[misc]
    enrichment.providers = []  # type: ignore[misc]
    enrichment.link_providers_via_musicbrainz = True  # type: ignore[misc]
    # every music provider resolves to a stub, MusicBrainz only when it is loaded
    enrichment.mass.get_provider = MagicMock(
        side_effect=lambda domain, **_kwargs: (
            musicbrainz if domain == "musicbrainz" else MagicMock()
        )
    )
    music = enrichment.mass.music
    for controller in (music.artists, music.albums, music.tracks):
        controller.update_item_in_library = AsyncMock()
        controller.replace_metadata = AsyncMock()
        controller.link_musicbrainz_mappings = AsyncMock(return_value=[])
    music.get_controller.return_value.set_external_ids = AsyncMock()
    music.artists.merge_library_artists_by_mbid = AsyncMock(return_value=1)
    music.tracks.merge_recording_duplicates = AsyncMock(return_value=set())
    music.tracks.get_library_track_albums = AsyncMock(return_value=[])
    music.albums.get_library_album_tracks = AsyncMock(return_value=[])
    music.albums.link_album_tracks = AsyncMock()
    music.genres.has_derived_genre_mappings = AsyncMock(return_value=False)
    music.genres.has_propagatable_track_genres = AsyncMock(return_value=False)
    return enrichment


def _mass(enrichment: MetadataEnrichmentMixin) -> MagicMock:
    """Return the stubbed MusicAssistant instance of an enrichment mixin."""
    return cast("MagicMock", enrichment.mass)


def _stored_ids(enrichment: MetadataEnrichmentMixin) -> AsyncMock:
    """Return the stub that stores a library item's external ids in place of its old ones."""
    return cast("AsyncMock", _mass(enrichment).music.get_controller.return_value.set_external_ids)


def _stored_item(enrichment: MetadataEnrichmentMixin, item: Album | Artist) -> None:
    """Let the library hold the given item, as stored now."""
    _mass(enrichment).music.get_controller.return_value.get_library_item = AsyncMock(
        return_value=item
    )


def _logger(enrichment: MetadataEnrichmentMixin) -> MagicMock:
    """Return the stubbed logger of an enrichment mixin."""
    return cast("MagicMock", enrichment.logger)


@pytest.mark.asyncio
async def test_album_enrichment_survives_provider_error() -> None:
    """A raising album metadata provider is logged and skipped; later providers still run."""
    enrichment = _enrichment()

    boom = _metadata_provider("boom", ProviderFeature.ALBUM_METADATA)
    boom.get_album_metadata = AsyncMock(side_effect=ValueError("bad payload"))
    good = _metadata_provider("good", ProviderFeature.ALBUM_METADATA)
    good.get_album_metadata = AsyncMock(return_value=None)
    enrichment.providers = [boom, good]  # type: ignore[misc]

    album = Album(
        item_id="1",
        provider="library",
        name="Test Album",
        provider_mappings=set(),
        metadata=MediaItemMetadata(),
    )

    # an unexpected provider error must not abort enrichment
    with patch(_ENRICHMENT_TIME, return_value=NOW):
        await enrichment._update_album_metadata(album, force_refresh=True)

    boom.get_album_metadata.assert_awaited_once()
    good.get_album_metadata.assert_awaited_once()  # loop continued past the failing provider
    _logger(enrichment).warning.assert_called_once()
    _mass(enrichment).music.albums.update_item_in_library.assert_awaited_once()
    assert album.metadata.last_refresh == NOW


@pytest.mark.asyncio
async def test_album_enrichment_backfills_external_ids() -> None:
    """External ids fetched from the provider item (e.g. a barcode) reach the album."""
    enrichment = _enrichment()

    prov_item = Album(
        item_id="prov1",
        provider="spotify_1",
        name="Test Album",
        provider_mappings=set(),
        external_ids={(ExternalID.BARCODE, "0602577915181")},
        metadata=MediaItemMetadata(),
    )
    _mass(enrichment).music.albums.get_provider_item = AsyncMock(return_value=prov_item)

    album = Album(
        item_id="1",
        provider="library",
        name="Test Album",
        provider_mappings={
            ProviderMapping(
                item_id="prov1", provider_domain="spotify", provider_instance="spotify_1"
            )
        },
        metadata=MediaItemMetadata(),
    )

    await enrichment._update_album_metadata(album, force_refresh=True)

    assert (ExternalID.BARCODE, "0602577915181") in album.external_ids


@pytest.mark.asyncio
async def test_album_enrichment_backfills_missing_artists() -> None:
    """An album added sparsely without artists gets them backfilled from the provider item."""
    enrichment = _enrichment()
    prov_artist = ItemMapping(
        item_id="art1",
        provider="ytmusic_1",
        name="Test Artist",
        media_type=MediaType.ARTIST,
    )
    prov_item = Album(
        item_id="prov1",
        provider="ytmusic_1",
        name="Test Album",
        provider_mappings=set(),
        artists=UniqueList([prov_artist]),
        metadata=MediaItemMetadata(),
    )
    _mass(enrichment).music.albums.get_provider_item = AsyncMock(return_value=prov_item)

    album = Album(
        item_id="1",
        provider="library",
        name="Test Album",
        provider_mappings={
            ProviderMapping(
                item_id="prov1", provider_domain="ytmusic", provider_instance="ytmusic_1"
            )
        },
        metadata=MediaItemMetadata(),
    )

    await enrichment._update_album_metadata(album, force_refresh=True)

    assert list(album.artists) == [prov_artist]


@pytest.mark.asyncio
async def test_album_enrichment_preserves_existing_artists() -> None:
    """Existing album artists are not overwritten by the provider item during enrichment."""
    enrichment = _enrichment()
    existing_artist = Artist(
        item_id="lib_art1",
        provider="library",
        name="Existing Artist",
        provider_mappings=set(),
    )
    prov_artist = ItemMapping(
        item_id="art2",
        provider="ytmusic_1",
        name="Provider Artist",
        media_type=MediaType.ARTIST,
    )
    prov_item = Album(
        item_id="prov1",
        provider="ytmusic_1",
        name="Test Album",
        provider_mappings=set(),
        artists=UniqueList([prov_artist]),
        metadata=MediaItemMetadata(),
    )
    _mass(enrichment).music.albums.get_provider_item = AsyncMock(return_value=prov_item)

    album = Album(
        item_id="1",
        provider="library",
        name="Test Album",
        artists=UniqueList([existing_artist]),
        provider_mappings={
            ProviderMapping(
                item_id="prov1", provider_domain="ytmusic", provider_instance="ytmusic_1"
            )
        },
        metadata=MediaItemMetadata(),
    )

    await enrichment._update_album_metadata(album, force_refresh=True)

    assert list(album.artists) == [existing_artist]


@pytest.mark.asyncio
async def test_track_enrichment_survives_provider_error() -> None:
    """A raising track metadata provider is logged and skipped; later providers still run."""
    enrichment = _enrichment()

    boom = _metadata_provider("boom", ProviderFeature.TRACK_METADATA)
    boom.get_track_metadata = AsyncMock(side_effect=ValueError("bad payload"))
    good = _metadata_provider("good", ProviderFeature.TRACK_METADATA)
    good.get_track_metadata = AsyncMock(return_value=None)
    enrichment.providers = [boom, good]  # type: ignore[misc]

    track = Track(
        item_id="1",
        provider="library",
        name="Test Track",
        provider_mappings=set(),
        metadata=MediaItemMetadata(),
    )

    with patch(_ENRICHMENT_TIME, return_value=NOW):
        await enrichment._update_track_metadata(track, force_refresh=True)

    boom.get_track_metadata.assert_awaited_once()
    good.get_track_metadata.assert_awaited_once()
    _logger(enrichment).warning.assert_called_once()
    _mass(enrichment).music.tracks.update_item_in_library.assert_awaited_once()
    assert track.metadata.last_refresh == NOW


def _lyrics_provider(lyrics: MediaItemMetadata | Exception | None) -> MagicMock:
    """Return a mock metadata provider that looks up lyrics, such as LRCLIB."""
    provider = _metadata_provider("lyrics", ProviderFeature.TRACK_METADATA)
    provider.supported_features.add(ProviderFeature.LYRICS)
    if isinstance(lyrics, Exception):
        provider.get_track_metadata = AsyncMock(side_effect=lyrics)
    else:
        # like LRCLIB, a track that already has synchronized lyrics is not looked up
        provider.get_track_metadata = AsyncMock(
            side_effect=lambda track: None if track.metadata.lrc_lyrics else lyrics
        )
    return provider


def _track_with_lyrics(
    lyrics: str | None,
    lrc_lyrics: str | None,
    *mappings: ProviderMapping,
    word_lyrics: list[MediaItemLyrics] | None = None,
) -> Track:
    """Return a library track with the given stored lyrics and provider mappings."""
    return Track(
        item_id="1",
        provider="library",
        name="Test Track",
        provider_mappings=set(mappings),
        metadata=MediaItemMetadata(lyrics=lyrics, lrc_lyrics=lrc_lyrics, word_lyrics=word_lyrics),
    )


def _replaced_lyrics(enrichment: MetadataEnrichmentMixin) -> AsyncMock:
    """Return the stub that writes lyrics over the stored ones."""
    return cast("AsyncMock", _mass(enrichment).music.tracks.replace_metadata)


@pytest.mark.asyncio
async def test_forced_track_refresh_looks_up_the_lyrics_again() -> None:
    """A forced refresh drops the stored lyrics and stores the ones looked up uncached."""
    enrichment = _enrichment()
    enrichment.providers = [  # type: ignore[misc]
        _lyrics_provider(MediaItemMetadata(lrc_lyrics="[00:01.00]fixed"))
    ]
    track = _track_with_lyrics("wrong", "[00:01.00]wrong")

    await enrichment._update_track_metadata(track, force_refresh=True)

    _mass(enrichment).cache.handle_refresh.assert_any_call(True)
    _replaced_lyrics(enrichment).assert_awaited_once_with(
        "1",
        {
            "lyrics": None,
            "lrc_lyrics": "[00:01.00]fixed",
            "word_lyrics": None,
        },
    )
    assert (track.metadata.lyrics, track.metadata.lrc_lyrics) == (None, "[00:01.00]fixed")


def _word_document() -> list[MediaItemLyrics]:
    return [MediaItemLyrics(lines=[MediaItemLyricsLine(text="wrong", start=1.0)])]


@pytest.mark.asyncio
async def test_forced_refresh_with_changed_line_lyrics_clears_word_lyrics() -> None:
    """A corrected line-synced lyric does not restore the old word document."""
    enrichment = _enrichment()
    enrichment.providers = [  # type: ignore[misc]
        _lyrics_provider(MediaItemMetadata(lrc_lyrics="[00:01.00]fixed"))
    ]
    track = _track_with_lyrics(None, "[00:01.00]wrong", word_lyrics=_word_document())

    await enrichment._update_track_metadata(track, force_refresh=True)

    _replaced_lyrics(enrichment).assert_awaited_once_with(
        "1",
        {
            "lyrics": None,
            "lrc_lyrics": "[00:01.00]fixed",
            "word_lyrics": None,
        },
    )
    assert track.metadata.word_lyrics is None


@pytest.mark.asyncio
async def test_forced_refresh_with_changed_plain_lyrics_clears_word_lyrics() -> None:
    """A corrected plain lyric does not restore the old word document."""
    enrichment = _enrichment()
    enrichment.providers = [  # type: ignore[misc]
        _lyrics_provider(MediaItemMetadata(lyrics="fixed"))
    ]
    track = _track_with_lyrics("wrong", None, word_lyrics=_word_document())

    await enrichment._update_track_metadata(track, force_refresh=True)

    _replaced_lyrics(enrichment).assert_awaited_once_with(
        "1",
        {
            "lyrics": "fixed",
            "lrc_lyrics": None,
            "word_lyrics": None,
        },
    )
    assert track.metadata.word_lyrics is None


@pytest.mark.asyncio
async def test_forced_refresh_with_unchanged_line_lyrics_keeps_word_lyrics() -> None:
    """A refresh that finds the same line lyric keeps the stored word document."""
    enrichment = _enrichment()
    enrichment.providers = [  # type: ignore[misc]
        _lyrics_provider(MediaItemMetadata(lrc_lyrics="[00:01.00]same"))
    ]
    word_lyrics = _word_document()
    track = _track_with_lyrics(None, "[00:01.00]same", word_lyrics=word_lyrics)

    await enrichment._update_track_metadata(track, force_refresh=True)

    _replaced_lyrics(enrichment).assert_awaited_once_with(
        "1",
        {
            "lyrics": None,
            "lrc_lyrics": "[00:01.00]same",
            "word_lyrics": word_lyrics,
        },
    )
    assert track.metadata.word_lyrics == word_lyrics


@pytest.mark.asyncio
async def test_track_refresh_that_is_not_forced_keeps_the_stored_lyrics() -> None:
    """A refresh that is due keeps the stored lyrics and reads the lookup cache."""
    enrichment = _enrichment()
    lyrics_provider = _lyrics_provider(MediaItemMetadata(lyrics="other"))
    enrichment.providers = [lyrics_provider]  # type: ignore[misc]
    track = _track_with_lyrics("stored", None)

    await enrichment._update_track_metadata(track, force_refresh=False)

    _mass(enrichment).cache.handle_refresh.assert_called_once_with(False)
    _replaced_lyrics(enrichment).assert_not_awaited()
    assert (track.metadata.lyrics, track.metadata.lrc_lyrics) == ("stored", None)


@pytest.mark.asyncio
async def test_track_refresh_that_is_not_forced_adds_lrc_to_stored_plain_lyrics() -> None:
    """A refresh reads the lookup cache and adds synchronized lyrics to stored plain lyrics."""
    enrichment = _enrichment()
    lyrics_provider = _lyrics_provider(MediaItemMetadata(lrc_lyrics="[00:01.00]sync"))
    enrichment.providers = [lyrics_provider]  # type: ignore[misc]
    track = _track_with_lyrics("stored plain", None)

    await enrichment._update_track_metadata(track, force_refresh=False)

    _mass(enrichment).cache.handle_refresh.assert_called_once_with(False)
    lyrics_provider.get_track_metadata.assert_awaited_once()
    _replaced_lyrics(enrichment).assert_not_awaited()
    assert (track.metadata.lyrics, track.metadata.lrc_lyrics) == (
        "stored plain",
        "[00:01.00]sync",
    )


@pytest.mark.asyncio
async def test_recent_track_refresh_skips_lyrics_lookup() -> None:
    """A recent non-forced refresh skips providers even when synchronized lyrics are missing."""
    enrichment = _enrichment()
    lyrics_provider = _lyrics_provider(MediaItemMetadata(lrc_lyrics="[00:01.00]sync"))
    enrichment.providers = [lyrics_provider]  # type: ignore[misc]
    track = _track_with_lyrics("stored plain", None)
    track.metadata.last_refresh = NOW - 1

    with patch(_ENRICHMENT_TIME, return_value=NOW):
        await enrichment._update_track_metadata(track, force_refresh=False)

    lyrics_provider.get_track_metadata.assert_not_awaited()
    _replaced_lyrics(enrichment).assert_not_awaited()
    assert (track.metadata.lyrics, track.metadata.lrc_lyrics) == ("stored plain", None)


@pytest.mark.asyncio
async def test_forced_track_refresh_takes_the_lyrics_of_the_local_file_first() -> None:
    """The lyrics are read again from the music providers, a local file first."""
    enrichment = _enrichment()
    local = ProviderMapping(
        item_id="local",
        provider_domain="filesystem_local",
        provider_instance="local_1",
    )
    streaming = ProviderMapping(item_id="tidal", provider_domain="tidal", provider_instance="t_1")
    providers = {
        "local_1": MagicMock(is_streaming_provider=False),
        "t_1": MagicMock(is_streaming_provider=True),
    }
    _mass(enrichment).get_provider = MagicMock(
        side_effect=lambda provider_instance, **_kwargs: providers.get(provider_instance)
    )
    prov_items = {
        "local": _track_with_lyrics("local plain", None),
        "tidal": _track_with_lyrics("tidal plain", None),
    }
    prov_items["local"].provider = "local_1"
    prov_items["tidal"].provider = "t_1"
    _mass(enrichment).music.tracks.get_provider_item = AsyncMock(
        side_effect=lambda item_id, _instance, **_kwargs: prov_items[item_id]
    )
    lyrics_provider = _lyrics_provider(MediaItemMetadata(lrc_lyrics="[00:01.00]sync"))
    enrichment.providers = [lyrics_provider]  # type: ignore[misc]
    track = _track_with_lyrics("wrong", None, streaming, local)

    await enrichment._update_track_metadata(track, force_refresh=True)

    _replaced_lyrics(enrichment).assert_awaited_once_with(
        "1",
        {
            "lyrics": "local plain",
            "lrc_lyrics": None,
            "word_lyrics": None,
        },
    )
    lyrics_provider.get_track_metadata.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("force_refresh", [True, False])
@pytest.mark.parametrize(
    ("local_lyrics", "local_lrc_lyrics"),
    [("local plain", None), (None, "[00:01.00]local sync"), (None, None)],
)
async def test_track_refresh_keeps_local_lyrics_but_updates_other_metadata(
    force_refresh: bool, local_lyrics: str | None, local_lrc_lyrics: str | None
) -> None:
    """Local lyrics are kept while other metadata from providers is still updated."""
    enrichment = _enrichment()
    local = ProviderMapping(
        item_id="local", provider_domain="filesystem_local", provider_instance="local_1"
    )
    local_provider = MagicMock(
        instance_id="local_1", domain="filesystem_local", is_streaming_provider=False
    )
    _mass(enrichment).get_provider = MagicMock(return_value=local_provider)
    local_item = _track_with_lyrics(local_lyrics, local_lrc_lyrics)
    local_item.provider = "local_1"
    _mass(enrichment).music.tracks.get_provider_item = AsyncMock(return_value=local_item)
    provider_metadata = MediaItemMetadata(
        lyrics="online plain", lrc_lyrics="[00:02.00]online sync", mood="online mood"
    )
    mixed_provider = _metadata_provider("mixed", ProviderFeature.TRACK_METADATA)
    mixed_provider.supported_features.add(ProviderFeature.LYRICS)
    mixed_provider.supported_features.add(ProviderFeature.ALBUM_METADATA)
    mixed_provider.get_track_metadata = AsyncMock(return_value=provider_metadata)
    enrichment.providers = [mixed_provider]  # type: ignore[misc]
    track = _track_with_lyrics(None, None, local)

    await enrichment._update_track_metadata(track, force_refresh=force_refresh)

    mixed_provider.get_track_metadata.assert_awaited_once()
    assert track.metadata.mood == "online mood"
    if local_lyrics or local_lrc_lyrics:
        assert (track.metadata.lyrics, track.metadata.lrc_lyrics) == (
            local_lyrics,
            local_lrc_lyrics,
        )
        assert (provider_metadata.lyrics, provider_metadata.lrc_lyrics) == (
            "online plain",
            "[00:02.00]online sync",
        )
    else:
        assert (track.metadata.lyrics, track.metadata.lrc_lyrics) == (
            "online plain",
            "[00:02.00]online sync",
        )


@pytest.mark.asyncio
async def test_track_refresh_does_not_treat_library_fallback_as_local_lyrics() -> None:
    """A library item returned for a local mapping is not fresh local-file metadata."""
    enrichment = _enrichment()
    local = ProviderMapping(
        item_id="local", provider_domain="filesystem_local", provider_instance="local_1"
    )
    local_provider = MagicMock(
        instance_id="local_1", domain="filesystem_local", is_streaming_provider=False
    )
    _mass(enrichment).get_provider = MagicMock(return_value=local_provider)
    fallback = _track_with_lyrics("stored plain", None)
    _mass(enrichment).music.tracks.get_provider_item = AsyncMock(return_value=fallback)
    lyrics_provider = _lyrics_provider(MediaItemMetadata(lrc_lyrics="[00:01.00]sync"))
    enrichment.providers = [lyrics_provider]  # type: ignore[misc]
    track = _track_with_lyrics(None, None, local)

    await enrichment._update_track_metadata(track, force_refresh=True)

    lyrics_provider.get_track_metadata.assert_awaited_once()
    assert (track.metadata.lyrics, track.metadata.lrc_lyrics) == (
        "stored plain",
        "[00:01.00]sync",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lookup", "online_metadata"),
    [
        (RetriesExhausted("retries exhausted"), True),
        (ValueError("unexpected answer"), True),
        (None, True),
        ("no lyrics provider", True),
        (MediaItemMetadata(lyrics="lrclib"), False),
    ],
    ids=[
        "lookup_failed",
        "provider_error",
        "nothing_found",
        "no_lyrics_provider",
        "online_metadata_disabled",
    ],
)
async def test_forced_track_refresh_that_finds_no_lyrics_keeps_the_stored_lyrics(
    lookup: MediaItemMetadata | Exception | str | None, online_metadata: bool
) -> None:
    """Stored lyrics are only replaced by lyrics the refresh finds."""
    enrichment = _enrichment()
    if not online_metadata:
        enrichment.config.get_value = lambda *_args, **_kwargs: False  # type: ignore[method-assign]
    enrichment.providers = (  # type: ignore[misc]
        [] if isinstance(lookup, str) else [_lyrics_provider(lookup)]
    )
    track = _track_with_lyrics("stored", "[00:01.00]stored")

    await enrichment._update_track_metadata(track, force_refresh=True)

    _replaced_lyrics(enrichment).assert_not_awaited()
    assert (track.metadata.lyrics, track.metadata.lrc_lyrics) == ("stored", "[00:01.00]stored")


@pytest.mark.asyncio
async def test_artist_enrichment_survives_provider_error() -> None:
    """A raising artist metadata provider is logged and skipped; later providers still run."""
    enrichment = _enrichment()

    boom = _metadata_provider("boom", ProviderFeature.ARTIST_METADATA)
    boom.get_artist_metadata = AsyncMock(side_effect=ValueError("bad payload"))
    good = _metadata_provider("good", ProviderFeature.ARTIST_METADATA)
    good.get_artist_metadata = AsyncMock(return_value=None)
    enrichment.providers = [boom, good]  # type: ignore[misc]

    artist = Artist(
        item_id="1",
        provider="library",
        name="Test Artist",
        provider_mappings=set(),
        external_ids={(ExternalID.MB_ARTIST, "11111111-1111-1111-1111-111111111111")},
        metadata=MediaItemMetadata(),
    )

    with patch(_ENRICHMENT_TIME, return_value=NOW):
        await enrichment._update_artist_metadata(artist, force_refresh=True)

    boom.get_artist_metadata.assert_awaited_once()
    good.get_artist_metadata.assert_awaited_once()
    _logger(enrichment).warning.assert_called_once()
    _mass(enrichment).music.artists.update_item_in_library.assert_awaited_once()
    assert artist.metadata.last_refresh == NOW


@pytest.mark.asyncio
async def test_local_artist_provider_runs_without_online_metadata_or_mbid() -> None:
    """A local provider is asked about an artist without mbid while online metadata is off."""
    enrichment = _enrichment()
    online = _metadata_provider("online", ProviderFeature.ARTIST_METADATA)
    online.get_artist_metadata = AsyncMock(return_value=None)
    local = _metadata_provider("local", ProviderFeature.ARTIST_METADATA)
    local.is_local = True
    local.get_artist_metadata = AsyncMock(return_value=None)
    enrichment.providers = [local, online]  # type: ignore[misc]
    artist = Artist(item_id="1", provider="library", name="Test Artist", provider_mappings=set())

    with (
        patch.object(enrichment.config, "get_value", return_value=False),
        patch.object(enrichment, "_get_artist_mbid", AsyncMock(return_value=None)),
    ):
        await enrichment._update_artist_metadata(artist, force_refresh=True)

    local.get_artist_metadata.assert_awaited_once_with(artist)
    online.get_artist_metadata.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_artist_provider_runs_when_musicbrainz_is_unavailable() -> None:
    """Local providers still run when identifying an artist on MusicBrainz fails for now."""
    enrichment = _enrichment()
    local = _local_provider(MediaItemMetadata(style="Grunge"))
    enrichment.providers = [local]  # type: ignore[misc]
    artist = Artist(item_id="1", provider="library", name="Test Artist", provider_mappings=set())
    identify = AsyncMock(side_effect=aiohttp.ClientError("network down"))

    with (
        patch.object(enrichment.config, "get_value", return_value=False),
        patch.object(enrichment, "_get_artist_mbid", identify),
        patch(_ENRICHMENT_TIME, return_value=NOW),
    ):
        await enrichment._update_artist_metadata(artist, force_refresh=True)

    identify.assert_awaited_once_with(artist, force_refresh=True)
    local.get_artist_metadata.assert_awaited_once_with(artist)
    assert artist.metadata.style == "Grunge"
    assert artist.metadata.last_refresh == NOW - REFRESH_INTERVAL + REFRESH_RETRY_INTERVAL
    assert artist.metadata.last_musicbrainz_lookup is None
    _logger(enrichment).warning.assert_not_called()


def _bio_provider(name: str, description: str, language: str, is_local: bool) -> MagicMock:
    """Return an artist metadata provider supplying a bio."""
    provider = _metadata_provider(name, ProviderFeature.ARTIST_METADATA)
    provider.is_local = is_local
    provider.get_artist_metadata = AsyncMock(
        return_value=MediaItemMetadata(description=description, description_language=language)
    )
    return provider


def _artist_with_bio(description: str, language: str) -> Artist:
    """Return a library artist with an mbid and a stored bio."""
    return Artist(
        item_id="1",
        provider="library",
        name="Test Artist",
        provider_mappings=set(),
        external_ids={(ExternalID.MB_ARTIST, "11111111-1111-1111-1111-111111111111")},
        metadata=MediaItemMetadata(description=description, description_language=language),
    )


@pytest.mark.asyncio
async def test_local_artist_bio_is_picked_first_and_replaces_the_stored_bio() -> None:
    """A local bio comes first and is written over a stored bio in the same language."""
    enrichment = _enrichment()
    online = _bio_provider("online", "Online bio", "en", is_local=False)
    local = _bio_provider("local", "Own bio", "en", is_local=True)
    enrichment.providers = [online, local]  # type: ignore[misc]
    artist = _artist_with_bio("Stored bio", "en")

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert (artist.metadata.description, artist.metadata.description_language) == ("Own bio", "en")
    _mass(enrichment).music.artists.replace_metadata.assert_awaited_once_with(
        "1", {"description": "Own bio", "description_language": "en"}, {local.instance_id: []}
    )


@pytest.mark.asyncio
async def test_local_artist_bio_follows_the_language_rules() -> None:
    """A local bio outside the preferred language loses to one in it."""
    enrichment = _enrichment()
    online = _bio_provider("online", "Online bio", "en", is_local=False)
    local = _bio_provider("local", "Eigen bio", "nl", is_local=True)
    enrichment.providers = [local, online]  # type: ignore[misc]
    artist = _artist_with_bio("Stored bio", "de")

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert artist.metadata.description == "Online bio"
    _mass(enrichment).music.artists.replace_metadata.assert_awaited_once_with(
        "1", {"description": "Online bio", "description_language": "en"}, {local.instance_id: []}
    )


@pytest.mark.asyncio
async def test_online_artist_bio_replaces_a_stored_bio_on_a_forced_update() -> None:
    """A forced update writes a new online bio over the stored one."""
    enrichment = _enrichment()
    enrichment.providers = [  # type: ignore[misc]
        _bio_provider("online", "New Wikipedia bio", "en", is_local=False)
    ]
    artist = _artist_with_bio("Wikipedia bio", "en")

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    _mass(enrichment).music.artists.replace_metadata.assert_awaited_once_with(
        "1", {"description": "New Wikipedia bio", "description_language": "en"}, {}
    )


@pytest.mark.asyncio
async def test_forced_update_with_an_unreachable_source_replaces_nothing() -> None:
    """A forced update while the local folder is unreachable keeps the stored bio and style."""
    enrichment = _enrichment()
    online = _metadata_provider("online", ProviderFeature.ARTIST_METADATA)
    online.get_artist_metadata = AsyncMock(
        return_value=MediaItemMetadata(
            description="Online bio", description_language="en", style="Online style"
        )
    )
    local = _metadata_provider("local", ProviderFeature.ARTIST_METADATA)
    local.is_local = True
    local.get_artist_metadata = AsyncMock(side_effect=ProviderUnavailableError("NAS off"))
    enrichment.providers = [local, online]  # type: ignore[misc]
    artist = _artist_with_bio("Own bio", "en")
    artist.metadata.style = "Own style"

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    # the library update that follows only fills empty fields
    assert artist.metadata.style == "Own style"
    _mass(enrichment).music.artists.replace_metadata.assert_not_awaited()
    _logger(enrichment).info.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "replaced"), [(True, False), (False, True)])
async def test_forced_update_with_a_music_source_that_is_not_loaded(
    enabled: bool, replaced: bool
) -> None:
    """An unreachable music source keeps the stored bio, a switched off one does not."""
    enrichment = _enrichment()
    enrichment.providers = [  # type: ignore[misc]
        _bio_provider("online", "Online bio", "en", is_local=False)
    ]
    # the music folder is not loaded, as when its storage was offline at startup
    _mass(enrichment).get_provider = MagicMock(return_value=None)
    _mass(enrichment).config.get_raw_provider_config_value = MagicMock(return_value=enabled)
    artist = _artist_with_bio("Own bio", "en")
    artist.provider_mappings = {
        ProviderMapping(
            item_id="Artist", provider_domain="filesystem_local", provider_instance="local_files"
        )
    }

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert _mass(enrichment).music.artists.replace_metadata.await_count == int(replaced)


@pytest.mark.asyncio
async def test_forced_update_ignores_the_stored_copy_a_provider_miss_returns() -> None:
    """The stored item a music source hands back after a miss does not count as fresh."""
    enrichment = _enrichment()
    mappings = _sources(enrichment, MediaType.ALBUM, online=MediaItemMetadata(label="New label"))
    album = _item(MediaType.ALBUM, MediaItemMetadata(label="Old label"), *mappings, _FOLDER)
    # the music folder no longer finds the album and hands back the stored copy
    _mass(enrichment).music.albums.get_provider_item = AsyncMock(return_value=album)

    written = await _update(enrichment, album, force_refresh=True)

    assert written == {"label": "New label"}


@pytest.mark.asyncio
async def test_a_run_that_only_fills_gaps_keeps_a_stored_description() -> None:
    """A forced update with an unreachable source keeps a stored text in another language."""
    enrichment = _enrichment()
    enrichment.preferred_language = "nl"  # type: ignore[misc]
    online = _bio_provider("online", "Nederlandse bio", "nl", is_local=False)
    failing = _metadata_provider("failing", ProviderFeature.ARTIST_METADATA)
    failing.get_artist_metadata = AsyncMock(side_effect=ProviderUnavailableError("offline"))
    enrichment.providers = [failing, online]  # type: ignore[misc]
    artist = _artist_with_bio("English bio", "en")

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert (artist.metadata.description, artist.metadata.description_language) == (
        "English bio",
        "en",
    )
    _mass(enrichment).music.artists.replace_metadata.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_artist_genres_are_kept_when_local_genres_are_preferred() -> None:
    """Preferring local genres drops online genres but keeps those of a local provider."""
    enrichment = _enrichment()
    online = _metadata_provider("online", ProviderFeature.ARTIST_METADATA)
    online.get_artist_metadata = AsyncMock(return_value=MediaItemMetadata(genres={"Pop"}))
    local = _metadata_provider("local", ProviderFeature.ARTIST_METADATA)
    local.is_local = True
    local.get_artist_metadata = AsyncMock(return_value=MediaItemMetadata(genres={"Rock"}))
    enrichment.providers = [local, online]  # type: ignore[misc]
    artist = Artist(
        item_id="1",
        provider="library",
        name="Test Artist",
        provider_mappings=set(),
        external_ids={(ExternalID.MB_ARTIST, "11111111-1111-1111-1111-111111111111")},
        metadata=MediaItemMetadata(genres={"Jazz"}),
    )

    with patch.object(enrichment.config, "get_value", return_value=True):
        await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert artist.metadata.genres == {"Jazz", "Rock"}


@pytest.mark.asyncio
async def test_local_artist_genres_keep_online_genres_out_of_an_artist_without_genres() -> None:
    """Genres from a local provider count as local genres for the providers after it."""
    enrichment = _enrichment()
    online = _metadata_provider("online", ProviderFeature.ARTIST_METADATA)
    online.get_artist_metadata = AsyncMock(return_value=MediaItemMetadata(genres={"Pop"}))
    local = _local_provider(MediaItemMetadata(genres={"Rock"}))
    enrichment.providers = [local, online]  # type: ignore[misc]
    artist = _library_artist(MediaItemMetadata())

    with patch.object(enrichment.config, "get_value", return_value=True):
        await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert artist.metadata.genres == {"Rock"}


@pytest.mark.asyncio
async def test_propagatable_track_genres_keep_online_genres_out_of_album() -> None:
    """Unpropagated local track genres block online album genres when prefer_local_genres is on."""
    enrichment = _enrichment()
    _mass(enrichment).music.genres.has_propagatable_track_genres = AsyncMock(return_value=True)
    online = _metadata_provider("online", ProviderFeature.ALBUM_METADATA)
    online.get_album_metadata = AsyncMock(
        return_value=MediaItemMetadata(genres={"Pop"}, label="Test Label")
    )
    enrichment.providers = [online]  # type: ignore[misc]
    album = Album(
        item_id="1",
        provider="library",
        name="Christmas Album",
        provider_mappings=set(),
        metadata=MediaItemMetadata(),
    )

    with patch.object(enrichment.config, "get_value", return_value=True):
        await enrichment._update_album_metadata(album, force_refresh=True)

    assert not album.metadata.genres
    assert album.metadata.label == "Test Label"


@pytest.mark.asyncio
async def test_propagatable_track_genres_keep_online_genres_out_of_artist() -> None:
    """Unpropagated local track genres block online artist genres when prefer_local_genres is on."""
    enrichment = _enrichment()
    _mass(enrichment).music.genres.has_propagatable_track_genres = AsyncMock(return_value=True)
    online = _metadata_provider("online", ProviderFeature.ARTIST_METADATA)
    online.get_artist_metadata = AsyncMock(
        return_value=MediaItemMetadata(genres={"Pop"}, style="Folk")
    )
    enrichment.providers = [online]  # type: ignore[misc]
    artist = _library_artist(MediaItemMetadata())

    with patch.object(enrichment.config, "get_value", return_value=True):
        await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert not artist.metadata.genres
    assert artist.metadata.style == "Folk"


def _local_provider(
    metadata: MediaItemMetadata | None = None, error: Exception | None = None
) -> MagicMock:
    """
    Return a local artist metadata provider answering with metadata or raising an error.

    :param metadata: The metadata the provider returns.
    :param error: The error the provider raises instead.
    """
    provider = _metadata_provider("local", ProviderFeature.ARTIST_METADATA)
    provider.is_local = True
    provider.instance_id = "local_1"
    provider.get_artist_metadata = AsyncMock(return_value=metadata, side_effect=error)
    return provider


def _image(path: str, provider: str) -> MediaItemImage:
    """Return a thumb image of a provider."""
    return MediaItemImage(type=ImageType.THUMB, path=path, provider=provider)


def _library_artist(metadata: MediaItemMetadata) -> Artist:
    """Return a library artist with an mbid and the given stored metadata."""
    return Artist(
        item_id="1",
        provider="library",
        name="Test Artist",
        provider_mappings=set(),
        external_ids={(ExternalID.MB_ARTIST, "11111111-1111-1111-1111-111111111111")},
        metadata=metadata,
    )


@pytest.mark.asyncio
async def test_local_artist_values_replace_the_stored_ones() -> None:
    """Style, mood, entity type and life span of a local provider win over other sources."""
    enrichment = _enrichment()
    online = _metadata_provider("online", ProviderFeature.ARTIST_METADATA)
    online.get_artist_metadata = AsyncMock(return_value=MediaItemMetadata(style="Online style"))
    local = _local_provider(
        MediaItemMetadata(
            style="Own style",
            mood="Own mood",
            artist_entity_type=ArtistEntityType.CHARACTER,
            life_span=LifeSpan(begin="1958-08-29"),
        )
    )
    enrichment.providers = [online, local]  # type: ignore[misc]
    artist = _library_artist(
        MediaItemMetadata(
            mood="Stored mood",
            artist_entity_type=ArtistEntityType.PERSON,
            life_span=LifeSpan(begin="1958", end="2009", ended=True),
        )
    )
    expected = {
        "style": "Own style",
        "mood": "Own mood",
        "artist_entity_type": ArtistEntityType.CHARACTER,
        "life_span": LifeSpan(begin="1958-08-29", end="2009", ended=True),
    }

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert {name: getattr(artist.metadata, name) for name in expected} == expected
    _mass(enrichment).music.artists.replace_metadata.assert_awaited_once_with(
        "1", expected, {"local_1": []}
    )


@pytest.mark.asyncio
async def test_local_artist_images_replace_its_stale_images() -> None:
    """The images a local provider returns replace those it added before."""
    enrichment = _enrichment()
    current = _image("Artist/folder.jpg", "local_1")
    enrichment.providers = [  # type: ignore[misc]
        _local_provider(MediaItemMetadata(images=UniqueList([current])))
    ]
    online = _image("online.jpg", "fanarttv")
    stale = [_image("folder.jpg", "local_1"), _image("Old name/folder.jpg", "local_1")]
    artist = _library_artist(MediaItemMetadata(images=UniqueList([stale[0], online, stale[1]])))

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert artist.metadata.images == [online, current]
    _mass(enrichment).music.artists.replace_metadata.assert_awaited_once_with(
        "1", {}, {"local_1": [current]}
    )


@pytest.mark.asyncio
async def test_local_artist_without_folder_drops_only_its_own_images() -> None:
    """A local provider returning nothing removes its images and keeps those of others."""
    enrichment = _enrichment()
    enrichment.providers = [_local_provider()]  # type: ignore[misc]
    online = _image("online.jpg", "fanarttv")
    artist = _library_artist(
        MediaItemMetadata(images=UniqueList([_image("folder.jpg", "local_1"), online]))
    )

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert artist.metadata.images == [online]
    _mass(enrichment).music.artists.replace_metadata.assert_awaited_once_with(
        "1", {}, {"local_1": []}
    )


@pytest.mark.asyncio
async def test_unavailable_local_artist_provider_keeps_its_images() -> None:
    """A local provider that raises leaves the images it added before untouched."""
    enrichment = _enrichment()
    enrichment.providers = [  # type: ignore[misc]
        _local_provider(error=ProviderUnavailableError("share is down"))
    ]
    stored = _image("folder.jpg", "local_1")
    artist = _library_artist(MediaItemMetadata(images=UniqueList([stored])))

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert artist.metadata.images == [stored]
    _mass(enrichment).music.artists.replace_metadata.assert_not_awaited()


async def _refresh(
    enrichment: MetadataEnrichmentMixin, media_type: MediaType
) -> Artist | Album | Track:
    """
    Refresh the metadata of a new library item of the given media type and return the item.

    :param enrichment: The enrichment mixin to refresh the item with.
    :param media_type: Artist, album or track.
    """
    if media_type == MediaType.ARTIST:
        # the metadata providers are only asked about an artist with a MusicBrainz id
        artist = Artist(
            item_id="1",
            provider="library",
            name="Test Artist",
            provider_mappings=set(),
            external_ids={(ExternalID.MB_ARTIST, "11111111-1111-1111-1111-111111111111")},
        )
        await enrichment._update_artist_metadata(artist, force_refresh=True)
        return artist
    if media_type == MediaType.ALBUM:
        album = Album(item_id="1", provider="library", name="Test Album", provider_mappings=set())
        await enrichment._update_album_metadata(album, force_refresh=True)
        return album
    track = Track(item_id="1", provider="library", name="Test Track", provider_mappings=set())
    await enrichment._update_track_metadata(track, force_refresh=True)
    return track


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", list(_REFRESHES))
@pytest.mark.parametrize(
    "error",
    [
        RetriesExhausted("retries exhausted"),
        RateLimited("rate limited", backoff_time=120),
        ResourceTemporarilyUnavailable("backend overloaded"),
        ProviderUnavailableError("provider unavailable"),
        aiohttp.ClientError("network down"),
        TimeoutError(),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_enrichment_is_due_again_soon_after_a_temporary_provider_error(
    media_type: MediaType, error: Exception
) -> None:
    """A provider failing temporarily is skipped quietly and the item is due again soon."""
    enrichment = _enrichment()
    feature, method = _REFRESHES[media_type]
    failing = _metadata_provider("failing", feature)
    setattr(failing, method, AsyncMock(side_effect=error))
    good = _metadata_provider("good", feature)
    setattr(good, method, AsyncMock(return_value=None))
    enrichment.providers = [failing, good]  # type: ignore[misc]

    with patch(_ENRICHMENT_TIME, return_value=NOW):
        item = await _refresh(enrichment, media_type)

    getattr(good, method).assert_awaited_once()  # loop continued past the failing provider
    logger = _logger(enrichment)
    logger.warning.assert_not_called()
    assert any(
        "not available from provider" in call.args[0] for call in logger.debug.call_args_list
    )
    library = getattr(_mass(enrichment).music, f"{media_type.value}s")
    library.update_item_in_library.assert_awaited_once()
    assert item.metadata.last_refresh == NOW - REFRESH_INTERVAL + REFRESH_RETRY_INTERVAL


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", list(_REFRESHES))
async def test_enrichment_without_provider_errors_is_due_after_the_refresh_interval(
    media_type: MediaType,
) -> None:
    """A refresh no provider failed is stamped with the current time."""
    enrichment = _enrichment()
    feature, method = _REFRESHES[media_type]
    good = _metadata_provider("good", feature)
    setattr(good, method, AsyncMock(return_value=None))
    enrichment.providers = [good]  # type: ignore[misc]

    with patch(_ENRICHMENT_TIME, return_value=NOW):
        item = await _refresh(enrichment, media_type)

    getattr(good, method).assert_awaited_once()
    assert item.metadata.last_refresh == NOW


_ITEM_TYPES: dict[MediaType, type[Artist | Album | Track]] = {
    MediaType.ARTIST: Artist,
    MediaType.ALBUM: Album,
    MediaType.TRACK: Track,
}
# the music folder and a music service, the item's music sources
_FOLDER = ProviderMapping(
    item_id="folder", provider_domain="filesystem_local", provider_instance="folder_1"
)
_SERVICE = ProviderMapping(item_id="service", provider_domain="tidal", provider_instance="tidal_1")


def _item(
    media_type: MediaType, metadata: MediaItemMetadata, *mappings: ProviderMapping
) -> Artist | Album | Track:
    """Return a library item of the given media type with the given stored metadata."""
    return _ITEM_TYPES[media_type](
        item_id="1",
        provider="library",
        name="Test Item",
        provider_mappings=set(mappings),
        # the metadata providers are only asked about an artist with a MusicBrainz id
        external_ids=(
            {(ExternalID.MB_ARTIST, "11111111-1111-1111-1111-111111111111")}
            if media_type == MediaType.ARTIST
            else set()
        ),
        metadata=metadata,
    )


def _provider_item(
    media_type: MediaType, metadata: MediaItemMetadata, provider_instance: str
) -> Artist | Album | Track:
    """Return an item as a music source supplies it."""
    item = _item(media_type, metadata)
    item.provider = provider_instance
    return item


def _sources(
    enrichment: MetadataEnrichmentMixin,
    media_type: MediaType,
    folder: MediaItemMetadata | None = None,
    service: MediaItemMetadata | None = None,
    online: MediaItemMetadata | None = None,
) -> list[ProviderMapping]:
    """
    Let the music folder, a music service and an online metadata provider supply metadata.

    :param enrichment: The enrichment mixin to set the sources up on.
    :param media_type: Artist, album or track.
    :param folder: What the music folder supplies, None for an item not in it.
    :param service: What the music service supplies, None for an item not on it.
    :param online: What the online metadata provider supplies.
    :return: The provider mappings of the item on its music sources.
    """
    mass = _mass(enrichment)
    mass.get_provider = MagicMock(
        side_effect=lambda instance_id, **_kwargs: (
            None
            if instance_id == "musicbrainz"
            else MagicMock(domain=instance_id, is_streaming_provider=instance_id == "tidal_1")
        )
    )
    supplied = {"folder": folder, "service": service}
    getattr(mass.music, f"{media_type.value}s").get_provider_item = AsyncMock(
        side_effect=lambda item_id, instance, **_kwargs: _provider_item(
            media_type, supplied[item_id] or MediaItemMetadata(), instance
        )
    )
    feature, method = _REFRESHES[media_type]
    provider = _metadata_provider("online", feature)
    setattr(provider, method, AsyncMock(return_value=online))
    enrichment.providers = [provider]  # type: ignore[misc]
    return [
        mapping
        for mapping, metadata in ((_FOLDER, folder), (_SERVICE, service))
        if metadata is not None
    ]


async def _update(
    enrichment: MetadataEnrichmentMixin, item: Artist | Album | Track, force_refresh: bool
) -> dict[str, Any]:
    """
    Refresh the metadata of a library item and return the values written over the stored ones.

    :param enrichment: The enrichment mixin to refresh the item with.
    :param item: The library item, due for a refresh.
    :param force_refresh: Whether the refresh is forced, as by the Update metadata button.
    """
    if isinstance(item, Artist):
        await enrichment._update_artist_metadata(item, force_refresh=force_refresh)
    elif isinstance(item, Album):
        await enrichment._update_album_metadata(item, force_refresh=force_refresh)
    else:
        await enrichment._update_track_metadata(item, force_refresh=force_refresh)
    replace_metadata = getattr(
        _mass(enrichment).music, f"{item.media_type.value}s"
    ).replace_metadata
    return {
        name: value
        for call in replace_metadata.await_args_list
        for name, value in call.args[1].items()
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", list(_ITEM_TYPES))
async def test_forced_update_replaces_stale_values(media_type: MediaType) -> None:
    """A forced update writes the values the sources supply over the stored ones."""
    enrichment = _enrichment()
    mappings = _sources(
        enrichment,
        media_type,
        service=MediaItemMetadata(style="New style"),
        online=MediaItemMetadata(mood="New mood"),
    )
    item = _item(media_type, MediaItemMetadata(style="Old style", mood="Old mood"), *mappings)

    written = await _update(enrichment, item, force_refresh=True)

    assert written == {"style": "New style", "mood": "New mood"}
    assert (item.metadata.style, item.metadata.mood) == ("New style", "New mood")


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", list(_ITEM_TYPES))
async def test_automatic_refresh_keeps_stored_values(media_type: MediaType) -> None:
    """A refresh that is not forced only fills in what is missing."""
    enrichment = _enrichment()
    mappings = _sources(
        enrichment,
        media_type,
        service=MediaItemMetadata(style="New style", description="New text"),
        online=MediaItemMetadata(mood="New mood"),
    )
    item = _item(
        media_type,
        MediaItemMetadata(style="Old style", description="Old text", description_language="en"),
        *mappings,
    )

    written = await _update(enrichment, item, force_refresh=False)

    assert written == {}
    assert (item.metadata.style, item.metadata.mood) == ("Old style", "New mood")
    assert item.metadata.description == "Old text"


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", list(_ITEM_TYPES))
async def test_forced_update_keeps_values_no_source_supplies(media_type: MediaType) -> None:
    """A field no source has a value for keeps its stored value."""
    enrichment = _enrichment()
    mappings = _sources(enrichment, media_type, service=MediaItemMetadata(style="New style"))
    stored = MediaItemMetadata(
        style="Old style",
        mood="Stored mood",
        label="Stored label",
        description="Stored text",
        description_language="en",
    )
    item = _item(media_type, stored, *mappings)

    written = await _update(enrichment, item, force_refresh=True)

    assert written == {"style": "New style"}
    assert (item.metadata.mood, item.metadata.label) == ("Stored mood", "Stored label")
    assert item.metadata.description == "Stored text"


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", list(_ITEM_TYPES))
async def test_forced_update_takes_the_music_folder_value_first(media_type: MediaType) -> None:
    """The music folder wins over a music service, and a music service over online sources."""
    enrichment = _enrichment()
    mappings = _sources(
        enrichment,
        media_type,
        folder=MediaItemMetadata(style="Folder style"),
        service=MediaItemMetadata(style="Service style", mood="Service mood"),
        online=MediaItemMetadata(style="Online style", mood="Online mood"),
    )
    item = _item(media_type, MediaItemMetadata(style="Old style", mood="Old mood"), *mappings)

    written = await _update(enrichment, item, force_refresh=True)

    assert written == {"style": "Folder style", "mood": "Service mood"}


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", list(_ITEM_TYPES))
async def test_forced_update_skips_an_empty_text(media_type: MediaType) -> None:
    """An empty text from a source neither clears the stored value nor blocks a later source."""
    enrichment = _enrichment()
    mappings = _sources(
        enrichment,
        media_type,
        service=MediaItemMetadata(style="", mood=""),
        online=MediaItemMetadata(style="Online style"),
    )
    item = _item(media_type, MediaItemMetadata(style="Old style", mood="Old mood"), *mappings)

    written = await _update(enrichment, item, force_refresh=True)

    assert written == {"style": "Online style"}
    assert item.metadata.mood == "Old mood"


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", list(_ITEM_TYPES))
@pytest.mark.parametrize("force_refresh", [True, False])
async def test_only_a_forced_update_asks_every_source_again(
    media_type: MediaType, force_refresh: bool
) -> None:
    """A forced update looks past cached results of the music sources and metadata providers."""
    enrichment = _enrichment()
    mappings = _sources(
        enrichment,
        media_type,
        service=MediaItemMetadata(style="New style"),
        online=MediaItemMetadata(mood="New mood"),
    )
    item = _item(media_type, MediaItemMetadata(), *mappings)

    await _update(enrichment, item, force_refresh=force_refresh)

    get_provider_item = getattr(_mass(enrichment).music, f"{media_type.value}s").get_provider_item
    get_provider_item.assert_awaited_once_with(
        "service", _SERVICE.provider_instance, force_refresh=force_refresh
    )
    _mass(enrichment).cache.handle_refresh.assert_called_once_with(force_refresh)


@pytest.mark.asyncio
async def test_forced_artist_update_takes_values_in_source_order() -> None:
    """Local metadata, the music folder, a music service, then online sources; dates complete."""
    enrichment = _enrichment()
    mappings = _sources(
        enrichment,
        MediaType.ARTIST,
        folder=MediaItemMetadata(
            style="Folder style", mood="Folder mood", life_span=LifeSpan(begin="1958-08-29")
        ),
        service=MediaItemMetadata(mood="Service mood", label="Service label"),
        online=MediaItemMetadata(
            label="Online label",
            artist_entity_type=ArtistEntityType.PERSON,
            life_span=LifeSpan(begin="1958", end="2009-06-25", ended=True),
        ),
    )
    # the Local metadata provider is asked after the online provider, yet wins
    enrichment.providers.append(_local_provider(MediaItemMetadata(style="Own style")))
    item = _item(
        MediaType.ARTIST,
        MediaItemMetadata(
            style="Old style",
            mood="Old mood",
            label="Old label",
            artist_entity_type=ArtistEntityType.GROUP,
            life_span=LifeSpan(begin="1958", end="2009", ended=True),
        ),
        *mappings,
    )

    written = await _update(enrichment, item, force_refresh=True)

    assert written == {
        "style": "Own style",
        "mood": "Folder mood",
        "label": "Service label",
        "artist_entity_type": ArtistEntityType.PERSON,
        "life_span": LifeSpan(begin="1958-08-29", end="2009-06-25", ended=True),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", list(_ITEM_TYPES))
async def test_forced_update_only_adds_genres(media_type: MediaType) -> None:
    """Genres are added to the stored ones, never written over them."""
    enrichment = _enrichment()
    mappings = _sources(enrichment, media_type, online=MediaItemMetadata(genres={"Pop"}))
    item = _item(media_type, MediaItemMetadata(genres={"Jazz"}), *mappings)

    written = await _update(enrichment, item, force_refresh=True)

    assert "genres" not in written
    assert item.metadata.genres == {"Jazz", "Pop"}


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", list(_ITEM_TYPES))
async def test_forced_update_prefers_local_text_without_language(media_type: MediaType) -> None:
    """Music folder text without a language counts as the preferred language and wins."""
    enrichment = _enrichment()
    mappings = _sources(
        enrichment,
        media_type,
        folder=MediaItemMetadata(description="Folder text"),
        online=MediaItemMetadata(description="Online text", description_language="en"),
    )
    item = _item(
        media_type,
        MediaItemMetadata(description="Old text", description_language="en"),
        *mappings,
    )

    written = await _update(enrichment, item, force_refresh=True)

    assert written == {"description": "Folder text", "description_language": "en"}


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", list(_ITEM_TYPES))
@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        # a text in the preferred language wins over one higher in the source order
        (("Stored text", "de"), {"description": "Online nl", "description_language": "nl"}),
        # a stored text in the preferred language is kept over a fresh one in English
        (("Opgeslagen", "nl"), {}),
    ],
    ids=["preferred_language_wins", "stored_preferred_language_kept"],
)
async def test_forced_update_follows_the_description_language_rule(
    media_type: MediaType, stored: tuple[str, str], expected: dict[str, str]
) -> None:
    """The description follows the language rules of the artist bio for every media type."""
    enrichment = _enrichment()
    enrichment.preferred_language = "nl"  # type: ignore[misc]
    service = MediaItemMetadata(description="Service en", description_language="en")
    online = MediaItemMetadata(
        description="Online nl" if stored[1] == "de" else "Online de",
        description_language="nl" if stored[1] == "de" else "de",
    )
    mappings = _sources(enrichment, media_type, service=service, online=online)
    item = _item(
        media_type,
        MediaItemMetadata(description=stored[0], description_language=stored[1]),
        *mappings,
    )

    written = await _update(enrichment, item, force_refresh=True)

    assert written == expected


MBID = "a74b1b7f-71a5-4011-9441-d0b5e4122711"
MB_ARTIST = MagicMock(id=MBID)


def _library_album(item_id: str, external_ids: set[tuple[ExternalID, str]] | None = None) -> Album:
    """Return a library album with the given external ids."""
    return Album(
        item_id=item_id,
        provider="library",
        name=f"Album {item_id}",
        provider_mappings=set(),
        external_ids=external_ids or set(),
    )


def _library_track(item_id: str, external_ids: set[tuple[ExternalID, str]] | None = None) -> Track:
    """Return a library track with the given external ids."""
    return Track(
        item_id=item_id,
        provider="library",
        name=f"Track {item_id}",
        provider_mappings=set(),
        external_ids=external_ids or set(),
    )


def _enrichment_with_musicbrainz(
    albums: list[Album],
    tracks: list[Track],
    top_tracks: list[Track],
    *resolutions: MagicMock | None,
) -> tuple[MetadataEnrichmentMixin, AsyncMock]:
    """
    Return an enrichment mixin whose library and MusicBrainz provider are stubbed.

    :param albums: Library albums of the artist.
    :param tracks: Library tracks of the artist.
    :param top_tracks: Top tracks the providers list for the artist.
    :param resolutions: The artist MusicBrainz identifies through a streaming link on each
        successive identify_artist call.
    :return: The mixin and the identify_artist mock.
    """
    enrichment = MetadataEnrichmentMixin()
    enrichment.logger = MagicMock()
    enrichment.mass = MagicMock()
    enrichment.mass.music.artists.albums = AsyncMock(return_value=albums)
    enrichment.mass.music.artists.tracks = AsyncMock(return_value=tracks)
    enrichment.mass.music.artists.get_library_artist_toptracks = AsyncMock(
        return_value=Listing(top_tracks)
    )
    enrichment.mass.get_providers_supporting_feature.return_value = []
    musicbrainz = MagicMock()
    identify_artist = AsyncMock(
        side_effect=[IdentifiedArtist(r, False) if r else None for r in resolutions]
    )
    musicbrainz.identify_artist = identify_artist
    musicbrainz.get_artist_by_track_titles = AsyncMock(return_value=None)
    # every music provider the artist is mapped to ranks its top tracks, except local files
    ranking_provider = MagicMock(supported_features={ProviderFeature.ARTIST_TOPTRACKS})
    local_provider = MagicMock(supported_features=set())
    enrichment.mass.get_provider = MagicMock(
        side_effect=lambda domain, **_kwargs: (
            musicbrainz
            if domain == "musicbrainz"
            else local_provider
            if domain.startswith("filesystem")
            else ranking_provider
        )
    )
    return enrichment, identify_artist


def _musicbrainz_of(enrichment: MetadataEnrichmentMixin) -> MagicMock:
    """Return the stubbed MusicBrainz provider of an enrichment mixin."""
    return cast("MagicMock", enrichment.mass.get_provider("musicbrainz"))


def _with_title_providers(enrichment: MetadataEnrichmentMixin, *providers: MagicMock) -> None:
    """Make the given providers the ones that list the artist's top track titles."""
    _mass(enrichment).get_providers_supporting_feature.return_value = list(providers)


def _title_provider(titles: list[str] | Exception) -> MagicMock:
    """Return a metadata provider stub that lists the given top track titles, or raises."""
    provider = MagicMock()
    provider.get_artist_toptrack_titles = AsyncMock(
        side_effect=titles if isinstance(titles, Exception) else None, return_value=titles
    )
    return provider


def _library(enrichment: MetadataEnrichmentMixin) -> MagicMock:
    """Return the stubbed artists controller of an enrichment mixin."""
    return cast("MagicMock", enrichment.mass.music.artists)


def _artist(name: str = "Radiohead", ranked: bool = False) -> Artist:
    """
    Return a library artist without a MusicBrainz id.

    :param name: Name of the artist.
    :param ranked: Whether the artist is mapped to a music provider that ranks its top tracks.
    """
    mappings = (
        {
            ProviderMapping(
                item_id="4Z8W4fKeB5YxbusRsdQVPb",
                provider_domain="spotify",
                provider_instance="spotify_1",
            )
        }
        if ranked
        else set()
    )
    return Artist(item_id="1", provider="library", name=name, provider_mappings=mappings)


@pytest.mark.asyncio
async def test_artist_mbid_by_streaming_link_reads_nothing_else() -> None:
    """An artist MusicBrainz knows by its streaming links costs no library or provider read."""
    enrichment, identify_artist = _enrichment_with_musicbrainz(
        [_library_album("a")], [_library_track("t")], [], MB_ARTIST
    )
    artist = _artist()

    assert await enrichment._get_artist_mbid(artist) == (MBID, False)

    identify_artist.assert_awaited_once_with(artist, [], [])
    _library(enrichment).albums.assert_not_awaited()
    _library(enrichment).tracks.assert_not_awaited()
    _library(enrichment).get_library_artist_toptracks.assert_not_awaited()


@pytest.mark.asyncio
async def test_artist_mbid_is_resolved_through_the_best_library_items() -> None:
    """Past the links, MusicBrainz gets the few library items that identify the artist best."""
    albums = [
        _library_album("plain-1"),
        _library_album("barcode-1", {(ExternalID.BARCODE, "0634904032463")}),
        _library_album("plain-2"),
        _library_album("rg", {(ExternalID.MB_RELEASEGROUP, MBID)}),
        _library_album("barcode-2", {(ExternalID.BARCODE, "0634904032432")}),
    ]
    tracks = [
        _library_track("plain"),
        # a track id from a cue sheet is not looked up, so it ranks with the plain tracks
        _library_track("cue", {(ExternalID.MB_TRACK, MBID)}),
        _library_track("isrc", {(ExternalID.ISRC, "GBSTK0700001")}),
        _library_track("recording", {(ExternalID.MB_RECORDING, MBID)}),
        _library_track("plain-2"),
    ]
    enrichment, identify_artist = _enrichment_with_musicbrainz(albums, tracks, [], None, MB_ARTIST)
    artist = _artist()

    assert await enrichment._get_artist_mbid(artist) == (MBID, False)

    assert identify_artist.await_count == 2
    called_artist, ref_albums, ref_tracks = identify_artist.await_args_list[1].args
    assert called_artist is artist
    assert [album.item_id for album in ref_albums] == ["rg", "barcode-1", "barcode-2"]
    assert [track.item_id for track in ref_tracks] == ["recording", "isrc", "plain"]
    _library(enrichment).get_library_artist_toptracks.assert_not_awaited()


@pytest.mark.asyncio
async def test_artist_mbid_falls_back_to_the_providers_top_tracks() -> None:
    """Only once the library items fail are the providers asked for top tracks, untried ones."""
    tracks = [_library_track("plain")]
    top = [_library_track("plain"), *(_library_track(f"top-{i}") for i in range(4))]
    enrichment, identify_artist = _enrichment_with_musicbrainz(
        [], tracks, top, None, None, MB_ARTIST
    )

    assert await enrichment._get_artist_mbid(_artist(ranked=True)) == (MBID, False)

    _library(enrichment).get_library_artist_toptracks.assert_awaited_once_with(
        "1", provider_filter=["spotify_1"]
    )
    assert identify_artist.await_count == 3
    _, ref_albums, ref_tracks = identify_artist.await_args_list[2].args
    assert ref_albums == []
    assert [track.item_id for track in ref_tracks] == ["top-0", "top-1", "top-2"]


@pytest.mark.asyncio
async def test_artist_mbid_moves_on_to_titles_after_an_empty_ranking() -> None:
    """An empty ranking from the artist's own provider is followed by the title search."""
    enrichment, _ = _enrichment_with_musicbrainz([], [_library_track("plain")], [], None, None)
    _with_title_providers(enrichment, _title_provider(["Creep"]))
    _musicbrainz_of(enrichment).get_artist_by_track_titles.return_value = MB_ARTIST

    assert await enrichment._get_artist_mbid(_artist(ranked=True)) == (MBID, True)

    # the listing is narrowed to the artist's provider, so it cannot fall back to Last.fm
    _library(enrichment).get_library_artist_toptracks.assert_awaited_once_with(
        "1", provider_filter=["spotify_1"]
    )
    _musicbrainz_of(enrichment).get_artist_by_track_titles.assert_awaited_once_with(
        "Radiohead", ["Creep"]
    )


@pytest.mark.asyncio
async def test_artist_mbid_asks_its_ranking_providers_in_one_listing() -> None:
    """All ranking providers are asked together, so the listing removes their duplicates."""
    enrichment, _ = _enrichment_with_musicbrainz([], [], [], None, None, None)
    artist = _artist(ranked=True)
    artist.provider_mappings.add(
        ProviderMapping(item_id="3106", provider_domain="tidal", provider_instance="tidal_1")
    )

    await enrichment._get_artist_mbid(artist)

    _library(enrichment).get_library_artist_toptracks.assert_awaited_once()
    call = _library(enrichment).get_library_artist_toptracks.await_args
    assert sorted(call.kwargs["provider_filter"]) == ["spotify_1", "tidal_1"]


@pytest.mark.asyncio
async def test_artist_mbid_only_asks_ranking_providers_the_user_may_see() -> None:
    """A source the user may not see is left out, and none visible moves on to the titles."""
    enrichment, _ = _enrichment_with_musicbrainz([], [], [], None, None, None)
    _with_title_providers(enrichment, _title_provider(["Creep"]))
    _musicbrainz_of(enrichment).get_artist_by_track_titles.return_value = MB_ARTIST

    with (
        patch(
            "music_assistant.controllers.metadata.enrichment.get_current_user",
            return_value=MagicMock(),
        ),
        patch(
            "music_assistant.controllers.metadata.enrichment.visible_music_sources",
            return_value=["tidal_1"],
        ),
    ):
        assert await enrichment._get_artist_mbid(_artist(ranked=True)) == (MBID, True)

    _library(enrichment).get_library_artist_toptracks.assert_not_awaited()


@pytest.mark.asyncio
async def test_artist_mbid_asks_every_ranking_provider_without_a_user() -> None:
    """A background refresh, which runs without a user, also asks private sources."""
    enrichment, _ = _enrichment_with_musicbrainz([], [], [], None, None, None)

    with (
        patch(
            "music_assistant.controllers.metadata.enrichment.get_current_user", return_value=None
        ),
        patch(
            "music_assistant.controllers.metadata.enrichment.visible_music_sources",
            return_value=[],
        ) as visible,
    ):
        await enrichment._get_artist_mbid(_artist(ranked=True))

    visible.assert_not_called()
    _library(enrichment).get_library_artist_toptracks.assert_awaited_once_with(
        "1", provider_filter=["spotify_1"]
    )


@pytest.mark.asyncio
async def test_artist_mbid_skips_top_tracks_no_music_provider_ranks() -> None:
    """Top tracks no music provider ranks are not resolved, so cost no streaming searches."""
    enrichment, identify_artist = _enrichment_with_musicbrainz(
        [], [_library_track("plain")], [_library_track("top")], None, None
    )

    assert await enrichment._get_artist_mbid(_artist()) is None

    _library(enrichment).get_library_artist_toptracks.assert_not_awaited()
    assert identify_artist.await_count == 2


@pytest.mark.asyncio
async def test_artist_mbid_skips_top_tracks_of_an_artist_only_on_local_files() -> None:
    """A music provider that does not rank top tracks leaves them unresolved too."""
    enrichment, _ = _enrichment_with_musicbrainz([], [_library_track("plain")], [], None, None)
    artist = Artist(
        item_id="1",
        provider="library",
        name="Radiohead",
        provider_mappings={
            ProviderMapping(
                item_id="radiohead",
                provider_domain="filesystem_local",
                provider_instance="filesystem_local_1",
            )
        },
    )

    assert await enrichment._get_artist_mbid(artist) is None

    _library(enrichment).get_library_artist_toptracks.assert_not_awaited()


@pytest.mark.asyncio
async def test_artist_mbid_tries_library_tracks_named_like_top_tracks_first() -> None:
    """Library tracks named like the artist's top tracks are tried, in the ranking's order."""
    tracks = [_library_track(name) for name in ("plain-1", "plain-2", "Creep", "Airbag", "Nude")]
    enrichment, identify_artist = _enrichment_with_musicbrainz(
        [], tracks, [], None, None, MB_ARTIST
    )
    titles = _title_provider(["Track nude", "Unknown", "track creep", "Track airbag"])
    _with_title_providers(enrichment, titles)
    artist = _artist()

    assert await enrichment._get_artist_mbid(artist) == (MBID, False)

    titles.get_artist_toptrack_titles.assert_awaited_once_with(artist, 25)
    _, _, ref_tracks = identify_artist.await_args_list[2].args
    # the first three library tracks were already tried
    assert [track.item_id for track in ref_tracks] == ["Nude", "Airbag"]
    _musicbrainz_of(enrichment).get_artist_by_track_titles.assert_not_awaited()


@pytest.mark.asyncio
async def test_artist_mbid_searches_musicbrainz_by_top_track_titles() -> None:
    """Without a library track of that name, MusicBrainz is searched by the titles."""
    enrichment, identify_artist = _enrichment_with_musicbrainz(
        [], [_library_track("plain")], [], None, None
    )
    _with_title_providers(enrichment, _title_provider(["Creep", "Karma Police"]))
    _musicbrainz_of(enrichment).get_artist_by_track_titles.return_value = MB_ARTIST

    assert await enrichment._get_artist_mbid(_artist()) == (MBID, True)

    assert identify_artist.await_count == 2
    _musicbrainz_of(enrichment).get_artist_by_track_titles.assert_awaited_once_with(
        "Radiohead", ["Creep", "Karma Police"]
    )


@pytest.mark.asyncio
async def test_artist_mbid_survives_a_failing_title_provider() -> None:
    """A title provider that fails is logged and skipped for the next one."""
    enrichment, _ = _enrichment_with_musicbrainz([], [], [], None, None)
    failing = _title_provider(ResourceTemporarilyUnavailable("rate limited"))
    _with_title_providers(enrichment, failing, _title_provider(["Creep"]))
    _musicbrainz_of(enrichment).get_artist_by_track_titles.return_value = MB_ARTIST

    assert await enrichment._get_artist_mbid(_artist()) == (MBID, True)

    failing.get_artist_toptrack_titles.assert_awaited_once()
    _musicbrainz_of(enrichment).get_artist_by_track_titles.assert_awaited_once_with(
        "Radiohead", ["Creep"]
    )


@pytest.mark.asyncio
async def test_artist_mbid_is_none_when_musicbrainz_does_not_know_the_artist() -> None:
    """An unresolved artist yields no id and is logged; tracks already tried are not resent."""
    track = _library_track("t")
    enrichment, identify_artist = _enrichment_with_musicbrainz(
        [_library_album("a")], [track], [track], None, None
    )

    assert await enrichment._get_artist_mbid(_artist()) is None

    assert identify_artist.await_count == 2
    cast("MagicMock", enrichment.logger).debug.assert_called_once()


@pytest.mark.asyncio
async def test_artist_mbid_shortcuts_skip_musicbrainz() -> None:
    """A known id or the Various Artists name never reaches MusicBrainz."""
    enrichment, identify_artist = _enrichment_with_musicbrainz([], [], [])
    known = _artist()
    known.mbid = MBID

    assert await enrichment._get_artist_mbid(known) == (MBID, False)
    assert await enrichment._get_artist_mbid(_artist("Various Artists")) == (
        VARIOUS_ARTISTS_MBID,
        True,
    )
    identify_artist.assert_not_awaited()


# ---------------------------------------------------------------------------
# MusicBrainz identity steps
# ---------------------------------------------------------------------------

RELEASE_ID = "5d9c6e8a-1c3b-4f2e-9a7d-2b8c4e6f0a11"
RELEASE_GROUP_ID = "7f1e2d3c-4b5a-4c6d-8e9f-0a1b2c3d4e55"
RECORDING_ID = "0c1d2e3f-4a5b-4c6d-9e8f-7a6b5c4d3e22"
OTHER_MBID = "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c33"
BARCODE = "0634904032463"
SPOTIFY_ALBUM_URL = "https://open.spotify.com/album/7eyQXxuf2nGj9d2367Gi5f"
SPOTIFY_TRACK_URL = "https://open.spotify.com/track/2Ex8hBvUhZjXjJpZjJZ0aA"
SPOTIFY_ARTIST_URL = "https://open.spotify.com/artist/4Z8W4fKeB5YxbusRsdQVPb"
DISCOGS_RELEASE_URL = "https://www.discogs.com/release/1119453"
DEEZER_ALBUM_URL = "https://www.deezer.com/album/302127"
DISCOGS_ARTIST_URL = "https://www.discogs.com/artist/3840"
SPOTIFY_MAPPING = ProviderMapping(
    item_id="7eyQXxuf2nGj9d2367Gi5f", provider_domain="spotify", provider_instance="spotify_1"
)


def _relation(url: str, ended: bool = False) -> MusicBrainzRelation:
    """Return a URL relation to the given link."""
    return MusicBrainzRelation(type="free streaming", url=MusicBrainzUrl(resource=url), ended=ended)


def _release(**overrides: Any) -> MusicBrainzRelease:
    """Return a resolved MusicBrainz release, an official 2016 reissue of a 2007 album."""
    release = MusicBrainzRelease(
        id=RELEASE_ID,
        title="In Rainbows",
        status="Official",
        date="2016-05-06",
        barcode=BARCODE,
        asin="B000TDA9YM",
        release_group=MusicBrainzReleaseGroup(
            id=RELEASE_GROUP_ID,
            title="In Rainbows",
            primary_type="Album",
            first_release_date="2007-10-10",
        ),
        relations=[_relation(SPOTIFY_ALBUM_URL), _relation(DISCOGS_RELEASE_URL)],
    )
    for key, value in overrides.items():
        setattr(release, key, value)
    return release


def _musicbrainz(
    release: MusicBrainzRelease | None = None,
    recording: MusicBrainzRecording | None = None,
    artist: MusicBrainzArtist | None = None,
) -> MagicMock:
    """Return a MusicBrainz provider stub that answers the identity lookups as given."""
    musicbrainz = MagicMock()
    musicbrainz.resolve_release = AsyncMock(return_value=release)
    musicbrainz.resolve_recording = AsyncMock(return_value=recording)
    musicbrainz.identify_artist = AsyncMock(return_value=None)
    musicbrainz.get_artist_details = AsyncMock(return_value=artist)
    musicbrainz.digital_edition = AsyncMock(return_value=None)
    return musicbrainz


def _record_aggregate_scopes(musicbrainz: MagicMock, *lookups: str) -> dict[str, list[Any]]:
    """
    Record the aggregate scope each of the MusicBrainz mock's lookups ran in.

    :param musicbrainz: The MusicBrainz provider mock.
    :param lookups: The names of the lookup methods to record.
    :return: Per lookup, the kind of the scope of each of its calls, None outside a scope.
    """
    active: list[MediaType] = []
    scopes: dict[str, list[Any]] = {lookup: [] for lookup in lookups}

    @asynccontextmanager
    async def _scope(kind: MediaType, _evidence: Any, **_kwargs: Any) -> Any:
        active.append(kind)
        try:
            yield
        finally:
            active.pop()

    def _recorded(lookup: str, original: AsyncMock) -> AsyncMock:
        async def _call(*args: Any, **kwargs: Any) -> Any:
            scopes[lookup].append(active[-1] if active else None)
            return await original(*args, **kwargs)

        return AsyncMock(side_effect=_call)

    musicbrainz.aggregate_answer = MagicMock(side_effect=_scope)
    for lookup in lookups:
        setattr(musicbrainz, lookup, _recorded(lookup, getattr(musicbrainz, lookup)))
    return scopes


def _logged_musicbrainz_unavailable(enrichment: MetadataEnrichmentMixin) -> bool:
    """Return whether the enrichment logged a lookup MusicBrainz could not answer right now."""
    return any(
        "could not be looked up on MusicBrainz right now" in call.args[0]
        for call in _logger(enrichment).debug.call_args_list
    )


def _album(external_ids: set[tuple[ExternalID, str]] | None = None, **kwargs: Any) -> Album:
    """Return a library album without provider mappings."""
    return Album(
        item_id="1",
        provider="library",
        name="In Rainbows",
        provider_mappings=set(),
        external_ids=external_ids or set(),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_album_identity_fills_the_blanks_and_keeps_existing_values() -> None:
    """MusicBrainz fills in what the album lacks; ids, year and type it has are kept."""
    enrichment = _enrichment(_musicbrainz(release=_release()))
    album = _album(
        {(ExternalID.MB_ALBUM, RELEASE_ID), (ExternalID.BARCODE, "0000000000000")},
        year=2001,
        album_type=AlbumType.EP,
    )

    await enrichment._update_album_metadata(album, force_refresh=True)

    assert album.mbid == RELEASE_ID
    assert album.get_external_id(ExternalID.BARCODE) == "0000000000000"
    assert (album.year, album.album_type) == (2001, AlbumType.EP)
    assert album.get_external_id(ExternalID.MB_RELEASEGROUP) == RELEASE_GROUP_ID
    assert album.get_external_id(ExternalID.ASIN) == "B000TDA9YM"
    assert album.get_external_id(ExternalID.DISCOGS) == "1119453"
    assert album.metadata.last_musicbrainz_lookup is not None
    _mass(enrichment).music.albums.update_item_in_library.assert_awaited_once_with("1", album)


@pytest.mark.asyncio
async def test_album_identity_fills_ids_year_and_type_of_a_bare_album() -> None:
    """A bare album gets the release id, barcode, first release year and type of its group."""
    enrichment = _enrichment(_musicbrainz(release=_release()))
    album = _album()

    await enrichment._update_album_metadata(album, force_refresh=True)

    assert album.mbid == RELEASE_ID
    assert album.get_external_id(ExternalID.BARCODE) == BARCODE
    assert (album.year, album.album_type) == (2007, AlbumType.ALBUM)


@pytest.mark.asyncio
async def test_album_identity_links_the_album_and_its_tracks() -> None:
    """The release's links go to the album linker, the loaded tracks on to the track linker."""
    release = _release()
    enrichment = _enrichment(_musicbrainz(release=release))
    albums = _mass(enrichment).music.albums
    albums.link_musicbrainz_mappings = AsyncMock(return_value=[SPOTIFY_MAPPING])
    db_tracks = [_track()]
    albums.get_library_album_tracks = AsyncMock(return_value=db_tracks)
    album = _album()

    await enrichment._update_album_metadata(album, force_refresh=True)

    albums.link_musicbrainz_mappings.assert_awaited_once_with(
        album, [SPOTIFY_ALBUM_URL, DISCOGS_RELEASE_URL]
    )
    albums.link_album_tracks.assert_awaited_once_with(
        album, db_tracks, release, link_providers=True
    )


@pytest.mark.asyncio
async def test_album_identity_links_the_digital_edition_after_the_release() -> None:
    """The release group's digital edition of the album's track count is linked after it."""
    release = _release()
    edition = MusicBrainzBarcodeRelease(
        id=OTHER_MBID,
        release_group=release.release_group,  # type: ignore[arg-type]
        status="Official",
        relations=[_relation(DEEZER_ALBUM_URL)],
    )
    musicbrainz = _musicbrainz(release=release)
    musicbrainz.digital_edition = AsyncMock(return_value=edition)
    scopes = _record_aggregate_scopes(musicbrainz, "resolve_release", "digital_edition")
    enrichment = _enrichment(musicbrainz)
    albums = _mass(enrichment).music.albums
    albums.link_musicbrainz_mappings = AsyncMock(return_value=[])
    db_tracks = [_track(), _track()]
    albums.get_library_album_tracks = AsyncMock(return_value=db_tracks)
    album = _album()

    await enrichment._update_album_metadata(album, force_refresh=True)

    musicbrainz.digital_edition.assert_awaited_once_with(release, 2, explicit=False)
    # both read the one aggregate of the album
    assert scopes == {"resolve_release": [MediaType.ALBUM], "digital_edition": [MediaType.ALBUM]}
    musicbrainz.aggregate_answer.assert_called_once_with(
        MediaType.ALBUM, musicbrainz.aggregate_evidence.return_value
    )
    assert albums.link_musicbrainz_mappings.await_args_list == [
        call(album, [SPOTIFY_ALBUM_URL, DISCOGS_RELEASE_URL]),
        call(album, [DEEZER_ALBUM_URL]),
    ]
    albums.link_album_tracks.assert_awaited_once()


@pytest.mark.asyncio
async def test_album_identity_takes_an_album_with_an_explicit_track_as_explicit() -> None:
    """An album flagged as not explicit is looked up as explicit when one of its tracks is."""
    release = _release()
    musicbrainz = _musicbrainz(release=release)
    enrichment = _enrichment(musicbrainz)
    db_tracks = [_track(), _track()]
    db_tracks[1].metadata.explicit = True
    _mass(enrichment).music.albums.get_library_album_tracks = AsyncMock(return_value=db_tracks)
    album = _album()
    album.metadata.explicit = False

    await enrichment._update_album_metadata(album, force_refresh=True)

    musicbrainz.resolve_release.assert_awaited_once_with(
        album, library_track_count=2, explicit=True
    )
    musicbrainz.digital_edition.assert_awaited_once_with(release, 2, explicit=True)


@pytest.mark.asyncio
async def test_album_identity_without_library_tracks_has_no_edition_step() -> None:
    """Without a track count to tell the editions apart, only the release is linked."""
    musicbrainz = _musicbrainz(release=_release())
    enrichment = _enrichment(musicbrainz)
    albums = _mass(enrichment).music.albums
    albums.link_musicbrainz_mappings = AsyncMock(return_value=[])
    albums.get_library_album_tracks = AsyncMock(return_value=[])

    await enrichment._update_album_metadata(_album(), force_refresh=True)

    musicbrainz.digital_edition.assert_not_awaited()
    albums.link_musicbrainz_mappings.assert_awaited_once()


@pytest.mark.asyncio
async def test_album_identity_follows_a_release_merged_into_another() -> None:
    """An album whose release MusicBrainz merged into another takes the other's id in place."""
    musicbrainz = _musicbrainz(release=_release())
    musicbrainz.get_release_details = AsyncMock(return_value=_release())
    enrichment = _enrichment(musicbrainz)
    album = _album({(ExternalID.MB_ALBUM, OTHER_MBID)})
    # a sync stored a Discogs id on the album while it was looked up
    _stored_item(enrichment, _album({(ExternalID.MB_ALBUM, OTHER_MBID), DISCOGS_ID}))

    await enrichment._update_album_metadata(album, force_refresh=True)

    assert album.mbid == RELEASE_ID
    assert (ExternalID.MB_ALBUM, OTHER_MBID) not in album.external_ids
    musicbrainz.get_release_details.assert_awaited_once_with(OTHER_MBID)
    _stored_ids(enrichment).assert_awaited_once_with(
        "1", {(ExternalID.MB_ALBUM, RELEASE_ID), DISCOGS_ID}
    )


@pytest.mark.asyncio
async def test_album_identity_keeps_a_release_musicbrainz_does_not_answer_for() -> None:
    """An album keeps a release id MusicBrainz does not answer for, which its mirror may lack."""
    musicbrainz = _musicbrainz(release=_release())
    musicbrainz.get_release_details = AsyncMock(side_effect=InvalidDataError("not found"))
    enrichment = _enrichment(musicbrainz)
    album = _album({(ExternalID.MB_ALBUM, OTHER_MBID)})

    await enrichment._update_album_metadata(album, force_refresh=True)

    assert album.mbid == OTHER_MBID
    _stored_ids(enrichment).assert_not_awaited()


@pytest.mark.asyncio
async def test_album_identity_keeps_a_release_id_musicbrainz_answers_with() -> None:
    """An album whose release id MusicBrainz answers with unchanged keeps it as it is."""
    musicbrainz = _musicbrainz(release=_release())
    musicbrainz.get_release_details = AsyncMock(return_value=_release())
    enrichment = _enrichment(musicbrainz)
    album = _album({(ExternalID.MB_ALBUM, RELEASE_ID)})

    await enrichment._update_album_metadata(album, force_refresh=True)

    assert album.mbid == RELEASE_ID
    musicbrainz.get_release_details.assert_not_awaited()
    _stored_ids(enrichment).assert_not_awaited()


@pytest.mark.asyncio
async def test_album_identity_with_linking_disabled_fills_ids_but_links_nothing() -> None:
    """With provider linking off the album still gets its ids; no provider is linked."""
    release = _release()
    enrichment = _enrichment(_musicbrainz(release=release))
    enrichment.link_providers_via_musicbrainz = False  # type: ignore[misc]
    albums = _mass(enrichment).music.albums
    db_tracks = [_track()]
    albums.get_library_album_tracks = AsyncMock(return_value=db_tracks)
    album = _album()

    assert await enrichment._link_album_to_musicbrainz(album) is False

    assert album.mbid == RELEASE_ID
    assert album.metadata.last_musicbrainz_lookup is not None
    albums.link_musicbrainz_mappings.assert_not_awaited()
    # the release still identifies the album's tracks, only the providers are left alone
    albums.link_album_tracks.assert_awaited_once_with(
        album, db_tracks, release, link_providers=False
    )


@pytest.mark.asyncio
async def test_album_identity_tells_musicbrainz_the_library_track_count() -> None:
    """The library's own track count tells the editions of a release group apart."""
    musicbrainz = _musicbrainz()
    enrichment = _enrichment(musicbrainz)
    _mass(enrichment).music.albums.get_library_album_tracks = AsyncMock(
        return_value=[_track(), _track(), _track()]
    )
    album = _album()

    await enrichment._update_album_metadata(album, force_refresh=True)

    musicbrainz.resolve_release.assert_awaited_once_with(
        album, library_track_count=3, explicit=False
    )


@pytest.mark.asyncio
async def test_album_identity_runs_before_the_metadata_providers() -> None:
    """The metadata providers already see the MusicBrainz id the identity step found."""
    enrichment = _enrichment(_musicbrainz(release=_release()))
    seen_mbids: list[str | None] = []
    provider = _metadata_provider("tadb", ProviderFeature.ALBUM_METADATA)
    provider.get_album_metadata = AsyncMock(side_effect=lambda album: seen_mbids.append(album.mbid))
    enrichment.providers = [provider]  # type: ignore[misc]

    await enrichment._update_album_metadata(_album(), force_refresh=True)

    assert seen_mbids == [RELEASE_ID]


@pytest.mark.asyncio
async def test_album_identity_marks_a_miss_without_linking() -> None:
    """An album MusicBrainz does not know is marked as looked up, and nothing is linked."""
    enrichment = _enrichment(_musicbrainz(release=None))
    album = _album()

    await enrichment._update_album_metadata(album, force_refresh=True)

    assert album.metadata.last_musicbrainz_lookup is not None
    assert album.external_ids == set()
    _mass(enrichment).music.albums.link_musicbrainz_mappings.assert_not_awaited()
    _mass(enrichment).music.albums.link_album_tracks.assert_not_awaited()


@pytest.mark.asyncio
async def test_album_identity_is_skipped_without_a_musicbrainz_provider() -> None:
    """Without MusicBrainz there is no lookup and no marker, but enrichment completes."""
    enrichment = _enrichment(musicbrainz=None)
    album = _album()

    await enrichment._update_album_metadata(album, force_refresh=True)

    assert album.metadata.last_musicbrainz_lookup is None
    assert album.metadata.last_refresh is not None
    _mass(enrichment).music.albums.update_item_in_library.assert_awaited_once()


@pytest.mark.asyncio
async def test_album_identity_failure_is_logged_and_left_for_the_next_run() -> None:
    """A temporarily failing lookup is logged quietly, not marked done and due again soon."""
    musicbrainz = _musicbrainz()
    musicbrainz.resolve_release = AsyncMock(side_effect=aiohttp.ClientError("mirror down"))
    enrichment = _enrichment(musicbrainz)
    album = _album()

    with patch(_ENRICHMENT_TIME, return_value=NOW):
        await enrichment._update_album_metadata(album, force_refresh=True)

    _logger(enrichment).warning.assert_not_called()
    assert _logged_musicbrainz_unavailable(enrichment)
    assert album.metadata.last_musicbrainz_lookup is None
    _mass(enrichment).music.albums.update_item_in_library.assert_awaited_once()
    assert album.metadata.last_refresh == NOW - REFRESH_INTERVAL + REFRESH_RETRY_INTERVAL


@pytest.mark.asyncio
async def test_album_identity_unexpected_failure_is_a_warning() -> None:
    """An unexpected lookup failure is a warning, not marked done and due at the usual time."""
    musicbrainz = _musicbrainz()
    musicbrainz.resolve_release = AsyncMock(side_effect=ValueError("bad payload"))
    enrichment = _enrichment(musicbrainz)
    album = _album()

    with patch(_ENRICHMENT_TIME, return_value=NOW):
        await enrichment._update_album_metadata(album, force_refresh=True)

    _logger(enrichment).warning.assert_called_once()
    assert album.metadata.last_musicbrainz_lookup is None
    _mass(enrichment).music.albums.update_item_in_library.assert_awaited_once()
    assert album.metadata.last_refresh == NOW


@pytest.mark.asyncio
async def test_album_without_musicbrainz_ids_is_due_again_soon_while_musicbrainz_is_down() -> None:
    """
    An album MusicBrainz cannot identify right now is due again soon.

    Without the MusicBrainz ids an album metadata provider such as the Cover Art Archive
    has nothing to look up and returns nothing instead of failing.
    """
    musicbrainz = _musicbrainz()
    musicbrainz.resolve_release = AsyncMock(side_effect=RetriesExhausted("x"))
    enrichment = _enrichment(musicbrainz)
    cover_art = _metadata_provider("Cover Art Archive", ProviderFeature.ALBUM_METADATA)
    cover_art.get_album_metadata = AsyncMock(return_value=None)
    enrichment.providers = [cover_art]  # type: ignore[misc]
    album = _album()

    with patch(_ENRICHMENT_TIME, return_value=NOW):
        await enrichment._update_album_metadata(album, force_refresh=True)

    cover_art.get_album_metadata.assert_awaited_once_with(album)
    assert album.mbid is None
    _mass(enrichment).music.albums.update_item_in_library.assert_awaited_once_with("1", album)
    assert album.metadata.last_refresh == NOW - REFRESH_INTERVAL + REFRESH_RETRY_INTERVAL


def _track(external_ids: set[tuple[ExternalID, str]] | None = None) -> Track:
    """Return a library track without provider mappings."""
    return Track(
        item_id="1",
        provider="library",
        name="15 Step",
        duration=237,
        provider_mappings=set(),
        external_ids=external_ids or set(),
    )


@pytest.mark.asyncio
async def test_track_identity_fills_recording_id_and_isrcs_and_links() -> None:
    """The recording's id and every ISRC the track lacks are filled in, then it is linked."""
    recording = MusicBrainzRecording(
        id=RECORDING_ID,
        title="15 Step",
        isrcs=["GBSTK0700001", "GBSTK0700002"],
        relations=[_relation(SPOTIFY_TRACK_URL)],
    )
    enrichment = _enrichment(_musicbrainz(recording=recording))
    track = _track({(ExternalID.ISRC, "GBSTK0700001")})

    await enrichment._update_track_metadata(track, force_refresh=True)

    assert track.mbid == RECORDING_ID
    assert {value for kind, value in track.external_ids if kind == ExternalID.ISRC} == {
        "GBSTK0700001",
        "GBSTK0700002",
    }
    assert track.metadata.last_musicbrainz_lookup is not None
    _mass(enrichment).music.tracks.link_musicbrainz_mappings.assert_awaited_once_with(
        track, [SPOTIFY_TRACK_URL]
    )
    _mass(enrichment).music.tracks.update_item_in_library.assert_awaited_once_with("1", track)


@pytest.mark.asyncio
async def test_track_refresh_keeps_the_provider_tracks_isrcs() -> None:
    """The ISRCs of the provider's full track are added to the library track's own."""
    enrichment = _enrichment()
    track = _track({(ExternalID.ISRC, "GBSTK0700001")})
    track.provider_mappings = {
        ProviderMapping(item_id="sp-1", provider_domain="spotify", provider_instance="spotify_1")
    }
    prov_track = _track({(ExternalID.ISRC, "USRC17607839"), (ExternalID.ISRC, "not-an-isrc")})
    _mass(enrichment).music.tracks.get_provider_item = AsyncMock(return_value=prov_track)

    await enrichment._update_track_metadata(track, force_refresh=True)

    assert {value for kind, value in track.external_ids if kind == ExternalID.ISRC} == {
        "GBSTK0700001",
        "USRC17607839",
    }
    _mass(enrichment).music.tracks.get_provider_item.assert_awaited_once_with(
        "sp-1", "spotify_1", force_refresh=True
    )
    _mass(enrichment).music.tracks.update_item_in_library.assert_awaited_once_with("1", track)


@pytest.mark.asyncio
async def test_track_identity_keeps_an_existing_recording_id_and_marks_a_miss() -> None:
    """A recording id the track carries wins; a track MusicBrainz does not know is marked."""
    recording = MusicBrainzRecording(id=RECORDING_ID, title="15 Step")
    enrichment = _enrichment(_musicbrainz(recording=recording))
    known = _track({(ExternalID.MB_RECORDING, OTHER_MBID)})
    await enrichment._update_track_metadata(known, force_refresh=True)
    assert known.mbid == OTHER_MBID

    enrichment = _enrichment(_musicbrainz(recording=None))
    unknown = _track()
    await enrichment._update_track_metadata(unknown, force_refresh=True)
    assert unknown.metadata.last_musicbrainz_lookup is not None
    assert unknown.external_ids == set()
    _mass(enrichment).music.tracks.link_musicbrainz_mappings.assert_not_awaited()


@pytest.mark.asyncio
async def test_track_identity_failure_is_left_for_the_next_run() -> None:
    """A track whose lookup fails temporarily is not marked as looked up and is due again soon."""
    musicbrainz = _musicbrainz()
    musicbrainz.resolve_recording = AsyncMock(side_effect=aiohttp.ClientError("mirror down"))
    enrichment = _enrichment(musicbrainz)
    track = _track()

    with patch(_ENRICHMENT_TIME, return_value=NOW):
        await enrichment._update_track_metadata(track, force_refresh=True)

    _logger(enrichment).warning.assert_not_called()
    assert _logged_musicbrainz_unavailable(enrichment)
    assert track.metadata.last_musicbrainz_lookup is None
    _mass(enrichment).music.tracks.update_item_in_library.assert_awaited_once_with("1", track)
    assert track.metadata.last_refresh == NOW - REFRESH_INTERVAL + REFRESH_RETRY_INTERVAL


@pytest.mark.asyncio
async def test_track_identity_unexpected_failure_is_a_warning() -> None:
    """An unexpected lookup failure is a warning, not marked done and due at the usual time."""
    musicbrainz = _musicbrainz()
    musicbrainz.resolve_recording = AsyncMock(side_effect=ValueError("bad payload"))
    enrichment = _enrichment(musicbrainz)
    track = _track()

    with patch(_ENRICHMENT_TIME, return_value=NOW):
        await enrichment._update_track_metadata(track, force_refresh=True)

    _logger(enrichment).warning.assert_called_once()
    assert track.metadata.last_musicbrainz_lookup is None
    _mass(enrichment).music.tracks.update_item_in_library.assert_awaited_once_with("1", track)
    assert track.metadata.last_refresh == NOW


def test_fill_track_from_recording_reports_whether_the_track_gained_an_id() -> None:
    """The recording id and valid ISRCs count as a change; nothing new or invalid does not."""
    recording = MusicBrainzRecording(id=RECORDING_ID, title="15 Step", isrcs=["GBSTK0700001"])

    assert fill_track_from_recording(_track(), recording) is True

    known = _track({(ExternalID.MB_RECORDING, OTHER_MBID)})
    assert fill_track_from_recording(known, recording) is True
    assert known.mbid == OTHER_MBID

    complete = _track({(ExternalID.MB_RECORDING, RECORDING_ID), (ExternalID.ISRC, "GBSTK0700001")})
    assert fill_track_from_recording(complete, recording) is False

    placeholder = MusicBrainzRecording(id=RECORDING_ID, title="15 Step", isrcs=["unknown"])
    assert fill_track_from_recording(complete, placeholder) is False
    assert (ExternalID.ISRC, "unknown") not in complete.external_ids


@pytest.mark.asyncio
async def test_artist_identity_fills_discogs_and_links() -> None:
    """A known artist gets its Discogs id from MusicBrainz and is linked through its links."""
    details = MusicBrainzArtist(
        id=OTHER_MBID,
        name="Radiohead",
        sort_name="Radiohead",
        relations=[
            _relation(SPOTIFY_ARTIST_URL),
            _relation(DISCOGS_ARTIST_URL),
            _relation("https://www.deezer.com/artist/399", ended=True),
        ],
    )
    musicbrainz = _musicbrainz(artist=details)
    enrichment = _enrichment(musicbrainz)
    artist = Artist(
        item_id="1",
        provider="library",
        name="Radiohead",
        provider_mappings=set(),
        external_ids={(ExternalID.MB_ARTIST, OTHER_MBID)},
    )

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    musicbrainz.get_artist_details.assert_awaited_once_with(OTHER_MBID)
    assert artist.get_external_id(ExternalID.DISCOGS) == "3840"
    assert artist.metadata.last_musicbrainz_lookup is not None
    _mass(enrichment).music.artists.link_musicbrainz_mappings.assert_awaited_once_with(
        artist, [SPOTIFY_ARTIST_URL, DISCOGS_ARTIST_URL]
    )


@pytest.mark.asyncio
async def test_artist_identity_failure_is_left_for_the_next_run() -> None:
    """An artist whose MusicBrainz details cannot be fetched now is left unmarked and due soon."""
    musicbrainz = _musicbrainz()
    musicbrainz.get_artist_details = AsyncMock(side_effect=aiohttp.ClientError("mirror down"))
    enrichment = _enrichment(musicbrainz)
    artist = Artist(
        item_id="1",
        provider="library",
        name="Radiohead",
        provider_mappings=set(),
        external_ids={(ExternalID.MB_ARTIST, OTHER_MBID)},
    )

    with patch(_ENRICHMENT_TIME, return_value=NOW):
        await enrichment._update_artist_metadata(artist, force_refresh=True)

    _logger(enrichment).warning.assert_not_called()
    assert _logged_musicbrainz_unavailable(enrichment)
    assert artist.metadata.last_musicbrainz_lookup is None
    _mass(enrichment).music.artists.link_musicbrainz_mappings.assert_not_awaited()
    assert artist.metadata.last_refresh == NOW - REFRESH_INTERVAL + REFRESH_RETRY_INTERVAL


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", [MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK])
@pytest.mark.parametrize(
    ("error", "temporary"),
    [(RetriesExhausted("x"), True), (ValueError("bad payload"), False)],
    ids=["temporary", "unexpected"],
)
async def test_identity_step_reports_whether_its_lookup_failed_temporarily(
    media_type: MediaType, error: Exception, temporary: bool
) -> None:
    """A failed lookup is never marked done; only a temporary failure is logged quietly."""
    musicbrainz = _musicbrainz()
    item: Artist | Album | Track
    if media_type == MediaType.ARTIST:
        musicbrainz.get_artist_details = AsyncMock(side_effect=error)
        item = _artist()
        item.mbid = OTHER_MBID
    elif media_type == MediaType.ALBUM:
        musicbrainz.resolve_release = AsyncMock(side_effect=error)
        item = _album()
    else:
        musicbrainz.resolve_recording = AsyncMock(side_effect=error)
        item = _track()
    enrichment = _enrichment(musicbrainz)

    link = getattr(enrichment, f"_link_{media_type.value}_to_musicbrainz")
    assert await link(item) is temporary

    assert item.metadata.last_musicbrainz_lookup is None
    assert _logged_musicbrainz_unavailable(enrichment) is temporary
    assert _logger(enrichment).warning.called is not temporary


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", [MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK])
async def test_identity_step_passes_on_an_item_removed_from_the_library(
    media_type: MediaType,
) -> None:
    """An item removed from the library while it is linked ends the update, not as a warning."""
    recording = MusicBrainzRecording(id=RECORDING_ID, title="15 Step", isrcs=[], relations=[])
    details = MusicBrainzArtist(id=OTHER_MBID, name="Radiohead", sort_name="Radiohead")
    enrichment = _enrichment(_musicbrainz(release=_release(), recording=recording, artist=details))
    item: Artist | Album | Track
    if media_type == MediaType.ARTIST:
        item = _artist()
        item.mbid = OTHER_MBID
    elif media_type == MediaType.ALBUM:
        item = _album()
    else:
        item = _track()
    music = _mass(enrichment).music
    getattr(music, f"{media_type.value}s").link_musicbrainz_mappings = AsyncMock(
        side_effect=MediaNotFoundError("removed")
    )
    music.get_controller.return_value.get_library_item = AsyncMock(
        side_effect=MediaNotFoundError("removed")
    )

    with pytest.raises(MediaNotFoundError):
        await getattr(enrichment, f"_link_{media_type.value}_to_musicbrainz")(item)

    _logger(enrichment).warning.assert_not_called()


@pytest.mark.asyncio
async def test_album_identity_step_warns_on_a_track_removed_from_the_library() -> None:
    """A track of the album merged away while it is linked is a link error of an album still there."""
    enrichment = _enrichment(_musicbrainz(release=_release()))
    album = _album()
    music = _mass(enrichment).music
    music.albums.link_album_tracks = AsyncMock(side_effect=MediaNotFoundError("track merged"))
    music.get_controller.return_value.get_library_item = AsyncMock(return_value=album)

    assert await enrichment._link_album_to_musicbrainz(album) is False

    _logger(enrichment).warning.assert_called_once()


@pytest.mark.asyncio
async def test_artist_identity_marks_various_artists_without_looking_it_up() -> None:
    """Various Artists is nobody's discography: marked as looked up, never linked."""
    musicbrainz = _musicbrainz()
    enrichment = _enrichment(musicbrainz)
    artist = Artist(
        item_id="1", provider="library", name="Various Artists", provider_mappings=set()
    )

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert artist.mbid == VARIOUS_ARTISTS_MBID
    assert artist.metadata.last_musicbrainz_lookup is not None
    musicbrainz.get_artist_details.assert_not_awaited()
    _mass(enrichment).music.artists.link_musicbrainz_mappings.assert_not_awaited()


@pytest.mark.asyncio
async def test_artist_identity_marks_an_artist_musicbrainz_does_not_know() -> None:
    """An artist that stays without an id is marked as looked up and not linked."""
    musicbrainz = _musicbrainz()
    enrichment = _enrichment(musicbrainz)
    for listing in ("albums", "tracks", "get_library_artist_toptracks"):
        setattr(_mass(enrichment).music.artists, listing, AsyncMock(return_value=[]))
    artist = Artist(item_id="1", provider="library", name="Nobody", provider_mappings=set())

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert artist.mbid is None
    assert artist.metadata.last_musicbrainz_lookup is not None
    musicbrainz.get_artist_details.assert_not_awaited()
    _mass(enrichment).music.artists.link_musicbrainz_mappings.assert_not_awaited()


@pytest.mark.asyncio
async def test_artist_identity_with_linking_disabled_fills_discogs_but_links_nothing() -> None:
    """With provider linking off the artist still gets its Discogs id; no provider is linked."""
    details = MusicBrainzArtist(
        id=OTHER_MBID,
        name="Radiohead",
        sort_name="Radiohead",
        relations=[_relation(SPOTIFY_ARTIST_URL), _relation(DISCOGS_ARTIST_URL)],
    )
    enrichment = _enrichment(_musicbrainz(artist=details))
    enrichment.link_providers_via_musicbrainz = False  # type: ignore[misc]
    artist = Artist(
        item_id="1",
        provider="library",
        name="Radiohead",
        provider_mappings=set(),
        external_ids={(ExternalID.MB_ARTIST, OTHER_MBID)},
    )

    assert await enrichment._link_artist_to_musicbrainz(artist) is False

    assert artist.get_external_id(ExternalID.DISCOGS) == "3840"
    assert artist.metadata.last_musicbrainz_lookup is not None
    _mass(enrichment).music.artists.link_musicbrainz_mappings.assert_not_awaited()


@pytest.mark.asyncio
async def test_artist_identity_reads_the_artist_through_its_aggregate() -> None:
    """The details of an artist with a known id are read through its aggregate."""
    musicbrainz = _musicbrainz(
        artist=MusicBrainzArtist(id=OTHER_MBID, name="Radiohead", sort_name="Radiohead")
    )
    scopes = _record_aggregate_scopes(musicbrainz, "get_artist_details")
    enrichment = _enrichment(musicbrainz)
    artist = Artist(
        item_id="1",
        provider="library",
        name="Radiohead",
        provider_mappings=set(),
        external_ids={(ExternalID.MB_ARTIST, OTHER_MBID)},
    )

    assert await enrichment._link_artist_to_musicbrainz(artist) is False

    musicbrainz.aggregate_evidence.assert_called_once_with(artist)
    assert scopes == {"get_artist_details": [MediaType.ARTIST]}


@pytest.mark.asyncio
async def test_artist_identity_stores_the_type_and_life_span_it_looked_up() -> None:
    """The artist details fetched for linking also fill in the artist's type and life span."""
    details = MusicBrainzArtist(
        id=OTHER_MBID,
        name="Johnny Cash",
        sort_name="Cash, Johnny",
        type="Person",
        life_span=MusicBrainzLifeSpan(begin="1932-02-26", end="2003-09-12", ended=True),
    )
    musicbrainz = _musicbrainz(artist=details)
    enrichment = _enrichment(musicbrainz)
    artist = Artist(
        item_id="1",
        provider="library",
        name="Johnny Cash",
        provider_mappings=set(),
        external_ids={(ExternalID.MB_ARTIST, OTHER_MBID)},
    )

    assert await enrichment._link_artist_to_musicbrainz(artist) is False

    musicbrainz.get_artist_details.assert_awaited_once_with(OTHER_MBID)
    assert artist.metadata.artist_entity_type == ArtistEntityType.PERSON
    assert artist.metadata.life_span == LifeSpan(begin="1932-02-26", end="2003-09-12", ended=True)


def _merged_artist(external_ids: set[tuple[ExternalID, str]] | None = None) -> Artist:
    """Return a library artist whose MusicBrainz details answer with the id MBID."""
    return Artist(
        item_id="1",
        provider="library",
        name="Radiohead",
        provider_mappings=set(),
        external_ids=external_ids or set(),
    )


def _musicbrainz_answering_with(mbid: str) -> MagicMock:
    """Return a MusicBrainz provider stub whose artist details carry the given id."""
    return _musicbrainz(artist=MusicBrainzArtist(id=mbid, name="Radiohead", sort_name="Radiohead"))


@pytest.mark.asyncio
async def test_artist_identity_follows_an_artist_merged_into_another() -> None:
    """An artist MusicBrainz merged into another takes the other's id in place of its own."""
    enrichment = _enrichment(_musicbrainz_answering_with(MBID))
    artist = _merged_artist({(ExternalID.MB_ARTIST, OTHER_MBID)})
    # a sync stored a Discogs id on the artist while it was looked up
    _stored_item(enrichment, _merged_artist({(ExternalID.MB_ARTIST, OTHER_MBID), DISCOGS_ID}))

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert artist.mbid == MBID
    assert (ExternalID.MB_ARTIST, OTHER_MBID) not in artist.external_ids
    _stored_ids(enrichment).assert_awaited_once_with(
        "1", {(ExternalID.MB_ARTIST, MBID), DISCOGS_ID}
    )


@pytest.mark.asyncio
async def test_artist_identity_merges_the_library_artists_sharing_a_followed_id() -> None:
    """An artist that followed a merge is merged with the library artists holding the new id."""
    enrichment = _enrichment(_musicbrainz_answering_with(MBID))
    artist = _merged_artist({(ExternalID.MB_ARTIST, OTHER_MBID)})
    _stored_item(enrichment, _merged_artist({(ExternalID.MB_ARTIST, OTHER_MBID)}))

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    _stored_ids(enrichment).assert_awaited_once_with("1", {(ExternalID.MB_ARTIST, MBID)})
    _logger(enrichment).warning.assert_not_called()

    artists = _mass(enrichment).music.artists
    artists.merge_library_artists_by_mbid.assert_awaited_once_with(1, MBID)


@pytest.mark.asyncio
async def test_artist_identity_does_not_follow_an_id_a_name_search_found() -> None:
    """An id only a name search found may be a namesake's, so a merge it leads to is not followed."""
    enrichment = _enrichment(_musicbrainz_answering_with(MBID))
    enrichment._get_artist_mbid = AsyncMock(return_value=(OTHER_MBID, True))  # type: ignore[method-assign]
    artist = _merged_artist()

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert artist.mbid == OTHER_MBID
    artists = _mass(enrichment).music.artists
    _stored_ids(enrichment).assert_not_awaited()
    artists.merge_library_artists_by_mbid.assert_not_awaited()


@pytest.mark.asyncio
async def test_artist_identity_keeps_an_id_musicbrainz_answers_with() -> None:
    """An artist whose id MusicBrainz answers with unchanged keeps it and merges nothing."""
    enrichment = _enrichment(_musicbrainz_answering_with(MBID))
    artist = _merged_artist({(ExternalID.MB_ARTIST, MBID)})

    await enrichment._update_artist_metadata(artist, force_refresh=True)

    assert artist.mbid == MBID
    artists = _mass(enrichment).music.artists
    _stored_ids(enrichment).assert_not_awaited()
    artists.merge_library_artists_by_mbid.assert_not_awaited()


@pytest.mark.asyncio
async def test_track_identity_with_linking_disabled_fills_ids_but_links_nothing() -> None:
    """With provider linking off the track still gets its recording id; no provider is linked."""
    recording = MusicBrainzRecording(
        id=RECORDING_ID,
        title="15 Step",
        isrcs=["GBSTK0700001"],
        relations=[_relation(SPOTIFY_TRACK_URL)],
    )
    enrichment = _enrichment(_musicbrainz(recording=recording))
    enrichment.link_providers_via_musicbrainz = False  # type: ignore[misc]
    track = _track()

    assert await enrichment._link_track_to_musicbrainz(track) is False

    assert track.mbid == RECORDING_ID
    assert (ExternalID.ISRC, "GBSTK0700001") in track.external_ids
    assert track.metadata.last_musicbrainz_lookup is not None
    _mass(enrichment).music.tracks.link_musicbrainz_mappings.assert_not_awaited()


def _bypass_recorded(enrichment: MetadataEnrichmentMixin, *stubs: AsyncMock) -> list[bool]:
    """
    Let the cache bypass work for real and record it on every call of the given stubs.

    :param enrichment: The enrichment mixin whose cache bypass is wired up.
    :param stubs: The stubs to record the state of the cache bypass on, each keeping its answer.
    :return: The list the recorded states are appended to.
    """
    _mass(enrichment).cache.handle_refresh = lambda bypass: CacheController.handle_refresh(
        cast("Any", None), bypass
    )
    seen: list[bool] = []
    for stub in stubs:
        answers = iter(stub.side_effect) if stub.side_effect else None

        async def record(
            *_args: Any, answers: Any = answers, answer: Any = stub.return_value, **_kwargs: Any
        ) -> Any:
            seen.append(BYPASS_CACHE.get())
            return next(answers) if answers else answer

        stub.side_effect = record
    return seen


async def _link_with_bypass_recorded(kind: str, force_refresh: bool) -> list[bool]:
    """
    Link an item through MusicBrainz and return the cache bypass state of each lookup it made.

    :param kind: Artist, album, track or artist_mbid.
    :param force_refresh: Whether the link is forced.
    """
    musicbrainz = _musicbrainz(
        release=_release(),
        recording=MusicBrainzRecording(id=RECORDING_ID, title="15 Step"),
        artist=MusicBrainzArtist(id=OTHER_MBID, name="Radiohead", sort_name="Radiohead"),
    )
    musicbrainz.identify_artist.return_value = IdentifiedArtist(MB_ARTIST, False)
    enrichment = _enrichment(musicbrainz)
    seen = _bypass_recorded(
        enrichment,
        musicbrainz.get_artist_details,
        musicbrainz.resolve_release,
        musicbrainz.resolve_recording,
        musicbrainz.identify_artist,
    )
    if kind == "artist":
        artist = _merged_artist({(ExternalID.MB_ARTIST, OTHER_MBID)})
        await enrichment._link_artist_to_musicbrainz(artist, force_refresh=force_refresh)
    elif kind == "album":
        await enrichment._link_album_to_musicbrainz(_album(), force_refresh=force_refresh)
    elif kind == "track":
        await enrichment._link_track_to_musicbrainz(_track(), force_refresh=force_refresh)
    else:
        await enrichment._get_artist_mbid(_merged_artist(), force_refresh=force_refresh)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("force_refresh", [True, False])
@pytest.mark.parametrize("kind", ["artist", "album", "track", "artist_mbid"])
async def test_musicbrainz_lookup_bypasses_the_cache_only_when_forced(
    kind: str, force_refresh: bool
) -> None:
    """The MusicBrainz lookup of a link asks again when forced and may read the cache otherwise."""
    assert await _link_with_bypass_recorded(kind, force_refresh) == [force_refresh]


@pytest.mark.asyncio
async def test_artist_mbid_bypasses_the_cache_for_every_lookup_but_nothing_else() -> None:
    """A forced artist identification asks MusicBrainz again each time, the library and providers not."""
    albums = [_library_album("a")]
    tracks = [_library_track(f"t{i}") for i in range(1, 5)]
    enrichment, identify_artist = _enrichment_with_musicbrainz(
        albums, tracks, [_library_track("top")], None, None, None, None
    )
    _with_title_providers(enrichment, _title_provider(["Track t4"]))
    musicbrainz = _musicbrainz_of(enrichment)
    seen = _bypass_recorded(
        enrichment,
        identify_artist,
        musicbrainz.get_artist_by_track_titles,
        _library(enrichment).albums,
        _library(enrichment).tracks,
        _library(enrichment).get_library_artist_toptracks,
        *(
            provider.get_artist_toptrack_titles
            for provider in _mass(enrichment).get_providers_supporting_feature.return_value
        ),
    )

    await enrichment._get_artist_mbid(_artist(ranked=True), force_refresh=True)

    assert identify_artist.await_count == 4
    # the library listings, top tracks and title listing read without the bypass, the five
    # MusicBrainz lookups with it
    assert seen == [True, False, False, True, False, True, False, True, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["artist", "album", "track"])
async def test_forced_link_does_not_force_the_work_after_the_lookup(kind: str) -> None:
    """The work after a forced lookup, which can reach the music providers, reads the cache as usual."""
    relations = [_relation(SPOTIFY_ARTIST_URL)]
    musicbrainz = _musicbrainz(
        release=_release(),
        recording=MusicBrainzRecording(id=RECORDING_ID, title="15 Step", relations=relations),
        artist=MusicBrainzArtist(
            id=OTHER_MBID, name="Radiohead", sort_name="Radiohead", relations=relations
        ),
    )
    musicbrainz.get_release_details = AsyncMock(return_value=_release())
    enrichment = _enrichment(musicbrainz)
    _stored_item(enrichment, _album({(ExternalID.MB_ALBUM, OTHER_MBID)}))
    music = _mass(enrichment).music
    followers = {
        "artist": [music.artists.link_musicbrainz_mappings],
        "album": [
            music.albums.link_musicbrainz_mappings,
            music.albums.link_album_tracks,
        ],
        "track": [
            music.tracks.merge_recording_duplicates,
            music.tracks.link_musicbrainz_mappings,
        ],
    }[kind]
    seen = _bypass_recorded(enrichment, *followers)
    merged_lookup = _bypass_recorded(enrichment, musicbrainz.get_release_details)

    if kind == "artist":
        artist = _merged_artist({(ExternalID.MB_ARTIST, OTHER_MBID)})
        await enrichment._link_artist_to_musicbrainz(artist, force_refresh=True)
    elif kind == "album":
        # a stored release that differs from the identified one is looked up again
        await enrichment._link_album_to_musicbrainz(
            _album({(ExternalID.MB_ALBUM, OTHER_MBID)}), force_refresh=True
        )
    else:
        await enrichment._link_track_to_musicbrainz(_track(), force_refresh=True)

    assert seen == [False] * len(followers)
    # the lookup of a merged release is a MusicBrainz lookup too, so it is forced as well
    assert merged_lookup == ([True] if kind == "album" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("force_refresh", [True, False])
@pytest.mark.parametrize("media_type", list(_ITEM_TYPES))
async def test_update_hands_the_forced_refresh_to_the_musicbrainz_link(
    media_type: MediaType, force_refresh: bool
) -> None:
    """A metadata update asks MusicBrainz again exactly when the update itself is forced."""
    enrichment = _enrichment()
    link = AsyncMock(return_value=False)
    item = _item(media_type, MediaItemMetadata())
    if media_type == MediaType.ARTIST:
        enrichment._link_artist_to_musicbrainz = link  # type: ignore[method-assign]
        item.external_ids.clear()
        enrichment._get_artist_mbid = AsyncMock(return_value=None)  # type: ignore[method-assign]
    elif media_type == MediaType.ALBUM:
        enrichment._link_album_to_musicbrainz = link  # type: ignore[method-assign]
    else:
        enrichment._link_track_to_musicbrainz = link  # type: ignore[method-assign]

    await _update(enrichment, item, force_refresh)

    link.assert_awaited_once()
    assert link.await_args_list[0].kwargs["force_refresh"] is force_refresh
    if media_type == MediaType.ARTIST:
        mbid_lookup = cast("AsyncMock", enrichment._get_artist_mbid)
        assert mbid_lookup.await_args_list[0].kwargs["force_refresh"] is force_refresh
