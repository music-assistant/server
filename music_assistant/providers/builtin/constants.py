"""Constants for Built-in/generic provider."""

from __future__ import annotations

from typing import NotRequired, TypedDict

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType, ImageType
from music_assistant_models.media_items import MediaItemImage

from music_assistant.constants import (
    CONF_ENTRY_LIBRARY_SYNC_BACK,
    CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS,
    CONF_ENTRY_LIBRARY_SYNC_RADIOS,
    CONF_ENTRY_LIBRARY_SYNC_TRACKS,
)


class StoredItem(TypedDict):
    """Definition of an media item (for the builtin provider) stored in persistent storage."""

    item_id: str  # stream url for a track/radio (or id in case of playlist)
    name: str
    image_url: NotRequired[str]
    last_updated: NotRequired[int]


# a plain URL shorter than this is a one-off clip (a doorbell, a notification), never a song
MIN_SONG_DURATION_SECONDS = 30

CONF_KEY_RADIOS = "stored_radios"
CONF_KEY_TRACKS = "stored_tracks"
# set once the album years of the entries in the stored playlists were filled in
CONF_KEY_ALBUM_YEARS_FILLED = "playlist_album_years_filled"


ALL_FAVORITE_TRACKS = "all_favorite_tracks"
RANDOM_ARTIST = "random_artist"
RANDOM_ALBUM = "random_album"
RANDOM_TRACKS = "random_tracks"
RECENTLY_PLAYED = "recently_played"
RECENTLY_ADDED_TRACKS = "recently_added_tracks"
INFINITE_MIX = "infinite_mix"
INFINITE_MIX_FAVORITES = "infinite_mix_favorites"

BUILTIN_PLAYLISTS = {
    ALL_FAVORITE_TRACKS: "All favorited tracks",
    RANDOM_ARTIST: "Random Artist (from library)",
    RANDOM_ALBUM: "Random Album (from library)",
    RANDOM_TRACKS: "500 Random tracks (from library)",
    RECENTLY_PLAYED: "Recently played tracks",
    RECENTLY_ADDED_TRACKS: "Recently added tracks",
    INFINITE_MIX: "Infinite Mix (library)",
    INFINITE_MIX_FAVORITES: "Infinite Mix (favorites)",
}

# Playlists that are dynamic: tracks are fetched on demand, never pre-loaded.
DYNAMIC_BUILTIN_PLAYLISTS = frozenset({INFINITE_MIX, INFINITE_MIX_FAVORITES})

BUILTIN_PLAYLISTS_ENTRIES = [
    ConfigEntry(
        key=key,
        type=ConfigEntryType.BOOLEAN,
        label=name,
        default_value=True,
        category="builtin_playlists",
    )
    for key, name in BUILTIN_PLAYLISTS.items()
]

BUILTIN_PLAYLIST_IMAGES_DIR_NAME = "playlists"

# the image caches keep a bundled file by its path, so changed artwork needs a new file name
BUILTIN_PLAYLIST_THUMBS = {
    playlist_id: MediaItemImage(
        type=ImageType.THUMB,
        path=f"{BUILTIN_PLAYLIST_IMAGES_DIR_NAME}/{playlist_id}.png",
        provider="builtin",
        remotely_accessible=False,
    )
    for playlist_id in BUILTIN_PLAYLISTS
}

BUILTIN_PLAYLIST_FANART = MediaItemImage(
    type=ImageType.FANART,
    path=f"{BUILTIN_PLAYLIST_IMAGES_DIR_NAME}/fanart.jpg",
    provider="builtin",
    remotely_accessible=False,
)

BUILTIN_PLAYLIST_IMAGE_PATHS = frozenset(
    {*(img.path for img in BUILTIN_PLAYLIST_THUMBS.values()), BUILTIN_PLAYLIST_FANART.path}
)

CONF_ENTRY_LIBRARY_SYNC_TRACKS_HIDDEN = ConfigEntry.from_dict(
    {
        **CONF_ENTRY_LIBRARY_SYNC_TRACKS.to_dict(),
        "hidden": True,
        "default_value": True,
    }
)
CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS_HIDDEN = ConfigEntry.from_dict(
    {
        **CONF_ENTRY_LIBRARY_SYNC_PLAYLISTS.to_dict(),
        "hidden": True,
        "default_value": True,
    }
)
CONF_ENTRY_LIBRARY_SYNC_RADIOS_HIDDEN = ConfigEntry.from_dict(
    {
        **CONF_ENTRY_LIBRARY_SYNC_RADIOS.to_dict(),
        "hidden": True,
        "default_value": True,
    }
)
CONF_ENTRY_LIBRARY_SYNC_BACK_HIDDEN = ConfigEntry.from_dict(
    {
        **CONF_ENTRY_LIBRARY_SYNC_BACK.to_dict(),
        "hidden": True,
        "default_value": True,
    }
)
