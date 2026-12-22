"""Tests for the stream details of a Local files track whose file can not be found."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MediaNotFoundError, ProviderUnavailableError

from music_assistant.controllers.storage import StorageController, StorageKind
from music_assistant.mass import MusicAssistant
from tests.controllers.storage.conftest import make_location, set_locations
from tests.providers.filesystem_local.conftest import make_provider

TRACK_ID = "Artist/Album/01 - Track.mp3"


@pytest.fixture(autouse=True)
def no_library_track(mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the library know no track, so the file itself is looked up."""
    music = MagicMock()
    music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=None)
    monkeypatch.setattr(mass_minimal, "music", music, raising=False)


async def test_a_track_on_storage_that_is_gone_reports_the_provider_unavailable(
    mass_minimal: MusicAssistant, unmounted_folder: Path
) -> None:
    """A file in the empty folder of a drive or share that is gone is not reported as missing."""
    provider = make_provider(mass_minimal, unmounted_folder / "Music")

    with pytest.raises(ProviderUnavailableError):
        await provider.get_stream_details(TRACK_ID, MediaType.TRACK)


async def test_a_track_on_a_share_below_the_root_that_is_gone_reports_the_provider_unavailable(
    mass_minimal: MusicAssistant, storage: StorageController, tmp_path: Path
) -> None:
    """A file on a share that is gone below an available source folder is not reported as missing."""
    (tmp_path / "nas").mkdir()
    set_locations(
        storage,
        make_location(tmp_path, kind=StorageKind.MANUAL),
        make_location(tmp_path / "nas", kind=StorageKind.NETWORK_SHARE, available=False),
    )
    provider = make_provider(mass_minimal, tmp_path)

    with pytest.raises(ProviderUnavailableError):
        await provider.get_stream_details(f"nas/{TRACK_ID}", MediaType.TRACK)


async def test_a_missing_file_on_available_storage_is_not_found(
    mass_minimal: MusicAssistant, storage: StorageController, tmp_path: Path
) -> None:
    """A file that is gone from storage that can be read is reported as not found."""
    (tmp_path / "Music").mkdir()
    set_locations(storage, make_location(tmp_path, kind=StorageKind.MANUAL))
    provider = make_provider(mass_minimal, tmp_path / "Music")

    with pytest.raises(MediaNotFoundError):
        await provider.get_stream_details(TRACK_ID, MediaType.TRACK)
