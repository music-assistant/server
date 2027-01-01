"""Tests for the builtin provider's resolve_image path handling."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from music_assistant.constants import CUSTOM_IMAGES_DIRNAME
from music_assistant.helpers import images
from music_assistant.helpers.images import get_image_data
from music_assistant.providers import builtin
from music_assistant.providers.builtin import CACHE_CATEGORY_MEDIA_INFO, BuiltinProvider

if TYPE_CHECKING:
    from pathlib import Path

    from music_assistant.mass import MusicAssistant

TRACK_URL = "https://example.com/track.mp3"
COVER = b"\xff\xd8cover"


def _provider(tmp_path: Path, media_info: dict[str, Any] | None = None) -> BuiltinProvider:
    """
    Build a BuiltinProvider stub with resolve_image bound and a tmp storage path.

    :param tmp_path: Directory to use as storage path.
    :param media_info: The media info the cache holds for any URL, None for no entry.
    """
    provider = MagicMock()
    provider.mass.storage_path = str(tmp_path)
    provider.mass.cache.get = AsyncMock(return_value=media_info)
    provider.resolve_image = BuiltinProvider.resolve_image.__get__(provider, BuiltinProvider)
    provider._has_embedded_cover = BuiltinProvider._has_embedded_cover.__get__(
        provider, BuiltinProvider
    )
    return provider


def _raw_media_info(*, cover: bool, tags: dict[str, str] | None = None) -> dict[str, Any]:
    """Return the media info the provider caches for a URL, as ffprobe reports it."""
    streams: list[dict[str, Any]] = [{"codec_type": "audio", "codec_name": "mp3", "channels": 2}]
    if cover:
        streams.append({"codec_type": "video", "codec_name": "mjpeg"})
    return {
        "format": {
            "filename": TRACK_URL,
            "format_name": "mp3",
            "duration": "180",
            "tags": tags or {},
        },
        "streams": streams,
    }


@pytest.fixture
def embedded_image(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace the extraction of an embedded image by a mock that returns a cover."""
    mock = AsyncMock(return_value=COVER)
    monkeypatch.setattr(builtin, "get_embedded_image", mock)
    return mock


async def test_resolve_custom_image_returns_bytes(tmp_path: Path) -> None:
    """A stored custom image resolves to its raw file bytes."""
    images_dir = tmp_path / CUSTOM_IMAGES_DIRNAME
    images_dir.mkdir()
    (images_dir / "genre.1.abcd1234.webp").write_bytes(b"webp-bytes")
    provider = _provider(tmp_path)
    result = await provider.resolve_image(f"{CUSTOM_IMAGES_DIRNAME}/genre.1.abcd1234.webp")
    assert result == b"webp-bytes"


async def test_resolve_custom_image_blocks_traversal(tmp_path: Path) -> None:
    """A traversal attempt outside the custom images dir is rejected."""
    images_dir = tmp_path / CUSTOM_IMAGES_DIRNAME
    images_dir.mkdir()
    (tmp_path / "secret.txt").write_text("secret")
    provider = _provider(tmp_path)
    with pytest.raises(FileNotFoundError):
        await provider.resolve_image(f"{CUSTOM_IMAGES_DIRNAME}/../secret.txt")


async def test_resolve_missing_custom_image_raises(tmp_path: Path) -> None:
    """A dangling custom image reference raises FileNotFoundError."""
    provider = _provider(tmp_path)
    with pytest.raises(FileNotFoundError):
        await provider.resolve_image(f"{CUSTOM_IMAGES_DIRNAME}/genre.1.gone.png")


async def test_resolve_track_url_returns_embedded_cover(
    tmp_path: Path, embedded_image: AsyncMock
) -> None:
    """The URL of a track known to hold a cover resolves to that cover."""
    provider = _provider(tmp_path, _raw_media_info(cover=True))
    assert await provider.resolve_image(TRACK_URL) == COVER
    embedded_image.assert_awaited_once_with(TRACK_URL)
    cast("Any", provider.mass).cache.get.assert_awaited_once_with(
        TRACK_URL,
        provider=provider.instance_id,
        category=CACHE_CATEGORY_MEDIA_INFO,
        allow_bypass=False,
    )


async def test_resolve_track_url_without_extractable_cover_is_a_miss(
    tmp_path: Path, embedded_image: AsyncMock
) -> None:
    """A cover that can not be extracted is reported as no image."""
    embedded_image.return_value = b""
    provider = _provider(tmp_path, _raw_media_info(cover=True))
    assert await provider.resolve_image(TRACK_URL) is None


@pytest.mark.parametrize(
    "media_info",
    [
        pytest.param(None, id="unknown-url"),
        pytest.param(_raw_media_info(cover=False), id="no-cover"),
        pytest.param(_raw_media_info(cover=True, tags={"icy-name": "Radio"}), id="live-stream"),
    ],
)
async def test_resolve_other_url_is_returned_as_is(
    tmp_path: Path, embedded_image: AsyncMock, media_info: dict[str, Any] | None
) -> None:
    """A URL that is not a track with a cover is left for the image loader to download."""
    provider = _provider(tmp_path, media_info)
    assert await provider.resolve_image(TRACK_URL) == TRACK_URL
    embedded_image.assert_not_called()
    cast("Any", provider._get_media_info).assert_not_called()


async def test_image_loader_serves_embedded_cover_of_track_url(
    mass_minimal: MusicAssistant,
    tmp_path: Path,
    embedded_image: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The image loader serves the cover of a track URL instead of downloading the track."""
    provider = _provider(tmp_path, _raw_media_info(cover=True))
    cast("Any", provider).accepts_stored_image_path = MagicMock(return_value=False)
    monkeypatch.setattr(mass_minimal, "get_provider", lambda _prov: provider)
    monkeypatch.setattr(images, "_resolve_own_imageproxy_url", AsyncMock(return_value=None))
    download = AsyncMock(return_value=b"audio-bytes")
    monkeypatch.setattr(images, "_fetch_remote_image", download)
    assert await get_image_data(mass_minimal, TRACK_URL, "builtin") == COVER
    embedded_image.assert_awaited_once_with(TRACK_URL)
    download.assert_not_called()
