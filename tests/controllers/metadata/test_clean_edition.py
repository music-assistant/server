"""Tests that refreshing an explicit album undoes its link to the clean edition."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import AlbumType, ExternalID, MediaType, ProviderType
from music_assistant_models.errors import MediaNotFoundError, ResourceTemporarilyUnavailable
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    ItemMapping,
    MediaItemMetadata,
    ProviderMapping,
    Track,
)
from music_assistant_models.provider import ProviderManifest
from music_assistant_models.unique_list import UniqueList

from music_assistant.controllers.metadata import MetaDataController
from music_assistant.mass import MusicAssistant
from music_assistant.models.music_provider import MusicProvider
from music_assistant.providers.musicbrainz.api_client import MusicBrainzAPIClient
from music_assistant.providers.musicbrainz.models import (
    MusicBrainzArtist,
    MusicBrainzArtistCredit,
    MusicBrainzBarcodeRelease,
    MusicBrainzMedia,
    MusicBrainzRecording,
    MusicBrainzRelation,
    MusicBrainzRelease,
    MusicBrainzReleaseGroup,
    MusicBrainzTrack,
    MusicBrainzUrl,
)
from music_assistant.providers.musicbrainz.provider import MusicbrainzProvider

# the album and ids of support issue #7580
ALBUM_NAME = "Chocolate Starfish and the Hot Dog Flavored Water"
ARTIST_NAME = "Limp Bizkit"
YTMUSIC = "ytmusic--test"
SPOTIFY = "spotify--test"
DEEZER = "deezer--test"
FS = "filesystem_local--test"
YTMUSIC_ALBUM = "MPREb_isdHayivN53"
GROUP_ID = "5a0f2f0c-3a0b-3c5b-8d0a-0d6f1b8c7e11"


@dataclass
class _Edition:
    """An edition of the album: its MusicBrainz release and its album on Spotify."""

    release_id: str
    spotify_album: str
    spotify_tracks: tuple[str, str]
    recordings: tuple[str, str]
    isrcs: tuple[str, str]
    barcode: str
    asin: str
    disambiguation: str
    date: str
    explicit: bool
    extra_urls: list[str] = field(default_factory=list)

    def release(self) -> MusicBrainzRelease:
        """Return the edition as MusicBrainz has it."""
        return MusicBrainzRelease(
            id=self.release_id,
            title=ALBUM_NAME,
            status="Official",
            date=self.date,
            disambiguation=self.disambiguation,
            barcode=self.barcode,
            asin=self.asin,
            artist_credit=_credit(),
            release_group=_group(),
            relations=[
                MusicBrainzRelation(type="streaming", url=MusicBrainzUrl(resource=url))
                for url in (
                    f"https://open.spotify.com/album/{self.spotify_album}",
                    *self.extra_urls,
                )
            ],
            media=[
                MusicBrainzMedia(
                    position=1,
                    track_count=2,
                    tracks=[
                        MusicBrainzTrack(
                            id=f"{self.release_id}-{number}",
                            number=str(number),
                            title=TITLES[number - 1],
                            position=number,
                            length=(200 + number) * 1000,
                            recording=MusicBrainzRecording(
                                id=self.recordings[number - 1],
                                title=TITLES[number - 1],
                                isrcs=[self.isrcs[number - 1]],
                            ),
                        )
                        for number in (1, 2)
                    ],
                )
            ],
        )

    def search_hit(self) -> MusicBrainzBarcodeRelease:
        """Return the edition as a MusicBrainz search lists it."""
        return MusicBrainzBarcodeRelease(
            id=self.release_id,
            title=ALBUM_NAME,
            status="Official",
            date=self.date,
            disambiguation=self.disambiguation,
            artist_credit=_credit(),
            release_group=_group(),
            media=[MusicBrainzMedia(position=1, track_count=2, format="Digital Media")],
        )


TITLES = ("Hot Dog", "My Generation")
CLEAN = _Edition(
    release_id="7fd0e76d-5182-42b7-9b54-858f3f792a46",
    spotify_album="4eQqAPkmxbdrS7MAdABYSk",
    spotify_tracks=("6Uhlqx3UG8j2TKGqmoOlVW", "6Uhlqx3UG8j2TKGqmoOlVX"),
    recordings=("0c1d2e3f-4a5b-4c6d-9e8f-7a6b5c4d3e22", "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c33"),
    isrcs=("USIR10110111", "USIR10110112"),
    barcode="0606949079420",
    asin="B00004ZAVM",
    disambiguation="clean",
    date="2000-10-17",
    explicit=False,
)
EXPLICIT = _Edition(
    release_id="ccc054ba-b31b-4729-af56-68c950b804b2",
    spotify_album="5mi7FKaWE5CtcOjdyxScA7",
    spotify_tracks=("6Zj3YsYfj8YTY9aGMDnpn8", "6Zj3YsYfj8YTY9aGMDnpn9"),
    recordings=("1c1d2e3f-4a5b-4c6d-9e8f-7a6b5c4d3e22", "8e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c33"),
    isrcs=("USIR10000441", "USIR10000442"),
    barcode="0606949075927",
    asin="B00004YWK8",
    disambiguation="explicit",
    date="2000-10-18",
    explicit=True,
)
EDITIONS = {edition.release_id: edition for edition in (CLEAN, EXPLICIT)}


def _credit() -> list[MusicBrainzArtistCredit]:
    return [
        MusicBrainzArtistCredit(
            name=ARTIST_NAME,
            artist=MusicBrainzArtist(id="a", name=ARTIST_NAME, sort_name=ARTIST_NAME),
        )
    ]


def _group() -> MusicBrainzReleaseGroup:
    return MusicBrainzReleaseGroup(
        id=GROUP_ID, title=ALBUM_NAME, primary_type="Album", first_release_date="2000-10-17"
    )


def _mapping(
    instance_id: str, item_id: str, in_library: bool | None = None, bit_rate: int = 128
) -> ProviderMapping:
    return ProviderMapping(
        item_id=item_id,
        provider_domain=instance_id.split("--", maxsplit=1)[0],
        provider_instance=instance_id,
        in_library=in_library,
        audio_format=AudioFormat(bit_rate=bit_rate),
    )


class _ServiceStub(MusicProvider):
    """A loaded streaming service that has the given albums."""

    def __init__(self, mass: MusicAssistant, instance_id: str) -> None:
        domain = instance_id.split("--", maxsplit=1)[0]
        super().__init__(
            mass,
            ProviderManifest(
                type=ProviderType.MUSIC,
                domain=domain,
                name=domain,
                description=domain,
                codeowners=["@music-assistant"],
            ),
            ProviderConfig(
                values={},
                type=ProviderType.MUSIC,
                domain=domain,
                instance_id=instance_id,
                name=domain,
            ),
        )
        self.available = True
        # album id: the ids of its two tracks, whether it is explicit and its external ids
        self.albums: dict[
            str, tuple[tuple[str, str], bool | None, set[tuple[ExternalID, str]]]
        ] = {}
        self.isrcs: dict[str, str] = {}

    async def get_album(self, prov_album_id: str) -> Album:
        """Return an album of the service."""
        _, explicit, external_ids = self._album(prov_album_id)
        return Album(
            item_id=prov_album_id,
            provider=self.instance_id,
            name=ALBUM_NAME,
            album_type=AlbumType.ALBUM,
            artists=UniqueList([self._artist()]),
            external_ids=set(external_ids),
            metadata=MediaItemMetadata(explicit=explicit),
            provider_mappings={_mapping(self.instance_id, prov_album_id, bit_rate=self.bit_rate)},
        )

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """Return the tracks of an album of the service."""
        track_ids, _, _ = self._album(prov_album_id)
        return [self._track(track_id) for track_id in track_ids]

    async def get_track(self, prov_track_id: str) -> Track:
        """Return a track of the service."""
        return self._track(prov_track_id)

    @property
    def bit_rate(self) -> int:
        """Return the bit rate, which makes Spotify the preferred copy."""
        return 320 if self.domain == "spotify" else 128

    def _track(self, prov_track_id: str) -> Track:
        for track_ids, explicit, _ in self.albums.values():
            if prov_track_id in track_ids:
                number = track_ids.index(prov_track_id) + 1
                isrc = self.isrcs.get(prov_track_id)
                return Track(
                    item_id=prov_track_id,
                    provider=self.instance_id,
                    name=TITLES[number - 1],
                    duration=200 + number,
                    disc_number=1,
                    track_number=number,
                    artists=UniqueList([self._artist()]),
                    external_ids={(ExternalID.ISRC, isrc)} if isrc else set(),
                    metadata=MediaItemMetadata(explicit=explicit),
                    provider_mappings={
                        _mapping(self.instance_id, prov_track_id, bit_rate=self.bit_rate)
                    },
                )
        raise MediaNotFoundError(prov_track_id)

    def _album(
        self, album_id: str
    ) -> tuple[tuple[str, str], bool | None, set[tuple[ExternalID, str]]]:
        if album_id not in self.albums:
            raise MediaNotFoundError(album_id)
        return self.albums[album_id]

    def _artist(self) -> ItemMapping:
        return ItemMapping(
            media_type=MediaType.ARTIST,
            item_id=f"{self.domain}-artist",
            provider=self.instance_id,
            name=ARTIST_NAME,
        )


@dataclass
class _Rig:
    """A server with both services, and MusicBrainz knowing both editions."""

    mass: MusicAssistant
    ytmusic: _ServiceStub
    spotify: _ServiceStub
    details: AsyncMock

    async def add_broken_album(self, *more_copies: ProviderMapping) -> Album:
        """Store the explicit YouTube Music album as the link to the clean edition left it."""
        artist = await self.mass.music.artists.add_item_to_library(
            Artist(
                item_id="0",
                provider="library",
                name=ARTIST_NAME,
                provider_mappings={
                    _mapping(YTMUSIC, "ytmusic-artist"),
                    _mapping(SPOTIFY, "spotify-artist"),
                },
            )
        )
        album = await self.mass.music.albums.add_item_to_library(
            Album(
                item_id="0",
                provider="library",
                name=ALBUM_NAME,
                album_type=AlbumType.ALBUM,
                artists=UniqueList([artist]),
                external_ids={
                    (ExternalID.MB_ALBUM, CLEAN.release_id),
                    (ExternalID.MB_RELEASEGROUP, GROUP_ID),
                    (ExternalID.BARCODE, CLEAN.barcode),
                    (ExternalID.ASIN, CLEAN.asin),
                },
                metadata=MediaItemMetadata(explicit=False),
                provider_mappings={
                    _mapping(YTMUSIC, YTMUSIC_ALBUM, in_library=True),
                    _mapping(SPOTIFY, CLEAN.spotify_album, in_library=False, bit_rate=320),
                    *more_copies,
                },
            )
        )
        for number in (1, 2):
            await self.mass.music.tracks.add_item_to_library(
                Track(
                    item_id="0",
                    provider="library",
                    name=TITLES[number - 1],
                    duration=200 + number,
                    disc_number=1,
                    track_number=number,
                    artists=UniqueList([artist]),
                    album=album,
                    external_ids={
                        (ExternalID.MB_RECORDING, CLEAN.recordings[number - 1]),
                        (ExternalID.ISRC, CLEAN.isrcs[number - 1]),
                    },
                    # a refresh wrote the flag of the clean Spotify track over it
                    metadata=MediaItemMetadata(explicit=False),
                    provider_mappings={
                        _mapping(YTMUSIC, f"yt-{number}", in_library=True),
                        _mapping(
                            SPOTIFY,
                            CLEAN.spotify_tracks[number - 1],
                            in_library=False,
                            bit_rate=320,
                        ),
                    },
                )
            )
        return await self.mass.music.albums.get_library_item(album.item_id)

    def add_deezer(self, album_id: str, explicit: bool, barcode: str) -> None:
        """Load a Deezer that has the album under the given id."""
        deezer = _ServiceStub(self.mass, DEEZER)
        deezer.albums[album_id] = (
            (f"{album_id}-1", f"{album_id}-2"),
            explicit,
            {(ExternalID.BARCODE, barcode)},
        )
        self.mass._providers[DEEZER] = deezer

    async def link_first_track(self, album: Album, mapping: ProviderMapping) -> None:
        """Give the first track of a library album another copy."""
        tracks = await self.mass.music.albums.get_library_album_tracks(album.item_id)
        track = next(track for track in tracks if track.track_number == 1)
        await self.mass.music.tracks.add_provider_mappings(track.item_id, [mapping])

    async def state(self, album: Album) -> tuple[object, ...]:
        """Return the ids and copies of a library album and its tracks."""
        stored = await self.mass.music.albums.get_library_item(album.item_id)
        tracks = await self.mass.music.albums.get_library_album_tracks(album.item_id)
        tracks.sort(key=lambda track: track.track_number)
        return tuple(
            (item.name, item.external_ids, {x.item_id for x in item.provider_mappings})
            for item in (stored, *tracks)
        )


@pytest.fixture
async def rig(mass: MusicAssistant) -> AsyncIterator[_Rig]:
    """Return a server with YouTube Music and Spotify, and a MusicBrainz with both editions."""
    ytmusic, spotify = _ServiceStub(mass, YTMUSIC), _ServiceStub(mass, SPOTIFY)
    ytmusic.albums[YTMUSIC_ALBUM] = (("yt-1", "yt-2"), True, set())
    for edition in EDITIONS.values():
        spotify.albums[edition.spotify_album] = (
            edition.spotify_tracks,
            edition.explicit,
            {(ExternalID.BARCODE, edition.barcode)},
        )
        spotify.isrcs.update(zip(edition.spotify_tracks, edition.isrcs, strict=True))
    mass._providers[YTMUSIC] = ytmusic
    mass._providers[SPOTIFY] = spotify
    details = AsyncMock(side_effect=lambda release_id: EDITIONS[release_id].release())
    with (
        patch.object(MusicBrainzAPIClient, "_request", AsyncMock(return_value=None)),
        patch.object(MusicbrainzProvider, "get_release_details", details),
        patch.object(
            MusicbrainzProvider,
            "_release_search_hits",
            AsyncMock(side_effect=lambda *_: [x.search_hit() for x in EDITIONS.values()]),
        ),
        # the online metadata providers are not what is under test
        patch.object(MetaDataController, "providers", new_callable=PropertyMock, return_value=[]),
    ):
        yield _Rig(mass, ytmusic, spotify, details)


async def test_refresh_moves_an_explicit_album_to_the_explicit_edition(rig: _Rig) -> None:
    """The clean ids and copies go, those of the explicit edition come, on album and tracks."""
    album = await rig.add_broken_album()

    await rig.mass.music.refresh_item(album)

    stored = await rig.mass.music.albums.get_library_item(album.item_id)
    assert stored.mbid == EXPLICIT.release_id
    assert {(x.provider_instance, x.item_id) for x in stored.provider_mappings} == {
        (YTMUSIC, YTMUSIC_ALBUM),
        (SPOTIFY, EXPLICIT.spotify_album),
    }
    assert {value for kind, value in stored.external_ids if kind == ExternalID.ASIN} == {
        EXPLICIT.asin
    }
    assert [x.item_id for x in stored.provider_mappings if x.in_library] == [YTMUSIC_ALBUM]
    tracks = await rig.mass.music.albums.get_library_album_tracks(album.item_id)
    assert sorted(track.track_number for track in tracks) == [1, 2]
    for track in tracks:
        index = track.track_number - 1
        assert track.external_ids == {
            (ExternalID.MB_RECORDING, EXPLICIT.recordings[index]),
            (ExternalID.ISRC, EXPLICIT.isrcs[index]),
        }
        assert {x.item_id for x in track.provider_mappings} == {
            f"yt-{index + 1}",
            EXPLICIT.spotify_tracks[index],
        }


@pytest.mark.parametrize("evidence", ["barcode", "flags"])
async def test_a_clean_copy_the_release_does_not_link_goes_too(rig: _Rig, evidence: str) -> None:
    """A clean copy found by barcode or a search does not bring the clean edition back."""
    barcode = CLEAN.barcode if evidence == "barcode" else "0000000000017"
    rig.add_deezer("dz-clean", evidence == "barcode", barcode)
    album = await rig.add_broken_album(_mapping(DEEZER, "dz-clean", in_library=False))
    await rig.link_first_track(album, _mapping(DEEZER, "dz-clean-1", in_library=False))

    await rig.mass.music.refresh_item(album)

    stored = await rig.mass.music.albums.get_library_item(album.item_id)
    assert stored.mbid == EXPLICIT.release_id
    copies = {
        x.item_id
        for item in (stored, *await rig.mass.music.albums.get_library_album_tracks(album.item_id))
        for x in item.provider_mappings
    }
    assert not {"dz-clean", "dz-clean-1"} & copies


async def test_a_linked_copy_without_flags_or_barcode_goes(rig: _Rig) -> None:
    """The release's own link is enough to tell that a copy is the clean edition."""
    rig.spotify.albums[CLEAN.spotify_album] = (CLEAN.spotify_tracks, None, set())
    album = await rig.add_broken_album()

    unlinked = await rig.mass.metadata.unlink_clean_edition(album)

    assert {x.item_id for x in unlinked.provider_mappings} == {YTMUSIC_ALBUM}


async def test_a_clean_album_in_the_library_is_kept(rig: _Rig) -> None:
    """A clean copy of the album the user has in the library as well stays linked."""
    rig.add_deezer("dz-clean", False, "0000000000017")
    album = await rig.add_broken_album(_mapping(DEEZER, "dz-clean", in_library=True))

    unlinked = await rig.mass.metadata.unlink_clean_edition(album)

    assert {x.item_id for x in unlinked.provider_mappings} == {YTMUSIC_ALBUM, "dz-clean"}


async def test_an_explicit_copy_is_kept(rig: _Rig) -> None:
    """A copy that is no clean edition stays linked."""
    rig.add_deezer("dz-explicit", True, EXPLICIT.barcode)
    album = await rig.add_broken_album(_mapping(DEEZER, "dz-explicit", in_library=False))

    unlinked = await rig.mass.metadata.unlink_clean_edition(album)

    assert {x.item_id for x in unlinked.provider_mappings} == {YTMUSIC_ALBUM, "dz-explicit"}


async def test_the_tracks_are_rebuilt_without_asking_for_each(rig: _Rig) -> None:
    """The tracks take their own copy's data from the tracklist that was already fetched."""
    album = await rig.add_broken_album()
    with (
        patch.object(rig.ytmusic, "get_track", AsyncMock()) as get_track,
        patch.object(rig.spotify, "get_album", wraps=rig.spotify.get_album) as get_album,
    ):
        await rig.mass.metadata.unlink_clean_edition(album)

    get_track.assert_not_awaited()
    get_album.assert_awaited_once_with(CLEAN.spotify_album)
    tracks = await rig.mass.music.albums.get_library_album_tracks(album.item_id)
    assert [track.metadata.explicit for track in tracks] == [True, True]
    assert sorted(track.track_number for track in tracks) == [1, 2]
    for track in tracks:
        assert [(x.item_id, x.in_library) for x in track.provider_mappings] == [
            (f"yt-{track.track_number}", True)
        ]


async def test_a_refresh_after_an_interrupted_removal_finishes_it(rig: _Rig) -> None:
    """An error halfway stops the refresh, and the next refresh completes the repair."""
    album = await rig.add_broken_album()
    albums = rig.mass.music.albums
    with (
        patch.object(albums, "remove_provider_mapping", AsyncMock(side_effect=OSError("disk"))),
        pytest.raises(OSError, match="disk"),
    ):
        await rig.mass.music.refresh_item(album)
    assert (await albums.get_library_item(album.item_id)).mbid == CLEAN.release_id

    await rig.mass.music.refresh_item(await albums.get_library_item(album.item_id))

    stored = await albums.get_library_item(album.item_id)
    assert stored.mbid == EXPLICIT.release_id
    assert {x.item_id for x in stored.provider_mappings} == {YTMUSIC_ALBUM, EXPLICIT.spotify_album}
    tracks = await albums.get_library_album_tracks(album.item_id)
    assert {x.item_id for track in tracks for x in track.provider_mappings} == {
        "yt-1",
        "yt-2",
        *EXPLICIT.spotify_tracks,
    }


async def test_unlinking_twice_changes_nothing_more(rig: _Rig) -> None:
    """An album without the clean edition's ids and copies is left as it is."""
    album = await rig.add_broken_album()

    unlinked = await rig.mass.metadata.unlink_clean_edition(album)

    assert unlinked.external_ids == set()
    assert [x.item_id for x in unlinked.provider_mappings] == [YTMUSIC_ALBUM]
    state = await rig.state(album)
    await rig.mass.metadata.unlink_clean_edition(unlinked)
    assert await rig.state(album) == state


async def test_a_copy_in_the_library_is_kept(rig: _Rig) -> None:
    """A clean track the user has in the library stays, also on an unlinked album."""
    album = await rig.add_broken_album()
    tracks = await rig.mass.music.albums.get_library_album_tracks(album.item_id)
    track = next(track for track in tracks if track.track_number == 1)
    await rig.mass.music.tracks.set_provider_mappings(
        track.item_id,
        [
            _mapping(YTMUSIC, "yt-1", in_library=True),
            _mapping(SPOTIFY, CLEAN.spotify_tracks[0], in_library=True),
        ],
        overwrite=True,
    )

    await rig.mass.metadata.unlink_clean_edition(album)

    kept = await rig.mass.music.tracks.get_library_item(track.item_id)
    assert {x.item_id for x in kept.provider_mappings} == {"yt-1", CLEAN.spotify_tracks[0]}


async def test_a_track_with_only_a_clean_copy_is_kept(rig: _Rig) -> None:
    """A library track is never removed along with its only copy."""
    album = await rig.add_broken_album()
    tracks = await rig.mass.music.albums.get_library_album_tracks(album.item_id)
    track = next(track for track in tracks if track.track_number == 1)
    await rig.mass.music.tracks.set_provider_mappings(
        track.item_id, [_mapping(SPOTIFY, CLEAN.spotify_tracks[0])], overwrite=True
    )

    await rig.mass.metadata.unlink_clean_edition(album)

    kept = await rig.mass.music.tracks.get_library_item(track.item_id)
    assert {x.item_id for x in kept.provider_mappings} == {CLEAN.spotify_tracks[0]}


@pytest.mark.parametrize(
    "case",
    [
        "own copy is clean",
        "own copy is on the clean release",
        "own copy has the clean barcode",
        "not in the library",
        "release is not clean",
        "local copy",
        "musicbrainz fails",
        "own service fails",
        "linked service is gone",
        "account is hidden",
    ],
)
async def test_album_is_left_as_it_is(rig: _Rig, case: str) -> None:
    """Nothing is removed without proof, from a local album or when a lookup fails."""
    copies = []
    if case == "local copy":
        copies = [_mapping(FS, "local-album", in_library=True)]
        local = _ServiceStub(rig.mass, FS)
        local.albums["local-album"] = (("local-1", "local-2"), True, set())
        rig.mass._providers[FS] = local
    album = await rig.add_broken_album(*copies)
    release = CLEAN.release()
    if case == "own copy is clean":
        rig.ytmusic.albums[YTMUSIC_ALBUM] = (("yt-1", "yt-2"), False, set())
    elif case == "own copy is on the clean release":
        assert release.relations is not None
        release.relations.append(
            MusicBrainzRelation(
                type="streaming",
                url=MusicBrainzUrl(resource=f"https://music.youtube.com/browse/{YTMUSIC_ALBUM}"),
            )
        )
    elif case == "own copy has the clean barcode":
        rig.ytmusic.albums[YTMUSIC_ALBUM] = (
            ("yt-1", "yt-2"),
            True,
            {(ExternalID.BARCODE, CLEAN.barcode)},
        )
    elif case == "not in the library":
        await rig.mass.music.albums.set_provider_mappings(
            album.item_id,
            [_mapping(YTMUSIC, YTMUSIC_ALBUM), _mapping(SPOTIFY, CLEAN.spotify_album)],
            overwrite=True,
        )
        album = await rig.mass.music.albums.get_library_item(album.item_id)
    elif case == "release is not clean":
        release.disambiguation = "censored artwork"
    elif case == "own service fails":
        del rig.ytmusic.albums[YTMUSIC_ALBUM]
    elif case == "linked service is gone":
        rig.spotify.available = False
    rig.details.side_effect = (
        ResourceTemporarilyUnavailable("busy")
        if case == "musicbrainz fails"
        else lambda _release_id: release
    )
    state = await rig.state(album)

    user = Mock()
    hidden = {SPOTIFY} if case == "account is hidden" else set()
    with (
        patch(
            "music_assistant.controllers.metadata.enrichment.get_global_cache_value",
            return_value={FS},
        ),
        patch("music_assistant.controllers.music.controller.get_current_user", return_value=user),
        patch(
            "music_assistant.controllers.music.controller.visible_provider",
            side_effect=lambda mass, instance_id, *_: (
                None if instance_id in hidden else mass.get_provider(instance_id)
            ),
        ),
        patch(
            "music_assistant.controllers.music.controller.hidden_music_sources",
            return_value=hidden,
        ),
    ):
        await rig.mass.metadata.unlink_clean_edition(album)

    assert await rig.state(album) == state
