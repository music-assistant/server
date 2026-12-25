"""Tests for the source-image cache in the images helper."""

from __future__ import annotations

import asyncio
import logging
import os
import struct
import subprocess
import time
import zlib
from base64 import b64encode
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientSession, RequestInfo, web
from aiohttp.client_exceptions import ClientError, ClientResponseError
from aiohttp.test_utils import TestServer
from multidict import CIMultiDict, CIMultiDictProxy
from music_assistant_models.enums import ProviderIconVariant
from music_assistant_models.errors import (
    InvalidDataError,
    MediaNotFoundError,
    ProviderUnavailableError,
)
from PIL import Image, PngImagePlugin
from yarl import URL

from music_assistant.helpers import images
from music_assistant.helpers.images import (
    _SOURCE_CACHE_TTL,
    MAX_CUSTOM_IMAGE_BYTES,
    create_thumb_hash,
    detect_image_content_format,
    detect_provider_icons,
    get_image_data,
    get_image_thumb,
    get_image_thumb_path,
    invalidate_cached_image,
    load_provider_icon,
    validate_custom_image,
)
from music_assistant.models.metadata_provider import MetadataProvider
from music_assistant.models.music_provider import MusicProvider
from music_assistant.models.player_provider import PlayerProvider
from tests.common import collect_loop_errors

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant.mass import MusicAssistant


@pytest.fixture(autouse=True)
def _reset_image_caches() -> Iterator[None]:
    """Isolate the module-level image caches between tests."""
    images._thumb_memory_cache.clear()
    images._source_memory_cache.clear()
    images._failed_sources.clear()
    yield
    images._thumb_memory_cache.clear()
    images._source_memory_cache.clear()
    images._failed_sources.clear()


@pytest.fixture
def fetch_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Spy on origin fetches; returns the list of (provider, path) fetch calls."""
    calls: list[tuple[str, str]] = []
    real_fetch = images._fetch_source_image

    async def counting_fetch(
        mass: MusicAssistant, path_or_url: str, provider: str, depth: int
    ) -> tuple[bytes, bool]:
        calls.append((provider, path_or_url))
        return await real_fetch(mass, path_or_url, provider, depth)

    monkeypatch.setattr(images, "_fetch_source_image", counting_fetch)
    return calls


def _make_png_bytes(color: tuple[int, int, int] = (200, 30, 30), size: int = 400) -> bytes:
    """Create raw PNG bytes of a solid-color square."""
    img = Image.new("RGB", (size, size), color)
    buf = BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _make_png_file(tmp_path: Path, name: str = "art.png") -> str:
    """Create a PNG file on disk and return its absolute path."""
    filepath = tmp_path / name
    filepath.write_bytes(_make_png_bytes())
    return str(filepath)


def _make_png_with_oversized_iccp() -> bytes:
    """Create a small PNG whose iCCP profile inflates past Pillow's chunk limit."""
    png = _make_png_bytes(size=32)
    payload = b"icc\0\0" + zlib.compress(b"\0" * (PngImagePlugin.MAX_TEXT_CHUNK + 1))
    chunk = struct.pack(">I", len(payload)) + b"iCCP" + payload
    chunk += struct.pack(">I", zlib.crc32(b"iCCP" + payload))
    ihdr_end = 8 + 25  # PNG signature plus the IHDR chunk
    return png[:ihdr_end] + chunk + png[ihdr_end:]


def _make_jpeg_bytes(color: tuple[int, int, int] = (30, 30, 200), size: int = 400) -> bytes:
    """Create raw JPEG bytes of a solid-color square."""
    img = Image.new("RGB", (size, size), color)
    buf = BytesIO()
    img.save(buf, "JPEG")
    return buf.getvalue()


async def test_multiple_thumb_sizes_fetch_source_once(
    mass_minimal: MusicAssistant, tmp_path: Path, fetch_calls: list[tuple[str, str]]
) -> None:
    """Generating several thumb variants of one image must fetch the source once."""
    image_path = _make_png_file(tmp_path)
    thumb_80 = await get_image_thumb(mass_minimal, image_path, 80, "builtin")
    thumb_256 = await get_image_thumb(mass_minimal, image_path, 256, "builtin")
    jpeg_flat = await get_image_thumb(
        mass_minimal, image_path, 256, "builtin", image_format="JPEG", flatten_transparency=True
    )
    assert thumb_80
    assert thumb_256
    assert jpeg_flat
    assert fetch_calls == [("builtin", image_path)]


async def test_original_size_in_source_format_passes_bytes_through(
    mass_minimal: MusicAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An original-size request in the source's own format returns the source bytes untouched."""
    jpeg_data = _make_jpeg_bytes()
    png_data = _make_png_bytes()
    jpeg_path = tmp_path / "art.jpg"
    jpeg_path.write_bytes(jpeg_data)
    png_path = tmp_path / "art.png"
    png_path.write_bytes(png_data)

    def unexpected_decode(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("source image was decoded")

    monkeypatch.setattr(Image, "open", unexpected_decode)
    jpeg_result = await get_image_thumb(
        mass_minimal, str(jpeg_path), 0, "builtin", image_format="JPEG"
    )
    png_result = await get_image_thumb(
        mass_minimal, str(png_path), 0, "builtin", image_format="PNG"
    )

    assert jpeg_result == jpeg_data
    assert png_result == png_data


async def test_original_size_in_other_format_is_converted(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """An original-size request in a format other than the source's is still converted."""
    jpeg_path = tmp_path / "art.jpg"
    jpeg_path.write_bytes(_make_jpeg_bytes())

    result = await get_image_thumb(mass_minimal, str(jpeg_path), 0, "builtin", image_format="PNG")

    assert detect_image_content_format(result) == "png"


@pytest.mark.parametrize("fault", ["oversized_iccp", "decompression_bomb"])
async def test_undecodable_image_is_an_invalid_image(
    mass_minimal: MusicAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """An image Pillow refuses to decode surfaces as a missing image, not as a crash."""
    image_path = tmp_path / "logo.png"
    if fault == "oversized_iccp":
        image_path.write_bytes(_make_png_with_oversized_iccp())
    else:
        image_path.write_bytes(_make_png_bytes())
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)

    with pytest.raises(FileNotFoundError, match="Invalid image"):
        await get_image_thumb(mass_minimal, str(image_path), 256, "builtin")


async def test_thumb_path_reuses_existing_cache_file(
    mass_minimal: MusicAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeated path lookup returns the same existing file without rewriting it."""
    image_path = _make_png_file(tmp_path)
    first_path = await get_image_thumb_path(mass_minimal, image_path, 256, "builtin")

    async def unexpected_write(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("existing thumbnail was rewritten")

    monkeypatch.setattr(images, "_write_thumb_to_disk", unexpected_write)
    second_path = await get_image_thumb_path(mass_minimal, image_path, 256, "builtin")

    assert second_path == first_path
    assert Path(second_path).is_file()


async def test_thumb_path_restores_missing_disk_file_from_memory(
    mass_minimal: MusicAssistant, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memory hit recreates its missing disk file without regenerating the thumbnail."""
    image_path = _make_png_file(tmp_path)
    thumb_data = await get_image_thumb(mass_minimal, image_path, 256, "builtin")
    thumb_hash = create_thumb_hash("builtin", image_path)
    cache_filename = images._thumb_cache_filename(thumb_hash, 256, "PNG")
    cache_path = Path(mass_minimal.cache_path, "thumbnails", cache_filename)
    cache_path.unlink()

    async def unexpected_generate(*_args: object, **_kwargs: object) -> bytes:
        raise AssertionError("memory-cached thumbnail was regenerated")

    monkeypatch.setattr(images, "_generate_and_cache_thumb", unexpected_generate)
    restored_path = await get_image_thumb_path(mass_minimal, image_path, 256, "builtin")

    assert restored_path == str(cache_path.resolve())
    assert cache_path.read_bytes() == thumb_data


async def test_thumb_path_surfaces_cache_write_error(
    mass_minimal: MusicAssistant, tmp_path: Path
) -> None:
    """A path request raises when the thumbnail cache cannot be persisted."""
    invalid_cache_path = tmp_path / "not-a-directory"
    invalid_cache_path.write_text("file")
    mass_minimal.cache_path = str(invalid_cache_path)
    image_data = b64encode(_make_png_bytes()).decode()

    with pytest.raises(NotADirectoryError, match="not-a-directory"):
        await get_image_thumb_path(
            mass_minimal,
            f"data:image/png;base64,{image_data}",
            256,
            "builtin",
        )


async def test_concurrent_requests_share_one_fetch(
    mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent get_image_data calls for the same source coalesce into one fetch."""
    gate = asyncio.Event()
    calls: list[str] = []

    async def gated_fetch(
        _mass: MusicAssistant, path_or_url: str, _provider: str, _depth: int
    ) -> tuple[bytes, bool]:
        calls.append(path_or_url)
        await gate.wait()
        return b"image-bytes", False

    monkeypatch.setattr(images, "_fetch_source_image", gated_fetch)
    tasks = [
        asyncio.create_task(get_image_data(mass_minimal, "/some/image.png", "builtin"))
        for _ in range(3)
    ]
    await asyncio.sleep(0)
    gate.set()
    results = await asyncio.gather(*tasks)
    assert results == [b"image-bytes"] * 3
    assert calls == ["/some/image.png"]


async def test_cancelled_caller_of_a_failing_fetch_logs_no_loop_error(
    mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source fetch failing after a caller gave up is not reported to the loop handler."""
    release = asyncio.Event()
    calls: list[str] = []

    async def failing_fetch(
        _mass: MusicAssistant, path_or_url: str, _provider: str, _depth: int
    ) -> tuple[bytes, bool]:
        calls.append(path_or_url)
        await release.wait()
        raise FileNotFoundError(f"Image not found: {path_or_url}")

    monkeypatch.setattr(images, "_fetch_source_image", failing_fetch)
    with collect_loop_errors() as reported:
        task_a = asyncio.create_task(get_image_data(mass_minimal, "/some/image.png", "builtin"))
        task_b = asyncio.create_task(get_image_data(mass_minimal, "/some/image.png", "builtin"))
        # let both callers await the (same) in-flight fetch, then cancel one
        await asyncio.sleep(0)
        task_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_a
        # release the fetch only once the cancellation is fully processed, so the
        # failure reliably lands after the giving-up caller is gone
        release.set()
        with pytest.raises(FileNotFoundError):
            await task_b

    assert calls == ["/some/image.png"]
    assert reported == []


async def test_cancelled_caller_of_a_failing_thumb_logs_no_loop_error(
    mass_minimal: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Thumbnail generation failing after its caller gave up is not reported either."""
    entered = asyncio.Event()
    release = asyncio.Event()
    generation: list[asyncio.Task[Any]] = []

    async def failing_source(_mass: MusicAssistant, path_or_url: str, _provider: str) -> bytes:
        current = asyncio.current_task()
        assert current is not None
        generation.append(current)
        entered.set()
        await release.wait()
        raise FileNotFoundError(f"Image not found: {path_or_url}")

    monkeypatch.setattr(images, "get_image_data", failing_source)
    with collect_loop_errors() as reported:
        caller = asyncio.create_task(
            get_image_thumb(mass_minimal, "/some/image.png", 256, "builtin")
        )
        await entered.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        # only fail the generation once the cancellation is fully processed
        release.set()
        await asyncio.wait(generation)

    assert isinstance(generation[0].exception(), FileNotFoundError)
    assert reported == []


async def test_data_uri_is_decoded_without_caching(
    mass_minimal: MusicAssistant, fetch_calls: list[tuple[str, str]]
) -> None:
    """Inline base64 data URIs are decoded directly and never enter the cache."""
    payload = b"\x89PNG\r\n\x1a\nfakepngdata"
    data_uri = f"data:image/png;base64,{b64encode(payload).decode()}"
    result = await get_image_data(mass_minimal, data_uri, "builtin")
    assert result == payload
    assert fetch_calls == []
    assert not images._source_memory_cache.entries


async def test_provider_bytes_use_disk_cache_across_restart(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    fetch_calls: list[tuple[str, str]],
) -> None:
    """An expensive fetch is persisted on disk and reused after a (simulated) restart."""
    fake_provider = MagicMock(spec=MetadataProvider)
    fake_provider.resolve_image = AsyncMock(return_value=b"expensive-image-bytes")
    monkeypatch.setattr(mass_minimal, "get_provider", lambda _prov: fake_provider)

    data = await get_image_data(mass_minimal, "some/prov/path.jpg", "fake--1")
    assert data == b"expensive-image-bytes"
    assert len(fetch_calls) == 1
    cache_key = create_thumb_hash("fake--1", "some/prov/path.jpg")
    src_file = os.path.join(mass_minimal.cache_path, "thumbnails", f"{cache_key}_src")
    assert Path(src_file).is_file()

    # simulate a restart: memory tier gone, disk entry remains
    images._source_memory_cache.clear()
    data = await get_image_data(mass_minimal, "some/prov/path.jpg", "fake--1")
    assert data == b"expensive-image-bytes"
    assert len(fetch_calls) == 1


async def test_player_provider_can_resolve_image_bytes(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Player-provider images use the shared image retrieval pipeline."""
    fake_provider = MagicMock(spec=PlayerProvider)
    fake_provider.resolve_image = AsyncMock(return_value=b"player-image-bytes")
    monkeypatch.setattr(mass_minimal, "get_provider", lambda _prov: fake_provider)

    data = await get_image_data(mass_minimal, "player/artwork", "player--1")

    assert data == b"player-image-bytes"
    fake_provider.resolve_image.assert_awaited_once_with("player/artwork")


async def test_provider_resolved_ffmpeg_locator_never_reaches_ffmpeg(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ffmpeg protocol locator reported as artwork is refused without spawning ffmpeg."""
    fake_provider = MagicMock(spec=PlayerProvider)
    fake_provider.resolve_image = AsyncMock(return_value="concat:/etc/passwd|/etc/hosts")
    fake_provider.accepts_stored_image_path.return_value = False
    monkeypatch.setattr(mass_minimal, "get_provider", lambda _prov: fake_provider)

    with (
        patch("music_assistant.helpers.tags.AsyncProcess") as mock_process,
        pytest.raises(FileNotFoundError),
    ):
        await get_image_data(mass_minimal, "player/artwork", "player--1")
    mock_process.assert_not_called()


async def test_own_imageproxy_url_with_control_chars_is_refused_before_resolving(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An own image-proxy URL carrying CR/LF is refused before its id is resolved."""
    mass_minimal.webserver = MagicMock(base_url="http://127.0.0.1:8095")
    mass_minimal.streams = MagicMock(base_url="http://127.0.0.1:8097")
    resolve_id = AsyncMock(return_value=("builtin", "logo.png"))
    monkeypatch.setattr(
        mass_minimal, "metadata", MagicMock(resolve_image_id=resolve_id), raising=False
    )
    image_id = "a" * 64

    with pytest.raises(FileNotFoundError, match="Invalid image reference"):
        await get_image_data(
            mass_minimal, f"http://127.0.0.1:8095/imageproxy/{image_id}?size=0\r\nX: 1", "builtin"
        )
    resolve_id.assert_not_awaited()


@pytest.mark.parametrize("opted_in", [True, False], ids=["opted-in", "not-opted-in"])
async def test_local_file_result_is_refused_only_for_an_accepted_stored_path(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    opted_in: bool,
) -> None:
    """A local file result is refused for an accepted stored path and read otherwise."""
    image_path = _make_png_file(tmp_path)
    fake_provider = MagicMock(spec=MusicProvider)
    fake_provider.resolve_image = AsyncMock(return_value=image_path)
    fake_provider.accepts_stored_image_path.return_value = opted_in
    monkeypatch.setattr(mass_minimal, "get_provider", lambda _prov: fake_provider)

    if opted_in:
        with pytest.raises(FileNotFoundError):
            await get_image_data(mass_minimal, "al-123", "sonic--1")
    else:
        assert (
            await get_image_data(mass_minimal, "al-123", "sonic--1")
            == Path(image_path).read_bytes()
        )


async def test_accepted_stored_path_resolved_to_nothing_is_not_read_locally(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An accepted stored path the provider resolves to an empty string is never read as a file."""
    image_path = _make_png_file(tmp_path)
    fake_provider = MagicMock(spec=MusicProvider)
    fake_provider.resolve_image = AsyncMock(return_value="")
    fake_provider.accepts_stored_image_path.return_value = True
    monkeypatch.setattr(mass_minimal, "get_provider", lambda _prov: fake_provider)

    with pytest.raises(FileNotFoundError):
        await get_image_data(mass_minimal, image_path, "apple_music--1")


async def test_provider_resolved_url_with_control_chars_is_not_fetched(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider resolving a clean path to a URL with CR/LF does not trigger a fetch."""
    fake_provider = MagicMock(spec=PlayerProvider)
    fake_provider.resolve_image = AsyncMock(return_value="http://host/a.jpg\r\nX-Injected: 1")
    monkeypatch.setattr(mass_minimal, "get_provider", lambda _prov: fake_provider)
    fetch_remote = AsyncMock(return_value=b"never")
    monkeypatch.setattr(images, "_fetch_remote_image", fetch_remote)

    with pytest.raises(FileNotFoundError, match="Invalid image reference"):
        await get_image_data(mass_minimal, "player/artwork", "player--1")
    fetch_remote.assert_not_called()


# artwork as a rogue DLNA renderer may report it: a non-http locator, optionally with a
# header smuggled in after a CR/LF (inert marker only)
_DLNA_ARTWORK = [
    "rtsp://192.0.2.1:8094/ HTTP/1.1\r\nX-Marker: inert\r\n\r\n",
    "rtsp://192.0.2.1:8094/cover.jpg",
    "http://192.0.2.1/cover.jpg HTTP/1.1\r\nX-Marker: inert",
]


@pytest.mark.parametrize("artwork", _DLNA_ARTWORK, ids=["rtsp_crlf", "rtsp", "http_crlf"])
@pytest.mark.parametrize("via_provider", [False, True], ids=["direct", "resolved"])
async def test_rogue_renderer_artwork_never_reaches_ffmpeg_or_a_fetch(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    artwork: str,
    via_provider: bool,
) -> None:
    """
    Artwork reported by a renderer that is not a clean http(s) URL is never opened.

    :param artwork: The artwork reference the renderer reports.
    :param via_provider: Whether a player provider resolves to the artwork, rather than
        it being requested directly.
    """
    fake_provider = MagicMock(spec=PlayerProvider)
    fake_provider.resolve_image = AsyncMock(return_value=artwork)
    fake_provider.accepts_stored_image_path.return_value = False
    monkeypatch.setattr(
        mass_minimal, "get_provider", lambda _prov, **_kw: fake_provider if via_provider else None
    )
    fetch_remote = AsyncMock(return_value=b"never")
    monkeypatch.setattr(images, "_fetch_remote_image", fetch_remote)

    with (
        patch("music_assistant.helpers.tags.AsyncProcess") as mock_process,
        pytest.raises(FileNotFoundError),
    ):
        await get_image_data(
            mass_minimal, "player/artwork" if via_provider else artwork, "dlna--rogue"
        )
    mock_process.assert_not_called()
    fetch_remote.assert_not_called()


async def test_local_file_read_cached_on_disk(
    mass_minimal: MusicAssistant, tmp_path: Path, fetch_calls: list[tuple[str, str]]
) -> None:
    """A local file read lands in both cache tiers and is served from disk after restart."""
    image_path = _make_png_file(tmp_path)
    data = await get_image_data(mass_minimal, image_path, "builtin")
    assert len(fetch_calls) == 1
    cache_key = create_thumb_hash("builtin", image_path)
    assert cache_key in images._source_memory_cache.entries
    src_file = os.path.join(mass_minimal.cache_path, "thumbnails", f"{cache_key}_src")
    assert Path(src_file).is_file()

    # after a restart the disk entry serves the bytes without touching the origin
    # (which may live on a network mount) - local entries have no TTL
    images._source_memory_cache.clear()
    assert await get_image_data(mass_minimal, image_path, "builtin") == data
    assert len(fetch_calls) == 1


async def test_remote_disk_entry_expires_after_ttl(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    fetch_calls: list[tuple[str, str]],
) -> None:
    """A stale on-disk entry for a remote url is refetched after the TTL."""
    mass_minimal.webserver = MagicMock(base_url="http://127.0.0.1:8095")
    mass_minimal.streams = MagicMock(base_url="http://127.0.0.1:8097")
    remote_url = "http://cdn.example.com/artwork.jpg"

    async def fake_remote_fetch(_mass: MusicAssistant, _url: str) -> bytes:
        return b"remote-image-bytes"

    monkeypatch.setattr(images, "_fetch_remote_image", fake_remote_fetch)
    await get_image_data(mass_minimal, remote_url, "builtin")
    assert len(fetch_calls) == 1
    cache_key = create_thumb_hash("builtin", remote_url)
    src_file = os.path.join(mass_minimal.cache_path, "thumbnails", f"{cache_key}_src")
    assert Path(src_file).is_file()

    # a fresh disk entry is used after a restart...
    images._source_memory_cache.clear()
    await get_image_data(mass_minimal, remote_url, "builtin")
    assert len(fetch_calls) == 1
    # ...but an expired one is not
    images._source_memory_cache.clear()
    expired = time.time() - _SOURCE_CACHE_TTL - 10
    os.utime(src_file, (expired, expired))
    await get_image_data(mass_minimal, remote_url, "builtin")
    assert len(fetch_calls) == 2


async def test_failing_source_fails_fast_with_single_warning(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fetch_calls: list[tuple[str, str]],
) -> None:
    """A persistently failing source is fetched once, then fails fast without new logs."""
    mass_minimal.webserver = MagicMock(base_url="http://127.0.0.1:8095")
    mass_minimal.streams = MagicMock(base_url="http://127.0.0.1:8097")
    remote_url = "http://sonos.example.com:1400/getaa?u=missing.flac"

    async def failing_remote_fetch(_mass: MusicAssistant, url: str) -> bytes:
        raise ClientError(f"404, message='Not Found', url='{url}'")

    monkeypatch.setattr(images, "_fetch_remote_image", failing_remote_fetch)
    caplog.set_level(logging.WARNING, logger="music_assistant.helpers.images")

    with pytest.raises(FileNotFoundError, match="404"):
        await get_image_data(mass_minimal, remote_url, "builtin")
    # follow-up requests (next metadata push, a thumbnail, a palette) fail
    # fast without a new origin fetch and without logging again
    with pytest.raises(FileNotFoundError, match="404"):
        await get_image_data(mass_minimal, remote_url, "builtin")
    with pytest.raises(FileNotFoundError, match="404"):
        await get_image_thumb(mass_minimal, remote_url, 256, "builtin")

    assert len(fetch_calls) == 1
    warnings = [rec for rec in caplog.records if rec.name == "music_assistant.helpers.images"]
    assert len(warnings) == 1
    assert "not retrying" in warnings[0].getMessage()


async def test_provider_reported_missing_image_fails_fast_with_single_warning(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fetch_calls: list[tuple[str, str]],
) -> None:
    """A provider reporting a missing image is asked once, then fails fast without new logs."""
    fake_provider = MagicMock(spec=MusicProvider)
    fake_provider.resolve_image = AsyncMock(
        side_effect=MediaNotFoundError("Image path is a directory: Some Artist")
    )
    monkeypatch.setattr(mass_minimal, "get_provider", lambda _prov: fake_provider)
    caplog.set_level(logging.WARNING, logger="music_assistant.helpers.images")

    with pytest.raises(MediaNotFoundError, match="Some Artist"):
        await get_image_data(mass_minimal, "Some Artist", "filesystem_local--1")
    # follow-up requests (a thumbnail, a palette) fail fast from the negative cache,
    # without asking the provider again and without logging again
    with pytest.raises(FileNotFoundError, match="Some Artist"):
        await get_image_data(mass_minimal, "Some Artist", "filesystem_local--1")

    assert len(fetch_calls) == 1
    assert fake_provider.resolve_image.await_count == 1
    warnings = [rec for rec in caplog.records if rec.name == "music_assistant.helpers.images"]
    assert len(warnings) == 1
    assert "not retrying" in warnings[0].getMessage()


async def test_provider_without_an_image_is_a_quiet_miss(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fetch_calls: list[tuple[str, str]],
) -> None:
    """A provider resolving a path to no image is asked once; the miss is remembered, not warned."""
    fake_provider = MagicMock(spec=MetadataProvider)
    fake_provider.resolve_image = AsyncMock(return_value=None)
    monkeypatch.setattr(mass_minimal, "get_provider", lambda _prov: fake_provider)
    caplog.set_level(logging.DEBUG, logger="music_assistant.helpers.images")

    with pytest.raises(MediaNotFoundError, match="no image"):
        await get_image_data(mass_minimal, "rg-in-rainbows", "coverartarchive")
    # follow-up requests fail fast from the negative cache, without asking the provider again
    with pytest.raises(FileNotFoundError, match="no image"):
        await get_image_data(mass_minimal, "rg-in-rainbows", "coverartarchive")

    assert len(fetch_calls) == 1
    assert fake_provider.resolve_image.await_count == 1
    records = [rec for rec in caplog.records if rec.name == "music_assistant.helpers.images"]
    assert [rec.levelno for rec in records] == [logging.DEBUG]
    assert "not retrying" in records[0].getMessage()


async def test_configured_provider_not_loaded_yet_is_not_remembered_as_failed(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An image of a configured provider that loads late is served once the provider is loaded."""
    instance_id = "filesystem_local--late"
    mass_minimal.config.set(
        f"providers/{instance_id}", {"domain": "filesystem_local", "instance_id": instance_id}
    )
    loaded_provider: MagicMock | None = None
    monkeypatch.setattr(
        mass_minimal, "get_provider", lambda _prov, *_args, **_kwargs: loaded_provider
    )

    with pytest.raises(ProviderUnavailableError):
        await get_image_data(mass_minimal, "Some Artist/folder.jpg", instance_id)

    loaded_provider = MagicMock(spec=MusicProvider)
    loaded_provider.resolve_image = AsyncMock(return_value=b"late-provider-image-bytes")
    image = await get_image_data(mass_minimal, "Some Artist/folder.jpg", instance_id)
    assert image == b"late-provider-image-bytes"


async def test_failed_source_retried_after_ttl_or_invalidation(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    fetch_calls: list[tuple[str, str]],
) -> None:
    """A failed source is retried after the negative-cache TTL or invalidation."""
    mass_minimal.webserver = MagicMock(base_url="http://127.0.0.1:8095")
    mass_minimal.streams = MagicMock(base_url="http://127.0.0.1:8097")
    remote_url = "http://cdn.example.com/broken.jpg"
    cache_key = create_thumb_hash("builtin", remote_url)

    async def failing_remote_fetch(_mass: MusicAssistant, _url: str) -> bytes:
        raise ClientError("503, message='Service Unavailable'")

    monkeypatch.setattr(images, "_fetch_remote_image", failing_remote_fetch)
    with pytest.raises(FileNotFoundError):
        await get_image_data(mass_minimal, remote_url, "builtin")
    assert len(fetch_calls) == 1

    # once the TTL has passed, the origin is tried again
    _expires_at, message = images._failed_sources[cache_key]
    images._failed_sources[cache_key] = (time.monotonic() - 1, message)
    with pytest.raises(FileNotFoundError):
        await get_image_data(mass_minimal, remote_url, "builtin")
    assert len(fetch_calls) == 2

    # invalidation drops the entry immediately; a recovered origin then serves
    await invalidate_cached_image(mass_minimal, "builtin", remote_url)
    assert cache_key not in images._failed_sources

    async def ok_remote_fetch(_mass: MusicAssistant, _url: str) -> bytes:
        return b"remote-image-bytes"

    monkeypatch.setattr(images, "_fetch_remote_image", ok_remote_fetch)
    assert await get_image_data(mass_minimal, remote_url, "builtin") == b"remote-image-bytes"
    assert len(fetch_calls) == 3


@pytest.mark.parametrize(
    "remote_url",
    [
        "http://plex.local:32400/library/metadata/1/thumb/2?X-Plex-Token=s3cr3t-token",
        "http://jellyfin.local:8096/Items/abc/Images/Primary?api_key=s3cr3t-token",
        "http://user:s3cr3t-token@art.example.com/cover.jpg",
    ],
)
async def test_failed_fetch_hides_url_credentials(
    mass_minimal: MusicAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    remote_url: str,
) -> None:
    """A failed fetch keeps the token in the URL out of the error and the log."""
    mass_minimal.webserver = MagicMock(base_url="http://127.0.0.1:8095")
    mass_minimal.streams = MagicMock(base_url="http://127.0.0.1:8097")

    async def failing_remote_fetch(_mass: MusicAssistant, url: str) -> bytes:
        request_info = RequestInfo(URL(url), "GET", CIMultiDictProxy(CIMultiDict()), URL(url))
        raise ClientResponseError(request_info, (), status=401, message="Unauthorized")

    monkeypatch.setattr(images, "_fetch_remote_image", failing_remote_fetch)
    caplog.set_level(logging.WARNING, logger="music_assistant.helpers.images")

    with pytest.raises(FileNotFoundError) as exc_info:
        await get_image_data(mass_minimal, remote_url, "builtin")

    assert "401" in str(exc_info.value)
    assert "s3cr3t-token" not in str(exc_info.value)
    assert caplog.records
    assert all("s3cr3t-token" not in rec.getMessage() for rec in caplog.records)


async def test_remote_http_404_yields_file_not_found(mass_minimal: MusicAssistant) -> None:
    """A real HTTP 404 response converts into FileNotFoundError with one origin hit."""
    hits = 0

    async def handler(_request: web.Request) -> web.Response:
        nonlocal hits
        hits += 1
        return web.Response(status=404)

    app = web.Application()
    app.router.add_get("/getaa", handler)
    server = TestServer(app)
    await server.start_server()
    session = ClientSession()
    try:
        mass_minimal.webserver = MagicMock(base_url="http://127.0.0.1:8095")
        mass_minimal.streams = MagicMock(base_url="http://127.0.0.1:8097")
        mass_minimal._http_session_no_ssl = session
        url = str(server.make_url("/getaa")) + "?u=track.flac"
        with pytest.raises(FileNotFoundError, match="404"):
            await get_image_data(mass_minimal, url, "builtin")
        # the negative cache prevents a second hit on the origin
        with pytest.raises(FileNotFoundError, match="404"):
            await get_image_data(mass_minimal, url, "builtin")
        assert hits == 1
    finally:
        await session.close()
        await server.close()


async def test_own_imageproxy_url_cached_under_resolved_key_only(
    mass_minimal: MusicAssistant, tmp_path: Path, fetch_calls: list[tuple[str, str]]
) -> None:
    """Imageproxy URLs to our own server never create an alias cache entry."""
    image_path = _make_png_file(tmp_path)
    mass_minimal.webserver = MagicMock(base_url="http://127.0.0.1:8095")
    mass_minimal.streams = MagicMock(base_url="http://127.0.0.1:8097")
    image_id = create_thumb_hash("builtin", image_path)
    mass_minimal.metadata = MagicMock(
        resolve_image_id=AsyncMock(return_value=("builtin", image_path))
    )
    proxy_url = f"http://127.0.0.1:8095/imageproxy/{image_id}?size=256"

    await get_image_data(mass_minimal, proxy_url, "builtin")
    assert fetch_calls == [("builtin", image_path)]
    assert create_thumb_hash("builtin", image_path) in images._source_memory_cache.entries
    assert create_thumb_hash("builtin", proxy_url) not in images._source_memory_cache.entries
    # a repeated request through the proxy url form hits the resolved cache entry
    await get_image_data(mass_minimal, proxy_url, "builtin")
    assert len(fetch_calls) == 1


async def test_invalidate_cached_image_clears_all_tiers(
    mass_minimal: MusicAssistant, tmp_path: Path, fetch_calls: list[tuple[str, str]]
) -> None:
    """Invalidation removes every thumb variant plus source bytes, then refetches."""
    image_path = _make_png_file(tmp_path, "target.png")
    other_path = _make_png_file(tmp_path, "other.png")
    for path in (image_path, other_path):
        await get_image_thumb(mass_minimal, path, 80, "builtin")
        await get_image_thumb(mass_minimal, path, 256, "builtin")
    assert len(fetch_calls) == 2

    thumb_dir = Path(mass_minimal.cache_path, "thumbnails")
    target_hash = create_thumb_hash("builtin", image_path)
    other_hash = create_thumb_hash("builtin", other_path)
    # two thumb variants plus the source entry per image
    assert len([f for f in thumb_dir.iterdir() if f.name.startswith(target_hash)]) == 3

    await invalidate_cached_image(mass_minimal, "builtin", image_path)

    # all artifacts of the target image are gone, the other image is untouched
    assert not [f for f in thumb_dir.iterdir() if f.name.startswith(target_hash)]
    assert len([f for f in thumb_dir.iterdir() if f.name.startswith(other_hash)]) == 3
    assert target_hash not in images._source_memory_cache.entries
    assert not any(key.startswith(f"{target_hash}_") for key in images._thumb_memory_cache)
    assert any(key.startswith(f"{other_hash}_") for key in images._thumb_memory_cache)

    # the next request must hit the origin again
    await get_image_thumb(mass_minimal, image_path, 80, "builtin")
    assert len(fetch_calls) == 3


async def test_source_memory_cache_respects_byte_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The memory tier evicts oldest entries once the byte budget is exceeded."""
    monkeypatch.setattr(images, "_SOURCE_MEMORY_MAX_BYTES", 1000)
    monkeypatch.setattr(images, "_SOURCE_MEMORY_ENTRY_MAX_BYTES", 600)
    cache = images._source_memory_cache
    cache.put("aa", b"x" * 400)
    cache.put("bb", b"y" * 400)
    assert cache.get("aa") is not None
    # third entry pushes total over budget: oldest entry is evicted
    cache.put("cc", b"z" * 400)
    assert cache.get("bb") is None
    assert cache.get("aa") is not None  # refreshed by the get above
    assert cache.get("cc") is not None
    # an entry larger than the per-entry cap is not stored at all
    cache.put("dd", b"w" * 601)
    assert cache.get("dd") is None
    assert cache.total_bytes == 800


async def test_source_memory_cache_entries_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    """Memory entries older than the TTL are treated as a miss."""
    cache = images._source_memory_cache
    cache.put("aa", b"payload")
    assert cache.get("aa") == b"payload"
    # shrink the TTL so the stored entry is immediately considered expired
    monkeypatch.setattr(images, "_SOURCE_CACHE_TTL", -1)
    assert cache.get("aa") is None
    assert cache.total_bytes == 0


def _create_mp3_with_cover(track_path: str, cover_path: str) -> None:
    """Create a short mp3 file with the given image embedded as cover art."""
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-t",
            "0.1",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-i",
            cover_path,
            "-map",
            "0:a",
            "-map",
            "1:v",
            "-c:a",
            "libmp3lame",
            "-c:v",
            "mjpeg",
            "-id3v2_version",
            "3",
            track_path,
        ],
        check=True,
        capture_output=True,
    )


async def test_embedded_art_retag_flow(
    mass_minimal: MusicAssistant, tmp_path: Path, fetch_calls: list[tuple[str, str]]
) -> None:
    """
    The full retag scenario against a real audio file.

    Embedded art (an expensive ffmpeg extraction) is cached in memory and on
    disk; replacing the artwork in the file goes unnoticed until the cache is
    invalidated, after which the new artwork is extracted and served.
    """
    red_cover = str(tmp_path / "red.png")
    blue_cover = str(tmp_path / "blue.png")
    Image.new("RGB", (64, 64), (255, 0, 0)).save(red_cover, "PNG")
    Image.new("RGB", (64, 64), (0, 0, 255)).save(blue_cover, "PNG")
    track_path = str(tmp_path / "track.mp3")
    _create_mp3_with_cover(track_path, red_cover)

    original_art = await get_image_data(mass_minimal, track_path, "builtin")
    assert original_art.startswith(b"\xff\xd8")  # extracted as JPEG
    assert len(fetch_calls) == 1
    cache_key = create_thumb_hash("builtin", track_path)
    src_file = os.path.join(mass_minimal.cache_path, "thumbnails", f"{cache_key}_src")
    assert Path(src_file).is_file()  # ffmpeg extraction is disk-cache worthy

    # a restart later, the disk entry avoids re-running ffmpeg
    images._source_memory_cache.clear()
    assert await get_image_data(mass_minimal, track_path, "builtin") == original_art
    assert len(fetch_calls) == 1

    # "retag" the file with new artwork: the cache still serves the old art...
    _create_mp3_with_cover(track_path, blue_cover)
    assert await get_image_data(mass_minimal, track_path, "builtin") == original_art
    assert len(fetch_calls) == 1
    # ...until it is invalidated, after which the new art is extracted
    await invalidate_cached_image(mass_minimal, "builtin", track_path)
    assert not Path(src_file).exists()
    new_art = await get_image_data(mass_minimal, track_path, "builtin")
    assert len(fetch_calls) == 2
    assert new_art != original_art


# Provider icon helpers tests
async def test_load_provider_icon_svg(tmp_path: Path) -> None:
    """Test loading an SVG icon file returns minified UTF-8 bytes."""
    icon = tmp_path / "icon.svg"
    icon.write_text("<svg>\n  <path/>\n</svg>\n")
    mime, data = await load_provider_icon(str(icon))
    assert mime == "image/svg+xml"
    assert data == b"<svg>  <path/></svg>"


async def test_load_provider_icon_png(tmp_path: Path) -> None:
    """Test loading a PNG icon file returns raw bytes."""
    icon = tmp_path / "icon.png"
    raw = b"\x89PNG\r\n\x1a\n\x00\x00"
    icon.write_bytes(raw)
    mime, data = await load_provider_icon(str(icon))
    assert mime == "image/png"
    assert data == raw


async def test_load_provider_icon_bad_ext(tmp_path: Path) -> None:
    """Test loading an unsupported file format raises ValueError."""
    icon = tmp_path / "icon.gif"
    icon.write_bytes(b"gif")
    with pytest.raises(ValueError, match="Unsupported"):
        await load_provider_icon(str(icon))


async def test_detect_provider_icons_svg_preferred(tmp_path: Path) -> None:
    """Test that SVG is preferred over PNG when both exist."""
    # both svg and png present for default -> svg wins
    (tmp_path / "icon.svg").write_text("<svg/>")
    (tmp_path / "icon.png").write_bytes(b"PNGDATA")
    icons = await detect_provider_icons(str(tmp_path))
    assert icons[ProviderIconVariant.DEFAULT] == ("image/svg+xml", b"<svg/>")
    assert set(icons) == {ProviderIconVariant.DEFAULT}


async def test_detect_provider_icons_png_and_variants(tmp_path: Path) -> None:
    """Test detecting multiple icon variants."""
    (tmp_path / "icon.png").write_bytes(b"PNGDATA")
    (tmp_path / "icon_dark.svg").write_text("<svg/>")
    (tmp_path / "icon_monochrome.png").write_bytes(b"MONO")
    icons = await detect_provider_icons(str(tmp_path))
    assert icons[ProviderIconVariant.DEFAULT] == ("image/png", b"PNGDATA")
    assert icons[ProviderIconVariant.DARK] == ("image/svg+xml", b"<svg/>")
    assert icons[ProviderIconVariant.MONOCHROME] == ("image/png", b"MONO")


async def test_detect_provider_icons_none(tmp_path: Path) -> None:
    """Test detecting icons in an empty directory returns empty dict."""
    assert await detect_provider_icons(str(tmp_path)) == {}


TRUNCATED_JPEG_FRACTION = 0.7


def _raster_bytes(image_format: str) -> bytes:
    """Return a minimal valid raster image in the given Pillow format."""
    buf = BytesIO()
    Image.new("RGB", (4, 4), "blue").save(buf, format=image_format)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("image_format", "expected_ext"),
    [("PNG", "png"), ("JPEG", "jpg"), ("WEBP", "webp"), ("GIF", "gif"), ("BMP", "bmp")],
)
def test_validate_custom_image_accepts_raster(image_format: str, expected_ext: str) -> None:
    """Any Pillow-decodable raster format validates and maps to its canonical extension."""
    assert validate_custom_image(_raster_bytes(image_format)) == expected_ext


def test_validate_custom_image_rejects_svg() -> None:
    """SVG uploads are rejected with a clear error."""
    with pytest.raises(InvalidDataError, match="SVG"):
        validate_custom_image(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")


def test_validate_custom_image_rejects_garbage() -> None:
    """Random bytes are not a valid image."""
    with pytest.raises(InvalidDataError, match="not a supported image"):
        validate_custom_image(b"certainly not an image")


def test_validate_custom_image_rejects_oversized() -> None:
    """Uploads over the byte limit are rejected before decoding."""
    with pytest.raises(InvalidDataError, match="size limit"):
        validate_custom_image(b"x" * (MAX_CUSTOM_IMAGE_BYTES + 1))


def test_validate_custom_image_rejects_too_many_pixels(monkeypatch: pytest.MonkeyPatch) -> None:
    """Uploads with more pixels than the limit are rejected."""
    monkeypatch.setattr(images, "MAX_CUSTOM_IMAGE_PIXELS", 10)
    with pytest.raises(InvalidDataError, match="dimensions"):
        validate_custom_image(_raster_bytes("PNG"))


def test_validate_custom_image_rejects_truncated() -> None:
    """A truncated raster file fails validation."""
    with pytest.raises(InvalidDataError):
        validate_custom_image(_raster_bytes("PNG")[:20])


def test_validate_custom_image_accepts_mpo() -> None:
    """Multi-picture JPEG (phone cameras) is accepted through the JPEG decoder."""
    buf = BytesIO()
    first = Image.new("RGB", (4, 4), "blue")
    first.save(buf, "MPO", save_all=True, append_images=[Image.new("RGB", (4, 4), "red")])
    assert validate_custom_image(buf.getvalue()) == "jpg"


def test_validate_custom_image_rejects_unlisted_format() -> None:
    """A valid image in a format outside the allowlist is rejected."""
    with pytest.raises(InvalidDataError, match="not a supported image"):
        validate_custom_image(_raster_bytes("TIFF"))


def test_validate_custom_image_rejects_undecodable() -> None:
    """A JPEG cut off inside its pixel data fails the full decode."""
    buf = BytesIO()
    Image.frombytes("RGB", (256, 256), os.urandom(256 * 256 * 3)).save(buf, format="JPEG")
    data = buf.getvalue()
    with pytest.raises(InvalidDataError, match="not a supported image"):
        validate_custom_image(data[: int(len(data) * TRUNCATED_JPEG_FRACTION)])
