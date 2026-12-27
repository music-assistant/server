"""Tests for resolving WebDAV artwork."""

from __future__ import annotations

from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from music_assistant_models.errors import MediaNotFoundError

from music_assistant.providers.webdav import provider as provider_module
from music_assistant.providers.webdav.provider import WebDAVFileSystemProvider

BASE_URL = "https://host.example/dav"
AUTH_HEADER = aiohttp.encode_basic_auth("user", "secret")


class _FakeResponse:
    """Minimal aiohttp response for an image download."""

    status = 200

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def read(self) -> bytes:
        return b"image-bytes"


def _make_provider() -> tuple[WebDAVFileSystemProvider, MagicMock]:
    """Return a provider with credentials and the session its downloads go through."""
    provider = WebDAVFileSystemProvider.__new__(WebDAVFileSystemProvider)
    provider.base_url = BASE_URL
    provider.username = "user"
    provider.password = "secret"
    provider.verify_ssl = True
    session = MagicMock()
    session.get = MagicMock(return_value=_FakeResponse())
    provider.mass = MagicMock(http_session=session)
    return provider, session


async def test_image_file_in_the_share_is_downloaded_with_credentials() -> None:
    """A stored image path (with its cache-busting suffix) is fetched from the share."""
    provider, session = _make_provider()

    assert await provider.resolve_image("Artist/Album/cover.jpg?cs=abc") == b"image-bytes"

    session.get.assert_called_once_with(
        f"{BASE_URL}/Artist/Album/cover.jpg", headers={"Authorization": AUTH_HEADER}
    )


async def test_embedded_art_in_the_share_is_read_with_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An audio file path in the share has its embedded art read over the signed-in URL."""
    provider, _session = _make_provider()
    get_embedded_image = AsyncMock(return_value=b"embedded")
    monkeypatch.setattr(provider_module, "get_embedded_image", get_embedded_image)

    assert await provider.resolve_image("Artist/Album/01 Song.flac") == b"embedded"

    get_embedded_image.assert_awaited_once_with(
        "https://user:secret@host.example/dav/Artist/Album/01%20Song.flac", verify_ssl=True
    )


async def test_embedded_art_follows_the_verify_ssl_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With certificate verification off, ffmpeg reads the embedded art without it as well."""
    provider, _session = _make_provider()
    provider.verify_ssl = False
    get_embedded_image = AsyncMock(return_value=b"embedded")
    monkeypatch.setattr(provider_module, "get_embedded_image", get_embedded_image)

    assert await provider.resolve_image("Artist/Album/01 Song.flac") == b"embedded"

    get_embedded_image.assert_awaited_once_with(
        "https://user:secret@host.example/dav/Artist/Album/01%20Song.flac", verify_ssl=False
    )


@pytest.mark.parametrize(
    "path", ["https://other.example/cover.jpg", "https://other.example/a.flac"]
)
async def test_a_remote_url_is_handed_back_without_a_request(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A remote cover URL is left for the image loader instead of being fetched from the share."""
    provider, session = _make_provider()
    get_embedded_image: Any = AsyncMock()
    monkeypatch.setattr(provider_module, "get_embedded_image", get_embedded_image)

    assert await provider.resolve_image(path) == path

    session.get.assert_not_called()
    get_embedded_image.assert_not_awaited()


@pytest.mark.parametrize(
    "path",
    [
        "../elsewhere/cover.jpg",
        "../elsewhere/song.flac",
        "..\\elsewhere\\cover.jpg",
        "//other/x.jpg",
        "///host.example/dav/../elsewhere/cover.jpg",
    ],
)
async def test_a_path_outside_the_share_is_not_fetched(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A path that leaves the configured share resolves to no image."""
    provider, session = _make_provider()
    get_embedded_image: Any = AsyncMock()
    monkeypatch.setattr(provider_module, "get_embedded_image", get_embedded_image)

    with pytest.raises(MediaNotFoundError):
        await provider.resolve_image(path)

    session.get.assert_not_called()
    get_embedded_image.assert_not_awaited()
