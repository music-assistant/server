"""Tests for linking library items to music providers through MusicBrainz."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from music_assistant_models.enums import ExternalID
from music_assistant_models.errors import (
    MediaNotFoundError,
    RateLimited,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import Album, ProviderMapping, Track

from music_assistant.controllers.music.media.albums import AlbumsController
from music_assistant.controllers.music.media.base import MediaControllerBase
from music_assistant.controllers.music.media.tracks import TracksController
from music_assistant.helpers.compare import set_keep_remasters_apart
from music_assistant.providers.musicbrainz.models import (
    MusicBrainzMedia,
    MusicBrainzRecording,
    MusicBrainzRelation,
    MusicBrainzRelease,
    MusicBrainzTrack,
    MusicBrainzUrl,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

RELEASE_ID = "5d9c6e8a-1c3b-4f2e-9a7d-2b8c4e6f0a11"
RECORDING_ID = "0c1d2e3f-4a5b-4c6d-9e8f-7a6b5c4d3e22"
OTHER_RECORDING_ID = "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c33"
SPOTIFY_ALBUM_URL = "https://open.spotify.com/album/7eyQXxuf2nGj9d2367Gi5f"
TIDAL_ALBUM_URL = "https://tidal.com/album/79280548"
DEEZER_ALBUM_URL = "https://www.deezer.com/album/5169381"
APPLE_ALBUM_URL = "https://music.apple.com/gb/album/in-rainbows/1109714933"
APPLE_TRACK_URL = "https://music.apple.com/gb/album/15-step/1109714933?i=1109714934"
SPOTIFY_TRACK_URL = "https://open.spotify.com/track/2Ex8hBvUhZjXjJpZjJZ0aA"
TIDAL_MAPPING = ProviderMapping(
    item_id="79280548", provider_domain="tidal", provider_instance="tidal_1", available=False
)


# ---------------------------------------------------------------------------
# builders
# ---------------------------------------------------------------------------


def _library_album(item_id: str = "1", *mappings: ProviderMapping) -> Album:
    """Return a library album with the given provider mappings."""
    return Album(
        item_id=item_id,
        provider="library",
        name="In Rainbows",
        provider_mappings=set(mappings),
    )


def _library_track(
    item_id: str,
    number: int,
    *,
    name: str | None = None,
    duration: int = 237,
    disc_number: int = 0,
    isrcs: Sequence[str] = (),
    mbid: str | None = None,
    mappings: Sequence[ProviderMapping] = (),
    looked_up: bool = False,
) -> Track:
    """Return a library album track at the given position."""
    external_ids = {(ExternalID.ISRC, isrc) for isrc in isrcs}
    if mbid:
        external_ids.add((ExternalID.MB_RECORDING, mbid))
    track = Track(
        item_id=item_id,
        provider="library",
        name=name or f"Track {number}",
        duration=duration,
        disc_number=disc_number,
        track_number=number,
        external_ids=external_ids,
        provider_mappings=set(mappings),
    )
    if looked_up:
        track.metadata.last_musicbrainz_lookup = 1
    return track


def _provider_track(
    item_id: str,
    number: int,
    *,
    name: str | None = None,
    duration: int = 237,
    isrcs: Sequence[str] = (),
    instance: str = "spotify_1",
) -> Track:
    """Return a track as a provider lists it on an album."""
    return Track(
        item_id=item_id,
        provider=instance,
        name=name or f"Track {number}",
        duration=duration,
        disc_number=1,
        track_number=number,
        external_ids={(ExternalID.ISRC, isrc) for isrc in isrcs},
        provider_mappings={
            ProviderMapping(
                item_id=item_id,
                provider_domain=instance.split("_", maxsplit=1)[0],
                provider_instance=instance,
            )
        },
    )


def _recording(
    recording_id: str, title: str, length: int | None, *isrcs: str
) -> MusicBrainzRecording:
    """Return a MusicBrainz recording."""
    return MusicBrainzRecording(id=recording_id, title=title, length=length, isrcs=list(isrcs))


def _release(*media: Sequence[MusicBrainzRecording]) -> MusicBrainzRelease:
    """Return a MusicBrainz release with the given recordings, one sequence per medium."""
    return MusicBrainzRelease(
        id=RELEASE_ID,
        title="In Rainbows",
        media=[
            MusicBrainzMedia(
                position=disc,
                track_count=len(recordings),
                tracks=[
                    MusicBrainzTrack(
                        id=f"t-{disc}-{position}",
                        number=str(position),
                        title=recording.title,
                        length=recording.length,
                        position=position,
                        recording=recording,
                    )
                    for position, recording in enumerate(recordings, start=1)
                ],
            )
            for disc, recordings in enumerate(media, start=1)
        ],
    )


def _instance(instance_id: str) -> Mock:
    """Return a loaded, available provider instance stub."""
    instance = Mock()
    instance.instance_id = instance_id
    instance.available = True
    return instance


@dataclass
class _Harness:
    """A media controller under test together with its mocked IO boundaries."""

    ctrl: MediaControllerBase[Any]
    set_provider_mappings: AsyncMock
    merge: AsyncMock
    get_provider_item: AsyncMock

    def stored_mappings(self) -> set[ProviderMapping]:
        """Return the provider mappings the controller persisted."""
        assert self.set_provider_mappings.await_count == 1
        assert self.set_provider_mappings.await_args is not None
        return set(self.set_provider_mappings.await_args.args[1])


@contextmanager
def _harness(
    db_item: Album | Track,
    *,
    loaded: dict[str, list[str]],
    owners: dict[tuple[str, str], str] | None = None,
    owner_mbids: dict[str, str] | None = None,
    provider_errors: dict[str, Exception] | None = None,
    provider_items: dict[str, Track] | None = None,
) -> Iterator[_Harness]:
    """
    Yield the item's controller with every IO boundary mocked.

    :param db_item: The library item under test; also what the controller loads by id.
    :param loaded: Provider instance ids per loaded provider domain.
    :param owners: Library item id per (provider instance, provider item id) already held.
    :param owner_mbids: MusicBrainz release id per holding library item id.
    :param provider_errors: Error the provider raises per provider item id.
    :param provider_items: Track the provider returns per provider item id.
    """
    ctrl: MediaControllerBase[Any]
    if isinstance(db_item, Album):
        ctrl = AlbumsController.__new__(AlbumsController)
    else:
        ctrl = TracksController.__new__(TracksController)
    ctrl.logger = logging.getLogger("test.musicbrainz.linking")
    ctrl.mass = Mock()
    ctrl._db_add_lock = asyncio.Lock()
    ctrl.mass.music.get_provider_instances = Mock(
        side_effect=lambda domain, **_kwargs: [_instance(x) for x in loaded.get(domain, [])]
    )
    ctrl.mass.music.match_provider_instances = Mock(return_value=False)
    ctrl.mass.signal_event = Mock()

    async def _owner(item_id: str, instance: str) -> Album | None:
        if owner_id := (owners or {}).get((instance, item_id)):
            owner = _library_album(owner_id)
            if mbid := (owner_mbids or {}).get(owner_id):
                owner.mbid = mbid
            return owner
        return None

    async def _provider_item(item_id: str, _instance: str, **_kwargs: object) -> Album | Track:
        if error := (provider_errors or {}).get(item_id):
            raise error
        return (provider_items or {}).get(item_id) or _library_album(item_id)

    set_provider_mappings = AsyncMock()
    merge = AsyncMock()
    get_provider_item = AsyncMock(side_effect=_provider_item)
    with patch.multiple(
        ctrl,
        get_library_item_by_prov_id=AsyncMock(side_effect=_owner),
        get_library_item=AsyncMock(return_value=db_item),
        set_provider_mappings=set_provider_mappings,
        _merge_library_items_batched=merge,
        get_provider_item=get_provider_item,
    ):
        yield _Harness(ctrl, set_provider_mappings, merge, get_provider_item)


# ---------------------------------------------------------------------------
# link_musicbrainz_mappings
# ---------------------------------------------------------------------------


async def test_linker_adds_one_mapping_per_linked_provider_not_yet_mapped() -> None:
    """Linked providers get a mapping, except one the item already has (even unavailable)."""
    album = _library_album("1", TIDAL_MAPPING)
    with _harness(
        album, loaded={"spotify": ["spotify_1"], "tidal": ["tidal_1"], "apple_music": []}
    ) as harness:
        added = await harness.ctrl.link_musicbrainz_mappings(
            album, [SPOTIFY_ALBUM_URL, TIDAL_ALBUM_URL, DEEZER_ALBUM_URL]
        )

    assert [(m.provider_domain, m.item_id) for m in added] == [
        ("spotify", "7eyQXxuf2nGj9d2367Gi5f")
    ]
    assert added[0].in_library is False
    assert added[0].available is True
    assert harness.stored_mappings() == {TIDAL_MAPPING, *added}
    harness.get_provider_item.assert_not_awaited()


async def test_linker_drops_a_link_another_library_item_holds() -> None:
    """A linked item that belongs to another library item is neither added nor merged."""
    album = _library_album("1")
    with _harness(
        album,
        loaded={"spotify": ["spotify_1"], "tidal": ["tidal_1"]},
        owners={("spotify_1", "7eyQXxuf2nGj9d2367Gi5f"): "99"},
    ) as harness:
        added = await harness.ctrl.link_musicbrainz_mappings(
            album, [SPOTIFY_ALBUM_URL, TIDAL_ALBUM_URL]
        )

    assert [m.provider_domain for m in added] == ["tidal"]
    assert harness.stored_mappings() == set(added)
    harness.merge.assert_not_awaited()


@pytest.mark.parametrize("owner_mbid", [None, RELEASE_ID])
async def test_linker_merges_the_album_holding_a_link_of_its_release(
    owner_mbid: str | None,
) -> None:
    """An identified album takes in the album holding a linked album of the same release."""
    album = _library_album("1")
    album.mbid = RELEASE_ID
    tidal = ProviderMapping(
        item_id="79280548", provider_domain="tidal", provider_instance="tidal_1"
    )
    with _harness(
        album,
        loaded={"tidal": ["tidal_1"]},
        owners={("tidal_1", "79280548"): "99"},
        owner_mbids={"99": owner_mbid} if owner_mbid else None,
    ) as harness:
        harness.merge.return_value = _library_album("1", tidal)
        added = await harness.ctrl.link_musicbrainz_mappings(album, [TIDAL_ALBUM_URL])

    harness.merge.assert_awaited_once_with(1, 99)
    assert [m.provider_domain for m in added] == ["tidal"]
    assert tidal in album.provider_mappings


async def test_linker_keeps_apart_the_album_holding_a_link_of_another_release() -> None:
    """An album identified as another release keeps the linked album, as does any track."""
    album = _library_album("1")
    album.mbid = RELEASE_ID
    with _harness(
        album,
        loaded={"tidal": ["tidal_1"]},
        owners={("tidal_1", "79280548"): "99"},
        owner_mbids={"99": "0f1e2d3c-4b5a-4968-8776-5a4b3c2d1e00"},
    ) as harness:
        added = await harness.ctrl.link_musicbrainz_mappings(album, [TIDAL_ALBUM_URL])

    assert added == []
    harness.merge.assert_not_awaited()

    track = _library_track("1", 1, mbid=RECORDING_ID)
    with _harness(
        track,
        loaded={"spotify": ["spotify_1"]},
        owners={("spotify_1", "2Ex8hBvUhZjXjJpZjJZ0aA"): "99"},
    ) as harness:
        added = await harness.ctrl.link_musicbrainz_mappings(track, [SPOTIFY_TRACK_URL])

    assert added == []
    harness.merge.assert_not_awaited()


async def test_linker_checks_apple_music_albums_and_trusts_the_other_providers() -> None:
    """An Apple Music album link is verified against the storefront; the rest is trusted."""
    album = _library_album("1")
    loaded = {"spotify": ["spotify_1"], "apple_music": ["apple_music_1"]}
    errors: dict[str, Exception] = {"1109714933": MediaNotFoundError("gone")}
    with _harness(album, loaded=loaded, provider_errors=errors) as harness:
        added = await harness.ctrl.link_musicbrainz_mappings(
            album, [APPLE_ALBUM_URL, SPOTIFY_ALBUM_URL]
        )

    assert [m.provider_domain for m in added] == ["spotify"]
    harness.get_provider_item.assert_awaited_once_with(
        "1109714933", "apple_music_1", allow_fallback=False
    )

    album = _library_album("1")
    with _harness(album, loaded=loaded) as harness:
        added = await harness.ctrl.link_musicbrainz_mappings(
            album, [APPLE_ALBUM_URL, SPOTIFY_ALBUM_URL]
        )

    assert [m.provider_domain for m in added] == ["apple_music", "spotify"]


@pytest.mark.parametrize(
    "error", [RateLimited("slow down", backoff_time=30), ResourceTemporarilyUnavailable("busy")]
)
async def test_linker_treats_an_apple_music_hiccup_as_unverified(error: Exception) -> None:
    """An Apple Music album whose check fails on the provider is not linked, nor merged."""
    album = _library_album("1")
    loaded = {"spotify": ["spotify_1"], "apple_music": ["apple_music_1"]}
    with _harness(album, loaded=loaded, provider_errors={"1109714933": error}) as harness:
        added = await harness.ctrl.link_musicbrainz_mappings(
            album, [APPLE_ALBUM_URL, SPOTIFY_ALBUM_URL]
        )

    assert [m.provider_domain for m in added] == ["spotify"]
    harness.merge.assert_not_awaited()


async def test_linker_trusts_apple_music_track_links() -> None:
    """Only albums are checked on Apple Music; a track link is taken as is."""
    track = _library_track("1", 1)
    with _harness(
        track, loaded={"apple_music": ["apple_music_1"], "spotify": ["spotify_1"]}
    ) as harness:
        added = await harness.ctrl.link_musicbrainz_mappings(
            track, [APPLE_TRACK_URL, SPOTIFY_TRACK_URL]
        )

    assert [m.provider_domain for m in added] == ["apple_music", "spotify"]
    harness.get_provider_item.assert_not_awaited()


@pytest.mark.parametrize(
    ("keep_apart", "linked_title", "expected_domains"),
    [
        (False, "Song - Remastered 2009", ["spotify"]),
        (True, "Song - Remastered 2009", []),
        (True, "Song", ["spotify"]),
    ],
    ids=["setting_off", "remaster_kept_apart", "same_version"],
)
async def test_linker_checks_the_version_of_a_track_link_while_remasters_are_kept_apart(
    keep_apart: bool, linked_title: str, expected_domains: list[str]
) -> None:
    """A recording also covers its remasters, so a linked copy has to carry the same version."""
    set_keep_remasters_apart(keep_apart)
    spotify_id = SPOTIFY_TRACK_URL.rsplit("/", maxsplit=1)[-1]
    track = _library_track("1", 1, name="Song", isrcs=["GBUM71029604"], mbid=RECORDING_ID)
    linked_track = _provider_track(spotify_id, 1, name=linked_title, isrcs=["GBUM71029604"])
    with _harness(
        track, loaded={"spotify": ["spotify_1"]}, provider_items={spotify_id: linked_track}
    ) as harness:
        added = await harness.ctrl.link_musicbrainz_mappings(track, [SPOTIFY_TRACK_URL])

    assert [m.provider_domain for m in added] == expected_domains
    # with the setting off a link is taken as is, without asking the provider
    assert harness.get_provider_item.await_count == int(keep_apart)


async def test_unclaimed_mappings_never_merge_library_items() -> None:
    """Adding mappings never merges: one held by another item is dropped, the rest added."""
    track = _library_track("1", 1)
    free = ProviderMapping(item_id="free", provider_domain="tidal", provider_instance="tidal_1")
    taken = ProviderMapping(item_id="taken", provider_domain="deezer", provider_instance="deezer_1")
    with _harness(track, loaded={}, owners={("deezer_1", "taken"): "7"}) as harness:
        added = await harness.ctrl.add_unclaimed_provider_mappings("1", [taken, free])

    assert added == [free]
    assert harness.stored_mappings() == {free}
    harness.merge.assert_not_awaited()


async def test_unclaimed_mappings_are_checked_and_written_under_the_add_lock() -> None:
    """Ownership is checked and the mappings written while the add lock is held throughout."""
    track = _library_track("1", 1)
    free = ProviderMapping(item_id="free", provider_domain="tidal", provider_instance="tidal_1")
    taken = ProviderMapping(item_id="taken", provider_domain="deezer", provider_instance="deezer_1")
    locked_during: list[bool] = []
    with _harness(track, loaded={}, owners={("deezer_1", "taken"): "7"}) as harness:
        lock = harness.ctrl._db_add_lock
        owner_lookup = harness.ctrl.get_library_item_by_prov_id
        assert isinstance(owner_lookup, AsyncMock)
        owner_side_effect = owner_lookup.side_effect

        async def _owner_under_lock(item_id: str, instance: str) -> Album | None:
            locked_during.append(lock.locked())
            return cast("Album | None", await owner_side_effect(item_id, instance))

        owner_lookup.side_effect = _owner_under_lock
        harness.set_provider_mappings.side_effect = lambda *_args: locked_during.append(
            lock.locked()
        )

        added = await harness.ctrl.add_unclaimed_provider_mappings("1", [taken, free])

    assert added == [free]
    assert locked_during == [True, True, True]
    assert harness.stored_mappings() == {free}
    harness.merge.assert_not_awaited()
    assert not lock.locked()


async def test_unclaimed_mappings_are_copied_to_the_other_instances_of_a_service() -> None:
    """A new mapping is written for every loaded instance of its service, available or not."""
    track = _library_track("1", 1)
    new = ProviderMapping(item_id="x", provider_domain="spotify", provider_instance="spotify_1")
    with _harness(track, loaded={"spotify": ["spotify_1", "spotify_2"]}, owners={}) as harness:
        added = await harness.ctrl.add_unclaimed_provider_mappings("1", [new])

    copy_ = ProviderMapping(item_id="x", provider_domain="spotify", provider_instance="spotify_2")
    assert added == [new, copy_]
    assert harness.stored_mappings() == {new, copy_}
    instances = harness.ctrl.mass.music.get_provider_instances
    assert isinstance(instances, Mock)
    instances.assert_called_with("spotify", return_unavailable=True)


async def test_unclaimed_mappings_drop_the_whole_service_group_when_a_copy_is_claimed() -> None:
    """When another item holds the mapping on a sibling instance, no instance of it is linked."""
    track = _library_track("1", 1)
    new = ProviderMapping(item_id="x", provider_domain="spotify", provider_instance="spotify_1")
    other = ProviderMapping(item_id="y", provider_domain="tidal", provider_instance="tidal_1")
    with _harness(
        track, loaded={"spotify": ["spotify_1", "spotify_2"]}, owners={("spotify_2", "x"): "7"}
    ) as harness:
        added = await harness.ctrl.add_unclaimed_provider_mappings("1", [new, other])

    assert added == [other]
    assert harness.stored_mappings() == {other}
    harness.merge.assert_not_awaited()


# ---------------------------------------------------------------------------
# link_album_tracks
# ---------------------------------------------------------------------------


@dataclass
class _AlbumHarness:
    """An albums controller whose library tracks and provider tracklists are mocked."""

    ctrl: AlbumsController
    tracks: Mock
    provider_album_tracks: AsyncMock

    def updated_tracks(self) -> list[Track]:
        """Return the library tracks persisted by the release step."""
        return [call.args[1] for call in self.tracks.update_item_in_library.await_args_list]

    def linked(self) -> list[tuple[str, set[str]]]:
        """Return (library track id, provider item ids) per provider link made."""
        return [
            (call.args[0], {m.item_id for m in call.args[1]})
            for call in self.tracks.add_unclaimed_provider_mappings.await_args_list
        ]


SPOTIFY_ALBUM = ProviderMapping(
    item_id="sp-album", provider_domain="spotify", provider_instance="spotify_1"
)
TIDAL_ALBUM = ProviderMapping(
    item_id="td-album", provider_domain="tidal", provider_instance="tidal_1"
)


@contextmanager
def _album_harness(
    provider_tracks: dict[str, list[Track] | Exception] | None = None,
) -> Iterator[_AlbumHarness]:
    """
    Yield an albums controller with the provider tracklists and the track writes mocked.

    :param provider_tracks: Provider tracklist (or error to raise) per provider album id.
    """
    ctrl = AlbumsController.__new__(AlbumsController)
    ctrl.logger = logging.getLogger("test.musicbrainz.linking")
    ctrl._logged_hints = set()
    ctrl.mass = Mock()
    ctrl.mass.music.database.deferred_commit = MagicMock()
    ctrl.mass.music.tracks.update_item_in_library = AsyncMock()
    ctrl.mass.music.tracks.merge_recording_duplicates = AsyncMock(return_value=set())
    ctrl.mass.music.tracks.add_unclaimed_provider_mappings = AsyncMock()

    async def _tracklist(item_id: str, _instance: str) -> list[Track]:
        result = (provider_tracks or {}).get(item_id, [])
        if isinstance(result, Exception):
            raise result
        return result

    provider_album_tracks = AsyncMock(side_effect=_tracklist)
    with patch.object(ctrl, "_get_provider_album_tracks", provider_album_tracks):
        yield _AlbumHarness(ctrl, ctrl.mass.music.tracks, provider_album_tracks)


async def test_release_tracks_fill_recording_ids_isrcs_and_marker_by_position() -> None:
    """Library tracks at the release's positions get its recording id, ISRCs and the marker."""
    db_tracks = [_library_track("t1", 1), _library_track("t2", 2, disc_number=1)]
    release = _release(
        [
            _recording(RECORDING_ID, "Track 1", 238000, "GBSTK0700001", "GBSTK0700002"),
            _recording(OTHER_RECORDING_ID, "Track 2", None),
        ]
    )
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    updated = harness.updated_tracks()
    assert [track.item_id for track in updated] == ["t1", "t2"]
    assert updated[0].mbid == RECORDING_ID
    assert {v for k, v in updated[0].external_ids if k == ExternalID.ISRC} == {
        "GBSTK0700001",
        "GBSTK0700002",
    }
    assert updated[1].mbid == OTHER_RECORDING_ID
    assert all(track.metadata.last_musicbrainz_lookup is not None for track in updated)


@pytest.mark.parametrize("on_musicbrainz", [False, True])
async def test_release_tracks_log_the_isrcs_musicbrainz_lacks_once(
    caplog: pytest.LogCaptureFixture, on_musicbrainz: bool
) -> None:
    """The ISRCs MusicBrainz lacks are logged once, numbered across the release's mediums."""
    caplog.set_level(logging.DEBUG, logger="test.musicbrainz.linking")
    db_tracks = [
        _library_track("t1", 1, isrcs=["GBSTK0700001"]),
        _library_track("t2", 2, isrcs=["GBSTK0700002"]),
        _library_track("d2", 1, disc_number=2, isrcs=["GBSTK0700003"]),
    ]
    release = _release(
        [
            _recording(RECORDING_ID, "Track 1", None, "GBSTK0700001"),
            _recording(OTHER_RECORDING_ID, "Track 2", None, *(["GBSTK0700002"] * on_musicbrainz)),
        ],
        [
            _recording(
                "7f6e5d4c-3b2a-4c1d-8e0f-a1b2c3d4e5f6",
                "Track 1",
                None,
                "GBSTK0700003" if on_musicbrainz else "GBSTK0700009",
            )
        ],
    )
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    hints = [(x.levelno, x.getMessage()) for x in caplog.records if "MagicISRC" in x.getMessage()]
    expected = (
        'Album "In Rainbows" has ISRCs MusicBrainz lacks, add them all at once with MagicISRC: '
        f"https://magicisrc.kepstin.ca/?mbid={release.id}&isrc2=GBSTK0700002&isrc3=GBSTK0700003"
    )
    assert hints == ([] if on_musicbrainz else [(logging.DEBUG, expected)])


async def test_release_tracks_skip_a_length_or_title_mismatch() -> None:
    """A recording that is 20 seconds off or named differently is not the library track."""
    db_tracks = [_library_track("t1", 1, duration=200), _library_track("t2", 2)]
    release = _release(
        [_recording(RECORDING_ID, "Track 1", 220000), _recording(OTHER_RECORDING_ID, "Other", None)]
    )
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    assert harness.updated_tracks() == []


async def test_release_tracks_match_a_movement_title_by_a_shared_isrc() -> None:
    """A track titled by its movement alone is the recording at its position sharing its ISRC."""
    db_tracks = [
        _library_track("t1", 1, name="I. Allegro con brio", isrcs=["DEF058130201"]),
        _library_track("t2", 2, name="II. Andante con moto", duration=200, isrcs=["DEF058130202"]),
    ]
    release = _release(
        [
            _recording(
                RECORDING_ID,
                "Symphony no. 5 in C minor, op. 67: I. Allegro con brio",
                238000,
                "DEF058130201",
            ),
            # the same ISRC but 20 seconds longer is not the track
            _recording(
                OTHER_RECORDING_ID,
                "Symphony no. 5 in C minor, op. 67: II. Andante con moto",
                220000,
                "DEF058130202",
            ),
        ]
    )
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    assert [(track.item_id, track.mbid) for track in harness.updated_tracks()] == [
        ("t1", RECORDING_ID)
    ]


async def test_release_tracks_keep_an_existing_recording_id() -> None:
    """A recording id the library track already carries wins, its ISRCs are still filled in."""
    db_tracks = [_library_track("t1", 1, mbid=OTHER_RECORDING_ID)]
    release = _release([_recording(RECORDING_ID, "Track 1", 237000, "GBSTK0700001")])
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    (updated,) = harness.updated_tracks()
    assert updated.mbid == OTHER_RECORDING_ID
    assert (ExternalID.ISRC, "GBSTK0700001") in updated.external_ids


def _retitled_release(
    release_title: str, recording: MusicBrainzRecording, length: int | None
) -> MusicBrainzRelease:
    """Return a one-track release whose track is titled differently from its recording."""
    release = _release([recording])
    release_track = release.media[0].tracks[0]
    release_track.title = release_title
    release_track.length = length
    return release


async def test_release_title_matches_when_recording_title_differs() -> None:
    """A track named as on the release, with a length that agrees, is that release's recording."""
    db_tracks = [_library_track("t1", 1, name="Running Up That Hill")]
    release = _retitled_release(
        "Running Up That Hill", _recording(RECORDING_ID, "Studio Alternate Title", None), 237000
    )
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    assert [(track.item_id, track.mbid) for track in harness.updated_tracks()] == [
        ("t1", RECORDING_ID)
    ]


@pytest.mark.parametrize(
    ("release_title", "track_name", "length"),
    [
        pytest.param("Running Up That Hill", "Running Up That Hill", None, id="unknown-length"),
        pytest.param("Running Up That Hill", "Running Up That Hill", 260000, id="length-differs"),
        pytest.param("Running Up That Mill", "Running Up That Hill", 237000, id="near-title"),
    ],
)
async def test_release_tracks_need_the_release_title_and_an_agreeing_length(
    release_title: str, track_name: str, length: int | None
) -> None:
    """A near title, a differing length or an unknown length is not evidence of the recording."""
    db_tracks = [_library_track("t1", 1, name=track_name)]
    release = _retitled_release(
        release_title, _recording(RECORDING_ID, "Studio Alternate Title", None), length
    )
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    assert harness.updated_tracks() == []


async def test_release_title_does_not_replace_another_tagged_recording_id() -> None:
    """A track tagged with another recording keeps its id and gains none of the recording's ISRCs."""
    db_tracks = [_library_track("t1", 1, name="Running Up That Hill", mbid=OTHER_RECORDING_ID)]
    release = _retitled_release(
        "Running Up That Hill",
        _recording(RECORDING_ID, "Studio Alternate Title", None, "GBSTK0700001"),
        237000,
    )
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    assert harness.updated_tracks() == []
    assert db_tracks[0].mbid == OTHER_RECORDING_ID
    assert (ExternalID.ISRC, "GBSTK0700001") not in db_tracks[0].external_ids


async def test_release_title_matches_a_track_tagged_with_the_same_recording_id() -> None:
    """A track already tagged with the release's own recording id matches by the release title."""
    db_tracks = [_library_track("t1", 1, name="Running Up That Hill", mbid=RECORDING_ID)]
    release = _retitled_release(
        "Running Up That Hill",
        _recording(RECORDING_ID, "Studio Alternate Title", None, "GBSTK0700001"),
        237000,
    )
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    (updated,) = harness.updated_tracks()
    assert (ExternalID.ISRC, "GBSTK0700001") in updated.external_ids


async def test_release_tracks_are_matched_per_disc() -> None:
    """On a multi-disc release each disc's first track gets its own recording."""
    db_tracks = [
        _library_track("d1", 1, name="Opener", disc_number=1),
        _library_track("d2", 1, name="Closer", disc_number=2),
    ]
    release = _release(
        [_recording(RECORDING_ID, "Opener", None)], [_recording(OTHER_RECORDING_ID, "Closer", None)]
    )
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    assert [(track.item_id, track.mbid) for track in harness.updated_tracks()] == [
        ("d1", RECORDING_ID),
        ("d2", OTHER_RECORDING_ID),
    ]


async def test_release_tracks_without_a_disc_number_match_the_first_disc() -> None:
    """A digital single-disc library track stored as disc 0 is a track of medium 1."""
    db_tracks = [_library_track("t1", 1, disc_number=0)]
    release = _release([_recording(RECORDING_ID, "Track 1", None)])
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    (updated,) = harness.updated_tracks()
    assert updated.mbid == RECORDING_ID


async def test_release_tracks_that_gain_nothing_are_not_rewritten() -> None:
    """A track that already carries the recording's ids is only written once, for its marker."""
    release = _release([_recording(RECORDING_ID, "Track 1", None, "GBSTK0700001")])
    complete = _library_track("t1", 1, isrcs=["GBSTK0700001"], mbid=RECORDING_ID)
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), [complete], release)
    (updated,) = harness.updated_tracks()
    assert updated.metadata.last_musicbrainz_lookup is not None

    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), [complete], release)
    harness.tracks.update_item_in_library.assert_not_awaited()


SPOTIFY_TRACK = ProviderMapping(
    item_id="sp", provider_domain="spotify", provider_instance="spotify_1"
)
THIRD_RECORDING_ID = "7f6e5d4c-3b2a-4c1d-8e0f-a1b2c3d4e5f6"


def _two_disc_release() -> MusicBrainzRelease:
    """Return a release of two mediums whose titles name the work as well as the movement."""
    return _release(
        [
            _recording(RECORDING_ID, "Symphony no. 5: I. Allegro con brio", 442000),
            _recording(OTHER_RECORDING_ID, "Symphony no. 5: II. Andante con moto", 590000),
        ],
        [_recording(THIRD_RECORDING_ID, "Symphony no. 5: III. Allegro", 312000)],
    )


def _service_tracks(*durations: int, numbers: Sequence[int] = (1, 2, 3)) -> list[Track]:
    """Return a streaming service's tracks of the album on one disc, titled with the composer."""
    return [
        _library_track(
            f"t{number}",
            number,
            name=f"Beethoven: Symphony No. 5: Movement {number}",
            duration=duration,
            disc_number=1,
            mappings=[SPOTIFY_TRACK],
        )
        for number, duration in zip(numbers, durations, strict=True)
    ]


async def test_release_tracks_of_a_service_album_lining_up_match_in_order() -> None:
    """A service's tracks matching the release in count and every length take its recordings."""
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(
            _library_album(), _service_tracks(440, 593, 311), _two_disc_release()
        )

    assert [(track.item_id, track.mbid) for track in harness.updated_tracks()] == [
        ("t1", RECORDING_ID),
        ("t2", OTHER_RECORDING_ID),
        ("t3", THIRD_RECORDING_ID),
    ]


@pytest.mark.parametrize(
    "db_tracks",
    [
        pytest.param(_service_tracks(440, 593, 340), id="one length off"),
        pytest.param(_service_tracks(440, 593, 0), id="one length unknown"),
        pytest.param(_service_tracks(440, 593, numbers=(1, 2)), id="fewer tracks"),
        pytest.param(_service_tracks(440, 593, 311, numbers=(1, 2, 4)), id="numbering gap"),
    ],
)
async def test_release_tracks_of_a_service_album_not_lining_up_need_their_titles(
    db_tracks: list[Track],
) -> None:
    """A service whose tracks differ from the release in count, length or numbering keeps the title check."""
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, _two_disc_release())

    assert harness.updated_tracks() == []


async def test_release_tracks_in_order_win_over_a_repeated_title_at_the_same_position() -> None:
    """A service splitting the discs elsewhere keeps the order match where a title repeats."""
    release = _release(
        [
            _recording(RECORDING_ID, "Aria", 180000),
            _recording(OTHER_RECORDING_ID, "Variatio 1", 120000),
        ],
        [_recording(THIRD_RECORDING_ID, "Variatio 1", 125000)],
    )
    db_tracks = [
        _library_track("t1", 1, name="Aria", duration=180, disc_number=1, mappings=[SPOTIFY_TRACK]),
        _library_track(
            "t2", 1, name="Variatio 1", duration=120, disc_number=2, mappings=[SPOTIFY_TRACK]
        ),
        _library_track(
            "t3", 2, name="Variatio 1", duration=125, disc_number=2, mappings=[SPOTIFY_TRACK]
        ),
    ]
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, release)

    assert [(track.item_id, track.mbid) for track in harness.updated_tracks()] == [
        ("t1", RECORDING_ID),
        ("t2", OTHER_RECORDING_ID),
        ("t3", THIRD_RECORDING_ID),
    ]


async def test_release_tracks_also_from_local_files_are_not_matched_in_order() -> None:
    """A streaming track that is also a local file keeps the title check, as its tags number it."""
    local_file = ProviderMapping(
        item_id="f", provider_domain="filesystem_local", provider_instance="filesystem_local_1"
    )
    db_tracks = _service_tracks(440, 593, 311)
    db_tracks[0].provider_mappings.add(local_file)
    streaming = {"spotify_1": Mock(is_streaming_provider=True)}
    providers = Mock(
        side_effect=lambda instance, **_: streaming.get(instance, Mock(is_streaming_provider=False))
    )
    with _album_harness() as harness, patch.object(harness.ctrl.mass, "get_provider", providers):
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, _two_disc_release())

    assert harness.updated_tracks() == []


async def test_release_tracks_in_order_keep_another_recording_id() -> None:
    """A track holding another recording id is left alone by the order match."""
    db_tracks = _service_tracks(440, 593, 311)
    db_tracks[1].mbid = "5a4f3e2d-1c0b-4a9f-8e7d-6c5b4a3f2e11"
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(_library_album(), db_tracks, _two_disc_release())

    assert [track.item_id for track in harness.updated_tracks()] == ["t1", "t3"]


async def test_release_tracks_of_local_files_are_not_matched_in_order() -> None:
    """Local files keep the title check, as their tags carry their own recording ids."""
    local_files = Mock(return_value=Mock(is_streaming_provider=False))
    with _album_harness() as harness, patch.object(harness.ctrl.mass, "get_provider", local_files):
        await harness.ctrl.link_album_tracks(
            _library_album(), _service_tracks(440, 593, 311), _two_disc_release()
        )

    assert harness.updated_tracks() == []


SPOTIFY_LINKED_ALBUM = ProviderMapping(
    item_id="7eyQXxuf2nGj9d2367Gi5f", provider_domain="spotify", provider_instance="spotify_1"
)
TIDAL_LINKED_ALBUM = ProviderMapping(
    item_id="79280548", provider_domain="tidal", provider_instance="tidal_1"
)


def _linking_release(*links: str) -> MusicBrainzRelease:
    """Return the two disc release with the given streaming album links."""
    release = _two_disc_release()
    release.relations = [
        MusicBrainzRelation(type="free streaming", url=MusicBrainzUrl(resource=link))
        for link in links
    ]
    return release


def _length_hints(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    """Return the level and text of the logged hints about differing track lengths."""
    return [(x.levelno, x.getMessage()) for x in caplog.records if "lengths" in x.getMessage()]


@pytest.mark.parametrize(
    ("durations", "hint_tracks"),
    [
        pytest.param((440, 593, 340), "3", id="one length off"),
        pytest.param((440, 593, 0), None, id="one length unknown"),
        pytest.param((300, 593, 340), "1, 3", id="two lengths off"),
    ],
)
async def test_release_tracks_of_a_linked_service_album_match_in_order_whatever_the_lengths(
    caplog: pytest.LogCaptureFixture, durations: tuple[int, ...], hint_tracks: str | None
) -> None:
    """The release linking the album on a service matches its tracks in order, lengths or not."""
    caplog.set_level(logging.DEBUG, logger="test.musicbrainz.linking")
    album = _library_album("1", SPOTIFY_LINKED_ALBUM)
    release = _linking_release(SPOTIFY_ALBUM_URL)
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(
            album, _service_tracks(*durations), release, link_providers=False
        )

    assert [(track.item_id, track.mbid) for track in harness.updated_tracks()[:3]] == [
        ("t1", RECORDING_ID),
        ("t2", OTHER_RECORDING_ID),
        ("t3", THIRD_RECORDING_ID),
    ]
    expected = (
        []
        if hint_tracks is None
        else [
            (
                logging.DEBUG,
                'MusicBrainz links album "In Rainbows" on spotify to release '
                f"https://musicbrainz.org/release/{release.id}, but the lengths of tracks "
                f"{hint_tracks} (counted across discs) differ; if spotify plays another "
                "version, remove the link from the release",
            )
        ]
    )
    assert _length_hints(caplog) == expected


async def test_release_tracks_of_a_linked_service_album_need_the_release_track_count() -> None:
    """A linked service holding fewer tracks than the release keeps the title check."""
    album = _library_album("1", SPOTIFY_LINKED_ALBUM)
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(
            album,
            _service_tracks(440, 593, numbers=(1, 2)),
            _linking_release(SPOTIFY_ALBUM_URL),
            link_providers=False,
        )

    assert harness.updated_tracks() == []


async def test_release_tracks_count_only_the_link_of_the_same_service(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The release linking the album on one service says nothing about its tracks on another."""
    caplog.set_level(logging.DEBUG, logger="test.musicbrainz.linking")
    album = _library_album("1", SPOTIFY_LINKED_ALBUM, TIDAL_LINKED_ALBUM)
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(
            album,
            _service_tracks(440, 593, 340),
            _linking_release(TIDAL_ALBUM_URL),
            link_providers=False,
        )

    assert harness.updated_tracks() == []
    ((_, hint),) = _length_hints(caplog)
    assert hint.startswith('Album "In Rainbows" on spotify has the track count')


async def test_release_tracks_without_a_link_need_every_length_to_agree(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One length off leaves an unlinked service's tracks to the title check, with a hint."""
    caplog.set_level(logging.DEBUG, logger="test.musicbrainz.linking")
    release = _two_disc_release()
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(
            _library_album(), _service_tracks(440, 593, 340), release
        )

    assert harness.updated_tracks() == []
    assert _length_hints(caplog) == [
        (
            logging.DEBUG,
            'Album "In Rainbows" on spotify has the track count of MusicBrainz release '
            f"https://musicbrainz.org/release/{release.id}, but the lengths of tracks 3 (counted "
            "across discs) differ; it may be another edition on spotify or a wrong length on "
            "MusicBrainz, compare with another service",
        )
    ]


async def test_release_tracks_without_a_link_log_no_hint_for_an_unknown_length(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A length unknown on either side is no difference, so nothing is logged."""
    caplog.set_level(logging.DEBUG, logger="test.musicbrainz.linking")
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(
            _library_album(), _service_tracks(440, 593, 0), _two_disc_release()
        )

    assert harness.updated_tracks() == []
    assert _length_hints(caplog) == []


async def test_release_tracks_compare_the_length_on_the_release() -> None:
    """The length a track has on the release counts, not the length of its recording."""
    release = _release([_recording(RECORDING_ID, "Track 1", 237000)])
    release.media[0].tracks[0].length = 300000
    with _album_harness() as harness:
        await harness.ctrl.link_album_tracks(
            _library_album(), [_library_track("t1", 1, duration=300)], release
        )

    (updated,) = harness.updated_tracks()
    assert updated.mbid == RECORDING_ID


async def test_provider_tracks_are_matched_by_isrc_before_position() -> None:
    """A shared ISRC links a provider track whatever its position; the rest by position."""
    db_tracks = [
        _library_track("t1", 1, isrcs=["GBSTK0700001"]),
        _library_track("t2", 2, isrcs=["GBSTK0700002"]),
        _library_track("t3", 3),
    ]
    provider_tracks = [
        # the provider lists the first two tracks in the other order
        _provider_track("sp-2", 1, name="Track 2", isrcs=["GBSTK0700002"]),
        _provider_track("sp-1", 2, name="Track 1", isrcs=["GBSTK0700001"]),
        _provider_track("sp-3", 3),
    ]
    with _album_harness({"sp-album": provider_tracks}) as harness:
        await harness.ctrl.link_album_tracks(_library_album("1", SPOTIFY_ALBUM), db_tracks, None)

    assert harness.linked() == [("t1", {"sp-1"}), ("t2", {"sp-2"}), ("t3", {"sp-3"})]
    harness.provider_album_tracks.assert_awaited_once_with("sp-album", "spotify_1")


async def test_local_server_tracklists_are_left_alone() -> None:
    """A local server pushes its own track mappings when it syncs, so its tracklist is not fetched."""
    plex_album = ProviderMapping(
        item_id="plex-album", provider_domain="plex", provider_instance="plex_1"
    )
    db_tracks = [_library_track("t1", 1)]
    local_server = Mock()
    local_server.is_streaming_provider = False
    with (
        _album_harness({"plex-album": [_provider_track("px-1", 1)]}) as harness,
        patch.object(harness.ctrl.mass, "get_provider", return_value=local_server),
    ):
        await harness.ctrl.link_album_tracks(_library_album("1", plex_album), db_tracks, None)

    harness.provider_album_tracks.assert_not_awaited()
    assert harness.linked() == []


async def test_provider_tracks_sharing_an_isrc_still_need_a_close_duration() -> None:
    """A reused ISRC does not link a provider track whose length is far off."""
    db_tracks = [_library_track("t1", 1, isrcs=["GBSTK0700001"])]
    provider_tracks = [
        _provider_track("sp-9", 9, name="Something Else", isrcs=["GBSTK0700001"], duration=600)
    ]
    with _album_harness({"sp-album": provider_tracks}) as harness:
        await harness.ctrl.link_album_tracks(_library_album("1", SPOTIFY_ALBUM), db_tracks, None)

    assert harness.linked() == []


async def test_provider_tracks_by_position_need_a_close_duration_and_title() -> None:
    """Without an ISRC, a provider track must sit at the position with the same name and length."""
    db_tracks = [_library_track("t1", 1), _library_track("t2", 2), _library_track("t3", 3)]
    provider_tracks = [
        _provider_track("sp-1", 1, duration=243),
        _provider_track("sp-2", 2, duration=260),
        _provider_track("sp-3", 3, name="Another Track"),
    ]
    with _album_harness({"sp-album": provider_tracks}) as harness:
        await harness.ctrl.link_album_tracks(_library_album("1", SPOTIFY_ALBUM), db_tracks, None)

    assert harness.linked() == [("t1", {"sp-1"})]


async def test_provider_tracks_ignore_a_placeholder_isrc() -> None:
    """An invalid ISRC both sides carry, such as "unknown", never links two tracks."""
    db_tracks = [_library_track("t1", 1, isrcs=["unknown"])]
    provider_tracks = [_provider_track("sp-2", 2, name="Another Track", isrcs=["unknown"])]
    with _album_harness({"sp-album": provider_tracks}) as harness:
        await harness.ctrl.link_album_tracks(_library_album("1", SPOTIFY_ALBUM), db_tracks, None)

    assert harness.linked() == []


async def test_provider_tracks_skip_a_library_track_already_mapped_to_the_provider() -> None:
    """A library track the provider is already mapped for is left alone."""
    mapped = ProviderMapping(
        item_id="sp-old", provider_domain="spotify", provider_instance="spotify_2"
    )
    db_tracks = [_library_track("t1", 1, mappings=[mapped]), _library_track("t2", 2)]
    provider_tracks = [_provider_track("sp-1", 1), _provider_track("sp-2", 2)]
    with _album_harness({"sp-album": provider_tracks}) as harness:
        await harness.ctrl.link_album_tracks(_library_album("1", SPOTIFY_ALBUM), db_tracks, None)

    assert harness.linked() == [("t2", {"sp-2"})]


async def test_provider_tracklists_are_only_fetched_while_a_track_lacks_the_provider() -> None:
    """An album provider every track is mapped to is done; one some track lacks is fetched."""
    spotify_track = ProviderMapping(
        item_id="sp-1", provider_domain="spotify", provider_instance="spotify_1"
    )
    tidal_track = ProviderMapping(
        item_id="td-1", provider_domain="tidal", provider_instance="tidal_1"
    )
    album = _library_album("1", SPOTIFY_ALBUM, TIDAL_ALBUM)
    db_tracks = [
        _library_track("t1", 1, mappings=[spotify_track, tidal_track]),
        _library_track("t2", 2, mappings=[spotify_track]),
    ]
    provider_tracks: dict[str, list[Track] | Exception] = {
        "sp-album": [_provider_track("sp-1", 1), _provider_track("sp-2", 2)],
        "td-album": [
            _provider_track("td-1", 1, instance="tidal_1"),
            _provider_track("td-2", 2, instance="tidal_1"),
        ],
    }
    with _album_harness(provider_tracks) as harness:
        await harness.ctrl.link_album_tracks(album, db_tracks, None)

    harness.provider_album_tracks.assert_awaited_once_with("td-album", "tidal_1")
    assert harness.linked() == [("t2", {"td-2"})]

    db_tracks[1].provider_mappings.add(tidal_track)
    with _album_harness(provider_tracks) as harness:
        await harness.ctrl.link_album_tracks(album, db_tracks, None)

    harness.provider_album_tracks.assert_not_awaited()


async def test_provider_tracklist_failure_skips_that_provider_only() -> None:
    """A provider whose tracklist cannot be fetched is skipped; the next provider still links."""
    db_tracks = [_library_track("t1", 1)]
    provider_tracks: dict[str, list[Track] | Exception] = {
        "sp-album": RateLimited("slow down", backoff_time=30),
        "td-album": [_provider_track("td-1", 1, instance="tidal_1")],
    }
    with _album_harness(provider_tracks) as harness:
        await harness.ctrl.link_album_tracks(
            _library_album("1", SPOTIFY_ALBUM, TIDAL_ALBUM), db_tracks, None
        )

    assert harness.linked() == [("t1", {"td-1"})]


async def test_link_album_tracks_without_library_tracks_does_nothing() -> None:
    """An album without library tracks has nothing to carry its identity over to."""
    release = _release([_recording(RECORDING_ID, "Track 1", None)])
    with _album_harness({"sp-album": [_provider_track("sp-1", 1)]}) as harness:
        await harness.ctrl.link_album_tracks(_library_album("1", SPOTIFY_ALBUM), [], release)

    harness.provider_album_tracks.assert_not_awaited()
    assert harness.updated_tracks() == []
