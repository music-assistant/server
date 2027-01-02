"""An unlisted artist or album stays as long as its source still has library tracks of it."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import pytest
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import MediaType, ProviderFeature, ProviderType
from music_assistant_models.helpers import set_global_cache_values
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    ItemMapping,
    ProviderMapping,
    Track,
    UniqueList,
)
from music_assistant_models.provider import ProviderManifest

from music_assistant.constants import (
    CONF_ENTRY_LIBRARY_SYNC_TRACKS,
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_FAVORITES,
    DB_TABLE_MEDIA_PROGRESS,
    DB_TABLE_PROVIDER_MAPPINGS,
)
from music_assistant.helpers.json import serialize_to_json
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.mass import MusicAssistant

INSTANCE = "opensubsonic--test"
OTHER_INSTANCE = "jellyfin--test"
USER = "user-1"
# the order in which the syncs of a provider are started
SYNC_ORDER = (MediaType.ARTIST, MediaType.ALBUM, MediaType.TRACK)


@dataclass(frozen=True)
class _Song:
    """A song at the source, with its tags."""

    item_id: str = "song-1"
    artist: str = "Old Artist"
    album: str = "Old Album"
    album_artist: str = "Old Artist"


class _MediaServerStub(MusicProvider):
    """A music source that lists the artists and albums its songs are tagged with."""

    def __init__(
        self,
        mass: MusicAssistant,
        *,
        instance: str = INSTANCE,
        streaming: bool = False,
        sync_tracks: bool = True,
        list_tracks: bool = True,
    ) -> None:
        domain = instance.split("--", maxsplit=1)[0]
        manifest = ProviderManifest(
            type=ProviderType.MUSIC,
            domain=domain,
            name=domain,
            description=domain,
            codeowners=["@music-assistant"],
        )
        config = ProviderConfig(
            values={
                CONF_ENTRY_LIBRARY_SYNC_TRACKS.key: replace(
                    CONF_ENTRY_LIBRARY_SYNC_TRACKS, value=sync_tracks
                )
            },
            type=ProviderType.MUSIC,
            domain=domain,
            instance_id=instance,
            name=domain,
        )
        self._streaming = streaming
        self._features = {ProviderFeature.LIBRARY_ARTISTS, ProviderFeature.LIBRARY_ALBUMS}
        if list_tracks:
            self._features.add(ProviderFeature.LIBRARY_TRACKS)
        self.songs: list[_Song] = []
        super().__init__(mass, manifest, config)
        self.available = True

    @property
    def supported_features(self) -> set[ProviderFeature]:
        """Return the features of the stub."""
        return self._features

    @property
    def is_streaming_provider(self) -> bool:
        """Return True if the stub plays the part of a streaming service."""
        return self._streaming

    async def get_library_artists(self) -> AsyncGenerator[Artist]:
        """Yield the artists the songs are tagged with."""
        for name in sorted({x.artist for x in self.songs} | {x.album_artist for x in self.songs}):
            yield await self.get_artist(name)

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Return an artist by its name, which is its id at the source."""
        return Artist(
            item_id=prov_artist_id,
            provider=self.instance_id,
            name=prov_artist_id,
            provider_mappings={self._mapping(prov_artist_id)},
        )

    async def get_library_albums(self) -> AsyncGenerator[Album]:
        """Yield the albums the songs are tagged with."""
        for name, album_artist in sorted({(x.album, x.album_artist) for x in self.songs}):
            yield self._album(name, album_artist)

    async def get_library_tracks(self) -> AsyncGenerator[Track]:
        """Yield the songs."""
        for song in self.songs:
            yield self._track(song)

    def _track(self, song: _Song) -> Track:
        return Track(
            item_id=song.item_id,
            provider=self.instance_id,
            name=song.item_id,
            duration=200,
            artists=UniqueList([self._artist_mapping(song.artist)]),
            album=self._album(song.album, song.album_artist),
            provider_mappings={self._mapping(song.item_id)},
        )

    def _album(self, name: str, album_artist: str) -> Album:
        return Album(
            item_id=name,
            provider=self.instance_id,
            name=name,
            artists=UniqueList([self._artist_mapping(album_artist)]),
            provider_mappings={self._mapping(name)},
        )

    def _artist_mapping(self, name: str) -> ItemMapping:
        return ItemMapping(
            media_type=MediaType.ARTIST, item_id=name, provider=self.instance_id, name=name
        )

    def _mapping(self, item_id: str) -> ProviderMapping:
        return ProviderMapping(
            item_id=item_id, provider_domain=self.domain, provider_instance=self.instance_id
        )

    def _handle_sync_item_failure(
        self, media_type: MediaType, item_ref: str | None, err: Exception
    ) -> None:
        """Fail the test instead of swallowing a per-item failure."""
        raise AssertionError(f"sync swallowed a failure for {item_ref}: {err!r}")


async def _add_source(mass: MusicAssistant, **kwargs: Any) -> _MediaServerStub:
    """Load a stub source and return it."""
    source = _MediaServerStub(mass, **kwargs)
    mass._providers[source.instance_id] = source
    await set_global_cache_values({"available_providers": set(mass._providers)})
    return source


async def _sync(
    source: _MediaServerStub, *songs: _Song, media_types: tuple[MediaType, ...] = SYNC_ORDER
) -> None:
    """Run the library syncs of the source while it holds the given songs."""
    source.songs = list(songs)
    for media_type in media_types:
        await source.sync_library(media_type)


async def _library_id(mass: MusicAssistant, media_type: MediaType, item_id: str) -> int | None:
    """Return the library id of an item of the source, None if it is not in the database."""
    row = await mass.music.database.get_row(
        DB_TABLE_PROVIDER_MAPPINGS,
        {
            "media_type": media_type.value,
            "provider_instance": INSTANCE,
            "provider_item_id": item_id,
        },
    )
    return int(row["item_id"]) if row else None


async def _add_user_data(mass: MusicAssistant, track_id: int) -> None:
    """Store a like and a play of a library track."""
    await mass.music.favorites.set(MediaType.TRACK, track_id, True, [USER])
    await mass.music.database.insert(
        DB_TABLE_MEDIA_PROGRESS,
        {
            "item_id": str(track_id),
            "provider": "library",
            "media_type": MediaType.TRACK.value,
            "name": "song-1",
            "timestamp": 1_700_000_000,
            "seconds_played": 42,
            "userid": USER,
        },
    )


async def _user_data(mass: MusicAssistant, track_id: int) -> tuple[bool | None, int | None]:
    """Return the like and the played seconds stored for a library track."""
    match = {"media_type": MediaType.TRACK.value, "item_id": track_id}
    like = await mass.music.database.get_row(DB_TABLE_FAVORITES, match)
    progress = await mass.music.database.get_row(
        DB_TABLE_MEDIA_PROGRESS, {**match, "item_id": str(track_id)}
    )
    return bool(like["favorite"]) if like else None, progress[
        "seconds_played"
    ] if progress else None


@pytest.mark.parametrize(
    ("retagged", "gone_type", "gone_id"),
    [
        (_Song(artist="New Artist", album_artist="New Artist"), MediaType.ARTIST, "Old Artist"),
        (_Song(album="New Album"), MediaType.ALBUM, "Old Album"),
    ],
    ids=["artist", "album"],
)
async def test_a_retagged_track_keeps_its_library_row(
    music_mass_with_audio_analysis: MusicAssistant,
    retagged: _Song,
    gone_type: MediaType,
    gone_id: str,
) -> None:
    """A track whose old artist or album is gone at the source keeps its row, like and play."""
    mass = music_mass_with_audio_analysis
    source = await _add_source(mass)
    await _sync(source, _Song())
    track_id = await _library_id(mass, MediaType.TRACK, "song-1")
    assert track_id is not None
    await _add_user_data(mass, track_id)

    for _ in range(3):
        await _sync(source, retagged)
        assert await _library_id(mass, MediaType.TRACK, "song-1") == track_id
        assert await _user_data(mass, track_id) == (True, 42)
    assert await _library_id(mass, gone_type, gone_id) is not None


async def test_an_old_album_is_removed_once_its_track_moved_away(
    music_mass_with_audio_analysis: MusicAssistant,
) -> None:
    """The first run after the library track left the unlisted album removes only the album."""
    mass = music_mass_with_audio_analysis
    source = await _add_source(mass)
    await _sync(source, _Song())
    track_id = await _library_id(mass, MediaType.TRACK, "song-1")
    retagged = _Song(album="New Album")
    await _sync(source, retagged)
    old_album_id = await _library_id(mass, MediaType.ALBUM, "Old Album")
    assert old_album_id is not None

    await mass.music.database.delete(DB_TABLE_ALBUM_TRACKS, {"album_id": old_album_id})
    await _sync(source, retagged)

    assert await _library_id(mass, MediaType.ALBUM, "Old Album") is None
    assert await _library_id(mass, MediaType.TRACK, "song-1") == track_id


async def test_an_album_artist_is_kept_for_the_tracks_on_its_albums(
    music_mass_with_audio_analysis: MusicAssistant,
) -> None:
    """A track by someone else, on an album of the artist that is gone, keeps its row."""
    mass = music_mass_with_audio_analysis
    source = await _add_source(mass)
    song = _Song(artist="Guest")
    await _sync(source, song)
    track_id = await _library_id(mass, MediaType.TRACK, "song-1")
    assert track_id is not None

    await _sync(source, replace(song, album_artist="New Artist"))

    assert await _library_id(mass, MediaType.TRACK, "song-1") == track_id


async def test_an_artist_deleted_with_its_tracks_is_removed(
    music_mass_with_audio_analysis: MusicAssistant,
) -> None:
    """Artist, album and track are gone after a second round, and the other songs stay."""
    mass = music_mass_with_audio_analysis
    source = await _add_source(mass)
    kept = _Song("song-2", "Other Artist", "Other Album", "Other Artist")
    await _sync(source, _Song(), kept)

    await _sync(source, kept)
    assert await _library_id(mass, MediaType.TRACK, "song-1") is None
    await _sync(source, kept)

    assert await _library_id(mass, MediaType.ARTIST, "Old Artist") is None
    assert await _library_id(mass, MediaType.ALBUM, "Old Album") is None
    assert await _library_id(mass, MediaType.ARTIST, "Other Artist") is not None
    assert await _library_id(mass, MediaType.ALBUM, "Other Album") is not None
    assert await _library_id(mass, MediaType.TRACK, "song-2") is not None


@pytest.mark.parametrize("option", ["sync_tracks", "list_tracks"])
async def test_without_a_track_sync_the_removal_is_not_held_back(
    music_mass_with_audio_analysis: MusicAssistant, option: str
) -> None:
    """No later run would clear the tracks of a source whose tracks are not synced."""
    mass = music_mass_with_audio_analysis
    await _sync(await _add_source(mass), _Song())
    source = await _add_source(mass, **{option: False})

    await _sync(source, media_types=(MediaType.ARTIST,))

    assert await _library_id(mass, MediaType.ARTIST, "Old Artist") is None
    assert await _library_id(mass, MediaType.ALBUM, "Old Album") is None
    assert await _library_id(mass, MediaType.TRACK, "song-1") is None


async def test_a_track_of_another_source_does_not_hold_back_the_removal(
    music_mass_with_audio_analysis: MusicAssistant,
) -> None:
    """Only the tracks this source has in its library count."""
    mass = music_mass_with_audio_analysis
    source = await _add_source(mass)
    await _sync(source, _Song())
    track_id = await _library_id(mass, MediaType.TRACK, "song-1")
    await mass.music.database.update(
        DB_TABLE_PROVIDER_MAPPINGS,
        {"media_type": MediaType.TRACK.value, "item_id": track_id},
        {"provider_instance": OTHER_INSTANCE, "provider_domain": "jellyfin"},
    )

    await _sync(source, media_types=(MediaType.ALBUM,))

    assert await _library_id(mass, MediaType.ALBUM, "Old Album") is None


async def test_a_streaming_service_only_unmarks_the_artist(
    music_mass_with_audio_analysis: MusicAssistant,
) -> None:
    """An artist no longer in the library of a streaming service leaves it at once."""
    mass = music_mass_with_audio_analysis
    source = await _add_source(mass, streaming=True)
    await _sync(source, _Song())
    artist_id = await _library_id(mass, MediaType.ARTIST, "Old Artist")
    assert artist_id is not None

    await _sync(source, media_types=(MediaType.ARTIST,))

    artist = await mass.music.artists.get_library_item(artist_id)
    assert [mapping.in_library for mapping in artist.provider_mappings] == [False]


async def test_a_held_back_artist_does_not_stop_the_cleanup_of_stale_mappings(
    music_mass_with_audio_analysis: MusicAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A replaced id of a listed artist is dropped in the run that holds back another artist."""
    mass = music_mass_with_audio_analysis
    source = await _add_source(mass)
    kept = _Song("song-2", "Other Artist", "Other Album", "Other Artist")
    await _sync(source, _Song(), kept)
    other_artist_id = await _library_id(mass, MediaType.ARTIST, "Other Artist")
    assert other_artist_id is not None
    await mass.music.database.insert(
        DB_TABLE_PROVIDER_MAPPINGS,
        {
            "media_type": MediaType.ARTIST.value,
            "item_id": other_artist_id,
            "provider_domain": source.domain,
            "provider_instance": INSTANCE,
            "provider_item_id": "replaced-id",
            "audio_format": serialize_to_json(AudioFormat()),
            "in_library": True,
        },
    )

    caplog.set_level(logging.WARNING)
    await _sync(source, kept, media_types=(MediaType.ARTIST,))

    assert await _library_id(mass, MediaType.ARTIST, "Old Artist") is not None
    assert await _library_id(mass, MediaType.ARTIST, "replaced-id") is None
    assert "Not removing stale" not in caplog.text
