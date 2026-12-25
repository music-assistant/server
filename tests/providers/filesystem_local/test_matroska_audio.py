"""Tests for Matroska audio (.mka) files in a Local files source."""

from __future__ import annotations

import shutil
import subprocess
from typing import TYPE_CHECKING, cast

import pytest
from music_assistant_models.enums import ContentType, MediaType

from music_assistant.constants import CONF_PROVIDERS
from music_assistant.providers.filesystem_local import LocalFileSystemProvider

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant.mass import MusicAssistant

INSTANCE_ID = "filesystem_local--music"
TRACK_PATH = "The Artist/The Album/03 Song Title.mka"


def _make_mka(path: Path) -> None:
    """Create a short tagged Matroska audio file holding a FLAC stream."""
    path.parent.mkdir(parents=True)
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=r=44100:d=1", "-c:a", "flac",
            "-metadata", "title=Song Title", "-metadata", "artist=The Artist",
            "-metadata", "album=The Album", "-metadata", "track=3", str(path),
        ],
        check=True,
    )  # fmt: skip


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_a_matroska_audio_file_is_synced_as_a_track(
    mass: MusicAssistant, tmp_path: Path
) -> None:
    """An .mka file is read like any other track, with the codec of the stream it holds."""
    _make_mka(tmp_path / TRACK_PATH)
    mass.config.set(
        f"{CONF_PROVIDERS}/{INSTANCE_ID}",
        {
            "type": "music",
            "domain": "filesystem_local",
            "instance_id": INSTANCE_ID,
            "enabled": True,
            "values": {},
            "setup_data": {"path": mass.config.encrypt_string(str(tmp_path))},
        },
    )
    await mass.load_provider(INSTANCE_ID)
    provider = cast("LocalFileSystemProvider", mass.get_provider(INSTANCE_ID))

    await provider.sync_library(MediaType.TRACK)

    track = await mass.music.tracks.get_library_item_by_prov_id(TRACK_PATH, INSTANCE_ID)
    assert track is not None
    assert track.name == "Song Title"
    assert [artist.name for artist in track.artists] == ["The Artist"]
    assert track.album is not None
    assert track.album.name == "The Album"
    assert track.track_number == 3
    assert [mapping.audio_format.codec_type for mapping in track.provider_mappings] == [
        ContentType.FLAC
    ]
