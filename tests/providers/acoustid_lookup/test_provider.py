"""Tests for the AcoustidLookupProvider."""

from __future__ import annotations

import inspect
import sys
from types import MethodType, ModuleType
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from music_assistant_models.enums import MediaType, StreamType
from music_assistant_models.errors import (
    InvalidDataError,
    LoginFailed,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
    UnsupportedSystemError,
)

from music_assistant.constants import (
    CONF_LOG_LEVEL,
    DB_TABLE_ARTISTS,
    DB_TABLE_PROVIDER_MAPPINGS,
    DB_TABLE_TRACK_ARTISTS,
)
from music_assistant.controllers.streams.audio_analysis import AudioAnalysisController
from music_assistant.controllers.streams.constants import AA_TABLE_ANALYSIS
from music_assistant.helpers.database import DatabaseConnection
from music_assistant.helpers.datetime import utc_timestamp
from music_assistant.models.audio_analysis import (
    AudioAnalysisData,
    IdentifiedArtist,
    TrackIdentification,
)
from music_assistant.models.audio_analysis_provider import AnalysisSessionData
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.acoustid_lookup.provider import (
    CONF_ANALYSE_STREAMING,
    CONF_MIN_SCORE,
    CONF_USER_KEY,
    CONF_USER_KEY_NOTE,
    CONF_WRITE_TAGS_BACK,
    MAX_RECORDINGS_TO_COMPLETE,
    NO_MATCH_ANALYSIS_VERSION,
    NO_MATCH_RETRY_DAYS,
    NO_MATCH_TRIED_BY_SOUND_KEY,
    AcoustidLookupProvider,
    _AcoustidSessionData,
    _parse_response,
    _pick_recording_by_sound,
)
from music_assistant.providers.musicbrainz.api_client import MusicBrainzAPIClient
from music_assistant.providers.musicbrainz.models import MusicBrainzRecording
from music_assistant.providers.musicbrainz.provider import MusicbrainzProvider
from tests.common import use_real_create_task

if TYPE_CHECKING:
    from pathlib import Path

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _make_provider(
    *,
    user_key: str | None = "TESTKEY",
    min_score: float = 0.85,
    write_tags_back: bool = False,
    analyse_streaming: bool = True,
) -> AcoustidLookupProvider:
    """Build a provider with a mocked MusicAssistant infrastructure."""
    mass = MagicMock()

    def _default_get_provider(provider_id: Any, **_kwargs: Any) -> Any:
        # Source-provider lookup feeds the write_access gate in post_analysis; default to
        # a writeable filesystem-like source so tag-write paths are exercised by default.
        if provider_id == "filesystem_local_test":
            return MagicMock(write_access=True)
        return None

    mass.get_provider = MagicMock(side_effect=_default_get_provider)
    mass.metadata.musicbrainz = None
    mass.streams.audio_analysis.get_audio_analysis_version = AsyncMock(return_value=None)
    mass.streams.audio_analysis.get_audio_analysis = AsyncMock(return_value=None)
    mass.streams.audio_analysis.set_audio_analysis = AsyncMock()
    mass.music.tracks.set_identifiers = AsyncMock()
    mass.music.albums.set_release_group = AsyncMock()
    mass.streams.audio_analysis.get_extra_data_for_album_tracks = AsyncMock(return_value=[])
    mass.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=None)
    mass.music.albums.get_library_item = AsyncMock(return_value=None)
    mass.music.albums.get_library_album_tracks = AsyncMock(return_value=[])
    mass.cache.get = AsyncMock(return_value=None)
    mass.cache.set = AsyncMock()
    mass.http_session = MagicMock()
    # the user key is setup data, which the provider reads back through the config controller
    mass.config.get = MagicMock(return_value={CONF_USER_KEY: user_key} if user_key else {})
    mass.config.decrypt_string = MagicMock(side_effect=lambda value: value)

    manifest = MagicMock()
    manifest.domain = "acoustid_lookup"

    config = MagicMock()
    config.instance_id = "acoustid_lookup_test"
    config.values = {}
    config_lookup: dict[str, Any] = {
        CONF_LOG_LEVEL: "GLOBAL",
        CONF_MIN_SCORE: min_score,
        CONF_WRITE_TAGS_BACK: write_tags_back,
        CONF_ANALYSE_STREAMING: analyse_streaming,
    }
    # a key that is no config entry, as the setup data falls back to, has no value
    config.get_value = MagicMock(
        side_effect=lambda key, default="GLOBAL": config_lookup.get(key, default)
    )

    return AcoustidLookupProvider(mass, manifest, config, set())


def _make_streamdetails(
    *,
    stream_type: StreamType = StreamType.LOCAL_FILE,
    media_type: MediaType = MediaType.TRACK,
    path: str | None = "/music/track.flac",
    duration: int | None = 180,
) -> MagicMock:
    sd = MagicMock()
    sd.item_id = "track-1"
    sd.provider = "filesystem_local_test"
    sd.uri = "library://track/track-1"
    sd.media_type = media_type
    sd.stream_type = stream_type
    sd.path = path
    sd.duration = duration
    return sd


def _make_audio_format(
    *, bit_depth: int = 16, sample_rate: int = 44100, channels: int = 2
) -> MagicMock:
    fmt = MagicMock()
    fmt.bit_depth = bit_depth
    fmt.sample_rate = sample_rate
    fmt.channels = channels
    return fmt


class _FakeFingerprinter:
    """Stand-in for acoustid.chromaprint.Fingerprinter."""

    def __init__(self) -> None:
        self.start_args: tuple[int, int] | None = None
        self.fed: list[bytes] = []
        self.finished = False

    def start(self, sample_rate: int, channels: int) -> None:
        self.start_args = (sample_rate, channels)

    def feed(self, data: bytes) -> None:
        self.fed.append(bytes(data))

    def finish(self) -> bytes:
        self.finished = True
        return b"FAKEFINGERPRINT"


class _FakeFingerprintError(Exception):
    """Stand-in for chromaprint.FingerprintError."""


def _install_fake_chromaprint(monkeypatch: pytest.MonkeyPatch, fp: _FakeFingerprinter) -> None:
    """
    Patch _create_fingerprinter to return the given fake, started with the session's format.

    Also registers a stand-in error tuple, mirroring the real fingerprinter setup.
    """

    def fake_create(
        provider: AcoustidLookupProvider, sample_rate: int, channels: int
    ) -> _FakeFingerprinter:
        provider._fingerprint_errors = (_FakeFingerprintError,)
        fp.start(int(sample_rate), int(channels))
        return fp

    monkeypatch.setattr(AcoustidLookupProvider, "_create_fingerprinter", fake_create)


def _install_unidentified_track(provider: AcoustidLookupProvider) -> None:
    """Make the provider's library lookup return a track with no MBID or ISRC."""
    track = MagicMock(mbid=None)
    track.get_external_id.return_value = None
    cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
        return_value=track
    )


def _install_chromaprint_module(monkeypatch: pytest.MonkeyPatch, *, failing_call: str) -> None:
    """
    Inject a stand-in ``chromaprint`` module so the real _create_fingerprinter runs.

    :param failing_call: Fingerprinter method ("start", "feed" or "finish") that
        raises, letting a test drive one native error path.
    """

    class _Fingerprinter:
        def start(self, sample_rate: int, channels: int) -> None:
            if failing_call == "start":
                raise _FakeFingerprintError("start failed")

        def feed(self, data: bytes) -> None:
            if failing_call == "feed":
                raise _FakeFingerprintError("feed failed")

        def finish(self) -> bytes:
            if failing_call == "finish":
                raise _FakeFingerprintError("finish failed")
            return b"FAKEFINGERPRINT"

    module = ModuleType("chromaprint")
    module.FingerprintError = _FakeFingerprintError  # type: ignore[attr-defined]
    module.Fingerprinter = _Fingerprinter  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "chromaprint", module)


def _install_lookup_response(
    monkeypatch: pytest.MonkeyPatch, response: dict[str, Any] | None
) -> None:
    """Patch the cached/throttled _lookup to return a fixed dict (or None)."""

    async def fake_lookup(
        _self: AcoustidLookupProvider, *_args: Any, **_kwargs: Any
    ) -> dict[str, Any] | None:
        return response

    monkeypatch.setattr(AcoustidLookupProvider, "_lookup", fake_lookup)


def _make_library_album(
    *,
    name: str = "Silver Thunderbird",
    existing_rg: str | None = None,
) -> MagicMock:
    """Build a library Album mock with get/add_external_id wiring."""
    album = MagicMock()
    album.name = name
    album.item_id = "42"
    storage: dict[str, str] = {}
    if existing_rg:
        storage["musicbrainz_releasegroupid"] = existing_rg

    def get_ext(key: Any) -> str | None:
        return storage.get(getattr(key, "value", key))

    def add_ext(key: Any, value: str) -> None:
        storage[getattr(key, "value", key)] = value

    album.get_external_id.side_effect = get_ext
    album.add_external_id.side_effect = add_ext
    return album


def _make_album_tracks(count: int, provider_instance: str = "filesystem_local_test") -> list[Any]:
    """Build N Track mocks each with one provider mapping in our provider."""
    tracks = []
    for i in range(count):
        pm = MagicMock()
        pm.provider_instance = provider_instance
        pm.provider_domain = "filesystem_local"
        pm.item_id = f"native-{i}"
        t = MagicMock()
        t.provider_mappings = [pm]
        tracks.append(t)
    return tracks


def _wire_album_for_consensus(
    provider: AcoustidLookupProvider,
    *,
    album: MagicMock,
    album_tracks: list[Any],
    extras: list[dict[str, Any]],
) -> None:
    """Glue an album + tracks + AcoustID extras into the provider's mass mock."""
    library_track = MagicMock()
    library_track.album = MagicMock(item_id="42")
    cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
        return_value=library_track
    )
    cast("MagicMock", provider.mass.music.albums).get_library_item = AsyncMock(return_value=album)
    cast("MagicMock", provider.mass.music.albums).get_library_album_tracks = AsyncMock(
        return_value=album_tracks
    )
    cast(
        "MagicMock", provider.mass.streams.audio_analysis
    ).get_extra_data_for_album_tracks = AsyncMock(return_value=extras)


def _rg(
    rg_id: str, title: str = "Silver Thunderbird", primary_type: str = "Album"
) -> dict[str, Any]:
    """Shortcut for a release-group entry inside ``extras``."""
    return {"id": rg_id, "title": title, "primary_type": primary_type}


# ---------------------------------------------------------------------------
# Provider core
# ---------------------------------------------------------------------------


def test_offered_tracks_only() -> None:
    """Podcasts and audiobooks never reach the fingerprinter: the provider is offered tracks."""
    assert AcoustidLookupProvider.media_types == frozenset({MediaType.TRACK})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "provider_kwargs",
        "streamdetails_kwargs",
        "track_mbid",
        "track_isrc",
        "track_in_library",
        "expected",
    ),
    [
        pytest.param({}, {}, "0000-mbid", None, True, False, id="mbid_already_present"),
        pytest.param({}, {}, None, "USRC17607839", True, False, id="isrc_already_present"),
        pytest.param({}, {}, None, None, False, False, id="no_library_row"),
        pytest.param(
            {"analyse_streaming": False},
            {"stream_type": StreamType.HTTP},
            None,
            None,
            True,
            False,
            id="streaming_toggle_off",
        ),
        pytest.param(
            {"analyse_streaming": True},
            {"stream_type": StreamType.HTTP},
            None,
            None,
            True,
            True,
            id="streaming_toggle_on",
        ),
        pytest.param({}, {}, None, None, True, True, id="local_file_mbid_missing"),
        # No user key still proceeds: the provider only unloads once AcoustID refuses it.
        pytest.param({"user_key": None}, {}, None, None, True, True, id="no_user_key"),
    ],
)
async def test_start_analysis_gates(
    monkeypatch: pytest.MonkeyPatch,
    *,
    provider_kwargs: dict[str, Any],
    streamdetails_kwargs: dict[str, Any],
    track_mbid: str | None,
    track_isrc: str | None,
    track_in_library: bool,
    expected: bool,
) -> None:
    """start_analysis accepts the session or skips for each precondition."""
    provider = _make_provider(**provider_kwargs)
    if track_in_library:
        track = MagicMock()
        track.mbid = track_mbid
        track.get_external_id.return_value = track_isrc
        cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
            return_value=track
        )
    _install_fake_chromaprint(monkeypatch, _FakeFingerprinter())

    accepted = await provider.start_analysis(
        "session", _make_streamdetails(**streamdetails_kwargs), _make_audio_format()
    )

    assert accepted is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("track_mbid", "track_isrc", "expected_extra"),
    [
        pytest.param(
            "0000-mbid", None, {"source": "existing_tags", "mbid": "0000-mbid"}, id="mbid_only"
        ),
        pytest.param(
            None,
            "USRC17607839",
            {"source": "existing_tags", "isrc": "USRC17607839"},
            id="isrc_only",
        ),
        pytest.param(
            "0000-mbid",
            "USRC17607839",
            {"source": "existing_tags", "mbid": "0000-mbid", "isrc": "USRC17607839"},
            id="mbid_and_isrc",
        ),
    ],
)
async def test_start_analysis_records_existing_identifiers(
    monkeypatch: pytest.MonkeyPatch,
    *,
    track_mbid: str | None,
    track_isrc: str | None,
    expected_extra: dict[str, Any],
) -> None:
    """An already-identified track is recorded as analyzed (no fingerprinting, no retry)."""
    provider = _make_provider()
    track = MagicMock()
    track.mbid = track_mbid
    track.get_external_id.return_value = track_isrc
    cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
        return_value=track
    )
    _install_fake_chromaprint(monkeypatch, _FakeFingerprinter())
    set_aa = cast("AsyncMock", provider.mass.streams.audio_analysis.set_audio_analysis)

    accepted = await provider.start_analysis("session", _make_streamdetails(), _make_audio_format())

    # session is declined (no streaming) but a result row is recorded
    assert accepted is False
    set_aa.assert_awaited_once()
    assert set_aa.await_args is not None
    kwargs = set_aa.await_args.kwargs
    assert kwargs["aa_provider_domain"] == provider.domain
    assert kwargs["item_id"] == "track-1"
    analysis = kwargs["analysis"]
    assert analysis.extra_data == expected_extra
    # permanent result — never re-collected by the background scan
    assert "retry_after" not in analysis.extra_data


@pytest.mark.asyncio
async def test_start_analysis_skips_within_no_match_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track whose prior no-match result is still inside its cooldown is declined."""
    provider = _make_provider()
    track = MagicMock(mbid=None)
    track.get_external_id.return_value = None
    cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
        return_value=track
    )
    cast("MagicMock", provider.mass.streams.audio_analysis).get_audio_analysis = AsyncMock(
        return_value=AudioAnalysisData(extra_data={"retry_after": int(utc_timestamp()) + 3600})
    )
    fp = _FakeFingerprinter()
    _install_fake_chromaprint(monkeypatch, fp)

    accepted = await provider.start_analysis("session", _make_streamdetails(), _make_audio_format())

    assert accepted is False
    # declined before any fingerprinting work
    assert fp.start_args is None


@pytest.mark.asyncio
async def test_start_analysis_skips_multichannel(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A multichannel (e.g. 5.1) file is declined before any fingerprinting work.

    Feeding chromaprint multichannel audio trips a C-level assertion that aborts the
    process, so the session must be refused up-front rather than risk the crash.
    """
    provider = _make_provider()
    track = MagicMock(mbid=None)
    track.get_external_id.return_value = None
    cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
        return_value=track
    )
    fp = _FakeFingerprinter()
    _install_fake_chromaprint(monkeypatch, fp)

    accepted = await provider.start_analysis(
        "session", _make_streamdetails(), _make_audio_format(channels=6)
    )

    assert accepted is False
    # declined before the fingerprinter was ever started
    assert fp.start_args is None


@pytest.mark.asyncio
async def test_start_analysis_retries_after_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once the cooldown has elapsed, the track is accepted for a fresh lookup."""
    provider = _make_provider()
    track = MagicMock(mbid=None)
    track.get_external_id.return_value = None
    cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
        return_value=track
    )
    cast("MagicMock", provider.mass.streams.audio_analysis).get_audio_analysis = AsyncMock(
        return_value=AudioAnalysisData(extra_data={"retry_after": int(utc_timestamp()) - 3600})
    )
    _install_fake_chromaprint(monkeypatch, _FakeFingerprinter())

    accepted = await provider.start_analysis("session", _make_streamdetails(), _make_audio_format())

    assert accepted is True


@pytest.mark.asyncio
async def test_finalize_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """A high-score match yields mbid + acoustid + candidates + release_groups."""
    provider = _make_provider()
    _install_fake_chromaprint(monkeypatch, _FakeFingerprinter())
    track = MagicMock(mbid=None)
    track.get_external_id.return_value = None
    cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
        return_value=track
    )

    session_id = "session-final"
    await provider._start_analysis(session_id, _make_streamdetails(), _make_audio_format())
    provider._sessions[session_id] = AnalysisSessionData(
        streamdetails=_make_streamdetails(),
        audio_format=_make_audio_format(),
    )
    provider._data[session_id].pcm_seconds_fed = 30.0

    _install_lookup_response(
        monkeypatch,
        {
            "status": "ok",
            "results": [
                {
                    "id": "acoustid-1",
                    "score": 0.97,
                    "recordings": [
                        {
                            "id": "mbid-rich",
                            "title": "Song",
                            "artists": [{}],
                            "releases": [{"id": "rel-a"}],
                            "releasegroups": [
                                {"id": "rg-a", "title": "Album", "type": "Album"},
                            ],
                        },
                    ],
                },
            ],
        },
    )

    result = await provider._finalize(session_id)

    assert result is not None
    assert result.extra_data is not None
    assert result.extra_data["mbid"] == "mbid-rich"
    assert result.extra_data["acoustid"] == "acoustid-1"
    assert result.extra_data["match_score"] == pytest.approx(0.97)
    assert result.extra_data["release_groups"] == [
        {
            "id": "rg-a",
            "title": "Album",
            "primary_type": "Album",
            "secondary_types": [],
            "artists": [],
        }
    ]
    assert result.extra_data["candidates"][0]["acoustid"] == "acoustid-1"


@pytest.mark.asyncio
async def test_finalize_rejects_low_score(monkeypatch: pytest.MonkeyPatch) -> None:
    """A best-result score below the threshold yields a retryable no-match marker."""
    provider = _make_provider(min_score=0.85)
    _install_fake_chromaprint(monkeypatch, _FakeFingerprinter())
    track = MagicMock(mbid=None)
    track.get_external_id.return_value = None
    cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
        return_value=track
    )

    session_id = "session-lowscore"
    await provider._start_analysis(session_id, _make_streamdetails(), _make_audio_format())
    provider._sessions[session_id] = AnalysisSessionData(
        streamdetails=_make_streamdetails(),
        audio_format=_make_audio_format(),
    )
    provider._data[session_id].pcm_seconds_fed = 10.0

    _install_lookup_response(
        monkeypatch,
        {
            "status": "ok",
            "results": [
                {
                    "id": "acoustid-low",
                    "score": 0.5,
                    "recordings": [{"id": "mbid-low", "title": "Song"}],
                }
            ],
        },
    )

    # _finalize persists a no-match result itself and returns None so the base class
    # does not overwrite it at the current analysis_version
    assert await provider._finalize(session_id) is None
    set_aa = cast("AsyncMock", provider.mass.streams.audio_analysis.set_audio_analysis)
    set_aa.assert_awaited_once()
    assert set_aa.await_args is not None
    kwargs = set_aa.await_args.kwargs
    # stored below the current version so it is re-offered, and gated on a future retry_after
    assert kwargs["analysis_version"] == NO_MATCH_ANALYSIS_VERSION
    now = int(utc_timestamp())
    retry_after = kwargs["analysis"].extra_data["retry_after"]
    assert now < retry_after <= now + NO_MATCH_RETRY_DAYS * 86400 + 5


# ---------------------------------------------------------------------------
# Chromaprint binding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_init_imports_the_native_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing libchromaprint surfaces as a provider load failure, not a per-track error."""
    provider = _make_provider()
    imported: list[str] = []

    async def fake_import(name: str, _package: str | None = None) -> ModuleType:
        imported.append(name)
        raise ImportError("couldn't find libchromaprint")

    monkeypatch.setattr(
        "music_assistant.providers.acoustid_lookup.provider.import_module_in_thread", fake_import
    )

    # UnsupportedSystemError marks the failure as permanent, so the loader reports it
    # to the user instead of retrying a library that will not appear on its own.
    with pytest.raises(UnsupportedSystemError):
        await provider.handle_async_init()
    assert imported == ["chromaprint"]


@pytest.mark.asyncio
async def test_fingerprinter_start_failure_declines_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chromaprint error while starting the fingerprinter declines the session."""
    _install_chromaprint_module(monkeypatch, failing_call="start")
    provider = _make_provider()
    _install_unidentified_track(provider)

    accepted = await provider._start_analysis(
        "session", _make_streamdetails(), _make_audio_format()
    )

    assert accepted is False


@pytest.mark.asyncio
async def test_chromaprint_error_while_feeding_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """A chromaprint error from feed() marks the session errored instead of propagating."""
    _install_chromaprint_module(monkeypatch, failing_call="feed")
    provider = _make_provider()
    _install_unidentified_track(provider)
    session_id = "session-feed"
    assert await provider._start_analysis(session_id, _make_streamdetails(), _make_audio_format())

    await provider.process_pcm_chunk(session_id, b"\x00\x01" * 100)

    assert provider._data[session_id].error is not None


@pytest.mark.asyncio
async def test_chromaprint_error_while_finishing_is_caught(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chromaprint error from finish() yields no result instead of propagating."""
    _install_chromaprint_module(monkeypatch, failing_call="finish")
    provider = _make_provider()
    _install_unidentified_track(provider)
    session_id = "session-finish"
    assert await provider._start_analysis(session_id, _make_streamdetails(), _make_audio_format())
    provider._data[session_id].pcm_seconds_fed = 30.0

    assert await provider._finalize(session_id) is None


@pytest.mark.asyncio
async def test_feed_type_error_is_caught_without_a_native_fingerprinter() -> None:
    """The feed() guard still catches TypeError when no chromaprint errors are registered."""
    provider = _make_provider()
    assert provider._fingerprint_errors == ()

    class _RejectingFingerprinter:
        def feed(self, data: bytes) -> None:
            raise TypeError("unsupported buffer")

    provider._data["session"] = _AcoustidSessionData(
        fingerprinter=_RejectingFingerprinter(),
        sample_rate=44100,
        channels=2,
        sample_width=2,
        track_duration=180,
    )

    await provider.process_pcm_chunk("session", b"\x00\x01" * 100)

    assert provider._data["session"].error is not None


# ---------------------------------------------------------------------------
# post_analysis side effects
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("write_tags_back", "expect_tag_writes"),
    [(False, False), (True, True)],
    ids=["tags_disabled", "tags_enabled"],
)
async def test_post_analysis_persists_and_writes_tags(
    monkeypatch: pytest.MonkeyPatch,
    *,
    write_tags_back: bool,
    expect_tag_writes: bool,
) -> None:
    """post_analysis must always persist to library, and write tags only when enabled."""
    write_tags = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "music_assistant.providers.acoustid_lookup.provider.write_identifier_tags",
        write_tags,
    )

    provider = _make_provider(write_tags_back=write_tags_back)
    streamdetails = _make_streamdetails()
    analysis = AudioAnalysisData(extra_data={"mbid": "mbid-x", "acoustid": "acoustid-x"})

    consensus_calls: list[Any] = []

    async def fake_consensus(_self: AcoustidLookupProvider, sd: Any, **_kwargs: Any) -> None:
        consensus_calls.append(sd)

    monkeypatch.setattr(AcoustidLookupProvider, "_maybe_set_album_release_group", fake_consensus)

    await provider.post_analysis(streamdetails, analysis)

    cast("AsyncMock", provider.mass.music.tracks.set_identifiers).assert_awaited_once_with(
        item_id=streamdetails.item_id,
        provider_instance_id_or_domain=streamdetails.provider,
        mbid="mbid-x",
        acoustid="acoustid-x",
        isrcs=[],
    )
    # Album consensus is a pure DB write and must run regardless of write_tags_back.
    assert consensus_calls == [streamdetails]
    if expect_tag_writes:
        write_tags.assert_awaited_once_with(
            "/music/track.flac",
            mbid="mbid-x",
            acoustid="acoustid-x",
            isrcs=[],
            artist_mbids=[],
        )
    else:
        write_tags.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected_isrcs", "expected_artist_mbids"),
    [
        pytest.param(
            "returns",
            ["USAB12345678", "USCD87654321"],
            ["artist-mbid-1", "artist-mbid-2"],
            id="mb_returns_extras",
        ),
        pytest.param("missing", [], [], id="mb_provider_missing"),
        pytest.param("raises", [], [], id="mb_raises"),
    ],
)
async def test_post_analysis_mb_enrichment(
    monkeypatch: pytest.MonkeyPatch,
    *,
    scenario: str,
    expected_isrcs: list[str],
    expected_artist_mbids: list[str],
) -> None:
    """ISRCs and artist MBIDs from MusicBrainz get applied as DB/file tags when available."""
    write_tags = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "music_assistant.providers.acoustid_lookup.provider.write_identifier_tags",
        write_tags,
    )

    provider = _make_provider(write_tags_back=True)
    source_mock = MagicMock(write_access=True)
    mb_provider: MagicMock | None
    if scenario == "returns":
        artist_credit = [MagicMock(artist=MagicMock(id=mbid)) for mbid in expected_artist_mbids]
        mb_recording = MagicMock(isrcs=expected_isrcs, artist_credit=artist_credit)
        mb_provider = MagicMock()
        mb_provider.get_recording_details = AsyncMock(return_value=mb_recording)
    elif scenario == "missing":
        mb_provider = None
    else:
        mb_provider = MagicMock()
        mb_provider.get_recording_details = AsyncMock(side_effect=aiohttp.ClientError("synthetic"))

    def _get_provider(provider_id: Any, **_kwargs: Any) -> Any:
        if provider_id == "filesystem_local_test":
            return source_mock
        return None

    provider.mass.get_provider = MagicMock(side_effect=_get_provider)  # type: ignore[method-assign]
    cast("MagicMock", provider.mass).metadata.musicbrainz = mb_provider

    await provider.post_analysis(
        _make_streamdetails(),
        AudioAnalysisData(extra_data={"mbid": "mbid-x", "acoustid": "acoustid-x"}),
    )

    set_ids = cast("AsyncMock", provider.mass.music.tracks.set_identifiers)
    assert set_ids.await_args is not None
    assert set_ids.await_args.kwargs["isrcs"] == expected_isrcs
    write_tags.assert_awaited_once_with(
        "/music/track.flac",
        mbid="mbid-x",
        acoustid="acoustid-x",
        isrcs=expected_isrcs,
        artist_mbids=expected_artist_mbids,
    )


@pytest.mark.asyncio
async def test_post_analysis_consensus_silent_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A crash in the consensus helper must not lose the per-track persistence."""
    provider = _make_provider()

    async def boom(_self: AcoustidLookupProvider, _streamdetails: Any, **_kwargs: Any) -> None:
        raise RuntimeError("synthetic")

    monkeypatch.setattr(AcoustidLookupProvider, "_maybe_set_album_release_group", boom)

    await provider.post_analysis(
        _make_streamdetails(),
        AudioAnalysisData(
            extra_data={"mbid": "mbid-x", "acoustid": "acoustid-x", "release_groups": []}
        ),
    )

    cast("AsyncMock", provider.mass.music.tracks.set_identifiers).assert_awaited_once()


# ---------------------------------------------------------------------------
# Album-level release-group consensus
# ---------------------------------------------------------------------------


_NEWS_OF_THE_WORLD_QUEEN_RGS = [
    {
        "id": "rg-future-boy",
        "title": "News of the World",
        "primary_type": "Album",
        "secondary_types": [],
        "artists": ["Future Boy"],
    },
    {
        "id": "rg-queen",
        "title": "News of the World",
        "primary_type": "Album",
        "secondary_types": [],
        "artists": ["Queen"],
    },
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "album_name",
        "track_provider_instances",
        "extras",
        "track_artist",
        "expected_rg_id",
    ),
    [
        # Strong coverage: every analysed track votes for the same RG.
        pytest.param(
            "Silver Thunderbird",
            ["filesystem_local_test"] * 10,
            [{"release_groups": [_rg("rg-st")]}] * 10,
            None,
            "rg-st",
            id="full_coverage",
        ),
        # Singleton voter with a name-matching RG.
        pytest.param(
            "Silver Thunderbird",
            ["filesystem_local_test"],
            [{"release_groups": [_rg("rg-st")]}],
            None,
            "rg-st",
            id="singleton_with_match",
        ),
        # 5 of 6 voters agree; one outlier on a different RG.
        pytest.param(
            "Silver Thunderbird",
            ["filesystem_local_test"] * 6,
            [{"release_groups": [_rg("rg-st")]}] * 5
            + [{"release_groups": [_rg("rg-other", title="Other")]}],
            None,
            "rg-st",
            id="tolerates_one_missing",
        ),
        # Quorum denominator excludes tracks served by a different provider.
        pytest.param(
            "Silver Thunderbird",
            ["filesystem_local_test"] * 2 + ["some_other_provider"] * 2,
            [{"release_groups": [_rg("rg-st")]}] * 2,
            None,
            "rg-st",
            id="quorum_scoped_to_this_provider",
        ),
        # Asymmetric substring: user "The Platinum Collection" vs MB's longer form.
        pytest.param(
            "The Platinum Collection",
            ["filesystem_local_test"] * 2,
            [
                {
                    "release_groups": [
                        _rg(
                            "rg-platinum",
                            title="Greatest Hits I, II & III: The Platinum Collection",
                        )
                    ]
                }
            ]
            * 2,
            None,
            "rg-platinum",
            id="asymmetric_substring_match",
        ),
        # Exact title beats substring when both survive.
        pytest.param(
            "The Platinum Collection",
            ["filesystem_local_test"] * 2,
            [
                {
                    "release_groups": [
                        _rg(
                            "rg-substring",
                            title="Greatest Hits I, II & III: The Platinum Collection",
                        ),
                        _rg("rg-exact", title="The Platinum Collection"),
                    ]
                }
            ]
            * 2,
            None,
            "rg-exact",
            id="exact_beats_substring",
        ),
        # Same-titled RGs from different artists; expected_artist picks the matching one.
        pytest.param(
            "News Of The World",
            ["filesystem_local_test"],
            [{"release_groups": list(_NEWS_OF_THE_WORLD_QUEEN_RGS)}],
            "Queen",
            "rg-queen",
            id="artist_filter_picks_matching_artist",
        ),
        # RG with no captured artist info is treated as compatible — older payload shape.
        pytest.param(
            "News Of The World",
            ["filesystem_local_test"],
            [
                {
                    "release_groups": [
                        {
                            "id": "rg-unknown-artist",
                            "title": "News of the World",
                            "primary_type": "Album",
                            "secondary_types": [],
                        }
                    ]
                }
            ],
            "Queen",
            "rg-unknown-artist",
            id="artist_filter_lets_unknown_artist_pass",
        ),
    ],
)
async def test_consensus_writes_release_group(
    *,
    album_name: str,
    track_provider_instances: list[str],
    extras: list[dict[str, Any]],
    track_artist: str | None,
    expected_rg_id: str,
) -> None:
    """Each consensus path that produces a winner writes the RG to the album row."""
    provider = _make_provider()
    album = _make_library_album(name=album_name)
    album_tracks = [
        _make_album_tracks(1, provider_instance=inst)[0] for inst in track_provider_instances
    ]
    _wire_album_for_consensus(provider, album=album, album_tracks=album_tracks, extras=extras)
    if track_artist is not None:
        _wire_track_for_mb_lookup(provider, track_name="any", artist_name=track_artist)

    await provider._maybe_set_album_release_group(_make_streamdetails())

    cast("AsyncMock", provider.mass.music.albums.set_release_group).assert_awaited_once_with(
        42, expected_rg_id
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("album_name", "album_kwargs", "track_provider_instances", "extras"),
    [
        # Album already has a release-group — idempotent skip before tally.
        pytest.param(
            "Silver Thunderbird",
            {"existing_rg": "rg-pre-existing"},
            ["filesystem_local_test"] * 6,
            [{"release_groups": [_rg("rg-st")]}] * 6,
            id="album_already_has_releasegroup",
        ),
        # Below 50% quorum — 4 of 12 voted.
        pytest.param(
            "Silver Thunderbird",
            {},
            ["filesystem_local_test"] * 12,
            [{"release_groups": [_rg("rg-st")]}] * 4,
            id="below_50pct_quorum",
        ),
        # Top coverage below required — 8 voters split 2/2/2/2 across distinct RGs.
        pytest.param(
            "Silver Thunderbird",
            {},
            ["filesystem_local_test"] * 8,
            [{"release_groups": [_rg(f"rg-{i // 2}", title=f"Title {i // 2}")]} for i in range(8)],
            id="top_coverage_below_required",
        ),
        # No survivor title matches the album — voting tracks share RGs, all wrong names.
        pytest.param(
            "Silver Thunderbird",
            {},
            ["filesystem_local_test"] * 6,
            [
                {
                    "release_groups": [
                        _rg("rg-here-now", title="Here & Now"),
                        _rg("rg-box", title="Box Set"),
                    ]
                }
            ]
            * 6,
            id="no_survivor_title_matches",
        ),
        # User tag is more specific than MB title — asymmetric substring rejects.
        pytest.param(
            "Greatest Hits: 40 Trips Around The Sun",
            {},
            ["filesystem_local_test"],
            [{"release_groups": [_rg("rg-generic", title="Greatest Hits")]}],
            id="user_longer_substring_rejected",
        ),
        # Album has zero library tracks served by this provider.
        pytest.param(
            "Silver Thunderbird",
            {},
            ["some_other_provider"] * 3,
            [],
            id="no_tracks_served_by_this_provider",
        ),
    ],
)
async def test_consensus_abstains(
    *,
    album_name: str,
    album_kwargs: dict[str, Any],
    track_provider_instances: list[str],
    extras: list[dict[str, Any]],
) -> None:
    """Each guard refuses to write the release-group for the right reason."""
    provider = _make_provider()
    album = _make_library_album(name=album_name, **album_kwargs)
    album_tracks = [
        _make_album_tracks(1, provider_instance=inst)[0] for inst in track_provider_instances
    ]
    _wire_album_for_consensus(provider, album=album, album_tracks=album_tracks, extras=extras)

    await provider._maybe_set_album_release_group(_make_streamdetails())

    cast("AsyncMock", provider.mass.music.albums.set_release_group).assert_not_awaited()


def _wire_track_for_mb_lookup(
    provider: AcoustidLookupProvider, *, track_name: str, artist_name: str
) -> None:
    """Give the library track stub a name and a single named artist."""
    library_track = MagicMock()
    library_track.name = track_name
    library_track.album = MagicMock(item_id="42")
    library_track.artists = [MagicMock(name=artist_name)]
    library_track.artists[0].name = artist_name
    cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
        return_value=library_track
    )


def _install_mb_search(
    provider: AcoustidLookupProvider,
    *,
    rg_id: str | None,
    rg_title: str | None,
) -> MagicMock:
    """Wire mass.metadata.musicbrainz to a mock with a fake search()."""
    mb_provider = MagicMock()
    if rg_id is None:
        mb_provider.search = AsyncMock(return_value=None)
    else:
        rg = MagicMock(id=rg_id, title=rg_title)
        artist = MagicMock()
        recording = MagicMock()
        mb_provider.search = AsyncMock(return_value=(artist, rg, recording))
    cast("MagicMock", provider.mass).metadata.musicbrainz = mb_provider
    return mb_provider


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "album_name",
        "track_name",
        "artist_name",
        "extras",
        "mb_result",
        "expected_mb_kwargs",
        "expected_rg",
    ),
    [
        # Consensus has nothing to vote on; MB.search supplies the RG.
        pytest.param(
            "Alive and Kicking",
            "Alive and Kicking",
            "Simple Minds",
            [{"release_groups": [_rg("rg-unrelated", title="Some Compilation")]}],
            ("rg-mb-fallback", "Alive and Kicking"),
            {
                "artistname": "Simple Minds",
                "albumname": "Alive and Kicking",
                "trackname": "Alive and Kicking",
            },
            "rg-mb-fallback",
            id="consensus_abstains_mb_writes_rg",
        ),
        # Hyphen / colon / parens in the album name are flattened before the
        # MB query so Lucene's phrase match lines up with MB's stored variant.
        pytest.param(
            "My Love - Ultimate Essential Collection",
            "Beauty and the Beast",
            "Céline Dion",
            [{"release_groups": [_rg("rg-unrelated", title="Some Compilation")]}],
            ("rg-mylove", "My Love: Ultimate Essential Collection"),
            {
                "artistname": "Céline Dion",
                "albumname": "My Love Ultimate Essential Collection",
                "trackname": "Beauty and the Beast",
            },
            "rg-mylove",
            id="separators_flattened_for_lucene",
        ),
        # Consensus has already supplied the right RG; MB.search must not run.
        pytest.param(
            "Silver Thunderbird",
            "Whatever",
            "Mary Chapin Carpenter",
            [{"release_groups": [_rg("rg-st")]}, {"release_groups": [_rg("rg-st")]}],
            ("rg-decoy", "Decoy"),
            None,
            "rg-st",
            id="consensus_succeeds_mb_skipped",
        ),
        # MB.search returns an RG whose title doesn't match; refuse the write.
        pytest.param(
            "Alive and Kicking",
            "Alive and Kicking",
            "Simple Minds",
            [{"release_groups": [_rg("rg-unrelated", title="Some Compilation")]}],
            ("rg-wrong", "Something Entirely Different"),
            {
                "artistname": "Simple Minds",
                "albumname": "Alive and Kicking",
                "trackname": "Alive and Kicking",
            },
            None,
            id="mb_returns_wrong_title_refused",
        ),
        # No artist on the library track; MB query is skipped cleanly.
        pytest.param(
            "Alive and Kicking",
            "Alive and Kicking",
            None,
            [{"release_groups": [_rg("rg-unrelated", title="Some Compilation")]}],
            ("rg-decoy", "Decoy"),
            None,
            None,
            id="no_artist_mb_skipped",
        ),
    ],
)
async def test_mb_fallback(
    *,
    album_name: str,
    track_name: str,
    artist_name: str | None,
    extras: list[dict[str, Any]],
    mb_result: tuple[str, str],
    expected_mb_kwargs: dict[str, str] | None,
    expected_rg: str | None,
) -> None:
    """MB.search runs only when consensus abstains and only writes a title-matching RG."""
    provider = _make_provider()
    album = _make_library_album(name=album_name)
    album_tracks = _make_album_tracks(len(extras))
    _wire_album_for_consensus(provider, album=album, album_tracks=album_tracks, extras=extras)
    if artist_name is not None:
        _wire_track_for_mb_lookup(provider, track_name=track_name, artist_name=artist_name)
    else:
        # Library track stub with empty artists — drives the "no artist" skip path.
        library_track = MagicMock()
        library_track.name = track_name
        library_track.album = MagicMock(item_id="42")
        library_track.artists = []
        cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
            return_value=library_track
        )
    mb = _install_mb_search(provider, rg_id=mb_result[0], rg_title=mb_result[1])

    await provider._maybe_set_album_release_group(_make_streamdetails())

    if expected_mb_kwargs is None:
        cast("AsyncMock", mb.search).assert_not_awaited()
    else:
        cast("AsyncMock", mb.search).assert_awaited_once_with(**expected_mb_kwargs)
    rg_writer = cast("AsyncMock", provider.mass.music.albums.set_release_group)
    if expected_rg is None:
        rg_writer.assert_not_awaited()
    else:
        rg_writer.assert_awaited_once_with(42, expected_rg)


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def test_parse_response_aggregates_release_groups() -> None:
    """release_groups is the deduped union across recordings, filtered by min_score."""
    payload = {
        "status": "ok",
        "results": [
            {
                "id": "acoustid-high",
                "score": 0.9,
                "recordings": [
                    {
                        "id": "rec-a",
                        "title": "Song",
                        "releasegroups": [
                            {"id": "rg-shared", "title": "Album", "type": "Album"},
                            {"id": "rg-a-only", "title": "Sampler", "type": "Compilation"},
                            # duplicate of rg-shared must be deduped
                            {"id": "rg-shared", "title": "Album", "type": "Album"},
                        ],
                    },
                    {
                        "id": "rec-b",
                        "releasegroups": [
                            {"id": "rg-shared", "title": "Album", "type": "Album"},
                            {"id": "rg-b-only", "title": "Reissue", "type": "Album"},
                        ],
                    },
                ],
            },
            {
                "id": "acoustid-low",
                "score": 0.3,
                "recordings": [
                    {
                        "id": "rec-low",
                        "title": "Song",
                        "releasegroups": [
                            {"id": "rg-low-score", "title": "Other", "type": "Album"}
                        ],
                    }
                ],
            },
        ],
    }
    _score, _acoustid, _recording, _candidates, _matched, release_groups = _parse_response(
        payload, min_score=0.5
    )
    assert {rg["id"] for rg in release_groups} == {"rg-shared", "rg-a-only", "rg-b-only"}


@pytest.mark.parametrize(
    (
        "expected_track_title",
        "expected_album_title",
        "payload",
        "expected_mbid",
        "expected_acoustid",
    ),
    [
        # No track title supplied — filter is a no-op, score picks the winner.
        pytest.param(
            None,
            None,
            {
                "status": "ok",
                "results": [
                    {
                        "id": "acoustid-x",
                        "score": 0.9,
                        "recordings": [
                            {"id": "rec-x", "title": "Anything", "releases": [{"id": "r"}]}
                        ],
                    }
                ],
            },
            "rec-x",
            "acoustid-x",
            id="no_hint_falls_back_to_score",
        ),
        # Hint matches one recording — that recording wins.
        pytest.param(
            "Ventura Highway",
            None,
            {
                "status": "ok",
                "results": [
                    {
                        "id": "acoustid-x",
                        "score": 0.95,
                        "recordings": [
                            {"id": "rec-match", "title": "Ventura Highway"},
                            {"id": "rec-other", "title": "Other"},
                        ],
                    }
                ],
            },
            "rec-match",
            "acoustid-x",
            id="match_picks_correct_recording",
        ),
        # No recording matches the hint anywhere — refuse the match.
        pytest.param(
            "Ventura Highway",
            None,
            {
                "status": "ok",
                "results": [
                    {
                        "id": "acoustid-x",
                        "score": 0.97,
                        "recordings": [{"id": "rec-wrong", "title": "Trouble"}],
                    }
                ],
            },
            None,
            None,
            id="no_match_refuses",
        ),
        # Lower-score result whose recording title matches must beat higher-score non-match.
        pytest.param(
            "Ventura Highway",
            None,
            {
                "status": "ok",
                "results": [
                    {
                        "id": "acoustid-high",
                        "score": 0.99,
                        "recordings": [{"id": "rec-wrong", "title": "Trouble"}],
                    },
                    {
                        "id": "acoustid-low",
                        "score": 0.85,
                        "recordings": [{"id": "rec-right", "title": "Ventura Highway"}],
                    },
                ],
            },
            "rec-right",
            "acoustid-low",
            id="prefers_title_match_over_score",
        ),
        # MB has the canonical title; user has a medley/prefix that contains it.
        pytest.param(
            "Water Song / Janie's Got a Gun",
            None,
            {
                "status": "ok",
                "results": [
                    {
                        "id": "acoustid-x",
                        "score": 0.95,
                        "recordings": [{"id": "rec-jgg", "title": "Janie's Got a Gun"}],
                    }
                ],
            },
            "rec-jgg",
            "acoustid-x",
            id="substring_fallback_matches_subtitle",
        ),
        # Single-word title must not match a longer phrase containing it (trivial-collision guard).
        pytest.param(
            "Trouble",
            None,
            {
                "status": "ok",
                "results": [
                    {
                        "id": "acoustid-x",
                        "score": 0.97,
                        "recordings": [{"id": "rec-im-in-trouble", "title": "I'm In Trouble"}],
                    }
                ],
            },
            None,
            None,
            id="substring_fallback_rejects_single_word",
        ),
        # Two results both title-match the track; the album hint picks the right release.
        pytest.param(
            "Ventura Highway",
            "History: America's Greatest Hits",
            {
                "status": "ok",
                "results": [
                    {
                        "id": "acoustid-5.1mix",
                        "score": 0.99,
                        "recordings": [
                            {
                                "id": "rec-homecoming",
                                "title": "Ventura Highway",
                                "releases": [{"id": "rel-h", "title": "Homecoming"}],
                            }
                        ],
                    },
                    {
                        "id": "acoustid-history",
                        "score": 0.85,
                        "recordings": [
                            {
                                "id": "rec-history",
                                "title": "Ventura Highway",
                                "releases": [
                                    {"id": "rel-hist", "title": "History: America's Greatest Hits"}
                                ],
                            }
                        ],
                    },
                ],
            },
            "rec-history",
            "acoustid-history",
            id="prefers_album_match_when_track_matches_tie",
        ),
        # Remaster suffix stripping — user tag and MB title differ only by a
        # version qualifier; pre-normalise strip should make them match.
        *(
            pytest.param(
                user_title,
                None,
                {
                    "status": "ok",
                    "results": [
                        {
                            "id": "acoustid-x",
                            "score": 0.99,
                            "recordings": [{"id": "rec-africa", "title": mb_title}],
                        }
                    ],
                },
                "rec-africa",
                "acoustid-x",
                id=f"remaster_strip_{case_id}",
            )
            for case_id, user_title, mb_title in (
                ("user_year_paren", "Africa (2016 Remaster)", "Africa"),
                ("mb_year_paren", "Africa", "Africa (2018 Remaster)"),
                ("user_remastered_year", "Africa (Remastered 2011)", "Africa"),
                ("user_hyphen", "Africa - Remastered", "Africa"),
                ("user_hyphen_year", "Africa - 2018 Remaster", "Africa"),
                ("both_variants", "Africa (Remaster)", "Africa (2018 Remaster)"),
                ("ampersand_user_word", "Alive And Kicking", "Alive & Kicking"),
                ("ampersand_user_amp", "Alive & Kicking", "Alive And Kicking"),
            )
        ),
        # Tiered album match: when one recording's release exactly matches the
        # user's specific album and another only substring-matches a generic
        # release, the exact match wins despite a lower fingerprint score.
        pytest.param(
            "Africa",
            "Greatest Hits: 40 Trips Around The Sun",
            {
                "status": "ok",
                "results": [
                    {
                        "id": "acoustid-substring",
                        "score": 0.99,
                        "recordings": [
                            {
                                "id": "rec-substring",
                                "title": "Africa",
                                "releases": [{"id": "rel-gh", "title": "Greatest Hits"}],
                            }
                        ],
                    },
                    {
                        "id": "acoustid-exact",
                        "score": 0.85,
                        "recordings": [
                            {
                                "id": "rec-exact",
                                "title": "Africa",
                                "releases": [
                                    {
                                        "id": "rel-40trips",
                                        "title": "Greatest Hits: 40 Trips Around The Sun",
                                    }
                                ],
                            }
                        ],
                    },
                ],
            },
            "rec-exact",
            "acoustid-exact",
            id="exact_album_match_beats_substring",
        ),
        # Title and album tie after version stripping; the recording most
        # submissions link to this audio beats the studio one on more releases.
        pytest.param(
            "Angel In The Snow",
            "Memorial Beach",
            {
                "status": "ok",
                "results": [
                    {
                        "id": "acoustid-angel",
                        "score": 0.98,
                        "recordings": [
                            {
                                "id": "rec-studio",
                                "title": "Angel in the Snow",
                                "sources": 1,
                                "releases": [
                                    {"id": f"rel-studio-{i}", "title": "Memorial Beach"}
                                    for i in range(16)
                                ],
                            },
                            {
                                "id": "rec-acoustic",
                                "title": "Angel in the Snow (acoustic instrumental)",
                                "sources": 40,
                                "releases": [
                                    {"id": f"rel-acoustic-{i}", "title": "Memorial Beach"}
                                    for i in range(2)
                                ],
                            },
                        ],
                    }
                ],
            },
            "rec-acoustic",
            "acoustid-angel",
            id="most_submissions_beats_most_releases",
        ),
    ],
)
def test_parse_response_track_name_behaviour(
    *,
    expected_track_title: str | None,
    expected_album_title: str | None,
    payload: dict[str, Any],
    expected_mbid: str | None,
    expected_acoustid: str | None,
) -> None:
    """expected_track_title is a hard filter; expected_album_title disambiguates ties."""
    _score, acoustid, recording, _candidates, _matched, _rgs = _parse_response(
        payload,
        expected_track_title=expected_track_title,
        expected_album_title=expected_album_title,
    )
    assert (recording["id"] if recording else None) == expected_mbid
    assert acoustid == expected_acoustid


# ---------------------------------------------------------------------------
# AcoustID keys
# ---------------------------------------------------------------------------


def _install_http_response(
    provider: AcoustidLookupProvider, status: int, payload: dict[str, Any]
) -> MagicMock:
    """Make the provider's HTTP session answer every GET with the given status and JSON."""
    response = MagicMock()
    response.status = status
    response.headers = {}
    response.json = AsyncMock(return_value=payload)
    request = MagicMock()
    request.__aenter__ = AsyncMock(return_value=response)
    request.__aexit__ = AsyncMock(return_value=False)
    get = MagicMock(return_value=request)
    cast("MagicMock", provider.mass.http_session).get = get
    return get


async def _unwrapped_lookup(provider: AcoustidLookupProvider) -> dict[str, Any] | None:
    """Call _lookup without its cache and throttling wrappers."""
    lookup = inspect.unwrap(AcoustidLookupProvider._lookup)
    return cast("dict[str, Any] | None", await lookup(provider, "FINGERPRINT", 180))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_key", "expected_user"),
    [
        pytest.param("USERKEY", "USERKEY", id="user_key_set"),
        pytest.param(None, None, id="no_user_key"),
    ],
)
async def test_lookup_sends_the_keys_as_headers(
    monkeypatch: pytest.MonkeyPatch, *, user_key: str | None, expected_user: str | None
) -> None:
    """The application key and the user's key go in headers, never in the request URL."""
    monkeypatch.setattr(
        "music_assistant.providers.acoustid_lookup.provider.app_var", lambda _key: "APPKEY"
    )
    provider = _make_provider(user_key=user_key)
    get = _install_http_response(provider, 200, {"status": "ok", "results": []})

    await _unwrapped_lookup(provider)

    headers = get.call_args.kwargs["headers"]
    assert headers["Acoustid-App-Key"] == "APPKEY"
    assert headers.get("Acoustid-User-Key") == expected_user
    params = get.call_args.kwargs["params"]
    assert "client" not in params
    assert "user" not in params


@pytest.mark.asyncio
async def test_lookup_asks_for_the_submission_counts() -> None:
    """The lookup asks AcoustID for each recording's submission count."""
    provider = _make_provider()
    get = _install_http_response(provider, 200, {"status": "ok", "results": []})

    await _unwrapped_lookup(provider)

    assert "sources" in get.call_args.kwargs["params"]["meta"].split(" ")


@pytest.mark.parametrize(
    ("user_key", "error", "expected_key"),
    [
        pytest.param(
            None,
            {"code": 21, "message": 'missing required parameter "user"'},
            "user_key_missing",
            id="user_key_required",
        ),
        pytest.param(
            None,
            {"code": 6, "message": "invalid user API key"},
            "user_key_missing",
            id="invalid_user_key_without_one",
        ),
        pytest.param(
            "USERKEY",
            {"code": 6, "message": "invalid user API key"},
            "user_key_missing",
            id="user_key_refused",
        ),
        pytest.param(
            "USERKEY", {"code": 4, "message": "invalid API key"}, "app_key_refused", id="app_key"
        ),
        pytest.param(
            None,
            {"code": 2, "message": 'missing required parameter "user"'},
            None,
            id="missing_parameter",
        ),
        pytest.param("USERKEY", {"code": 3, "message": "invalid fingerprint"}, None, id="other"),
    ],
)
async def test_refused_keys_unload_the_provider(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user_key: str | None,
    error: dict[str, Any],
    expected_key: str | None,
) -> None:
    """A refused key unloads the provider with the reason, any other error does not."""
    monkeypatch.setattr(
        "music_assistant.providers.acoustid_lookup.provider.app_var", lambda _key: "APPKEY"
    )
    provider = _make_provider(user_key=user_key)
    _install_fake_chromaprint(monkeypatch, _FakeFingerprinter())
    track = MagicMock(mbid=None)
    track.get_external_id.return_value = None
    cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
        return_value=track
    )
    assert await provider.start_analysis(
        "session-before", _make_streamdetails(), _make_audio_format()
    )
    _install_http_response(provider, 400, {"status": "error", "error": error})
    unload = MagicMock()
    monkeypatch.setattr(provider, "unload_with_error", unload)

    # a second refusal, of a lookup that was already under way, does not unload again
    assert await _unwrapped_lookup(provider) is None
    assert await _unwrapped_lookup(provider) is None

    if expected_key is None:
        unload.assert_not_called()
        return
    unload.assert_called_once()
    reason = unload.call_args.args[0]
    assert reason.translation_key == expected_key
    assert reason.translation_owner == "provider.acoustid_lookup"
    # only a user key problem is one the user can fix through Reconfigure
    assert isinstance(reason, LoginFailed) is expected_key.startswith("user_key")
    accepted = await provider.start_analysis("session", _make_streamdetails(), _make_audio_format())
    assert accepted is False


@pytest.mark.asyncio
async def test_lookup_without_a_user_key_keeps_the_provider_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While AcoustID answers lookups without a user key, nothing unloads."""
    monkeypatch.setattr(
        "music_assistant.providers.acoustid_lookup.provider.app_var", lambda _key: "APPKEY"
    )
    provider = _make_provider(user_key=None)
    _install_http_response(provider, 200, {"status": "ok", "results": []})
    unload = MagicMock()
    monkeypatch.setattr(provider, "unload_with_error", unload)

    assert await _unwrapped_lookup(provider) == {"status": "ok", "results": []}

    unload.assert_not_called()
    assert provider._keys_refused is False


@pytest.mark.asyncio
async def test_lookup_keeps_the_user_key_out_of_the_cache_key() -> None:
    """The cached lookup is stored under the fingerprint only, not under the user key."""
    provider = _make_provider(user_key="USERKEY")
    get_with_freshness = AsyncMock(return_value=({"status": "ok"}, True, True))
    cast("MagicMock", provider.mass.cache).get_with_freshness = get_with_freshness

    assert await provider._lookup("FINGERPRINT", 180) == {"status": "ok"}

    assert "USERKEY" not in str(get_with_freshness.call_args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user_key", "expected_hidden"),
    [pytest.param("USERKEY", True, id="key_set"), pytest.param(None, False, id="no_key")],
)
async def test_user_key_note_shows_only_without_a_user_key(
    *, user_key: str | None, expected_hidden: bool
) -> None:
    """The settings page asks to connect to AcoustID only while no user key is set."""
    provider = _make_provider(user_key=user_key)

    entries = {entry.key: entry for entry in await provider.get_config_entries()}

    assert entries[CONF_USER_KEY_NOTE].hidden is expected_hidden


# ---------------------------------------------------------------------------
# Tracks without title and artist, named by their sound
# ---------------------------------------------------------------------------


def _recording(
    rec_id: str,
    title: str = "Bohemian Rhapsody",
    *,
    artists: list[dict[str, str]] | None = None,
    duration: float | None = 355.0,
    sources: int = 12,
    releases: int = 1,
) -> dict[str, Any]:
    """Build a recording of an AcoustID result; leave ``duration`` None for a missing length."""
    recording: dict[str, Any] = {
        "id": rec_id,
        "title": title,
        "artists": [{"id": "artist-queen", "name": "Queen"}] if artists is None else artists,
        "sources": sources,
        "releases": [{"id": f"{rec_id}-rel-{index}"} for index in range(releases)],
        "releasegroups": [{"id": f"{rec_id}-rg", "title": "A Night at the Opera", "type": "Album"}],
    }
    if duration is not None:
        recording["duration"] = duration
    return recording


def _response(*results: tuple[float, list[dict[str, Any]]]) -> dict[str, Any]:
    """Build an AcoustID lookup answer of results given as (score, recordings)."""
    return {
        "status": "ok",
        "results": [
            {"id": f"acoustid-{index}", "score": score, "recordings": recordings}
            for index, (score, recordings) in enumerate(results)
        ],
    }


def _install_unnamed_track(provider: AcoustidLookupProvider, title: str = "track 0042") -> None:
    """Make the library lookup return a track named by its file only: no artist but [unknown]."""
    track = MagicMock(mbid=None)
    track.name = title
    track.album = None
    track.artists = [MagicMock()]
    track.artists[0].name = "[unknown]"
    track.get_external_id.return_value = None
    cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id = AsyncMock(
        return_value=track
    )


def _install_file_tags(monkeypatch: pytest.MonkeyPatch, **tags: str) -> AsyncMock:
    """Make the tag reader return a file holding the given tags; return the reader."""
    reader = AsyncMock(return_value=MagicMock(tags=tags))
    monkeypatch.setattr(
        "music_assistant.providers.acoustid_lookup.provider.async_parse_tags", reader
    )
    return reader


@pytest.mark.parametrize(
    ("response", "expected_mbid"),
    [
        pytest.param(
            _response((0.95, [_recording("rec-a", sources=3), _recording("rec-b", sources=9)])),
            "rec-b",
            id="agreeing_recordings_pick_the_best_backed",
        ),
        pytest.param(
            _response(
                (0.95, [_recording("rec-a", sources=3)]),
                (0.92, [_recording("rec-b", "Bohemian Rhapsody (Remastered 2011)", sources=4)]),
            ),
            "rec-b",
            id="a_version_is_the_same_title",
        ),
        pytest.param(
            _response(
                (
                    0.95,
                    [
                        _recording("rec-a", sources=3, releases=1),
                        _recording("rec-b", sources=3, releases=8),
                    ],
                )
            ),
            "rec-b",
            id="richness_breaks_a_tie_of_sources",
        ),
        pytest.param(
            _response((0.95, [_recording("rec-a", sources=1)])),
            None,
            id="a_single_submission_does_not_count",
        ),
        pytest.param(
            # the wrong link is the one most submissions back, but it has no length to confirm
            _response(
                (
                    0.95,
                    [
                        _recording(
                            "rec-wrong", "Another One Bites the Dust", duration=None, sources=40
                        ),
                        _recording("rec-right", sources=2),
                    ],
                )
            ),
            "rec-right",
            id="a_recording_without_length_does_not_count",
        ),
        pytest.param(
            _response(
                (
                    0.95,
                    [
                        _recording(
                            "rec-wrong", "Another One Bites the Dust", duration=215.0, sources=40
                        ),
                        _recording("rec-right", sources=2),
                    ],
                )
            ),
            "rec-right",
            id="a_recording_of_another_length_does_not_count",
        ),
        pytest.param(
            _response((0.95, [_recording("rec-a", duration=363.0)])),
            "rec-a",
            id="eight_seconds_off_still_fits",
        ),
        pytest.param(
            _response(
                (0.95, [_recording("rec-a", sources=12)]),
                (0.90, [_recording("rec-b", "Another One Bites the Dust", sources=3)]),
            ),
            None,
            id="titles_disagree",
        ),
        pytest.param(
            _response(
                (
                    0.95,
                    [
                        _recording("rec-a", sources=12),
                        _recording(
                            "rec-b", artists=[{"id": "artist-cover", "name": "A Cover Band"}]
                        ),
                    ],
                )
            ),
            None,
            id="artist_credits_disagree",
        ),
        pytest.param(
            _response(
                (0.95, [_recording("rec-a", sources=12)]),
                (0.50, [_recording("rec-b", "Another One Bites the Dust", sources=30)]),
            ),
            "rec-a",
            id="a_result_below_the_minimum_score_does_not_count",
        ),
        pytest.param(
            _response((0.50, [_recording("rec-a", sources=30)])),
            None,
            id="only_results_below_the_minimum_score",
        ),
        pytest.param(
            _response((0.95, [_recording("rec-a", artists=[])])),
            None,
            id="a_recording_without_artists_does_not_count",
        ),
        pytest.param(
            _response((0.95, [_recording("rec-a", "")])),
            None,
            id="a_recording_without_title_does_not_count",
        ),
    ],
)
def test_pick_recording_by_sound(response: dict[str, Any], expected_mbid: str | None) -> None:
    """A track without title and artist is only named when the counted recordings agree."""
    picked = _pick_recording_by_sound(response, track_duration=355, min_score=0.85)

    assert (picked[2]["id"] if picked else None) == expected_mbid


def test_pick_recording_by_sound_needs_a_track_duration() -> None:
    """Without the duration of the track no recording length can confirm it."""
    assert _pick_recording_by_sound(_response((0.95, [_recording("rec-a")])), 0, 0.85) is None


async def _finalize_with(
    monkeypatch: pytest.MonkeyPatch,
    provider: AcoustidLookupProvider,
    response: dict[str, Any],
    duration: int = 355,
) -> AudioAnalysisData | None:
    """Run a session for the provider's library track with the given lookup answer."""
    _install_fake_chromaprint(monkeypatch, _FakeFingerprinter())
    streamdetails = _make_streamdetails(duration=duration)
    assert await provider._start_analysis("session", streamdetails, _make_audio_format())
    provider._sessions["session"] = AnalysisSessionData(
        streamdetails=streamdetails, audio_format=_make_audio_format()
    )
    provider._data["session"].pcm_seconds_fed = 30.0
    _install_lookup_response(monkeypatch, response)
    return await provider._finalize("session")


# today's title filter refuses this answer: no recording is titled like the file
UNNAMED_RESPONSE = _response(
    (
        0.95,
        [
            _recording(
                "rec-queen",
                artists=[
                    {"id": "artist-queen", "name": "Queen"},
                    {"id": "artist-bowie", "name": "David Bowie"},
                ],
            )
        ],
    )
)


@pytest.mark.asyncio
async def test_finalize_names_an_unnamed_track_by_its_sound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track without title and artist is matched by its sound, with the recording's names."""
    provider = _make_provider()
    _install_unnamed_track(provider)
    _install_file_tags(monkeypatch)

    result = await _finalize_with(monkeypatch, provider, UNNAMED_RESPONSE)

    assert result is not None
    assert result.extra_data is not None
    assert result.extra_data["mbid"] == "rec-queen"
    assert result.extra_data["acoustid"] == "acoustid-0"
    assert result.extra_data["title"] == "Bohemian Rhapsody"
    assert result.extra_data["artists"] == [
        {"name": "Queen", "mbid": "artist-queen"},
        {"name": "David Bowie", "mbid": "artist-bowie"},
    ]
    assert [rg["id"] for rg in result.extra_data["release_groups"]] == ["rec-queen-rg"]


@pytest.mark.asyncio
async def test_finalize_keeps_the_title_filter_for_a_named_track(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track with an artist of its own keeps the title filter; its no-match is not marked."""
    provider = _make_provider()
    _install_unidentified_track(provider)
    cast(
        "MagicMock", provider.mass.music.tracks
    ).get_library_item_by_prov_id.return_value.name = "Some Other Song"

    assert await _finalize_with(monkeypatch, provider, UNNAMED_RESPONSE) is None

    set_aa = cast("AsyncMock", provider.mass.streams.audio_analysis.set_audio_analysis)
    assert set_aa.await_args is not None
    assert set_aa.await_args.kwargs["analysis_version"] == NO_MATCH_ANALYSIS_VERSION
    assert NO_MATCH_TRIED_BY_SOUND_KEY not in set_aa.await_args.kwargs["analysis"].extra_data


@pytest.mark.asyncio
async def test_finalize_keeps_the_title_filter_for_a_title_tag_without_artist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A track without artist whose file holds a title tag is not named by its sound."""
    provider = _make_provider()
    _install_unnamed_track(provider, title="Intro")
    _install_file_tags(monkeypatch, title="Intro")

    assert await _finalize_with(monkeypatch, provider, UNNAMED_RESPONSE) is None

    set_aa = cast("AsyncMock", provider.mass.streams.audio_analysis.set_audio_analysis)
    assert set_aa.await_args is not None
    assert NO_MATCH_TRIED_BY_SOUND_KEY not in set_aa.await_args.kwargs["analysis"].extra_data


@pytest.mark.asyncio
async def test_finalize_marks_the_no_match_of_an_unnamed_track(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unnamed track no recording can name is a no-match marked as tried by its sound."""
    provider = _make_provider()
    _install_unnamed_track(provider)
    _install_file_tags(monkeypatch)
    response = _response((0.95, [_recording("rec-queen", sources=1)]))

    assert await _finalize_with(monkeypatch, provider, response) is None

    set_aa = cast("AsyncMock", provider.mass.streams.audio_analysis.set_audio_analysis)
    assert set_aa.await_args is not None
    assert set_aa.await_args.kwargs["analysis_version"] == NO_MATCH_ANALYSIS_VERSION
    assert set_aa.await_args.kwargs["analysis"].extra_data[NO_MATCH_TRIED_BY_SOUND_KEY] is True


@pytest.mark.asyncio
async def test_finalize_keeps_the_title_match_of_an_unnamed_track(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unnamed track whose title matches a recording takes that one, as any other track."""
    provider = _make_provider()
    _install_unnamed_track(provider, title="Bohemian Rhapsody")
    _install_file_tags(monkeypatch)
    response = _response(
        (
            0.95,
            [
                _recording("rec-title", sources=1),
                _recording("rec-other", "Another One Bites the Dust", sources=30),
            ],
        )
    )

    result = await _finalize_with(monkeypatch, provider, response)

    assert result is not None
    assert result.extra_data is not None
    assert result.extra_data["mbid"] == "rec-title"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("artist", "title_tag", "marked", "expected", "tags_read"),
    [
        pytest.param(
            False, False, False, True, True, id="unnamed_tried_again_after_an_earlier_no_match"
        ),
        pytest.param(
            False, False, True, False, False, id="unnamed_waits_after_its_marked_no_match"
        ),
        pytest.param(
            False, True, False, False, True, id="title_tag_waits_after_an_earlier_no_match"
        ),
        pytest.param(True, False, False, False, False, id="named_waits_after_an_earlier_no_match"),
    ],
)
async def test_no_match_cooldown_of_an_unnamed_track(
    monkeypatch: pytest.MonkeyPatch,
    *,
    artist: bool,
    title_tag: bool,
    marked: bool,
    expected: bool,
    tags_read: bool,
) -> None:
    """
    An unnamed track with a no-match from before it could be named by sound is tried again.

    The tags of the file are only read when they decide.
    """
    provider = _make_provider()
    if artist:
        _install_unidentified_track(provider)
    else:
        _install_unnamed_track(provider)
    reader = _install_file_tags(monkeypatch, **({"title": "Intro"} if title_tag else {}))
    extra_data: dict[str, Any] = {"retry_after": int(utc_timestamp()) + 3600}
    if marked:
        extra_data[NO_MATCH_TRIED_BY_SOUND_KEY] = True
    cast("MagicMock", provider.mass.streams.audio_analysis).get_audio_analysis = AsyncMock(
        return_value=AudioAnalysisData(extra_data=extra_data)
    )
    _install_fake_chromaprint(monkeypatch, _FakeFingerprinter())

    accepted = await provider.start_analysis("session", _make_streamdetails(), _make_audio_format())

    assert accepted is expected
    assert reader.await_count == int(tags_read)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stream_type", "path", "readable"),
    [
        pytest.param(StreamType.HTTP, "https://example.com/track.flac", True, id="not_a_file"),
        pytest.param(StreamType.LOCAL_FILE, None, True, id="no_path"),
        pytest.param(StreamType.LOCAL_FILE, "/music/track.flac", False, id="unreadable"),
    ],
)
async def test_a_track_that_cannot_be_read_counts_as_holding_a_title_tag(
    monkeypatch: pytest.MonkeyPatch, *, stream_type: StreamType, path: str | None, readable: bool
) -> None:
    """Only a local file that can be read is known to have no title tag."""
    provider = _make_provider()
    reader = _install_file_tags(monkeypatch)
    if not readable:
        reader.side_effect = InvalidDataError("unreadable")

    assert await provider._has_title_tag(_make_streamdetails(stream_type=stream_type, path=path))
    assert reader.await_count == int(not readable)


@pytest.mark.asyncio
async def test_post_analysis_tells_the_source_what_the_track_was_identified_as(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source provider learns the recording, its names and ids, by its instance id."""
    monkeypatch.setattr(AcoustidLookupProvider, "_maybe_set_album_release_group", AsyncMock())
    provider = _make_provider()
    source = MagicMock(spec=MusicProvider, write_access=False)
    source.on_track_identified = AsyncMock()
    provider.mass.get_provider = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda provider_id, **_kwargs: (
            source if provider_id == "filesystem_local_test" else None
        )
    )
    mb_provider = MagicMock()
    mb_provider.get_recording_details = AsyncMock(
        return_value=MagicMock(isrcs=["GBUM71029604"], artist_credit=[])
    )
    cast("MagicMock", provider.mass).metadata.musicbrainz = mb_provider

    await provider.post_analysis(
        _make_streamdetails(),
        AudioAnalysisData(
            extra_data={
                "mbid": "rec-queen",
                "acoustid": "acoustid-0",
                "title": "Bohemian Rhapsody",
                "artists": [{"name": "Queen", "mbid": "artist-queen"}],
            }
        ),
    )

    source.on_track_identified.assert_awaited_once_with(
        "track-1",
        TrackIdentification(
            mbid="rec-queen",
            title="Bohemian Rhapsody",
            artists=(IdentifiedArtist(name="Queen", mbid="artist-queen"),),
            acoustid="acoustid-0",
            isrcs=("GBUM71029604",),
        ),
    )


@pytest.mark.asyncio
async def test_the_nightly_scan_offers_a_track_with_a_no_match_again(tmp_path: Path) -> None:
    """A no-match row reads as out of date, so the scan offers its track to the provider."""
    library_db = DatabaseConnection(str(tmp_path / "library.db"))
    await library_db.setup()
    await library_db.execute(
        f"CREATE TABLE {DB_TABLE_PROVIDER_MAPPINGS}(item_id INTEGER, "
        "provider_item_id TEXT, provider_instance TEXT, provider_domain TEXT, media_type TEXT)"
    )
    await library_db.execute(
        f"CREATE TABLE {DB_TABLE_ARTISTS}(item_id INTEGER PRIMARY KEY, name TEXT)"
    )
    await library_db.execute(
        f"CREATE TABLE {DB_TABLE_TRACK_ARTISTS}(track_id INTEGER, artist_id INTEGER)"
    )
    await library_db.insert(
        DB_TABLE_PROVIDER_MAPPINGS,
        {
            "provider_item_id": "Downloads/track_0042.mp3",
            "provider_instance": "filesystem_local--x",
            "provider_domain": "filesystem_local",
            "media_type": "track",
        },
    )
    await library_db.commit()
    streams = MagicMock()
    streams.mass.music.database = library_db
    streams.mass.storage_path = str(tmp_path)
    streams.mass.providers = [MagicMock(domain="filesystem_local", available=True)]
    controller = AudioAnalysisController(streams)
    try:
        await controller.setup_database()
        await controller.database.insert(
            AA_TABLE_ANALYSIS,
            {
                "media_type": "track",
                "item_id": "Downloads/track_0042.mp3",
                "provider": "filesystem_local--x",
                "aa_provider_domain": "acoustid_lookup",
                "header": "{}",
                "payload": b"",
                "analysis_version": NO_MATCH_ANALYSIS_VERSION,
            },
        )
        await controller.database.commit()

        candidates = await controller._find_candidates_missing_analysis(
            {"acoustid_lookup": AcoustidLookupProvider.analysis_version}, limit=0
        )
    finally:
        await controller.close_database()
        await library_db.close()

    assert [candidate["item_id"] for candidate in candidates] == ["Downloads/track_0042.mp3"]


# ---------------------------------------------------------------------------
# Recordings without names, completed from MusicBrainz
# ---------------------------------------------------------------------------

# Kevin MacLeod - Monkeys Spinning Monkeys, as AcoustID answered it: an id and sources only
NAMELESS_ID = "5b7672f2-5e6a-42e1-ab42-b0d4bb6d8f94"
NAMELESS_DURATION = 125


def _nameless(rec_id: str = NAMELESS_ID, sources: int = 16) -> dict[str, Any]:
    """Build a recording of an AcoustID result that holds only its id and sources."""
    return {"id": rec_id, "sources": sources}


def _mb_recording(
    rec_id: str = NAMELESS_ID,
    title: str = "Monkeys Spinning Monkeys",
    length: int | None = 125000,
    artist_credit: list[dict[str, Any]] | None = None,
) -> MusicBrainzRecording:
    """Build the MusicBrainz details of a recording, from the raw answer of its API."""
    raw: dict[str, Any] = {
        "id": rec_id,
        "title": title,
        "length": length,
        "artist-credit": [
            {
                "name": "Kevin MacLeod",
                "joinphrase": "",
                "artist": {
                    "id": "artist-kevin",
                    "name": "Kevin MacLeod",
                    "sort-name": "MacLeod, Kevin",
                },
            }
        ]
        if artist_credit is None
        else artist_credit,
    }
    return MusicBrainzRecording.from_raw(raw)


def _install_musicbrainz(
    provider: AcoustidLookupProvider, *answers: MusicBrainzRecording | Exception
) -> AsyncMock:
    """Have MusicBrainz answer the details requests with the given answers; return the call."""
    details = AsyncMock(side_effect=list(answers) if answers else None)
    if not answers:
        details.side_effect = lambda rec_id: _mb_recording(rec_id)
    cast("MagicMock", provider.mass).metadata.musicbrainz = MagicMock(get_recording_details=details)
    return details


def _no_match_extra_data(provider: AcoustidLookupProvider) -> dict[str, Any] | None:
    """Return the extra data of the no-match the provider stored, None when it stored none."""
    set_aa = cast("AsyncMock", provider.mass.streams.audio_analysis.set_audio_analysis)
    if set_aa.await_args is None:
        return None
    assert set_aa.await_args.kwargs["analysis_version"] == NO_MATCH_ANALYSIS_VERSION
    extra_data: dict[str, Any] = set_aa.await_args.kwargs["analysis"].extra_data
    return extra_data


@pytest.mark.asyncio
async def test_an_unnamed_track_is_named_by_a_recording_completed_from_musicbrainz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recording without names is named from MusicBrainz, artists as credited."""
    provider = _make_provider()
    _install_unnamed_track(provider, title="track 0045")
    _install_file_tags(monkeypatch)
    details = _install_musicbrainz(
        provider,
        _mb_recording(
            artist_credit=[
                {
                    "name": "K. MacLeod",
                    "joinphrase": " & ",
                    "artist": {"id": "artist-kevin", "name": "Kevin MacLeod", "sort-name": "x"},
                },
                {
                    "name": "Friend",
                    "joinphrase": "",
                    "artist": {"id": "artist-friend", "name": "A Friend", "sort-name": "y"},
                },
            ]
        ),
    )

    result = await _finalize_with(
        monkeypatch, provider, _response((0.98, [_nameless()])), duration=NAMELESS_DURATION
    )

    assert result is not None
    assert result.extra_data is not None
    assert result.extra_data["mbid"] == NAMELESS_ID
    assert result.extra_data["acoustid"] == "acoustid-0"
    assert result.extra_data["title"] == "Monkeys Spinning Monkeys"
    assert result.extra_data["artists"] == [
        {"name": "K. MacLeod", "mbid": "artist-kevin"},
        {"name": "Friend", "mbid": "artist-friend"},
    ]
    assert result.extra_data["release_groups"] == []
    details.assert_awaited_once_with(NAMELESS_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(_mb_recording(length=200000), id="length_outside_the_tolerance"),
        pytest.param(_mb_recording(length=None), id="no_length"),
        pytest.param(InvalidDataError("unknown recording"), id="unknown_to_musicbrainz"),
    ],
)
async def test_a_completed_recording_that_cannot_confirm_the_track_names_nothing(
    monkeypatch: pytest.MonkeyPatch, answer: MusicBrainzRecording | Exception
) -> None:
    """A recording MusicBrainz cannot confirm the track with is no witness; a no-match is stored."""
    provider = _make_provider()
    _install_unnamed_track(provider, title="track 0045")
    _install_file_tags(monkeypatch)
    details = _install_musicbrainz(provider, answer)

    result = await _finalize_with(
        monkeypatch, provider, _response((0.98, [_nameless()])), duration=NAMELESS_DURATION
    )

    assert result is None
    details.assert_awaited_once_with(NAMELESS_ID)
    no_match = _no_match_extra_data(provider)
    assert no_match is not None
    assert no_match[NO_MATCH_TRIED_BY_SOUND_KEY] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(RetriesExhausted("Retries exhausted"), id="retries_exhausted"),
        pytest.param(ResourceTemporarilyUnavailable(backoff_time=30), id="unavailable"),
        pytest.param(
            aiohttp.ClientResponseError(MagicMock(), (), status=504, message="Gateway Timeout"),
            id="http_504",
        ),
        pytest.param(aiohttp.ClientConnectionError("connection reset"), id="connection"),
        pytest.param(TimeoutError(), id="timeout"),
    ],
)
async def test_a_temporary_musicbrainz_failure_stores_nothing_and_is_tried_again(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """An answer MusicBrainz could not complete for now gives no result and no no-match."""
    provider = _make_provider()
    _install_unnamed_track(provider, title="track 0045")
    _install_file_tags(monkeypatch)
    _install_musicbrainz(provider, error, _mb_recording())
    response = _response((0.98, [_nameless()]))

    assert await _finalize_with(monkeypatch, provider, response, NAMELESS_DURATION) is None
    assert _no_match_extra_data(provider) is None

    result = await _finalize_with(monkeypatch, provider, response, NAMELESS_DURATION)

    assert result is not None
    assert result.extra_data is not None
    assert result.extra_data["mbid"] == NAMELESS_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mb_title", "expected_mbid"),
    [
        pytest.param("Monkeys Spinning Monkeys", NAMELESS_ID, id="agreeing_names_keep_the_name"),
        pytest.param("Another Song", None, id="disagreeing_names_block_it"),
    ],
)
async def test_a_completed_recording_is_a_witness_like_any_other(
    monkeypatch: pytest.MonkeyPatch, mb_title: str, expected_mbid: str | None
) -> None:
    """A completed recording counts with the named ones: agreeing it backs, disagreeing it blocks."""
    provider = _make_provider()
    _install_unnamed_track(provider, title="track 0045")
    _install_file_tags(monkeypatch)
    _install_musicbrainz(provider, _mb_recording(title=mb_title))
    named = _recording(
        "rec-named",
        "Monkeys Spinning Monkeys",
        artists=[{"id": "artist-kevin", "name": "Kevin MacLeod"}],
        duration=NAMELESS_DURATION,
        sources=3,
    )
    response = _response((0.98, [named, _nameless(sources=16)]))

    result = await _finalize_with(monkeypatch, provider, response, NAMELESS_DURATION)

    assert (result.extra_data["mbid"] if result and result.extra_data else None) == expected_mbid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mb_title", "named"),
    [
        pytest.param("Monkeys Spinning Monkeys", True, id="matching_title_gives_the_artists"),
        pytest.param("Another Song", False, id="other_title_is_refused"),
    ],
)
async def test_a_title_tag_without_artist_is_matched_by_a_completed_recording(
    monkeypatch: pytest.MonkeyPatch, mb_title: str, *, named: bool
) -> None:
    """A track with a title tag but no artist needs the MusicBrainz title to match its own."""
    provider = _make_provider()
    _install_unnamed_track(provider, title="Monkeys Spinning Monkeys")
    _install_file_tags(monkeypatch, title="Monkeys Spinning Monkeys")
    details = _install_musicbrainz(provider, _mb_recording(title=mb_title))

    result = await _finalize_with(
        monkeypatch, provider, _response((0.98, [_nameless()])), NAMELESS_DURATION
    )

    details.assert_awaited_once_with(NAMELESS_ID)
    if not named:
        assert result is None
        return
    assert result is not None
    assert result.extra_data is not None
    assert result.extra_data["mbid"] == NAMELESS_ID
    assert result.extra_data["artists"] == [{"name": "Kevin MacLeod", "mbid": "artist-kevin"}]


@pytest.mark.asyncio
async def test_a_track_with_an_artist_asks_musicbrainz_nothing_before_a_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recordings without names are only completed for a track without a known artist."""
    provider = _make_provider()
    _install_unidentified_track(provider)
    track = cast("MagicMock", provider.mass.music.tracks).get_library_item_by_prov_id.return_value
    track.name = "Monkeys Spinning Monkeys"
    track.artists = [MagicMock()]
    track.artists[0].name = "Kevin MacLeod"
    details = _install_musicbrainz(provider)

    result = await _finalize_with(
        monkeypatch, provider, _response((0.98, [_nameless()])), NAMELESS_DURATION
    )

    assert result is None
    details.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_recordings_that_may_name_the_track_are_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Too few sources, a low score or a title of its own: such a recording is not fetched."""
    provider = _make_provider()
    _install_unnamed_track(provider, title="track 0045")
    _install_file_tags(monkeypatch)
    details = _install_musicbrainz(provider)
    response = _response(
        (
            0.98,
            [
                _nameless("rec-one-source", sources=1),
                _nameless("rec-enough-sources", sources=2),
                _recording("rec-named", "Monkeys Spinning Monkeys", duration=NAMELESS_DURATION),
            ],
        ),
        (0.50, [_nameless("rec-low-score", sources=30)]),
    )

    await _finalize_with(monkeypatch, provider, response, NAMELESS_DURATION)

    assert [call.args[0] for call in details.await_args_list] == ["rec-enough-sources"]


@pytest.mark.asyncio
async def test_the_recordings_one_track_completes_are_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the cap a recording without names stays as it is."""
    provider = _make_provider()
    _install_unnamed_track(provider, title="track 0045")
    _install_file_tags(monkeypatch)
    details = _install_musicbrainz(provider)
    rec_ids = [f"rec-{index}" for index in range(MAX_RECORDINGS_TO_COMPLETE + 2)]
    response = _response((0.98, [_nameless(rec_id) for rec_id in rec_ids]))

    await _finalize_with(monkeypatch, provider, response, NAMELESS_DURATION)

    assert [call.args[0] for call in details.await_args_list] == rec_ids[
        :MAX_RECORDINGS_TO_COMPLETE
    ]


@pytest.mark.asyncio
async def test_a_track_named_from_musicbrainz_costs_one_details_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The completion and the extras after the match share one cached MusicBrainz request."""
    monkeypatch.setattr(AcoustidLookupProvider, "_maybe_set_album_release_group", AsyncMock())
    provider = _make_provider()
    _install_unnamed_track(provider, title="track 0045")
    _install_file_tags(monkeypatch)
    mass = cast("MagicMock", provider.mass)
    use_real_create_task(mass)
    stored: dict[tuple[str, str], Any] = {}

    async def get_with_freshness(key: str, provider: str, **_kwargs: Any) -> tuple[Any, bool, bool]:
        found = (provider, key) in stored
        return stored.get((provider, key)), found, found

    async def cache_set(key: str, data: Any, provider: str, **_kwargs: Any) -> None:
        stored[(provider, key)] = data

    mass.cache.get_with_freshness = get_with_freshness
    mass.cache.set = cache_set
    response = MagicMock(status=200)
    response.json = AsyncMock(
        return_value={
            "id": NAMELESS_ID,
            "title": "Monkeys Spinning Monkeys",
            "length": 125000,
            "isrcs": ["USUAN1100123"],
            "artist-credit": [
                {
                    "name": "Kevin MacLeod",
                    "joinphrase": "",
                    "artist": {"id": "artist-kevin", "name": "Kevin MacLeod", "sort-name": "x"},
                }
            ],
        }
    )
    request = MagicMock()
    request.__aenter__ = AsyncMock(return_value=response)
    request.__aexit__ = AsyncMock(return_value=False)
    mass.http_session.get = MagicMock(return_value=request)
    musicbrainz = MagicMock(_api_client=MusicBrainzAPIClient(mass))
    musicbrainz.get_recording_details = MethodType(
        MusicbrainzProvider.get_recording_details, musicbrainz
    )
    mass.metadata.musicbrainz = musicbrainz

    analysis = await _finalize_with(
        monkeypatch, provider, _response((0.98, [_nameless()])), NAMELESS_DURATION
    )
    assert analysis is not None
    await provider.post_analysis(_make_streamdetails(), analysis)

    assert mass.http_session.get.call_count == 1
    set_identifiers = cast("AsyncMock", mass.music.tracks.set_identifiers)
    assert set_identifiers.await_args is not None
    assert set_identifiers.await_args.kwargs["isrcs"] == ["USUAN1100123"]
