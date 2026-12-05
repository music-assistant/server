"""
Tests for the Spotify provider's playback backend selection and wiring.

The playback backend is an explicit per-instance choice stored in setup_data:
configs predating the choice (key unset) must stay on librespot, "soloist"
selects the Soloist backend. The concurrency budget (three librespot
fetches, one soloist run) and librespot's URI translation are locked down here
as well.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import ContentType, MediaType
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.providers.spotify.backends.librespot import LibrespotBackend
from music_assistant.providers.spotify.backends.soloist import SoloistBackend
from music_assistant.providers.spotify.constants import (
    BACKEND_LIBRESPOT,
    BACKEND_SOLOIST,
    CONF_AUDIO_QUALITY,
    CONF_PLAYBACK_BACKEND,
    CONF_SPOTIFY_NORMALIZATION,
)
from music_assistant.providers.spotify.parsers import parse_album, parse_track
from music_assistant.providers.spotify.provider import SpotifyProvider
from music_assistant.providers.spotify_connect.base import AUDIO_QUALITY_LOSSLESS

if TYPE_CHECKING:
    import asyncio
    from collections.abc import AsyncGenerator
    from pathlib import Path


def test_realtime_declaration_follows_the_backend() -> None:
    """Soloist declares realtime delivery; librespot can read ahead."""
    librespot = LibrespotBackend(_make_provider({}))
    soloist = SoloistBackend(_make_provider({CONF_PLAYBACK_BACKEND: "soloist"}))
    assert librespot.is_realtime is False
    assert soloist.is_realtime is True


def test_backend_defaults_to_librespot() -> None:
    """A config without a stored backend choice (pre-split install) stays on librespot."""
    prov = _make_provider({})
    assert isinstance(prov._create_backend(), LibrespotBackend)


def test_backend_soloist_is_selected() -> None:
    """A stored soloist choice selects the Soloist backend."""
    prov = _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST})
    assert isinstance(prov._create_backend(), SoloistBackend)


def test_max_concurrent_streams_follows_the_backend_choice() -> None:
    """Three parallel librespot fetches; the soloist engine serves one run at a time."""
    assert _make_provider({}).max_concurrent_streams == 3
    assert _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_LIBRESPOT}).max_concurrent_streams == 3
    assert _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST}).max_concurrent_streams == 1


async def test_the_soloist_choice_sizes_the_stream_semaphore() -> None:
    """The single-run budget is live at construction time, sized from the stored choice."""
    prov = _construct_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST})
    async with prov.acquire_stream_slot(0.1):
        assert not prov.has_available_stream_slot
    assert prov.has_available_stream_slot


async def test_the_quality_option_is_offered_for_soloist_only() -> None:
    """Librespot hands over Spotify's own file untouched, so there is nothing to choose."""
    soloist = await _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST}).get_config_entries()
    quality = next(entry for entry in soloist if entry.key == CONF_AUDIO_QUALITY)
    assert quality.hidden is False
    assert quality.default_value == AUDIO_QUALITY_LOSSLESS
    assert [option.value for option in quality.options or []] == [
        "normal",
        "high",
        "very_high",
        "lossless",
    ]
    librespot = await _make_provider({}).get_config_entries()
    assert next(entry for entry in librespot if entry.key == CONF_AUDIO_QUALITY).hidden is True


async def test_spotify_normalization_is_offered_for_soloist_only() -> None:
    """Librespot hands over the untouched file, so it has nothing to normalize with."""
    soloist = await _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST}).get_config_entries()
    entry = next(e for e in soloist if e.key == CONF_SPOTIFY_NORMALIZATION)
    assert entry.hidden is False
    assert entry.default_value is True
    librespot = await _make_provider({}).get_config_entries()
    assert next(e for e in librespot if e.key == CONF_SPOTIFY_NORMALIZATION).hidden is True


def test_only_the_soloist_backend_declares_normalized_audio() -> None:
    """The declaration follows the backend, not just the setting."""
    prov = _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST})
    cast("MagicMock", prov.config).get_value = MagicMock(return_value=True)
    prov.backend = SoloistBackend(prov)
    assert prov.delivers_normalized_audio(_streamdetails()) is True
    # the same setting on librespot declares nothing: its audio is the raw master
    prov.backend = LibrespotBackend(prov)
    assert prov.delivers_normalized_audio(_streamdetails()) is False


@pytest.mark.parametrize("normalizes", [True, False])
def test_another_queues_session_does_not_answer_for_normalization(normalizes: bool) -> None:
    """
    A session serves one queue, so it says nothing about an item played on another.

    Reading it anyway would hand the asking queue the other one's answer: MA
    normalization applied on top of the engine's, or skipped when nobody applies it.
    """
    prov = _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST})
    cast("MagicMock", prov.config).get_value = MagicMock(return_value=normalizes)
    backend = SoloistBackend(prov)
    prov.backend = backend
    run = _session(queue_id="queue-1", normalizes=not normalizes)
    other_queue = _streamdetails(queue_id="queue-2")
    run.media_key = _streamdetails(queue_id="queue-1").uri + "-other-item"
    backend._run = run

    assert backend.session_normalizes(other_queue) is None
    # so the configuration answers for normalization
    assert prov.delivers_normalized_audio(other_queue) is normalizes


def test_turning_spotify_normalization_off_hands_it_back_to_ma() -> None:
    """With the setting off, MA measures and normalizes as it does for any source."""
    prov = _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST})
    cast("MagicMock", prov.config).get_value = MagicMock(return_value=False)
    prov.backend = SoloistBackend(prov)
    assert prov.delivers_normalized_audio(_streamdetails()) is False


@pytest.mark.parametrize("normalize", [True, False])
def test_the_engine_is_told_who_normalizes(tmp_path: Path, normalize: bool) -> None:
    """Exactly one of the two normalizes, and the prefs say which."""
    prov = _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST})
    cast("MagicMock", prov.mass).storage_path = str(tmp_path)
    cast("MagicMock", prov.mass).cache_path = str(tmp_path / "cache")
    backend = SoloistBackend(prov)
    prov.backend = backend
    backend._prepare_data_dir(normalize=normalize)
    prefs = (backend._data_dir / "settings" / "prefs").read_text(encoding="utf-8")
    assert f"audio.normalize_v2={'true' if normalize else 'false'}" in prefs


@pytest.mark.parametrize(
    ("quality", "media_type", "codec", "bit_depth", "bit_rate"),
    [
        # only music is served losslessly
        ("lossless", MediaType.TRACK, ContentType.FLAC, 24, None),
        ("lossless", MediaType.PODCAST_EPISODE, ContentType.VORBIS, 16, 320),
        ("lossless", MediaType.AUDIOBOOK, ContentType.VORBIS, 16, 320),
        ("very_high", MediaType.TRACK, ContentType.VORBIS, 16, 320),
        ("high", MediaType.TRACK, ContentType.VORBIS, 16, 160),
        ("normal", MediaType.TRACK, ContentType.VORBIS, 16, 96),
    ],
)
def test_the_reported_source_format_follows_the_quality_setting(
    quality: str,
    media_type: MediaType,
    codec: ContentType,
    bit_depth: int,
    bit_rate: int | None,
) -> None:
    """The engine never reports what it fetched, so the configured ceiling is reported."""
    prov = _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST})
    cast("MagicMock", prov.config).get_value = MagicMock(return_value=quality)
    fmt = SoloistBackend(prov).source_audio_format(media_type)
    assert fmt.codec_type == codec
    assert fmt.bit_depth == bit_depth
    assert fmt.sample_rate == 44100
    assert fmt.bit_rate == bit_rate


def test_the_delivered_format_is_always_the_capture_pcm() -> None:
    """Whatever is reported, the bytes that arrive are the capture sink's PCM."""
    prov = _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST})
    handoff = SoloistBackend(prov).handoff_audio_format
    assert handoff is not None
    assert handoff.content_type == ContentType.PCM_S32LE
    assert handoff.bit_depth == 32
    assert handoff.sample_rate == 44100


def test_librespot_hands_over_the_source_untouched() -> None:
    """Librespot passes Spotify's own file through, so it reports no separate handoff."""
    backend = LibrespotBackend(_make_provider({}))
    assert backend.handoff_audio_format is None
    fmt = backend.source_audio_format(MediaType.TRACK)
    assert fmt.codec_type == ContentType.VORBIS
    assert fmt.bit_rate == 320


@pytest.mark.parametrize(
    ("setup_data", "quality", "lossless"),
    [
        ({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST}, None, True),
        ({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST}, AUDIO_QUALITY_LOSSLESS, True),
        ({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST}, "high", False),
        ({CONF_PLAYBACK_BACKEND: BACKEND_LIBRESPOT}, AUDIO_QUALITY_LOSSLESS, False),
        ({}, None, False),
    ],
)
def test_tracks_and_albums_are_listed_at_the_quality_they_play_at(
    setup_data: dict[str, Any], quality: str | None, lossless: bool
) -> None:
    """Soloist at the lossless quality lists music as CD-quality FLAC, else as Ogg 320."""
    prov = _make_provider(setup_data)
    cast("MagicMock", prov.config).get_value = MagicMock(return_value=quality)
    expected = (
        AudioFormat(
            content_type=ContentType.FLAC,
            codec_type=ContentType.FLAC,
            sample_rate=44100,
            bit_depth=16,
            channels=2,
        )
        if lossless
        else AudioFormat(content_type=ContentType.OGG, bit_rate=320)
    )
    track = parse_track(_TRACK_OBJ, prov)
    album = parse_album(_ALBUM_OBJ, prov)
    assert next(iter(track.provider_mappings)).audio_format == expected
    assert next(iter(album.provider_mappings)).audio_format == expected


def test_the_backend_streams_at_the_configured_quality() -> None:
    """The configured tier is what reaches the engine's prefs."""
    prov = _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST})
    backend = SoloistBackend(prov)
    # nothing chosen yet: the ceiling is stated rather than left to the engine
    assert backend._audio_quality == AUDIO_QUALITY_LOSSLESS
    cast("MagicMock", prov.config).get_value = MagicMock(return_value="very_high")
    assert backend._audio_quality == "very_high"


async def test_librespot_receives_the_translated_uri(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The canonical spotify:track: URI is translated to librespot's spotify:// scheme."""
    backend = _make_librespot_backend(tmp_path)
    captured = _install_fake_librespot_process(monkeypatch)
    chunks = [chunk async for chunk in backend.stream_spotify_uri("spotify:track:xyz", 0)]
    assert chunks == [b"ogg"]
    args = captured[0]
    assert args[args.index("--single-track") + 1] == "spotify://track:xyz"
    assert "--start-position" not in args


async def test_librespot_seek_adds_start_position(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A nonzero seek position is passed to librespot as --start-position."""
    backend = _make_librespot_backend(tmp_path)
    captured = _install_fake_librespot_process(monkeypatch)
    async for _chunk in backend.stream_spotify_uri("spotify:track:xyz", 42):
        pass
    args = captured[0]
    assert args[args.index("--start-position") + 1] == "42"


def _streamdetails(*, queue_id: str | None = None, item_id: str = "track-1") -> StreamDetails:
    """Return minimal stream details for the source-treatment hooks to answer about."""
    return StreamDetails(
        provider="spotify--test",
        item_id=item_id,
        audio_format=AudioFormat(content_type=ContentType.PCM_S16LE),
        media_type=MediaType.TRACK,
        queue_id=queue_id,
    )


def _session(*, queue_id: str, normalizes: bool = True) -> MagicMock:
    """Return a stand-in for a running soloist engine run."""
    run = MagicMock()
    run.queue_id = queue_id
    run.engine_normalizes = normalizes
    run.serves = lambda media_key: media_key == run.media_key
    return run


_TRACK_OBJ: dict[str, Any] = {
    "id": "track1",
    "name": "A Track",
    "duration_ms": 200000,
    "external_urls": {"spotify": "https://open.spotify.com/track/track1"},
    "is_local": False,
    "is_playable": True,
    "explicit": False,
}
_ALBUM_OBJ: dict[str, Any] = {
    "id": "album1",
    "name": "An Album",
    "external_urls": {"spotify": "https://open.spotify.com/album/album1"},
    "artists": [],
    "album_type": "album",
}


def _make_provider(setup_data: dict[str, Any]) -> SpotifyProvider:
    """Return a SpotifyProvider (bypassing __init__) with the given setup_data."""
    prov = object.__new__(SpotifyProvider)
    config = MagicMock(instance_id="spotify--test")
    config.get_value = MagicMock(return_value=None)
    config.values = {}
    prov.config = config
    prov.manifest = MagicMock(domain="spotify")
    prov.logger = MagicMock()
    prov.available = True
    mass = MagicMock()
    # get_setup_value reads the live setup_data blob from the store
    mass.config.get = MagicMock(return_value=setup_data)
    mass.config.get_raw_provider_config_value = MagicMock(return_value=None)
    # the store keeps values encrypted; decrypt is an identity map for the test
    mass.config.decrypt_string = MagicMock(side_effect=lambda value: value)
    prov.mass = mass
    return prov


def _construct_provider(setup_data: dict[str, Any]) -> SpotifyProvider:
    """Return a SpotifyProvider built through the real constructor with the given setup_data."""
    mass = MagicMock()
    mass.config.get = MagicMock(return_value=setup_data)
    mass.config.get_raw_provider_config_value = MagicMock(return_value=None)
    mass.config.decrypt_string = MagicMock(side_effect=lambda value: value)
    manifest = MagicMock(domain="spotify")
    config = MagicMock(instance_id="spotify--test")
    config.get_value = MagicMock(return_value=None)
    config.values = {}
    return SpotifyProvider(mass, manifest, config)


def _make_librespot_backend(tmp_path: Path) -> LibrespotBackend:
    """Return a stream-ready LibrespotBackend with a stubbed binary and cache dir."""
    prov = _make_provider({})
    prov.cache_dir = str(tmp_path / "cache")
    backend = LibrespotBackend(prov)
    backend._librespot_bin = "/bin/librespot"
    return backend


def _install_fake_librespot_process(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Replace AsyncProcess in the librespot backend, returning the captured argv lists."""
    captured: list[list[str]] = []

    class _FakeProcess:
        """AsyncProcess stand-in yielding one ogg chunk and exiting cleanly."""

        def __init__(self, args: list[str], **_kwargs: Any) -> None:
            captured.append(args)
            self.returncode = 0
            self.proc = None
            self._stderr_task: asyncio.Task[None] | None = None

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            # consume the attached stderr reader so no pending task leaks a warning
            if self._stderr_task is not None:
                await self._stderr_task

        def attach_stderr_reader(self, task: asyncio.Task[None]) -> None:
            self._stderr_task = task

        async def iter_stderr(self) -> AsyncGenerator[str]:
            lines: tuple[str, ...] = ()
            for line in lines:
                yield line

        async def iter_chunked(self, _n: int = 64000) -> AsyncGenerator[bytes]:
            yield b"ogg"

    monkeypatch.setattr(
        "music_assistant.providers.spotify.backends.librespot.AsyncProcess", _FakeProcess
    )
    return captured


def _details(media_type: MediaType, item_id: str) -> StreamDetails:
    """Return stream details of a Spotify item for the hint tests."""
    return StreamDetails(
        provider="spotify--test",
        item_id=item_id,
        audio_format=AudioFormat(content_type=ContentType.PCM_S16LE),
        media_type=media_type,
    )


@pytest.mark.parametrize(
    ("media_type", "expected"),
    [(MediaType.TRACK, "spotify:track:bbb"), (MediaType.PODCAST_EPISODE, "spotify:episode:bbb")],
)
async def test_a_hint_hands_the_backend_the_next_items_uri(
    media_type: MediaType, expected: str
) -> None:
    """The backend learns which Spotify item follows the one being streamed."""
    prov = _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST})
    prov.backend = MagicMock(feed_next=AsyncMock())
    playing = _details(MediaType.TRACK, "aaa")
    await prov.hint_next_item(playing, _details(media_type, "bbb"))
    prov.backend.feed_next.assert_awaited_once_with(playing.uri, expected)


@pytest.mark.parametrize("audiobook_side", ["playing", "upcoming"])
async def test_an_audiobook_takes_no_hint(audiobook_side: str) -> None:
    """An audiobook's next chapter follows it, so nothing is lined up around one."""
    prov = _make_provider({CONF_PLAYBACK_BACKEND: BACKEND_SOLOIST})
    prov.backend = MagicMock(feed_next=AsyncMock())
    book = _details(MediaType.AUDIOBOOK, "book")
    track = _details(MediaType.TRACK, "bbb")
    if audiobook_side == "playing":
        await prov.hint_next_item(book, track)
    else:
        await prov.hint_next_item(track, book)
    prov.backend.feed_next.assert_not_awaited()
