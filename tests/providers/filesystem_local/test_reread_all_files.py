"""Tests for reading all files of a Local files source again."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, call, patch

import pytest
from music_assistant_models.config_entries import ConfigActionResult
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import ActionUnavailable

from music_assistant.constants import CONF_PROVIDERS
from music_assistant.helpers.tags import AudioTags
from music_assistant.mass import MusicAssistant
from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from music_assistant.providers.filesystem_local.constants import (
    CONF_ENTRY_PROPAGATE_GENRES,
    CONF_MISSING_ALBUM_ARTIST_ACTION,
    CONF_REREAD_ALL_FILES,
    CONF_REREAD_ALL_FILES_DUE,
)

INSTANCE_ID = "filesystem_local--music"
PARSE_TAGS_TARGET = "music_assistant.providers.filesystem_local.async_parse_tags"


async def _parse(path: str, _size: int | None = None, **_kwargs: Any) -> AudioTags:
    """
    Return the tags of a dummy track without album artist, its artist taken from its name.

    :param path: The absolute path of the file.
    """
    file = Path(path)
    return AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="mp3",
        bit_rate=128,
        duration=180.0,
        tags={"title": file.stem, "artist": file.stem, "album": file.parent.name},
        has_cover_image=False,
        filename=file.name,
    )


async def _load_provider(
    mass: MusicAssistant, folder: Path, values: dict[str, Any] | None = None
) -> LocalFileSystemProvider:
    """
    Load a Local files music source on the given folder.

    :param mass: The server to load the source on.
    :param folder: The folder of the source.
    :param values: The stored values of the source.
    """
    mass.config.set(
        f"{CONF_PROVIDERS}/{INSTANCE_ID}",
        {
            "type": "music",
            "domain": "filesystem_local",
            "instance_id": INSTANCE_ID,
            "enabled": True,
            "values": values or {},
            "setup_data": {"path": mass.config.encrypt_string(str(folder))},
        },
    )
    await mass.load_provider(INSTANCE_ID)
    return cast("LocalFileSystemProvider", mass.get_provider(INSTANCE_ID))


async def _sync(provider: LocalFileSystemProvider) -> AsyncMock:
    """
    Run a library sync of the given source and return its tag-parse spy.

    :param provider: The source to sync.
    """
    with patch(PARSE_TAGS_TARGET, new=AsyncMock(side_effect=_parse)) as parse_tags:
        await provider.sync_library(MediaType.TRACK)
    return parse_tags


async def _album_artists(mass: MusicAssistant) -> list[list[str]]:
    """
    Return the artist names of each album in the library.

    :param mass: The server that holds the library.
    """
    return [
        [artist.name for artist in album.artists]
        for album in await mass.music.albums.library_items()
    ]


def _reread_due(mass: MusicAssistant) -> bool:
    """
    Return whether the next sync of the source has to read all files again.

    :param mass: The server that holds the config of the source.
    """
    return mass.config.get_raw_provider_config_value(INSTANCE_ID, CONF_REREAD_ALL_FILES_DUE, False)


async def test_reading_all_files_again_applies_a_new_album_artist_choice(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """An album in the library follows a changed album artist choice once all files are read."""
    album_folder = tmp_path / "Mix" / "Summer Hits"
    album_folder.mkdir(parents=True)
    (album_folder / "Artist A.mp3").write_bytes(b"dummy audio")
    (album_folder / "Artist B.mp3").write_bytes(b"dummy audio")
    provider = await _load_provider(
        mass, tmp_path, {CONF_MISSING_ALBUM_ARTIST_ACTION: "track_artist"}
    )
    await _sync(provider)
    # the album takes the artist of whichever of its tracks was read first
    assert await _album_artists(mass) in ([["Artist A"]], [["Artist B"]])
    mass.config.set_raw_provider_config_value(
        INSTANCE_ID, CONF_MISSING_ALBUM_ARTIST_ACTION, "various_artists"
    )
    mass.config.set_raw_provider_config_value(INSTANCE_ID, CONF_REREAD_ALL_FILES_DUE, True)

    parse_tags = await _sync(provider)
    assert parse_tags.await_count == 2
    assert await _album_artists(mass) == [["Various Artists"]]
    assert _reread_due(mass) is False

    parse_tags = await _sync(provider)
    parse_tags.assert_not_awaited()


@pytest.mark.parametrize(
    ("changed_key", "due"),
    [(CONF_MISSING_ALBUM_ARTIST_ACTION, True), (CONF_ENTRY_PROPAGATE_GENRES.key, False)],
)
async def test_a_new_album_artist_choice_reads_all_files_again(
    mass: MusicAssistant, tmp_path: Path, changed_key: str, due: bool
) -> None:
    """Saving another album artist choice makes the sync after the reload read all files again."""
    provider = await _load_provider(mass, tmp_path)
    config = await mass.config.get_provider_config(INSTANCE_ID)

    with patch.object(mass, "call_later") as call_later:
        await provider.update_config(config, {f"values/{changed_key}"})

    assert _reread_due(mass) is due
    # the source still reloads to apply the saved value
    call_later.assert_called_once()


async def test_the_button_reads_all_files_of_this_source_again(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """The button starts a sync of this source only, which reads all files again."""
    provider = await _load_provider(mass, tmp_path)

    with patch.object(mass.music, "start_sync", new=AsyncMock()) as start_sync:
        result = await provider.handle_config_action(CONF_REREAD_ALL_FILES)

    assert _reread_due(mass) is True
    start_sync.assert_awaited_once_with(providers=[INSTANCE_ID])
    assert isinstance(result, ConfigActionResult)
    assert result.translation_key == f"{CONF_REREAD_ALL_FILES}.result"


async def test_an_unknown_button_is_refused(mass: MusicAssistant, tmp_path: Path) -> None:
    """A button this source does not offer raises instead of starting anything."""
    provider = await _load_provider(mass, tmp_path)

    with pytest.raises(ActionUnavailable):
        await provider.handle_config_action("unknown_action")


@pytest.mark.parametrize("due", [True, False])
async def test_loading_starts_the_sync_that_reads_all_files_again(
    mass: MusicAssistant, tmp_path: Path, due: bool
) -> None:
    """A source that loads while reading all files again is due starts that sync right away."""
    with patch.object(mass.music, "start_sync", new=AsyncMock()) as start_sync:
        provider = await _load_provider(mass, tmp_path, {CONF_REREAD_ALL_FILES_DUE: due})
        await provider.initialized.wait()

    assert start_sync.await_args_list == ([call(providers=[INSTANCE_ID])] if due else [])
