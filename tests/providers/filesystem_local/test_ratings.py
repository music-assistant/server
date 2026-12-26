"""Tests for the ratings in the files of a Local files source, and the likes they give."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.auth import User, UserRole
from music_assistant_models.enums import MediaType
from music_assistant_models.media_items import ProviderMapping, Track

from music_assistant.constants import CONF_PROVIDERS, DB_TABLE_FAVORITES
from music_assistant.helpers.tags import AudioTags
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from music_assistant.providers.filesystem_local.constants import (
    CONF_ENTRY_DISLIKE_UP_TO_RATING,
    CONF_ENTRY_LIKE_FROM_RATING,
    CONF_ENTRY_RATINGS_AS_LIKES,
    CONF_REREAD_ALL_FILES_DUE,
)

INSTANCE_ID = "filesystem_local--music"
OTHER_INSTANCE_ID = "other--source"
PARSE_TAGS_TARGET = "music_assistant.providers.filesystem_local.async_parse_tags"
SONG = "Artist/Album/song.mp3"
COPY = "Artist/Copy/song.mp3"
USER = "user-a"
SWITCH_ON = {CONF_ENTRY_RATINGS_AS_LIKES.key: True}


class _Source:
    """A Local files music source on a folder of files that only differ in their rating."""

    def __init__(self, mass: MusicAssistant, folder: Path) -> None:
        """
        Hold the source, without any file.

        :param mass: The server the source is loaded on.
        :param folder: The folder of the source.
        """
        self.mass = mass
        self.folder = folder
        self.ratings: dict[str, float | None] = {}
        self.writes = 0
        self.extra_tags: dict[str, str] = {}

    @property
    def provider(self) -> LocalFileSystemProvider:
        """Return the loaded source."""
        return cast("LocalFileSystemProvider", self.mass.get_provider(INSTANCE_ID))

    async def load(self, values: dict[str, Any]) -> None:
        """
        Load the source.

        :param values: The settings of the source.
        """
        self.mass.config.set(
            f"{CONF_PROVIDERS}/{INSTANCE_ID}",
            {
                "type": "music",
                "domain": "filesystem_local",
                "instance_id": INSTANCE_ID,
                "enabled": True,
                "values": values,
                "setup_data": {"path": self.mass.config.encrypt_string(str(self.folder))},
            },
        )
        await self.mass.load_provider(INSTANCE_ID)

    def write(self, **files: float | None) -> None:
        """
        Write a rating to files of the source.

        :param files: The new rating of the files to write, "song" or "copy".
        """
        for name, rating in files.items():
            path = {"song": SONG, "copy": COPY}[name]
            self.ratings[path] = rating
            self.writes += 1
            (self.folder / path).parent.mkdir(parents=True, exist_ok=True)
            (self.folder / path).write_bytes(b"dummy audio")
            # another time on every write, so the file reads as changed
            os.utime(self.folder / path, (self.writes, self.writes))

    async def sync(self, **files: float | None) -> None:
        """
        Sync the source after writing a rating to its files.

        :param files: The new rating of the files to write, "song" or "copy".
        """
        self.write(**files)
        with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=self._parse)):
            await self.provider.sync_library(MediaType.TRACK)

    async def reread(self) -> None:
        """Sync the source the way its "Read all files again" button does."""
        self.mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_REREAD_ALL_FILES_DUE, True)
        await self.sync()

    async def track_id(self, path: str = SONG) -> int:
        """
        Return the library id of the track of a file.

        :param path: The path of the file in the folder.
        """
        track = await self.mass.music.tracks.get_library_item_by_prov_id(path, INSTANCE_ID)
        assert track is not None
        return int(track.item_id)

    async def stored_rating(self) -> float | None:
        """Return the rating stored on the library track."""
        track = await self.mass.music.tracks.get_library_item(await self.track_id())
        return track.metadata.rating

    async def user_sets(self, favorite: bool | None) -> None:
        """
        Let the user like, dislike or clear the track in Music Assistant.

        :param favorite: The state the user picks.
        """
        await self.mass.music.tracks.set_favorite(await self.track_id(), favorite, [USER])

    async def other_source_holds_the_track(self, rating: float | None) -> None:
        """
        Let another music source hold the track too.

        :param rating: The rating that source gives its tracks and stores on this one, None for
            a source that gives no ratings.
        """
        self.mass._providers[OTHER_INSTANCE_ID] = MagicMock(
            spec=MusicProvider, available=True, provides_ratings=rating is not None
        )
        mapping = ProviderMapping(
            item_id="song", provider_domain="other", provider_instance=OTHER_INSTANCE_ID
        )
        track = Track(
            item_id="song", provider=OTHER_INSTANCE_ID, name="Song", provider_mappings={mapping}
        )
        track.metadata.rating = rating
        await self.mass.music.tracks.update_item_in_library(await self.track_id(), track)

    async def state(self) -> bool | None:
        """Return whether the user likes (True) or dislikes (False) the track."""
        rows = await self.mass.music.database.get_rows(
            DB_TABLE_FAVORITES,
            {"media_type": MediaType.TRACK.value, "item_id": await self.track_id()},
        )
        assert {row["user_id"] for row in rows} <= {USER}
        state = rows[0]["favorite"] if rows else None
        return None if state is None else bool(state)

    async def _parse(self, path: str, _size: int | None = None, **_kwargs: Any) -> AudioTags:
        """Return the tags of a file: those of the same recording, with a rating of its own."""
        file = Path(path)
        tags = {
            "title": "Song",
            "artist": "Artist",
            "albumartist": "Artist",
            "album": file.parent.name,
            "track": "1",
            "isrc": "USRC17607839",
            "rating_stars": self.ratings[str(file.relative_to(self.folder))],
            **self.extra_tags,
        }
        return AudioTags(
            raw={},
            sample_rate=44100,
            channels=2,
            bits_per_sample=16,
            format="mp3",
            bit_rate=128,
            duration=180.0,
            tags=tags,
            has_cover_image=False,
            filename=file.name,
        )


@pytest.fixture
def source(mass: MusicAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Source:
    """Provide a source (not loaded yet) on a server with one user."""
    user = User(user_id=USER, username=USER, role=UserRole.USER)
    monkeypatch.setattr(mass.webserver.auth, "list_users", AsyncMock(return_value=[user]))
    folder = tmp_path / "library"
    folder.mkdir()
    return _Source(mass, folder)


async def test_the_rating_is_stored_without_a_like_by_default(source: _Source) -> None:
    """A rating is stored on the track, and follows the file, but likes nothing by itself."""
    await source.load({})

    await source.sync(song=5.0)
    assert await source.stored_rating() == 5.0
    assert await source.state() is None

    await source.sync(song=1.0)
    assert await source.stored_rating() == 1.0
    assert await source.state() is None

    await source.sync(song=None)
    assert await source.stored_rating() is None


@pytest.mark.parametrize(
    ("rating", "thresholds", "state"),
    [
        (5.0, {}, True),
        (4.0, {}, True),
        (3.5, {}, None),
        (1.5, {}, None),
        (1.0, {}, False),
        (0.5, {}, False),
        (None, {}, None),
        (4.0, {CONF_ENTRY_LIKE_FROM_RATING.key: 4.5}, None),
        (3.0, {CONF_ENTRY_LIKE_FROM_RATING.key: 3.0}, True),
        (2.0, {CONF_ENTRY_DISLIKE_UP_TO_RATING.key: 2.0}, False),
        (1.0, {CONF_ENTRY_DISLIKE_UP_TO_RATING.key: 0.5}, None),
    ],
)
async def test_a_new_file_is_liked_or_disliked_by_its_rating(
    source: _Source, rating: float | None, thresholds: dict[str, float], state: bool | None
) -> None:
    """The settings tell which ratings of a new file are a like, a dislike or neither."""
    await source.load({**SWITCH_ON, **thresholds})

    await source.sync(song=rating)

    assert await source.state() is state


@pytest.mark.parametrize("choice", [False, None], ids=["disliked", "cleared"])
async def test_a_first_rating_only_fills_in(source: _Source, choice: bool | None) -> None:
    """A rating given to a file that had none does not override what the user chose."""
    await source.load(SWITCH_ON)
    await source.sync(song=None)
    await source.user_sets(choice)

    await source.sync(song=5.0)

    assert await source.stored_rating() == 5.0
    assert await source.state() is choice


async def test_a_first_rating_likes_a_track_already_in_the_library(source: _Source) -> None:
    """A rating given to a file that had none likes its track when the user has no state on it."""
    await source.load(SWITCH_ON)
    await source.sync(song=None)

    await source.sync(song=5.0)

    assert await source.state() is True


@pytest.mark.parametrize(
    ("before", "after", "state"),
    [(5.0, 1.0, False), (1.0, 5.0, True), (5.0, 3.0, None), (3.0, 5.0, True)],
    ids=["like_to_dislike", "dislike_to_like", "like_to_neither", "neither_to_like"],
)
async def test_the_state_follows_a_changed_rating(
    source: _Source, before: float, after: float, state: bool | None
) -> None:
    """A rating changed in the file replaces the state its earlier rating gave."""
    await source.load(SWITCH_ON)
    await source.sync(song=before)

    await source.sync(song=after)

    assert await source.state() is state


@pytest.mark.parametrize(
    ("after", "state"), [(1.0, False), (2.0, None)], ids=["dislike", "neither"]
)
async def test_a_changed_rating_replaces_a_like_set_by_the_user(
    source: _Source, after: float, state: bool | None
) -> None:
    """A rating changed in the file also replaces a like set in Music Assistant."""
    await source.load(SWITCH_ON)
    await source.sync(song=3.0)
    await source.user_sets(True)

    await source.sync(song=after)

    assert await source.state() is state


@pytest.mark.parametrize("rating", [5.0, None], ids=["unchanged", "removed"])
async def test_a_file_without_a_new_rating_leaves_the_state_alone(
    source: _Source, rating: float | None
) -> None:
    """A file that changed otherwise, or lost its rating, does not touch what the user chose."""
    await source.load(SWITCH_ON)
    await source.sync(song=5.0)
    await source.user_sets(False)

    await source.sync(song=rating)

    assert await source.stored_rating() == rating
    assert await source.state() is False


async def test_a_removed_rating_keeps_the_like_it_gave(source: _Source) -> None:
    """A track liked for its rating stays liked when the rating is removed from the file."""
    await source.load(SWITCH_ON)
    await source.sync(song=5.0)

    await source.sync(song=None)

    assert await source.state() is True


async def test_reading_all_files_again_brings_in_ratings_stored_earlier(source: _Source) -> None:
    """Ratings read while the setting was off give their likes once all files are read again."""
    await source.load({})
    await source.sync(song=5.0)
    source.provider.config.values[CONF_ENTRY_RATINGS_AS_LIKES.key].value = True

    await source.reread()

    assert await source.state() is True


async def test_a_track_with_two_files_only_fills_in(source: _Source) -> None:
    """With two files on a track, a file rated otherwise than the stored rating replaces nothing."""
    await source.load(SWITCH_ON)
    await source.sync(song=5.0)
    await source.sync(copy=5.0)
    assert await source.track_id(SONG) == await source.track_id(COPY)

    await source.sync(copy=1.0)

    assert await source.state() is True


async def test_a_track_that_a_media_server_rates_too_only_fills_in(source: _Source) -> None:
    """A rating that a media server stored on the track is not taken for that of the file."""
    await source.load(SWITCH_ON)
    await source.sync(song=3.0)
    await source.user_sets(True)
    await source.other_source_holds_the_track(rating=4.5)
    assert await source.stored_rating() == 4.5

    await source.sync(song=3.0)

    assert await source.state() is True


async def test_a_source_without_ratings_leaves_a_changed_rating_its_say(source: _Source) -> None:
    """A changed rating also replaces a like on a track that a source without ratings holds."""
    await source.load(SWITCH_ON)
    await source.sync(song=3.0)
    await source.user_sets(True)
    await source.other_source_holds_the_track(rating=None)

    await source.sync(song=1.0)

    assert await source.state() is False


async def test_opening_a_file_gives_no_like(source: _Source) -> None:
    """Reading one file on demand likes nothing, and leaves a new rating of its track to a sync."""
    await source.load(SWITCH_ON)
    await source.sync(song=3.0)
    source.write(song=5.0, copy=5.0)

    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=source._parse)):
        track = await source.provider.get_track(SONG)
        not_in_library = await source.provider.get_track(COPY)

    assert track.metadata.rating == 3.0
    assert not_in_library.metadata.rating == 5.0
    assert track.favorite is None
    assert await source.state() is None


async def test_opening_a_file_gives_its_rating_when_ratings_are_not_used(source: _Source) -> None:
    """Without the setting, reading one file on demand gives the rating that is in the file."""
    await source.load({})
    await source.sync(song=3.0)
    source.write(song=5.0)

    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=source._parse)):
        track = await source.provider.get_track(SONG)

    assert track.metadata.rating == 5.0


async def test_a_refresh_of_a_file_the_sync_read_brings_its_rating_in(source: _Source) -> None:
    """A track refreshed from a file that did not change since the sync gets the file's rating."""
    await source.load(SWITCH_ON)
    await source.sync(song=None)
    # the rating as the file has it, without the file reading as changed
    source.ratings[SONG] = 5.0
    track = await source.mass.music.tracks.get_library_item(await source.track_id())

    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=source._parse)):
        await source.mass.music.refresh_item(track)

    assert await source.stored_rating() == 5.0


async def test_a_deleted_copy_takes_its_rating_along(source: _Source) -> None:
    """A track that lost one of its two files has the rating of the file it has left."""
    await source.load(SWITCH_ON)
    await source.sync(song=5.0)
    await source.sync(copy=1.0)
    assert await source.stored_rating() == 1.0
    (source.folder / COPY).unlink()

    await source.sync()
    assert await source.stored_rating() == 5.0
    await source.sync(song=1.0)

    assert await source.state() is False


@pytest.mark.parametrize("refresh", ["refresh_item", "update_metadata"])
@pytest.mark.parametrize(
    ("before", "after", "state"), [(5.0, 1.0, False), (None, 5.0, True)], ids=["changed", "first"]
)
async def test_a_refresh_before_the_sync_leaves_the_rating_to_the_sync(
    source: _Source, refresh: str, before: float | None, after: float, state: bool
) -> None:
    """
    A track refreshed after its file was rated gets that rating, and its like, with the next sync.

    :param refresh: How the track is refreshed: by the user, or as its metadata is.
    :param before: The rating of the file at the last sync.
    :param after: The rating of the file since.
    :param state: The state the new rating gives.
    """
    await source.load(SWITCH_ON)
    await source.sync(song=before)
    source.write(song=after)
    track = await source.mass.music.tracks.get_library_item(await source.track_id())

    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=source._parse)):
        if refresh == "refresh_item":
            await source.mass.music.refresh_item(track)
        else:
            await source.mass.metadata.update_metadata(track, force_refresh=True)
    assert await source.stored_rating() == before

    await source.sync()

    assert await source.stored_rating() == after
    assert await source.state() is state


async def test_work_composer_and_bpm_are_stored_on_the_track(source: _Source) -> None:
    """Work fills grouping and composer becomes a performer on the stored track."""
    await source.load({})
    source.extra_tags = {"work": "Ember Work", "composer": "Jane Composer", "bpm": "121"}
    await source.sync(song=None)
    track = await source.mass.music.tracks.get_library_item(await source.track_id())
    assert track.metadata.grouping == "Ember Work"
    assert track.metadata.performers == {"Jane Composer"}
    # tag tempo is parsed (AudioTags.bpm) but intentionally not stored on the track:
    # audio_metadata is rebuilt from audio analysis on every read
    assert track.audio_metadata is None


async def test_grouping_wins_over_work(source: _Source) -> None:
    """An explicit grouping tag is never displaced by the work tag."""
    await source.load({})
    source.extra_tags = {"work": "Ember Work", "grouping": "Explicit Grouping"}
    await source.sync(song=None)
    track = await source.mass.music.tracks.get_library_item(await source.track_id())
    assert track.metadata.grouping == "Explicit Grouping"
