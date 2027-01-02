"""Integration tests for CUE sheet support in the filesystem provider."""

from __future__ import annotations

from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.enums import ContentType, ExternalID, SpatialFormat
from music_assistant_models.errors import InvalidDataError, MediaNotFoundError
from music_assistant_models.media_items import Album, Artist, AudioFormat, Track
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import UNKNOWN_ARTIST
from music_assistant.helpers.tags import AudioTags
from music_assistant.providers.filesystem_local import LocalFileSystemProvider
from music_assistant.providers.filesystem_local.cue import (
    CUE_TRACK_ID_DELIMITER,
    CueSheetHandler,
    cue_metadata_checksum,
    cue_referenced_audio_stem,
    is_multi_file_cue,
    make_cue_track_id,
    parse_cue_track_id,
)
from music_assistant.providers.filesystem_local.helpers import FileSystemItem

SAMPLE_CUE = """\
REM GENRE "Classic Rock"
REM DATE 1995
PERFORMER "Dire Straits"
TITLE "Live at the BBC"
FILE "album.flac" WAVE
  TRACK 01 AUDIO
    TITLE "Down to the Waterline"
    PERFORMER "Dire Straits"
    ISRC GBAMU7800001
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Six Blade Knife"
    PERFORMER "Dire Straits"
    ISRC GBAMU7800002
    INDEX 01 04:10:40
  TRACK 03 AUDIO
    TITLE "Water of Love"
    PERFORMER "Dire Straits"
    ISRC GBAMU7800003
    INDEX 01 07:58:05
"""

# a per-track rip's leftover CUE: one FILE entry per track, naming the original WAV files
PER_TRACK_CUE = """\
PERFORMER "Bob Dylan"
TITLE "Bob Dylan"
FILE "12 Song to Woody.wav" WAVE
  TRACK 12 AUDIO
    TITLE "Song to Woody"
    INDEX 01 00:00:00
  TRACK 13 AUDIO
    TITLE "See That My Grave Is Kept Clean"
    INDEX 00 02:39:74
FILE "13 See That My Grave Is Kept Clean.wav" WAVE
    INDEX 01 00:00:00
"""


def _make_audio_tags(
    duration: float = 900.0,
    album: str | None = None,
    albumartist: str | None = None,
    genre: str | None = None,
    disc: str | None = None,
    has_cover_image: bool = False,
    **extra_tags: str,
) -> AudioTags:
    """Build a minimal AudioTags object for tests."""
    tag_dict: dict[str, str] = {}
    if album is not None:
        tag_dict["album"] = album
    if albumartist is not None:
        tag_dict["albumartist"] = albumartist
    if genre is not None:
        tag_dict["genre"] = genre
    if disc is not None:
        tag_dict["disc"] = disc
    tag_dict.update(extra_tags)
    return AudioTags(
        raw={},
        sample_rate=44100,
        channels=2,
        bits_per_sample=16,
        format="flac",
        bit_rate=1000,
        duration=duration,
        tags=tag_dict,
        has_cover_image=has_cover_image,
        filename="album.flac",
    )


def _make_provider(base_path: str = "/music") -> LocalFileSystemProvider:
    """Build a LocalFileSystemProvider with dependencies mocked."""
    with patch.object(LocalFileSystemProvider, "__init__", lambda *_a, **_kw: None):
        provider = LocalFileSystemProvider.__new__(LocalFileSystemProvider)
    provider.media_content_type = "music"
    provider.base_path = base_path
    # instance_id and domain are read-only properties sourced from config/manifest
    provider.config = MagicMock(instance_id="filesystem_local--test")
    provider.manifest = MagicMock(domain="filesystem_local")
    provider.logger = MagicMock()
    provider.mass = MagicMock()
    # cache is used by load_cue_sheet; default to miss so tests exercise the parse path
    provider.mass.cache.get = AsyncMock(return_value=None)
    provider.mass.cache.set = AsyncMock(return_value=None)
    provider.cache = MagicMock()
    provider._sync_tracks = True
    provider.sync_running = False
    provider._sync_nfo_by_dir = {}
    provider._sync_nfo_index_ready = False
    provider._missing_album_artist_warned = set()
    provider._cue = CueSheetHandler(provider)
    return provider


def _stub_library_track(
    provider: LocalFileSystemProvider, item_id: str, duration: int = 180
) -> None:
    """Configure the provider's mass to return a library track for item_id."""
    prov_mapping = MagicMock(
        item_id=item_id,
        audio_format=AudioFormat(
            content_type=ContentType.FLAC,
            sample_rate=44100,
            bit_depth=16,
            channels=2,
            bit_rate=1000,
        ),
    )
    library_track = MagicMock(provider_mappings=[prov_mapping], duration=duration)
    provider.mass.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=library_track)  # type: ignore[method-assign]


def _make_cue_item(tmp_path: Path, cue_text: str, name: str = "album.cue") -> FileSystemItem:
    """Write a CUE file under tmp_path and return a FileSystemItem for it."""
    cue_file = tmp_path / name
    cue_file.write_text(cue_text, encoding="utf-8")
    return FileSystemItem(
        filename=name,
        relative_path=name,
        absolute_path=str(cue_file),
        is_dir=False,
        checksum="1",
        file_size=cue_file.stat().st_size,
        created_at=1700000000,
    )


class TestCueTrackIdHelpers:
    """Tests for CUE track id construction and parsing."""

    def test_make_format(self) -> None:
        """Make format."""
        assert make_cue_track_id("album.cue", 3) == f"album.cue{CUE_TRACK_ID_DELIMITER}03"

    def test_make_pads_single_digits(self) -> None:
        """Make pads single digits."""
        assert make_cue_track_id("a.cue", 1).endswith("01")

    def test_make_handles_large_track_numbers(self) -> None:
        """Make handles large track numbers."""
        assert make_cue_track_id("a.cue", 123).endswith("123")

    def test_parse_roundtrip(self) -> None:
        """Parse roundtrip."""
        for track_num in (1, 9, 10, 99):
            item_id = make_cue_track_id("artist/album.cue", track_num)
            parsed = parse_cue_track_id(item_id)
            assert parsed == ("artist/album.cue", track_num)

    def test_parse_non_cue_id_returns_none(self) -> None:
        """Parse non cue id returns none."""
        assert parse_cue_track_id("regular/path/track.flac") is None
        assert parse_cue_track_id("") is None


class TestReadCueFile:
    """Tests for CUE file encoding handling."""

    @pytest.mark.asyncio
    async def test_reads_utf8(self, tmp_path: Path) -> None:
        """Reads utf8."""
        (tmp_path / "a.cue").write_text('TITLE "Café"\n', encoding="utf-8")
        provider = _make_provider(base_path=str(tmp_path))
        cue_item = _make_cue_item(tmp_path, 'TITLE "Café"\n', name="a.cue")
        content = await provider._cue.read_cue_file(cue_item)
        assert "Café" in content

    @pytest.mark.asyncio
    async def test_reads_utf8_bom(self, tmp_path: Path) -> None:
        """Reads utf8 bom."""
        (tmp_path / "a.cue").write_text('TITLE "Café"\n', encoding="utf-8-sig")
        provider = _make_provider(base_path=str(tmp_path))
        cue_item = FileSystemItem(
            filename="a.cue",
            relative_path="a.cue",
            absolute_path=str(tmp_path / "a.cue"),
            is_dir=False,
            checksum="1",
            file_size=(tmp_path / "a.cue").stat().st_size,
        )
        content = await provider._cue.read_cue_file(cue_item)
        assert "Café" in content
        assert not content.startswith("\ufeff")

    @pytest.mark.asyncio
    async def test_decodes_latin1_bytes(self, tmp_path: Path) -> None:
        """Bytes that are not valid UTF-8 keep their accented characters."""
        # 0xFC is "ü" in Latin-1 but invalid as a UTF-8 continuation byte
        (tmp_path / "a.cue").write_bytes(b'TITLE "M\xfcller"\n')
        provider = _make_provider(base_path=str(tmp_path))
        cue_item = FileSystemItem(
            filename="a.cue",
            relative_path="a.cue",
            absolute_path=str(tmp_path / "a.cue"),
            is_dir=False,
            checksum="1",
            file_size=(tmp_path / "a.cue").stat().st_size,
        )
        content = await provider._cue.read_cue_file(cue_item)
        assert content == 'TITLE "Müller"\n'

    @pytest.mark.asyncio
    async def test_reads_cyrillic_cue_sheet(self, tmp_path: Path) -> None:
        """
        A CUE sheet in the local ANSI codepage keeps its titles readable.

        Russian rips ship their CUE sheets in cp1251, so the titles have to come
        through as Cyrillic instead of replacement characters (support #6093).
        """
        cue = 'PERFORMER "Король и Шут"\nTITLE "Как в старой сказке"\n'
        (tmp_path / "a.cue").write_bytes(cue.encode("cp1251"))
        provider = _make_provider(base_path=str(tmp_path))
        cue_item = FileSystemItem(
            filename="a.cue",
            relative_path="a.cue",
            absolute_path=str(tmp_path / "a.cue"),
            is_dir=False,
            checksum="1",
            file_size=(tmp_path / "a.cue").stat().st_size,
        )
        content = await provider._cue.read_cue_file(cue_item)
        assert content == cue


class TestLoadCueSheet:
    """Tests for parsed CUE sheet caching."""

    @pytest.mark.asyncio
    async def test_versions_cache_entries(self, tmp_path: Path) -> None:
        """Parsed metadata uses a checksum that changes with CUE handling."""
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        cache_get = cast("AsyncMock", provider.mass.cache.get)
        cache_set = cast("AsyncMock", provider.mass.cache.set)

        await provider._cue.load_cue_sheet(cue_item)

        expected_checksum = cue_metadata_checksum(cue_item.checksum)
        get_call = cache_get.await_args
        set_call = cache_set.await_args
        assert get_call is not None
        assert set_call is not None
        assert get_call.kwargs["checksum"] == expected_checksum
        assert set_call.kwargs["checksum"] == expected_checksum


class TestFindCueAudioFile:
    """Tests for audio file resolution from a CUE sheet."""

    @pytest.mark.asyncio
    async def test_matches_file_command(self, tmp_path: Path) -> None:
        """Matches file command."""
        (tmp_path / "album.flac").write_bytes(b"")
        (tmp_path / "other.flac").write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, 'FILE "album.flac" WAVE\n')
        provider = _make_provider(base_path=str(tmp_path))
        cue_sheet = MagicMock(file_path="album.flac")
        result = await provider._cue.find_audio_file(cue_item, cue_sheet)
        assert result == "album.flac"

    @pytest.mark.asyncio
    async def test_same_stem_fallback(self, tmp_path: Path) -> None:
        """Same stem fallback."""
        (tmp_path / "album.flac").write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, "")
        provider = _make_provider(base_path=str(tmp_path))
        cue_sheet = MagicMock(file_path=None)
        result = await provider._cue.find_audio_file(cue_item, cue_sheet)
        assert result == "album.flac"

    @pytest.mark.asyncio
    async def test_returns_none_when_file_missing_and_stem_mismatch(self, tmp_path: Path) -> None:
        """Returns None when neither FILE nor same-stem match locates the audio file."""
        (tmp_path / "onlyone.flac").write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, "", name="different.cue")
        provider = _make_provider(base_path=str(tmp_path))
        cue_sheet = MagicMock(file_path="missing.flac")
        result = await provider._cue.find_audio_file(cue_item, cue_sheet)
        assert result is None


class TestMultiFileCue:
    """Tests for CUE sheets that reference one audio file per track."""

    @pytest.mark.asyncio
    async def test_multi_file_cue_hides_nothing(self, tmp_path: Path) -> None:
        """A CUE with a FILE entry per track hides none of the per-track files."""
        (tmp_path / "12 Song to Woody.wav").write_bytes(b"")
        (tmp_path / "13 See That My Grave Is Kept Clean.wav").write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, PER_TRACK_CUE, name="Bob Dylan.cue")
        provider = _make_provider(base_path=str(tmp_path))
        cue_sheet = await provider._cue.load_cue_sheet(cue_item)

        assert is_multi_file_cue(cue_sheet)
        assert await provider._cue.find_audio_file(cue_item, cue_sheet) is None
        assert cue_referenced_audio_stem(cue_item, cue_sheet) is None

    @pytest.mark.asyncio
    async def test_multi_file_cue_yields_no_tracks(self, tmp_path: Path) -> None:
        """A CUE with a FILE entry per track is ignored instead of failing every sync."""
        (tmp_path / "12 Song to Woody.wav").write_bytes(b"")
        (tmp_path / "13 See That My Grave Is Kept Clean.wav").write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, PER_TRACK_CUE, name="Bob Dylan.cue")
        provider = _make_provider(base_path=str(tmp_path))

        assert await provider._cue.parse_tracks(cue_item) == []


class TestUpdateCueStems:
    """Tests for which audio files the sync hides on behalf of CUE sheets."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("multi_file_first", [True, False])
    async def test_ignored_cue_keeps_a_file_another_cue_absorbs(
        self, tmp_path: Path, multi_file_first: bool
    ) -> None:
        """An ignored CUE does not release an audio file a supported CUE absorbs."""
        single = _make_cue_item(
            tmp_path, SAMPLE_CUE.replace('"album.flac"', '"Album.flac"'), name="Disc image.cue"
        )
        multi = _make_cue_item(tmp_path, PER_TRACK_CUE, name="Album.cue")
        provider = _make_provider(base_path=str(tmp_path))
        cue_items = [multi, single] if multi_file_first else [single, multi]
        cue_stems = {str(tmp_path / "Disc image"), str(tmp_path / "Album")}

        await provider._update_cue_stems(cue_items, cue_stems)

        assert cue_stems == {str(tmp_path / "Disc image"), str(tmp_path / "Album")}

    @pytest.mark.asyncio
    async def test_ignored_cue_releases_its_same_named_file(self, tmp_path: Path) -> None:
        """An ignored CUE no longer hides the audio file that shares its name."""
        multi = _make_cue_item(tmp_path, PER_TRACK_CUE, name="12 Song to Woody.cue")
        provider = _make_provider(base_path=str(tmp_path))
        cue_stems = {str(tmp_path / "12 Song to Woody")}

        await provider._update_cue_stems([multi], cue_stems)

        assert cue_stems == set()


class TestParseCueTracks:
    """Tests for _parse_cue_tracks end-to-end (with mocked parse_tags/parse_album)."""

    @staticmethod
    def _wire_provider_for_parse(
        provider: LocalFileSystemProvider, album: Album | None = None
    ) -> None:
        """Install common mocks for _parse_cue_tracks."""
        provider._parse_album = AsyncMock(return_value=album)  # type: ignore[method-assign]
        provider._parse_artist = AsyncMock(  # type: ignore[method-assign]
            side_effect=lambda name, **_k: Artist(
                item_id=name,
                provider=provider.instance_id,
                name=name,
                provider_mappings=set(),
            )
        )

    @pytest.mark.asyncio
    async def test_raises_when_no_tracks(self, tmp_path: Path) -> None:
        """Raises when CUE has no TRACK entries."""
        cue_item = _make_cue_item(tmp_path, 'TITLE "Empty"\n')
        provider = _make_provider(base_path=str(tmp_path))
        provider._parse_album = AsyncMock(return_value=None)  # type: ignore[method-assign]
        with pytest.raises(InvalidDataError):
            await provider._cue.parse_tracks(cue_item)

    @pytest.mark.asyncio
    async def test_raises_when_audio_missing(self, tmp_path: Path) -> None:
        """Raises when the CUE-referenced audio file cannot be located."""
        cue_item = _make_cue_item(
            tmp_path,
            'FILE "missing.flac" WAVE\n  TRACK 01 AUDIO\n    TITLE "x"\n    INDEX 01 00:00:00\n',
        )
        provider = _make_provider(base_path=str(tmp_path))
        provider._parse_album = AsyncMock(return_value=None)  # type: ignore[method-assign]
        with pytest.raises(MediaNotFoundError):
            await provider._cue.parse_tracks(cue_item)

    @pytest.mark.asyncio
    async def test_raises_when_audio_has_no_duration(self, tmp_path: Path) -> None:
        """Raises when the referenced audio file has no usable duration."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        provider._parse_album = AsyncMock(return_value=None)  # type: ignore[method-assign]
        with (
            patch(
                "music_assistant.providers.filesystem_local.async_parse_tags",
                AsyncMock(return_value=_make_audio_tags(duration=0.0)),
            ),
            pytest.raises(InvalidDataError),
        ):
            await provider._cue.parse_tracks(cue_item)

    @pytest.mark.asyncio
    async def test_tracks_carry_the_spatial_format_of_the_audio_file(self, tmp_path: Path) -> None:
        """The tracks of a CUE sheet have the spatial format of the file they are cut from."""
        (tmp_path / "album.flac").write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        self._wire_provider_for_parse(provider)
        tags = _make_audio_tags()
        tags.spatial_format = SpatialFormat.DOLBY_ATMOS

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            tracks = await provider._cue.parse_tracks(cue_item)

        assert [
            mapping.audio_format.spatial_format
            for track in tracks
            for mapping in track.provider_mappings
        ] == [SpatialFormat.DOLBY_ATMOS] * 3

    @pytest.mark.asyncio
    async def test_builds_tracks_with_cue_metadata(self, tmp_path: Path) -> None:
        """Builds tracks with cue metadata."""
        # CUE with 3 tracks, audio file exists, audio tags have a different album/artist
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        # audio has different album+albumartist+year; CUE should override
        tags = _make_audio_tags(
            duration=900.0,
            album="Different Album From Tag",
            albumartist="Different Artist From Tag",
        )
        album = Album(
            item_id="a1",
            provider=provider.instance_id,
            name="Live at the BBC",
            provider_mappings=set(),
        )
        self._wire_provider_for_parse(provider, album)

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            tracks = await provider._cue.parse_tracks(cue_item)

        assert len(tracks) == 3
        # CUE TITLE overrode audio tag for album name
        assert tags.tags["album"] == "Live at the BBC"
        # CUE top-level PERFORMER overrode audio albumartist, stored as the plural
        # multi-value form (list at runtime, though tags is typed str-valued)
        albumartists_value: object = tags.tags["albumartists"]
        assert albumartists_value == ["Dire Straits"]
        assert "albumartist" not in tags.tags
        # per-track names from CUE
        assert tracks[0].name == "Down to the Waterline"
        assert tracks[1].name == "Six Blade Knife"
        assert tracks[2].name == "Water of Love"
        # track numbers preserved
        assert [t.track_number for t in tracks] == [1, 2, 3]
        # item_ids are synthetic and distinct
        ids = [t.item_id for t in tracks]
        assert len(set(ids)) == 3
        for track, num in zip(tracks, [1, 2, 3], strict=True):
            assert track.item_id == make_cue_track_id(cue_item.relative_path, num)
            mapping = next(iter(track.provider_mappings))
            assert mapping.details == cue_metadata_checksum(cue_item.checksum)
        # ISRC from CUE propagates to each track
        for track in tracks:
            isrcs = [v for k, v in track.external_ids if k == ExternalID.ISRC]
            assert len(isrcs) == 1
            assert isrcs[0].startswith("GBAMU78")

    @pytest.mark.asyncio
    async def test_track_performer_registers_cue_sheet_as_representative(
        self, tmp_path: Path
    ) -> None:
        """
        A per-track PERFORMER (and the album artist) register the CUE sheet, not the audio.

        The companion audio file is absorbed into CUE tracks and is never itself a synced
        item, so only the CUE sheet's own path can later be re-queued to reparse a changed
        artist.nfo/image for these performers.
        """
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        tags = _make_audio_tags(duration=900.0)
        album = Album(
            item_id="a1",
            provider=provider.instance_id,
            name="Live at the BBC",
            provider_mappings=set(),
        )
        self._wire_provider_for_parse(provider, album)

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            await provider._cue.parse_tracks(cue_item)

        # every _parse_artist call made while building the per-track performers must carry
        # the CUE sheet's own path, never the companion audio file's
        parse_artist_mock = cast("AsyncMock", provider._parse_artist)
        for call in parse_artist_mock.await_args_list:
            assert call.kwargs.get("representative_track") == cue_item.relative_path

    @pytest.mark.asyncio
    async def test_track_durations(self, tmp_path: Path) -> None:
        """Track durations."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        # total_duration = 900s (15min)
        tags = _make_audio_tags(duration=900.0, album="Live at the BBC")
        self._wire_provider_for_parse(provider)

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            tracks = await provider._cue.parse_tracks(cue_item)

        # Track 1: 00:00:00 to 04:10:40 = ~250.53s
        # Track 2: 04:10:40 to 07:58:05 = ~227.4s
        # Track 3: 07:58:05 to 900 = ~421.93s
        assert tracks[0].duration == 4 * 60 + 10 + 40 / 75
        assert tracks[1].duration == (7 * 60 + 58 + 5 / 75) - (4 * 60 + 10 + 40 / 75)
        assert tracks[2].duration == 900.0 - (7 * 60 + 58 + 5 / 75)

    @pytest.mark.asyncio
    async def test_honors_disc_number_tag(self, tmp_path: Path) -> None:
        """Honors disc number tag."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        tags = _make_audio_tags(duration=900.0, album="Live at the BBC", disc="2")
        self._wire_provider_for_parse(provider)

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            tracks = await provider._cue.parse_tracks(cue_item)

        assert all(t.disc_number == 2 for t in tracks)

    @pytest.mark.asyncio
    async def test_skips_track_missing_title(self, tmp_path: Path) -> None:
        """Skips track missing title."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_text = (
            'PERFORMER "X"\n'
            'TITLE "Album"\n'
            'FILE "album.flac" WAVE\n'
            "  TRACK 01 AUDIO\n"
            '    TITLE "Real Track"\n'
            "    INDEX 01 00:00:00\n"
            "  TRACK 02 AUDIO\n"
            "    INDEX 01 02:00:00\n"  # no TITLE
        )
        cue_item = _make_cue_item(tmp_path, cue_text)
        provider = _make_provider(base_path=str(tmp_path))
        tags = _make_audio_tags(duration=300.0, album="Album")
        self._wire_provider_for_parse(provider)

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            tracks = await provider._cue.parse_tracks(cue_item)

        assert len(tracks) == 1
        assert tracks[0].name == "Real Track"
        # a warning should have been emitted for the skipped track
        warning_msgs = [str(c) for c in provider.logger.warning.call_args_list]  # type: ignore[attr-defined]
        assert any("TITLE" in msg for msg in warning_msgs)

    @pytest.mark.asyncio
    async def test_track_artist_falls_back_to_album_performer(self, tmp_path: Path) -> None:
        """Track artist falls back to album performer."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        # no per-track PERFORMER, only top-level
        cue_text = (
            'PERFORMER "Band"\n'
            'TITLE "Album"\n'
            'FILE "album.flac" WAVE\n'
            "  TRACK 01 AUDIO\n"
            '    TITLE "T1"\n'
            "    INDEX 01 00:00:00\n"
        )
        cue_item = _make_cue_item(tmp_path, cue_text)
        provider = _make_provider(base_path=str(tmp_path))
        tags = _make_audio_tags(duration=300.0, album="Album")
        self._wire_provider_for_parse(provider)

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            tracks = await provider._cue.parse_tracks(cue_item)

        assert len(tracks) == 1
        assert [a.name for a in tracks[0].artists] == ["Band"]

    @pytest.mark.asyncio
    async def test_track_artist_falls_back_to_unknown_when_no_performer(
        self, tmp_path: Path
    ) -> None:
        """No PERFORMER at sheet or track level falls back to the [unknown] artist."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_text = (
            'TITLE "Album"\n'
            'FILE "album.flac" WAVE\n'
            "  TRACK 01 AUDIO\n"
            '    TITLE "T1"\n'
            "    INDEX 01 00:00:00\n"
        )
        cue_item = _make_cue_item(tmp_path, cue_text)
        provider = _make_provider(base_path=str(tmp_path))
        tags = _make_audio_tags(duration=300.0, album="Album")
        self._wire_provider_for_parse(provider)

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            tracks = await provider._cue.parse_tracks(cue_item)

        assert len(tracks) == 1
        assert [a.name for a in tracks[0].artists] == [UNKNOWN_ARTIST]

    @pytest.mark.asyncio
    async def test_multi_line_performer_yields_multiple_artists(self, tmp_path: Path) -> None:
        """Repeated PERFORMER lines produce one Artist each (Vorbis multi-field style)."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_text = (
            'TITLE "Split"\n'
            'FILE "album.flac" WAVE\n'
            "  TRACK 01 AUDIO\n"
            '    TITLE "T1"\n'
            '    PERFORMER "AC/DC"\n'
            '    PERFORMER "Queen"\n'
            "    INDEX 01 00:00:00\n"
        )
        cue_item = _make_cue_item(tmp_path, cue_text)
        provider = _make_provider(base_path=str(tmp_path))
        tags = _make_audio_tags(duration=300.0, album="Split")
        self._wire_provider_for_parse(provider)

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            tracks = await provider._cue.parse_tracks(cue_item)

        assert len(tracks) == 1
        # "AC/DC" is preserved intact, not split on the slash
        assert [a.name for a in tracks[0].artists] == ["AC/DC", "Queen"]

    @pytest.mark.asyncio
    async def test_recording_and_releasetrack_mbids_mapped_distinctly(self, tmp_path: Path) -> None:
        """REM MUSICBRAINZ_RECORDINGID → MB_RECORDING / .mbid; REM MUSICBRAINZ_TRACKID → MB_TRACK."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        recording_mbid = "11111111-1111-1111-1111-111111111111"
        releasetrack_mbid = "22222222-2222-2222-2222-222222222222"
        cue_text = (
            'TITLE "Album"\n'
            'FILE "album.flac" WAVE\n'
            "  TRACK 01 AUDIO\n"
            '    TITLE "T1"\n'
            f"    REM MUSICBRAINZ_RECORDINGID {recording_mbid}\n"
            f"    REM MUSICBRAINZ_TRACKID {releasetrack_mbid}\n"
            "    INDEX 01 00:00:00\n"
        )
        cue_item = _make_cue_item(tmp_path, cue_text)
        provider = _make_provider(base_path=str(tmp_path))
        tags = _make_audio_tags(duration=300.0, album="Album")
        self._wire_provider_for_parse(provider)

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            tracks = await provider._cue.parse_tracks(cue_item)

        assert len(tracks) == 1
        assert (ExternalID.MB_RECORDING, recording_mbid) in tracks[0].external_ids
        assert (ExternalID.MB_TRACK, releasetrack_mbid) in tracks[0].external_ids
        assert tracks[0].mbid == recording_mbid

    @pytest.mark.asyncio
    async def test_aligned_track_artist_metadata(self, tmp_path: Path) -> None:
        """REM ARTISTSORT / REM MUSICBRAINZ_ARTISTID align by index with PERFORMER."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_text = (
            'TITLE "Album"\n'
            'FILE "album.flac" WAVE\n'
            "  TRACK 01 AUDIO\n"
            '    TITLE "T1"\n'
            '    PERFORMER "First Artist"\n'
            '    PERFORMER "Second Artist"\n'
            '    REM ARTISTSORT "Artist, First"\n'
            '    REM ARTISTSORT "Artist, Second"\n'
            "    REM MUSICBRAINZ_ARTISTID 11111111-1111-1111-1111-111111111111\n"
            "    REM MUSICBRAINZ_ARTISTID 22222222-2222-2222-2222-222222222222\n"
            "    INDEX 01 00:00:00\n"
        )
        cue_item = _make_cue_item(tmp_path, cue_text)
        provider = _make_provider(base_path=str(tmp_path))
        tags = _make_audio_tags(duration=300.0, album="Album")
        self._wire_provider_for_parse(provider)
        # override _parse_artist to capture the sort_name/mbid args passed per artist
        captured: list[dict[str, str | None]] = []

        async def _capture(
            name: str, sort_name: str | None = None, mbid: str | None = None, **_k: object
        ) -> Artist:
            captured.append({"name": name, "sort_name": sort_name, "mbid": mbid})
            return Artist(
                item_id=name,
                provider=provider.instance_id,
                name=name,
                sort_name=sort_name,
                provider_mappings=set(),
            )

        provider._parse_artist = AsyncMock(side_effect=_capture)  # type: ignore[method-assign]

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            tracks = await provider._cue.parse_tracks(cue_item)

        assert len(tracks) == 1
        assert captured == [
            {
                "name": "First Artist",
                "sort_name": "Artist, First",
                "mbid": "11111111-1111-1111-1111-111111111111",
            },
            {
                "name": "Second Artist",
                "sort_name": "Artist, Second",
                "mbid": "22222222-2222-2222-2222-222222222222",
            },
        ]

    @pytest.mark.asyncio
    async def test_track_level_descriptive_fields(self, tmp_path: Path) -> None:
        """REM COPYRIGHT / GROUPING / COMMENT / ITUNESADVISORY / TITLESORT populate track metadata."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_text = (
            'TITLE "Album"\n'
            'FILE "album.flac" WAVE\n'
            "  TRACK 01 AUDIO\n"
            '    TITLE "Song, The"\n'
            '    REM TITLESORT "Song, The"\n'
            '    REM COPYRIGHT "(c) 2024 Label"\n'
            '    REM GROUPING "Movement I"\n'
            '    REM COMMENT "Live at Wembley"\n'
            "    REM ITUNESADVISORY 1\n"
            "    INDEX 01 00:00:00\n"
        )
        cue_item = _make_cue_item(tmp_path, cue_text)
        provider = _make_provider(base_path=str(tmp_path))
        tags = _make_audio_tags(duration=300.0, album="Album")
        self._wire_provider_for_parse(provider)

        with patch(
            "music_assistant.providers.filesystem_local.async_parse_tags",
            AsyncMock(return_value=tags),
        ):
            tracks = await provider._cue.parse_tracks(cue_item)

        assert len(tracks) == 1
        track = tracks[0]
        assert track.sort_name == "Song, The"
        assert track.metadata.copyright == "(c) 2024 Label"
        assert track.metadata.grouping == "Movement I"
        assert track.metadata.description == "Live at Wembley"
        assert track.metadata.explicit is True


class TestGetStreamDetailsForCueTrack:
    """Tests for _get_stream_details_for_cue_track."""

    @pytest.mark.asyncio
    async def test_invalid_id_raises(self) -> None:
        """Invalid id raises."""
        provider = _make_provider()
        with pytest.raises(InvalidDataError):
            await provider._cue.get_stream_details("not_a_cue_id.flac")

    @pytest.mark.asyncio
    async def test_not_in_library_raises(self, tmp_path: Path) -> None:
        """Track not in library raises."""
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        provider.resolve = AsyncMock(return_value=cue_item)  # type: ignore[method-assign]
        provider.mass.music.tracks.get_library_item_by_prov_id = AsyncMock(return_value=None)  # type: ignore[method-assign]
        item_id = make_cue_track_id(cue_item.relative_path, 1)
        with pytest.raises(MediaNotFoundError):
            await provider._cue.get_stream_details(item_id)

    @pytest.mark.asyncio
    async def test_missing_audio_raises(self, tmp_path: Path) -> None:
        """Missing audio raises."""
        cue_item = _make_cue_item(
            tmp_path,
            'FILE "missing.flac" WAVE\n  TRACK 01 AUDIO\n    TITLE "x"\n    INDEX 01 00:00:00\n',
        )
        provider = _make_provider(base_path=str(tmp_path))
        provider.resolve = AsyncMock(return_value=cue_item)  # type: ignore[method-assign]
        item_id = make_cue_track_id(cue_item.relative_path, 1)
        _stub_library_track(provider, item_id)
        with pytest.raises(MediaNotFoundError):
            await provider._cue.get_stream_details(item_id)

    @pytest.mark.asyncio
    async def test_unknown_track_number_raises(self, tmp_path: Path) -> None:
        """Unknown track number raises."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        provider.resolve = AsyncMock(return_value=cue_item)  # type: ignore[method-assign]
        # request track 99 which isn't in the CUE
        item_id = make_cue_track_id(cue_item.relative_path, 99)
        _stub_library_track(provider, item_id)
        with pytest.raises(MediaNotFoundError):
            await provider._cue.get_stream_details(item_id)

    @pytest.mark.asyncio
    async def test_builds_streamdetails_with_offset_and_duration(self, tmp_path: Path) -> None:
        """A track followed by another one gets its offset and length from the sheet."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        provider.resolve = AsyncMock(return_value=cue_item)  # type: ignore[method-assign]
        item_id = make_cue_track_id(cue_item.relative_path, 2)
        _stub_library_track(provider, item_id, duration=300)

        details = await provider._cue.get_stream_details(item_id)

        assert isinstance(details, StreamDetails)
        assert details.item_id == item_id
        assert details.can_seek is True
        assert details.allow_seek is True
        assert details.audio_format.content_type == ContentType.PCM_F32LE
        # Track 3 starts at 07:58:05, track 2 at 04:10:40
        assert details.duration == pytest.approx(227 + 40 / 75)
        assert details.data is not None
        assert details.data["audio_relative_path"] == "album.flac"
        # Track 2 starts at 04:10:40 = 250.533...
        expected_start = 4 * 60 + 10 + 40 / 75
        assert abs(details.data["start_seconds"] - expected_start) < 0.001

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("file_duration", "expected"),
        # Track 3 starts at 07:58:05
        [(900.0, 900 - (7 * 60 + 58 + 5 / 75)), (None, 300)],
        ids=["length of the file", "unreadable file"],
    )
    async def test_last_track_of_a_merged_library_track(
        self, tmp_path: Path, file_duration: float | None, expected: float
    ) -> None:
        """The last track of a merged library track runs to the end of the audio file."""
        (tmp_path / "album.flac").write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        provider.resolve = AsyncMock(return_value=cue_item)  # type: ignore[method-assign]
        provider._get_file_duration = AsyncMock(return_value=file_duration)  # type: ignore[method-assign]
        item_id = make_cue_track_id(cue_item.relative_path, 3)
        _stub_library_track(provider, item_id, duration=300)
        library_lookup = cast("AsyncMock", provider.mass.music.tracks.get_library_item_by_prov_id)
        library_lookup.return_value.provider_mappings.append(MagicMock(item_id="other.flac"))

        details = await provider._cue.get_stream_details(item_id)

        assert details.duration == pytest.approx(expected)
        provider.resolve.assert_awaited_with("album.flac")

    @pytest.mark.asyncio
    async def test_last_track_with_one_source_keeps_the_stored_length(self, tmp_path: Path) -> None:
        """The last track of a library track with one source is streamed without reading the file."""
        (tmp_path / "album.flac").write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        provider.resolve = AsyncMock(return_value=cue_item)  # type: ignore[method-assign]
        provider._get_file_duration = AsyncMock(return_value=900.0)  # type: ignore[method-assign]
        item_id = make_cue_track_id(cue_item.relative_path, 3)
        _stub_library_track(provider, item_id, duration=300)

        details = await provider._cue.get_stream_details(item_id)

        assert details.duration == 300
        provider._get_file_duration.assert_not_awaited()


class TestProcessDeletionsCueBranch:
    """Tests for _process_deletions routing of CUE-derived track ids."""

    @pytest.mark.asyncio
    async def test_cue_track_id_routed_to_track_controller(self) -> None:
        """Cue track id routed to track controller."""
        provider = _make_provider()
        controller = MagicMock()
        controller.get_library_item_by_prov_id = AsyncMock(return_value=None)
        provider.mass.music.get_controller = MagicMock(return_value=controller)  # type: ignore[method-assign]

        cue_track_id = make_cue_track_id("artist/album.cue", 3)
        await provider._process_deletions({cue_track_id})

        # must have consulted a controller (the track controller)
        assert provider.mass.music.get_controller.called


class TestGetTrackCueBranch:
    """Test get_track's CUE-id branch."""

    @pytest.mark.asyncio
    async def test_returns_matching_cue_track(self, tmp_path: Path) -> None:
        """Returns matching cue track."""
        audio_file = tmp_path / "album.flac"
        audio_file.write_bytes(b"")
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        provider.resolve = AsyncMock(return_value=cue_item)  # type: ignore[method-assign]

        # mock _parse_cue_tracks to return three synthetic tracks
        def fake_track(num: int) -> Track:
            return Track(
                item_id=make_cue_track_id(cue_item.relative_path, num),
                provider=provider.instance_id,
                name=f"Track {num}",
                provider_mappings=set(),
            )

        provider._cue.parse_tracks = AsyncMock(  # type: ignore[method-assign]
            return_value=[fake_track(1), fake_track(2), fake_track(3)]
        )
        item_id = make_cue_track_id(cue_item.relative_path, 2)
        track = await provider.get_track(item_id)
        assert track.item_id == item_id
        assert track.name == "Track 2"

    @pytest.mark.asyncio
    async def test_missing_cue_track_raises(self, tmp_path: Path) -> None:
        """Missing cue track raises."""
        cue_item = _make_cue_item(tmp_path, SAMPLE_CUE)
        provider = _make_provider(base_path=str(tmp_path))
        provider.resolve = AsyncMock(return_value=cue_item)  # type: ignore[method-assign]
        provider._cue.parse_tracks = AsyncMock(return_value=[])  # type: ignore[method-assign]
        item_id = make_cue_track_id(cue_item.relative_path, 1)
        with pytest.raises(MediaNotFoundError):
            await provider.get_track(item_id)


class TestClassifyScanItemCue:
    """
    Sync-walker classification for CUE files.

    Guards the edit-resync path: a CUE's previous checksum lives under synthetic
    per-track ids in provider_mappings, never under the CUE path itself. The
    scan reverse-derives a path-keyed map so an unchanged CUE is recognised and
    an edited CUE forwards its prior checksum, which in turn makes the library
    write use overwrite_existing=True.
    """

    @staticmethod
    def _cue_item(checksum: str) -> FileSystemItem:
        return FileSystemItem(
            filename="album.cue",
            relative_path="album.cue",
            absolute_path="/music/album.cue",
            is_dir=False,
            checksum=checksum,
            file_size=100,
        )

    @staticmethod
    def _classify(
        provider: LocalFileSystemProvider,
        item: FileSystemItem,
        *,
        cue_file_checksums: dict[str, set[str]] | None = None,
    ) -> tuple[
        list[tuple[FileSystemItem, str | None]],
        list[FileSystemItem],
        set[str],
        set[str],
    ]:
        items_to_process: list[tuple[FileSystemItem, str | None]] = []
        unchanged_cue_items: list[FileSystemItem] = []
        cur_filenames: set[str] = set()
        cue_stems: set[str] = set()
        provider._classify_scan_item(
            item,
            file_checksums={},
            cue_file_checksums=cue_file_checksums or {},
            cur_filenames=cur_filenames,
            items_to_process=items_to_process,
            unchanged_cue_items=unchanged_cue_items,
            cue_stems=cue_stems,
            ignore_album_playlists=False,
            metadata_files=[],
        )
        return items_to_process, unchanged_cue_items, cur_filenames, cue_stems

    def test_unchanged_cue_routes_to_unchanged_bucket(self) -> None:
        """Matching checksum: CUE is marked present and not re-processed."""
        provider = _make_provider()
        cue_item = self._cue_item("checksum-v1")
        items, unchanged, cur, stems = self._classify(
            provider,
            cue_item,
            cue_file_checksums={"album.cue": {cue_metadata_checksum("checksum-v1")}},
        )
        assert items == []
        assert unchanged == [cue_item]
        assert cur == {"album.cue"}
        assert stems == {"/music/album"}

    def test_edited_cue_forwards_prior_checksum(self) -> None:
        """Changed checksum: prior value is forwarded so downstream overwrite=True."""
        provider = _make_provider()
        cue_item = self._cue_item("checksum-v2")
        items, unchanged, _, _ = self._classify(
            provider,
            cue_item,
            cue_file_checksums={"album.cue": {cue_metadata_checksum("checksum-v1")}},
        )
        assert items == [(cue_item, cue_metadata_checksum("checksum-v1"))]
        assert unchanged == []

    def test_legacy_checksum_forces_metadata_refresh(self) -> None:
        """An unversioned mapping is reprocessed even when the file is unchanged."""
        provider = _make_provider()
        cue_item = self._cue_item("checksum-v1")
        items, unchanged, _, _ = self._classify(
            provider,
            cue_item,
            cue_file_checksums={"album.cue": {"checksum-v1"}},
        )
        assert items == [(cue_item, "checksum-v1")]
        assert unchanged == []

    def test_mixed_checksums_force_metadata_refresh(self) -> None:
        """A partially refreshed CUE is reprocessed until every track is current."""
        provider = _make_provider()
        cue_item = self._cue_item("checksum-v1")
        previous_checksums = {
            "checksum-v1",
            cue_metadata_checksum("checksum-v1"),
        }
        items, unchanged, _, _ = self._classify(
            provider,
            cue_item,
            cue_file_checksums={"album.cue": previous_checksums},
        )
        assert items == [(cue_item, min(previous_checksums))]
        assert unchanged == []

    def test_new_cue_has_no_prior_checksum(self) -> None:
        """First-time ingest: prev_checksum is None, item queued for processing."""
        provider = _make_provider()
        cue_item = self._cue_item("checksum-v1")
        items, unchanged, _, _ = self._classify(
            provider,
            cue_item,
            cue_file_checksums={},
        )
        assert items == [(cue_item, None)]
        assert unchanged == []


class TestBrowseCueSheets:
    """Tests for how browse lists folders that contain CUE sheets."""

    @staticmethod
    def _file_item(tmp_path: Path, name: str) -> FileSystemItem:
        """Build a FileSystemItem for a file that already exists under tmp_path."""
        file_path = tmp_path / name
        return FileSystemItem(
            filename=name,
            relative_path=name,
            absolute_path=str(file_path),
            is_dir=False,
            checksum="1",
            file_size=file_path.stat().st_size,
            created_at=1700000000,
        )

    async def _browse(self, tmp_path: Path, names: list[str]) -> list[str]:
        """Browse the folder holding the given files and return the listed item ids."""
        provider = _make_provider(base_path=str(tmp_path))
        items = [self._file_item(tmp_path, name) for name in names]
        provider._scandir = AsyncMock(return_value=items)  # type: ignore[method-assign]
        provider.mass.music.tracks.get_library_item_by_prov_id = AsyncMock(  # type: ignore[method-assign]
            return_value=None
        )
        result = await provider.browse("filesystem_local--test://")
        return [item.item_id for item in result]

    @pytest.mark.asyncio
    async def test_cue_with_missing_audio_is_skipped(self, tmp_path: Path) -> None:
        """A CUE sheet whose audio file is gone adds no tracks and hides nothing."""
        (tmp_path / "album.cue").write_text(SAMPLE_CUE, encoding="utf-8")
        (tmp_path / "01 - Down to the Waterline.flac").write_bytes(b"fake")
        (tmp_path / "02 - Six Blade Knife.flac").write_bytes(b"fake")

        item_ids = await self._browse(
            tmp_path,
            ["album.cue", "01 - Down to the Waterline.flac", "02 - Six Blade Knife.flac"],
        )

        assert item_ids == ["01 - Down to the Waterline.flac", "02 - Six Blade Knife.flac"]

    @pytest.mark.asyncio
    async def test_cue_with_audio_lists_cue_tracks(self, tmp_path: Path) -> None:
        """A CUE sheet with its audio file present lists its tracks and hides the audio file."""
        (tmp_path / "album.cue").write_text(SAMPLE_CUE, encoding="utf-8")
        (tmp_path / "album.flac").write_bytes(b"fake")

        item_ids = await self._browse(tmp_path, ["album.cue", "album.flac"])

        assert item_ids == [make_cue_track_id("album.cue", number) for number in (1, 2, 3)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ext", ["wav", "flac"])
    async def test_per_track_cue_lists_every_track_file(self, tmp_path: Path, ext: str) -> None:
        """A CUE with a FILE entry per track lists every track file and no CUE tracks."""
        (tmp_path / "Bob Dylan.cue").write_text(
            PER_TRACK_CUE.replace(".wav", f".{ext}"), encoding="utf-8"
        )
        (tmp_path / "12 Song to Woody.flac").write_bytes(b"fake")
        (tmp_path / "13 See That My Grave Is Kept Clean.flac").write_bytes(b"fake")

        item_ids = await self._browse(
            tmp_path,
            [
                "Bob Dylan.cue",
                "12 Song to Woody.flac",
                "13 See That My Grave Is Kept Clean.flac",
            ],
        )

        assert item_ids == ["12 Song to Woody.flac", "13 See That My Grave Is Kept Clean.flac"]

    @pytest.mark.asyncio
    async def test_per_track_cue_keeps_its_same_named_track(self, tmp_path: Path) -> None:
        """A CUE with a FILE entry per track does not hide the track that shares its name."""
        (tmp_path / "12 Song to Woody.cue").write_text(
            PER_TRACK_CUE.replace(".wav", ".flac"), encoding="utf-8"
        )
        (tmp_path / "12 Song to Woody.flac").write_bytes(b"fake")
        (tmp_path / "13 See That My Grave Is Kept Clean.flac").write_bytes(b"fake")

        item_ids = await self._browse(
            tmp_path,
            [
                "12 Song to Woody.cue",
                "12 Song to Woody.flac",
                "13 See That My Grave Is Kept Clean.flac",
            ],
        )

        assert item_ids == ["12 Song to Woody.flac", "13 See That My Grave Is Kept Clean.flac"]
